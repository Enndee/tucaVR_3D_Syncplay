"""Explicit, in-process experimental route control; not a network endpoint.

The host must authenticate principals and bind them to its current media/session.
Neither a bearer string supplied in request JSON nor a TQA2 token establishes that
identity. No physical output silence or synchronized playback is guaranteed.
"""
import threading

try:
    from .audio_route import AudioRouteCoordinator, RouteError
    from .route_credentials import StreamCredentials
except ImportError:
    from audio_route import AudioRouteCoordinator, RouteError
    from route_credentials import StreamCredentials


class ExperimentalRouteControl:
    """PC-owned route lease with source, session and epoch fencing.

    The supplied PC adapter must exclusively control the *actual* PC audio path;
    the receiver must be a StagedReceiver. This API does not create listeners or
    enable client output. Call invalidate on every session/media/lifecycle change.
    """

    def __init__(self, pc, receiver, *, enabled=False, timeout=10,
                 initial_epoch=0, epoch_limit=None):
        if enabled is not True:
            raise RouteError('experimental route explicitly disabled')
        self._lock = threading.RLock()
        self._receiver = receiver
        self._route = AudioRouteCoordinator(
            pc, receiver, allow_quest=True, timeout=timeout,
            initial_epoch=initial_epoch, epoch_limit=epoch_limit)
        self._binding = None
        self._credentials = StreamCredentials()
        self._issued = False
        self._failure_handler = None

    def set_failure_handler(self, handler):
        if handler is not None and not callable(handler):
            raise TypeError('failure handler must be callable')
        with self._lock:
            self._failure_handler = handler

    def request_quest(self, source, session):
        if not isinstance(source, str) or not source or not isinstance(session, str) or not session:
            raise ValueError('authenticated source and session required')
        with self._lock:
            self._credentials.revoke()
            self._binding = None
            self._issued = False
        epoch = self._route.request('quest', source)
        with self._lock:
            snapshot = self._route.snapshot()
            if snapshot['epoch'] != epoch or snapshot['phase'] != 'preparing':
                raise RouteError('route revoked during reservation')
            self._binding = (epoch, source, session)
        return epoch

    def reserve_quest(self, source, session):
        """Publish a Quest epoch without starting any receiver or adapter work."""
        if not isinstance(source, str) or not source or not isinstance(session, str) or not session:
            raise ValueError('authenticated source and session required')
        with self._lock:
            self._credentials.revoke()
            self._binding = None
            self._issued = False
            epoch = self._route.reserve('quest', source)
            snapshot = self._route.snapshot()
            if snapshot['epoch'] != epoch or snapshot['phase'] != 'preparing':
                raise RouteError('route revoked during reservation')
            self._binding = (epoch, source, session)
            return epoch

    def prepare_reserved_quest(self, epoch, source, session):
        """Prepare one published reservation without completing its setup ticket."""
        with self._lock:
            self._check(epoch, source, session)
        return self._route.prepare(epoch, defer_completion=True)

    def finish_setup(self, epoch):
        """Release teardown's setup fence after all external setup work has ended."""
        return self._route.finish_operation(epoch)

    def _check(self, epoch, source, session):
        if (type(epoch) is not int or self._binding != (epoch, source, session)
                or self._route.snapshot()['epoch'] != epoch):
            raise RouteError('stale or unbound route')

    def muted(self, epoch, source, session):
        with self._lock:
            self._check(epoch, source, session)
            self._route.headset_muted(epoch, source)

    def issue_stream_credential(self, epoch, source, session):
        """Issue once to the authenticated selected source over a trusted channel."""
        with self._lock:
            self._check(epoch, source, session)
            if self._issued:
                raise RouteError('stream credential already issued')
            token = self._credentials.issue(epoch, source, session)
            self._issued = True
            return token

    def receive(self, epoch, source, session, credential, sock):
        """Claim one lease and run its stream; caller owns and closes the socket.

        Identity must be authenticated by the host, not taken from untrusted JSON.
        StagedReceiver rechecks epoch when registering the socket, closing the
        admission/teardown race. A rejected claim never tears down a valid stream.
        """
        with self._lock:
            self._check(epoch, source, session)
            if not self._credentials.claim(credential, epoch, source, session):
                raise RouteError('invalid stream credential')
        try:
            self._receiver.receive(epoch, sock, expected_token=credential)
        finally:
            self.failed(epoch, source, session)

    def commit(self, epoch, source, session):
        with self._lock:
            self._check(epoch, source, session)
            # Never accept a remote READY assertion as evidence of local readiness.
            if not self._receiver.wait_ready(epoch, 0):
                raise RouteError('receiver not ready')
            self._route.receiver_ready(epoch)
            self._route.commit(epoch)

    def failed(self, epoch, source, session):
        with self._lock:
            if self._binding != (epoch, source, session) or type(epoch) is not int:
                return False
            handler = self._failure_handler
        if handler is not None:
            # The State/session owner commits pause and revision before invoking
            # its normal nonblocking route invalidation path.
            return bool(handler(epoch))
        with self._lock:
            if self._binding != (epoch, source, session):
                return False
            self._credentials.revoke()
            self._binding = None
        return self._route.invalidate(epoch)

    def invalidate(self, *, callback=None):
        """Fence the lease and queue cleanup; acknowledgement is asynchronous."""
        with self._lock:
            self._credentials.revoke()
            self._binding = None
            self._route.invalidate(callback=callback)

    def invalidate_epoch(self, epoch, *, callback=None):
        """Invalidate only the matching lease; stale callbacks cannot revoke a replacement."""
        if type(epoch) is not int:
            return False
        with self._lock:
            if self._binding is not None and self._binding[0] != epoch:
                return False
            if self._route.snapshot()['epoch'] != epoch:
                return False
            self._credentials.revoke()
            self._binding = None
            return self._route.invalidate(epoch, callback=callback)

    def set_teardown_hook(self, hook):
        self._route.set_teardown_hook(hook)

    def set_post_teardown_hook(self, hook):
        self._route.set_post_teardown_hook(hook)

    def set_teardown_complete_hook(self, hook):
        self._route.set_teardown_complete_hook(hook)

    def set_cleanup_gate(self, lock):
        self._route.set_cleanup_gate(lock)

    def wait_teardown(self, timeout=None):
        return self._route.wait_teardown(timeout)

    def request_pc(self):
        """PC is the sole owner; failure to stop the receiver prevents restart."""
        with self._lock:
            self._credentials.revoke()
            self._binding = None
        return self._route.request('pc')

    def snapshot(self):
        with self._lock:
            result = self._route.snapshot()
            # Source identities can be credentials. Never return them in status.
            result.pop('source', None)
            return result
