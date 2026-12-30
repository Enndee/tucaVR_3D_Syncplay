"""Experimental in-process route arbitration; not an authenticated network API.

Neither bearer strings nor TQA2 credentials authenticate a host principal. No
physical output silence or synchronized playback is guaranteed here.
"""
import queue
import threading

MAX_ROUTE_EPOCH = (1 << 63) - 1


class RouteError(RuntimeError):
    pass


class _TeardownTicket:
    def __init__(self, epoch, receiver_epoch, operation_done, callbacks):
        self.epoch = epoch
        self.receiver_epoch = receiver_epoch
        self.operation_done = operation_done
        self.callbacks = list(callbacks)
        self.done = threading.Event()
        self.error = None
        self.completion_hook_done = False


class AudioRouteCoordinator:
    """Arbitrate one owner; keep admissions fenced until teardown is acknowledged."""

    def __init__(self, pc, receiver, *, allow_quest=False, timeout=10.0,
                 initial_epoch=0, epoch_limit=None):
        if timeout <= 0:
            raise ValueError('timeout must be positive')
        if type(initial_epoch) is not int or not 0 <= initial_epoch <= MAX_ROUTE_EPOCH:
            raise ValueError('initial route epoch must be a nonnegative signed 64-bit integer')
        if (epoch_limit is not None and
                (type(epoch_limit) is not int or initial_epoch < 0 or
                 epoch_limit <= initial_epoch or epoch_limit > MAX_ROUTE_EPOCH + 1)):
            raise ValueError('route epoch limit must be above the initial epoch')
        self._pc, self._receiver = pc, receiver
        self._allow_quest, self._timeout = allow_quest, timeout
        self._lock = threading.RLock()
        self._epoch = initial_epoch
        self._epoch_limit = epoch_limit
        self._owner = 'none'
        self._target = None
        self._source = None
        self._receiver_prepare_started = False
        self._muted = self._ready = False
        self._timer = None
        self._poisoned = False
        self._receiver_epoch = None
        self._phase = 'idle'
        self._operation_done = threading.Event()
        self._operation_done.set()
        self._operation_epoch = None
        self._ticket = None
        self._last_ticket = None
        self._teardown_hook = None
        self._post_teardown_hook = None
        self._teardown_complete_hook = None
        self._cleanup_gate = None
        self._teardown_queue = queue.Queue(maxsize=1)
        self._worker = threading.Thread(target=self._teardown_loop,
                                        name='audio-route-teardown', daemon=True)
        try:
            self._worker.start()
        except Exception:
            self._poisoned = True
            self._phase = 'quarantined'
            raise

    def _advance_epoch_locked(self):
        next_epoch = self._epoch + 1
        if (next_epoch > MAX_ROUTE_EPOCH or
                (self._epoch_limit is not None and next_epoch >= self._epoch_limit)):
            return False
        self._epoch = next_epoch
        return True

    def set_teardown_hook(self, hook):
        if hook is not None and not callable(hook):
            raise TypeError('teardown hook must be callable')
        with self._lock:
            if self._phase != 'idle' or self._receiver_epoch is not None:
                raise RouteError('teardown hook must be installed before use')
            self._teardown_hook = hook

    def set_post_teardown_hook(self, hook):
        if hook is not None and not callable(hook):
            raise TypeError('post-teardown hook must be callable')
        with self._lock:
            if self._phase != 'idle' or self._receiver_epoch is not None:
                raise RouteError('post-teardown hook must be installed before use')
            self._post_teardown_hook = hook

    def set_teardown_complete_hook(self, hook):
        """Install a success-only hook after receiver and adapter cleanup."""
        if hook is not None and not callable(hook):
            raise TypeError('teardown-complete hook must be callable')
        with self._lock:
            if self._phase != 'idle' or self._receiver_epoch is not None:
                raise RouteError('teardown-complete hook must be installed before use')
            self._teardown_complete_hook = hook

    def set_cleanup_gate(self, lock):
        if lock is not None and not hasattr(lock, 'acquire'):
            raise TypeError('cleanup gate must be a lock')
        with self._lock:
            if self._cleanup_gate is lock:
                return
            if self._phase != 'idle' or self._receiver_epoch is not None:
                raise RouteError('cleanup gate must be installed before use')
            self._cleanup_gate = lock

    def snapshot(self):
        with self._lock:
            return dict(epoch=self._epoch, owner=self._owner, target=self._target,
                        source=self._source, muted=self._muted, ready=self._ready,
                        phase=self._phase, teardown_pending=self._phase == 'revoking',
                        poisoned=self._poisoned)

    def _cancel_timer_locked(self):
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _reserve_teardown_locked(self, callback=None):
        if self._phase == 'revoking' and self._ticket is not None:
            if callback is not None:
                self._ticket.callbacks.append(callback)
            return self._ticket
        self._cancel_timer_locked()
        # If the reserved range is exhausted, still run teardown but poison
        # this coordinator so it cannot issue a potentially reused identity.
        if not self._advance_epoch_locked():
            self._poisoned = True
        self._owner = 'none'
        self._target = self._source = None
        self._muted = self._ready = False
        receiver_epoch = (self._receiver_epoch
                          if self._receiver_prepare_started else None)
        self._receiver_epoch = None
        self._receiver_prepare_started = False
        callbacks = []
        if self._teardown_hook is not None:
            callbacks.append(self._teardown_hook)
        if callback is not None:
            callbacks.append(callback)
        ticket = _TeardownTicket(self._epoch, receiver_epoch, self._operation_done, callbacks)
        self._ticket = self._last_ticket = ticket
        self._phase = 'revoking'
        cancel = getattr(self._receiver, 'cancel_epoch', None)
        if receiver_epoch is not None and callable(cancel):
            try:
                cancel(receiver_epoch)
            except Exception as exc:
                ticket.error = exc
        try:
            self._teardown_queue.put_nowait(ticket)
        except Exception as exc:
            ticket.error = exc
            ticket.done.set()
            self._poisoned = True
            self._phase = 'quarantined'
        return ticket

    def _run_callbacks(self, ticket, errors):
        while True:
            with self._lock:
                callbacks = tuple(ticket.callbacks)
                ticket.callbacks.clear()
            for callback in callbacks:
                try:
                    callback()
                except Exception as exc:
                    errors.append(exc)
            with self._lock:
                if not ticket.callbacks:
                    return

    def _teardown_loop(self):
        while True:
            ticket = self._teardown_queue.get()
            errors = []
            if ticket.error is not None:
                errors.append(ticket.error)
            ticket.operation_done.wait()
            gate = self._cleanup_gate
            if gate is not None:
                gate.acquire()
                gate.release()
            self._run_callbacks(ticket, errors)
            try:
                self._pc.stop()
            except Exception as exc:
                errors.append(exc)
            if ticket.receiver_epoch is not None:
                try:
                    self._receiver.stop(ticket.receiver_epoch)
                except Exception as exc:
                    errors.append(exc)
            if self._post_teardown_hook is not None:
                try:
                    self._post_teardown_hook()
                except Exception as exc:
                    errors.append(exc)
            while True:
                run_complete_hook = False
                with self._lock:
                    callbacks = tuple(ticket.callbacks)
                    ticket.callbacks.clear()
                    if not callbacks:
                        if errors:
                            ticket.error = errors[0]
                            self._poisoned = True
                            self._phase = 'quarantined'
                            ticket.done.set()
                            break
                        elif (self._teardown_complete_hook is not None and
                              not ticket.completion_hook_done):
                            ticket.completion_hook_done = True
                            run_complete_hook = True
                        elif self._ticket is ticket and self._phase == 'revoking':
                            self._ticket = None
                            self._phase = 'idle'
                            ticket.done.set()
                            break
                        else:
                            ticket.done.set()
                            break
                if run_complete_hook:
                    try:
                        self._teardown_complete_hook()
                    except Exception as exc:
                        errors.append(exc)
                    continue
                for callback in callbacks:
                    try:
                        callback()
                    except Exception as exc:
                        errors.append(exc)
            self._teardown_queue.task_done()

    def wait_teardown(self, timeout=None):
        with self._lock:
            ticket = self._last_ticket
            if ticket is None:
                if self._poisoned:
                    raise RouteError('audio route quarantined')
                return True
        budget = self._timeout if timeout is None else max(0.0, timeout)
        if not ticket.done.wait(budget):
            with self._lock:
                self._poisoned = True
                self._phase = 'quarantined'
            raise RouteError('audio teardown timed out; route quarantined')
        if ticket.error is not None or self.snapshot()['poisoned']:
            raise RouteError('audio teardown failed; route quarantined') from ticket.error
        return True

    def _begin_operation_locked(self):
        if self._poisoned:
            raise RouteError('audio route locked')
        if self._phase == 'revoking':
            raise RouteError('audio teardown pending; retry after acknowledgement')
        if self._phase != 'idle':
            raise RouteError('audio route already reserved')

    def reserve(self, owner, source=None):
        """Fence/reserve an epoch using memory-only work; safe under State.lock."""
        if owner not in ('pc', 'quest'):
            raise ValueError('invalid reserved owner')
        if owner == 'quest' and (not self._allow_quest or not isinstance(source, str) or not source):
            raise RouteError('quest route requires explicit opt-in and source identity')
        if owner == 'pc' and source is not None:
            raise ValueError('source only applies to quest')
        with self._lock:
            if self._phase in ('active', 'preparing'):
                self._reserve_teardown_locked()
                raise RouteError('audio teardown pending; retry after acknowledgement')
            if not self._advance_epoch_locked():
                raise RouteError('audio route epoch range exhausted')
            self._begin_operation_locked()
            epoch = self._epoch
            self._operation_epoch = epoch
            self._phase = 'preparing'
            self._target, self._source = owner, source
            self._owner = 'none'
            self._muted = self._ready = False
            if owner == 'quest':
                self._receiver_epoch = epoch
                self._receiver_prepare_started = False
            return epoch

    def prepare(self, epoch, *, defer_completion=False):
        """Perform reserved setup outside locks; optionally leave its ticket open."""
        with self._lock:
            if (type(epoch) is not int or epoch != self._epoch or
                    self._phase != 'preparing' or self._target not in ('pc', 'quest')):
                raise RouteError('stale route reservation')
            owner = self._target
            if owner == 'quest':
                # Publish before entering receiver code. If teardown wins while
                # prepare is in flight, its ticket must stop this exact epoch;
                # if teardown wins before this point, no receiver work exists.
                self._receiver_prepare_started = True
            # Setup is not in flight merely because an epoch was reserved. This
            # closes the stop-before-prepare hole: revocation can finish promptly
            # if it wins this lock, while a setup that wins must signal completion.
            self._operation_done.clear()
        try:
            if owner == 'pc':
                self._pc.start(epoch)
            else:
                self._receiver.prepare(epoch)
                with self._lock:
                    if self._phase != 'preparing' or self._epoch != epoch:
                        raise RouteError('route revoked during preparation')
                    timer = threading.Timer(self._timeout, self._expire, args=(epoch,))
                    timer.daemon = True
                    timer.start()
                    self._timer = timer
        except Exception:
            with self._lock:
                if self._phase == 'preparing' and self._epoch == epoch:
                    self._reserve_teardown_locked()
            raise
        finally:
            if not defer_completion:
                self._operation_done.set()
        with self._lock:
            if self._phase != 'preparing' or self._epoch != epoch:
                raise RouteError('route revoked during preparation')
            if owner == 'pc':
                self._owner, self._target = 'pc', None
                self._phase = 'active'
        return epoch

    def finish_operation(self, epoch):
        """A caller-managed setup operation has stopped touching this generation."""
        with self._lock:
            if self._operation_epoch != epoch:
                return False
            self._operation_done.set()
            return True

    def request(self, owner, source=None):
        if owner not in ('none', 'pc', 'quest'):
            raise ValueError('invalid owner')
        if owner == 'quest' and (not self._allow_quest or not isinstance(source, str) or not source):
            raise RouteError('quest route requires explicit opt-in and source identity')
        if owner != 'quest' and source is not None:
            raise ValueError('source only applies to quest')
        if owner == 'none':
            self.invalidate()
            return self.snapshot()['epoch']
        epoch = self.reserve(owner, source)
        return self.prepare(epoch)

    def _expire(self, epoch):
        with self._lock:
            if epoch == self._epoch and self._target == 'quest':
                self._reserve_teardown_locked()

    def _check(self, epoch):
        if (type(epoch) is not int or epoch != self._epoch or
                self._target != 'quest' or self._phase != 'preparing'):
            raise RouteError('stale route epoch')

    def headset_muted(self, epoch, source):
        with self._lock:
            # Session mute leases are renewed throughout playback. A repeated
            # acknowledgement for this active source must not re-enter prepare.
            if (type(epoch) is int and epoch == self._epoch and
                    self._phase == 'active' and self._owner == 'quest' and
                    source == self._source):
                return
            self._check(epoch)
            if source != self._source:
                raise RouteError('wrong source identity')
            self._muted = True

    def receiver_ready(self, epoch):
        with self._lock:
            self._check(epoch)
            self._ready = True

    def commit(self, epoch):
        with self._lock:
            self._check(epoch)
            if not self._muted or not self._ready:
                raise RouteError('route not ready')
            self._operation_done.clear()
        try:
            self._receiver.commit(epoch)
        except Exception:
            with self._lock:
                if self._phase == 'preparing' and self._epoch == epoch:
                    self._reserve_teardown_locked()
            raise
        finally:
            self._operation_done.set()
        with self._lock:
            if self._phase != 'preparing' or self._epoch != epoch:
                raise RouteError('route revoked during commit')
            self._cancel_timer_locked()
            self._owner, self._target = 'quest', None
            self._phase = 'active'

    def invalidate(self, epoch=None, *, callback=None):
        with self._lock:
            if epoch is not None and (type(epoch) is not int or epoch != self._epoch):
                return False
            if self._phase == 'revoking' and self._ticket is not None:
                if callback is not None:
                    self._ticket.callbacks.append(callback)
                return True
            if self._phase == 'idle' and self._receiver_epoch is None and callback is None:
                self._cancel_timer_locked()
                if not self._advance_epoch_locked():
                    self._poisoned = True
                    return False
                self._owner = 'none'
                self._target = self._source = None
                self._muted = self._ready = False
                return True
            self._reserve_teardown_locked(callback)
            return True
