import unittest

from audio_streams import (
    AudioStream,
    AudioStreamProbeError,
    parse_audio_streams,
    select_audio_stream,
)


class AudioStreamProbeTests(unittest.TestCase):
    def test_parses_audio_only_preserving_source_indices_and_metadata(self):
        streams = parse_audio_streams({'streams': [
            {'index': 0, 'codec_type': 'video', 'codec_name': 'hevc'},
            {'index': 2, 'codec_type': 'audio', 'codec_name': 'ac3', 'channels': 6,
             'channel_layout': '5.1(side)', 'sample_rate': '48000',
             'tags': {'language': 'eng', 'title': 'Surround'}},
            {'index': 4, 'codec_type': 'audio', 'codec_name': 'aac',
             'tags': {'language': 'deu'}},
        ]})
        self.assertEqual(streams, (
            AudioStream(2, 'ac3', 'eng', 'Surround', 6, '5.1(side)', 48000),
            AudioStream(4, 'aac', 'deu', None, None, None, None),
        ))

    def test_metadata_is_sanitized_and_bounded(self):
        streams = parse_audio_streams({'streams': [
            {'index': 0, 'codec_type': 'audio', 'codec_name': ' pcm\n',
             'tags': {'title': '  Concert\x00 mix  ', 'language': ' en '}}
        ]})
        self.assertEqual(streams[0].codec_name, 'pcm')
        self.assertEqual(streams[0].title, 'Concert mix')
        self.assertEqual(streams[0].language, 'en')
        long = parse_audio_streams({'streams': [
            {'index': 1, 'codec_type': 'audio', 'tags': {'title': 'x' * 500}}
        ]})
        self.assertEqual(len(long[0].title), 128)

    def test_missing_metadata_remains_unknown(self):
        stream, = parse_audio_streams({'streams': [{'index': 7, 'codec_type': 'audio'}]})
        self.assertEqual(stream, AudioStream(7, None, None, None, None, None, None))

    def test_explicit_selection_never_guesses_or_uses_audio_ordinal(self):
        streams = parse_audio_streams({'streams': [
            {'index': 1, 'codec_type': 'audio'}, {'index': 5, 'codec_type': 'audio'}
        ]})
        self.assertEqual(select_audio_stream(streams, 5), streams[1])
        self.assertIsNone(select_audio_stream(streams, None, allow_no_audio=True))
        for selection in (None, 0, 2, -1, True, '5'):
            with self.subTest(selection=selection):
                with self.assertRaises(AudioStreamProbeError):
                    select_audio_stream(streams, selection)

    def test_malformed_probe_fails_without_partial_stream_list(self):
        invalid = (
            None,
            {},
            {'streams': {}},
            {'streams': [{'codec_type': 'audio'}]},
            {'streams': [{'index': True, 'codec_type': 'audio'}]},
            {'streams': [{'index': 1, 'codec_type': 'audio'},
                         {'index': 1, 'codec_type': 'audio'}]},
            {'streams': [{'index': 1, 'codec_type': 'audio', 'tags': []}]},
            {'streams': [{'index': 1, 'codec_type': 'audio', 'channels': 0}]},
            {'streams': [{'index': 1, 'codec_type': 'audio', 'sample_rate': '48k'}]},
        )
        for probe in invalid:
            with self.subTest(probe=probe):
                with self.assertRaises(AudioStreamProbeError):
                    parse_audio_streams(probe)

    def test_no_audio_is_distinct_from_invalid_probe_and_selection(self):
        streams = parse_audio_streams({'streams': [
            {'index': 0, 'codec_type': 'video'}
        ]})
        self.assertEqual(streams, ())
        with self.assertRaisesRegex(AudioStreamProbeError, 'unavailable'):
            select_audio_stream(streams, 0)
        with self.assertRaisesRegex(AudioStreamProbeError, 'required'):
            select_audio_stream(streams, None)
        with self.assertRaisesRegex(AudioStreamProbeError, 'policy'):
            select_audio_stream(streams, None, allow_no_audio=1)


if __name__ == '__main__':
    unittest.main()