import json
import tempfile
import threading
import unittest
from pathlib import Path

from route_epoch_store import reserve_route_epoch_range


class RouteEpochStoreTest(unittest.TestCase):
    def test_restart_after_clock_rollback_starts_after_reserved_range(self):
        with tempfile.TemporaryDirectory() as temp:
            state = Path(temp) / "epochs.json"
            first = reserve_route_epoch_range(state, clock_ns=10_000, range_size=64)
            second = reserve_route_epoch_range(state, clock_ns=1, range_size=64)
            self.assertEqual(first, (10_000, 10_064))
            self.assertEqual(second, (10_064, 10_128))

    def test_forward_clock_jump_can_skip_but_never_overlap_a_range(self):
        with tempfile.TemporaryDirectory() as temp:
            state = Path(temp) / "epochs.json"
            first = reserve_route_epoch_range(state, clock_ns=100, range_size=32)
            second = reserve_route_epoch_range(state, clock_ns=5_000, range_size=32)
            self.assertEqual(first, (100, 132))
            self.assertEqual(second, (5_000, 5_032))

    def test_corrupt_state_fails_closed_instead_of_reusing_epochs(self):
        with tempfile.TemporaryDirectory() as temp:
            state = Path(temp) / "epochs.json"
            state.write_text("{broken", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "unreadable"):
                reserve_route_epoch_range(state, clock_ns=100, range_size=32)

    def test_concurrent_allocations_are_disjoint(self):
        with tempfile.TemporaryDirectory() as temp:
            state = Path(temp) / "epochs.json"
            results = []
            errors = []

            def reserve():
                try:
                    results.append(reserve_route_epoch_range(
                        state, clock_ns=1_000, range_size=64))
                except Exception as exc:
                    errors.append(exc)

            workers = [threading.Thread(target=reserve) for _ in range(8)]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join()
            self.assertEqual(errors, [])
            self.assertEqual(sorted(results), [(1_000 + i * 64, 1_064 + i * 64)
                                               for i in range(8)])
            self.assertEqual(json.loads(state.read_text(encoding="utf-8"))["next_epoch"], 1_512)


if __name__ == "__main__":
    unittest.main()
