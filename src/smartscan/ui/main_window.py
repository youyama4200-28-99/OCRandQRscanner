from __future__ import annotations

import logging
import multiprocessing
import threading
import time
from concurrent.futures import Future, ProcessPoolExecutor, ThreadPoolExecutor
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from PySide6.QtCore import Qt, QTimer, QUrl
from PySide6.QtGui import QCloseEvent, QDesktopServices, QImage, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ..camera import Camera, discover_camera_indices
from ..config import AppSettings
from ..controller import AutoSwitchPolicy
from ..engines.openvino_gate import OpenVinoTextGate
from ..engines.paddle_ocr import initialize_ocr_worker, recognize_in_worker
from ..engines.qr import QrEngine
from ..models import RecognitionResult, ScanMode

logger = logging.getLogger("smartscan.ui")


class MainWindow(QMainWindow):
    def __init__(
        self,
        settings: AppSettings,
        *,
        log_path: Path | None = None,
        log_level: str = "INFO",
    ) -> None:
        super().__init__()
        self.settings = settings
        self._log_path = log_path
        self.setWindowTitle(settings.ui.window_title)
        self.resize(1180, 760)
        self._camera = Camera(settings.camera)
        recognition = settings.recognition
        self._qr = QrEngine(max_width=recognition.qr_max_width)
        log_directory = str(log_path.parent if log_path else Path.cwd() / "logs")
        self._executor = ProcessPoolExecutor(
            max_workers=1,
            mp_context=multiprocessing.get_context("spawn"),
            initializer=initialize_ocr_worker,
            initargs=(
                recognition.language,
                recognition.minimum_confidence,
                recognition.ocr_cpu_threads,
                log_directory,
                log_level,
            ),
        )
        self._recognition_paused = False
        self._recognition_generation = 0
        self._ocr_job: tuple[int, Future[RecognitionResult]] | None = None
        self._camera_scan_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="camera-discovery"
        )
        self._camera_scan_future: Future[tuple[int, ...]] | None = None
        self._analysis_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="frame-analysis"
        )
        self._analysis_job: tuple[int, Future[tuple[RecognitionResult, float]]] | None = None
        self._analysis_interval_seconds = max(
            1 / settings.camera.fps,
            recognition.qr_scan_interval_frames / settings.camera.fps,
        )
        self._last_analysis_submitted_at = float("-inf")
        self._updating_camera_combo = False
        self._last_ocr_result = RecognitionResult()
        self._last_ocr_result_at = float("-inf")
        self._last_result_header = ""
        self._last_text = ""
        self._current_mode: ScanMode | None = None
        self._frame_count = 0
        self._last_qr_result = RecognitionResult()
        self._last_gate_score = float("-inf")
        self._preview_fps_window_started = time.monotonic()
        self._preview_fps_frames = 0
        self._tick_started_at = 0.0
        self._tick_stage = "idle"
        self._last_tick_duration = 0.0
        self._watchdog_stop = threading.Event()
        self._gate: OpenVinoTextGate | None = None
        self._policy = AutoSwitchPolicy(
            text_score_threshold=settings.recognition.text_score_threshold,
            qr_hold_seconds=settings.recognition.qr_hold_seconds,
            ocr_interval_seconds=settings.recognition.ocr_interval_seconds,
        )
        self._build_ui()
        self._initialize_gate()
        self._watchdog = threading.Thread(
            target=self._watch_for_stall,
            name="ui-stall-watchdog",
            daemon=True,
        )
        self._watchdog.start()
        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.timeout.connect(self._tick)
        poll_interval_ms = max(4, round(250 / settings.camera.fps))
        self._timer.start(poll_interval_ms)
        logger.info(
            "Preview polling configured; target_fps=%d interval_ms=%d",
            settings.camera.fps,
            poll_interval_ms,
        )
        if not self._camera.open():
            self._show_camera_error()
        else:
            self._reset_preview_fps()
        self._start_camera_scan()
        logger.info("MainWindow initialized")

    def _build_ui(self) -> None:
        root = QWidget()
        outer = QHBoxLayout(root)
        outer.setContentsMargins(18, 18, 18, 18)
        outer.setSpacing(18)
        preview_panel = QFrame(objectName="previewPanel")
        preview_layout = QVBoxLayout(preview_panel)
        self.preview = QLabel("カメラを起動しています…")
        self.preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview.setMinimumSize(640, 480)
        self.preview.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        preview_layout.addWidget(self.preview)
        outer.addWidget(preview_panel, 3)

        side = QFrame(objectName="sidePanel")
        side.setMinimumWidth(310)
        layout = QVBoxLayout(side)
        title = QLabel("SmartScan", objectName="title")
        subtitle = QLabel("QR / OCR 自動認識", objectName="subtitle")
        self.mode_label = QLabel(ScanMode.STARTING.value, objectName="modeBadge")
        self.pause_button = QPushButton("認識を一時停止")
        self.pause_button.clicked.connect(self._toggle_recognition)
        mode_row = QHBoxLayout()
        mode_row.addWidget(self.mode_label, 1)
        mode_row.addWidget(self.pause_button)
        camera_title = QLabel("カメラ", objectName="sectionTitle")
        camera_row = QHBoxLayout()
        self.camera_combo = QComboBox()
        self.camera_combo.addItem(
            f"カメラ {self.settings.camera.index}", self.settings.camera.index
        )
        self.camera_combo.currentIndexChanged.connect(self._on_camera_selected)
        self.camera_scan_button = QPushButton("再検索")
        self.camera_scan_button.clicked.connect(self._start_camera_scan)
        camera_row.addWidget(self.camera_combo, 1)
        camera_row.addWidget(self.camera_scan_button)
        self.camera_status_label = QLabel("カメラを確認中…")
        self.camera_status_label.setWordWrap(True)
        self.preview_fps_label = QLabel("プレビュー: -- fps")
        self.engine_label = QLabel("AIエンジンを準備中")
        self.engine_label.setWordWrap(True)
        self.score_label = QLabel("文字スコア: --")
        result_title = QLabel("認識結果", objectName="sectionTitle")
        self.result_box = QPlainTextEdit()
        self.result_box.setReadOnly(True)
        self.result_box.setPlaceholderText("QRコードまたは文字をカメラに映してください")
        button_row = QHBoxLayout()
        copy_button = QPushButton("コピー")
        copy_button.clicked.connect(self._copy_result)
        copy_text_button = QPushButton("本文をコピー")
        copy_text_button.clicked.connect(self._copy_result_text)
        clear_button = QPushButton("クリア")
        clear_button.clicked.connect(self._clear_result)
        button_row.addWidget(copy_button)
        button_row.addWidget(copy_text_button)
        button_row.addWidget(clear_button)
        reconnect_button = QPushButton("カメラを再接続")
        reconnect_button.clicked.connect(self._reconnect_camera)
        log_button = QPushButton("ログフォルダーを開く")
        log_button.setEnabled(self._log_path is not None)
        log_button.clicked.connect(self._open_log_directory)
        for widget in (title, subtitle):
            layout.addWidget(widget)
        layout.addLayout(mode_row)
        layout.addWidget(camera_title)
        layout.addLayout(camera_row)
        layout.addWidget(self.camera_status_label)
        layout.addWidget(self.preview_fps_label)
        layout.addWidget(self.engine_label)
        layout.addWidget(self.score_label)
        layout.addSpacing(10)
        layout.addWidget(result_title)
        layout.addWidget(self.result_box, 1)
        layout.addLayout(button_row)
        layout.addWidget(reconnect_button)
        layout.addWidget(log_button)
        outer.addWidget(side, 1)
        self.setCentralWidget(root)
        self.setStyleSheet("""
            QMainWindow, QWidget { background: #101418; color: #e8eef3; font-size: 14px; }
            QFrame#previewPanel, QFrame#sidePanel { background: #171d23; border-radius: 12px; }
            QLabel#title { font-size: 28px; font-weight: 700; color: white; }
            QLabel#subtitle { color: #91a1af; }
            QLabel#sectionTitle { font-weight: 700; font-size: 16px; }
            QLabel#modeBadge { background: #163d52; color: #62d5ff; border-radius: 8px;
                padding: 9px 12px; font-weight: 700; font-size: 18px; }
            QPlainTextEdit { background: #0d1115; border: 1px solid #2b3741;
                border-radius: 8px; padding: 8px; selection-background-color: #225f7c; }
            QComboBox { background: #0d1115; border: 1px solid #2b3741;
                border-radius: 7px; padding: 8px; color: white; }
            QComboBox QAbstractItemView { background: #171d23; color: white;
                selection-background-color: #225f7c; }
            QPushButton { background: #237da3; border: 0; border-radius: 7px;
                padding: 9px 12px; color: white; font-weight: 600; }
            QPushButton:hover { background: #2e91ba; }
        """)

    def _initialize_gate(self) -> None:
        recognition = self.settings.recognition
        try:
            self._gate = OpenVinoTextGate(
                width=recognition.gate_width,
                height=recognition.gate_height,
                device=recognition.openvino_device,
            )
            devices = ", ".join(self._gate.info.execution_devices)
            self._set_engine_status(f"OpenVINO: {devices}\nPaddleOCR: 初回OCR時に初期化")
        except Exception as exc:
            logger.exception("OpenVINO initialization failed; continuing without gate")
            self._set_engine_status(
                f"OpenVINO初期化失敗: {type(exc).__name__}: {exc}\nOCRゲートを常時許可"
            )

    def _tick(self) -> None:
        started_at = time.monotonic()
        self._tick_started_at = started_at
        self._tick_stage = "collect_results"
        try:
            self._process_tick()
        except Exception:
            logger.exception("Unexpected frame processing error; stage=%s", self._tick_stage)
            self._set_engine_status(f"フレーム処理エラー: {self._tick_stage}（ログを確認）")
        finally:
            duration = time.monotonic() - started_at
            self._last_tick_duration = duration
            self._tick_started_at = 0.0
            self._tick_stage = "idle"
            if duration >= 0.5:
                logger.warning("Slow UI frame; elapsed_ms=%.1f", duration * 1000)

    def _process_tick(self) -> None:
        self._collect_camera_scan_result()
        self._collect_analysis_result()
        self._collect_ocr_result()
        self._tick_stage = "camera_read"
        stage_started_at = time.perf_counter()
        ok, frame = self._camera.read()
        self._log_slow_stage("camera_read", stage_started_at, 0.2)
        if not ok:
            return
        if self.settings.ui.mirror_preview:
            frame = cv2.flip(frame, 1)
        now = time.monotonic()
        self._frame_count += 1
        mode = ScanMode.PAUSED
        overlay_result = RecognitionResult()
        if not self._recognition_paused:
            mode, overlay_result = self._recognize_frame(frame, now)
        self._set_mode(mode)
        self._tick_stage = "preview_render"
        stage_started_at = time.perf_counter()
        self._draw_polygons(frame, overlay_result, mode)
        self._show_frame(frame)
        self._record_preview_frame()
        self._log_slow_stage("preview_render", stage_started_at, 0.1)

    def _recognize_frame(self, frame: Any, now: float) -> tuple[ScanMode, RecognitionResult]:
        qr_result = self._last_qr_result
        decision = self._policy.decide(
            now=now,
            qr_found=bool(qr_result.items),
            text_score=self._last_gate_score,
            ocr_busy=self._ocr_job is not None,
        )
        overlay_result = RecognitionResult()
        if qr_result.items:
            overlay_result = qr_result
        elif decision.run_ocr:
            logger.info("Submitting PaddleOCR job; frame=%d", self._frame_count)
            future = self._executor.submit(recognize_in_worker, frame.copy())
            self._ocr_job = (self._recognition_generation, future)
            self.engine_label.setText("PaddleOCR: 認識中…")
        elif now - self._last_ocr_result_at < self.settings.recognition.result_hold_seconds:
            overlay_result = self._last_ocr_result
        self._maybe_submit_analysis(frame, now)
        return decision.mode, overlay_result

    def _maybe_submit_analysis(self, frame: Any, now: float) -> None:
        if self._analysis_job is not None:
            return
        if now - self._last_analysis_submitted_at < self._analysis_interval_seconds:
            return
        self._last_analysis_submitted_at = now
        future = self._analysis_executor.submit(self._analyze_frame, frame.copy())
        self._analysis_job = (self._recognition_generation, future)

    def _analyze_frame(self, frame: Any) -> tuple[RecognitionResult, float]:
        started_at = time.perf_counter()
        qr_result = self._qr.recognize(frame)
        qr_elapsed = time.perf_counter() - started_at
        if qr_elapsed >= 0.1:
            logger.warning(
                "Slow background analysis; stage=qr_recognition elapsed_ms=%.1f",
                qr_elapsed * 1000,
            )
        gate_score = self.settings.recognition.text_score_threshold
        if self._gate is not None:
            started_at = time.perf_counter()
            gate_score = self._gate.score(frame)
            gate_elapsed = time.perf_counter() - started_at
            if gate_elapsed >= 0.1:
                logger.warning(
                    "Slow background analysis; stage=openvino_gate elapsed_ms=%.1f",
                    gate_elapsed * 1000,
                )
        return qr_result, gate_score

    def _collect_analysis_result(self) -> None:
        if self._analysis_job is None:
            return
        generation, future = self._analysis_job
        if not future.done():
            return
        self._analysis_job = None
        if generation != self._recognition_generation:
            return
        try:
            qr_result, gate_score = future.result()
            if qr_result.items:
                if not self._last_qr_result.items:
                    # This QR supersedes earlier OCR. Keep any running job tracked for cooldown.
                    self._recognition_generation += 1
                    self._reset_ocr_display()
                self._policy.qr_detected(time.monotonic())
                self._set_mode(ScanMode.QR)
                self._publish("QR", qr_result)
            self._last_qr_result = qr_result
            self._last_gate_score = gate_score
            self.score_label.setText(f"文字スコア: {gate_score:.4f}")
        except Exception as exc:
            logger.exception("Background frame analysis failed; disabling OpenVINO gate")
            self._set_engine_status(f"フレーム解析失敗: {exc}\nOCRゲートを常時許可")
            self._gate = None

    @staticmethod
    def _log_slow_stage(name: str, started_at: float, threshold_seconds: float) -> None:
        elapsed = time.perf_counter() - started_at
        if elapsed >= threshold_seconds:
            logger.warning("Slow processing stage; stage=%s elapsed_ms=%.1f", name, elapsed * 1000)

    def _record_preview_frame(self) -> None:
        self._preview_fps_frames += 1
        now = time.monotonic()
        elapsed = now - self._preview_fps_window_started
        if elapsed < 5.0:
            return
        preview_fps = self._preview_fps_frames / elapsed
        self.preview_fps_label.setText(f"プレビュー: {preview_fps:.1f} fps")
        logger.info(
            "Preview frame rate; fps=%.1f frames=%d",
            preview_fps,
            self._preview_fps_frames,
        )
        self._preview_fps_window_started = now
        self._preview_fps_frames = 0

    def _watch_for_stall(self) -> None:
        reported_start = 0.0
        while not self._watchdog_stop.wait(1.0):
            started_at = self._tick_started_at
            if reported_start and started_at != reported_start:
                logger.warning(
                    "UI frame processing recovered; elapsed_seconds=%.1f",
                    self._last_tick_duration,
                )
                reported_start = 0.0
            if started_at and time.monotonic() - started_at >= 3.0:
                if reported_start != started_at:
                    reported_start = started_at
                    logger.warning(
                        "UI frame processing appears stalled; stage=%s elapsed_seconds=%.1f",
                        self._tick_stage,
                        time.monotonic() - started_at,
                    )

    def _collect_ocr_result(self) -> None:
        if self._ocr_job is None:
            return
        generation, future = self._ocr_job
        if not future.done():
            return
        self._ocr_job = None
        self._policy.ocr_completed(time.monotonic())
        if generation != self._recognition_generation:
            return
        try:
            result = future.result()
            self._last_ocr_result = result
            self._last_ocr_result_at = time.monotonic()
            if result.items:
                self._publish("OCR", result)
            device = ", ".join(self._gate.info.execution_devices) if self._gate else "無効"
            self._set_engine_status(f"OpenVINO: {device}\nPaddleOCR: 利用可能")
        except Exception as exc:
            logger.exception("PaddleOCR future failed")
            self._set_engine_status(f"PaddleOCRエラー: {type(exc).__name__}: {exc}")

    def _set_engine_status(self, text: str) -> None:
        self._engine_status = text
        self.engine_label.setText(text)

    def _publish(self, kind: str, result: RecognitionResult) -> None:
        text = result.text
        if not text:
            return
        confidence = result.average_confidence
        header = f"[{kind}]  信頼度 {confidence * 100:.1f}%"
        if text == self._last_text and header == self._last_result_header:
            return
        self._last_text = text
        self._last_result_header = header
        logger.info(
            "Recognition result published; kind=%s items=%d average_confidence=%.3f",
            kind,
            len(result.items),
            confidence,
        )
        self.result_box.setPlainText(f"{header}\n\n{text}")

    def _set_mode(self, mode: ScanMode) -> None:
        if mode is self._current_mode:
            return
        self._current_mode = mode
        self.mode_label.setText(mode.value)
        colors = {
            ScanMode.QR: ("#123f2d", "#64e6a5"),
            ScanMode.OCR: ("#3d3212", "#ffd166"),
            ScanMode.SEARCHING: ("#163d52", "#62d5ff"),
            ScanMode.PAUSED: ("#303c47", "#e8eef3"),
        }
        background, foreground = colors.get(mode, ("#3b2630", "#ff8fa3"))
        self.mode_label.setStyleSheet(
            f"background:{background};color:{foreground};border-radius:8px;"
            "padding:9px 12px;font-weight:700;font-size:18px;"
        )

    @staticmethod
    def _draw_polygons(frame: Any, result: RecognitionResult, mode: ScanMode) -> None:
        color = (70, 230, 140) if mode is ScanMode.QR else (70, 190, 255)
        for item in result.items:
            if len(item.polygon) >= 2:
                points = np.asarray(item.polygon, dtype=np.int32).reshape((-1, 1, 2))
                cv2.polylines(frame, [points], True, color, 2, cv2.LINE_AA)

    def _show_frame(self, frame: Any) -> None:
        height, width = frame.shape[:2]
        target_width = max(1, self.preview.width())
        target_height = max(1, self.preview.height())
        scale = min(
            target_width / width,
            target_height / height,
            self.settings.ui.preview_max_width / width,
        )
        display_width = max(1, round(width * scale))
        display_height = max(1, round(height * scale))
        if (display_width, display_height) != (width, height):
            frame = cv2.resize(
                frame,
                (display_width, display_height),
                interpolation=cv2.INTER_LINEAR,
            )
        image = QImage(
            frame.data,
            display_width,
            display_height,
            frame.strides[0],
            QImage.Format.Format_BGR888,
        )
        self.preview.setPixmap(QPixmap.fromImage(image))

    def _copy_result(self) -> None:
        if self._last_text:
            QApplication.clipboard().setText(self.result_box.toPlainText())

    def _copy_result_text(self) -> None:
        if self._last_text:
            QApplication.clipboard().setText(self._last_text)

    def _clear_result(self) -> None:
        self.result_box.clear()
        self._last_result_header = ""
        self._last_text = ""

    def _toggle_recognition(self) -> None:
        if self._recognition_paused:
            self._camera.discard_pending_frame()
        self._recognition_paused = not self._recognition_paused
        self.pause_button.setText("認識を再開" if self._recognition_paused else "認識を一時停止")
        self._reset_recognition()
        if self._camera.is_open:
            self._set_live_mode()

    def _reset_recognition(self) -> None:
        # Keep pending jobs tracked until they finish, while invalidating their output.
        self._recognition_generation += 1
        self._last_analysis_submitted_at = float("-inf")
        self._last_qr_result = RecognitionResult()
        self._last_gate_score = float("-inf")
        self._policy.reset_qr_hold()
        self.score_label.setText("文字スコア: --")
        self._reset_ocr_display()

    def _reset_ocr_display(self) -> None:
        self._last_ocr_result = RecognitionResult()
        self._last_ocr_result_at = float("-inf")
        self.engine_label.setText(self._engine_status)

    def _set_live_mode(self) -> None:
        self._set_mode(ScanMode.PAUSED if self._recognition_paused else ScanMode.SEARCHING)

    def _reconnect_camera(self) -> None:
        logger.info("Camera reconnect requested by user")
        self._reset_recognition()
        if not self._camera.open():
            self._show_camera_error()
        else:
            self._reset_preview_fps()
            self._set_live_mode()

    def _start_camera_scan(self) -> None:
        if self._camera_scan_future is not None:
            return
        excluded = frozenset({self._camera.current_index}) if self._camera.is_open else frozenset()
        self.camera_scan_button.setEnabled(False)
        self.camera_status_label.setText("利用可能なカメラを検索中…")
        self._camera_scan_future = self._camera_scan_executor.submit(
            discover_camera_indices,
            self.settings.camera.scan_max_index,
            excluded_indices=excluded,
        )

    def _collect_camera_scan_result(self) -> None:
        future = self._camera_scan_future
        if future is None or not future.done():
            return
        self._camera_scan_future = None
        self.camera_scan_button.setEnabled(True)
        try:
            indices = set(future.result())
            if self._camera.is_open:
                indices.add(self._camera.current_index)
            if not indices:
                indices.add(self.settings.camera.index)
            self._populate_camera_combo(sorted(indices), self._camera.current_index)
            self.camera_status_label.setText(f"{len(indices)}台のカメラを検出")
        except Exception:
            logger.exception("Camera discovery failed")
            self.camera_status_label.setText("カメラの検索に失敗しました（ログを確認）")

    def _populate_camera_combo(self, indices: list[int], selected_index: int) -> None:
        self._updating_camera_combo = True
        try:
            self.camera_combo.clear()
            selected_combo_index = 0
            for combo_index, camera_index in enumerate(indices):
                self.camera_combo.addItem(f"カメラ {camera_index}", camera_index)
                if camera_index == selected_index:
                    selected_combo_index = combo_index
            self.camera_combo.setCurrentIndex(selected_combo_index)
        finally:
            self._updating_camera_combo = False

    def _on_camera_selected(self, combo_index: int) -> None:
        if self._updating_camera_combo or combo_index < 0:
            return
        camera_index = self.camera_combo.itemData(combo_index)
        if not isinstance(camera_index, int) or camera_index == self._camera.current_index:
            return
        previous_index = self._camera.current_index
        self.camera_status_label.setText(f"カメラ {camera_index} に切り替え中…")
        logger.info(
            "Camera selection changed; previous_index=%d requested_index=%d",
            previous_index,
            camera_index,
        )
        self._reset_recognition()
        if self._camera.open(camera_index):
            self._reset_preview_fps()
            self._set_live_mode()
            self.camera_status_label.setText(f"カメラ {camera_index} を使用中")
            return

        logger.error("Selected camera could not be opened; index=%d", camera_index)
        restored = self._camera.open(previous_index)
        self._select_camera_combo_value(previous_index)
        if restored:
            self._reset_preview_fps()
            self._set_live_mode()
            self.camera_status_label.setText(
                f"カメラ {camera_index} を開けないため、カメラ {previous_index} に戻しました"
            )
        else:
            self._show_camera_error(camera_index)

    def _select_camera_combo_value(self, camera_index: int) -> None:
        for combo_index in range(self.camera_combo.count()):
            if self.camera_combo.itemData(combo_index) == camera_index:
                self._updating_camera_combo = True
                try:
                    self.camera_combo.setCurrentIndex(combo_index)
                finally:
                    self._updating_camera_combo = False
                return

    def _reset_preview_fps(self) -> None:
        self._preview_fps_window_started = time.monotonic()
        self._preview_fps_frames = 0
        self.preview_fps_label.setText("プレビュー: 計測中…")

    def _open_log_directory(self) -> None:
        if self._log_path is None:
            return
        logger.info("Opening log directory; path=%s", self._log_path.parent)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self._log_path.parent)))

    def _show_camera_error(self, camera_index: int | None = None) -> None:
        camera_index = self._camera.current_index if camera_index is None else camera_index
        logger.error("Camera is unavailable; index=%d", camera_index)
        self._set_mode(ScanMode.ERROR)
        self.preview.setText(
            f"カメラ {camera_index} を開けません。\n"
            "他のアプリが使用していないか確認し、再接続してください。"
        )

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802
        logger.info("Application close requested")
        self._timer.stop()
        self._watchdog_stop.set()
        self._camera.close()
        self._camera_scan_executor.shutdown(wait=False, cancel_futures=True)
        self._analysis_executor.shutdown(wait=False, cancel_futures=True)
        self._executor.shutdown(wait=False, cancel_futures=True)
        event.accept()
