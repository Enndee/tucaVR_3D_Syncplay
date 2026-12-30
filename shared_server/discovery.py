"""Opt-in unauthenticated IPv4 discovery; never includes library or credentials."""
import ipaddress
import json
import socket
import threading
import time

PORT = 38773
REQUEST = b'3DSYNC_DISCOVER_V1'


def local_ipv4_addresses():
    """Best-effort host addresses, not a guarantee of headset reachability."""
    try:
        addresses = {item[4][0] for item in socket.getaddrinfo(
            socket.gethostname(), None, socket.AF_INET, socket.SOCK_DGRAM)}
        return sorted(a for a in addresses if not ipaddress.ip_address(a).is_loopback
                      and not ipaddress.ip_address(a).is_unspecified)
    except OSError:
        return []


class DiscoveryResponder:
    def __init__(self, http_port, bind_host='0.0.0.0', port=PORT):
        if not 1 <= http_port <= 65535:
            raise ValueError('invalid HTTP port')
        self.response = json.dumps({'service': '3dsync', 'version': 1, 'port': http_port},
                                   separators=(',', ':')).encode('ascii')
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            self.socket.bind((bind_host, port))
            self.socket.settimeout(0.2)
        except Exception:
            self.socket.close()
            raise
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self.thread.start()

    def _run(self):
        last = 0.0
        while not self.stopped.is_set():
            try:
                packet, peer = self.socket.recvfrom(256)
                now = time.monotonic()
                # A global cap bounds both reflection bandwidth and per-packet work.
                if packet == REQUEST and now - last >= 0.2:
                    self.socket.sendto(self.response, peer)
                    last = now
            except socket.timeout:
                continue
            except OSError:
                if self.stopped.is_set():
                    break
                # Windows reports oversized datagrams as WSAEMSGSIZE.
                self.stopped.wait(0.05)

    def close(self):
        self.stopped.set()
        if self.thread.is_alive():
            self.thread.join(timeout=1)
        self.socket.close()
