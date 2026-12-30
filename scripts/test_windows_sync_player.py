import unittest
import threading

from pathlib import Path

from windows_sync_player import DEFAULT_MEDIA, create_server, parse_seek, request


class SeekParsingTests(unittest.TestCase):
    def test_default_media_is_ghost_ssd(self):
        self.assertEqual(DEFAULT_MEDIA, Path(r'E:\Ghost.in.the.Shell.3D.Chapter.1.mp4'))

    @unittest.skipUnless(DEFAULT_MEDIA.is_file(), 'Warcraft test file unavailable')
    def test_real_media_server_advertises_hou_and_serves_bytes(self):
        import http.client

        server = create_server('127.0.0.1', 0, DEFAULT_MEDIA, layout='HOU')
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            self.assertEqual(request(server.server_port, 'GET', '/state')['layout'], 'HOU')
            conn = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=5)
            try:
                conn.request('GET', '/media', headers={'Range': 'bytes=0-31'})
                response = conn.getresponse()
                self.assertEqual(response.status, 206)
                self.assertEqual(len(response.read()), 32)
            finally:
                conn.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_valid(self):
        for text, expected in [('90', 90), ('01:30', 90), ('1:02:03', 3723), ('0', 0)]:
            with self.subTest(text=text):
                self.assertEqual(parse_seek(text), expected)

    def test_invalid(self):
        for text in ('', '-1', '1:60', '1:2:60', '1:2:3:4', 'nan', '1000000000'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                parse_seek(text)


if __name__ == '__main__':
    unittest.main()