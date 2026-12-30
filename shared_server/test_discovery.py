import json
import socket
import time
import unittest
from unittest.mock import Mock, patch

from discovery import DiscoveryResponder, REQUEST, local_ipv4_addresses
from gui import App


class DiscoveryTest(unittest.TestCase):
    def test_udp_response_filter_rate_limit_and_shutdown(self):
        responder = DiscoveryResponder(18775, bind_host='127.0.0.1', port=0)
        address = responder.socket.getsockname()
        responder.start()
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
            client.bind(('127.0.0.1', 0))
            client.settimeout(0.3)
            try:
                client.sendto(REQUEST + b'junk', address)
                client.sendto(REQUEST + b'x' * 300, address)
                client.sendto(REQUEST, address)
                data, source = client.recvfrom(256)
                self.assertEqual(source, address)
                self.assertEqual(json.loads(data), {'service': '3dsync', 'version': 1, 'port': 18775})
                self.assertLessEqual(len(data), 128)
                client.sendto(REQUEST, address)
                with self.assertRaises(socket.timeout):
                    client.recvfrom(256)
            finally:
                responder.close()
            self.assertFalse(responder.thread.is_alive())
            self.assertEqual(responder.socket.fileno(), -1)
        # Socket is released, without relying on reuse options.
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as check:
            check.bind(address)

    def test_gui_rejects_discovery_without_lan_before_binding(self):
        app = Mock()
        app.server = None
        app.quest_audio.get.return_value = False
        app.quest_audio_live.get.return_value = False
        app.folders.get.return_value = ['folder']
        app.include_calibration.get.return_value = False
        app.port.get.return_value = '18775'
        app.preload_participants.get.return_value = '2'
        app.lan.get.return_value = False
        app.discover.get.return_value = True
        with patch('gui.create_server') as create, patch('gui.messagebox.showerror') as error:
            App.start(app)
        create.assert_not_called()
        self.assertIn('requires Allow LAN', error.call_args.args[1])

    def test_addresses_exclude_loopback_and_duplicates(self):
        records = [(socket.AF_INET, socket.SOCK_DGRAM, 0, '', (ip, 0))
                   for ip in ('127.0.0.1', '192.168.1.4', '192.168.1.4', '0.0.0.0')]
        with patch('discovery.socket.getaddrinfo', return_value=records):
            self.assertEqual(local_ipv4_addresses(), ['192.168.1.4'])


if __name__ == '__main__':
    unittest.main()