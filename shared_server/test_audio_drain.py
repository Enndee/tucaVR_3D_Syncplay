import unittest

from audio_drain import DeviceDrainFence


class DeviceDrainFenceTests(unittest.TestCase):
    def setUp(self):
        self.fence = DeviceDrainFence(7, 100)
        self.assertTrue(self.fence.begin_drain(7, 1_000, 9_600))

    def test_only_backend_clean_stop_completion_reports_drain(self):
        self.assertEqual(self.fence.backend_drained(7, 1_010), 'drained')
        self.assertEqual(self.fence.backend_drained(7, 1_020), 'drained')

    def test_stale_generation_cannot_complete_or_abort_current_fence(self):
        self.assertEqual(self.fence.backend_drained(6, 1_010), 'pending')
        self.assertEqual(self.fence.abort(6), 'pending')
        self.assertEqual(self.fence.backend_drained(7, 1_020), 'drained')

    def test_timeout_and_invalid_observation_quarantine_not_drain(self):
        self.assertEqual(self.fence.timeout(7, 1_101), 'quarantined')
        other = DeviceDrainFence(8, 100)
        other.begin_drain(8, 2_000, 100)
        self.assertEqual(other.backend_drained(8, 1_999), 'quarantined')

    def test_missing_final_submission_quarantines(self):
        other = DeviceDrainFence(8, 100)
        other.begin_drain(8, 2_000, 100)
        other.final_submitted_frame = None
        self.assertEqual(other.backend_drained(8, 2_001), 'quarantined')

    def test_abort_is_terminal_and_never_reports_drained(self):
        self.assertEqual(self.fence.abort(7), 'aborted')
        self.assertEqual(self.fence.backend_drained(7, 1_010), 'aborted')

    def test_input_validation_and_monotonic_submission(self):
        for args in ((0, 1), (True, 1), (1, 0), (1, True)):
            with self.assertRaises(ValueError):
                DeviceDrainFence(*args)
        self.assertFalse(DeviceDrainFence(8, 10).begin_drain(7, 0, 1))
        for args in ((8, -1, 1), (8, True, 1), (8, 0, -1), (8, 0, True)):
            other = DeviceDrainFence(8, 10)
            self.assertFalse(other.begin_drain(*args))
            self.assertEqual(other.state, 'quarantined')

    def test_final_submission_is_frozen_at_drain_boundary(self):
        with self.assertRaises(RuntimeError):
            self.fence.begin_drain(7, 1_001, 10_000)
        self.assertEqual(self.fence.final_submitted_frame, 9_600)
        self.assertEqual(self.fence.backend_drained(7, 1_010), 'drained')


if __name__ == '__main__':
    unittest.main()