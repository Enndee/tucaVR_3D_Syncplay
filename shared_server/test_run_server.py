"""Configuration and lifecycle tests for the non-GUI server launcher."""

import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

import run_server
from quest_audio_observer import observer_token_from_key


def _profile(**changes):
    value = {
        "key": (b"k" * 32).hex(),
        "roots": ["C:/shared"],
        "include_calibration": False,
        "allow_lan": True,
        "enable_lan_discovery": False,
        "allow_no_code_join": True,
        "pc_audio_enabled": False,
        "quest_audio_silent": True,
        "quest_audio_live_enabled": False,
        "port": 18775,
        "preload_participants": 2,
    }
    value.update(changes)
    return value


class RunServerConfigTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "server.json"

    def tearDown(self):
        self.temp.cleanup()

    def write(self, payload):
        self.path.write_text(json.dumps(payload), encoding="utf-8")
        return self.path

    def test_loads_shared_gui_profile_without_requiring_tk(self):
        profile = run_server.load_profile(self.write(_profile()))
        self.assertEqual(profile["key"], b"k" * 32)
        self.assertEqual(profile["roots"], ["C:/shared"])
        self.assertTrue(profile["quest_silent"])
        self.assertTrue(profile["allow_no_code"])

    def test_check_config_prints_safe_summary_and_opens_no_listener(self):
        self.write(_profile(roots=[self.temp.name]))
        with patch("run_server.create_configured_server") as create, \
             patch("preflight.check_listener_ports", return_value={
                 "ok": True, "http_port_in_use": False,
                 "discovery_port_in_use": False, "conflicts": []}), \
             patch("builtins.print") as output:
            self.assertEqual(run_server.main(["--config", str(self.path), "--check-config"]), 0)
        create.assert_not_called()
        summary = json.loads(output.call_args.args[0])
        self.assertEqual(summary["audio_mode"], "Quest silent receiver")
        self.assertNotIn("key", summary)
        self.assertTrue(summary["preflight"]["ok"])

    def test_build_uses_same_key_derived_observer_as_gui(self):
        profile = run_server.load_profile(self.write(_profile(enable_lan_discovery=True)))
        with patch("server.create_server") as create, \
             patch("discovery.DiscoveryResponder") as responder:
            create.return_value.server_port = 18775
            server, discovery = run_server.create_configured_server(profile)
        self.assertIs(server, create.return_value)
        self.assertIs(discovery, responder.return_value)
        responder.assert_called_once_with(18775)
        responder.return_value.start.assert_called_once()
        self.assertEqual(create.call_args.kwargs["quest_audio_observer_token"],
                         observer_token_from_key(b"k" * 32))
        self.assertEqual(create.call_args.args[:4],
                         ("0.0.0.0", 18775, ["C:/shared"], b"k" * 32))

    def test_discovery_creation_failure_closes_new_http_listener(self):
        profile = run_server.load_profile(self.write(
            _profile(enable_lan_discovery=True)))
        with patch("server.create_server") as create, \
             patch("discovery.DiscoveryResponder", side_effect=OSError("busy")):
            with self.assertRaisesRegex(OSError, "busy"):
                run_server.create_configured_server(profile)
        create.return_value.server_close.assert_called_once()

    def test_live_audio_requires_explicit_audible_flag_before_pipeline_load(self):
        profile = run_server.load_profile(self.write(_profile(
            quest_audio_silent=False,
            quest_audio_live_enabled=True,
            quest_audio_policy_file="policy.json",
            quest_endpoint="endpoint",
            quest_device_index="24",
        )))
        with patch("live_audio_pipeline_config.load_ticketed_live_audio_pipeline") as load:
            with self.assertRaisesRegex(ValueError, "--confirm-audible"):
                run_server.create_configured_server(profile)
        load.assert_not_called()

    def test_live_audio_loads_explicit_policy_only_after_confirmation(self):
        profile = run_server.load_profile(self.write(_profile(
            quest_audio_silent=False,
            quest_audio_live_enabled=True,
            quest_audio_policy_file="policy.json",
            quest_endpoint="endpoint",
            quest_device_index="24",
        )))
        candidate = {
            "name": "DENON-AVR",
            "device_index": 24,
            "endpoint_id": "endpoint",
            "max_output_channels": 6,
            "sample_rate": 48000,
            "dtype": "float32",
            "channels": 6,
        }
        with patch("live_audio_pipeline_config.load_ticketed_live_audio_pipeline",
                   return_value="pipeline") as load, \
             patch("server.create_server") as create:
            create.return_value.server_port = 18775
            run_server.create_configured_server(
                profile, confirm_audible=True,
                endpoint_lister=lambda: [candidate])
        load.assert_called_once_with("policy.json", endpoint_id="endpoint", device_index=24)
        self.assertEqual(create.call_args.kwargs["quest_audio_live"], {
            "endpoint": "endpoint", "device_index": 24, "confirm_audible": True})
        self.assertEqual(create.call_args.kwargs["_ticketed_live_pipeline"], "pipeline")

    def test_live_audio_resolves_shifted_index_from_stable_endpoint_id(self):
        profile = run_server.load_profile(self.write(_profile(
            quest_audio_silent=False,
            quest_audio_live_enabled=True,
            quest_audio_policy_file="policy.json",
            quest_endpoint="endpoint-stable",
            quest_device_index="20",
        )))
        candidate = {
            "name": "DENON-AVR",
            "device_index": 19,
            "endpoint_id": "endpoint-stable",
            "max_output_channels": 6,
            "sample_rate": 48000,
            "dtype": "float32",
            "channels": 6,
        }
        with patch("live_audio_pipeline_config.load_ticketed_live_audio_pipeline",
                   return_value="pipeline") as load, \
             patch("server.create_server") as create:
            create.return_value.server_port = 18775
            run_server.create_configured_server(
                profile, confirm_audible=True,
                endpoint_lister=lambda: [candidate])
        load.assert_called_once_with("policy.json", endpoint_id="endpoint-stable", device_index=19)
        self.assertEqual(create.call_args.kwargs["quest_audio_live"]["device_index"], 19)

    def test_live_audio_refuses_changed_endpoint_id_at_same_index(self):
        profile = run_server.load_profile(self.write(_profile(
            quest_audio_silent=False,
            quest_audio_live_enabled=True,
            quest_audio_policy_file="policy.json",
            quest_endpoint="{0.0.0.00000000}.{old-9c4722dab86a}",
            quest_device_index="20",
        )))
        candidate = {
            "name": "DENON-AVR",
            "device_index": 20,
            "endpoint_id": "{0.0.0.00000000}.{new-89e70f1c1398}",
            "max_output_channels": 6,
            "sample_rate": 48000,
            "dtype": "float32",
            "channels": 6,
        }
        with patch("live_audio_pipeline_config.load_ticketed_live_audio_pipeline") as load, \
             patch("server.create_server") as create:
            with self.assertRaisesRegex(RuntimeError, "endpoint preflight failed"):
                run_server.create_configured_server(
                    profile, confirm_audible=True,
                    endpoint_lister=lambda: [candidate])
        load.assert_not_called()
        create.assert_not_called()

    def test_rejects_bad_key_and_incompatible_lan_options(self):
        with self.assertRaisesRegex(ValueError, "32-byte hex key"):
            run_server.load_profile(self.write(_profile(key="00")))
        with self.assertRaisesRegex(ValueError, "require Allow LAN"):
            run_server.load_profile(self.write(_profile(
                allow_lan=False, enable_lan_discovery=False, allow_no_code_join=True)))

    def test_shutdown_closes_listener_and_discovery(self):
        server = unittest.mock.Mock()
        discovery = unittest.mock.Mock()
        stopping = threading.Event()
        timer = threading.Timer(0.03, stopping.set)
        timer.start()
        try:
            run_server.serve_until_stopped(server, discovery, stop_event=stopping)
        finally:
            timer.join()
        server.shutdown.assert_called_once()
        server.server_close.assert_called_once()
        discovery.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
