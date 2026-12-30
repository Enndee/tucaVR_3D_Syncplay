import unittest
from dataclasses import replace

from silent_preload_fence import PreloadSnapshot, SilentPreloadFence


class SilentPreloadFenceTests(unittest.TestCase):
    def setUp(self):
        self.now = 100
        self.snapshot = PreloadSnapshot('media', 3, 8, frozenset({'a', 'b'}), False)

    def fence(self):
        return SilentPreloadFence(self.snapshot, 'a', ttl=5, clock=lambda: self.now)

    def test_one_shot_success_and_secret_redaction(self):
        fence = self.fence()
        grant = fence.grant()
        self.assertNotIn('media', repr(self.snapshot))
        self.assertNotIn(grant, repr(fence))
        fence.authorize_start('a', grant, self.snapshot)
        with self.assertRaises(RuntimeError):
            fence.authorize_start('a', grant, self.snapshot)

    def test_changes_or_wrong_identity_burn_lease(self):
        for snapshot in (replace(self.snapshot, revision=4),
                         replace(self.snapshot, preload_epoch=9),
                         replace(self.snapshot, media_id='other'),
                         replace(self.snapshot, roster=frozenset({'a', 'c'})),
                         replace(self.snapshot, playing=True)):
            fence = self.fence()
            grant = fence.grant()
            with self.assertRaises(RuntimeError):
                fence.authorize_start('a', grant, snapshot)
            with self.assertRaises(RuntimeError):
                fence.authorize_start('a', grant, self.snapshot)
        fence = self.fence()
        grant = fence.grant()
        with self.assertRaises(RuntimeError):
            fence.authorize_start('b', grant, self.snapshot)

    def test_expiry_invalidation_and_bad_input(self):
        fence = self.fence()
        grant = fence.grant()
        self.now += 5
        with self.assertRaises(RuntimeError):
            fence.authorize_start('a', grant, self.snapshot)
        fence = self.fence()
        fence.invalidate()
        with self.assertRaises(RuntimeError):
            fence.grant()
        with self.assertRaises(ValueError):
            SilentPreloadFence(replace(self.snapshot, playing=True), 'a')
        with self.assertRaises(ValueError):
            SilentPreloadFence(self.snapshot, 'unknown')


if __name__ == '__main__':
    unittest.main()