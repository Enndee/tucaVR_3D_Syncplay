"""Source-level guards, not a JNI or audio integration test."""
import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]


class EncodedAudioStatusContract(unittest.TestCase):
    def test_sender_abort_categories_are_numeric_and_distinct(self):
        source = (ROOT / "rust/core/src/encoded_audio_export.rs").read_text(encoding="utf-8")
        transport = (ROOT / "rust/media-logic/src/encoded_audio_transport.rs").read_text(encoding="utf-8")
        self.assertIn("Event::Path { code: 401, value }", source)
        for reason in (1, 2, 4, 7, 8, 9, 10, 11, 12, 14, 15):
            self.assertIn(f"sender_event({reason})", source)
        self.assertIn("sender_event(if now_epoch != generation { 5 } else { 6 })", source)
        self.assertIn("code: 401, value: 13", source)
        self.assertIn("code: 403, value: failure as i32", source)
        self.assertIn("if failure == 9", source)
        self.assertIn("sender_event(14)", source)
        loop_start = source.index("loop {", source.index("let mut pending"))
        self.assertLess(source.index("match sender.status()", loop_start), source.index("if !guard()", loop_start))
        self.assertIn("pub fn failure_code(&self) -> u8", transport)
        self.assertIn("const FAILURE_GUARD_REVOKED: u8 = 9", transport)
        self.assertIn("const FAILURE_QUEUE_OVERFLOW: u8 = 10", transport)
        self.assertIn("failure == 8", source)
        self.assertIn("sender.failure_code() == 10", source)
        self.assertIn("fn queue_overflow_has_a_distinct_failure_category()", transport)
        self.assertIn("sender.failure_code(), FAILURE_QUEUE_OVERFLOW", transport)
        self.assertIn("pub fn enqueued_packets(&self) -> u64", transport)
        self.assertIn("pub fn sent_packets(&self) -> u64", transport)
        self.assertIn("pub fn queued_packets(&self) -> usize", transport)
        self.assertIn("fn sender_packet_counts(enqueued: u64, sent: u64)", source)
        self.assertIn("code: 404, value: enqueued", source)
        self.assertIn("code: 405, value: sent", source)
        self.assertIn("fn sender_queue_depth(queued: usize)", source)
        self.assertIn("code: 406, value: queued", source)
        self.assertIn("sender_packet_counts(sender.enqueued_packets(), sender.sent_packets())", source)
        self.assertIn("sender.enqueued_packets().is_power_of_two()", source)
        self.assertIn("sender_event(16)", source)
        producer_failure = source.index("if worker_failed.load(Ordering::Acquire)", loop_start)
        producer_failure_end = source.index("if !guard()", producer_failure)
        failure_branch = source[producer_failure:producer_failure_end]
        self.assertLess(failure_branch.index("sender_packet_counts("), failure_branch.index("sender.abort()"))
        self.assertLess(failure_branch.index("sender_queue_depth("), failure_branch.index("sender.abort()"))
        self.assertIn("sender_reports_peer_eof_during_ack", transport)
        self.assertIn("guard_revocation_does_not_overwrite_an_already_observed_io_failure", transport)
        self.assertIn("abort_reports_local_abort_without_overwriting_worker_cause", transport)
        self.assertIn("fn local_abort_during_partial_ack_closes_connection_and_keeps_first_cause()", transport)
        self.assertIn("stream.write_all(&[5, 0, 0]).unwrap();", transport)
        self.assertIn("assert_eq!(sender.failure_code(), FAILURE_LOCAL_ABORT)", transport)
        self.assertIn("sender_rejects_wrong_generation_ack_without_sending_prequeued_data", transport)
        self.assertIn("fn guard_revocation_during_ack_wait_closes_connection_promptly()", transport)
        self.assertIn("assert_eq!(sender.enqueued_packets(), 1)", transport)
        self.assertIn("assert_eq!(sender.sent_packets(), 0)", transport)
        guard_ack_test = transport[transport.index("fn guard_revocation_during_ack_wait_closes_connection_promptly()"):
                                   transport.index("fn local_abort_during_partial_ack_closes_connection_and_keeps_first_cause()")]
        self.assertIn("assert_eq!(sender.failure_code(), FAILURE_GUARD_REVOKED)", guard_ack_test)
        self.assertIn("assert_eq!(sender.enqueued_packets(), 1)", guard_ack_test)
        self.assertIn("assert_eq!(sender.sent_packets(), 0)", guard_ack_test)
        self.assertIn("assert_eq!(sender.enqueued_packets(), 0)", transport)
        self.assertIn("assert_eq!(sender.sent_packets(), 0)", transport)
        self.assertIn("assert_eq!(sender.failure_code(), FAILURE_GUARD_REVOKED)", transport)
        guard_branch = source.index("if !guard()", loop_start)
        self.assertIn("if sender.status() == 3", source[guard_branch:])

    def test_both_renderers_expose_read_only_status(self):
        for path in ("native/src/vr_player_app.cpp", "native/src/vr_player_jni_vulkan.cpp"):
            source = (ROOT / path).read_text(encoding="utf-8")
            self.assertEqual(source.count("Java_com_tucavr_VRActivity_nativeEncodedAudioExportStatus("), 1)
            self.assertIn("return encoded_audio_export_status();", source)

    def test_bridge_and_debug_gate_are_read_only(self):
        bridge = (ROOT / "rust/bridge/src/lib.rs").read_text(encoding="utf-8")
        activity = (ROOT / "app/src/main/java/com/tucavr/VRActivity.kt").read_text(encoding="utf-8")
        self.assertIn("core::encoded_audio_export::status() as i32", bridge)
        self.assertIn("if (isDebuggable) nativeEncodedAudioExportStatus() else 0", activity)
        self.assertNotIn("nativeConfigureEncodedAudio", activity)

    def test_loopback_partial_ack_route_revocation_regression_is_required(self):
        integration = (ROOT.parent / "diagnostics/test_q1_rust_sender_python_receiver.py").read_text(
            encoding="utf-8")
        required_contract = (
            "def test_actual_rust_route_revocation_during_partial_ack_sends_no_queued_data(self):",
            "connection.sendall(bytes([5, 0, 0]))",
            "partial_ack_sent.set()",
            "connection.recv(1), b''",
            "guard_active.store(false, Ordering::Release)",
            "assert_eq!(sender.failure_code(), 9",
            "assert_eq!(sender.enqueued_packets(), 1)",
            "assert_eq!(sender.sent_packets(), 0",
        )
        for assertion in required_contract:
            with self.subTest(assertion=assertion):
                self.assertIn(assertion, integration)


if __name__ == "__main__":
    unittest.main()