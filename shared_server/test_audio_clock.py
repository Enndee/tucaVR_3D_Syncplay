import unittest

from audio_clock import (
    AudioClockFence,
    AudioClockObservation,
    AudioClockObservationError,
)


class AudioClockObservationTests(unittest.TestCase):
    def setUp(self):
        self.first = AudioClockObservation(4, 'fake-clock-A', 100, 1_000, 25)

    def test_observation_requires_explicit_nonnegative_fields_and_source(self):
        invalid = (
            (True, 'clock', 1, 1, 0),
            (0, 'clock', 1, 1, 0),
            (1, '', 1, 1, 0),
            (1, ' clock', 1, 1, 0),
            (1, 'clock', True, 1, 0),
            (1, 'clock', 1, -1, 0),
            (1, 'clock', 1, 1, -1),
        )
        for fields in invalid:
            with self.subTest(fields=fields):
                with self.assertRaises(AudioClockObservationError):
                    AudioClockObservation(*fields)

    def test_monotonic_samples_keep_explicit_uncertainty(self):
        fence = AudioClockFence(4, 'fake-clock-A')
        self.assertFalse(fence.is_usable(100, 0, 25))
        self.assertTrue(fence.observe(self.first))
        self.assertTrue(fence.is_usable(110, 10, 25))
        self.assertFalse(fence.is_usable(111, 10, 25))
        self.assertFalse(fence.is_usable(110, 10, 24))
        self.assertFalse(fence.is_usable(99, 10, 25))
        second = AudioClockObservation(4, 'fake-clock-A', 100, 1_000, 500)
        self.assertTrue(fence.observe(second))
        self.assertFalse(fence.is_usable(100, 10, 25))
        third = AudioClockObservation(4, 'fake-clock-A', 150, 1_050, 40)
        self.assertTrue(fence.observe(third))
        self.assertEqual(fence.last_sample, third)
        self.assertEqual(fence.last_sample.uncertainty_ns, 40)
        self.assertFalse(fence.is_usable(150, 0, 39))
        self.assertTrue(fence.is_usable(150, 0, 40))
        for bounds in ((True, 0, 1), (0, True, 1), (0, 0, False), (-1, 0, 0)):
            with self.subTest(bounds=bounds):
                with self.assertRaises(AudioClockObservationError):
                    fence.is_usable(*bounds)

    def test_old_generation_is_ignored_without_poisoning_active_clock(self):
        fence = AudioClockFence(4, 'fake-clock-A')
        self.assertTrue(fence.observe(self.first))
        stale = AudioClockObservation(3, 'fake-clock-A', 200, 2_000, 1)
        self.assertFalse(fence.observe(stale))
        self.assertFalse(fence.revoked)
        self.assertEqual(fence.last_sample, self.first)

    def test_boolean_generation_observation_revokes_instead_of_matching_integer(self):
        fence = AudioClockFence(1, 'fake-clock-A')
        fence.last_sample = AudioClockObservation(1, 'fake-clock-A', 1, 1, 0)
        malformed = object.__new__(AudioClockObservation)
        object.__setattr__(malformed, 'generation', True)
        object.__setattr__(malformed, 'source_id', 'fake-clock-A')
        object.__setattr__(malformed, 'sample_time_ns', 2)
        object.__setattr__(malformed, 'position_ns', 2)
        object.__setattr__(malformed, 'uncertainty_ns', 0)
        self.assertFalse(fence.observe(malformed))
        self.assertTrue(fence.revoked)
        self.assertIsNone(fence.last_sample)

    def test_source_change_or_time_regression_revokes(self):
        changed_source = AudioClockObservation(4, 'fake-clock-B', 110, 1_010, 10)
        time_regression = AudioClockObservation(4, 'fake-clock-A', 99, 1_010, 10)
        position_regression = AudioClockObservation(4, 'fake-clock-A', 110, 999, 10)
        for invalid in (changed_source, time_regression, position_regression, None):
            with self.subTest(invalid=invalid):
                fence = AudioClockFence(4, 'fake-clock-A')
                self.assertTrue(fence.observe(self.first))
                self.assertFalse(fence.observe(invalid))
                self.assertTrue(fence.revoked)
                self.assertIsNone(fence.last_sample)
                self.assertFalse(fence.observe(self.first))


if __name__ == '__main__':
    unittest.main()