"""YOLO-based UI object detection on desktop screenshots."""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, List, Optional, Tuple, Union

import cv2
import numpy as np
import pyautogui

default_logger = logging.getLogger("raincollector.vision")

BBox = Tuple[int, int, int, int]
DetectionMap = Dict[str, Union[BBox, List[BBox]]]


class DetectionModel:
    """YOLOv8 wrapper providing async screenshot capture and UI element lookup."""

    def __init__(self, model_path: str, logger_instance: Optional[logging.Logger] = None) -> None:
        from ultralytics import YOLO

        self._model = YOLO(model_path)
        self.names = getattr(self._model, "names", {})
        self.logger = logger_instance or default_logger
        self.confidence_threshold = 0.7

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return self._model(*args, **kwargs)

    def _detect_sync(self, grayscale: bool = False) -> DetectionMap:
        detections, _ = self._detect_with_conf_sync(grayscale)
        return detections

    def _detect_with_conf_sync(self, grayscale: bool = False) -> Tuple[DetectionMap, Dict[str, float]]:
        frame = self._capture_screenshot_sync(grayscale)
        results = self._model(frame, verbose=False)
        detection_dict: DetectionMap = {}
        max_conf: Dict[str, float] = {}

        for result in results:
            for box in result.boxes:
                confidence = float(box.conf[0])
                if confidence <= self.confidence_threshold:
                    continue
                class_id = int(box.cls[0])
                x1, y1, x2, y2 = box.xyxy[0].tolist()
                coords: BBox = (int(x1), int(y1), int(x2 - x1), int(y2 - y1))
                label = self.names[class_id] if self.names else str(class_id)

                if confidence > max_conf.get(label, 0.0):
                    max_conf[label] = confidence

                if label not in detection_dict:
                    detection_dict[label] = coords
                else:
                    existing = detection_dict[label]
                    if isinstance(existing, tuple):
                        detection_dict[label] = [existing, coords]
                    else:
                        existing.append(coords)

        return detection_dict, max_conf

    async def detect_objects(self, grayscale: bool = False) -> DetectionMap:
        """Capture a full-screen screenshot and run YOLO inference off the event loop."""
        try:
            return await asyncio.to_thread(self._detect_sync, grayscale)
        except Exception as exc:
            self.logger.error("Object detection failed: %s", exc)
            return {}

    async def detect_objects_with_confidence(
        self, grayscale: bool = False
    ) -> Tuple[DetectionMap, Dict[str, float]]:
        """Capture a screenshot and return both detections and peak confidence per label."""
        try:
            return await asyncio.to_thread(self._detect_with_conf_sync, grayscale)
        except Exception as exc:
            self.logger.error("Object detection failed: %s", exc)
            return {}, {}

    async def find_target(self, target_name: str) -> Optional[Tuple[int, int]]:
        """Locate the first detected instance of target_name and return its center coordinates."""
        detections = await self.detect_objects()
        if target_name not in detections:
            return None
        coords = detections[target_name]
        if isinstance(coords, list):
            coords = coords[0]
        x, y, width, height = coords
        return (x + width // 2, y + height // 2)

    def _capture_screenshot_sync(self, grayscale: bool = False) -> np.ndarray:
        image = pyautogui.screenshot()
        frame = np.array(image)
        frame = cv2.cvtColor(frame, cv2.COLOR_RGB2BGR)
        if grayscale:
            frame = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        return frame

    async def capture_screenshot(self, grayscale: bool = False) -> np.ndarray:
        """Capture a full-screen BGR (or grayscale) screenshot asynchronously."""
        return await asyncio.to_thread(self._capture_screenshot_sync, grayscale)
