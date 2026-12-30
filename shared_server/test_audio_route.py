import threading
import time
import unittest

from audio_route import AudioRouteCoordinator, RouteError


class PC:
    def __init__(self):
        self.active = False
        self.fail_stop = False

    def start(self, epoch):
        self.active = True

    def stop(self):
        if self.fail_stop:
            raise OSError('stop failed')
        self.active = False


class Receiver:
    def __init__(self, pc):
        self.pc = pc
        self.epoch = None
        self.active = False

    def prepare(self, epoch):
        assert not self.pc.active
        self.epoch = epoch

    def commit(self, epoch):
        assert self.epoch == epoch and not self.pc.active
        self.active = True

    def stop(self, epoch):
        self.active = False
        self.epoch = None


class CoordinatorTest(unittest.TestCase):
    def setUp(self):
        self.pc = PC()
        self.receiver = Receiver(self.pc)
        self.route = AudioRouteCoordinator(self.pc, self.receiver, allow_quest=True)

    def tearDown(self):
        if not self.route.snapshot()['poisoned']:
            self.route.invalidate()
            try:
                self.route.wait_teardown(2)
            except RouteError:
                pass

    def test_opt_in_and_fenced_handshake(self):
        disabled = AudioRouteCoordinator(self.pc, self.receiver)
        with self.assertRaises(RouteError):
            disabled.request('quest', 'one')
        self.route.request('pc')
        with self.assertRaisesRegex(RouteError, 'teardown pending'):
            self.route.request('quest', 'one')
        self.route.wait_teardown(2)
        epoch = self.route.request('quest', 'one')
        with self.assertRaises(RouteError):
            self.route.headset_muted(epoch, 'other')
        self.route.headset_muted(epoch, 'one')
        self.route.receiver_ready(epoch)
        self.route.commit(epoch)
        self.assertTrue(self.receiver.active)
        self.assertEqual(self.route.snapshot()['owner'], 'quest')
        self.route.invalidate(epoch)
        self.route.wait_teardown(2)
        self.assertFalse(self.receiver.active)
        self.assertEqual(self.route.snapshot()['owner'], 'none')
        with self.assertRaises(RouteError):
            self.route.receiver_ready(epoch)
        self.assertFalse(self.route.invalidate(epoch))

    def test_coordinator_uses_reserved_server_epoch_range(self):
        route = AudioRouteCoordinator(
            self.pc, self.receiver, allow_quest=True,
            initial_epoch=1_700_000_000_000_000_000,
            epoch_limit=1_700_000_004_000_000_000)
        epoch = route.request('quest', 'one')
        self.assertEqual(epoch, 1_700_000_000_000_000_001)
        route.invalidate(epoch)
        route.wait_teardown(2)
        self.assertFalse(route.snapshot()['poisoned'])

    def test_pc_handoff_and_poison_on_failed_stop(self):
        epoch = self.route.request('quest', 'one')
        self.route.headset_muted(epoch, 'one')
        self.route.receiver_ready(epoch)
        self.route.commit(epoch)
        with self.assertRaisesRegex(RouteError, 'teardown pending'):
            self.route.request('pc')
        self.route.wait_teardown(2)
        self.route.request('pc')
        self.assertTrue(self.pc.active)
        self.assertFalse(self.receiver.active)
        self.pc.fail_stop = True
        with self.assertRaisesRegex(RouteError, 'teardown pending'):
            self.route.request('quest', 'one')
        with self.assertRaises(RouteError):
            self.route.wait_teardown(2)
        self.assertTrue(self.route.snapshot()['poisoned'])
        with self.assertRaises(RouteError):
            self.route.request('pc')

    def test_active_mute_heartbeat_preserves_route_and_rejects_stale_identity(self):
        epoch = self.route.request('quest', 'one')
        self.route.headset_muted(epoch, 'one')
        self.route.receiver_ready(epoch)
        self.route.commit(epoch)
        active = self.route.snapshot()
        self.route.headset_muted(epoch, 'one')
        self.assertEqual(self.route.snapshot(), active)
        self.assertTrue(self.receiver.active)
        for wrong_epoch, wrong_source in ((epoch + 1, 'one'), (epoch, 'other'), (True, 'one')):
            with self.assertRaises(RouteError):
                self.route.headset_muted(wrong_epoch, wrong_source)
        self.route.invalidate(epoch)
        self.route.wait_teardown(2)
        with self.assertRaises(RouteError):
            self.route.headset_muted(epoch, 'one')

    def test_timeout_and_late_callback(self):
        route = AudioRouteCoordinator(self.pc, self.receiver, allow_quest=True, timeout=.05)
        epoch = route.request('quest', 'one')
        time.sleep(.15)
        route.wait_teardown(2)
        self.assertEqual(route.snapshot()['owner'], 'none')
        with self.assertRaises(RouteError):
            route.headset_muted(epoch, 'one')
        route.invalidate()

    def test_concurrent_reports_and_invalidate(self):
        epoch = self.route.request('quest', 'one')
        self.route.headset_muted(epoch, 'one')
        self.route.receiver_ready(epoch)
        barrier = threading.Barrier(2)
        def revoke():
            barrier.wait()
            self.route.invalidate(epoch)
        worker = threading.Thread(target=revoke)
        worker.start()
        barrier.wait()
        try:
            self.route.commit(epoch)
        except RouteError:
            pass
        worker.join()
        self.route.wait_teardown(2)
        self.assertFalse(self.receiver.active)
        self.assertFalse(self.pc.active)
        self.assertEqual(self.route.snapshot()['owner'], 'none')

    def test_blocked_teardown_times_out_and_quarantines_reacquisition(self):
        entered = threading.Event()
        release = threading.Event()
        stopped = threading.Event()

        class BlockedPC(PC):
            def stop(self):
                entered.set()
                release.wait(2)
                self.active = False
                stopped.set()

        pc = BlockedPC()
        route = AudioRouteCoordinator(pc, Receiver(pc), allow_quest=True, timeout=.05)
        route.request('pc')
        route.invalidate()
        self.assertTrue(entered.wait(1), 'teardown worker did not enter stop')
        with self.assertRaisesRegex(RouteError, 'timed out'):
            route.wait_teardown(.01)
        self.assertTrue(route.snapshot()['poisoned'])
        with self.assertRaisesRegex(RouteError, 'locked'):
            route.request('pc')
        release.set()
        self.assertTrue(stopped.wait(1), 'late stop did not finish')
        self.assertTrue(route._last_ticket.done.wait(1), 'late teardown ticket did not finish')
        self.assertEqual(route.snapshot()['phase'], 'quarantined')
        self.assertTrue(route.snapshot()['poisoned'])
        with self.assertRaisesRegex(RouteError, 'locked'):
            route.request('pc')

    def test_repeated_invalidation_coalesces_one_generation_teardown(self):
        stop_entered = threading.Event()
        release_stop = threading.Event()

        class CountingReceiver(Receiver):
            def __init__(self, pc):
                super().__init__(pc)
                self.stop_calls = []
                self.cancel_calls = []

            def cancel_epoch(self, epoch):
                self.cancel_calls.append(epoch)

            def stop(self, epoch):
                self.stop_calls.append(epoch)
                stop_entered.set()
                if not release_stop.wait(2):
                    raise RuntimeError('stop test timed out')
                super().stop(epoch)

        receiver = CountingReceiver(self.pc)
        route = AudioRouteCoordinator(self.pc, receiver, allow_quest=True)
        epoch = route.request('quest', 'source')
        self.assertTrue(route.invalidate(epoch))
        self.assertTrue(stop_entered.wait(1), 'teardown did not reach receiver stop')
        ticket = route._ticket
        self.assertIsNotNone(ticket)
        self.assertTrue(route.invalidate())
        self.assertIs(route._ticket, ticket)
        self.assertEqual(receiver.cancel_calls, [epoch])
        self.assertEqual(receiver.stop_calls, [epoch])

        with self.assertRaisesRegex(RouteError, 'teardown pending'):
            route.request('quest', 'replacement')
        release_stop.set()
        route.wait_teardown(2)
        self.assertEqual(receiver.stop_calls, [epoch])
        self.assertFalse(receiver.active)
        self.assertEqual(route.snapshot()['phase'], 'idle')

    def test_revoke_during_blocked_prepare_waits_then_stops_old_generation(self):
        entered = threading.Event()
        release = threading.Event()

        class BlockedReceiver(Receiver):
            def __init__(self, pc):
                super().__init__(pc)
                self.stopped_epochs = []

            def prepare(self, epoch):
                entered.set()
                if not release.wait(2):
                    raise RuntimeError('prepare test timed out')
                super().prepare(epoch)

            def stop(self, epoch):
                self.stopped_epochs.append(epoch)
                super().stop(epoch)

        receiver = BlockedReceiver(self.pc)
        route = AudioRouteCoordinator(self.pc, receiver, allow_quest=True)
        request_errors = []
        def request():
            try:
                route.request('quest', 'one')
            except RouteError as exc:
                request_errors.append(exc)
        requester = threading.Thread(target=request)
        requester.start()
        self.assertTrue(entered.wait(1), 'receiver prepare did not start')
        route.invalidate()
        self.assertTrue(route.snapshot()['teardown_pending'])
        release.set()
        requester.join(2)
        self.assertFalse(requester.is_alive())
        self.assertTrue(request_errors)
        route.wait_teardown(2)
        self.assertEqual(route.snapshot()['owner'], 'none')
        self.assertEqual(receiver.stopped_epochs, [1])

    def test_stop_before_prepare_does_not_admit_or_stop_unstarted_receiver(self):
        epoch = self.route.reserve('quest', 'source')
        self.assertEqual(self.route.snapshot()['phase'], 'preparing')
        self.assertTrue(self.route.invalidate(epoch))
        self.route.wait_teardown(2)
        self.assertEqual(self.route.snapshot()['phase'], 'idle')
        self.assertIsNone(self.receiver.epoch)
        with self.assertRaisesRegex(RouteError, 'stale route reservation'):
            self.route.prepare(epoch)
        self.assertIsNone(self.receiver.epoch)

    def test_post_teardown_timeout_quarantines_late_completion(self):
        entered, release = threading.Event(), threading.Event()
        route = AudioRouteCoordinator(self.pc, self.receiver, allow_quest=True, timeout=.05)

        def blocked_post_teardown():
            entered.set()
            if not release.wait(2):
                raise TimeoutError('post-teardown gate timed out')

        route.set_post_teardown_hook(blocked_post_teardown)
        epoch = route.request('quest', 'source')
        self.assertTrue(route.invalidate(epoch))
        self.assertTrue(entered.wait(1), 'post-teardown hook did not reach its gate')
        with self.assertRaisesRegex(RouteError, 'timed out'):
            route.wait_teardown(.01)
        self.assertEqual(route.snapshot()['phase'], 'quarantined')
        self.assertTrue(route.snapshot()['poisoned'])
        with self.assertRaisesRegex(RouteError, 'locked'):
            route.reserve('quest', 'replacement')
        release.set()
        self.assertTrue(route._last_ticket.done.wait(1), 'late ticket did not finish after release')
        self.assertEqual(route.snapshot()['phase'], 'quarantined')
        with self.assertRaisesRegex(RouteError, 'locked'):
            route.reserve('quest', 'replacement')

if __name__ == '__main__':
    unittest.main()
