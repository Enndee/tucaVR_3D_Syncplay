"""Endpoint-free tests for read-only live WASAPI candidate discovery."""

import unittest

from wasapi_live_endpoints import list_six_channel_wasapi_endpoints
from windows_endpoint import portaudio_index_for_endpoint_id


class FakeSoundDevice:
    def __init__(self, *, hostapis=None, devices=None, rejected=()):
        self._hostapis = hostapis if hostapis is not None else [
            {'name': 'Windows WASAPI', 'devices': [0, 1, 2]}]
        self._devices = devices if devices is not None else [
            {'name': 'AVR', 'hostapi': 0, 'max_output_channels': 6},
            {'name': 'Headphones', 'hostapi': 0, 'max_output_channels': 2},
            {'name': 'USB AVR', 'hostapi': 0, 'max_output_channels': 8},
        ]
        self._rejected = set(rejected)
        self.checks = []

    def query_hostapis(self):
        return self._hostapis

    def query_devices(self, index=None):
        if index is None:
            return self._devices
        return self._devices[index]

    def check_output_settings(self, **settings):
        self.checks.append(settings)
        if settings['device'] in self._rejected:
            raise ValueError('unsupported format')


class WasapiLiveEndpointsTests(unittest.TestCase):
    def test_stable_endpoint_id_resolves_to_current_index(self):
        sounddevice = FakeSoundDevice()
        identities = {0: 'endpoint-a', 2: 'denon-endpoint'}
        self.assertEqual(portaudio_index_for_endpoint_id(
            sounddevice, 'denon-endpoint',
            endpoint_id_reader=lambda _sounddevice, index: identities[index]), 2)

    def test_stable_endpoint_resolution_fails_closed_when_missing_or_ambiguous(self):
        sounddevice = FakeSoundDevice()
        for identities in ({0: 'endpoint-a', 2: 'endpoint-b'},
                           {0: 'denon-endpoint', 2: 'denon-endpoint'}):
            with self.subTest(identities=identities), self.assertRaisesRegex(
                    RuntimeError, 'unavailable or not unique'):
                portaudio_index_for_endpoint_id(
                    sounddevice, 'denon-endpoint',
                    endpoint_id_reader=lambda _sounddevice, index: identities[index])

    def test_returns_exactly_compatible_unique_candidate_without_stream_api(self):
        sounddevice = FakeSoundDevice()
        identities = {0: 'endpoint-avr', 2: 'endpoint-usb-avr'}
        candidates = list_six_channel_wasapi_endpoints(
            sounddevice,
            endpoint_id_reader=lambda _sounddevice, index: identities[index])
        self.assertEqual([item['device_index'] for item in candidates], [0, 2])
        self.assertEqual(candidates[0]['endpoint_id'], 'endpoint-avr')
        self.assertEqual(sounddevice.checks, [
            {'device': 0, 'channels': 6, 'dtype': 'float32', 'samplerate': 48000},
            {'device': 2, 'channels': 6, 'dtype': 'float32', 'samplerate': 48000},
        ])
        self.assertFalse(hasattr(sounddevice, 'RawOutputStream'))

    def test_format_rejection_is_skipped(self):
        sounddevice = FakeSoundDevice(rejected=(0, 2))
        candidates = list_six_channel_wasapi_endpoints(
            sounddevice, endpoint_id_reader=lambda _sd, index: str(index))
        self.assertEqual(candidates, [])

    def test_duplicate_wasapi_device_names_are_not_offered(self):
        devices = [
            {'name': 'Duplicate AVR', 'hostapi': 0, 'max_output_channels': 6},
            {'name': 'Duplicate AVR', 'hostapi': 0, 'max_output_channels': 6},
            {'name': 'Stereo', 'hostapi': 0, 'max_output_channels': 2},
        ]
        sounddevice = FakeSoundDevice(
            hostapis=[{'name': 'Windows WASAPI', 'devices': [0, 1]}],
            devices=devices)
        candidates = list_six_channel_wasapi_endpoints(
            sounddevice, endpoint_id_reader=lambda _sd, index: str(index))
        self.assertEqual(candidates, [])
        self.assertEqual(sounddevice.checks, [])

    def test_missing_or_ambiguous_wasapi_host_fails_closed(self):
        for hosts in (
            [],
            [{'name': 'Windows WASAPI', 'devices': []},
             {'name': 'Windows WASAPI', 'devices': []}],
        ):
            with self.subTest(hosts=hosts), self.assertRaisesRegex(
                    RuntimeError, 'exactly one Windows WASAPI'):
                list_six_channel_wasapi_endpoints(
                    FakeSoundDevice(hostapis=hosts),
                    endpoint_id_reader=lambda _sd, _index: 'endpoint')

    def test_missing_endpoint_identity_fails_closed(self):
        with self.assertRaisesRegex(RuntimeError, 'identity is unavailable'):
            list_six_channel_wasapi_endpoints(
                FakeSoundDevice(), endpoint_id_reader=lambda _sd, _index: None)


if __name__ == '__main__':
    unittest.main()
