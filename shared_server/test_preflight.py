"""Unit tests for shared preflight validation, endpoint resolution and receipts."""

import json
from pathlib import Path
import socket
import tempfile
import unittest

import preflight


def _sample_policy():
    return {
        "live_start_clock_policy": {
            "max_offset_deviation_twice_ns": 20_000_000,
            "max_pair_skew_ns": 20_000_000,
            "max_relative_drift_ppb": 100_000,
            "max_sample_age_ns": 1_000_000_000,
            "max_total_uncertainty_twice_ns": 40_000_000,
            "max_uncertainty_twice_ns": 20_000_000,
            "minimum_lead_ns": 500_000_000,
        },
        "live_start_pipeline_policy": {
            "maximum_evidence_age_ns": 1_000_000_000,
            "minimum_queued_samples": 9_600,
        },
        "output": {
            "blocksize_frames": 256,
            "endpoint_check_interval_seconds": 0.1,
            "max_blocks": 16,
            "max_bytes": 262_144,
        },
        "pipeline": {
            "arming_window_ns": 200_000_000,
            "cleanup_timeout": 2.0,
            "drain_timeout_seconds": 5.0,
            "max_decoder_bytes": 1_048_576,
            "max_decoder_records": 64,
            "max_lateness_ns": 15_000_000,
            "max_output_blocks": 64,
            "max_output_bytes": 2_097_152,
            "pcm_byte_capacity": 4_194_304,
            "pcm_capacity": 64,
            "presentation_lead_ns": 1_000_000_000,
            "queue_owner_poll_seconds": 0.005,
            "startup_timeout_seconds": 10.0,
            "submit_ahead_ns": 40_000_000,
        },
        "portaudio_clock_policy": {
            "maximum_future_projection_ns": 100_000_000,
            "maximum_relative_drift_ppb": 100_000,
            "maximum_sample_age_ns": 1_000_000_000,
            "maximum_uncertainty_ns": 20_000_000,
            "minimum_samples": 4,
            "minimum_span_ns": 50_000_000,
            "sample_window": 8,
        },
    }


def _candidate(endpoint_id, index, name="DENON-AVR"):
    return {
        "name": name,
        "device_index": index,
        "endpoint_id": endpoint_id,
        "max_output_channels": 6,
        "sample_rate": 48_000,
        "dtype": "float32",
        "channels": 6,
    }


class PreflightTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.policy_path = self.root / "policy.json"
        self.policy_path.write_text(json.dumps(_sample_policy()), encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def _profile(self, **overrides):
        profile = {
            "key": b"k" * 32,
            "roots": [str(self.root)],
            "calibration": None,
            "allow_lan": True,
            "discovery": False,
            "allow_no_code": True,
            "pc_audio": False,
            "quest_silent": False,
            "quest_live": True,
            "quest_audio_policy_file": str(self.policy_path),
            "quest_endpoint": "{0.0.0.00000000}.{aaaaaaaa-bbbb-cccc-dddd-9c4722dab86a}",
            "quest_device_index": "20",
            "port": 18775,
            "preload_participants": 2,
        }
        profile.update(overrides)
        return profile

    def test_exact_endpoint_match_and_runtime_receipt(self):
        profile = self._profile()
        report, pipeline = preflight.run_preflight(
            profile,
            endpoint_lister=lambda: [_candidate(profile["quest_endpoint"], 20)],
            port_checker=lambda _h, _p, _d: {
                "ok": True, "http_port_in_use": False,
                "discovery_port_in_use": False, "conflicts": []},
        )
        self.assertTrue(report["ok"])
        self.assertIsNotNone(pipeline)
        self.assertEqual(report["endpoint"]["status"], "exact_match")
        self.assertEqual(report["endpoint"]["resolved_device_index"], 20)
        self.assertEqual(len(report["policy"]["policy_sha256"]), 64)
        receipt = preflight.build_runtime_receipt(profile, report)
        self.assertEqual(receipt["build_id"], preflight.SERVER_BUILD_ID)
        self.assertEqual(receipt["loaded_policy_sha256"], report["policy"]["policy_sha256"])
        self.assertNotIn("key", receipt)
        self.assertNotIn(profile["quest_endpoint"], json.dumps(receipt))

    def test_shifted_index_resolves_by_stable_endpoint_id(self):
        profile = self._profile()
        report = preflight.check_wasapi_endpoint(
            profile,
            endpoint_lister=lambda: [_candidate(profile["quest_endpoint"], 19)],
        )
        self.assertTrue(report["ok"])
        self.assertEqual(report["status"], "index_shifted")
        self.assertEqual(report["saved_device_index"], 20)
        self.assertEqual(report["resolved_device_index"], 19)

    def test_changed_id_at_same_index_fails_closed(self):
        profile = self._profile()
        report = preflight.check_wasapi_endpoint(
            profile,
            endpoint_lister=lambda: [_candidate(
                "{0.0.0.00000000}.{11111111-2222-3333-4444-89e70f1c1398}", 20)],
        )
        self.assertFalse(report["ok"])
        self.assertEqual(report["status"], "endpoint_identity_changed_at_index")
        self.assertIn("9c4722dab86a", report["error"])
        self.assertIn("89e70f1c1398", report["error"])

    def test_missing_avr_and_ambiguous_ids_fail_closed(self):
        profile = self._profile()
        missing = preflight.check_wasapi_endpoint(profile, endpoint_lister=lambda: [])
        self.assertFalse(missing["ok"])
        self.assertEqual(missing["status"], "no_compatible_endpoint")

        ambiguous = preflight.check_wasapi_endpoint(
            profile,
            endpoint_lister=lambda: [
                _candidate(profile["quest_endpoint"], 19),
                _candidate(profile["quest_endpoint"], 20),
            ],
        )
        self.assertFalse(ambiguous["ok"])
        self.assertEqual(ambiguous["status"], "ambiguous_endpoint_id")

    def test_invalid_policy_fails_preflight_without_disruption(self):
        self.policy_path.write_text("{not valid json", encoding="utf-8")
        profile = self._profile()
        report, pipeline = preflight.run_preflight(
            profile,
            endpoint_lister=lambda: [_candidate(profile["quest_endpoint"], 20)],
            port_checker=lambda _h, _p, _d: {
                "ok": True, "http_port_in_use": False,
                "discovery_port_in_use": False, "conflicts": []},
        )
        self.assertFalse(report["ok"])
        self.assertFalse(report["policy"]["ok"])
        self.assertIsNone(pipeline)

    def test_check_listener_ports_detects_bound_tcp_port(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        port = sock.getsockname()[1]
        try:
            report = preflight.check_listener_ports(
                "127.0.0.1", port, check_discovery=False)
            self.assertFalse(report["ok"])
            self.assertTrue(report["http_port_in_use"])
            self.assertEqual(report["conflicts"][0]["resource"], "http")
        finally:
            sock.close()

    def test_save_endpoint_selection_creates_recoverable_backup(self):
        config_path = self.root / "server.json"
        original = {"quest_endpoint": "old-id", "quest_device_index": "20", "port": 18775}
        config_path.write_text(json.dumps(original), encoding="utf-8")
        backup_path = preflight.save_endpoint_selection_with_backup(
            config_path, _candidate("new-id", 19))
        self.assertTrue(backup_path.is_file())
        self.assertEqual(json.loads(backup_path.read_text(encoding="utf-8")), original)
        updated = json.loads(config_path.read_text(encoding="utf-8"))
        self.assertEqual(updated["quest_endpoint"], "new-id")
        self.assertEqual(updated["quest_device_index"], "19")
        self.assertEqual(updated["port"], 18775)


if __name__ == "__main__":
    unittest.main()
