from __future__ import annotations

from typing import Any

import cv2
import numpy as np

from ..models import Polygon, RecognitionResult, RecognizedItem


class QrEngine:
    def __init__(self, *, max_width: int | None = None, scan_multiple: bool = False) -> None:
        self._detector = cv2.QRCodeDetector()
        self.max_width = max_width
        self.scan_multiple = scan_multiple

    @staticmethod
    def _polygon(points: Any) -> Polygon:
        if points is None:
            return ()
        return tuple((round(x), round(y)) for x, y in points)

    @staticmethod
    def _scaled_corners(points: Any, *, scale_x: float, scale_y: float) -> Polygon:
        corners = np.asarray(points)
        if corners.shape != (4, 2) or not np.isfinite(corners).all():
            return ()
        return tuple((round(x / scale_x), round(y / scale_y)) for x, y in corners)

    @staticmethod
    def _reading_order(items: list[RecognizedItem]) -> tuple[RecognizedItem, ...]:
        positions = []
        for item in items:
            xs, ys = zip(*item.polygon, strict=True)
            top, bottom = min(ys), max(ys)
            positions.append(((top + bottom) / 2, (min(xs) + max(xs)) / 2, bottom - top, item))
        positions.sort(key=lambda entry: (entry[0], entry[1], entry[3].polygon, entry[3].text))

        ordered = []
        while positions:
            anchor_y, _, anchor_height, _ = positions[0]
            row = []
            remaining = []
            for entry in positions:
                y, _, height, _ = entry
                if y - anchor_y <= min(anchor_height, height) / 2:
                    row.append(entry)
                else:
                    remaining.append(entry)
            row.sort(key=lambda entry: (entry[1], entry[0], entry[3].polygon, entry[3].text))
            ordered.extend(item for _, _, _, item in row)
            positions = remaining
        return tuple(ordered)

    def _recognize_multiple(
        self, sample: Any, *, scale_x: float, scale_y: float
    ) -> RecognitionResult:
        decode = getattr(self._detector, "detectAndDecodeMulti", None)
        if decode is None:
            return RecognitionResult()
        try:
            found, texts, polygons, _ = decode(sample)
        except (cv2.error, UnicodeDecodeError):
            return RecognitionResult()
        if not found or polygons is None or len(texts) != len(polygons):
            return RecognitionResult()

        items = []
        for text, points in zip(texts, polygons, strict=True):
            if not text.strip():
                continue
            corners = self._scaled_corners(points, scale_x=scale_x, scale_y=scale_y)
            if corners:
                items.append(RecognizedItem(text, 1.0, corners))
        return RecognitionResult(self._reading_order(items))

    def recognize(self, frame: Any) -> RecognitionResult:
        sample = frame
        scale_x = scale_y = 1.0
        if self.max_width and frame.shape[1] > self.max_width:
            scale_x = self.max_width / frame.shape[1]
            sample = cv2.resize(
                frame,
                (self.max_width, max(1, round(frame.shape[0] * scale_x))),
                interpolation=cv2.INTER_AREA,
            )
            scale_y = sample.shape[0] / frame.shape[0]
        if self.scan_multiple:
            result = self._recognize_multiple(sample, scale_x=scale_x, scale_y=scale_y)
            if result.items:
                return result
        try:
            text, points, _ = self._detector.detectAndDecode(sample)
            if not text or (self.scan_multiple and not text.strip()):
                return RecognitionResult()
            polygon = points[0] if points is not None and len(points) == 1 else points
            if self.scan_multiple:
                scaled_polygon = self._scaled_corners(polygon, scale_x=scale_x, scale_y=scale_y)
                if not scaled_polygon:
                    return RecognitionResult()
            else:
                scaled_polygon = tuple(
                    (round(x / scale_x), round(y / scale_x)) for x, y in self._polygon(polygon)
                )
            return RecognitionResult((RecognizedItem(text, 1.0, scaled_polygon),))
        except (cv2.error, UnicodeDecodeError):
            return RecognitionResult()
