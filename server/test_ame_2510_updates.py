import time
import types
import unittest

from core.utils.stream_gate import GateStream, strip_control_tags
from core.utils.autonomous_explorer import is_quiet_hours


class TestAme2510TagSanitization(unittest.TestCase):
    def parse(self, chunks):
        g = GateStream(True)
        return "".join(g.feed(c) for c in chunks) + g.finish(), g

    def test_malformed_leading_tags_stripped_and_parsed(self):
        cases = [
            ("轻快|confident] Got it", "Got it", "轻快", "confident"),
            ("轻快|happy] Awesome!", "Awesome!", "轻快", "happy"),
            ("T:轻快|cool] Let's roll, Boss!", "Let's roll, Boss!", "轻快", "cool"),
            ("[轻快|winking] Nice try.", "Nice try.", "轻快", "winking"),
            ("压抑|sad] Hey, I'm right here.", "Hey, I'm right here.", "压抑", "sad"),
        ]
        for raw, expected_text, expected_scene, expected_emo in cases:
            for cut in range(len(raw) + 1):
                out, gate = self.parse([raw[:cut], raw[cut:]])
                self.assertEqual(out.lstrip(), expected_text, (raw, cut))
                self.assertEqual(gate.scene, expected_scene, (raw, cut))
                self.assertEqual(gate.emotion, expected_emo, (raw, cut))
            out_char, gate_char = self.parse(list(raw))
            self.assertEqual(out_char.lstrip(), expected_text, raw)
            self.assertEqual(gate_char.scene, expected_scene, raw)
            self.assertEqual(gate_char.emotion, expected_emo, raw)

    def test_strip_control_tags_hard_sanitizer(self):
        self.assertEqual(strip_control_tags("轻快|confident] Got it"), "Got it")
        self.assertEqual(strip_control_tags("T:轻快|happy] Awesome!"), "Awesome!")
        self.assertEqual(strip_control_tags("[T:轻快|cool] Yo Boss!"), "Yo Boss!")
        self.assertEqual(strip_control_tags("Hey [T:轻快|happy] Boss"), "Hey  Boss")
        self.assertEqual(strip_control_tags("Normal English sentence."), "Normal English sentence.")


class TestAme2510QuietHours(unittest.TestCase):
    def _mk_time(self, hour, minute):
        return types.SimpleNamespace(tm_hour=hour, tm_min=minute)

    def test_quiet_hours_minute_boundaries(self):
        # Quiet: 00:00 - 06:59
        self.assertTrue(is_quiet_hours(self._mk_time(0, 0)))
        self.assertTrue(is_quiet_hours(self._mk_time(6, 59)))
        # Active: 07:00 - 07:59
        self.assertFalse(is_quiet_hours(self._mk_time(7, 0)))
        self.assertFalse(is_quiet_hours(self._mk_time(7, 59)))
        # Quiet: 08:00 - 17:29
        self.assertTrue(is_quiet_hours(self._mk_time(8, 0)))
        self.assertTrue(is_quiet_hours(self._mk_time(12, 30)))
        self.assertTrue(is_quiet_hours(self._mk_time(17, 29)))
        # Active: 17:30 - 23:59
        self.assertFalse(is_quiet_hours(self._mk_time(17, 30)))
        self.assertFalse(is_quiet_hours(self._mk_time(21, 15)))
        self.assertFalse(is_quiet_hours(self._mk_time(23, 59)))


if __name__ == "__main__":
    unittest.main()
