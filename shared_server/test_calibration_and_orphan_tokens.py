"""Focused regressions for calibration delay sync (LWW) and orphan-token eviction."""

import json
from pathlib import Path
import tempfile
import time
import unittest
from urllib.request import Request, urlopen

import server


class CalibrationAndOrphanTokenTests(unittest.TestCase):
    def _api(self, base, method, path, body=None, token=None):
        data = None if body is None else json.dumps(body).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        req = Request(base + path, data=data, headers=headers, method=method)
        with urlopen(req, timeout=5) as resp:
            return json.loads(resp.read())

    def test_calibration_newest_timestamp_wins_and_persists(self):
        with tempfile.TemporaryDirectory() as td:
            store = Path(td) / "calibration.json"
            state = server.State([], b"\x01" * 32, allow_no_code=True, calibration_store_path=store)
            try:
                self.assertEqual(state.get_calibration(), {"audio_delay_ms": 0, "updated_at_ms": 0})

                r1 = state.set_calibration(40, 1000)
                self.assertTrue(r1["updated"])
                self.assertEqual(r1["audio_delay_ms"], 40)
                self.assertEqual(r1["updated_at_ms"], 1000)

                # Older timestamp must NOT overwrite newer delay.
                r2 = state.set_calibration(-80, 900)
                self.assertFalse(r2["updated"])
                self.assertEqual(r2["audio_delay_ms"], 40)
                self.assertEqual(r2["updated_at_ms"], 1000)

                # Equal timestamp also keeps existing value.
                r3 = state.set_calibration(-20, 1000)
                self.assertFalse(r3["updated"])
                self.assertEqual(r3["audio_delay_ms"], 40)

                # Newer timestamp wins and persists to disk.
                r4 = state.set_calibration(-30, 2500)
                self.assertTrue(r4["updated"])
                self.assertEqual(r4["audio_delay_ms"], -30)
                self.assertEqual(r4["updated_at_ms"], 2500)

                snap = state.snapshot()
                self.assertEqual(snap["audio_delay_ms"], -30)
                self.assertEqual(snap["audio_delay_updated_at_ms"], 2500)

                with self.assertRaises(ValueError):
                    state.set_calibration(600, 3000)
            finally:
                state.close()

            # Reloading from the same store preserves the saved parameter.
            reloaded = server.State([], b"\x01" * 32, allow_no_code=True, calibration_store_path=store)
            try:
                self.assertEqual(reloaded.get_calibration(), {"audio_delay_ms": -30, "updated_at_ms": 2500})
            finally:
                reloaded.close()

    def test_calibration_http_endpoints(self):
        with tempfile.TemporaryDirectory() as td:
            store = Path(td) / "calibration.json"
            srv = server.create_server(
                "127.0.0.1", 0, [], b"\x02" * 32,
                allow_no_code=True, calibration_store_path=store,
            )
            import threading
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            base = f"http://127.0.0.1:{srv.server_port}"
            try:
                tok = self._api(base, "POST", "/api/v1/join", {"name": "H1"})["token"]
                self.assertEqual(
                    self._api(base, "GET", "/api/v1/calibration", token=tok),
                    {"audio_delay_ms": 0, "updated_at_ms": 0},
                )
                res = self._api(base, "POST", "/api/v1/calibration", {"audio_delay_ms": 70, "updated_at_ms": 5000}, token=tok)
                self.assertEqual(res, {"audio_delay_ms": 70, "updated_at_ms": 5000, "updated": True})
                stale = self._api(base, "POST", "/api/v1/calibration", {"audio_delay_ms": 10, "updated_at_ms": 4000}, token=tok)
                self.assertEqual(stale, {"audio_delay_ms": 70, "updated_at_ms": 5000, "updated": False})
            finally:
                srv.shutdown()
                srv.server_close()
                t.join(timeout=2)

    def test_orphaned_tokens_evicted_after_preload_clients_cleared(self):
        with tempfile.TemporaryDirectory() as td:
            f1 = Path(td) / "movie1.mp4"
            f2 = Path(td) / "movie2.mp4"
            f1.write_bytes(b"movie1")
            f2.write_bytes(b"movie2")
            state = server.State([td], b"\x03" * 32, allow_no_code=True, preload_required=True, preload_participants=2)
            try:
                old_a = state.join()
                old_b = state.join()
                self.assertEqual(len(state.tokens - state.control_tokens), 2)

                # Simulate switching media_id which clears preload_clients immediately.
                state.preload_epoch += 1
                state.preload_clients.clear()
                state._token_last_seen[old_a] = time.monotonic() - 10.0
                state._token_last_seen[old_b] = time.monotonic() - 10.0
                state._preload_tick(state.preload_epoch)

                self.assertEqual(len(state.tokens - state.control_tokens), 0)
            finally:
                state.close()

    def test_dynamic_roster_allows_one_or_two_headsets(self):
        with tempfile.TemporaryDirectory() as td:
            f1 = Path(td) / "movie.mp4"
            f1.write_bytes(b"movie")
            state = server.State(
                [td], b"\x04" * 32, allow_no_code=True,
                preload_required=True, preload_participants=2, dynamic_roster=True,
            )
            try:
                root_id = state.library.browse()[0]["id"]
                mid = state.library.browse(root_id)[0]["id"]
                ident = state.library.identity(mid)
                state.update({"media_id": mid})
                h1 = state.join()
                self.assertEqual(state.snapshot()["preload_participants_required"], 1)
                self.assertFalse(state.snapshot()["preload_ready"])
                state.preload(h1, {"mode": "ready", "media_id": mid, "epoch": state.preload_epoch, "sha256": ident["sha256"], "size": ident["size"]})
                self.assertTrue(state.snapshot()["preload_ready"])
                # Single-headset clock roster works dynamically!
                cid1 = "a" * 32
                ex1 = state.issue_clock_exchange(h1, cid1, 1000, state.clock_domain_id)
                self.assertTrue(state.retain_clock_receipt(h1, {
                    "client_clock_id": cid1, "client_send_ns": 1000,
                    "server_clock_id": ex1["server_clock_id"],
                    "server_receive_ns": ex1["server_receive_ns"],
                    "server_send_ns": ex1["server_send_ns"],
                    "client_receive_ns": 2000,
                }))
                roster1 = state.clock_roster_snapshot(state.clock_domain_id)
                self.assertIsNotNone(roster1)
                self.assertEqual(len(roster1["participants"]), 1)

                # Adding a 2nd headset automatically switches quorum to 2/2!
                h2 = state.join()
                self.assertEqual(state.snapshot()["preload_participants_required"], 2)
                self.assertFalse(state.snapshot()["preload_ready"])
                state.preload(h2, {"mode": "ready", "media_id": mid, "epoch": state.preload_epoch, "sha256": ident["sha256"], "size": ident["size"]})
                self.assertTrue(state.snapshot()["preload_ready"])
            finally:
                state.close()

    def test_auto_calibration_includes_all_live_streaming_participants(self):
        with tempfile.TemporaryDirectory() as td:
            f1 = Path(td) / "movie.mp4"
            f1.write_bytes(b"movie")
            state = server.State(
                [td], b"\x05" * 32, allow_no_code=True,
                preload_required=False, dynamic_roster=True,
            )
            try:
                root_id = state.library.browse()[0]["id"]
                mid = state.library.browse(root_id)[0]["id"]
                state.update({"media_id": mid})
                h1 = state.join()
                h2 = state.join()
                stale = state.join()
                state._token_last_seen[stale] = time.monotonic() - 10.0
                # Streaming mode has empty preload_clients, yet both active headsets must calibrate.
                self.assertEqual(len(state.preload_clients), 0)
                started = state.start_auto_calibration(h1, {"return_media_id": mid, "return_preload": False})
                self.assertTrue(started["active"])
                self.assertEqual(started["total"], 2)
                self.assertEqual(started["return_media_id"], mid)
                self.assertIs(started["return_preload"], False)
                self.assertTrue(started["target_self"])
                self.assertFalse(state._auto_calibration_snapshot(h2)["target_self"])
                # Even without explicit return_preload, server defaults to its current preload_required.
                started2 = state.start_auto_calibration(h1, {"return_media_id": mid})
                self.assertIs(started2["return_preload"], False)
            finally:
                state.close()


if __name__ == "__main__":
    unittest.main()
