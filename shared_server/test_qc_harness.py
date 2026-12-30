"""Unit tests for hardened QC lifecycle, hold correlation and expiry guards."""

import threading
import time
import unittest

import qc_harness


def _idle_snapshot(**overrides):
    snapshot = {
        "playing": False,
        "audio_enabled": False,
        "audio_error": None,
        "seek_barrier": None,
        "media_name": "Warcraft.The.Beginning.3D.HOU.Testfile.mp4",
        "media_generation": 1,
        "position": 0.0,
        "selected_audio_stream": 1,
        "preload_ready": True,
        "preload_participants_required": 2,
        "preload_participants_enrolled": 2,
        "quest_audio_lifecycle": {
            "phase": "idle",
            "teardown_pending": False,
            "poisoned": False,
        },
        "quest_audio": {
            "phase": "idle",
            "route_lifecycle": {
                "phase": "idle",
                "teardown_pending": False,
                "poisoned": False,
            },
        },
    }
    snapshot.update(overrides)
    return snapshot


def _playing_snapshot(**overrides):
    snapshot = {
        "playing": True,
        "audio_error": None,
        "media_generation": 2,
        "preload_ready": True,
        "preload_participants_required": 2,
        "preload_participants_enrolled": 2,
        "quest_audio_lifecycle": {
            "phase": "playing",
            "teardown_pending": False,
            "poisoned": False,
        },
        "quest_audio": {
            "mode": "live_pcm_51_v1",
            "phase": "playing",
            "epoch": 7,
            "route_lifecycle": {
                "phase": "playing",
                "teardown_pending": False,
                "poisoned": False,
            },
            "live_start_ticket": {
                "phase": "consumed",
                "generation": 3,
                "output_committed": True,
            },
        },
    }
    snapshot.update(overrides)
    return snapshot


class QcHarnessTests(unittest.TestCase):
    def test_healthy_idle_accepts_consistent_top_and_nested_lifecycle(self):
        result = qc_harness.check_healthy_idle(
            _idle_snapshot(),
            expected_media_name="Warcraft.The.Beginning.3D.HOU.Testfile.mp4",
            expected_media_generation=1,
            expected_position=0.0,
            expected_stream=1,
        )
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["lifecycle_source"], "both")

    def test_missing_lifecycle_is_rejected_not_assumed_idle(self):
        snap = _idle_snapshot()
        del snap["quest_audio_lifecycle"]
        del snap["quest_audio"]["route_lifecycle"]
        result = qc_harness.check_healthy_idle(snap)
        self.assertFalse(result["ok"])
        self.assertTrue(any("missing" in err for err in result["errors"]))

    def test_contradictory_lifecycle_is_rejected(self):
        snap = _idle_snapshot()
        snap["quest_audio"]["route_lifecycle"]["poisoned"] = True
        result = qc_harness.check_healthy_idle(snap)
        self.assertFalse(result["ok"])
        self.assertTrue(any("contradictory" in err for err in result["errors"]))

    def test_poison_pending_teardown_active_ticket_and_wrong_media_fail(self):
        snap = _idle_snapshot(
            media_generation=9,
            position=5.0,
            selected_audio_stream=2,
            quest_audio_lifecycle={
                "phase": "idle", "teardown_pending": True, "poisoned": True},
        )
        snap["quest_audio"]["route_lifecycle"] = dict(snap["quest_audio_lifecycle"])
        snap["quest_audio"]["live_start_ticket"] = {"phase": "preparing"}
        result = qc_harness.check_healthy_idle(
            snap, expected_media_generation=1, expected_position=0.0, expected_stream=1)
        self.assertFalse(result["ok"])
        joined = " | ".join(result["errors"])
        for needle in ("teardown_pending", "poisoned", "live_start_ticket",
                       "media_generation", "position", "selected_audio_stream"):
            self.assertIn(needle, joined)

    def test_committed_hold_validates_all_fields_atomically(self):
        self.assertTrue(qc_harness.check_committed_hold(
            _playing_snapshot(),
            expected_epoch=7,
            expected_ticket_generation=3,
            expected_media_generation=2,
        )["ok"])

        lost_peer = _playing_snapshot(preload_participants_enrolled=1, preload_ready=False)
        self.assertFalse(qc_harness.check_committed_hold(lost_peer)["ok"])

        wrong_gen = _playing_snapshot()
        self.assertFalse(qc_harness.check_committed_hold(
            wrong_gen, expected_ticket_generation=4)["ok"])

        uncommitted = _playing_snapshot()
        uncommitted["quest_audio"]["live_start_ticket"]["output_committed"] = False
        self.assertFalse(qc_harness.check_committed_hold(uncommitted)["ok"])

    def test_correlate_client_events_rejects_stale_attempts_and_wrong_generations(self):
        lines = [
            "12-14 21:50:00 I SharedAudioDiag: pre-attach armed acknowledgement accepted",
            "12-14 21:52:15 I SharedAudioDiag: start marker claimed live_output=true",
            "12-14 21:52:16 I SharedAudioDiag: live bootstrap barrier phase=landing epoch=1 target=0.0",
            "12-14 21:52:16 I SharedAudioDiag: pre-attach armed acknowledgement accepted",
            "12-14 21:52:16 I SharedAudioDiag: pre-attach muted acknowledgement accepted",
            "12-14 21:52:16 I SharedAudioDiag: live prestart sender attach result=1 generation=9",
            "12-14 21:52:16 I SharedAudioDiag: live prestart sender attach result=1 generation=3",
        ]
        parsed = qc_harness.correlate_client_events(
            lines,
            expected_epoch=1,
            expected_generation=3,
            attempt_start_marker="start marker claimed live_output=true",
        )
        self.assertTrue(parsed["armed_ack_accepted"])
        self.assertTrue(parsed["muted_ack_accepted"])
        self.assertTrue(parsed["sender_preattach_succeeded"])
        self.assertEqual(parsed["stale_lines_rejected"], 1)

        only_stale = qc_harness.correlate_client_events(
            lines[:1],
            attempt_start_marker="start marker claimed live_output=true",
        )
        self.assertFalse(only_stale["armed_ack_accepted"])

    def test_trial_expiry_guard_fires_independently_when_poller_stalls(self):
        fired = threading.Event()
        reasons = []

        def on_expire(reason):
            reasons.append(reason)
            fired.set()

        guard = qc_harness.TrialExpiryGuard(0.08, on_expire).start()
        try:
            self.assertTrue(fired.wait(1.0))
            self.assertEqual(reasons, ["independent_trial_expiry"])
            self.assertTrue(guard.fired)
        finally:
            guard.disarm()

    def test_trial_expiry_guard_disarms_cleanly_before_deadline(self):
        called = []
        with qc_harness.TrialExpiryGuard(1.0, called.append):
            time.sleep(0.02)
        time.sleep(0.08)
        self.assertEqual(called, [])


if __name__ == "__main__":
    unittest.main()
