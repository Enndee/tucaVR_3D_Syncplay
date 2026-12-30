"""Explicit test-only live-protocol server with an in-memory, non-audio sink.

This is not a production output mode. It exercises the live protocol against
real clients while retaining only bounded encoded packets in memory.
"""
from live_session_quest_route import LiveSessionQuestRoute
from quest_audio_lab import SilentCapture


class MemorySink:
    def __init__(self, endpoint, index, confirm_audible, failure_event):
        self.failure_event = failure_event
        self.capture = SilentCapture(1024 * 1024)

    def start(self):
        pass

    def write(self, data):
        self.capture.write(data)

    def write_packet(self, data, **timing):
        self.write(data)  # Memory capture has no presentation clock.

    def drain(self):
        """Writes finish synchronously; there is no output queue to drain."""

    def close(self):
        self.capture.close()


def make_silent_live_route(bind_host='127.0.0.1'):
    """Return a live-protocol route whose fixed sink cannot open audio."""
    return LiveSessionQuestRoute(endpoint='memory-only', device_index=0,
                                 confirm_audible=True, bind_host=bind_host,
                                 sink_factory=MemorySink)