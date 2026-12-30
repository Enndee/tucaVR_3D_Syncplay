import unittest

from audio_commit_gate import CommitGate


class CommitGateTests(unittest.TestCase):
    def test_precommit_buffered_packet_cannot_gain_authority(self):
        gate = CommitGate()
        # A packet constructed before commit cannot contain the future permit.
        buffered = (1, b'\x00' * 32)
        self.assertFalse(gate.allows(*buffered))
        permit = gate.commit(1)
        self.assertNotEqual(permit, buffered[1])
        self.assertFalse(gate.allows(*buffered))
        self.assertTrue(gate.allows(1, permit))

    def test_revocation_and_new_epoch_fence_old_permits(self):
        gate = CommitGate()
        first = gate.commit(1)
        self.assertTrue(gate.revoke(1))
        self.assertFalse(gate.allows(1, first))
        with self.assertRaises(ValueError):
            gate.commit(1)
        second = gate.commit(2)
        self.assertFalse(gate.revoke(1))
        self.assertFalse(gate.allows(2, first))
        self.assertFalse(gate.allows(1, second))
        self.assertTrue(gate.allows(2, second))

    def test_invalid_epoch_and_permit_types_fail_closed(self):
        gate = CommitGate()
        for epoch in (0, -1, True, '1'):
            with self.assertRaises(ValueError):
                gate.commit(epoch)
        permit = gate.commit(1)
        for candidate in (None, bytearray(permit), 'x', b'', permit[:-1]):
            self.assertFalse(gate.allows(1, candidate))
        self.assertFalse(gate.allows(True, permit))


if __name__ == '__main__':
    unittest.main()