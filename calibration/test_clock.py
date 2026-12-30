import unittest

from calibration.clock import Exchange, PathBounds, estimate, report


class FakeMonotonic:
    def __init__(self, epoch=0):
        self.now = epoch

    def read(self):
        return self.now

    def advance(self, duration):
        if duration < 0:
            raise ValueError("monotonic clock cannot go backwards")
        self.now += duration


def synthetic(offset, forward, processing, reverse):
    local, server = FakeMonotonic(1000), FakeMonotonic(1000 + offset)
    t1 = local.read()
    local.advance(forward)
    server.advance(forward)
    t2 = server.read()
    local.advance(processing)
    server.advance(processing)
    t3 = server.read()
    local.advance(reverse)
    server.advance(reverse)
    return Exchange(t1, t2, t3, local.read())


class ClockTests(unittest.TestCase):
    def test_symmetric_and_server_processing(self):
        result = estimate(synthetic(-300, 20, 100, 20))
        self.assertEqual((result.offset_ns, result.delay_ns), (-300, 40))
        self.assertEqual((result.lower_ns, result.upper_ns, result.uncertainty_ns),
                         (-320, -280, 20))

    def test_asymmetry_and_bounds(self):
        exchange = synthetic(500, 40, 7, 10)
        result = estimate(exchange)
        self.assertEqual((result.offset_ns, result.lower_ns, result.upper_ns),
                         (515, 490, 540))
        bounded = estimate(exchange, PathBounds(35, 45), PathBounds(5, 15))
        self.assertEqual((bounded.lower_ns, bounded.upper_ns), (495, 505))
        self.assertEqual(bounded.uncertainty_ns, 20)
        with self.assertRaises(ValueError):
            estimate(exchange, PathBounds(0, 1), PathBounds(0, 1))

    def test_half_nanosecond_and_large_epoch(self):
        base = 10**18
        result = estimate(Exchange(base, base + 11, base + 11, base + 3))
        self.assertEqual(result.offset_twice_ns, 19)
        self.assertEqual(result.offset_ns, 9.5)

    def test_report_resists_rtt_outlier(self):
        samples = [synthetic(100, n, 3, n) for n in (10, 11, 12, 5000)]
        summary = report(samples)
        self.assertEqual(summary.count, 4)
        self.assertEqual(summary.selected.exchange, samples[0])
        self.assertEqual(summary.median_delay_ns, 23)
        self.assertEqual(summary.median_absolute_deviation_ns, 2)

    def test_invalid_data(self):
        for sample in (Exchange  (10, 0, 0, 9), Exchange(0, 2, 1, 3),
                       Exchange(0, 0, 10, 5), Exchange(0., 0, 0, 1),
                       Exchange(True, 0, 0, 1)):
            with self.subTest(sample=sample), self.assertRaises(ValueError):
                estimate(sample)
        with self.assertRaises(ValueError):
            report([])
        with self.assertRaises(ValueError):
            PathBounds(2, 1)
        with self.assertRaises(ValueError):
            FakeMonotonic().advance(-1)


if __name__ == '__main__':
    unittest.main()