"""Pure generation-fenced model for backend-reported PCM drain evidence.

This module performs no waiting and queries no device. A real backend must supply
a documented clean-stop completion signal tied to this stream generation; abort
completion and application-queue emptiness are not drain evidence.
"""


class DeviceDrainFence:
    PENDING = 'pending'
    DRAINED = 'drained'
    ABORTED = 'aborted'
    QUARANTINED = 'quarantined'

    def __init__(self, generation, timeout_ns):
        if type(generation) is not int or generation <= 0:
            raise ValueError('invalid stream generation')
        if type(timeout_ns) is not int or timeout_ns <= 0:
            raise ValueError('invalid drain timeout')
        self.generation = generation
        self.timeout_ns = timeout_ns
        self.state = self.PENDING
        self.started_ns = None
        self.final_submitted_frame = None

    def begin_drain(self, generation, now_ns, final_submitted_frame):
        if self.started_ns is not None or self.state != self.PENDING:
            raise RuntimeError('drain fence already begun or terminal')
        if generation != self.generation:
            return False
        if (type(now_ns) is not int or now_ns < 0 or
                type(final_submitted_frame) is not int or final_submitted_frame < 0):
            self.state = self.QUARANTINED
            return False
        self.started_ns = now_ns
        self.final_submitted_frame = final_submitted_frame
        return True

    def backend_drained(self, generation, now_ns):
        """Accept a backend's documented clean-stop completion notification."""
        if self.state != self.PENDING or generation != self.generation:
            return self.state
        if self.started_ns is None or self.final_submitted_frame is None:
            self.state = self.QUARANTINED
            return self.state
        if type(now_ns) is not int or now_ns < self.started_ns:
            self.state = self.QUARANTINED
            return self.state
        if now_ns - self.started_ns > self.timeout_ns:
            self.state = self.QUARANTINED
            return self.state
        self.state = self.DRAINED
        return self.state

    def timeout(self, generation, now_ns):
        if self.state != self.PENDING or generation != self.generation:
            return self.state
        if (type(now_ns) is not int or self.started_ns is None or
                now_ns - self.started_ns < self.timeout_ns):
            return self.state
        self.state = self.QUARANTINED
        return self.state

    def abort(self, generation):
        if generation != self.generation or self.state != self.PENDING:
            return self.state
        self.state = self.ABORTED
        return self.state