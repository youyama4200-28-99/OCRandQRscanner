import json
import tempfile
import unittest
from pathlib import Path

from smartscan.config import AppSettings, load_settings


class ConfigTests(unittest.TestCase):
    def test_defaults_when_file_is_missing(self) -> None:
        self.assertEqual(load_settings(Path("missing-settings.json")), AppSettings())

    def test_partial_settings_keep_section_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            path.write_text(json.dumps({"camera": {"index": 2}}), encoding="utf-8")
            settings = load_settings(path)
        self.assertEqual(settings.camera.index, 2)
        self.assertEqual(settings.camera.width, 1280)
        self.assertEqual(settings.camera.scan_max_index, 5)
        self.assertEqual(settings.recognition.ocr_cpu_threads, 4)
        self.assertIs(settings.recognition.qr_scan_multiple, False)
        self.assertEqual(settings.ui.preview_max_width, 640)

    def test_qr_scan_multiple_accepts_only_json_booleans(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            for value in (True, False, "true", 0, 1, None, [], {}):
                with self.subTest(value=value):
                    data = {"recognition": {"qr_scan_multiple": value}}
                    path.write_text(json.dumps(data), encoding="utf-8")
                    if isinstance(value, bool):
                        self.assertIs(load_settings(path).recognition.qr_scan_multiple, value)
                    else:
                        with self.assertRaisesRegex(ValueError, "recognition.qr_scan_multiple"):
                            load_settings(path)

    def test_unknown_setting_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            path.write_text(json.dumps({"camera": {"unknown": 1}}), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Unknown settings"):
                load_settings(path)


if __name__ == "__main__":
    unittest.main()
