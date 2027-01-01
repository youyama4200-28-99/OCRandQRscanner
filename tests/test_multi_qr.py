import itertools
import os
import tempfile
import time
import unittest
from concurrent.futures import Future
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import cv2
import numpy as np
from PySide6.QtWidgets import QApplication

from smartscan.config import load_settings
from smartscan.engines.qr import QrEngine
from smartscan.models import Polygon, ScanMode
from smartscan.ui.main_window import MainWindow


def rectangle(x: int, y: int, half_width: int, half_height: int) -> Polygon:
    return (
        (x - half_width, y - half_height),
        (x + half_width, y - half_height),
        (x + half_width, y + half_height),
        (x - half_width, y + half_height),
    )


def generated_scene() -> tuple[np.ndarray, list[str], list[tuple[int, int, int, int]]]:
    encoder = cv2.QRCodeEncoder_create()
    frame = np.full((720, 1280), 255, dtype=np.uint8)
    expected_bounds = []
    expected_texts = []
    for index, (x, y) in enumerate(((180, 24), (788, 24), (180, 384), (788, 384))):
        payload = f"SCAN-{index}"
        tile = cv2.resize(
            encoder.encode(payload), None, fx=12, fy=12, interpolation=cv2.INTER_NEAREST
        )
        height, width = tile.shape
        frame[y : y + height, x : x + width] = tile
        ys, xs = np.where(tile == 0)
        bounds = (x + int(min(xs)), y + int(min(ys)), x + int(max(xs)), y + int(max(ys)))
        expected_bounds.append(bounds)
        expected_texts.append(payload)
    return frame, expected_texts, expected_bounds


class MultiQrTests(unittest.TestCase):
    def setUp(self) -> None:
        self.detector = Mock(spec=["detectAndDecode", "detectAndDecodeMulti"])
        self.frame = np.zeros((101, 321), dtype=np.uint8)
        self.single_polygon = rectangle(50, 30, 10, 10)
        self.detector.detectAndDecode.return_value = "single", [self.single_polygon], None

    def make_engine(self, **kwargs: Any) -> QrEngine:
        with patch("smartscan.engines.qr.cv2.QRCodeDetector", return_value=self.detector):
            return QrEngine(**kwargs)

    def test_default_and_false_only_use_single_detection(self) -> None:
        for engine in (self.make_engine(), self.make_engine(scan_multiple=False)):
            result = engine.recognize(self.frame)
            self.assertEqual(result.text, "single")
            self.assertEqual(result.items[0].polygon, self.single_polygon)
        self.detector.detectAndDecodeMulti.assert_not_called()
        self.assertEqual(self.detector.detectAndDecode.call_count, 2)

    def test_skewed_rows_are_independent_of_detector_order(self) -> None:
        entries = (
            ("upper-right", rectangle(110, 30, 10, 20)),
            ("lower-short", rectangle(50, 37, 7, 5)),
            ("upper-left", rectangle(14, 40, 6, 20)),
            ("upper-middle", rectangle(63, 50, 8, 20)),
        )
        expected = (entries[2], entries[3], entries[0], entries[1])
        engine = self.make_engine(scan_multiple=True)
        for order in itertools.permutations(entries):
            with self.subTest(order=[text for text, _ in order]):
                texts, polygons = zip(*order, strict=True)
                self.detector.detectAndDecodeMulti.return_value = True, texts, polygons, ()
                result = engine.recognize(self.frame)
                items = tuple((item.text, item.polygon) for item in result.items)
                self.assertEqual(items, expected)
        self.detector.detectAndDecode.assert_not_called()

    def test_skips_invalid_payloads_and_keeps_duplicate_text_and_its_positions(self) -> None:
        left = rectangle(30, 25, 9, 9)
        middle = rectangle(90, 25, 9, 9)
        right = rectangle(120, 25, 9, 9)
        payload = "  exact text\nsecond line\t"
        texts = ("duplicate", "", payload, " \t\n", "duplicate")
        polygons = (right, rectangle(60, 25, 9, 9), middle, rectangle(30, 55, 9, 9), left)
        self.detector.detectAndDecodeMulti.return_value = True, texts, polygons, ()
        result = self.make_engine(scan_multiple=True).recognize(self.frame)
        self.assertEqual(result.text, f"duplicate\n{payload}\nduplicate")
        self.assertEqual(tuple(item.polygon for item in result.items), (left, middle, right))
        self.detector.detectAndDecode.assert_not_called()

    def test_tied_positions_use_a_deterministic_order(self) -> None:
        first = rectangle(100, 40, 12, 8)
        second = rectangle(100, 40, 10, 10)
        self.detector.detectAndDecodeMulti.return_value = (
            True,
            ("B", "C", "A"),
            (first, second, first),
            (),
        )
        result = self.make_engine(scan_multiple=True).recognize(self.frame)
        self.assertEqual(result.text, "A\nB\nC")

    def test_incomplete_or_nonfinite_corners_do_not_displace_a_valid_pair(self) -> None:
        valid = self.single_polygon
        nonfinite = np.asarray(valid, dtype=np.float32)
        nonfinite[0, 0] = np.nan
        self.detector.detectAndDecodeMulti.return_value = (
            True,
            ("incomplete", "valid", "nonfinite"),
            (valid[:2], valid, nonfinite),
            (),
        )
        result = self.make_engine(scan_multiple=True).recognize(self.frame)
        self.assertEqual(result.text, "valid")
        self.assertEqual(result.items[0].polygon, valid)
        self.detector.detectAndDecode.assert_not_called()

    def test_unavailable_multi_api_uses_single_detection(self) -> None:
        self.detector = Mock(spec=["detectAndDecode"])
        self.detector.detectAndDecode.return_value = "single", [self.single_polygon], None
        result = self.make_engine(scan_multiple=True).recognize(self.frame)
        self.assertEqual(result.text, "single")
        self.detector.detectAndDecode.assert_called_once_with(self.frame)

    def test_failed_multi_detection_reuses_the_resized_image_for_single_detection(self) -> None:
        engine = self.make_engine(max_width=160, scan_multiple=True)
        errors = (cv2.error("failed"), UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid"))
        outcomes = (
            (False, (), None, ()),
            (True, ("", " \n"), (self.single_polygon, self.single_polygon), ()),
            (True, ("decoded", ""), (self.single_polygon,), ()),
        )
        for outcome in (*outcomes, *errors):
            with self.subTest(outcome=outcome):
                self.detector.reset_mock()
                multi = self.detector.detectAndDecodeMulti
                multi.side_effect = outcome if isinstance(outcome, Exception) else None
                multi.return_value = outcome
                result = engine.recognize(self.frame)
                self.assertEqual(result.text, "single")
                self.assertEqual(
                    result.items[0].polygon, ((80, 40), (120, 40), (120, 81), (80, 81))
                )
                multi.assert_called_once()
                self.detector.detectAndDecode.assert_called_once()
                sample = multi.call_args.args[0]
                self.assertEqual(sample.shape, (50, 160))
                self.assertIs(self.detector.detectAndDecode.call_args.args[0], sample)

    def test_returns_no_result_if_single_fallback_is_blank_or_raises_a_decode_error(self) -> None:
        self.detector.detectAndDecodeMulti.return_value = False, (), None, ()
        engine = self.make_engine(scan_multiple=True)
        self.detector.detectAndDecode.return_value = " \t\n", [self.single_polygon], None
        self.assertEqual(engine.recognize(self.frame).items, ())
        for error in (cv2.error("failed"), UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid")):
            with self.subTest(error=error):
                self.detector.detectAndDecode.side_effect = error
                self.assertEqual(engine.recognize(self.frame).items, ())

    def test_returns_no_result_if_single_fallback_has_nonfinite_corners(self) -> None:
        self.detector.detectAndDecodeMulti.return_value = False, (), None, ()
        engine = self.make_engine(scan_multiple=True)
        for value in (np.nan, np.inf):
            with self.subTest(value=value):
                polygon = np.asarray(self.single_polygon, dtype=np.float32)
                polygon[0, 0] = value
                self.detector.detectAndDecode.return_value = "single", [polygon], None
                self.assertEqual(engine.recognize(self.frame).items, ())

    @unittest.skipUnless(hasattr(cv2, "QRCodeEncoder_create"), "OpenCV QR encoder unavailable")
    def test_four_generated_codes_round_trip_with_downscaled_scan(self) -> None:
        frame, expected_texts, expected_bounds = generated_scene()
        result = QrEngine(max_width=640, scan_multiple=True).recognize(frame)
        self.assertEqual(result.text, "\n".join(expected_texts))
        self.assertEqual(len(result.items), len(expected_bounds))
        for item, bounds in zip(result.items, expected_bounds, strict=True):
            with self.subTest(text=item.text):
                xs, ys = zip(*item.polygon, strict=True)
                np.testing.assert_allclose((min(xs), min(ys), max(xs), max(ys)), bounds, atol=4)


class MultiQrWindowTests(unittest.TestCase):
    @unittest.skipUnless(hasattr(cv2, "QRCodeEncoder_create"), "OpenCV QR encoder unavailable")
    def test_loaded_multi_setting_displays_all_codes(self) -> None:
        with patch.dict(os.environ, {"QT_QPA_PLATFORM": "offscreen"}):
            application = QApplication.instance() or QApplication([])
        if application.platformName() != "offscreen":
            self.skipTest("Synthetic QR preview test requires the offscreen platform")

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            path.write_text('{"recognition": {"qr_scan_multiple": true}}', encoding="utf-8")
            settings = load_settings(path)
        scene, expected_texts, _ = generated_scene()
        frame = cv2.cvtColor(scene, cv2.COLOR_GRAY2BGR)
        camera = Mock(current_index=0, is_open=True)
        camera.open.return_value = True
        camera.read.side_effect = lambda: (True, frame.copy())
        expected_text = "\n".join(expected_texts)

        with (
            patch("smartscan.ui.main_window.Camera", return_value=camera),
            patch("smartscan.ui.main_window.discover_camera_indices", return_value=()),
            patch("smartscan.ui.main_window.OpenVinoTextGate") as gate,
            patch("smartscan.ui.main_window.ProcessPoolExecutor") as ocr,
            patch.object(
                cv2, "VideoCapture", side_effect=AssertionError("Real camera access")
            ) as capture,
            self.assertNoLogs("smartscan.ui", level="ERROR"),
        ):
            gate.return_value.info.execution_devices = ("CPU",)
            gate.return_value.score.return_value = 1.0
            ocr.return_value.submit.return_value = Future()
            window = MainWindow(settings)
            try:
                window._timer.stop()
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    window._timer.timeout.emit()
                    _, _, text = window.result_box.toPlainText().partition("\n\n")
                    if text == expected_text and window.mode_label.text() == ScanMode.QR.value:
                        break
                    time.sleep(0.01)
                _, _, text = window.result_box.toPlainText().partition("\n\n")
                self.assertEqual(text, expected_text)
                self.assertEqual(window.mode_label.text(), ScanMode.QR.value)
                ocr.return_value.submit.assert_not_called()
                capture.assert_not_called()
            finally:
                window.close()


if __name__ == "__main__":
    unittest.main()
