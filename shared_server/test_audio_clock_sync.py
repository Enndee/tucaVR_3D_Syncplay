import unittest
from fractions import Fraction

from audio_clock_sync import (
    ClockExchangeEstimate,
    ClockExchangeError,
    estimate_clock_exchange,
    select_clock_estimate,
    select_roster_clock_estimates,
    select_clock_estimate_server_time,
    select_roster_clock_estimates_server_time,
    candidate_local_deadline_window_ns,
)


class ClockExchangeTests(unittest.TestCase):
    CLIENT_CLOCK = 'client-A'
    SERVER_CLOCK = 'server-A'

    def exchange(self, *timestamps, client_clock_id=None, server_clock_id=None):
        return estimate_clock_exchange(
            *timestamps,
            client_clock_id=(self.CLIENT_CLOCK if client_clock_id is None else client_clock_id),
            server_clock_id=(self.SERVER_CLOCK if server_clock_id is None else server_clock_id))

    def select(self, estimates, **bounds):
        return select_clock_estimate(
            estimates, client_clock_id=self.CLIENT_CLOCK,
            server_clock_id=self.SERVER_CLOCK, **bounds)

    def test_zero_offset_with_symmetric_transit_delays(self):
        estimate = self.exchange(100, 110, 110, 120)
        self.assertEqual(estimate.server_minus_client_offset_twice_ns, 0)
        self.assertEqual(estimate.corrected_round_trip_ns, 20)
        self.assertEqual(estimate.uncertainty_twice_ns, 20)

    def test_positive_and_negative_offset_keep_half_nanosecond_precision(self):
        ahead = self.exchange(100, 125, 125, 120)
        self.assertEqual(ahead.server_minus_client_offset_twice_ns, 30)
        self.assertEqual(ahead.corrected_round_trip_ns, 20)
        self.assertEqual(ahead.uncertainty_twice_ns, 20)

        behind = self.exchange(100, 105, 105, 130)
        self.assertEqual(behind.server_minus_client_offset_twice_ns, -20)
        self.assertEqual(behind.corrected_round_trip_ns, 30)
        self.assertEqual(behind.uncertainty_twice_ns, 30)

    def test_internal_processing_time_is_removed_from_round_trip(self):
        estimate = self.exchange(1_000, 1_120, 1_150, 1_300)
        self.assertEqual(estimate.corrected_round_trip_ns, 270)
        self.assertEqual(estimate.server_minus_client_offset_twice_ns, -30)
        self.assertEqual(estimate.server_sample_ns, 1_150)

    def test_server_time_roster_selection_uses_server_domain_not_client_epochs(self):
        client_a = ClockExchangeEstimate(
            200, 4, 4, 1_000, 'client-A', self.SERVER_CLOCK, 990)
        client_b = ClockExchangeEstimate(
            202, 6, 6, 9_000_000_000, 'client-B', self.SERVER_CLOCK, 1_000)
        selected = select_roster_clock_estimates_server_time(
            [client_a, client_b], client_clock_ids=('client-A', 'client-B'),
            server_clock_id=self.SERVER_CLOCK, now_server_ns=1_000,
            max_age_ns=20, max_uncertainty_twice_ns=10,
            max_offset_deviation_twice_ns=10)
        self.assertEqual(selected, {'client-A': client_a, 'client-B': client_b})

    def test_server_time_roster_selection_rejects_missing_stale_and_future_samples(self):
        current = ClockExchangeEstimate(
            200, 4, 4, 9_000_000_000, 'client-A', self.SERVER_CLOCK, 990)
        missing = ClockExchangeEstimate(
            202, 6, 6, 20, 'client-B', self.SERVER_CLOCK)
        stale = ClockExchangeEstimate(
            202, 6, 6, 20, 'client-B', self.SERVER_CLOCK, 899)
        future = ClockExchangeEstimate(
            202, 6, 6, 20, 'client-B', self.SERVER_CLOCK, 1_001)

        def select(second, *, now=1_000):
            return select_roster_clock_estimates_server_time(
                [current, second], client_clock_ids=('client-A', 'client-B'),
                server_clock_id=self.SERVER_CLOCK, now_server_ns=now,
                max_age_ns=100, max_uncertainty_twice_ns=10,
                max_offset_deviation_twice_ns=10)

        self.assertIsNone(select(missing))
        self.assertIsNone(select(stale))
        self.assertIsNone(select(future))
        boundary = ClockExchangeEstimate(
            202, 6, 6, 20, 'client-B', self.SERVER_CLOCK, 900)
        self.assertIsNotNone(select(boundary))

    def test_server_time_roster_selection_rejects_invalid_bounds_and_timestamp(self):
        for sample_ns in (True, -1):
            with self.subTest(sample_ns=sample_ns):
                with self.assertRaises(ClockExchangeError):
                    ClockExchangeEstimate(
                        0, 0, 0, 0, 'client-A', self.SERVER_CLOCK, sample_ns)
        sample = ClockExchangeEstimate(
            0, 0, 0, 10, 'client-A', self.SERVER_CLOCK, 10)
        for now in (True, -1):
            with self.subTest(now=now):
                with self.assertRaises(ClockExchangeError):
                    select_roster_clock_estimates_server_time(
                        [sample], client_clock_ids=('client-A', 'client-B'),
                        server_clock_id=self.SERVER_CLOCK, now_server_ns=now,
                        max_age_ns=10, max_uncertainty_twice_ns=10,
                        max_offset_deviation_twice_ns=10)

    def test_server_time_single_client_selector_uses_exact_median(self):
        base = 1 << 60
        lower = ClockExchangeEstimate(
            base, 0, 0, 9_000_000_000, 'client-A', self.SERVER_CLOCK, 990)
        upper = ClockExchangeEstimate(
            base + 2, 0, 0, 1, 'client-A', self.SERVER_CLOCK, 1_000)
        bounds = dict(now_server_ns=1_000, max_age_ns=10,
                      max_uncertainty_twice_ns=0,
                      client_clock_id='client-A', server_clock_id=self.SERVER_CLOCK)
        self.assertIsNone(select_clock_estimate_server_time(
            [lower, upper], max_offset_deviation_twice_ns=0, **bounds))
        self.assertIs(select_clock_estimate_server_time(
            [lower, upper], max_offset_deviation_twice_ns=1, **bounds), upper)

    def test_server_time_selector_matches_fraction_oracle_and_uses_newest_tie_break(self):
        for base in (1 << 60, -(1 << 60)):
            for count in range(1, 9):
                offsets = [base + ((index * index * 7 + index * 3) % 13 - 6)
                           for index in range(count)]
                samples = [ClockExchangeEstimate(
                    offset, index % 3, index % 3, 9_000_000_000 + index,
                    self.CLIENT_CLOCK, self.SERVER_CLOCK, 100 + index)
                    for index, offset in enumerate(offsets)]
                ordered = sorted(offsets)
                median = (Fraction(ordered[count // 2]) if count % 2 else
                          Fraction(sum(ordered[count // 2 - 1:count // 2 + 1]), 2))
                for tolerance in range(4):
                    eligible = [item for item in samples
                                if abs(Fraction(item.server_minus_client_offset_twice_ns)
                                       - median) <= tolerance]
                    expected = (min(eligible, key=lambda item: (
                        item.uncertainty_twice_ns, -item.server_sample_ns))
                        if eligible else None)
                    actual = select_clock_estimate_server_time(
                        samples, now_server_ns=200, max_age_ns=200,
                        max_uncertainty_twice_ns=2,
                        max_offset_deviation_twice_ns=tolerance,
                        client_clock_id=self.CLIENT_CLOCK,
                        server_clock_id=self.SERVER_CLOCK)
                    with self.subTest(base=base, count=count, tolerance=tolerance):
                        self.assertIs(actual, expected)

        older = ClockExchangeEstimate(100, 2, 2, 10, self.CLIENT_CLOCK,
                                      self.SERVER_CLOCK, 190)
        newer = ClockExchangeEstimate(100, 2, 2, 11, self.CLIENT_CLOCK,
                                      self.SERVER_CLOCK, 199)
        self.assertIs(select_clock_estimate_server_time(
            [older, newer], now_server_ns=200, max_age_ns=10,
            max_uncertainty_twice_ns=2, max_offset_deviation_twice_ns=0,
            client_clock_id=self.CLIENT_CLOCK,
            server_clock_id=self.SERVER_CLOCK), newer)

    def test_invalid_or_regressing_local_timestamps_are_rejected(self):
        invalid = (
            (True, 0, 0, 1),
            (-1, 0, 0, 1),
            (2, 1, 1, 0),
            (0, 2, 1, 1),
            (1, 2, 3, 0),
        )
        for timestamps in invalid:
            with self.subTest(timestamps=timestamps):
                with self.assertRaises(ClockExchangeError):
                    self.exchange(*timestamps)

    def test_selection_requires_explicit_bounds_and_filters_stale_uncertain_outliers(self):
        stale = ClockExchangeEstimate(0, 0, 0, 1, self.CLIENT_CLOCK, self.SERVER_CLOCK)
        good = ClockExchangeEstimate(100, 4, 4, 22, self.CLIENT_CLOCK, self.SERVER_CLOCK)
        nearby = ClockExchangeEstimate(102, 6, 6, 21, self.CLIENT_CLOCK, self.SERVER_CLOCK)
        uncertain = ClockExchangeEstimate(101, 200, 200, 22, self.CLIENT_CLOCK, self.SERVER_CLOCK)
        outlier = ClockExchangeEstimate(1_000, 4, 4, 22, self.CLIENT_CLOCK, self.SERVER_CLOCK)
        other_domain = ClockExchangeEstimate(101, 0, 0, 22, 'client-B', self.SERVER_CLOCK)
        selected = self.select(
            [stale, good, nearby, uncertain, outlier, other_domain], now_ns=22, max_age_ns=20,
            max_uncertainty_twice_ns=20, max_offset_deviation_twice_ns=4)
        self.assertIs(selected, good)

    def test_selection_returns_none_without_quality_candidates_and_rejects_bad_bounds(self):
        sample = ClockExchangeEstimate(100, 4, 4, 22, self.CLIENT_CLOCK, self.SERVER_CLOCK)
        self.assertIsNone(self.select(
            [sample], now_ns=22, max_age_ns=20,
            max_uncertainty_twice_ns=3, max_offset_deviation_twice_ns=0))
        self.assertIs(self.select(
            [sample], now_ns=22, max_age_ns=20,
            max_uncertainty_twice_ns=4, max_offset_deviation_twice_ns=0), sample)
        for bounds in ((True, 1, 1, 1), (1, False, 1, 1),
                       (1, 1, -1, 1), (1, 1, 1, True)):
            with self.subTest(bounds=bounds):
                with self.assertRaises(ClockExchangeError):
                    self.select([sample], now_ns=bounds[0],
                                          max_age_ns=bounds[1],
                                          max_uncertainty_twice_ns=bounds[2],
                                          max_offset_deviation_twice_ns=bounds[3])

    def test_even_sample_median_is_exact_for_large_positive_and_negative_offsets(self):
        base = 1 << 60
        for offset in (base, -base):
            with self.subTest(offset=offset):
                lower = ClockExchangeEstimate(
                    offset, 0, 0, 100, self.CLIENT_CLOCK, self.SERVER_CLOCK)
                upper = ClockExchangeEstimate(
                    offset + 2, 0, 0, 101, self.CLIENT_CLOCK, self.SERVER_CLOCK)
                self.assertIsNone(self.select(
                    [lower, upper], now_ns=101, max_age_ns=10,
                    max_uncertainty_twice_ns=0,
                    max_offset_deviation_twice_ns=0))

    def test_even_sample_median_includes_exact_integer_deviation_boundary(self):
        lower = ClockExchangeEstimate(
            1 << 60, 0, 0, 100, self.CLIENT_CLOCK, self.SERVER_CLOCK)
        upper = ClockExchangeEstimate(
            (1 << 60) + 2, 0, 0, 101, self.CLIENT_CLOCK, self.SERVER_CLOCK)
        self.assertIs(self.select(
            [lower, upper], now_ns=101, max_age_ns=10,
            max_uncertainty_twice_ns=0,
            max_offset_deviation_twice_ns=1), upper)

    def test_production_selector_matches_fraction_oracle_at_large_offsets(self):
        for base in (1 << 60, -(1 << 60)):
            for count in range(1, 9):
                offsets = [base + ((index * index * 7 + index * 3) % 13 - 6)
                           for index in range(count)]
                estimates = [ClockExchangeEstimate(
                    offset, index % 3, index % 3, 100 + index,
                    self.CLIENT_CLOCK, self.SERVER_CLOCK)
                    for index, offset in enumerate(offsets)]
                median = (Fraction(sorted(offsets)[count // 2]) if count % 2 else
                          Fraction(sum(sorted(offsets)[count // 2 - 1:
                                                        count // 2 + 1]), 2))
                for tolerance in range(4):
                    with self.subTest(base=base, count=count, tolerance=tolerance):
                        candidates = [item for item in estimates
                                      if abs(Fraction(
                                          item.server_minus_client_offset_twice_ns)
                                             - median) <= tolerance]
                        expected = (min(candidates, key=lambda item: (
                            item.uncertainty_twice_ns, -item.client_receive_ns))
                            if candidates else None)
                        actual = self.select(
                            estimates, now_ns=200, max_age_ns=100,
                            max_uncertainty_twice_ns=2,
                            max_offset_deviation_twice_ns=tolerance)
                        self.assertIs(actual, expected)


    def test_roster_selection_requires_two_fresh_candidates_in_exact_clock_domains(self):
        client_b = ClockExchangeEstimate(202, 6, 6, 22, 'client-B', self.SERVER_CLOCK)
        client_a = ClockExchangeEstimate(200, 4, 4, 22, self.CLIENT_CLOCK, self.SERVER_CLOCK)
        stale_b = ClockExchangeEstimate(201, 0, 0, 1, 'client-B', self.SERVER_CLOCK)
        wrong_server = ClockExchangeEstimate(200, 0, 0, 22, 'client-A', 'server-B')
        selected = select_roster_clock_estimates(
            [client_b, client_a, stale_b, wrong_server],
            client_clock_ids=('client-B', self.CLIENT_CLOCK),
            server_clock_id=self.SERVER_CLOCK, now_ns=22, max_age_ns=20,
            max_uncertainty_twice_ns=10, max_offset_deviation_twice_ns=10)
        self.assertEqual(selected, {'client-A': client_a, 'client-B': client_b})

        self.assertIsNone(select_roster_clock_estimates(
            [client_a, stale_b], client_clock_ids=('client-A', 'client-B'),
            server_clock_id=self.SERVER_CLOCK, now_ns=22, max_age_ns=20,
            max_uncertainty_twice_ns=10, max_offset_deviation_twice_ns=10))

    def test_roster_selection_rejects_roster_other_than_two_distinct_clock_ids(self):
        for roster in ((), ('client-A',), ('client-A', 'client-A'),
                       ('client-A', 'client-B', 'client-C'), ('client-A', '')):
            with self.subTest(roster=roster):
                with self.assertRaises(ClockExchangeError):
                    select_roster_clock_estimates(
                        [], client_clock_ids=roster, server_clock_id=self.SERVER_CLOCK,
                        now_ns=22, max_age_ns=20,
                        max_uncertainty_twice_ns=10, max_offset_deviation_twice_ns=10)

    def test_server_deadline_conversion_is_bounded_domain_checked_and_rounds_outward(self):
        estimate = self.exchange(100, 125, 125, 120)
        selected = ClockExchangeEstimate(
            estimate.server_minus_client_offset_twice_ns,
            estimate.corrected_round_trip_ns,
            estimate.uncertainty_twice_ns,
            estimate.client_receive_ns,
            self.CLIENT_CLOCK,
            self.SERVER_CLOCK,
            estimate.server_sample_ns)
        self.assertEqual(
            candidate_local_deadline_window_ns(
                selected, client_clock_id=self.CLIENT_CLOCK,
                server_clock_id=self.SERVER_CLOCK, server_deadline_ns=1_000,
                now_server_ns=130, max_sample_age_ns=20,
                max_total_uncertainty_twice_ns=20, max_relative_drift_ppb=0),
            (975, 995))
        self.assertIsNone(candidate_local_deadline_window_ns(
            selected, client_clock_id=self.CLIENT_CLOCK,
            server_clock_id=self.SERVER_CLOCK, server_deadline_ns=130,
            now_server_ns=130, max_sample_age_ns=20,
            max_total_uncertainty_twice_ns=20, max_relative_drift_ppb=0))
        self.assertIsNone(candidate_local_deadline_window_ns(
            selected, client_clock_id=self.CLIENT_CLOCK,
            server_clock_id='server-restarted', server_deadline_ns=1_000,
            now_server_ns=130, max_sample_age_ns=20,
            max_total_uncertainty_twice_ns=20, max_relative_drift_ppb=0))
        self.assertIsNone(candidate_local_deadline_window_ns(
            selected, client_clock_id=self.CLIENT_CLOCK,
            server_clock_id=self.SERVER_CLOCK, server_deadline_ns=1_000,
            now_server_ns=151, max_sample_age_ns=20,
            max_total_uncertainty_twice_ns=20, max_relative_drift_ppb=0))
        self.assertIsNone(candidate_local_deadline_window_ns(
            selected, client_clock_id=self.CLIENT_CLOCK,
            server_clock_id=self.SERVER_CLOCK, server_deadline_ns=1_000,
            now_server_ns=130, max_sample_age_ns=20,
            max_total_uncertainty_twice_ns=19, max_relative_drift_ppb=0))
        self.assertEqual(
            candidate_local_deadline_window_ns(
                selected, client_clock_id=self.CLIENT_CLOCK,
                server_clock_id=self.SERVER_CLOCK, server_deadline_ns=1_000,
                now_server_ns=130, max_sample_age_ns=20,
                max_total_uncertainty_twice_ns=22, max_relative_drift_ppb=1_000_000),
            (974, 996))
        self.assertIsNone(candidate_local_deadline_window_ns(
            selected, client_clock_id=self.CLIENT_CLOCK,
            server_clock_id=self.SERVER_CLOCK, server_deadline_ns=1_000,
            now_server_ns=130, max_sample_age_ns=20,
            max_total_uncertainty_twice_ns=20, max_relative_drift_ppb=1_000_000))
        self.assertEqual(
            candidate_local_deadline_window_ns(
                selected, client_clock_id=self.CLIENT_CLOCK,
                server_clock_id=self.SERVER_CLOCK, server_deadline_ns=1_000,
                now_server_ns=130, max_sample_age_ns=20,
                max_total_uncertainty_twice_ns=22, max_relative_drift_ppb=1),
            (974, 996))
        with self.assertRaises(ClockExchangeError):
            candidate_local_deadline_window_ns(
                selected, client_clock_id=self.CLIENT_CLOCK,
                server_clock_id=self.SERVER_CLOCK, server_deadline_ns=True,
                now_server_ns=130, max_sample_age_ns=20,
                max_total_uncertainty_twice_ns=20, max_relative_drift_ppb=0)
        with self.assertRaises(ClockExchangeError):
            candidate_local_deadline_window_ns(
                selected, client_clock_id=self.CLIENT_CLOCK,
                server_clock_id=self.SERVER_CLOCK, server_deadline_ns=1_000,
                now_server_ns=130, max_sample_age_ns=20,
                max_total_uncertainty_twice_ns=20, max_relative_drift_ppb=-1)
        near_limit = ClockExchangeEstimate(
            -2, 0, 0, 1, self.CLIENT_CLOCK, self.SERVER_CLOCK, 1)
        self.assertIsNone(candidate_local_deadline_window_ns(
            near_limit, client_clock_id=self.CLIENT_CLOCK,
            server_clock_id=self.SERVER_CLOCK, server_deadline_ns=(1 << 63) - 1,
            now_server_ns=1, max_sample_age_ns=0,
            max_total_uncertainty_twice_ns=0, max_relative_drift_ppb=0))

    def test_estimate_requires_explicit_clock_identities(self):
        for client_id, server_id in (('', 'server'), ('client', ' ')):
            with self.subTest(client_id=client_id, server_id=server_id):
                with self.assertRaises(ClockExchangeError):
                    self.exchange(1, 2, 2, 3, client_clock_id=client_id,
                                  server_clock_id=server_id)
        with self.assertRaises(ClockExchangeError):
            estimate_clock_exchange(1, 2, 2, 3, client_clock_id=None,
                                    server_clock_id=self.SERVER_CLOCK)

    def test_candidate_constructor_rejects_malformed_quality_and_identity(self):
        valid = (0, 4, 4, 22, self.CLIENT_CLOCK, self.SERVER_CLOCK)
        invalid = (
            (True, 4, 4, 22, self.CLIENT_CLOCK, self.SERVER_CLOCK),
            (0, -4, 3, 22, self.CLIENT_CLOCK, self.SERVER_CLOCK),
            (0, 4, -4, 22, self.CLIENT_CLOCK, self.SERVER_CLOCK),
            (0, 4, 4, -1, self.CLIENT_CLOCK, self.SERVER_CLOCK),
            (0, 4, 3, 22, self.CLIENT_CLOCK, self.SERVER_CLOCK),
            (0, 4, 4, 22, '', self.SERVER_CLOCK),
            (0, 4, 4, 22, self.CLIENT_CLOCK, ' '),
        )
        self.assertIsInstance(ClockExchangeEstimate(*valid), ClockExchangeEstimate)
        negative_corrected = ClockExchangeEstimate(
            0, -4, 4, 22, self.CLIENT_CLOCK, self.SERVER_CLOCK)
        self.assertEqual(negative_corrected.uncertainty_twice_ns, 4)
        for values in invalid:
            with self.subTest(values=values):
                with self.assertRaises(ClockExchangeError):
                    ClockExchangeEstimate(*values)

    def test_synthetic_offset_jitter_and_drift_stay_within_reported_uncertainty(self):
        base_offset_ns = 8_000_000
        drift_ppm = 250
        forward_delays_ns = (500_000, 3_000_000, 1_500_000, 4_000_000)
        reverse_delays_ns = (2_500_000, 700_000, 3_500_000, 1_000_000)
        candidates = []

        for index, (forward_ns, reverse_ns) in enumerate(
                zip(forward_delays_ns, reverse_delays_ns)):
            client_send_ns = 10_000_000_000 + index * 2_000_000_000
            server_receive_physical_ns = client_send_ns + forward_ns
            processing_ns = 200_000
            server_send_physical_ns = server_receive_physical_ns + processing_ns
            client_receive_ns = server_send_physical_ns + reverse_ns

            server_receive_ns = (base_offset_ns + server_receive_physical_ns
                                 + server_receive_physical_ns * drift_ppm // 1_000_000)
            server_send_ns = (base_offset_ns + server_send_physical_ns
                              + server_send_physical_ns * drift_ppm // 1_000_000)
            estimate = self.exchange(
                client_send_ns, server_receive_ns, server_send_ns,
                client_receive_ns)
            midpoint_ns = (client_send_ns + client_receive_ns) // 2
            true_offset_twice_ns = 2 * (
                base_offset_ns + midpoint_ns * drift_ppm // 1_000_000)

            self.assertLessEqual(
                abs(estimate.server_minus_client_offset_twice_ns - true_offset_twice_ns),
                estimate.uncertainty_twice_ns)
            candidates.append(estimate)

        self.assertGreater(candidates[-1].server_minus_client_offset_twice_ns,
                           candidates[0].server_minus_client_offset_twice_ns)
        selected = self.select(
            candidates, now_ns=candidates[-1].client_receive_ns,
            max_age_ns=10_000_000_000,
            max_uncertainty_twice_ns=20_000_000,
            max_offset_deviation_twice_ns=20_000_000)
        self.assertIsNotNone(selected)


if __name__ == '__main__':
    unittest.main()