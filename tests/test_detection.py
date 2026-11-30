"""Detection rules without a model: predict() returns prepared boxes."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

import detection_core
from detection_core import DetectionCore, activity_hold_seconds

NAMES = {0: "person", 2: "car"}


class Core(DetectionCore):
    def __init__(self, **config):
        self._init_detection(config)
        self._names = NAMES
        self._model = self
        self.boxes, self.events, self.activity = [], [], []

    def predict(self, _frame, **_options):
        return [SimpleNamespace(boxes=[
            SimpleNamespace(cls=[cls], conf=[0.9], xyxy=[np.array([x, 10, x + 20, 40])])
            for cls, x in self.boxes])]

    def _emit_detected(self, result):
        self.events.append(result.label)

    def _emit_activity(self, camera_id):
        self.activity.append(camera_id)

    def show(self, *boxes):
        """Analyzes one picture; True if it reports activity."""
        self.boxes, before = boxes, len(self.activity)
        self._analyze_frame(1, "Garden", np.zeros((60, 200, 3), np.uint8))
        return len(self.activity) > before


class ActivityTests(unittest.TestCase):
    def test_activity_goes_on_while_events_are_blocked(self):
        core = Core()
        self.assertFalse(core.show((0, 10)))  # stable_frames is 2
        for _ in range(10):
            self.assertTrue(core.show((0, 10)))
        self.assertEqual(core.events, ["person"])

    def test_a_long_visit_does_not_outweigh_empty_pictures(self):
        core = Core()
        for _ in range(20):
            core.show((0, 10))
        self.assertFalse(core.show())
        self.assertFalse(core.show())
        self.assertFalse(core.show((0, 10)))

    def test_only_moving_vehicles_count(self):
        core = Core()
        for _ in range(5):
            self.assertFalse(core.show((2, 10)))
        self.assertFalse(core.show((2, 40)))
        self.assertTrue(core.show((2, 70)))
        self.assertFalse(core.show((2, 70)))

    def test_events_follow_the_cooldowns_as_before(self):
        core = Core(cooldown_seconds=60, event_suppress_seconds=30)
        with patch("detection_core.time.monotonic") as clock:
            for now in range(1000, 1100):
                clock.return_value = float(now)
                core.show((0, 10))
        self.assertEqual(core.events, ["person", "person"])

    def test_other_classes_are_ignored(self):
        core = Core(classes=["car"])
        self.assertFalse(core.show((0, 10)) or core.show((0, 10)))

    def test_old_activity_is_forgotten_with_the_stream(self):
        core = Core()
        core.show((0, 10))
        self.assertTrue(core.show((0, 10)))  # the event; the next one is blocked
        core._latest_frames[1] = ("Garden", None, -10.0)
        core._next_frame()
        self.assertFalse(core.show((0, 10)))

    def test_hold_is_longer_than_the_analysis_interval(self):
        self.assertEqual(activity_hold_seconds({}), 5.0)
        self.assertEqual(activity_hold_seconds({"analysis_fps_per_camera": 0.2}), 12.5)


class InstallTests(unittest.TestCase):
    def test_torch_is_only_installed_from_the_cpu_index(self):
        commands = []
        with tempfile.TemporaryDirectory() as folder, \
                patch.object(detection_core, "_has_detection_dependencies", side_effect=[False, False, True]), \
                patch.object(detection_core, "detection_runtime_dir", return_value=Path(folder)), \
                patch.object(detection_core, "_add_detection_runtime_to_path"), \
                patch.object(detection_core.sys, "platform", "linux"), \
                patch.object(detection_core, "_run_pip", side_effect=commands.append):
            detection_core.ensure_detection_dependencies()
        for command in commands:
            text = " ".join(command)
            if "ultralytics" in text:
                self.assertIn("--no-deps", command)
            elif "torch" in text:
                self.assertIn("https://download.pytorch.org/whl/cpu", command)
        self.assertEqual(sum("torch>=2.2.0" in command for command in commands), 1)
        self.assertTrue(any("ultralytics-thop>=2.2.4" in command for command in commands))


if __name__ == "__main__":
    unittest.main()
