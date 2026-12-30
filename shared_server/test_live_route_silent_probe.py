import threading
import unittest
from unittest.mock import patch

from live_route_silent_probe import MemorySink, make_silent_live_route
from test_quest_audio_receiver import frame
from server import create_server


class SilentLiveProbeTests(unittest.TestCase):
    def test_fixed_sink_retains_bounded_packets_without_audio_device(self):
        route = make_silent_live_route()
        route._silent_receiver.prepare(1)
        sink = route._silent_receiver.factory()
        self.assertIsInstance(sink.sink_factory('ignored', 0, True, threading.Event()), MemorySink)
        self.addCleanup(sink.close)
        timing = dict(route_epoch=1, generation=1, pts=0, dts=0,
                      time_base_num=1, time_base_den=90000)
        with self.assertRaisesRegex(RuntimeError, 'not committed'):
            sink.write_packet(frame(), **timing)
        self.assertIsNone(sink.sink)
        receiver = route._silent_receiver
        with receiver.lock:
            receiver.state = 'ready'  # Unit fixture: stand in for the protocol handshake.
        receiver.commit(1)
        sink.write_packet(frame(), **timing)
        self.assertTrue(receiver.cancel_epoch(1))
        with self.assertRaisesRegex(RuntimeError, 'route cancelled'):
            sink.write_packet(frame(), **timing)
        self.assertEqual(sink.capture.summary()['packets'], 1)
        sink.close()
        self.assertTrue(sink.capture.closed)

    def test_server_opt_in_never_uses_hardware_sink(self):
        server = create_server('127.0.0.1', 0, [], b'x' * 32, _test_live_route=True,
                               quest_audio_observer_token='ab' * 32)
        try:
            self.assertEqual(server.quest_audio_route.mode, 'live_pcm_51_v1')
            server.quest_audio_route._silent_receiver.prepare(1)
            sink = server.quest_audio_route._silent_receiver.factory()
            receiver = server.quest_audio_route._silent_receiver
            with receiver.lock:
                receiver.state = 'ready'
            receiver.commit(1)
            self.addCleanup(sink.close)
            self.assertIs(sink.sink_factory, MemorySink)
            with (patch('live_51_sink.LiveAc3Sink.start', side_effect=AssertionError('hardware startup')),
                  patch('subprocess.Popen', side_effect=AssertionError('decoder startup'))):
                sink.write_packet(frame(), route_epoch=1, generation=1, pts=0, dts=0,
                                  time_base_num=1, time_base_den=90000)
                self.assertIsInstance(sink.sink, MemorySink)
                sink.drain_with_cancel(threading.Event())
                sink.close()
            self.assertEqual(sink.capture.summary()['packets'], 1)
            self.assertTrue(sink.capture.closed)
        finally:
            server.server_close()

    def test_test_route_rejects_competing_audio(self):
        for kwargs in ({'_test_live_route': True, 'enable_audio': True},
                       {'_test_live_route': True, 'quest_audio_silent': True},
                       {'_test_live_route': True, 'audio_owner': 'pc'},
                       {'_test_live_route': True, 'quest_audio_live': {
                           'endpoint': 'fixture', 'device_index': 0, 'confirm_audible': True}},
                       {'_test_live_route': 'yes'}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                create_server('127.0.0.1', 0, [], b'x' * 32, **kwargs)


if __name__ == '__main__':
    unittest.main()