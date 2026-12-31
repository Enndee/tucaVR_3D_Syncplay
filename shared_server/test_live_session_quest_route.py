import http.client
import json
import socket
import struct
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from audio_timing import MappedPcmQueue
from server import create_server
from quest_audio_receiver import MAGIC, ProtocolError, record
from live_session_quest_route import TicketedLivePcmPipeline
from portaudio_clock_bridge import PortAudioClockPolicy
from portaudio_scheduled_output import (
    PortAudioScheduledOutputFactory,
    build_portaudio_ticketed_live_pcm_pipeline,
)
from scheduled_live_ticket import LiveStartClockPolicy, LiveStartPipelinePolicy, LiveStartPhase
from ticketed_pcm_admission import TicketedPcmAdmission
from timestamped_decode_receiver import TimestampedDecodeReceiverSink
from timestamped_decode_session import (
    DecodeSessionState,
    DecodedAudioFrame,
    DecoderGeneration,
    TimestampedDecodeSession,
)
from test_quest_audio_receiver import CFG, frame, pack
import test_quest_audio_http


class _FakeTimestampedDecoder:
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


class LiveRouteTests(unittest.TestCase):
    request = test_quest_audio_http.QuestAudioHTTPTests.request
    tearDown = test_quest_audio_http.QuestAudioHTTPTests.tearDown
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        (root / 'movie.mp4').write_bytes(b'x')
        self.written = threading.Event()
        self.written_packets = []
        self.sinks = []
        outer = self
        class Sink:
            def __init__(self, endpoint, index, confirm_audible, failure_event, *, route_cancel):
                self.args = endpoint, index, confirm_audible
                self.route_cancel = route_cancel
                self.closed = False
                outer.sinks.append(self)
            def start(self):
                pass
            def write_packet(self, data, **timing):
                outer.written_packets.append((bytes(data), timing))
                outer.written.set()
            def close(self):
                self.closed = True
        with patch('live_51_sink.LiveAc3Sink', Sink):
            self.server = create_server('127.0.0.1', 0, [root], b'x' * 32,
                allow_no_code=True, preload_participants=1,
                quest_audio_live=dict(endpoint='explicit', device_index=4, confirm_audible=True))
        self.assertEqual(self.server.state.clock_domain_id, self.server.clock_domain_id)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.token = self.server.state.join()
        state = self.server.state
        media = state.library.browse(state.library.browse()[0]['id'])[0]['id']
        state.update({'media_id': media, 'preload_required': True})
        _, selected_path = state.library.resolve(media)
        state.selected_audio_stream = 0
        state.selected_audio_track_ordinal = 0
        state._selected_audio_profile = {
            'codec_name': 'ac3', 'sample_rate': 48000, 'channels': 6,
            'channel_layout': '5.1(side)',
        }
        state._selected_audio_source = (
            selected_path, state.library.file_signature(selected_path.stat()))
        state.preload_clients[self.token] = dict(mode='ready', expiry=time.monotonic() + 60, sha256='a' * 64, size=1)
        state.readiness(self.token, {'capability': 'seek_landing_v1'})

    def _prepare_live_route_with_preparing_ticket(self):
        follower = self.server.state.join()
        state = self.server.state
        state.preload_clients[follower] = dict(
            mode='ready', expiry=time.monotonic() + 60, sha256='a' * 64, size=1)
        state.readiness(follower, {'capability': 'seek_landing_v1'})
        _, lease = self.request('/api/v1/quest-audio/request', {})
        _, bootstrap = self.request('/api/v1/quest-audio/bootstrap', lease)
        barrier = bootstrap['seek_barrier']
        ack = dict(capability='seek_landing_v1',
                   landed_pts_seconds=barrier['target_seconds'], **barrier)
        self.assertEqual(self.request('/api/v1/readiness', ack)[0], 200)
        self.assertEqual(self.request(
            '/api/v1/readiness', ack, token=follower)[0], 200)
        self.assertEqual(self.request('/api/v1/quest-audio/armed', lease)[0], 200)
        status, ticket_status = self.request('/api/v1/quest-audio/reserve-start', {
            'epoch': lease['epoch'], 'session': lease['session']})
        self.assertEqual(status, 200)
        ticket = state._live_start_ticket
        self.assertIsNotNone(ticket)
        self.assertEqual(ticket_status['generation'], ticket.generation)
        self.assertIs(state._live_start_ticket_ledger.phase(ticket),
                      LiveStartPhase.PREPARING)
        return state, state._test_audio_route, lease, follower, ticket

    def test_participant_unavailable_waits_for_teardown_and_is_idempotent(self):
        _state, _route, lease, follower, _ticket = \
            self._prepare_live_route_with_preparing_ticket()
        route = self.server.quest_audio_route
        entered, release = threading.Event(), threading.Event()
        original_wait = route.wait_teardown

        def blocked_wait(timeout=None):
            entered.set()
            if not release.wait(2):
                raise TimeoutError('participant teardown acknowledgement gate timed out')
            return original_wait(timeout)

        route.wait_teardown = blocked_wait
        result = {}
        body = {'epoch': lease['epoch'], 'session': lease['session']}

        def report_unavailable(token):
            try:
                result['response'] = self.request(
                    '/api/v1/quest-audio/unavailable', body, token=token)
            except Exception as exc:
                result['error'] = exc

        request = threading.Thread(target=report_unavailable, args=(follower,), daemon=True)
        request.start()
        try:
            self.assertTrue(entered.wait(1), 'unavailable handler did not wait for route teardown')
            request.join(.05)
            self.assertTrue(request.is_alive(), 'unavailable ACK arrived before teardown completed')
        finally:
            release.set()
            request.join(2)
            original_wait(2)

        self.assertNotIn('error', result, result)
        status, response = result['response']
        self.assertEqual(status, 200)
        self.assertTrue(response['teardown_complete'])
        self.assertEqual(self.request('/api/v1/quest-audio/unavailable', body,
                                      token=self.token)[0], 200)
        self.assertFalse(route.control.snapshot()['teardown_pending'])

    def test_follower_armed_ack_survives_pre_ticket_session_snapshot_race(self):
        state, _route, lease, follower, ticket = \
            self._prepare_live_route_with_preparing_ticket()

        # This models H2 posting its pre-ticket /session snapshot after H1 has
        # atomically reserved the PREPARING ticket for the same route lease.
        status, response = self.request(
            '/api/v1/quest-audio/armed', lease, token=follower)
        self.assertEqual(status, 200)
        self.assertTrue(response['armed'])
        record = state._live_start_ticket_ledger._record(ticket)
        self.assertIn(follower, record.armed)
        self.assertFalse(state.playing)
        self.assertEqual(self.sinks, [])

    def test_successful_route_teardown_releases_revoked_live_start_ticket(self):
        state, route, lease, _follower, ticket = \
            self._prepare_live_route_with_preparing_ticket()
        self.assertTrue(state._request_live_start_ticket_revoke(ticket, 'cancelled'))

        route.invalidate(lease['epoch'])
        self.assertTrue(route.wait_teardown(3))
        self.assertIsNone(state._live_start_ticket)
        self.assertIsNone(state._live_start_ticket_ledger.phase(ticket))
        self.assertFalse(state.playing)
        self.assertEqual(self.sinks, [])

    def test_selected_live_audio_source_must_remain_current(self):
        state = self.server.state
        route = state._test_audio_route
        _, path = state.library.resolve(state.media_id)
        self.assertTrue(state.selected_audio_source_is_current())
        path.write_bytes(b'replaced movie contents')
        self.assertFalse(state.selected_audio_source_is_current())
        with self.assertRaisesRegex(RuntimeError, 'selected host audio stream is stale'):
            route.reserve_request(self.token)
        with self.assertRaisesRegex(ValueError, 'host source changed after audio stream selection'):
            route._validate_ticketed_source_identity({})
        self.assertIsNone(route.binding)

    def test_live_commit_requires_all_mutes_and_pause_closes(self):
        follower = self.server.state.join()
        state = self.server.state
        state.preload_clients[follower] = dict(mode='ready', expiry=time.monotonic() + 60, sha256='a' * 64, size=1)
        state.readiness(follower, {'capability': 'seek_landing_v1'})
        _, lease = self.request('/api/v1/quest-audio/request', {})
        self.assertEqual(lease['mode'], 'live_pcm_51_v1')
        self.assertEqual(self.request('/api/v1/session')[1]['quest_audio']['mode'], 'live_pcm_51_v1')
        _, start = self.request('/api/v1/quest-audio/bootstrap', lease)
        barrier = start['seek_barrier']
        ack = dict(capability='seek_landing_v1', landed_pts_seconds=barrier['target_seconds'], **barrier)
        self.assertEqual(self.request('/api/v1/readiness', ack)[0], 200)
        for token, client_clock_id, send_ns in (
                (self.token, 'a' * 32, 100), (follower, 'b' * 32, 200)):
            status, payload = self.request(
                '/api/v1/clock/exchange',
                {'client_clock_id': client_clock_id, 'client_send_ns': send_ns},
                token=token)
            self.assertEqual(status, 200)
            receipt = dict(payload, client_receive_ns=send_ns + 50)
            status, payload = self.request('/api/v1/clock/receipt', receipt, token=token)
            self.assertEqual(status, 200)
            self.assertTrue(payload['accepted'])
        self.assertEqual(sum(len(samples) for samples in state.clock_samples.values()), 2)
        self.assertEqual(self.request('/api/v1/readiness', ack, token=follower)[0], 200)
        self.assertEqual(self.request('/api/v1/quest-audio/start', lease)[0], 409)
        self.assertEqual(self.request('/api/v1/quest-audio/attached', lease)[0], 409)
        self.assertFalse(state.playing)
        self.assertTrue(self.request('/api/v1/session')[1]['quest_audio']['leader'])
        follower_snapshot = self.request('/api/v1/session', token=follower)[1]['quest_audio']
        self.assertFalse(follower_snapshot['leader'])
        self.assertTrue(follower_snapshot['participant'])
        self.assertEqual(self.request('/api/v1/quest-audio/armed', lease)[0], 200)
        self.assertEqual(self.request('/api/v1/quest-audio/attached', lease)[0], 409)
        self.assertEqual(self.request('/api/v1/quest-audio/armed', lease, token=follower)[0], 200)
        self.assertEqual(self.request('/api/v1/quest-audio/attached', lease)[0], 200)
        # Attach invalidates pre-live diagnostic samples. New samples/replies
        # cannot extend the roster once live output is commit-capable.
        self.assertEqual(state.clock_samples, {})
        self.assertEqual(state.clock_pending, {})
        for token, client_clock_id, send_ns in (
                (self.token, 'a' * 32, 100), (follower, 'b' * 32, 200)):
            status, payload = self.request(
                '/api/v1/clock/exchange',
                {'client_clock_id': client_clock_id, 'client_send_ns': send_ns},
                token=token)
            self.assertEqual(status, 200)
            receipt = dict(payload, client_receive_ns=send_ns + 50)
            status, payload = self.request('/api/v1/clock/receipt', receipt, token=token)
            self.assertEqual(status, 200)
            self.assertFalse(payload['accepted'])
            self.assertIsNone(state.clock_samples.get(token))
        self.assertEqual(self.request('/api/v1/clock/roster')[0], 409)
        with socket.create_connection(('127.0.0.1', lease['port']), timeout=3) as sender:
            sender.settimeout(3)
            sender.sendall(MAGIC + pack(1, json.dumps(dict(CFG, token=lease['token'])).encode()) + pack(3, struct.pack('>Q', 1)))
            self.assertEqual(record(sender)[0], 5)
            self.assertTrue(state._test_audio_route._silent_receiver.wait_ready(lease['epoch'], 2))
            receiver = state._test_audio_route._silent_receiver
            with self.assertRaisesRegex(RuntimeError, 'not committed'):
                receiver.sink.write_packet(frame(), route_epoch=lease['epoch'], generation=1,
                                           pts=0, dts=0, time_base_num=1, time_base_den=90000)
            self.assertEqual(self.sinks, [])
            self.assertEqual(self.request('/api/v1/quest-audio/test-commit', lease)[0], 409)
            self.assertEqual(self.request('/api/v1/quest-audio/commit', lease)[0], 409)

            self.assertEqual(self.request('/api/v1/quest-audio/muted', lease)[0], 200)
            self.assertEqual(self.request('/api/v1/quest-audio/commit', lease)[0], 409)
            self.assertEqual(self.sinks, [])
            self.assertEqual(self.request('/api/v1/quest-audio/muted', lease, token=follower)[0], 200)
            route = state._test_audio_route
            with state.lock:  # Exercise the commit gate before the watchdog can run.
                previous = route._armed_deadlines[follower]
                route._armed_deadlines[follower] = time.monotonic() - 1
                try:
                    for commit in (route.commit, route.commit_live):
                        with self.assertRaisesRegex(RuntimeError, 'fresh participant armed'):
                            commit(self.token, lease['epoch'], lease['session'])
                    self.assertTrue(route._silent_receiver.wait_ready(lease['epoch'], 0))
                    self.assertEqual(self.sinks, [])
                finally:
                    route._armed_deadlines[follower] = previous
            with state.lock:
                state._test_audio_route._mute_deadlines[follower] = time.monotonic() - 1
            self.assertEqual(self.request('/api/v1/quest-audio/commit', lease)[0], 409)
            self.assertEqual(self.request('/api/v1/quest-audio/muted', lease, token=follower)[0], 200)
            self.assertEqual(self.request('/api/v1/quest-audio/commit', lease)[0], 200)
            sender.sendall(pack(2, struct.pack('>Qqq', 1, 0, 0) + frame()))
            # The read already in flight at commit is deliberately discarded.
            time.sleep(.1)
            sender.sendall(pack(2, struct.pack('>Qqq', 1, 1, 1) + frame()))
            self.assertTrue(self.written.wait(2))
            self.assertEqual(self.sinks[0].args, ('explicit', 4, True))
            # Simulate a follower that vanished without a disconnect message.
            # No HTTP poll is needed for the watchdog to stop output.
            route = state._test_audio_route
            self.assertIs(self.sinks[0].route_cancel, route._silent_receiver.cancel)
            with state.lock:
                route._mute_deadlines[follower] = time.monotonic() - 1
                # Force the post-start grace period to have elapsed as well;
                # otherwise the watchdog correctly defers mute-lease checks.
                route._mute_grace = time.monotonic() - 1
            deadline = time.monotonic() + 2
            while not self.sinks[0].closed and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertTrue(self.sinks[0].closed)
            # Teardown closes the sink before the same locked operation pauses.
            with state.lock:
                self.assertFalse(state.playing)
            self.assertEqual(self.request('/api/v1/quest-audio/muted', lease, token=follower)[0], 409)
            self.assertEqual(self.request('/api/v1/quest-audio/commit', lease)[0], 409)

    def test_attached_consumes_exact_released_ticket_without_opening_sink(self):
        self._exercise_timestamped_route(coordinated=False)

    def test_two_viewers_arm_before_future_pcm_presentation_over_http(self):
        self._exercise_timestamped_route(coordinated=True)

    def test_server_commits_primed_route_without_a_deadline_http_round_trip(self):
        self._exercise_timestamped_route(coordinated=True, server_completes=True)

    def test_pause_after_early_commit_discards_all_pcm_before_presentation(self):
        self._exercise_timestamped_route(
            coordinated=True, server_completes=True, cancel_before_start=True)

    def test_decoder_cancellation_after_priming_prevents_scheduled_output_commit(self):
        self._exercise_timestamped_route(
            coordinated=True, server_completes=True, decoder_cancel_before_release=True)

    def test_ticketed_receiver_primes_exact_ticket_pcm_queue_before_release(self):
        self._exercise_timestamped_route(
            coordinated=False, ticketed_receiver=True)

    def test_ticketed_route_builder_primes_and_releases_fake_scheduled_output(self):
        class FakeStream:
            def __init__(self, **settings):
                self.settings = settings
                self.started = False
                self.closed = False

            @property
            def time(self):
                return time.perf_counter() - 100.0

            def start(self):
                self.started = True

            def abort(self, *, ignore_errors):
                self.closed = True

            def close(self, *, ignore_errors):
                self.closed = True

        class FakeSoundDevice:
            class CallbackAbort(Exception):
                pass

            class CallbackStop(Exception):
                pass

            def __init__(self):
                self.streams = []

            @staticmethod
            def query_devices(index):
                return {'hostapi': 3, 'max_output_channels': 8, 'index': index}

            @staticmethod
            def query_hostapis(index):
                return {'name': 'Windows WASAPI', 'index': index}

            @staticmethod
            def WasapiSettings(**options):
                return options

            @staticmethod
            def check_output_settings(**_settings):
                return None

            def RawOutputStream(self, **settings):
                stream = FakeStream(**settings)
                self.streams.append(stream)
                return stream

        class NonSilentDecoder:
            CHANNEL_VALUES = (0.1, 0.2, 0.3, 0.4, 0.5, 0.6)

            def __init__(self, identity):
                self.identity = identity
                self.closed = False

            def decode(self, packet):
                return (DecodedAudioFrame(
                    identity=self.identity,
                    pts=packet.pts,
                    time_base_num=1,
                    time_base_den=48_000,
                    sample_rate=48_000,
                    channels=6,
                    sample_count=1_536,
                    pcm_f32le=(struct.pack('<6f', *self.CHANNEL_VALUES) * 1_536),
                ),)

            def flush(self):
                return ()

            def close(self):
                self.closed = True

        # Recreate the route with the ticketed pipeline present at construction,
        # matching the production hook and receiver ownership lifecycle.
        fake_sd = FakeSoundDevice()
        output_factory = PortAudioScheduledOutputFactory(
            endpoint_id='fake-endpoint',
            device_index=7,
            clock_policy=PortAudioClockPolicy(
                sample_window=8,
                minimum_samples=2,
                minimum_span_ns=1_000_000,
                maximum_sample_age_ns=1_000_000_000,
                maximum_uncertainty_ns=100_000_000,
                maximum_relative_drift_ppb=500_000_000,
                maximum_future_projection_ns=100_000_000,
            ),
            endpoint_check_interval_seconds=0.01,
            blocksize_frames=256,
            max_lateness_ns=50_000_000,
            max_blocks=8,
            max_bytes=65_536,
            sounddevice_module=fake_sd,
            endpoint_identity=lambda _sd, _index: 'fake-endpoint',
            endpoint_index_resolver=lambda _sd, _endpoint_id: 7,
        )
        ticketed_pipeline = build_portaudio_ticketed_live_pcm_pipeline(
            output_factory,
            clock_policy=LiveStartClockPolicy(
                max_sample_age_ns=10_000_000_000,
                max_uncertainty_twice_ns=1_000_000_000,
                max_offset_deviation_twice_ns=1_000_000_000,
                max_total_uncertainty_twice_ns=1_000_000_000,
                max_relative_drift_ppb=1_000_000,
                max_pair_skew_ns=1_000_000_000,
                minimum_lead_ns=1,
            ),
            pipeline_policy=LiveStartPipelinePolicy(
                minimum_queued_samples=1_536,
                maximum_evidence_age_ns=1_000_000_000,
            ),
            presentation_lead_ns=1_000_000_000,
            arming_window_ns=300_000_000,
            decoder_factory_provider=lambda identity: lambda: NonSilentDecoder(identity),
            startup_timeout_seconds=3.0,
            drain_timeout_seconds=3.0,
            submit_ahead_ns=50_000_000,
            queue_owner_poll_seconds=0.005,
            max_lateness_ns=50_000_000,
            pcm_capacity=8,
            pcm_byte_capacity=1_048_576,
            max_decoder_records=8,
            max_decoder_bytes=1_048_576,
            max_output_blocks=8,
            max_output_bytes=65_536,
            cleanup_timeout=1.0,
        )
        real_create_server = create_server
        self.tearDown()

        def create_ticketed_test_server(*args, **kwargs):
            kwargs['_ticketed_live_pipeline'] = ticketed_pipeline
            return real_create_server(*args, **kwargs)

        with patch('test_live_session_quest_route.create_server',
                   side_effect=create_ticketed_test_server):
            self.setUp()

        state = self.server.state
        follower = state.join()
        state.preload_clients[follower] = dict(
            mode='ready', expiry=time.monotonic() + 60,
            sha256='a' * 64, size=1)
        state.readiness(follower, {'capability': 'seek_landing_v1'})
        _, lease = self.request('/api/v1/quest-audio/request', {})
        _, bootstrap = self.request('/api/v1/quest-audio/bootstrap', lease)
        barrier = bootstrap['seek_barrier']
        ack = dict(capability='seek_landing_v1',
                   landed_pts_seconds=barrier['target_seconds'], **barrier)
        self.assertEqual(self.request('/api/v1/readiness', ack)[0], 200)
        self.assertEqual(self.request('/api/v1/readiness', ack, token=follower)[0], 200)
        for token, clock_id, send_ns in (
                (self.token, 'a' * 32, 100), (follower, 'b' * 32, 200)):
            _, exchange = self.request('/api/v1/clock/exchange', {
                'client_clock_id': clock_id, 'client_send_ns': send_ns,
            }, token=token)
            receipt = dict(exchange, client_receive_ns=send_ns + 50)
            self.assertTrue(self.request(
                '/api/v1/clock/receipt', receipt, token=token)[1]['accepted'])

        route = self.server.quest_audio_route
        reserve_status, ticket_status = self.request(
            '/api/v1/quest-audio/reserve-start', {
                'epoch': lease['epoch'], 'session': lease['session'],
            })
        self.assertEqual(reserve_status, 200)
        ticket = state._live_start_ticket
        self.assertEqual(ticket_status['phase'], 'preparing')
        ticket_lease = dict(lease, ticket_generation=ticket.generation)
        for token in (self.token, follower):
            self.assertEqual(self.request(
                '/api/v1/quest-audio/armed', ticket_lease, token=token)[0], 200)
            self.assertEqual(self.request(
                '/api/v1/quest-audio/muted', ticket_lease, token=token)[0], 200)

        self.assertIs(route, state._test_audio_route)
        self.assertIsNotNone(route._ticketed_pcm_pipeline)

        identity = DecoderGeneration(lease['epoch'], 1)
        receiver = route._silent_receiver
        client, server_side = socket.socketpair()
        client.settimeout(3)
        receive_errors = []

        def receive():
            try:
                receiver.receive(
                    lease['epoch'], server_side,
                    expected_token=lease['token'])
            except Exception as exc:
                receive_errors.append(exc)
            finally:
                server_side.close()

        thread = threading.Thread(target=receive, daemon=True)
        source_config = dict(
            CFG,
            token=lease['token'],
            source_identity_version=1,
            media_id=ticket.binding.media_id,
            media_generation=ticket.binding.media_generation,
            stream_index=ticket.binding.stream_index,
        )
        try:
            thread.start()
            client.sendall(
                MAGIC + pack(1, json.dumps(source_config).encode()) +
                pack(3, struct.pack('>Q', identity.generation)))
            self.assertEqual(
                record(client), (5, struct.pack('>Q', identity.generation)))
            self.assertTrue(receiver.wait_ready(lease['epoch'], 2))
            before_send_ns = time.perf_counter_ns()
            client.sendall(pack(
                2, struct.pack('>Qqq', identity.generation, 0, 0) + frame()))

            deadline = time.monotonic() + 2
            admission = None
            while time.monotonic() < deadline:
                admission = route._ticket_admission
                status = route.live_start_status()
                if (admission is not None and admission.pcm_queue.pending and
                        status is not None and status['phase'] == 'scheduled'):
                    break
                if receive_errors:
                    self.fail(f'receiver failed: {receive_errors!r}')
                if receiver.failure_reason is not None or receiver.done.is_set():
                    self.fail(
                        f'receiver ended before admission: state={receiver.state!r}, '
                        f'failure={receiver.failure_reason!r}, '
                        f'sequence={receiver.last_received_sequence!r}, '
                        f'sink={receiver.sink!r}, errors={receive_errors!r}, '
                        f'route={route.live_start_status()!r}')
                time.sleep(0.005)

            self.assertIsNotNone(
                admission,
                f'receiver={receiver.state!r}/{receiver.failure_reason!r}, '
                f'sequence={receiver.last_received_sequence!r}, '
                f'sink_admission={getattr(receiver.sink, "admission", None)!r}, '
                f'route_admission={route._ticket_admission!r}, '
                f'owner={route._ticket_pcm_owner!r}, '
                f'errors={receive_errors!r}, route={route.live_start_status()!r}, '
                f'ticket={state._live_start_ticket!r}, barrier={state.barrier_error!r}')
            pcm_owner = route._ticket_pcm_owner
            self.assertIsNotNone(pcm_owner, 'ticketed PCM owner was not retained for the route')
            self.assertEqual(pcm_owner.pump_wait_seconds, 0.005)
            self.assertEqual(len(admission.pcm_queue.pending), 1)
            scheduled = route.live_start_status()
            self.assertEqual(scheduled['phase'], 'scheduled')
            self.assertGreater(scheduled['deadline_monotonic_ns'], before_send_ns)
            self.assertEqual(admission.pcm_queue.pending[0].sample_offset, 0)
            self.assertEqual(
                admission.pcm_queue.pending[0].deadline_ns,
                scheduled['deadline_monotonic_ns'])
            self.assertFalse(route._ticket_output_gate[1].allows(ticket))
            self.assertFalse(state.playing)
            output_status = output_factory.status_snapshot(identity)
            self.assertIsNotNone(output_status)
            self.assertTrue(output_status.clock_ready)
            self.assertEqual(output_status.pcm.submitted_sample_frames, 0)
            self.assertEqual(output_status.pcm.pending_blocks, 0)
            self.assertTrue(fake_sd.streams[0].started)

            scheduled = route.live_start_status()
            arming_ns = scheduled['arming_deadline_monotonic_ns']
            presentation_ns = scheduled['deadline_monotonic_ns']
            self.assertEqual(presentation_ns - arming_ns, 300_000_000)
            for token, clock_id in ((self.token, 'a' * 32), (follower, 'b' * 32)):
                status_code, _ = self.request('/api/v1/quest-audio/start-ready', {
                    'epoch': lease['epoch'],
                    'session': lease['session'],
                    'ticket_generation': ticket.generation,
                    'client_clock_id': clock_id,
                    'arming_deadline_monotonic_ns': arming_ns,
                    'deadline_monotonic_ns': presentation_ns,
                }, token=token)
                self.assertEqual(status_code, 200)

            # Release at the exact arming deadline deterministically. Keep the
            # State lock held while the clock is overridden so the PCM owner
            # cannot observe a different clock domain between queue reads.
            original_clock = state._live_start_clock_ns
            with state.lock:
                state._cancel_live_start_deadline_locked()
                state._live_start_clock_ns = lambda: arming_ns
                try:
                    state._live_start_deadline_fired(ticket)
                finally:
                    state._live_start_clock_ns = original_clock
            self.assertTrue(state.playing)
            self.assertTrue(route.live_start_status()['output_committed'])
            self.assertTrue(route._ticket_output_gate[1].allows(ticket))
            self.assertEqual(self.request('/api/v1/quest-audio/attached', {
                **lease, 'ticket_generation': ticket.generation,
            })[0], 200)

            output_deadline = time.monotonic() + 2.0
            output_status = output_factory.status_snapshot(identity)
            while (output_status is not None and
                   output_status.pcm.pending_blocks == 0 and
                   time.monotonic() < output_deadline):
                # Teardown clears the route's owner reference concurrently.
                # Keep the generation owner captured above so the diagnostic
                # does not dereference a field that can become None mid-check.
                if pcm_owner.failure_reason is not None:
                    self.fail(f'PCM owner failed: {pcm_owner.failure_reason}')
                time.sleep(0.005)
                output_status = output_factory.status_snapshot(identity)
            self.assertIsNotNone(output_status)
            self.assertEqual(
                output_status.pcm.submitted_sample_frames, 1_536,
                f'output={output_status!r}, owner_failure={pcm_owner.failure_reason!r}, '
                f'owner_done={pcm_owner.done}, queue_pending={len(admission.pcm_queue.pending)}, '
                f'ticket={state._live_start_ticket_ledger.phase(ticket)!r}, '
                f'now_ns={time.perf_counter_ns()}, presentation_ns={presentation_ns}')
            self.assertEqual(output_status.pcm.pending_blocks, 1)

            stream = fake_sd.streams[0]
            # The clock monitor publishes conservative evidence from another
            # thread. A callback that overlaps a refresh must emit silence;
            # mimic successive PortAudio callbacks until one has a qualified
            # mapping inside the scheduled PCM window.
            rendered = bytearray(256 * 6 * 4)
            callback_dac_time = stream.time + (
                presentation_ns + 15_000_000 - time.perf_counter_ns()) / 1_000_000_000
            output_status = output_factory.status_snapshot(identity)
            for attempt in range(8):
                rendered = bytearray(256 * 6 * 4)
                stream.settings['callback'](
                    rendered, 256,
                    {'outputBufferDacTime': callback_dac_time +
                     attempt * (256 / 48_000)}, None)
                output_status = output_factory.status_snapshot(identity)
                if output_status.pcm.callback_filled_sample_frames > 0:
                    break
                time.sleep(0.005)
            self.assertTrue(
                any(rendered),
                f'scheduled callback emitted only silence after release: '
                f'output={output_status!r}, callback_dac_time={callback_dac_time!r}, '
                f'presentation_ns={presentation_ns}, now_ns={time.perf_counter_ns()}')
            rendered_samples = struct.unpack('<' + 'f' * (256 * 6), rendered)
            first_non_silent_frame = next(
                (rendered_samples[i * 6:(i + 1) * 6] for i in range(256)
                 if any(value != 0.0 for value in rendered_samples[i * 6:(i + 1) * 6])),
                None)
            self.assertIsNotNone(first_non_silent_frame)
            for actual, expected in zip(
                    first_non_silent_frame, NonSilentDecoder.CHANNEL_VALUES):
                self.assertAlmostEqual(actual, expected, places=6)
            self.assertGreater(output_status.pcm.callback_filled_sample_frames, 0)
            self.assertIsNone(output_status.failure_reason)

            state.update({'playing': False})
            self.assertTrue(route.wait_teardown(3))
            route._stop_ticketed_pcm_owner()
            output_status = output_factory.status_snapshot(identity)
            self.assertIsNotNone(output_status)
            self.assertTrue(
                output_status.closed,
                f'output teardown incomplete: status={output_status!r}, '
                f'owner={route._ticket_pcm_owner!r}, '
                f'admission={route._ticket_admission!r}, '
                f'teardown={route.teardown_status()!r}')
            self.assertTrue(fake_sd.streams[0].closed)
            after_revoke = bytearray(b'\xA5' * (256 * 6 * 4))
            with self.assertRaises(fake_sd.CallbackAbort):
                stream.settings['callback'](
                    after_revoke, 256,
                    {'outputBufferDacTime': callback_dac_time + 256 / 48_000}, None)
            self.assertFalse(any(after_revoke), 'revoked route exposed stale PCM')
        finally:
            if not receiver.done.is_set():
                receiver.stop(lease['epoch'], timeout=3)
            client.close()
            if route._ticket_pcm_owner is not None:
                route._stop_ticketed_pcm_owner()
            thread.join(3)
            self.assertFalse(thread.is_alive())
        self.assertTrue(fake_sd.streams[0].closed)

    def _exercise_ticketed_source_identity_handshake(self, route, lease, ticket):
        expected = dict(
            CFG,
            token=lease['token'],
            source_identity_version=1,
            media_id=ticket.binding.media_id,
            media_generation=ticket.binding.media_generation,
            stream_index=ticket.binding.stream_index,
        )

        def handshake(candidate, *, expect_ack):
            receiver = route._new_ticketed_receiver()
            # Keep each negative handshake isolated from the route lifecycle;
            # this test is checking only the admission point before READY.
            receiver.on_failure = lambda epoch: None
            receiver.prepare(lease['epoch'])
            client, server_side = socket.socketpair()
            client.settimeout(3)
            errors = []

            def receive():
                try:
                    receiver.receive(
                        lease['epoch'], server_side,
                        expected_token=lease['token'])
                except Exception as exc:
                    errors.append(exc)
                finally:
                    server_side.close()

            thread = threading.Thread(target=receive, daemon=True)
            thread.start()
            try:
                client.sendall(
                    MAGIC + pack(1, json.dumps(candidate).encode()) +
                    pack(3, struct.pack('>Q', 1)))
                if expect_ack:
                    self.assertEqual(
                        record(client), (5, struct.pack('>Q', 1)))
                    self.assertTrue(receiver.wait_ready(lease['epoch'], 0))
                else:
                    # The peer must close without any READY bytes when its
                    # source identity is wrong or the host selection is stale.
                    self.assertEqual(client.recv(1), b'')
                    self.assertFalse(receiver.wait_ready(lease['epoch'], 0))
                    self.assertEqual(len(errors), 1)
                    self.assertIsInstance(errors[0], ProtocolError)
                    self.assertEqual(str(errors[0]),
                                     'ticketed source identity rejected')
            finally:
                client.close()
                thread.join(3)
            self.assertFalse(thread.is_alive())

        # A matching source is admitted only while the ticket is PREPARING.
        handshake(expected, expect_ack=True)
        for field, wrong_value in (
                ('media_id', '0' * 64 if expected['media_id'] != '0' * 64 else '1' * 64),
                ('media_generation', expected['media_generation'] + 1),
                ('stream_index', expected['stream_index'] + 1)):
            with self.subTest(field=field):
                handshake(dict(expected, **{field: wrong_value}), expect_ack=False)

        with patch.object(route.state, 'selected_audio_source_is_current',
                          return_value=False):
            handshake(expected, expect_ack=False)

    def _exercise_ticketed_receiver_packet_admission(
            self, route, lease, ticket, identity, admission, pcm_queue,
            output_gate):
        factory_calls = []
        priming_called = threading.Event()
        priming_evidence = []
        submitted_blocks = []

        def exact_admission_factory(route_arg, state_arg, ticket_arg, gate_arg,
                                    identity_arg, origin_pts, time_base_num,
                                    time_base_den, on_failure):
            factory_calls.append((
                route_arg is route,
                state_arg is route.state,
                ticket_arg is ticket,
                gate_arg is output_gate,
                identity_arg,
                origin_pts,
                time_base_num,
                time_base_den,
                callable(on_failure),
            ))
            return admission

        def wait_for_priming(route_arg, admission_arg, evidence):
            priming_evidence.append((route_arg, admission_arg, evidence))
            priming_called.set()
            return False

        def submit_block(block, final_check):
            submitted_blocks.append(block)
            return True

        selected_pipeline = TicketedLivePcmPipeline(
            admission_factory=exact_admission_factory,
            on_priming=wait_for_priming,
            submit_block=submit_block,
            drain_output=lambda *args: True,
            startup_timeout_seconds=1.0,
            drain_timeout_seconds=1.0,
            submit_ahead_ns=0,
            queue_owner_poll_seconds=0.005,
        )
        previous_pipeline = route._ticketed_pcm_pipeline
        route._ticketed_pcm_pipeline = selected_pipeline
        receiver = route._new_ticketed_receiver()
        receiver.on_failure = lambda epoch: None
        receiver.prepare(lease['epoch'])
        client, server_side = socket.socketpair()
        client.settimeout(3)
        receive_errors = []

        def receive():
            try:
                receiver.receive(
                    lease['epoch'], server_side,
                    expected_token=lease['token'])
            except Exception as exc:
                receive_errors.append(exc)
            finally:
                server_side.close()

        thread = threading.Thread(target=receive, daemon=True)
        stream_config = dict(
            CFG,
            token=lease['token'],
            source_identity_version=1,
            media_id=ticket.binding.media_id,
            media_generation=ticket.binding.media_generation,
            stream_index=ticket.binding.stream_index,
        )
        owner = None
        try:
            with patch.object(route, '_drain_ticketed_output',
                              lambda cancel: None):
                thread.start()
                client.sendall(
                    MAGIC + pack(1, json.dumps(stream_config).encode()) +
                    pack(3, struct.pack('>Q', identity.generation)))
                self.assertEqual(
                    record(client), (5, struct.pack('>Q', identity.generation)))
                self.assertTrue(receiver.wait_ready(lease['epoch'], 0))
                client.sendall(pack(
                    2, struct.pack('>Qqq', identity.generation, 0, 0) + frame()))

                deadline = time.monotonic() + 3
                while (receiver.sink is None or receiver.sink.admission is not admission):
                    if time.monotonic() >= deadline:
                        self.fail(
                            'ticketed receiver did not bind the exact PCM admission: '
                            f'state={receiver.state!r}, '
                            f'failure={receiver.failure_reason!r}, '
                            f'errors={receive_errors!r}, calls={factory_calls!r}')
                    time.sleep(.005)

                while not pcm_queue.pending and time.monotonic() < deadline:
                    time.sleep(.005)
                self.assertEqual((len(pcm_queue.pending), pcm_queue.pending_bytes),
                                 (1, 1_536 * 6 * 4))
                self.assertTrue(priming_called.wait(2))
                self.assertEqual(len(priming_evidence), 1)
                self.assertIs(priming_evidence[0][0], route)
                self.assertIs(priming_evidence[0][1], admission)
                self.assertFalse(output_gate.allows(ticket))
                self.assertEqual(submitted_blocks, [])
                self.assertEqual(factory_calls, [(
                    True, True, True, True, identity, 0,
                    CFG['time_base_num'], CFG['time_base_den'], True)])
                self.assertEqual(receiver.last_received_sequence, 1)
                owner = route._ticket_pcm_owner
                self.assertIsNotNone(owner)
                self.assertFalse(owner.done)
        finally:
            if not receiver.done.is_set():
                receiver.stop(lease['epoch'], timeout=3)
            client.close()
            if route._ticket_pcm_owner is not None:
                route._stop_ticketed_pcm_owner()
            thread.join(3)
            route._ticketed_pcm_pipeline = previous_pipeline
            self.assertFalse(thread.is_alive())

    def _exercise_timestamped_route(self, *, coordinated, server_completes=False,
                                    cancel_before_start=False, decoder_cancel_before_release=False,
                                    ticketed_receiver=False):
        follower = self.server.state.join()
        state = self.server.state
        state.preload_clients[follower] = dict(
            mode='ready', expiry=time.monotonic() + 60, sha256='a' * 64, size=1)
        state.readiness(follower, {'capability': 'seek_landing_v1'})
        _, lease = self.request('/api/v1/quest-audio/request', {})
        _, bootstrap = self.request('/api/v1/quest-audio/bootstrap', lease)
        barrier = bootstrap['seek_barrier']
        ack = dict(capability='seek_landing_v1', landed_pts_seconds=barrier['target_seconds'],
                   **barrier)
        self.assertEqual(self.request('/api/v1/readiness', ack)[0], 200)
        self.assertEqual(self.request('/api/v1/readiness', ack, token=follower)[0], 200)
        for token, client_clock_id, send_ns in (
                (self.token, 'a' * 32, 100), (follower, 'b' * 32, 200)):
            _, exchange = self.request('/api/v1/clock/exchange',
                {'client_clock_id': client_clock_id, 'client_send_ns': send_ns}, token=token)
            receipt = dict(exchange, client_receive_ns=send_ns + 50)
            self.assertTrue(self.request('/api/v1/clock/receipt', receipt, token=token)[1]['accepted'])
        route = state._test_audio_route
        # This test uses an in-memory receiver and does not probe/play media.
        # Bind a synthetic selected ordinal solely for ticket identity coverage.
        state.selected_audio_stream = 0
        self.assertEqual(self.request('/api/v1/quest-audio/muted', lease)[0], 409)
        abandoned = state._reserve_live_start_ticket()
        self.assertTrue(state._request_live_start_ticket_revoke(abandoned, 'cancelled'))
        self.assertTrue(state._acknowledge_live_start_teardown(abandoned))
        reserve_status, ticket_status = self.request(
            '/api/v1/quest-audio/reserve-start',
            {'epoch': lease['epoch'], 'session': lease['session']})
        self.assertEqual(reserve_status, 200)
        ticket = state._live_start_ticket
        output_gate = route._ticket_output_gate[1]
        self.assertEqual(ticket_status['generation'], ticket.generation)
        self.assertEqual(ticket_status['phase'], 'preparing')
        source_identity = dict(
            media_id=lease['media_id'],
            media_generation=lease['media_generation'],
            stream_index=lease['selected_audio_stream'],
        )
        route._validate_ticketed_source_identity(source_identity)
        with self.assertRaisesRegex(ValueError, 'sender source does not match live-start ticket'):
            route._validate_ticketed_source_identity(
                dict(source_identity, stream_index=source_identity['stream_index'] + 1))
        repeated_status, repeated = self.request(
            '/api/v1/quest-audio/reserve-start',
            {'epoch': lease['epoch'], 'session': lease['session']})
        self.assertEqual(repeated_status, 200)
        self.assertEqual(repeated['generation'], ticket.generation)
        ticketed_lease = dict(lease, ticket_generation=ticket.generation)
        if not coordinated and not ticketed_receiver:
            self._exercise_ticketed_source_identity_handshake(
                route, ticketed_lease, ticket)
        identity = DecoderGeneration(lease['epoch'], 1)
        self.assertNotEqual(ticket.generation, identity.generation)
        deadline_ns = time.monotonic_ns() + 5_000_000_000
        session = TimestampedDecodeSession(
            identity,
            origin_pts=0,
            time_base_num=CFG['time_base_num'],
            time_base_den=CFG['time_base_den'],
            decoder_factory=lambda: _FakeTimestampedDecoder(identity),
        )
        pipeline = MappedPcmQueue(
            identity,
            start_sample_offset=0,
            start_ns=deadline_ns,
            pipeline_binding=ticket.binding,
        )
        self.assertEqual(self.request('/api/v1/quest-audio/armed', ticketed_lease)[0], 200)
        self.assertEqual(self.request('/api/v1/quest-audio/armed', ticketed_lease, token=follower)[0], 200)
        self.assertEqual(self.request('/api/v1/quest-audio/muted', ticketed_lease)[0], 200)
        self.assertEqual(self.request('/api/v1/quest-audio/muted', ticketed_lease, token=follower)[0], 200)
        policy = LiveStartClockPolicy(
            max_sample_age_ns=10_000_000_000,
            max_uncertainty_twice_ns=1_000_000_000,
            max_offset_deviation_twice_ns=1_000_000_000,
            max_total_uncertainty_twice_ns=1_000_000_000,
            max_relative_drift_ppb=1_000_000,
            max_pair_skew_ns=1_000_000_000,
            minimum_lead_ns=1,
        )
        qualification = state._qualify_live_start_clocks(ticket, deadline_ns, policy)
        self.assertIsNotNone(qualification)
        if ticketed_receiver:
            session.start()
        admission = TicketedPcmAdmission(
            state, ticket, session, pipeline,
            on_failure=lambda epoch, reason: self.fail(
                f'unexpected PCM route failure for epoch {epoch}: {reason}'),
            output_gate=output_gate,
        )
        if ticketed_receiver:
            self._exercise_ticketed_receiver_packet_admission(
                route, ticketed_lease, ticket, identity, admission, pipeline,
                output_gate)
            return
        receiver = route._silent_receiver
        receiver.stage_before_commit = True
        receiver.drain_on_eos = True

        def make_timestamped_sink():
            return TimestampedDecodeReceiverSink(
                session,
                route_epoch=identity.route_epoch,
                generation=identity.generation,
                test_only=True,
            )

        receiver.factory = make_timestamped_sink
        sender = socket.create_connection(('127.0.0.1', lease['port']), timeout=3)
        self.addCleanup(sender.close)
        sender.settimeout(3)
        sender.sendall(MAGIC + pack(1, json.dumps(dict(CFG, token=lease['token'])).encode()) +
                       pack(3, struct.pack('>Q', identity.generation)))
        self.assertEqual(record(sender)[0], 5)
        self.assertTrue(receiver.wait_ready(identity.route_epoch, 2))
        sender.sendall(pack(2, struct.pack('>Qqq', identity.generation, 0, 0) + frame()))
        self.assertTrue(admission.pump_one(timeout=0.25))
        self.assertEqual((len(pipeline.pending), pipeline.pending_bytes), (1, 1_536 * 24))
        self.assertFalse(output_gate.allows(ticket))
        pipeline_qualification = admission.qualify_pipeline(
            qualification,
            LiveStartPipelinePolicy(
                minimum_queued_samples=1536,
                maximum_evidence_age_ns=1_000_000_000,
            ))
        self.assertIsNotNone(pipeline_qualification)
        revision = state.revision
        if coordinated:
            arming_ns = deadline_ns - 1_000_000_000
            scheduled = route.schedule_start(
                admission, policy, pipeline_qualification.policy,
                arming_deadline_ns=arming_ns)
            self.assertEqual(scheduled['arming_deadline_monotonic_ns'], arming_ns)
            self.assertEqual(scheduled['deadline_monotonic_ns'], deadline_ns)
            for token, clock_id in ((self.token, 'a' * 32), (follower, 'b' * 32)):
                receipt = dict(epoch=lease['epoch'], session=lease['session'],
                               ticket_generation=ticket.generation, client_clock_id=clock_id,
                               arming_deadline_monotonic_ns=arming_ns,
                               deadline_monotonic_ns=deadline_ns)
                self.assertEqual(self.request('/api/v1/quest-audio/start-ready',
                    dict(receipt, deadline_monotonic_ns=deadline_ns + 1), token=token)[0], 409)
                self.assertEqual(self.request('/api/v1/quest-audio/start-ready',
                    dict(receipt, ticket_generation=ticket.generation - 1), token=token)[0], 409)
                self.assertEqual(self.request('/api/v1/quest-audio/start-ready',
                    receipt, token=token)[0], 200)
                self.assertEqual(self.request('/api/v1/quest-audio/start-ready',
                    receipt, token=token)[0], 200)
            state._live_start_clock_ns = lambda: arming_ns
            if server_completes:
                if decoder_cancel_before_release:
                    session.cancel()
                state._cancel_live_start_deadline_locked()
                state._live_start_deadline_fired(ticket)
                if decoder_cancel_before_release:
                    self.assertFalse(state.playing)
                    self.assertTrue(output_gate.revoked)
                    self.assertIsNone(admission.pop_due())
                    self.assertEqual(self.sinks, [])
                    self.assertTrue(session.join(2))
                    self.assertEqual(state.barrier_error, 'live_start_commit_failed')
                    return
                self.assertTrue(state.playing)
                self.assertTrue(route.live_start_status()['output_committed'])
                self.assertIsNone(state._live_start_deadline_timer)
            else:
                self.assertTrue(state._release_live_start_ticket(ticket, arming_ns))
        else:
            self.assertTrue(state._schedule_live_start_ticket(
                ticket, qualification, pipeline_qualification))
            state._live_start_clock_ns = lambda: deadline_ns
            self.assertTrue(state._release_live_start_ticket(ticket, deadline_ns))
        attached_status, started = self.request('/api/v1/quest-audio/attached', ticketed_lease)
        self.assertEqual(attached_status, 200)

        self.assertTrue(started['playing'])
        self.assertEqual(state.revision, revision + 1)
        self.assertEqual(route.phase, 'playing')
        self.assertTrue(state._live_start_ticket_authorizes_admission(ticket))
        self.assertEqual(self.sinks, [])
        self.assertIsNone(admission.pop_due())
        self.assertEqual(len(pipeline.pending), 1)
        self.assertEqual(self.request('/api/v1/quest-audio/muted', ticketed_lease)[0], 200)
        self.assertEqual(self.request(
            '/api/v1/quest-audio/muted', ticketed_lease, token=follower)[0], 200)
        bound_gate = route._ticket_output_gate
        route._ticket_output_gate = None
        with self.assertRaisesRegex(RuntimeError, 'scheduled output gate is unavailable'):
            route.commit(self.token, lease['epoch'], lease['session'])
        route._ticket_output_gate = bound_gate
        self.assertEqual(self.sinks, [])
        self.assertEqual(self.request('/api/v1/quest-audio/commit', ticketed_lease)[0], 200)
        self.assertTrue(output_gate.allows(ticket))
        self.assertEqual(self.sinks, [])
        sender.sendall(pack(2, struct.pack('>Qqq', identity.generation, 1_536, 1_536) + frame()))
        self.assertTrue(admission.pump_one(timeout=0.25))
        self.assertEqual((len(pipeline.pending), pipeline.pending_bytes), (2, 2 * 1_536 * 24))
        if coordinated:
            state._live_start_clock_ns = lambda: deadline_ns - 1
            self.assertIsNone(admission.pop_due())
            self.assertEqual(len(pipeline.pending), 2)
            if cancel_before_start:
                state.update({'playing': False})
                state._live_start_clock_ns = lambda: deadline_ns
                self.assertIsNone(admission.pop_due())
                self.assertEqual(len(pipeline.pending), 0)
                self.assertTrue(output_gate.revoked)
                self.assertEqual(self.sinks, [])
                self.assertTrue(session.join(2))
                self.assertIs(session.state, DecodeSessionState.CANCELLED)
                return
            state._live_start_clock_ns = lambda: deadline_ns
        scheduled_pcm = admission.pop_due()
        self.assertIsNotNone(scheduled_pcm)
        self.assertEqual((scheduled_pcm.sample_offset, scheduled_pcm.sample_count), (0, 1536))
        state._live_start_clock_ns = lambda: deadline_ns + 32_000_000
        scheduled_pcm = admission.pop_due()
        self.assertIsNotNone(scheduled_pcm)
        self.assertEqual((scheduled_pcm.sample_offset, scheduled_pcm.sample_count), (1536, 1536))
        self.assertTrue(state._request_live_start_ticket_revoke(ticket))
        self.assertTrue(output_gate.revoked)
        with self.assertRaisesRegex(RuntimeError, 'scheduled live admission is unavailable'):
            route.commit(self.token, lease['epoch'], lease['session'])
        self.assertEqual(self.sinks, [])
        state.update({'position': 0.0, 'playing': False})
        self.assertTrue(output_gate.revoked)
        self.assertIsNone(route._ticket_output_gate)
        self.assertIsNone(admission.pop_due())
        self.assertTrue(session.join(2))
        self.assertIs(session.state, DecodeSessionState.CANCELLED)

    def test_attach_rejected_when_one_participant_never_arms(self):
        follower = self.server.state.join()
        state = self.server.state
        state.preload_clients[follower] = dict(mode='ready', expiry=time.monotonic() + 60, sha256='a' * 64, size=1)
        state.readiness(follower, {'capability': 'seek_landing_v1'})
        _, lease = self.request('/api/v1/quest-audio/request', {})
        _, start = self.request('/api/v1/quest-audio/bootstrap', lease)
        barrier = start['seek_barrier']
        ack = dict(capability='seek_landing_v1', landed_pts_seconds=barrier['target_seconds'], **barrier)
        self.assertEqual(self.request('/api/v1/readiness', ack)[0], 200)
        self.assertEqual(self.request('/api/v1/readiness', ack, token=follower)[0], 200)
        self.assertEqual(self.request('/api/v1/quest-audio/armed', lease)[0], 200)
        self.assertEqual(self.request('/api/v1/quest-audio/attached', lease)[0], 409)
        self.assertFalse(state.playing)
        self.assertEqual(self.sinks, [])

    def test_live_seek_revokes_old_receiver_and_requires_both_fresh_landings(self):
        follower = self.server.state.join()
        state = self.server.state
        state.preload_clients[follower] = dict(
            mode='ready', expiry=time.monotonic() + 60, sha256='a' * 64, size=1)
        state.readiness(follower, {'capability': 'seek_landing_v1'})

        _, lease = self.request('/api/v1/quest-audio/request', {})
        _, bootstrap = self.request('/api/v1/quest-audio/bootstrap', lease)
        old_barrier = bootstrap['seek_barrier']
        old_ack = dict(capability='seek_landing_v1',
                       landed_pts_seconds=old_barrier['target_seconds'],
                       **old_barrier)
        self.assertEqual(self.request('/api/v1/readiness', old_ack)[0], 200)
        self.assertEqual(self.request(
            '/api/v1/readiness', old_ack, token=follower)[0], 200)
        self.assertEqual(self.request('/api/v1/quest-audio/armed', lease)[0], 200)
        self.assertEqual(self.request(
            '/api/v1/quest-audio/armed', lease, token=follower)[0], 200)
        self.assertEqual(self.request('/api/v1/quest-audio/attached', lease)[0], 200)

        route = state._test_audio_route
        receiver = route._silent_receiver
        with socket.create_connection(('127.0.0.1', lease['port']), timeout=3) as sender:
            sender.settimeout(3)
            sender.sendall(
                MAGIC + pack(1, json.dumps(dict(CFG, token=lease['token'])).encode()) +
                pack(3, struct.pack('>Q', 1)))
            self.assertEqual(record(sender)[0], 5)
            self.assertTrue(receiver.wait_ready(lease['epoch'], 2))
            self.assertEqual(self.request('/api/v1/quest-audio/muted', lease)[0], 200)
            self.assertEqual(self.request(
                '/api/v1/quest-audio/muted', lease, token=follower)[0], 200)
            self.assertEqual(self.request('/api/v1/quest-audio/commit', lease)[0], 200)
            # The receiver may already be blocked in a record read that began
            # before commit. Send one record to cross that documented local
            # read-fence boundary, then submit the packet whose admission we
            # assert below.
            sender.sendall(pack(2, struct.pack('>Qqq', 1, 89_000, 89_000) + frame()))
            read_deadline = time.monotonic() + 2
            while receiver.last_received_sequence != 1 and time.monotonic() < read_deadline:
                time.sleep(.01)
            self.assertEqual(receiver.last_received_sequence, 1,
                             'receiver did not cross its pre-commit in-flight read')
            sender.sendall(pack(2, struct.pack('>Qqq', 1, 90_000, 90_000) + frame()))
            write_deadline = time.monotonic() + 2
            while not any(packet == frame() for packet, _ in self.written_packets) and time.monotonic() < write_deadline:
                self.written.wait(.01)
            self.assertTrue(any(packet == frame() for packet, _ in self.written_packets),
                            'committed old-generation packet was not written')

            seeked = state.update({'position': 5.0})
            self.assertFalse(seeked['playing'])
            new_barrier = seeked['seek_barrier']
            self.assertIsNotNone(new_barrier)
            self.assertGreater(new_barrier['epoch'], old_barrier['epoch'])
            self.assertTrue(receiver.cancel.is_set())
            self.assertTrue(route.wait_teardown(3))
            self.assertTrue(self.sinks[0].closed)
            self.assertIsNone(route.binding)

            with self.assertRaisesRegex(RuntimeError, 'stale_seek_readiness'):
                state.readiness(self.token, old_ack)

            new_ack = dict(capability='seek_landing_v1',
                           landed_pts_seconds=new_barrier['target_seconds'],
                           **new_barrier)
            first = state.readiness(self.token, new_ack)
            self.assertFalse(first['playing'])
            self.assertIsNotNone(first['seek_barrier'])
            second = state.readiness(follower, new_ack)
            self.assertFalse(second['playing'])
            self.assertIsNone(second['seek_barrier'])
            self.assertTrue(second['live_audio_rebootstrap_required'])
            self.assertEqual(second['seek_barrier_error'],
                             'live_audio_rebootstrap_required')
            self.assertIsNone(route.binding)
            self.assertEqual(len(self.sinks), 1)

        # Reopening live output is a new lease/bootstrap, not automatic reuse of
        # the old decoder. Both clients land the new bootstrap while paused.
        _, next_lease = self.request('/api/v1/quest-audio/request', {})
        self.assertNotEqual(next_lease['epoch'], lease['epoch'])
        _, next_bootstrap = self.request('/api/v1/quest-audio/bootstrap', next_lease)
        next_barrier = next_bootstrap['seek_barrier']
        with self.assertRaisesRegex(RuntimeError, 'live audio rebootstrap required'):
            route.bootstrap_landed(old_barrier)
        next_ack = dict(capability='seek_landing_v1',
                        landed_pts_seconds=next_barrier['target_seconds'],
                        **next_barrier)
        self.assertEqual(self.request('/api/v1/readiness', next_ack)[0], 200)
        landed = self.request('/api/v1/readiness', next_ack, token=follower)
        self.assertEqual(landed[0], 200)
        self.assertFalse(landed[1]['playing'])
        self.assertIsNone(landed[1]['seek_barrier'])
        self.assertTrue(state.live_audio_rebootstrap_required)

        self.assertEqual(self.request('/api/v1/quest-audio/armed', next_lease)[0], 200)
        self.assertEqual(self.request(
            '/api/v1/quest-audio/armed', next_lease, token=follower)[0], 200)
        self.assertEqual(self.request('/api/v1/quest-audio/attached', next_lease)[0], 200)
        self.assertTrue(state.playing)
        self.assertFalse(state.live_audio_rebootstrap_required)

        with socket.create_connection(
                ('127.0.0.1', next_lease['port']), timeout=3) as sender:
            sender.settimeout(3)
            sender.sendall(
                MAGIC + pack(1, json.dumps(dict(CFG, token=next_lease['token'])).encode()) +
                pack(3, struct.pack('>Q', 1)))
            self.assertEqual(record(sender)[0], 5)
            self.assertTrue(state._test_audio_route._silent_receiver.wait_ready(
                next_lease['epoch'], 2))
            self.assertEqual(self.request('/api/v1/quest-audio/muted', next_lease)[0], 200)
            self.assertEqual(self.request('/api/v1/quest-audio/muted',
                                          next_lease, token=follower)[0], 200)
            self.assertEqual(self.request('/api/v1/quest-audio/commit', next_lease)[0], 200)
            new_receiver = state._test_audio_route._silent_receiver
            sender.sendall(pack(2, struct.pack('>Qqq', 1, 89_000, 89_000) + frame()))
            deadline = time.monotonic() + 2
            while new_receiver.last_received_sequence != 1 and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertEqual(new_receiver.last_received_sequence, 1,
                             'new receiver did not cross its pre-commit in-flight read')
            prior_writes = len(self.written_packets)
            sender.sendall(pack(2, struct.pack('>Qqq', 1, 90_000, 90_000) + frame()))
            deadline = time.monotonic() + 2
            while len(self.written_packets) <= prior_writes and time.monotonic() < deadline:
                self.written.wait(.01)
            self.assertEqual(len(self.sinks), 2)
            self.assertGreater(len(self.written_packets), prior_writes)
            self.assertFalse(self.sinks[1].closed)

    def test_armed_follower_that_does_not_confirm_callback_expires(self):
        follower = self.server.state.join()
        state = self.server.state
        state.preload_clients[follower] = dict(mode='ready', expiry=time.monotonic() + 60, sha256='a' * 64, size=1)
        state.readiness(follower, {'capability': 'seek_landing_v1'})
        _, lease = self.request('/api/v1/quest-audio/request', {})
        _, start = self.request('/api/v1/quest-audio/bootstrap', lease)
        barrier = start['seek_barrier']
        ack = dict(capability='seek_landing_v1', landed_pts_seconds=barrier['target_seconds'], **barrier)
        self.assertEqual(self.request('/api/v1/readiness', ack)[0], 200)
        self.assertEqual(self.request('/api/v1/readiness', ack, token=follower)[0], 200)
        self.assertEqual(self.request('/api/v1/quest-audio/armed', lease)[0], 200)
        self.assertEqual(self.request('/api/v1/quest-audio/armed', lease, token=follower)[0], 200)
        self.assertEqual(self.request('/api/v1/quest-audio/attached', lease)[0], 200)
        with state.lock:
            state._test_audio_route._mute_grace = time.monotonic() - 1
        deadline = time.monotonic() + 2
        while state.playing and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertFalse(state.playing)
        quest_audio = self.request('/api/v1/session')[1]['quest_audio']
        if quest_audio is not None:
            self.assertIn(quest_audio['route_lifecycle']['phase'], ('revoking', 'idle'))
        self.assertEqual(self.request('/api/v1/quest-audio/commit', lease)[0], 409)
        self.assertEqual(self.sinks, [])

    def test_participant_unavailable_pauses_active_session(self):
        follower = self.server.state.join()
        state = self.server.state
        state.preload_clients[follower] = dict(mode='ready', expiry=time.monotonic() + 60, sha256='a' * 64, size=1)
        state.readiness(follower, {'capability': 'seek_landing_v1'})
        _, lease = self.request('/api/v1/quest-audio/request', {})
        _, start = self.request('/api/v1/quest-audio/bootstrap', lease)
        barrier = start['seek_barrier']
        ack = dict(capability='seek_landing_v1', landed_pts_seconds=barrier['target_seconds'], **barrier)
        self.assertEqual(self.request('/api/v1/readiness', ack)[0], 200)
        self.assertEqual(self.request('/api/v1/readiness', ack, token=follower)[0], 200)
        self.assertEqual(self.request('/api/v1/quest-audio/armed', lease)[0], 200)
        self.assertEqual(self.request('/api/v1/quest-audio/armed', lease, token=follower)[0], 200)
        self.assertEqual(self.request('/api/v1/quest-audio/attached', lease)[0], 200)
        self.assertTrue(state.playing)
        self.assertEqual(self.request('/api/v1/quest-audio/unavailable', lease, token=follower)[0], 200)
        snapshot = self.request('/api/v1/session')[1]
        self.assertFalse(snapshot['playing'])
        if snapshot['quest_audio'] is not None:
            self.assertIn(snapshot['quest_audio']['route_lifecycle']['phase'], ('revoking', 'idle'))
            self.assertFalse(snapshot['quest_audio']['route_lifecycle']['poisoned'])
        self.assertEqual(self.sinks, [])

    def test_route_diagnostics_distinguish_mute_ack_and_receiver_eof_without_identifiers(self):
        follower = self.server.state.join()
        state = self.server.state
        state.preload_clients[follower] = dict(mode='ready', expiry=time.monotonic() + 60,
                                               sha256='a' * 64, size=1)
        state.readiness(follower, {'capability': 'seek_landing_v1'})
        route = self.server.quest_audio_route
        with self.assertLogs(level='INFO') as captured:
            _, lease = self.request('/api/v1/quest-audio/request', {})
            self.assertEqual(self.request('/api/v1/quest-audio/reserve-start', {
                'epoch': lease['epoch'], 'session': lease['session']} )[0], 409)
            stale_lease = dict(lease, session='stale-route-probe')
            self.assertEqual(self.request('/api/v1/quest-audio/armed', stale_lease)[0], 409)
            self.assertEqual(self.request('/api/v1/quest-audio/muted', lease)[0], 409)
            _, start = self.request('/api/v1/quest-audio/bootstrap', lease)
            barrier = start['seek_barrier']
            ack = dict(capability='seek_landing_v1', landed_pts_seconds=barrier['target_seconds'], **barrier)
            self.assertEqual(self.request('/api/v1/readiness', ack)[0], 200)
            self.assertEqual(self.request('/api/v1/readiness', ack, token=follower)[0], 200)
            self.assertEqual(self.request('/api/v1/quest-audio/armed', lease)[0], 200)
            self.assertEqual(self.request('/api/v1/quest-audio/armed', lease, token=follower)[0], 200)
            self.assertEqual(self.request('/api/v1/quest-audio/attached', lease)[0], 200)
            self.assertEqual(self.request('/api/v1/quest-audio/muted', lease)[0], 200)
            with socket.create_connection(('127.0.0.1', lease['port']), timeout=3) as sender:
                sender.settimeout(3)
                sender.sendall(MAGIC + pack(1, json.dumps(dict(CFG, token=lease['token'])).encode()) +
                               pack(3, struct.pack('>Q', 1)))
                self.assertEqual(record(sender)[0], 5)
                sender.sendall(pack(2, struct.pack('>Qqq', 1, 0, 0) + frame()))
                deadline = time.monotonic() + 2
                while route.control._receiver.last_received_sequence != 1 and time.monotonic() < deadline:
                    time.sleep(.01)
                sender.shutdown(socket.SHUT_WR)
                deadline = time.monotonic() + 2
                while route.binding is not None and time.monotonic() < deadline:
                    time.sleep(.01)
        output = '\n'.join(captured.output)
        self.assertIn('event=requested detail=accepted', output)
        self.assertIn('quest_route_http endpoint=armed result=rejected reason=stale_route', output)
        self.assertIn('quest_route_http endpoint=reserve-start result=rejected reason=reservation_phase_invalid', output)
        self.assertIn('quest_route_http endpoint=muted result=rejected', output)
        self.assertIn('event=mute_ack detail=rejected', output)
        self.assertIn('event=mute_ack detail=accepted', output)
        self.assertIn('event=armed_ack detail=accepted', output)
        self.assertIn('event=receiver_failed detail=unexpected_eof', output)
        self.assertRegex(output, r'last_received_sequence=1(?:\D|$)')
        for secret in (lease['session'], lease['token'], self.token, follower,
                       state.media_id, 'stale-route-probe'):
            self.assertNotIn(secret, output)
        self.assertLessEqual(route._diagnostic_events, 128)
        route_events_before_cap = route._diagnostic_events
        with self.assertLogs('session_quest_route', level='INFO') as route_cap:
            for _ in range(140):
                route._diagnostic('armed_ack', 'accepted')
        self.assertEqual(route._diagnostic_events, 128)
        self.assertEqual(len(route_cap.output), 128 - route_events_before_cap)
        http_events_before_cap = self.server.quest_route_http_diagnostics
        with self.assertLogs('server', level='INFO') as http_cap:
            for _ in range(140):
                self.assertEqual(self.request('/api/v1/quest-audio/muted', lease)[0], 409)
        self.assertEqual(self.server.quest_route_http_diagnostics, 128)
        self.assertEqual(len(http_cap.output), 128 - http_events_before_cap)
        self.assertFalse(state.playing)
        self.assertEqual(self.sinks, [])

    def test_old_participant_unavailable_cannot_cancel_new_lease(self):
        follower = self.server.state.join()
        _, old = self.request('/api/v1/quest-audio/request', {})
        self.assertEqual(self.request('/api/v1/quest-audio/cancel', old)[0], 200)
        _, fresh = self.request('/api/v1/quest-audio/request', {})
        self.assertNotEqual(old['epoch'], fresh['epoch'])
        self.assertEqual(self.request('/api/v1/quest-audio/unavailable', old, token=follower)[0], 409)
        current = self.request('/api/v1/session')[1]['quest_audio']
        self.assertEqual(current['epoch'], fresh['epoch'])
        self.assertEqual(self.request('/api/v1/quest-audio/cancel', fresh)[0], 200)

    def test_participant_join_during_active_route_revokes_and_pauses(self):
        state = self.server.state
        _, lease = self.request('/api/v1/quest-audio/request', {})
        _, start = self.request('/api/v1/quest-audio/bootstrap', lease)
        barrier = start['seek_barrier']
        ack = dict(capability='seek_landing_v1', landed_pts_seconds=barrier['target_seconds'], **barrier)
        self.assertEqual(self.request('/api/v1/readiness', ack)[0], 200)
        self.assertEqual(self.request('/api/v1/quest-audio/armed', lease)[0], 200)
        self.assertEqual(self.request('/api/v1/quest-audio/attached', lease)[0], 200)
        self.assertTrue(state.playing)

        newcomer = state.join()

        self.assertTrue(state.authorized(newcomer))
        snapshot = self.request('/api/v1/session')[1]
        self.assertFalse(snapshot['playing'])
        if snapshot['quest_audio'] is not None:
            self.assertIn(snapshot['quest_audio']['route_lifecycle']['phase'], ('revoking', 'idle'))
            self.assertFalse(snapshot['quest_audio']['route_lifecycle']['poisoned'])
        self.assertEqual(self.request('/api/v1/quest-audio/status', lease)[0], 409)
        self.assertEqual(self.sinks, [])

    def test_participant_leave_revokes_active_lease_and_roster(self):
        state = self.server.state
        follower = state.join()
        state.preload_clients[follower] = dict(
            mode='ready', expiry=time.monotonic() + 60, sha256='a' * 64, size=1)
        state.readiness(follower, {'capability': 'seek_landing_v1'})
        _, lease = self.request('/api/v1/quest-audio/request', {})
        _, start = self.request('/api/v1/quest-audio/bootstrap', lease)
        barrier = start['seek_barrier']
        ack = dict(capability='seek_landing_v1', landed_pts_seconds=barrier['target_seconds'], **barrier)
        self.assertEqual(self.request('/api/v1/readiness', ack)[0], 200)
        self.assertEqual(self.request('/api/v1/readiness', ack, token=follower)[0], 200)
        self.assertEqual(self.request('/api/v1/quest-audio/armed', lease)[0], 200)
        self.assertEqual(self.request('/api/v1/quest-audio/armed', lease, token=follower)[0], 200)
        self.assertEqual(self.request('/api/v1/quest-audio/attached', lease)[0], 200)
        self.assertTrue(state.playing)

        status, result = self.request('/api/v1/participant/leave', {}, token=follower)

        self.assertEqual(status, 200)
        self.assertTrue(result['left'])
        self.assertFalse(result['playing'])
        self.assertFalse(state.authorized(follower))
        self.assertNotIn(follower, state.readiness_clients)
        self.assertNotIn(follower, state.preload_clients)
        quest_audio = self.request('/api/v1/session')[1]['quest_audio']
        if quest_audio is not None:
            lifecycle = quest_audio['route_lifecycle']
            self.assertIn(lifecycle['phase'], ('revoking', 'idle'))
            self.assertFalse(lifecycle['poisoned'])
        self.assertEqual(self.request('/api/v1/quest-audio/status', lease)[0], 409)
        self.assertEqual(self.request('/api/v1/session', token=follower)[0], 401)
        self.assertEqual(self.sinks, [])

    def test_control_only_token_cannot_leave_as_player(self):
        _, issued = self.request('/api/v1/local-control', {})
        status, result = self.request('/api/v1/participant/leave', {}, token=issued['token'])
        self.assertEqual(status, 403)
        self.assertEqual(result, {'error': 'control_only'})
        self.assertTrue(self.server.state.authorized(issued['token']))

    def test_participant_leave_response_uses_atomic_transition_snapshot(self):
        state = self.server.state
        follower = state.join()
        competing_attempt = threading.Event()
        competing_transition = threading.Event()
        original_leave = state.leave_participant
        result = {}
        expected = {}

        def gated_leave(token):
            left = original_leave(token)
            with state.lock:
                expected['revision'] = state.revision

            def advance_state():
                competing_attempt.set()
                with state.lock:
                    state.revision += 1
                    state.playing = True
                    competing_transition.set()

            mover = threading.Thread(target=advance_state, daemon=True)
            mover.start()
            # With the handler's outer lock, the competing transition cannot
            # run until after the response snapshot is formed. Without it, this
            # deterministically changes the fields before the handler reads them.
            if not competing_attempt.wait(1):
                raise TimeoutError('competing transition did not start')
            competing_transition.wait(.1)
            return left

        state.leave_participant = gated_leave

        def request_leave():
            try:
                result['value'] = self.request('/api/v1/participant/leave', {}, token=follower)
            except Exception as exc:
                result['error'] = exc

        requester = threading.Thread(target=request_leave, daemon=True)
        requester.start()
        requester.join(3)
        state.leave_participant = original_leave

        self.assertFalse(requester.is_alive(), 'participant leave request did not finish')
        self.assertNotIn('error', result, result)
        self.assertEqual(result['value'][0], 200)
        self.assertTrue(result['value'][1]['left'])
        self.assertEqual(result['value'][1]['revision'], expected['revision'])
        self.assertFalse(result['value'][1]['playing'])
        self.assertTrue(competing_transition.wait(1), 'competing transition never acquired State.lock')
        with state.lock:
            self.assertTrue(state.playing)
            state.playing = False

    def test_local_control_is_excluded_and_cannot_enroll_or_read_media(self):
        status, issued = self.request('/api/v1/local-control', {})
        self.assertEqual(status, 200)
        control = issued['token']
        self.assertEqual(self.request('/api/v1/session', token=control)[0], 200)
        self.assertEqual(self.request('/api/v1/library', token=control)[0], 200)
        self.assertEqual(self.request('/api/v1/readiness', {'capability': 'seek_landing_v1'}, token=control)[0], 403)
        self.assertEqual(self.request('/api/v1/preload', {'mode': 'pending'}, token=control)[0], 403)
        self.assertEqual(self.request('/api/v1/quest-audio/request', {}, token=control)[0], 403)
        media = self.server.state.media_id
        self.assertEqual(self.request('/api/v1/media/' + media, token=control)[0], 403)
        _, lease = self.request('/api/v1/quest-audio/request', {})
        self.assertNotIn(control, self.server.quest_audio_route._participants)
        self.assertIn(self.token, self.server.quest_audio_route._participants)
        self.assertEqual(self.request('/api/v1/quest-audio/cancel', lease)[0], 200)

    def test_stale_control_does_not_change_live_participant_roster(self):
        _, issued = self.request('/api/v1/local-control', {})
        control = issued['token']
        _, lease = self.request('/api/v1/quest-audio/request', {})
        with self.server.state.lock:
            self.server.state.control_tokens.remove(control)
            self.server.state.tokens.remove(control)
        # Deleting a control-only identity must not invalidate the player's lease.
        self.assertEqual(self.request('/api/v1/quest-audio/cancel', lease)[0], 200)

    def test_local_control_rejects_browser_origin(self):
        conn = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=3)
        conn.request('POST', '/api/v1/local-control', '{}',
                     {'Content-Type': 'application/json', 'Origin': 'http://example.test'})
        response = conn.getresponse()
        self.assertEqual(response.status, 403)
        response.read()
        conn.close()

    def test_control_tokens_can_be_released_without_affecting_players(self):
        issued = [self.request('/api/v1/local-control', {})[1]['token'] for _ in range(16)]
        self.assertEqual(self.request('/api/v1/local-control', {})[0], 403)
        self.assertEqual(self.request('/api/v1/local-control/release', {}, token=issued[0])[0], 200)
        self.assertEqual(self.request('/api/v1/session', token=issued[0])[0], 401)
        self.assertEqual(self.request('/api/v1/local-control', {})[0], 200)
        self.assertEqual(self.request('/api/v1/local-control/release', {}, token=self.token)[0], 403)
        self.assertEqual(self.request('/api/v1/session', token=self.token)[0], 200)

    def test_local_control_release_rejects_browser_origin_without_revoking_token(self):
        status, issued = self.request('/api/v1/local-control', {})
        self.assertEqual(status, 200)
        control = issued['token']
        conn = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=3)
        conn.request('POST', '/api/v1/local-control/release', '{}', {
            'Authorization': 'Bearer ' + control,
            'Content-Type': 'application/json',
            'Origin': 'http://example.test',
        })
        response = conn.getresponse()
        self.assertEqual(response.status, 403)
        response.read()
        conn.close()
        self.assertEqual(self.request('/api/v1/session', token=control)[0], 200)
        self.assertEqual(self.request('/api/v1/local-control/release', {}, token=control)[0], 200)


class ConfigurationTests(unittest.TestCase):
    def test_ticketed_live_server_starts_with_preload_gate_enabled(self):
        callbacks = lambda *args: True
        pipeline = TicketedLivePcmPipeline(
            admission_factory=callbacks,
            on_priming=callbacks,
            submit_block=callbacks,
            drain_output=callbacks,
            startup_timeout_seconds=1.0,
            drain_timeout_seconds=1.0,
            submit_ahead_ns=0,
            queue_owner_poll_seconds=0.005,
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            server = create_server(
                '127.0.0.1', 0, [Path(temp_dir)], b'x' * 32,
                allow_no_code=True,
                preload_participants=2,
                quest_audio_live=dict(
                    endpoint='explicit', device_index=4, confirm_audible=True),
                _ticketed_live_pipeline=pipeline)
            try:
                self.assertFalse(server.state.preload_required)
                self.assertFalse(server.state.snapshot()['preload_required'])
                self.assertEqual(server.state.preload_participants, 2)
            finally:
                server.server_close()

    def test_live_requires_explicit_consent_and_pc_exclusion(self):
        config = dict(endpoint='selected', device_index=1, confirm_audible=True)
        for kwargs in (dict(quest_audio_live={**config, 'confirm_audible': False}),
                       dict(quest_audio_live=config, enable_audio=True),
                       dict(quest_audio_live=config, quest_audio_silent=True),
                       dict(quest_audio_live={**config, 'device_index': True})):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                create_server('127.0.0.1', 0, [], b'x' * 32, **kwargs)
