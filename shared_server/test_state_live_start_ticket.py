import json
import socket
import struct
import tempfile
import threading
import unittest
from collections import deque
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from audio_streams import parse_audio_streams
from audio_timing import MappedPcmQueue
from host_audio_clock import audio_host_clock_ns
from quest_audio_receiver import MAGIC, StagedReceiver, record
from scheduled_live_ticket import (
    LiveStartClockPolicy,
    LiveStartPipelinePolicy,
    LiveStartPhase,
)
from server import AudioUnavailable, State
from ticketed_pcm_admission import RouteOutputCommitLatch, TicketedPcmAdmission
from test_quest_audio_receiver import CFG, TOKEN, pack
from timestamped_decode_receiver import TimestampedDecodeReceiverSink
from timestamped_decode_session import (
    DecodeSessionState,
    DecodedAudioFrame,
    DecoderGeneration,
    MappedPcmBlock,
    TimedAc3Packet,
    TimestampedDecodeSession,
)


class _PreparedLiveRoute:
    mode = 'live_pcm_51_v1'

    def __init__(self):
        self.phase = 'prepared'
        self.binding = None
        self._participants = frozenset()

    def invalidate(self, epoch=None):
        if self.binding is None or epoch is None or epoch == self.binding[0]:
            self.binding = None
            self.phase = 'prepared'
            self._participants = frozenset()
            return True
        return False

    def snapshot(self):
        return {
            'epoch': self.binding[0] if self.binding is not None else 0,
            'phase': self.phase,
            'teardown_pending': False,
            'poisoned': False,
        }


class _FakeTimer:
    def __init__(self, delay, callback, *, args):
        self.delay = delay
        self.callback = callback
        self.args = args
        self.daemon = False
        self.started = False
        self.cancelled = False
        self.fired = False

    def start(self):
        self.started = True

    def cancel(self):
        self.cancelled = True

    def fire(self):
        if self.started and not self.cancelled:
            self.fired = True
            self.callback(*self.args)


class _FakeDecodeSession:
    """Deterministic decoder handoff; never imports or invokes a backend."""

    def __init__(self, identity, blocks):
        self.identity = identity
        self.state = DecodeSessionState.RUNNING
        self.blocks = deque(blocks)

    def take_output(self, timeout=0.0):
        return self.blocks.popleft() if self.blocks else None

    def cancel(self):
        self.state = DecodeSessionState.CANCELLED
        self.blocks.clear()


class _FakeTimestampedDecoder:
    """One-frame decoder used only by the generation-owned worker test."""

    def __init__(self, identity):
        self.identity = identity

    def decode(self, packet):
        return (DecodedAudioFrame(
            identity=self.identity,
            pts=packet.pts,
            time_base_num=1,
            time_base_den=48_000,
            sample_rate=48_000,
            channels=6,
            sample_count=1_536,
            pcm_f32le=bytes(1_536 * 6 * 4),
        ),)

    def flush(self):
        return ()

    def close(self):
        pass


class StateLiveStartTicketTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / 'movie.mkv').write_bytes(b'host-only fixture')
        self.route = _PreparedLiveRoute()
        self.state = State(
            [self.root], b'x' * 32, allow_no_code=True,
            test_audio_route=self.route, test_only_audio_route=True)
        self.fake_now_ns = 500
        self.timers = []
        self.state._live_start_clock_ns = lambda: self.fake_now_ns
        self.state._live_start_timer_factory = self._make_timer
        self.addCleanup(self.state.close)
        self.viewer_a = self.state.join()
        self.viewer_b = self.state.join()
        root_id = self.state.library.browse()[0]['id']
        self.media_id = self.state.library.browse(root_id)[0]['id']
        self.state.update({'media_id': self.media_id})
        probe = parse_audio_streams({'streams': [
            {'index': 2, 'codec_type': 'audio', 'codec_name': 'ac3',
             'channels': 6, 'channel_layout': '5.1(side)', 'sample_rate': '48000'},
        ]})
        with patch('server.probe_audio_streams', return_value=probe):
            self.state.audio_tracks()
            snapshot = self.state.snapshot()
            self.state.audio_tracks({
                'media_id': self.media_id,
                'media_generation': snapshot['media_generation'],
                'expected_revision': snapshot['revision'],
                'stream_index': 2,
            })
        self._bind_route()
        self._install_clock_samples()

    def _make_timer(self, delay, callback, *, args):
        timer = _FakeTimer(delay, callback, args=args)
        self.timers.append(timer)
        return timer

    def _bind_route(self, *, session='private-route-session'):
        with self.state.lock:
            participants = frozenset(self.state.tokens - self.state.control_tokens)
            self.route.binding = (
                17, self.viewer_a, session, self.state.media_id, self.state.revision)
            self.route._participants = participants
            self.route.phase = 'await_attach'

    def _install_clock_samples(self, *, offsets_twice=(40, 40), receive_extra=(10, 10),
                               server_samples=(130, 230)):
        participants = sorted((self.viewer_a, self.viewer_b))
        client_clock_ids = ('a' * 32, 'b' * 32)
        for index, participant in enumerate(participants):
            client_send = 100 + index * 100
            server_receive = client_send + 20
            server_send = client_send + 30
            client_receive = client_send + receive_extra[index]
            # Keep the chosen sample timestamp explicit to support stale tests.
            server_send = server_samples[index]
            server_receive = server_send - 10
            offset_adjust = offsets_twice[index] - 40
            server_receive += offset_adjust // 2
            server_send += offset_adjust // 2
            client_clock_id = client_clock_ids[index]
            self.state.clock_client_ids[participant] = client_clock_id
            self.state.clock_sample_server_ids[participant] = self.state.clock_domain_id
            self.state.clock_samples[participant] = [{
                'client_send_ns': client_send,
                'server_receive_ns': server_receive,
                'server_send_ns': server_send,
                'client_receive_ns': client_receive,
                'server_clock_id': self.state.clock_domain_id,
            }]
        self.state._clock_generation += 1

    @staticmethod
    def _clock_policy(**overrides):
        values = dict(
            max_sample_age_ns=10_000,
            max_uncertainty_twice_ns=100,
            max_offset_deviation_twice_ns=100,
            max_total_uncertainty_twice_ns=100,
            max_relative_drift_ppb=1_000_000,
            max_pair_skew_ns=100,
            minimum_lead_ns=100,
        )
        values.update(overrides)
        return LiveStartClockPolicy(**values)

    @staticmethod
    def _pipeline_policy(**overrides):
        values = dict(minimum_queued_samples=1536, maximum_evidence_age_ns=100)
        values.update(overrides)
        return LiveStartPipelinePolicy(**values)

    def _pipeline_evidence(self, ticket, target_ns, *, observed_ns=None,
                           sample_count=1536, binding=None, start_ns=None):
        observed_ns = self.fake_now_ns if observed_ns is None else observed_ns
        identity = DecoderGeneration(ticket.binding.route_epoch, ticket.generation)
        queue = MappedPcmQueue(
            identity,
            start_sample_offset=0,
            start_ns=target_ns if start_ns is None else start_ns,
            pipeline_binding=ticket.binding if binding is None else binding,
        )
        block = MappedPcmBlock(
            identity=identity,
            sample_offset=0,
            sample_count=sample_count,
            pcm_f32le=bytes(sample_count * 6 * 4),
            decoder_pts=0,
            decoder_time_base_num=1,
            decoder_time_base_den=48_000,
        )
        queue.submit(block, observed_ns)
        return queue.priming_evidence(observed_ns)

    def _schedule(self, ticket, target_ns=1_000, *, pipeline_ready=True,
                  policy=None, pipeline_policy=None, evidence=None, arming_deadline_ns=None):
        qualification = self.state._qualify_live_start_clocks(
            ticket, target_ns, policy or self._clock_policy())
        self.assertIsNotNone(qualification)
        if evidence is None and pipeline_ready:
            evidence = self._pipeline_evidence(ticket, target_ns)
        pipeline_qualification = (self.state._qualify_live_start_pipeline(
            ticket, qualification, evidence,
            pipeline_policy or self._pipeline_policy()) if pipeline_ready else None)
        return self.state._schedule_live_start_ticket(
            ticket, qualification, pipeline_qualification, arming_deadline_ns=arming_deadline_ns)

    def test_missing_plan_ack_at_cutoff_cancels_the_route(self):
        ticket = self.state._reserve_live_start_ticket()
        self._acknowledge_all_ticket_participants(ticket)
        self.state._live_start_ticket_ledger.max_lateness_ns = 5
        self.assertTrue(self._schedule(ticket, arming_deadline_ns=800))
        self.assertEqual(self.timers[-1].delay, 300 / 1_000_000_000)
        self.fake_now_ns = 800
        self.timers[-1].fire()
        self.assertTrue(ticket.revoked)
        self.assertFalse(self.state.playing)
        self.assertIsNone(self.route.binding)
        self.assertEqual(self.state.barrier_error, 'live_start_not_ready')

    def test_future_anchor_holds_position_and_control_cancels_before_presentation(self):
        ticket = self.state._reserve_live_start_ticket()
        self._acknowledge_all_ticket_participants(ticket)
        self.state._live_start_ticket_ledger.max_lateness_ns = 5
        self.assertTrue(self._schedule(ticket, arming_deadline_ns=800))
        for participant in ticket.binding.participants:
            clock_id = self.state.clock_client_ids[participant]
            self.assertFalse(self.state._acknowledge_live_start_plan(
                ticket, participant, 'c' * 32, 800, 1000))
            self.assertTrue(self.state._acknowledge_live_start_plan(
                ticket, participant, clock_id, 800, 1000))
        self.fake_now_ns = 800
        self.timers[-1].fire()
        self.assertTrue(self.state._consume_live_start_ticket(ticket))
        with patch('server.time.monotonic', return_value=0.000000900):
            self.assertEqual(self.state.snapshot()['position'], 0.0)
            self.state.update({'playing': False})
        self.assertTrue(ticket.revoked)
        self.assertFalse(self.state.playing)
        self.assertEqual(self.state.position, 0.0)
        self.fake_now_ns = 1000
        self.timers[-1].fire()
        self.assertFalse(self.state.playing)

    def test_consumed_ticket_without_route_commit_times_out_before_presentation(self):
        ticket = self.state._reserve_live_start_ticket()
        self._acknowledge_all_ticket_participants(ticket)
        self.state._live_start_ticket_ledger.max_lateness_ns = 5
        self.assertTrue(self._schedule(ticket, arming_deadline_ns=800))
        for participant in ticket.binding.participants:
            self.assertTrue(self.state._acknowledge_live_start_plan(
                ticket, participant, self.state.clock_client_ids[participant], 800, 1000))
        self.fake_now_ns = 800
        self.timers[-1].fire()
        self.assertTrue(self.state._consume_live_start_ticket(ticket))
        self.assertTrue(self.state.playing)
        expiry = self.timers[-1]
        self.assertEqual(expiry.delay, 6 / 1_000_000_000)
        self.fake_now_ns = 806
        with patch('server.time.monotonic', return_value=0.000000806):
            expiry.fire()
        self.assertTrue(ticket.revoked)
        self.assertFalse(self.state.playing)
        self.assertEqual(self.state.barrier_error, 'live_start_commit_timeout')
        self.assertIsNone(self.route.binding)
        self.assertEqual(self.state.position, 0.0)
        self.fake_now_ns = 1000
        self.timers[-1].fire()
        self.assertFalse(self.state.playing)

    def _ready_ticket(self):
        ticket = self.state._reserve_live_start_ticket()
        for participant in ticket.binding.participants:
            for kind in ('ready', 'armed', 'muted'):
                self.assertTrue(self.state._acknowledge_live_start_ticket(
                    ticket, kind, participant))
        self.assertTrue(self._schedule(ticket))
        return ticket

    def _ticketed_admission(self, *, sample_count=1536, target_ns=1_000,
                            on_failure=None, output_ready=True):
        ticket = self.state._reserve_live_start_ticket()
        identity = DecoderGeneration(ticket.binding.route_epoch, ticket.generation)
        block = MappedPcmBlock(
            identity=identity,
            sample_offset=0,
            sample_count=sample_count,
            pcm_f32le=bytes(sample_count * 6 * 4),
            decoder_pts=0,
            decoder_time_base_num=1,
            decoder_time_base_den=48_000,
        )
        queue = MappedPcmQueue(
            identity,
            start_sample_offset=0,
            start_ns=target_ns,
            pipeline_binding=ticket.binding,
        )
        session = _FakeDecodeSession(identity, (block,))
        on_failure = on_failure or (lambda epoch, reason: None)
        output_gate = RouteOutputCommitLatch(ticket)
        if output_ready:
            self.assertTrue(output_gate.commit(ticket))
        return ticket, session, queue, TicketedPcmAdmission(
            self.state, ticket, session, queue,
            on_failure=on_failure, output_gate=output_gate)

    def _acknowledge_all_ticket_participants(self, ticket):
        for participant in ticket.binding.participants:
            for kind in ('ready', 'armed', 'muted'):
                self.assertTrue(self.state._acknowledge_live_start_ticket(
                    ticket, kind, participant))

    def test_ticketed_admission_primes_and_waits_for_exact_release(self):
        ticket, _session, queue, admission = self._ticketed_admission(
            output_ready=False)
        self.assertTrue(admission.pump_one())
        self.assertEqual((len(queue.pending), queue.pending_bytes), (1, 1536 * 24))
        self._acknowledge_all_ticket_participants(ticket)

        clock_qualification = self.state._qualify_live_start_clocks(
            ticket, 1_000, self._clock_policy())
        evidence = admission.snapshot_priming_evidence()
        self.assertIsNotNone(evidence)
        pipeline_qualification = admission.qualify_pipeline(
            clock_qualification, self._pipeline_policy())
        self.assertIsNotNone(pipeline_qualification)
        self.assertTrue(self.state._schedule_live_start_ticket(
            ticket, clock_qualification, pipeline_qualification))

        self.fake_now_ns = 999
        self.assertIsNone(admission.pop_due())
        self.assertFalse(admission.revoked)
        self.assertEqual(len(queue.pending), 1)

        self.fake_now_ns = 1_000
        self.assertTrue(self.state._release_live_start_ticket(ticket, 1_000))
        self.assertIsNone(admission.pop_due())
        self.assertEqual(len(queue.pending), 1)
        self.assertTrue(self.state._consume_live_start_ticket(ticket))
        self.assertIsNone(admission.pop_due())
        self.assertEqual(len(queue.pending), 1)
        self.assertTrue(admission.output_gate.commit(ticket))
        scheduled = admission.pop_due()
        self.assertIsNotNone(scheduled)
        self.assertEqual((scheduled.sample_offset, scheduled.sample_count), (0, 1536))

    def test_ticketed_admission_accepts_real_session_worker_fake_decoder_output(self):
        ticket = self.state._reserve_live_start_ticket()
        identity = DecoderGeneration(ticket.binding.route_epoch, ticket.generation)
        session = TimestampedDecodeSession(
            identity,
            origin_pts=0,
            time_base_num=1,
            time_base_den=48_000,
            decoder_factory=lambda: _FakeTimestampedDecoder(identity),
        ).start()
        queue = MappedPcmQueue(
            identity,
            start_sample_offset=0,
            start_ns=1_000,
            pipeline_binding=ticket.binding,
        )
        output_gate = RouteOutputCommitLatch(ticket)
        self.assertTrue(output_gate.commit(ticket))
        admission = TicketedPcmAdmission(
            self.state, ticket, session, queue,
            on_failure=lambda epoch, reason: self.fail(
                f'unexpected route failure for epoch {epoch}: {reason}'),
            output_gate=output_gate,
        )
        ac3 = bytes((0x0B, 0x77, 0, 0, 0, 0, 0xE1)) + bytes(121)
        session.admit(TimedAc3Packet(
            data=ac3,
            identity=identity,
            pts=0,
            dts=0,
            time_base_num=1,
            time_base_den=48_000,
        ))
        session.finish_input()
        self.assertTrue(session.join(2))
        self.assertIs(session.state, DecodeSessionState.COMPLETED)
        self._acknowledge_all_ticket_participants(ticket)

        self.assertTrue(admission.pump_one())
        clock_qualification = self.state._qualify_live_start_clocks(
            ticket, 1_000, self._clock_policy())
        pipeline_qualification = admission.qualify_pipeline(
            clock_qualification, self._pipeline_policy())
        self.assertIsNotNone(pipeline_qualification)
        self.assertTrue(self.state._schedule_live_start_ticket(
            ticket, clock_qualification, pipeline_qualification))
        self.fake_now_ns = 1_000
        self.assertTrue(self.state._release_live_start_ticket(ticket, 1_000))
        self.assertTrue(self.state._consume_live_start_ticket(ticket))

        scheduled = admission.pop_due()
        self.assertIsNotNone(scheduled)
        self.assertEqual((scheduled.sample_offset, scheduled.sample_count), (0, 1536))

    def test_test_only_tqa2_receiver_to_ticketed_pcm_release(self):
        prior_ticket = self.state._reserve_live_start_ticket()
        self.assertTrue(self.state._request_live_start_ticket_revoke(prior_ticket))
        self.assertTrue(self.state._acknowledge_live_start_teardown(prior_ticket))
        ticket = self.state._reserve_live_start_ticket()
        self.assertEqual(ticket.generation, prior_ticket.generation + 1)
        # TQA2 generation, State ticket generation, route epoch and media
        # revision are separate namespaces. This fixture intentionally keeps
        # wire generation 1 while the scheduled State ticket is generation 2.
        wire_generation = 1
        identity = DecoderGeneration(ticket.binding.route_epoch, wire_generation)
        session = TimestampedDecodeSession(
            identity,
            origin_pts=0,
            time_base_num=1,
            time_base_den=48_000,
            decoder_factory=lambda: _FakeTimestampedDecoder(identity),
        )
        queue = MappedPcmQueue(
            identity,
            start_sample_offset=0,
            start_ns=1_000,
            pipeline_binding=ticket.binding,
        )
        route_failures = []
        output_gate = RouteOutputCommitLatch(ticket)
        admission = TicketedPcmAdmission(
            self.state, ticket, session, queue,
            on_failure=lambda epoch, reason: route_failures.append((epoch, reason)),
            output_gate=output_gate,
        )
        self._acknowledge_all_ticket_participants(ticket)

        def make_sink():
            return TimestampedDecodeReceiverSink(
                session,
                route_epoch=identity.route_epoch,
                generation=identity.generation,
                test_only=True,
            )

        receiver = StagedReceiver(
            TOKEN, make_sink, lambda epoch: None,
            test_only=True, fence_inflight=True, drain_on_eos=True,
            stage_before_commit=True,
        )
        receiver.prepare(identity.route_epoch)
        sender, accepted = socket.socketpair()
        self.addCleanup(sender.close)
        self.addCleanup(accepted.close)
        errors = []
        packet_read_entered = threading.Event()
        release_packet_read = threading.Event()
        hold_next_packet = threading.Event()

        def gated_record(sock, cancel):
            kind, payload = record(sock, cancel)
            if kind == 2 and hold_next_packet.is_set():
                hold_next_packet.clear()
                packet_read_entered.set()
                if not release_packet_read.wait(2):
                    raise TimeoutError('test packet read gate timed out')
            return kind, payload

        record_patch = patch('quest_audio_receiver.record', gated_record)
        record_patch.start()
        self.addCleanup(record_patch.stop)

        def run_receiver():
            try:
                receiver.receive(identity.route_epoch, accepted)
            except Exception as exc:
                errors.append(exc)

        worker = threading.Thread(target=run_receiver, daemon=True)
        worker.start()
        sender.sendall(
            MAGIC
            + pack(1, json.dumps(CFG).encode())
            + pack(3, struct.pack('>Q', wire_generation))
        )
        self.assertEqual(record(sender)[0], 5)
        self.assertTrue(receiver.wait_ready(identity.route_epoch, 2))
        ac3 = bytes((0x0B, 0x77, 0, 0, 0, 0, 0xE1)) + bytes(121)
        sender.sendall(pack(
            2, struct.pack('>Qqq', wire_generation, 0, 0) + ac3))
        self.assertTrue(admission.pump_one(timeout=0.25))
        self.assertEqual((len(queue.pending), queue.pending_bytes), (1, 1536 * 24))
        clock_qualification = self.state._qualify_live_start_clocks(
            ticket, 1_000, self._clock_policy())
        pipeline_qualification = admission.qualify_pipeline(
            clock_qualification, self._pipeline_policy())
        self.assertIsNotNone(pipeline_qualification)
        self.assertTrue(self.state._schedule_live_start_ticket(
            ticket, clock_qualification, pipeline_qualification))
        hold_next_packet.set()
        sender.sendall(pack(
            2, struct.pack('>Qqq', wire_generation, 1_536, 1_536) + ac3))
        self.assertTrue(packet_read_entered.wait(2))
        self.fake_now_ns = 1_000
        self.assertTrue(self.state._release_live_start_ticket(ticket, 1_000))
        self.assertTrue(self.state._consume_live_start_ticket(ticket))
        self.assertIsNone(admission.pop_due())
        self.assertEqual(len(queue.pending), 1)
        receiver.commit(identity.route_epoch)
        self.assertTrue(output_gate.commit(ticket))
        self.assertTrue(output_gate.allows(ticket))
        release_packet_read.set()
        self.assertTrue(admission.pump_one(timeout=0.25))
        sender.sendall(pack(
            2, struct.pack('>Qqq', wire_generation, 3_072, 3_072) + ac3))
        self.assertTrue(admission.pump_one(timeout=0.25))
        sender.sendall(pack(4))
        worker.join(2)

        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(route_failures, [])
        self.assertIs(session.state, DecodeSessionState.COMPLETED)
        self.assertEqual((len(queue.pending), queue.pending_bytes), (3, 3 * 1536 * 24))
        self.assertTrue(output_gate.allows(ticket))
        scheduled = admission.pop_due()
        self.assertIsNotNone(scheduled)
        self.assertEqual((scheduled.sample_offset, scheduled.sample_count), (0, 1536))
        self.fake_now_ns = 32_001_000
        scheduled = admission.pop_due()
        self.assertIsNotNone(scheduled)
        self.assertEqual((scheduled.sample_offset, scheduled.sample_count), (1536, 1536))
        self.fake_now_ns = 64_001_000
        scheduled = admission.pop_due()
        self.assertIsNotNone(scheduled)
        self.assertEqual((scheduled.sample_offset, scheduled.sample_count), (3072, 1536))

    def test_precommit_staging_requires_the_local_inflight_fence(self):
        with self.assertRaisesRegex(ValueError, 'test-only in-flight fence'):
            StagedReceiver(
                TOKEN, lambda: object(), lambda epoch: None,
                test_only=True, stage_before_commit=True,
            )

    def test_ticketed_admission_revocation_cancels_and_owner_clears_queue(self):
        ticket, session, queue, admission = self._ticketed_admission(sample_count=8)
        self.assertTrue(admission.pump_one())
        self.assertEqual(len(queue.pending), 1)

        admission.request_revoke()

        # A non-owner revoke fences/cancels immediately; PCM storage is cleared
        # only when the queue owner next observes that fence.
        self.assertIs(session.state, DecodeSessionState.CANCELLED)
        self.assertEqual(len(queue.pending), 1)
        self.assertIsNone(admission.pop_due())
        self.assertEqual((len(queue.pending), queue.pending_bytes), (0, 0))
        self.assertTrue(queue.revoked)
        self.assertIs(self.state._live_start_ticket_ledger.phase(ticket),
                      LiveStartPhase.REVOKING)

    def test_ticketed_admission_route_latch_revocation_fences_decoder(self):
        ticket, session, queue, admission = self._ticketed_admission(sample_count=8)
        self.assertTrue(admission.output_gate.revoke(ticket))

        self.assertFalse(admission.pump_one())

        self.assertIs(session.state, DecodeSessionState.CANCELLED)
        self.assertTrue(queue.revoked)
        self.assertEqual((len(queue.pending), queue.pending_bytes), (0, 0))
        self.assertIs(self.state._live_start_ticket_ledger.phase(ticket),
                      LiveStartPhase.REVOKING)

    def test_ticketed_admission_decoder_failure_fences_state_route(self):
        notifications = []
        state_lock_owned = []

        def route_failure(epoch, reason):
            state_lock_owned.append(self.state.lock._is_owned())
            notifications.append((epoch, reason,
                                  self.state.test_audio_route_failed(epoch)))

        ticket, session, queue, admission = self._ticketed_admission(
            on_failure=route_failure)
        session.state = DecodeSessionState.FAILED

        self.assertFalse(admission.pump_one())

        self.assertEqual(notifications, [(
            ticket.binding.route_epoch,
            'ticket or decoder generation is no longer admissible',
            True,
        )])
        self.assertEqual(state_lock_owned, [False])
        self.assertIsNone(self.route.binding)
        self.assertEqual(self.route.phase, 'prepared')
        self.assertTrue(queue.revoked)
        self.assertEqual((len(queue.pending), queue.pending_bytes), (0, 0))
        self.assertIs(self.state._live_start_ticket_ledger.phase(ticket),
                      LiveStartPhase.REVOKING)

    def test_ticketed_admission_surfaces_route_failure_callback_error(self):
        def broken_route_callback(epoch, reason):
            raise RuntimeError('injected route owner failure')

        ticket, session, queue, admission = self._ticketed_admission(
            on_failure=broken_route_callback)
        session.state = DecodeSessionState.FAILED

        with self.assertRaisesRegex(RuntimeError, 'after PCM admission was fenced'):
            admission.pump_one()

        self.assertTrue(queue.revoked)
        self.assertEqual((len(queue.pending), queue.pending_bytes), (0, 0))
        self.assertIs(self.state._live_start_ticket_ledger.phase(ticket),
                      LiveStartPhase.REVOKING)

    def test_selected_stream_can_be_set_before_live_route_binding(self):
        self.assertEqual(self.state.snapshot()['selected_audio_stream'], 2)
        self.assertEqual(self.route.binding[3], self.media_id)
        self.assertEqual(self.route.binding[4], self.state.snapshot()['revision'])

    def test_state_owns_exact_ticket_and_deadline_release(self):
        ticket = self._ready_ticket()
        self.assertEqual(ticket.binding.clock_domain_id, self.state.clock_domain_id)
        self.assertFalse(self.state._release_live_start_ticket(ticket, 999))
        self.assertFalse(self.state._live_start_ticket_authorizes_admission(ticket))
        self.assertTrue(self.state._release_live_start_ticket(ticket, 1_000))
        self.assertTrue(self.state._live_start_ticket_authorizes_admission(ticket))
        self.assertFalse(self.state._release_live_start_ticket(ticket, 1_000))

    def test_consuming_release_advances_exact_route_revision_once(self):
        ticket = self._ready_ticket()
        revision = self.state.revision
        self.fake_now_ns = 1_000
        self.assertTrue(self.state._release_live_start_ticket(ticket, 1_000))
        self.assertTrue(self.state._consume_live_start_ticket(ticket))
        self.assertTrue(self.state.playing)
        self.assertEqual(self.state.revision, revision + 1)
        self.assertEqual(self.route.binding[4], self.state.revision)
        self.assertEqual(self.route.phase, 'playing')
        self.assertTrue(self.state._live_start_ticket_authorizes_admission(ticket))
        self.assertFalse(self.state._consume_live_start_ticket(ticket))

    def test_deadline_timer_rearms_early_then_releases_at_exact_target(self):
        ticket = self.state._reserve_live_start_ticket()
        for participant in ticket.binding.participants:
            for kind in ('ready', 'armed', 'muted'):
                self.assertTrue(self.state._acknowledge_live_start_ticket(
                    ticket, kind, participant))
        self.assertTrue(self._schedule(ticket))
        first = self.timers[-1]
        self.assertTrue(first.started)
        self.assertAlmostEqual(first.delay, 500 / 1_000_000_000)
        self.fake_now_ns = 900
        first.fire()
        self.assertIs(self.state._live_start_ticket_ledger.phase(ticket), LiveStartPhase.SCHEDULED)
        second = self.timers[-1]
        self.assertIsNot(first, second)
        self.assertAlmostEqual(second.delay, 100 / 1_000_000_000)
        self.fake_now_ns = 1_000
        second.fire()
        self.assertIs(self.state._live_start_ticket_ledger.phase(ticket), LiveStartPhase.RELEASED)
        self.assertTrue(self.state._live_start_ticket_authorizes_admission(ticket))
        self.assertFalse(self.state.playing)

    def test_deadline_timer_revokes_late_start_without_sliding_target(self):
        ticket = self.state._reserve_live_start_ticket()
        for participant in ticket.binding.participants:
            for kind in ('ready', 'armed', 'muted'):
                self.state._acknowledge_live_start_ticket(ticket, kind, participant)
        self.assertTrue(self._schedule(ticket))
        self.fake_now_ns = 1_000 + 50_000_001
        self.timers[-1].fire()
        self.assertIs(self.state._live_start_ticket_ledger.phase(ticket), LiveStartPhase.REVOKING)
        self.assertEqual(self.state._live_start_ticket_ledger.deadline(ticket), 1_000)
        self.assertEqual(self.state._live_start_ticket_ledger.reason(ticket), 'missed_deadline')
        self.assertTrue(self.state._acknowledge_live_start_teardown(ticket))

    def test_deadline_timer_revokes_if_monotonic_clock_regresses(self):
        ticket = self._ready_ticket()
        self.fake_now_ns = 499
        self.timers[-1].fire()
        self.assertIs(self.state._live_start_ticket_ledger.phase(ticket), LiveStartPhase.REVOKING)
        self.assertEqual(self.state._live_start_ticket_ledger.reason(ticket), 'clock_regression')
        self.assertIsNone(self.state._live_start_deadline_timer)
        self.assertTrue(self.state._acknowledge_live_start_teardown(ticket))

    def test_state_change_cancels_pending_deadline_without_joining_timer(self):
        ticket = self._ready_ticket()
        timer = self.state._live_start_deadline_timer
        self.state.update({'position': 1.0})
        self.assertTrue(timer.cancelled)
        self.assertIs(self.state._live_start_ticket_ledger.phase(ticket), LiveStartPhase.REVOKING)

    def test_timer_start_failure_revokes_ticket(self):
        ticket = self.state._reserve_live_start_ticket()
        for participant in ticket.binding.participants:
            for kind in ('ready', 'armed', 'muted'):
                self.state._acknowledge_live_start_ticket(ticket, kind, participant)

        class BrokenTimer(_FakeTimer):
            def start(self):
                raise RuntimeError('timer thread unavailable')

        self.state._live_start_timer_factory = lambda delay, callback, *, args: BrokenTimer(
            delay, callback, args=args)
        qualification = self.state._qualify_live_start_clocks(
            ticket, 1_000, self._clock_policy())
        self.assertIsNotNone(qualification)
        evidence = self._pipeline_evidence(ticket, 1_000)
        pipeline_qualification = self.state._qualify_live_start_pipeline(
            ticket, qualification, evidence, self._pipeline_policy())
        self.assertIsNotNone(pipeline_qualification)
        self.assertFalse(self.state._schedule_live_start_ticket(
            ticket, qualification, pipeline_qualification))
        self.assertIs(self.state._live_start_ticket_ledger.phase(ticket), LiveStartPhase.REVOKING)
        self.assertEqual(self.state._live_start_ticket_ledger.reason(ticket), 'route_failed')
        self.assertTrue(self.state._acknowledge_live_start_teardown(ticket))

    def test_revision_change_revokes_and_requires_teardown_ack_before_replacement(self):
        ticket = self._ready_ticket()
        self.assertTrue(self.state._release_live_start_ticket(ticket, 1_000))
        self.state.update({'position': 1.0})
        self.assertIs(self.state._live_start_ticket_ledger.phase(ticket), LiveStartPhase.REVOKING)
        self.assertFalse(self.state._live_start_ticket_authorizes_admission(ticket))
        with self.assertRaisesRegex(RuntimeError, 'prerequisites unavailable'):
            self.state._reserve_live_start_ticket()
        self.assertTrue(self.state._acknowledge_live_start_teardown(ticket))
        self._bind_route(session='replacement-route-session')
        replacement = self.state._reserve_live_start_ticket()
        self.assertNotEqual(replacement.generation, ticket.generation)
        self.assertFalse(self.state._acknowledge_live_start_ticket(
            ticket, 'ready', self.viewer_a))

    def test_route_session_replacement_revokes_on_admission_check(self):
        ticket = self._ready_ticket()
        self.assertTrue(self.state._release_live_start_ticket(ticket, 1_000))
        with self.state.lock:
            self.route.binding = (
                18, self.viewer_a, 'different-route-session',
                self.state.media_id, self.state.revision)
        self.assertFalse(self.state._live_start_ticket_authorizes_admission(ticket))
        self.assertIs(self.state._live_start_ticket_ledger.phase(ticket), LiveStartPhase.REVOKING)
        self.assertEqual(self.state._live_start_ticket_ledger.reason(ticket), 'stale_binding')
        self.assertTrue(self.state._acknowledge_live_start_teardown(ticket))

    def test_roster_change_revokes_ticket_before_joining_new_viewer(self):
        ticket = self.state._reserve_live_start_ticket()
        previous_generation = ticket.binding.roster_generation
        added = self.state.join()
        self.assertIsNotNone(added)
        self.assertEqual(self.state._playback_roster_generation, previous_generation + 1)
        self.assertIs(self.state._live_start_ticket_ledger.phase(ticket), LiveStartPhase.REVOKING)
        self.assertFalse(self.state._live_start_ticket_authorizes_admission(ticket))
        self.assertTrue(self.state._acknowledge_live_start_teardown(ticket))

    def test_active_live_route_blocks_track_change(self):
        selection = self.state.snapshot()
        self.route.binding = (18, self.viewer_a, 'active-session', self.media_id,
                              selection['revision'])
        with self.assertRaisesRegex(AudioUnavailable, 'track_selection_unavailable'):
            self.state.audio_tracks()

    def test_reservation_requires_selected_audio_and_exact_two_viewers(self):
        with self.state.lock:
            self.state.selected_audio_stream = None
        with self.assertRaisesRegex(RuntimeError, 'prerequisites unavailable'):
            self.state._reserve_live_start_ticket()
        self._bind_route()
        added = self.state.join()
        self.assertIsNotNone(added)
        self.route.phase = 'await_attach'
        self.route.binding = (19, self.viewer_a, 'wrong-roster-session', self.media_id,
                              self.state.revision)
        with self.assertRaisesRegex(RuntimeError, 'prerequisites unavailable'):
            self.state._reserve_live_start_ticket()

    def test_close_revokes_exact_ticket_and_requires_teardown_ack(self):
        ticket = self.state._reserve_live_start_ticket()
        self.assertTrue(self.state.close())
        self.assertIs(self.state._live_start_ticket_ledger.phase(ticket), LiveStartPhase.REVOKING)
        self.assertFalse(self.state._live_start_ticket_authorizes_admission(ticket))
        self.assertTrue(self.state._acknowledge_live_start_teardown(ticket))
        self.assertIsNone(self.state._live_start_ticket)

    def test_clock_qualification_requires_fresh_exact_two_clock_roster(self):
        ticket = self.state._reserve_live_start_ticket()
        qualification = self.state._qualify_live_start_clocks(
            ticket, 1_000, self._clock_policy())
        self.assertIsNotNone(qualification)
        self.assertEqual(qualification.binding, ticket.binding)
        self.assertEqual(qualification.server_clock_id, self.state.clock_domain_id)
        self.assertEqual(len(qualification.deadline_windows_ns), 2)
        self.assertLessEqual(
            qualification.policy.max_pair_skew_ns,
            self._clock_policy().max_pair_skew_ns)

        self.state.clock_samples.pop(self.viewer_b)
        self.state._clock_generation += 1
        self.assertIsNone(self.state._qualify_live_start_clocks(
            ticket, 1_000, self._clock_policy()))

    def test_clock_qualification_rejects_stale_sample_and_short_lead(self):
        ticket = self.state._reserve_live_start_ticket()
        self.assertIsNone(self.state._qualify_live_start_clocks(
            ticket, 1_000, self._clock_policy(max_sample_age_ns=100)))
        # Both samples are fresh now, but would age past policy before release.
        self.assertIsNone(self.state._qualify_live_start_clocks(
            ticket, 2_000, self._clock_policy(max_sample_age_ns=1_000)))
        # The older sample lands exactly on the inclusive deadline-age boundary.
        self.assertIsNotNone(self.state._qualify_live_start_clocks(
            ticket, 1_000, self._clock_policy(max_sample_age_ns=870)))
        self.assertIsNone(self.state._qualify_live_start_clocks(
            ticket, 550, self._clock_policy()))

    def test_clock_qualification_rejects_excessive_uncertainty_or_pair_skew(self):
        ticket = self.state._reserve_live_start_ticket()
        self.assertIsNone(self.state._qualify_live_start_clocks(
            ticket, 1_000, self._clock_policy(max_total_uncertainty_twice_ns=1)))
        self.assertIsNone(self.state._qualify_live_start_clocks(
            ticket, 1_000, self._clock_policy(max_pair_skew_ns=0)))

    def test_pipeline_qualification_requires_fresh_exact_queued_pcm(self):
        ticket = self.state._reserve_live_start_ticket()
        clock = self.state._qualify_live_start_clocks(
            ticket, 1_000, self._clock_policy())
        self.assertIsNotNone(clock)
        evidence = self._pipeline_evidence(ticket, 1_000)
        qualification = self.state._qualify_live_start_pipeline(
            ticket, clock, evidence, self._pipeline_policy())
        self.assertIsNotNone(qualification)
        self.assertEqual(qualification.evidence.queued_samples, 1536)

        insufficient = self._pipeline_evidence(ticket, 1_000, sample_count=768)
        self.assertIsNone(self.state._qualify_live_start_pipeline(
            ticket, clock, insufficient, self._pipeline_policy()))
        stale = self._pipeline_evidence(ticket, 1_000, observed_ns=300)
        self.assertIsNone(self.state._qualify_live_start_pipeline(
            ticket, clock, stale, self._pipeline_policy()))
        wrong_binding = self._pipeline_evidence(
            ticket, 1_000, binding=replace(ticket.binding, state_revision=99))
        self.assertIsNone(self.state._qualify_live_start_pipeline(
            ticket, clock, wrong_binding, self._pipeline_policy()))
        wrong_deadline = self._pipeline_evidence(ticket, 1_000, start_ns=1_001)
        self.assertIsNone(self.state._qualify_live_start_pipeline(
            ticket, clock, wrong_deadline, self._pipeline_policy()))
        self.assertIsNone(self.state._qualify_live_start_pipeline(
            ticket, clock, None, self._pipeline_policy()))

    def test_qualified_clock_evidence_is_fenced_to_sample_generation(self):
        ticket = self.state._reserve_live_start_ticket()
        qualification = self.state._qualify_live_start_clocks(
            ticket, 1_000, self._clock_policy())
        self.assertIsNotNone(qualification)
        evidence = self._pipeline_evidence(ticket, 1_000)
        pipeline_qualification = self.state._qualify_live_start_pipeline(
            ticket, qualification, evidence, self._pipeline_policy())
        self.assertIsNotNone(pipeline_qualification)
        self.state._clock_generation += 1
        self.assertFalse(self.state._schedule_live_start_ticket(
            ticket, qualification, pipeline_qualification))
        self.assertIs(self.state._live_start_ticket_ledger.phase(ticket), LiveStartPhase.PREPARING)

    def test_scheduled_ticket_freezes_clock_roster_until_release_or_revoke(self):
        ticket = self._ready_ticket()
        clock_generation = self.state._clock_generation
        client_clock_id = self.state.clock_client_ids[self.viewer_a]
        self.assertIsNone(self.state.issue_clock_exchange(
            self.viewer_a, client_clock_id, 400, self.state.clock_domain_id))
        self.assertIsNone(self.state.clock_roster_snapshot(self.state.clock_domain_id))
        self.assertEqual(self.state._clock_generation, clock_generation)
        self.assertTrue(self.state._request_live_start_ticket_revoke(ticket))
        self.assertTrue(self.state._acknowledge_live_start_teardown(ticket))

    def test_clearing_clock_evidence_revokes_a_scheduled_ticket(self):
        ticket = self._ready_ticket()
        self.state.clear_clock_measurements()
        self.assertIs(self.state._live_start_ticket_ledger.phase(ticket), LiveStartPhase.REVOKING)
        self.assertFalse(self.state._live_start_ticket_authorizes_admission(ticket))
        self.assertTrue(self.state._acknowledge_live_start_teardown(ticket))

    def test_consumption_after_release_lateness_bound_fails_closed(self):
        ticket = self._ready_ticket()
        target = self.state._live_start_ticket_ledger.deadline(ticket)
        self.assertTrue(self.state._release_live_start_ticket(ticket, target))
        self.fake_now_ns = target + self.state._live_start_ticket_ledger.max_lateness_ns + 1
        self.assertFalse(self.state._consume_live_start_ticket(ticket))
        self.assertIs(self.state._live_start_ticket_ledger.phase(ticket), LiveStartPhase.REVOKING)
        self.assertFalse(self.state.playing)

    def test_consumed_ticket_is_revoked_by_next_state_command(self):
        ticket = self._ready_ticket()
        self.fake_now_ns = 1_000
        self.assertTrue(self.state._release_live_start_ticket(ticket, 1_000))
        self.assertTrue(self.state._consume_live_start_ticket(ticket))
        self.assertTrue(self.state.playing)
        self.state.update({'playing': False})
        self.assertIs(self.state._live_start_ticket_ledger.phase(ticket), LiveStartPhase.REVOKING)
        self.assertFalse(self.state._live_start_ticket_authorizes_admission(ticket))
        self.assertFalse(self.state.playing)


class StateAudioHostClockTests(unittest.TestCase):
    def test_state_and_clock_exchange_use_shared_audio_host_clock(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            state = State([Path(temp_dir)], b'x' * 32, allow_no_code=True)
            self.addCleanup(state.close)
            self.assertIs(state._live_start_clock_ns, audio_host_clock_ns)

            token = state.join()
            now_values = iter((1_000_000_000, 1_000_000_200))
            state._live_start_clock_ns = lambda: next(now_values)
            result = state.issue_clock_exchange(
                token, 'client-clock', 2_000_000_000, 'server-clock')

        self.assertEqual(result['server_receive_ns'], 1_000_000_000)
        self.assertEqual(result['server_send_ns'], 1_000_000_200)


if __name__ == '__main__':
    unittest.main()
