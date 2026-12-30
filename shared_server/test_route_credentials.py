import threading
import unittest

from route_credentials import StreamCredentials


class StreamCredentialTests(unittest.TestCase):
    def test_bound_one_use_and_revoke(self):
        broker = StreamCredentials()
        token = broker.issue(1, 'source', 'media-session')
        self.assertFalse(broker.claim(token, 2, 'source', 'media-session'))
        self.assertFalse(broker.claim(token, 1, 'other', 'media-session'))
        self.assertFalse(broker.claim(token, 1, 'source', 'other'))
        self.assertTrue(broker.claim(token, 1, 'source', 'media-session'))
        self.assertFalse(broker.claim(token, 1, 'source', 'media-session'))
        token = broker.issue(2, 'source', 'media-session')
        broker.revoke()
        self.assertFalse(broker.claim(token, 2, 'source', 'media-session'))

    def test_expiry_and_replacement(self):
        now = [0]
        broker = StreamCredentials(ttl=2, clock=lambda: now[0])
        old = broker.issue(1, 's', 'm')
        token = broker.issue(2, 's', 'm')
        self.assertFalse(broker.claim(old, 1, 's', 'm'))
        now[0] = 2
        self.assertFalse(broker.claim(token, 2, 's', 'm'))

    def test_concurrent_claim_has_single_winner(self):
        broker = StreamCredentials()
        token = broker.issue(1, 's', 'm')
        barrier = threading.Barrier(3)
        results = []
        def claim():
            barrier.wait()
            results.append(broker.claim(token, 1, 's', 'm'))
        threads = [threading.Thread(target=claim) for _ in range(2)]
        for thread in threads:
            thread.start()
        barrier.wait()
        for thread in threads:
            thread.join(2)
            self.assertFalse(thread.is_alive())
        self.assertEqual(sorted(results), [False, True])


if __name__ == '__main__':
    unittest.main()