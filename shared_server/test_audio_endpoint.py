import unittest

from audio_endpoint import AudioEndpointFence, AudioEndpointProfile, AudioEndpointProfileError


class AudioEndpointProfileTests(unittest.TestCase):
    def setUp(self):
        self.profile = AudioEndpointProfile(
            'stable-endpoint-id', 'float32', 48_000, 2, 'stereo')

    def test_explicit_profile_is_required_and_validated(self):
        with self.assertRaisesRegex(AudioEndpointProfileError, 'explicit endpoint profile'):
            AudioEndpointFence(1, None)
        for values in (
                ('', 'float32', 48_000, 2, 'stereo'),
                (' endpoint ', 'float32', 48_000, 2, 'stereo'),
                ('endpoint', '', 48_000, 2, 'stereo'),
                ('endpoint', 'float32', True, 2, 'stereo'),
                ('endpoint', 'float32', 48_000, 0, 'stereo'),
                ('endpoint', 'float32', 48_000, 2, ''),
        ):
            with self.subTest(values=values):
                with self.assertRaises(AudioEndpointProfileError):
                    AudioEndpointProfile(*values)

    def test_exact_profile_binds_once_and_validates_current_endpoint(self):
        fence = AudioEndpointFence(3, self.profile)
        self.assertFalse(fence.validate(3, self.profile))
        self.assertTrue(fence.arm(3, self.profile))
        self.assertTrue(fence.validate(3, self.profile))
        self.assertTrue(fence.arm(3, self.profile))
        self.assertFalse(fence.revoked)
        self.assertTrue(fence.validate(3, self.profile))

    def test_wrong_generation_is_ignored_without_poisoning_current_profile(self):
        fence = AudioEndpointFence(3, self.profile)
        self.assertFalse(fence.arm(2, self.profile))
        self.assertFalse(fence.arm(True, self.profile))
        self.assertFalse(fence.revoked)
        self.assertTrue(fence.arm(3, self.profile))
        self.assertFalse(fence.validate(2, self.profile))
        self.assertFalse(fence.validate(True, self.profile))
        self.assertFalse(fence.revoked)

    def test_identity_or_format_change_revokes_without_fallback(self):
        fence = AudioEndpointFence(3, self.profile)
        self.assertTrue(fence.arm(3, self.profile))
        changed_profiles = (
            None,
            AudioEndpointProfile('other-endpoint-id', 'float32', 48_000, 2, 'stereo'),
            AudioEndpointProfile('stable-endpoint-id', 'int16', 48_000, 2, 'stereo'),
            AudioEndpointProfile('stable-endpoint-id', 'float32', 44_100, 2, 'stereo'),
            AudioEndpointProfile('stable-endpoint-id', 'float32', 48_000, 6, '5.1'),
        )
        for changed in changed_profiles:
            with self.subTest(changed=changed):
                candidate = AudioEndpointFence(3, self.profile)
                self.assertTrue(candidate.arm(3, self.profile))
                self.assertFalse(candidate.validate(3, changed))
                self.assertTrue(candidate.revoked)
                self.assertIsNone(candidate.negotiated)
                self.assertFalse(candidate.arm(3, self.profile))


if __name__ == '__main__':
    unittest.main()