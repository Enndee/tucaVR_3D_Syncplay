import unittest

from audio_route import RouteError
from route_control import ExperimentalRouteControl
from test_audio_route import PC


class Receiver:
    def __init__(self):
        self.epoch = None
        self.ready = False
        self.active = False
        self.fail_stop = False

    def prepare(self, epoch):
        self.epoch = epoch

    def wait_ready(self, epoch, timeout):
        return epoch == self.epoch and self.ready

    def commit(self, epoch):
        if epoch != self.epoch:
            raise RouteError('stale')
        self.active = True

    def stop(self, epoch):
        if self.fail_stop:
            raise RuntimeError('stop failed')
        self.active = False
        self.epoch = None

    def receive(self, epoch, sock, *, expected_token=None):
        raise RuntimeError('disconnect')


class RouteControlTests(unittest.TestCase):
    def setUp(self):
        self.pc, self.receiver = PC(), Receiver()
        self.control = ExperimentalRouteControl(self.pc, self.receiver, enabled=True)
        self.addCleanup(self.cleanup_route)

    def cleanup_route(self):
        self.receiver.fail_stop = False
        self.control.invalidate()
        try:
            self.control.wait_teardown(2)
        except RouteError:
            pass
        try:
            self.control.wait_teardown(2)
        except RouteError:
            pass

    def test_explicit_opt_in(self):
        with self.assertRaises(RouteError):
            ExperimentalRouteControl(self.pc, self.receiver)
        with self.assertRaises(RouteError):
            ExperimentalRouteControl(self.pc, self.receiver, enabled=1)

    def test_bound_mute_local_ready_and_pc_exclusion(self):
        self.control.request_pc()
        self.assertTrue(self.pc.active)
        with self.assertRaisesRegex(RouteError, 'teardown pending'):
            self.control.request_quest('source', 'media-session')
        self.control.wait_teardown(2)
        epoch = self.control.request_quest('source', 'media-session')
        self.assertFalse(self.pc.active)
        for source, session in [('other', 'media-session'), ('source', 'other')]:
            with self.assertRaises(RouteError):
                self.control.muted(epoch, source, session)
        with self.assertRaises(RouteError):
            self.control.commit(epoch, 'source', 'media-session')
        self.control.muted(epoch, 'source', 'media-session')
        self.receiver.ready = True
        self.control.commit(epoch, 'source', 'media-session')
        self.assertTrue(self.receiver.active)
        self.assertNotIn('source', self.control.snapshot())
        with self.assertRaisesRegex(RouteError, 'teardown pending'):
            self.control.request_pc()
        self.control.wait_teardown(2)
        self.control.request_pc()
        self.assertFalse(self.receiver.active)
        self.assertTrue(self.pc.active)
        with self.assertRaises(RouteError):
            self.control.muted(epoch, 'source', 'media-session')

    def test_disconnect_fences_and_does_not_fallback(self):
        epoch = self.control.request_quest('source', 'session')
        token = self.control.issue_stream_credential(epoch, 'source', 'session')
        with self.assertRaises(RuntimeError):
            self.control.receive(epoch, 'source', 'session', token, None)
        self.control.wait_teardown(2)
        self.assertEqual(self.control.snapshot()['owner'], 'none')
        self.assertFalse(self.pc.active)
        self.assertFalse(self.control.failed(epoch, 'source', 'session'))

    def test_stale_epoch_invalidation_cannot_revoke_replacement(self):
        old_epoch = self.control.request_quest('source', 'old-session')
        self.assertTrue(self.control.invalidate_epoch(old_epoch))
        self.control.wait_teardown(2)

        new_epoch = self.control.request_quest('source', 'new-session')
        self.assertFalse(self.control.invalidate_epoch(old_epoch))
        token = self.control.issue_stream_credential(new_epoch, 'source', 'new-session')
        self.assertIsInstance(token, str)
        self.assertEqual(self.control.snapshot()['epoch'], new_epoch)
        self.assertEqual(self.control.snapshot()['phase'], 'preparing')

        self.assertTrue(self.control.invalidate_epoch(new_epoch))
        self.control.wait_teardown(2)
        self.assertEqual(self.control.snapshot()['phase'], 'idle')

    def test_stop_failure_prevents_pc_restart(self):
        self.control.request_quest('source', 'session')
        self.receiver.fail_stop = True
        self.control.invalidate()
        with self.assertRaises(RouteError):
            self.control.wait_teardown(2)
        self.assertFalse(self.pc.active)
        self.assertTrue(self.control.snapshot()['poisoned'])
        with self.assertRaises(RouteError):
            self.control.request_pc()


if __name__ == '__main__':
    unittest.main()