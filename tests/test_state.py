import unittest

from tanker_watch.state import MatchingClassGate, PresenceGate


class PresenceGateTests(unittest.TestCase):
    def test_requires_consecutive_hits_and_only_alerts_once_per_visit(self) -> None:
        gate = PresenceGate(required_hits=3, clear_misses=2, cooldown_seconds=0)
        self.assertFalse(gate.observe(True, 0))
        self.assertFalse(gate.observe(True, 1))
        self.assertTrue(gate.observe(True, 2))
        self.assertFalse(gate.observe(True, 3))
        self.assertTrue(gate.active)

        self.assertFalse(gate.observe(False, 4))
        self.assertTrue(gate.active)
        self.assertFalse(gate.observe(False, 5))
        self.assertFalse(gate.active)

        self.assertFalse(gate.observe(True, 6))
        self.assertFalse(gate.observe(True, 7))
        self.assertTrue(gate.observe(True, 8))

    def test_single_miss_breaks_confirmation_streak(self) -> None:
        gate = PresenceGate(required_hits=2, clear_misses=2, cooldown_seconds=0)
        self.assertFalse(gate.observe(True, 0))
        self.assertFalse(gate.observe(False, 1))
        self.assertFalse(gate.observe(True, 2))
        self.assertTrue(gate.observe(True, 3))

    def test_cooldown_blocks_a_second_visit_temporarily(self) -> None:
        gate = PresenceGate(required_hits=1, clear_misses=1, cooldown_seconds=10)
        self.assertTrue(gate.observe(True, 0))
        self.assertFalse(gate.observe(False, 1))
        self.assertFalse(gate.observe(True, 5))
        self.assertFalse(gate.observe(False, 6))
        self.assertTrue(gate.observe(True, 10))

    def test_delivery_failure_rearms_after_short_delay(self) -> None:
        gate = PresenceGate(required_hits=1, clear_misses=5, cooldown_seconds=300)
        self.assertTrue(gate.observe(True, 0))
        gate.delivery_failed(0, retry_seconds=10)
        self.assertFalse(gate.observe(True, 9))
        self.assertTrue(gate.observe(True, 10))

    def test_delivery_failure_requires_a_fresh_confirmation_sequence(self) -> None:
        gate = PresenceGate(required_hits=2, clear_misses=1, cooldown_seconds=300)
        self.assertFalse(gate.observe(True, 0))
        self.assertTrue(gate.observe(True, 1))
        gate.delivery_failed(1, retry_seconds=0)
        self.assertEqual(gate.hit_streak, 0)
        self.assertFalse(gate.observe(True, 2))
        self.assertTrue(gate.observe(True, 3))


class MatchingClassGateTests(unittest.TestCase):
    def make_gate(self) -> MatchingClassGate:
        return MatchingClassGate(window_seconds=5, clear_misses=1, cooldown_seconds=0)

    def test_empty_frames_do_not_break_matching_window(self) -> None:
        gate = self.make_gate()
        self.assertIsNone(gate.observe(["fuel truck"], sequence=10, now=0))
        self.assertEqual(gate.hit_streak, 1)
        self.assertEqual(gate.pending_sequences, frozenset({10}))
        self.assertIsNone(gate.observe([], sequence=11, now=2))
        self.assertEqual(gate.hit_streak, 1)
        self.assertEqual(gate.pending_sequences, frozenset({10}))
        self.assertEqual(
            gate.observe(["fuel truck"], sequence=12, now=4),
            ("fuel truck", 10),
        )
        self.assertEqual(gate.pending_sequences, frozenset())

    def test_different_classes_do_not_confirm_each_other(self) -> None:
        gate = self.make_gate()
        self.assertIsNone(gate.observe(["fuel truck"], sequence=1, now=0))
        self.assertIsNone(gate.observe(["gas truck"], sequence=2, now=1))
        self.assertEqual(
            gate.observe(["fuel truck"], sequence=3, now=2),
            ("fuel truck", 1),
        )

    def test_first_detection_expires_after_five_seconds(self) -> None:
        gate = self.make_gate()
        self.assertIsNone(gate.observe(["fuel truck"], sequence=1, now=0))
        self.assertIsNone(gate.observe(["fuel truck"], sequence=2, now=5.1))
        self.assertEqual(
            gate.observe(["fuel truck"], sequence=3, now=6),
            ("fuel truck", 2),
        )

    def test_same_frame_cannot_confirm_itself(self) -> None:
        gate = self.make_gate()
        self.assertIsNone(gate.observe(["fuel truck"], sequence=7, now=0))
        self.assertIsNone(gate.observe(["fuel truck"], sequence=7, now=1))


if __name__ == "__main__":
    unittest.main()
