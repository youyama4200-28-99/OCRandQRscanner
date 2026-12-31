import os
import time
import unittest
from concurrent.futures import Future
from functools import partial
from queue import Empty, Queue
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
from PySide6.QtWidgets import QApplication, QPushButton

from smartscan.camera import Camera
from smartscan.config import AppSettings, CameraSettings, RecognitionSettings
from smartscan.models import RecognitionResult, RecognizedItem, ScanMode
from smartscan.ui.main_window import MainWindow


class FakeCamera:
    def __init__(self) -> None:
        self.current_index = 0
        self.is_open = False
        self.emit_frames = True
        self.opens = []
        self.unavailable = set()
        self.shade = 20

    def open(self, index=None) -> bool:
        index = self.current_index if index is None else index
        self.opens.append(index)
        self.is_open = index not in self.unavailable
        if self.is_open:
            self.current_index = index
        return self.is_open

    def read(self):
        if not self.is_open or not self.emit_frames:
            return False, None
        return True, np.full((16, 16, 3), self.shade, dtype=np.uint8)

    def close(self) -> None:
        self.is_open = False

    def discard_pending_frame(self) -> None:
        pass


class DeferredExecutor:
    def __init__(self) -> None:
        self.jobs = []

    def submit(self, function, *args, **kwargs):
        future = Future()
        future.set_running_or_notify_cancel()
        self.jobs.append((future, partial(function, *args, **kwargs)))
        return future

    def run_latest(self) -> None:
        future, run = self.jobs[-1]
        future.set_result(run())

    def shutdown(self, **kwargs) -> None:
        pass


def detected(text: str) -> RecognitionResult:
    return RecognitionResult((RecognizedItem(text, 0.75, ((4, 4), (11, 4), (11, 11), (4, 11))),))


class MainWindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        with patch.dict(os.environ, {"QT_QPA_PLATFORM": "offscreen"}):
            cls.application = QApplication.instance() or QApplication([])
        if cls.application.platformName() != "offscreen":
            raise unittest.SkipTest("Qt clipboard tests require the offscreen platform")

    def setUp(self) -> None:
        self.now = 100.0
        self.camera = FakeCamera()
        self.discovery = DeferredExecutor()
        self.analysis = DeferredExecutor()
        self.ocr = DeferredExecutor()
        self.gate = Mock(
            score=Mock(return_value=0.5), info=SimpleNamespace(execution_devices=("CPU",))
        )
        self.qr = Mock(recognize=Mock(return_value=RecognitionResult()))
        self.discover = Mock(return_value=(0, 1))
        patcher = patch.multiple(
            "smartscan.ui.main_window",
            Camera=Mock(side_effect=lambda settings: self.camera),
            QrEngine=Mock(return_value=self.qr),
            OpenVinoTextGate=Mock(return_value=self.gate),
            ProcessPoolExecutor=Mock(return_value=self.ocr),
            ThreadPoolExecutor=Mock(side_effect=(self.discovery, self.analysis)),
            discover_camera_indices=self.discover,
            time=SimpleNamespace(monotonic=lambda: self.now, perf_counter=time.perf_counter),
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.clipboard = self.application.clipboard()
        self.clipboard.setText("既存のクリップボード")
        self.addCleanup(self.clipboard.clear)

    def open_window(self) -> None:
        self.window = MainWindow(
            AppSettings(
                recognition=RecognitionSettings(text_score_threshold=0.0, qr_hold_seconds=30.0)
            )
        )
        self.addCleanup(self.window.close)
        self.window._timer.stop()
        self.discovery.run_latest()

    def tick(self, advance: float = 0.0) -> None:
        self.now += advance
        self.window._timer.timeout.emit()

    def click(self, text: str) -> None:
        buttons = self.window.findChildren(QPushButton)
        button = next(button for button in buttons if button.text() == text)
        button.click()

    def preview_pixel(self) -> tuple[int, int, int]:
        pixmap = self.window.preview.pixmap()
        color = pixmap.toImage().pixelColor(pixmap.width() // 4, pixmap.height() // 4)
        return color.red(), color.green(), color.blue()

    def start_ocr(self) -> Future:
        self.tick()
        self.assertEqual(len(self.ocr.jobs), 0)
        self.analysis.run_latest()
        self.tick()
        self.assertEqual(len(self.ocr.jobs), 1)
        return self.ocr.jobs[-1][0]

    def test_pause_preserves_preview_and_camera_controls_and_resets_qr_hold(self) -> None:
        self.open_window()
        self.qr.recognize.return_value = detected("合成QR")
        self.tick()
        self.analysis.run_latest()
        self.tick()
        self.assertEqual(self.window.mode_label.text(), ScanMode.QR.value)
        self.assertEqual(len(self.ocr.jobs), 0)
        self.assertNotEqual(self.preview_pixel(), (20, 20, 20))
        old_result = self.window.result_box.toPlainText()

        self.click("認識を一時停止")
        self.assertEqual(self.window.mode_label.text(), ScanMode.PAUSED.value)
        self.assertEqual(self.window.score_label.text(), "文字スコア: --")
        self.camera.shade = 44
        self.tick(5.0)
        self.assertEqual(self.preview_pixel(), (44, 44, 44))
        self.assertRegex(self.window.preview_fps_label.text(), r"\d+\.\d fps$")
        self.assertEqual(self.window.result_box.toPlainText(), old_result)

        self.window.camera_scan_button.click()
        self.assertFalse(self.window.camera_scan_button.isEnabled())
        self.discovery.run_latest()
        self.tick()
        self.discover.assert_called_with(5, excluded_indices=frozenset({0}))
        self.assertTrue(self.window.camera_scan_button.isEnabled())
        self.window.camera_combo.setCurrentIndex(self.window.camera_combo.findData(1))
        self.click("カメラを再接続")
        self.tick()
        self.assertEqual(self.camera.opens, [0, 1, 1])
        self.assertEqual(self.window.mode_label.text(), ScanMode.PAUSED.value)
        self.assertEqual(self.window.result_box.toPlainText(), old_result)
        self.assertEqual((len(self.analysis.jobs), len(self.ocr.jobs)), (1, 0))
        self.qr.recognize.assert_called_once()
        self.gate.score.assert_called_once()

        self.click("認識を再開")
        self.qr.recognize.return_value = RecognitionResult()
        self.tick()
        self.assertEqual(self.window.mode_label.text(), ScanMode.SEARCHING.value)
        self.assertEqual(len(self.ocr.jobs), 0)
        self.analysis.run_latest()
        self.tick()
        self.assertEqual(self.window.mode_label.text(), ScanMode.OCR.value)
        self.assertEqual(len(self.ocr.jobs), 1)

    def test_analysis_completed_after_resume_cannot_publish_old_qr_or_score(self) -> None:
        self.open_window()
        self.tick()
        stale = self.analysis.jobs[-1][0]
        self.click("認識を一時停止")
        self.click("認識を再開")
        self.tick(0.5)
        self.assertEqual(len(self.analysis.jobs), 1)
        stale.set_result((detected("旧QR"), 0.75))
        self.tick()
        self.assertEqual(self.window.result_box.toPlainText(), "")
        self.assertEqual(self.window.score_label.text(), "文字スコア: --")
        self.assertEqual(self.preview_pixel(), (20, 20, 20))
        self.assertEqual(len(self.ocr.jobs), 0)

        self.qr.recognize.return_value = detected("新QR")
        self.analysis.run_latest()
        self.tick()
        self.assertIn("新QR", self.window.result_box.toPlainText())
        self.assertEqual(self.window.score_label.text(), "文字スコア: 0.5000")
        self.assertEqual(len(self.ocr.jobs), 0)

    def test_analysis_failure_from_camera_round_trip_does_not_disable_gate(self) -> None:
        self.open_window()
        self.tick()
        stale = self.analysis.jobs[-1][0]
        self.window.camera_combo.setCurrentIndex(self.window.camera_combo.findData(1))
        self.window.camera_combo.setCurrentIndex(self.window.camera_combo.findData(0))
        self.assertEqual(self.camera.opens, [0, 1, 0])
        stale.set_exception(RuntimeError("old gate failure"))
        self.tick()
        self.assertNotIn("old gate failure", self.window.engine_label.text())
        self.assertEqual(self.window.score_label.text(), "文字スコア: --")
        self.analysis.run_latest()
        self.tick()
        self.gate.score.assert_called_once()
        self.assertEqual(self.window.score_label.text(), "文字スコア: 0.5000")

    def test_ocr_completed_while_paused_does_not_undo_clear_and_sets_cooldown(self) -> None:
        self.open_window()
        self.start_ocr().set_result(detected("表示済みOCR"))
        self.tick()
        self.assertIn("表示済みOCR", self.window.result_box.toPlainText())
        self.tick(3.0)
        self.analysis.run_latest()
        self.tick()
        self.assertEqual(len(self.ocr.jobs), 2)
        stale = self.ocr.jobs[-1][0]
        self.click("認識を一時停止")
        self.click("クリア")
        self.tick(10.0)
        self.assertFalse(stale.done())
        stale.set_result(detected("旧OCR"))
        self.tick()
        self.assertEqual(self.window.result_box.toPlainText(), "")
        self.assertEqual(self.preview_pixel(), (20, 20, 20))
        self.assertNotIn("認識中", self.window.engine_label.text())

        self.click("認識を再開")
        self.tick()
        self.analysis.run_latest()
        self.tick(2.0)
        self.assertEqual(len(self.ocr.jobs), 2)
        self.assertEqual(self.window.result_box.toPlainText(), "")
        self.tick(1.0)
        self.assertEqual(len(self.ocr.jobs), 3)
        self.assertEqual(self.clipboard.text(), "既存のクリップボード")

    def test_ocr_error_after_same_camera_reconnect_is_drained_without_overlap(self) -> None:
        self.open_window()
        stale = self.start_ocr()
        self.click("カメラを再接続")
        self.assertEqual(self.camera.opens, [0, 0])
        self.tick(10.0)
        self.analysis.run_latest()
        self.tick()
        self.assertEqual(len(self.ocr.jobs), 1)
        self.assertNotIn("認識中", self.window.engine_label.text())

        stale.set_exception(RuntimeError("old OCR failure"))
        self.tick()
        self.assertNotIn("old OCR failure", self.window.engine_label.text())
        self.assertEqual(len(self.ocr.jobs), 1)
        self.tick(3.0)
        self.assertEqual(len(self.ocr.jobs), 2)
        self.ocr.jobs[-1][0].set_exception(RuntimeError("new OCR failure"))
        with self.assertLogs("smartscan.ui", level="ERROR"):
            self.tick()
        self.assertIn("new OCR failure", self.window.engine_label.text())

    def test_late_ocr_after_qr_hold_cannot_replace_qr_and_still_sets_cooldown(self) -> None:
        self.open_window()
        self.click("認識を一時停止")
        self.click("認識を再開")
        earlier_ocr = self.start_ocr()
        self.qr.recognize.return_value = detected("新しいQR")
        self.tick(0.125)
        self.analysis.run_latest()
        self.tick()
        self.assertEqual(self.window.mode_label.text(), ScanMode.QR.value)
        self.assertNotIn("認識中", self.window.engine_label.text())

        self.qr.recognize.return_value = RecognitionResult()
        self.tick(0.125)
        self.analysis.run_latest()
        self.tick()
        self.assertEqual(self.window.mode_label.text(), ScanMode.QR.value)
        self.tick(31.0)
        self.assertEqual(self.window.mode_label.text(), ScanMode.OCR.value)
        self.assertEqual(len(self.ocr.jobs), 1)

        self.camera.emit_frames = False
        earlier_ocr.set_result(detected("古いOCR"))
        self.tick()
        self.assertIn("新しいQR", self.window.result_box.toPlainText())
        self.camera.emit_frames = True
        self.tick(2.0)
        self.assertEqual(len(self.ocr.jobs), 1)
        self.tick(1.0)
        self.assertEqual(len(self.ocr.jobs), 2)
        self.click("認識を一時停止")
        self.click("コピー")
        self.assertIn("新しいQR", self.clipboard.text())

    def test_qr_wins_when_both_jobs_complete_without_a_new_preview_frame(self) -> None:
        self.open_window()
        earlier_ocr = self.start_ocr()
        self.qr.recognize.return_value = detected("同じ周期のQR")
        self.tick(0.125)
        self.analysis.run_latest()
        earlier_ocr.set_result(detected("古いOCR"))
        self.camera.emit_frames = False

        updates = []
        result_box = self.window.result_box
        result_box.textChanged.connect(lambda: updates.append(result_box.toPlainText()))
        self.tick()
        self.assertEqual(updates, ["[QR]  信頼度 75.0%\n\n同じ周期のQR"])
        self.assertEqual(self.window.mode_label.text(), ScanMode.QR.value)
        self.camera.emit_frames = True
        self.click("クリア")
        self.tick()
        self.assertEqual(result_box.toPlainText(), "")
        self.assertEqual(len(self.analysis.jobs), 2)

    def test_ocr_polygon_cannot_return_during_qr_hold(self) -> None:
        self.open_window()
        self.start_ocr().set_result(detected("枠付きOCR"))
        self.tick()
        self.assertNotEqual(self.preview_pixel(), (20, 20, 20))

        self.qr.recognize.return_value = RecognitionResult((RecognizedItem("QR", 1.0),))
        self.tick(0.125)
        self.analysis.run_latest()
        self.tick()
        self.assertEqual(self.window.mode_label.text(), ScanMode.QR.value)

        self.qr.recognize.return_value = RecognitionResult()
        self.tick(0.125)
        self.analysis.run_latest()
        self.tick()
        self.assertEqual(self.window.mode_label.text(), ScanMode.QR.value)
        self.assertEqual(self.preview_pixel(), (20, 20, 20))

    def test_copy_buttons_preserve_formatted_display_and_original_text(self) -> None:
        self.open_window()
        self.click("コピー")
        self.click("本文をコピー")
        self.assertEqual(self.clipboard.text(), "既存のクリップボード")

        body = "  [OCR]  信頼度 100.0%\n\n日本語\u00a0と QR\r\n最後の行  \n"
        self.start_ocr().set_result(detected(body))
        self.tick()
        self.assertNotEqual(self.preview_pixel(), (20, 20, 20))
        self.assertEqual(self.clipboard.text(), "既存のクリップボード")
        self.click("コピー")
        displayed_body = body.replace("\u00a0", " ").replace("\r\n", "\n")
        self.assertEqual(self.clipboard.text(), f"[OCR]  信頼度 75.0%\n\n{displayed_body}")
        self.click("本文をコピー")
        self.assertEqual(self.clipboard.text(), body)

        self.click("認識を一時停止")
        self.click("クリア")
        self.assertEqual(self.window.result_box.toPlainText(), "")
        self.click("コピー")
        self.click("本文をコピー")
        self.click("認識を再開")
        self.tick()
        self.assertEqual(self.preview_pixel(), (20, 20, 20))
        self.assertEqual(len(self.ocr.jobs), 1)
        self.assertEqual(self.clipboard.text(), body)

    def test_pause_does_not_hide_camera_failure(self) -> None:
        self.open_window()
        self.camera.unavailable.add(0)
        with self.assertLogs("smartscan.ui", level="ERROR"):
            self.click("カメラを再接続")
        for button in ("認識を一時停止", "認識を再開"):
            self.click(button)
            self.tick()
            self.assertEqual(self.window.mode_label.text(), ScanMode.ERROR.value)
            self.assertIn("カメラ 0 を開けません", self.window.preview.text())
        self.assertEqual((len(self.analysis.jobs), len(self.ocr.jobs)), (0, 0))

    def test_resume_skips_a_captured_frame_waiting_for_the_paused_preview(self) -> None:
        upcoming = Queue()
        published = Queue()
        frame = None

        def read_capture():
            nonlocal frame
            if frame is not None:
                published.put(frame)
            try:
                frame = upcoming.get(timeout=0.02)
            except Empty:
                frame = None
            return frame is not None, frame

        capture = Mock(
            read=Mock(side_effect=read_capture),
            isOpened=Mock(return_value=True),
            get=Mock(return_value=0.0),
        )
        self.camera = Camera(CameraSettings())
        with patch("smartscan.camera._open_capture", return_value=(capture, "MSMF")):
            self.open_window()
        self.click("認識を一時停止")
        paused_frame = np.full((16, 16, 3), 99, dtype=np.uint8)
        upcoming.put(paused_frame)
        self.assertIs(published.get(timeout=2.0), paused_frame)

        self.click("認識を再開")
        self.tick()
        self.assertEqual(len(self.analysis.jobs), 0)
        resumed_frame = np.full((16, 16, 3), 44, dtype=np.uint8)
        upcoming.put(resumed_frame)
        self.assertIs(published.get(timeout=2.0), resumed_frame)
        self.tick()
        self.analysis.run_latest()
        self.qr.recognize.assert_called_once()
        np.testing.assert_array_equal(self.qr.recognize.call_args.args[0], resumed_frame)

    def test_matching_text_updates_changed_header_and_full_copy(self) -> None:
        self.open_window()
        body = "共通の本文"
        self.start_ocr().set_result(detected(body))
        self.tick()
        self.assertEqual(self.window.result_box.toPlainText(), f"[OCR]  信頼度 75.0%\n\n{body}")
        same_body = RecognitionResult((RecognizedItem(body, 1.0),))
        self.tick(3.0)
        self.analysis.run_latest()
        self.ocr.jobs[-1][0].set_result(same_body)
        self.tick()
        self.assertEqual(self.window.result_box.toPlainText(), f"[OCR]  信頼度 100.0%\n\n{body}")
        self.click("認識を一時停止")
        self.click("認識を再開")

        self.qr.recognize.return_value = same_body
        self.tick()
        self.analysis.run_latest()
        updated = Mock()
        self.window.result_box.textChanged.connect(updated)
        self.tick()
        self.tick()
        updated.assert_called_once()
        self.click("コピー")
        self.assertEqual(self.clipboard.text(), f"[QR]  信頼度 100.0%\n\n{body}")
        self.click("本文をコピー")
        self.assertEqual(self.clipboard.text(), body)
