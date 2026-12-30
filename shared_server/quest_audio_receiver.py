"""Experimental, opt-in Quest AC-3 receiver; not an A/V synchronization clock.

See QUEST_AUDIO_PROTOCOL.md. LAN traffic and its token are plaintext.
"""
import argparse
import hmac
import ipaddress
import json
import logging
import os
import re
import shutil
import socket
import struct
import subprocess
import threading
import time

try:
    from .ticketed_audio_diagnostics import safe_ticketed_audio_failure_detail
except ImportError:
    from ticketed_audio_diagnostics import safe_ticketed_audio_failure_detail

MAGIC = b'TQA2'
MAX_RECORD = 262144
MAX_CONFIG = 4096
UNKNOWN_TS = -(1 << 63)
BITRATES = (32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 384, 448, 512, 576, 640)


class ProtocolError(ValueError):
    pass


def read_exact(sock, size, stopped=None):
    data = bytearray()
    started = time.monotonic()
    idle_deadline = started + 10
    # Bound total record-read time as well as idle time so a peer cannot keep
    # a read alive forever by trickling bytes just before each idle timeout.
    total_deadline = started + min(120, max(30, 10 + size / 4096))
    while len(data) < size:
        if stopped is not None and stopped.is_set():
            raise ProtocolError('receiver stopped')
        now = time.monotonic()
        if now >= total_deadline:
            raise ProtocolError('stream read deadline exceeded')
        sock.settimeout(min(0.25, idle_deadline - now, total_deadline - now))
        try:
            chunk = sock.recv(size - len(data))
        except socket.timeout:
            now = time.monotonic()
            if now >= total_deadline:
                raise ProtocolError('stream read deadline exceeded')
            if now >= idle_deadline:
                raise ProtocolError('stream idle timeout')
            continue
        if not chunk:
            raise ProtocolError('unexpected EOF')
        data.extend(chunk)
        idle_deadline = time.monotonic() + 10
    return bytes(data)


def record(sock, stopped=None):
    kind, size = struct.unpack('>BI', read_exact(sock, 5, stopped))
    if size > MAX_RECORD or (kind == 1 and size > MAX_CONFIG):
        raise ProtocolError('record too large')
    return kind, read_exact(sock, size, stopped)


def config(payload, token, *, require_source_identity=False):
    try:
        obj = json.loads(payload.decode('utf-8'), object_pairs_hook=_unique)
    except (UnicodeError, ValueError, TypeError) as exc:
        raise ProtocolError('invalid config JSON') from exc
    fields = {'codec', 'sample_rate', 'channels', 'layout', 'time_base_num', 'time_base_den', 'extradata_hex', 'token'}
    identity_fields = {'source_identity_version', 'media_id', 'media_generation', 'stream_index'}
    if (not isinstance(obj, dict) or
            set(obj) not in (fields, fields | identity_fields) or
            (require_source_identity and not identity_fields.issubset(obj))):
        raise ProtocolError('invalid config fields')
    if not isinstance(obj['token'], str) or not hmac.compare_digest(obj['token'].encode('utf-8'), token.encode('utf-8')):
        raise ProtocolError('authentication failed')
    if (type(obj['sample_rate']) is not int or type(obj['channels']) is not int or
            (obj['codec'], obj['sample_rate'], obj['channels'], obj['layout'], obj['extradata_hex']) != ('ac3', 48000, 6, '5.1(side)', '')):
        raise ProtocolError('unsupported codec or layout')
    for key in ('time_base_num', 'time_base_den'):
        if type(obj[key]) is not int or not 1 <= obj[key] <= 1000000000:
            raise ProtocolError('invalid time base')
    if identity_fields.issubset(obj):
        if (type(obj['source_identity_version']) is not int or obj['source_identity_version'] != 1 or
                not isinstance(obj['media_id'], str) or
                not re.fullmatch(r'[0-9a-f]{64}', obj['media_id']) or
                type(obj['media_generation']) is not int or
                not 1 <= obj['media_generation'] < (1 << 63) or
                type(obj['stream_index']) is not int or
                not 0 <= obj['stream_index'] <= 0x7fffffff):
            raise ProtocolError('invalid source identity')
    return obj


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate key')
        result[key] = value
    return result


def validate_ac3(data):
    """Require complete 48 kHz 3/2+LFE AC-3 frames, not E-AC-3."""
    pos = 0
    frame_count = 0
    while pos < len(data):
        if len(data) - pos < 7 or data[pos:pos + 2] != b'\x0b\x77':
            raise ProtocolError('invalid AC-3 syncframe')
        header = data[pos:pos + 7]
        fscod, code = header[4] >> 6, header[4] & 63
        if fscod != 0 or code >= 38 or header[5] >> 3 > 10:
            raise ProtocolError('unsupported AC-3 frame')
        size = BITRATES[code // 2] * 4
        if pos + size > len(data):
            raise ProtocolError('incomplete AC-3 frame')
        # acmod=7 carries cmixlev and surmixlev, then lfeon.
        acmod = header[6] >> 5
        lfeon = (header[6] >> 0) & 1
        if acmod != 7 or lfeon != 1:
            raise ProtocolError('AC-3 frame is not 5.1(side)')
        pos += size
        frame_count += 1
    if not data:
        raise ProtocolError('empty AC-3 packet')
    return frame_count


class FFplaySink:
    def __init__(self, executable='ffplay'):
        path = shutil.which(executable)
        if not path:
            raise RuntimeError('ffplay not found')
        env = os.environ.copy()
        env['SDL_AUDIO_CHANNELS'] = '6'
        self.process = subprocess.Popen([path, '-nodisp', '-autoexit', '-loglevel', 'error', '-f', 'ac3', '-i', 'pipe:0'], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
        self.close_lock = threading.Lock()
        self.closed = False

    def write(self, data):
        if self.process.poll() is not None:
            raise RuntimeError('ffplay exited: %s' % self.process.returncode)
        self.process.stdin.write(data)
        self.process.stdin.flush()

    def close(self):
        # Terminate before closing stdin: a concurrent write can otherwise block.
        with self.close_lock:
            if self.closed:
                return
            self.closed = True
            if self.process.poll() is None:
                self.process.terminate()
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=3)
            self.process.stdin.close()


class Receiver:
    def __init__(self, token, sink_factory=None):
        if not isinstance(token, str) or not re.fullmatch('[0-9a-f]{64}', token):
            raise ValueError('token must be 64 lowercase hex characters from a secure random source')
        if sink_factory is None:
            raise ValueError('an explicit test sink is required; playback is unscheduled')
        self.token, self.sink_factory = token, sink_factory
        self.failure_reason = None
        self.last_received_sequence = None
        self.sink = None
        self.stopped = threading.Event()
        self.connection = None

    def stop(self):
        self.stopped.set()
        if self.connection:
            try:
                self.connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        if self.sink:
            self.sink.close()

    def receive(self, sock):
        self.connection = sock
        sock.settimeout(0.25)
        self.failure_reason = None
        self.last_received_sequence = 0
        try:
            if read_exact(sock, 4, self.stopped) != MAGIC:
                raise ProtocolError('bad magic')
            kind, payload = record(sock, self.stopped)
            if kind != 1:
                raise ProtocolError('config required')
            config(payload, self.token)
            last_pts = last_dts = None
            received_sequence = 0
            generation = 0
            while not self.stopped.is_set():
                try:
                    kind, payload = record(sock, self.stopped)
                except ProtocolError as exc:
                    reason = str(exc)
                    if reason == 'unexpected EOF' and generation > 0:
                        reason = 'unexpected EOF after stream start'
                    raise ProtocolError(reason) from exc
                if kind == 2:
                    if len(payload) < 25:
                        raise ProtocolError('short packet')
                    packet_generation, pts, dts = struct.unpack('>Qqq', payload[:24])
                    if not generation or packet_generation != generation:
                        raise ProtocolError('stale or unexpected packet generation')
                    if pts == UNKNOWN_TS:
                        raise ProtocolError('packet PTS required')
                    if last_pts is not None and pts < last_pts:
                        raise ProtocolError('PTS regressed without RESET')
                    if dts != UNKNOWN_TS and last_dts is not None and dts < last_dts:
                        raise ProtocolError('DTS regressed without RESET')
                    frame = payload[24:]
                    validate_ac3(frame)
                    received_sequence += 1
                    self.last_received_sequence = received_sequence
                    last_pts = pts
                    if dts != UNKNOWN_TS:
                        last_dts = dts
                    if self.sink is None:
                        self.sink = self.sink_factory()
                    if self.stopped.is_set():
                        raise ProtocolError('receiver stopped')
                    self.sink.write(frame)
                elif kind == 3 and len(payload) == 8:
                    new_generation, = struct.unpack('>Q', payload)
                    if generation == (1 << 64) - 1 or new_generation != generation + 1:
                        raise ProtocolError('invalid reset generation')
                    if self.sink:
                        self.sink.close()
                        self.sink = None
                    last_pts = last_dts = None
                    generation = new_generation
                    sock.sendall(struct.pack('>BIQ', 5, 8, generation))
                elif kind == 4 and not payload:
                    self.failure_reason = 'stream ended'
                    return
                else:
                    raise ProtocolError('unknown record type')
        except (ProtocolError, OSError) as exc:
            safe_reason = str(exc) if type(exc) is ProtocolError else 'network error'
            allowed = {'unexpected EOF', 'unexpected EOF after stream start',
                       'stream idle timeout', 'stream read deadline exceeded', 'stream ended',
                       'invalid AC-3 syncframe', 'incomplete AC-3 frame',
                       'unsupported AC-3 frame', 'empty AC-3 packet',
                       'invalid generation or timestamp', 'stale or unexpected packet generation',
                       'PTS regressed without RESET', 'DTS regressed without RESET',
                       'short packet', 'record too large', 'unknown record type',
                       'config required', 'invalid record type', 'receiver stopped'}
            self.failure_reason = (safe_reason if safe_reason in allowed else
                                   'protocol error' if isinstance(exc, ProtocolError) else
                                   'network error')
            raise
        finally:
            if self.sink:
                self.sink.close()
                self.sink = None
            self.connection = None


class StagedReceiver:
    """Isolated coordinator experiment; not connected to the standalone CLI.

    The sink factory must open a silent sink; close must abort concurrent writes.
    Epochs are local route fences, unrelated to the sender's TQA2 generation.
    fence_inflight is an opt-in local read fence that records whether each
    TQA2 record began before commit. By default, those records are dropped.
    It is not a wire admission fence and cannot establish packet origin or
    drain bytes queued before the read boundary.

    stage_before_commit is a test-only opt-in for sinks with stage_packet().
    It feeds validated pre-commit records into a separately held PCM queue;
    it never commits the receiver or authorizes output. It requires the local
    in-flight fence so every record has a clear pre/post-commit disposition.

    ticketed_priming is the distinct live path. It requires the exact typed
    TicketedTimestampedReceiverSink and routes pre-commit packets through its
    TicketedPcmAdmission. This path remains output-gated by the ticket and
    receiver commit latch; it cannot use a generic or test-only sink.

    An optional sink.failure_event is a threading.Event set on asynchronous
    failure, not normal close. A watcher cancels the socket; the existing
    receive teardown calls on_failure off-thread and is fenced by epoch.

    A sink may optionally implement write_packet(data, *, route_epoch,
    generation, pts, dts, time_base_num, time_base_den) to receive the original
    TQA2 timing metadata alongside each admitted encoded packet. route_epoch is
    this receiver's local fence, while generation is the wire generation. A
    legacy sink with only write(data) keeps the existing byte-only behavior.
    This handoff does not schedule decoding or output.
    """
    def __init__(self, token, sink_factory, on_failure, *, test_only=False,
                 fence_inflight=False, drain_on_eos=False,
                 stage_before_commit=False, ticketed_priming=False):
        if type(test_only) is not bool or type(ticketed_priming) is not bool:
            raise ValueError('receiver mode must be explicit')
        if (test_only is not True and ticketed_priming is not True):
            raise ValueError('receiver requires an explicit test or ticketed mode')
        if test_only and ticketed_priming:
            raise ValueError('test and ticketed receiver modes are mutually exclusive')
        if not isinstance(token, str) or not re.fullmatch('[0-9a-f]{64}', token):
            raise ValueError('invalid token')
        if not callable(sink_factory) or not callable(on_failure):
            raise ValueError('sink factory and failure callback required')
        if type(fence_inflight) is not bool:
            raise ValueError('fence_inflight must be bool')
        if type(drain_on_eos) is not bool:
            raise ValueError('drain_on_eos must be bool')
        if (type(stage_before_commit) is not bool or
                (stage_before_commit and (test_only is not True or not fence_inflight))):
            raise ValueError('pre-commit staging requires the test-only in-flight fence')
        if (ticketed_priming and
                (not fence_inflight or not drain_on_eos or stage_before_commit)):
            raise ValueError('ticketed priming requires fenced records and clean END draining')
        self.fence_inflight = fence_inflight
        self.drain_on_eos = drain_on_eos
        self.stage_before_commit = stage_before_commit
        self.ticketed_priming = ticketed_priming
        self.token, self.factory, self.on_failure = token, sink_factory, on_failure
        self.failure_reason = None
        self.last_received_sequence = None
        self.lock = threading.Lock()
        self.write_lock = threading.Lock()
        self.epoch = 0
        self.state = 'idle'
        self.sock = self.sink = None
        self.cancel = threading.Event()
        self.ready = threading.Event()
        self.done = threading.Event()
        self.done.set()

    def prepare(self, epoch):
        with self.lock:
            if (type(epoch) is not int or epoch <= self.epoch or not self.done.is_set()
                    or self.state not in ('idle', 'stopped', 'failed')):
                raise ProtocolError('stale or active epoch')
            self.epoch, self.state = epoch, 'preparing'
            self.cancel = threading.Event()
            self.ready.clear()

    def wait_ready(self, epoch, timeout):
        self.ready.wait(timeout)
        with self.lock:
            return type(epoch) is int and self.epoch == epoch and self.state == 'ready'

    def commit(self, epoch):
        with self.lock:
            if type(epoch) is not int or epoch != self.epoch or self.state != 'ready':
                raise ProtocolError('epoch not ready')
            self.state = 'committed'

    def output_committed(self, epoch, cancel):
        with self.lock:
            return (self.epoch == epoch and self.cancel is cancel and
                    self.state == 'committed' and not cancel.is_set())

    def cancel_epoch(self, epoch):
        """Fence new writes without socket I/O, sink calls, or worker waits."""
        with self.lock:
            if type(epoch) is not int or epoch != self.epoch:
                return False
            if self.state in ('idle', 'stopped', 'failed'):
                return self.state == 'stopped'
            self.state = 'stopped'
            self.cancel.set()
            self.ready.set()
            return True

    def stop(self, epoch, timeout=5):
        with self.lock:
            if type(epoch) is not int or epoch < 0 or epoch > self.epoch:
                raise ProtocolError('stale epoch')
            if (epoch < self.epoch or self.state == 'idle' or
                    (self.state == 'stopped' and self.done.is_set())):
                return
            self.state = 'stopped'
            self.cancel.set()
            self.ready.set()
            sock = self.sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        deadline = time.monotonic() + timeout
        # The receive worker is the sole owner of final sink.close(). Closing
        # here could race its write/finalizer and double-close the same sink.
        if not self.done.wait(max(0, deadline - time.monotonic())):
            raise RuntimeError('receiver teardown timed out')

    def receive(self, epoch, sock, *, expected_token=None):
        with self.lock:
            if type(epoch) is not int or epoch != self.epoch or self.state != 'preparing' or not self.done.is_set():
                raise ProtocolError('epoch not prepared')
            self.done.clear()
            self.sock = sock
            cancel = self.cancel
            self.failure_reason = None
            self.last_received_sequence = 0
        sink = None
        failed = False
        clean_end = False
        watcher_done = threading.Event()
        try:
            sock.settimeout(0.25)
            if read_exact(sock, 4, cancel) != MAGIC:
                raise ProtocolError('bad magic')
            kind, payload = record(sock, cancel)
            if kind != 1:
                raise ProtocolError('config required')
            stream_config = config(
                payload, self.token if expected_token is None else expected_token,
                require_source_identity=self.ticketed_priming)
            kind, payload = record(sock, cancel)
            if kind != 3 or payload != struct.pack('>Q', 1):
                raise ProtocolError('initial reset required')
            sink = self.factory()
            if self.ticketed_priming:
                try:
                    from .ticketed_timestamped_receiver import TicketedTimestampedReceiverSink
                except ImportError:
                    from ticketed_timestamped_receiver import TicketedTimestampedReceiverSink
                if not isinstance(sink, TicketedTimestampedReceiverSink):
                    raise ProtocolError('ticketed receiver sink unavailable')
                try:
                    sink.validate_source_identity(stream_config)
                except (KeyError, TypeError, ValueError, RuntimeError) as exc:
                    raise ProtocolError('ticketed source identity rejected') from exc
            with self.lock:
                if self.state != 'preparing' or self.epoch != epoch:
                    raise ProtocolError('receiver stopped')
                self.sink = sink
                self.state = 'ready'
                failure_event = getattr(sink, 'failure_event', None)
                if failure_event is not None:
                    if not isinstance(failure_event, threading.Event):
                        raise ProtocolError('invalid sink failure event')
                    threading.Thread(target=self._watch_sink, args=(epoch, sink, sock,
                                     failure_event, watcher_done), daemon=True).start()
                self.ready.set()
            sock.sendall(struct.pack('>BIQ', 5, 8, 1))
            last_pts = last_dts = None
            received_sequence = 0
            while True:
                # Admission is fixed before reading any part of this record.
                # This is only a local read fence: TQA2 cannot identify records
                # already queued in the transport or sender before commit.
                with self.lock:
                    admitted = not self.fence_inflight or self.state == 'committed'
                kind, payload = record(sock, cancel)
                if kind == 4 and not payload:
                    if self.drain_on_eos:
                        clean_end = True
                        return
                    raise ProtocolError('stream ended')
                # Any reset invalidates the route; fresh preparation is required.
                if kind != 2 or len(payload) < 25:
                    raise ProtocolError('reset or invalid record requires teardown')
                generation, pts, dts = struct.unpack('>Qqq', payload[:24])
                if (generation != 1 or pts == UNKNOWN_TS or
                        (last_pts is not None and pts < last_pts) or
                        (dts != UNKNOWN_TS and last_dts is not None and dts < last_dts)):
                    raise ProtocolError('invalid generation or timestamp')
                frame = payload[24:]
                validate_ac3(frame)
                received_sequence += 1
                with self.lock:
                    if self.epoch == epoch:
                        self.last_received_sequence = received_sequence
                last_pts = pts
                if dts != UNKNOWN_TS:
                    last_dts = dts
                with self.write_lock:
                    with self.lock:
                        state = self.state
                    if state == 'stopped' or cancel.is_set():
                        return
                    if self.stage_before_commit and not admitted:
                        stage_packet = getattr(sink, 'stage_packet', None)
                        if not callable(stage_packet):
                            raise ProtocolError('pre-commit staging sink unavailable')
                        stage_packet(
                            frame, route_epoch=epoch, generation=generation,
                            pts=pts, dts=dts,
                            time_base_num=stream_config['time_base_num'],
                            time_base_den=stream_config['time_base_den'])
                    elif self.ticketed_priming:
                        if state not in ('ready', 'committed'):
                            raise ProtocolError('receiver stopped')
                        admit = (getattr(sink, 'write_packet', None) if admitted else
                                 getattr(sink, 'admit_precommit_packet', None))
                        if not callable(admit):
                            raise ProtocolError('ticketed packet admission unavailable')
                        admit(
                            frame, route_epoch=epoch, generation=generation,
                            pts=pts, dts=dts,
                            time_base_num=stream_config['time_base_num'],
                            time_base_den=stream_config['time_base_den'])
                    elif state == 'committed' and admitted:
                        write_packet = getattr(sink, 'write_packet', None)
                        if callable(write_packet):
                            write_packet(
                                frame, route_epoch=epoch, generation=generation,
                                pts=pts, dts=dts,
                                time_base_num=stream_config['time_base_num'],
                                time_base_den=stream_config['time_base_den'])
                        else:
                            sink.write(frame)
                    elif state not in ('ready', 'committed'):
                        raise ProtocolError('receiver stopped')
        except Exception as exc:
            with self.lock:
                failed = self.epoch == epoch and self.state != 'stopped'
                if failed:
                    self.state = 'failed'
                self.ready.set()
            if type(exc) is ProtocolError and str(exc) == 'receiver stopped' and cancel.is_set():
                return
            if failed:
                # Restrict diagnostics to constant labels: never log packet data,
                # credentials, endpoint details, or arbitrary exception text.
                allowed = {'unexpected EOF', 'stream idle timeout', 'stream ended',
                           'invalid generation or timestamp', 'invalid AC-3 syncframe',
                           'unsupported AC-3 frame', 'incomplete AC-3 frame',
                           'AC-3 frame is not 5.1(side)', 'empty AC-3 packet',
                           'reset or invalid record requires teardown'}
                reason = str(exc) if type(exc) is ProtocolError and str(exc) in allowed else (
                    'network error' if isinstance(exc, OSError) else 'other receiver error')
                sink_detail = safe_ticketed_audio_failure_detail(
                    getattr(sink, 'failure_detail', None))
                if sink_detail is not None and (reason == 'other receiver error' or cancel.is_set()):
                    reason = sink_detail
                with self.lock:
                    if self.epoch == epoch:
                        self.failure_reason = reason
                logging.getLogger(__name__).warning('Quest audio receiver failure: %s', reason)
            raise
        finally:
            watcher_done.set()
            try:
                if sink is not None:
                    with self.lock:
                        clean_end = (clean_end and self.epoch == epoch and
                                     self.state in ('ready', 'committed') and not cancel.is_set())
                    if clean_end:
                        drain = getattr(sink, 'drain', None)
                        drain_with_cancel = getattr(sink, 'drain_with_cancel', None)
                        if callable(drain_with_cancel) or callable(drain):
                            try:
                                if callable(drain_with_cancel):
                                    drain_with_cancel(cancel)
                                else:
                                    drain()
                            except Exception:
                                with self.lock:
                                    if self.epoch == epoch and not cancel.is_set():
                                        failed = True
                                        self.state = 'failed'
                                        self.failure_reason = 'other receiver error'
                    try:
                        sink.close()
                    except Exception:
                        # A sink that did not finish closing is a receiver
                        # failure even when transport ended cleanly or the
                        # route had already requested cancellation. Do not let
                        # the receive worker's done event disguise it as a
                        # successful stop, and never expose backend details.
                        with self.lock:
                            if self.epoch == epoch:
                                failed = True
                                self.state = 'failed'
                                self.failure_reason = 'other receiver error'
                        logging.getLogger(__name__).warning(
                            'Quest audio receiver failure: other receiver error')
            finally:
                with self.lock:
                    self.sock = self.sink = None
                    if clean_end and not failed and self.epoch == epoch and not cancel.is_set():
                        self.state = 'stopped'
                    self.done.set()
                if failed:
                    # Never wait for coordinator callbacks while its route lock
                    # may be held by stop(); stale callbacks are epoch-fenced.
                    threading.Thread(target=self.on_failure, args=(epoch,),
                                     daemon=True).start()

    def _watch_sink(self, epoch, sink, sock, failure_event, done):
        while not done.is_set():
            event_failed = failure_event.wait(.05)
            callback_failed = bool(getattr(sink, 'callback_fault', False))
            if not event_failed and not callback_failed:
                continue
            with self.lock:
                if (done.is_set() or self.epoch != epoch or self.sink is not sink or
                        self.state not in ('ready', 'committed')):
                    return
                failure_detail = safe_ticketed_audio_failure_detail(
                    getattr(sink, 'failure_detail', None))
                if failure_detail is not None:
                    self.failure_reason = failure_detail
                self.cancel.set()
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            return


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bind', default='127.0.0.1', help='IP address; non-loopback requires --allow-lan')
    parser.add_argument('--allow-lan', action='store_true', help='explicitly allow plaintext trusted-LAN access')
    parser.add_argument('--port', type=int, default=18776)
    parser.add_argument('--test-only-unscheduled-playback', action='store_true',
                        help='explicitly enable unsynchronized test audio; never use for normal playback')
    args = parser.parse_args()
    if not args.test_only_unscheduled_playback:
        parser.error('no reliable scheduler: --test-only-unscheduled-playback is required')
    address = ipaddress.ip_address(args.bind)
    if not address.is_loopback and not args.allow_lan:
        parser.error('non-loopback bind requires --allow-lan')
    token = os.environ.get('QUEST_AUDIO_TOKEN', '')
    try:
        receiver = Receiver(token, FFplaySink)
    except ValueError as exc:
        parser.error(str(exc))
    if not 1 <= args.port <= 65535:
        parser.error('port must be 1..65535')
    family = socket.AF_INET6 if address.version == 6 else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as listener:
        listener.bind((args.bind, args.port))
        listener.listen(1)
        print('Experimental receiver listening; 5.1 output/device routing is not verified.', flush=True)
        try:
            while True:
                conn, _ = listener.accept()
                with conn:
                    try:
                        receiver.receive(conn)
                    except (ProtocolError, OSError, RuntimeError) as exc:
                        print('Audio stream failed:', exc, flush=True)
        except KeyboardInterrupt:
            receiver.stop()


if __name__ == '__main__':
    main()
