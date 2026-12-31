"""Local-first shared library. HTTP is not encrypted; use a trusted tunnel for LAN."""
import hashlib
import hmac
from dataclasses import asdict
from collections import OrderedDict, deque
import importlib.util
import json
import logging
import math
import mimetypes
import os
from pathlib import Path
import re
import secrets
import stat
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from audio_probe import AudioProbeError, probe_audio_streams
from audio_streams import select_audio_stream
from audio_clock_sync import (
    ClockExchangeError,
    candidate_local_deadline_window_ns,
    estimate_clock_exchange,
    select_roster_clock_estimates_server_time,
)
from audio_timing import MappedPcmPrimingEvidence
from host_audio_clock import audio_host_clock_ns
from scheduled_live_ticket import (
    LiveStartBinding,
    LiveStartClockPolicy,
    LiveStartClockQualification,
    LiveStartPipelinePolicy,
    LiveStartPipelineQualification,
    LiveStartPhase,
    StateLiveStartTicketLedger,
)
from state_audio_worker import PlaybackIntent, SinkStartResult, StateAudioWorker


def audio_factory(path):
    # Load this workspace's existing adapter explicitly, not an unrelated module.
    spec = importlib.util.spec_from_file_location('shared_server_audio_master', Path(__file__).resolve().parent.parent / 'audio_master.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.IndependentAudioReference(path, 'SBS')


class AudioUnavailable(Exception):
    pass


class Library:
    def __init__(self, roots, key, calibration_file=None):
        self.roots = [Path(p).resolve(strict=True) for p in roots]
        if any(not p.is_dir() for p in self.roots):
            raise ValueError('all sources must be directories')
        self.calibration = Path(calibration_file).resolve(strict=True) if calibration_file else None
        if self.calibration and not self.calibration.is_file():
            raise ValueError('calibration must be a file')
        self.key = key
        self.items = {}
        self.lock = threading.RLock()
        self.identity_cache = OrderedDict()
        # Bounded striped locks prevent duplicate hashing without blocking streaming.
        self.identity_locks = [threading.Lock() for _ in range(32)]

    def entry(self, root, path):
        resolved = path.resolve(strict=True)
        if not resolved.is_relative_to(root):
            raise ValueError('outside source')
        identity = os.path.normcase(str(root)) + '\0' + os.path.normcase(str(path.relative_to(root)))
        item_id = hmac.new(self.key, identity.encode('utf-8'), hashlib.sha256).hexdigest()
        with self.lock:
            self.items[item_id] = (root, path)
        return {'id': item_id, 'name': path.name or str(path),
                'type': 'directory' if resolved.is_dir() else 'file'}

    def resolve(self, item_id):
        if not isinstance(item_id, str) or not re.fullmatch(r'[0-9a-f]{64}', item_id):
            raise ValueError('invalid id')
        with self.lock:
            item = self.items.get(item_id)
        if not item:
            raise ValueError('unknown id')
        root, path = item
        resolved = path.resolve(strict=True)
        if not resolved.is_relative_to(root):
            raise ValueError('outside source')
        # A single-file grant must never become a directory grant after replacement.
        if self.calibration is not None and root == self.calibration and not resolved.is_file():
            raise ValueError('calibration is not a file')
        return root, resolved

    def browse(self, item_id=None):
        if item_id is None:
            entries = [self.entry(root, root) for root in self.roots]
            if self.calibration:
                if self.calibration.is_file():
                    entries.append(self.entry(self.calibration, self.calibration))
            return entries
        root, path = self.resolve(item_id)
        if not path.is_dir():
            raise ValueError('not a directory')
        result = []
        for child in sorted(path.iterdir(), key=lambda p: p.name.casefold()):
            try:
                if child.is_dir() or child.is_file():
                    result.append(self.entry(root, child))
            except (OSError, ValueError):
                continue
        return result

    @staticmethod
    def file_signature(info):
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)

    def identity(self, item_id):
        # The lock is independent of the library/session locks and media streaming.
        with self.identity_locks[int(item_id[:8], 16) % len(self.identity_locks)] if re.fullmatch(r'[0-9a-f]{64}', item_id) else self.lock:
            _, path = self.resolve(item_id)
            with path.open('rb') as stream:
                before = os.fstat(stream.fileno())
                if not stat.S_ISREG(before.st_mode):
                    raise ValueError('not a file')
                signature = self.file_signature(before)
                path_signature = self.file_signature(path.stat())
                # On Windows fstat's ctime can differ from stat's ctime. Compare
                # each source against itself; the other fields identify the file.
                if path_signature[:4] != signature[:4]:
                    raise RuntimeError('media_changed')
                with self.lock:
                    cached = self.identity_cache.get(item_id)
                if cached and cached[:2] == (signature, path_signature):
                    digest = cached[2]
                else:
                    hasher = hashlib.sha256()
                    total = 0
                    while True:
                        chunk = stream.read(1024 * 1024)
                        if not chunk:
                            break
                        total += len(chunk)
                        hasher.update(chunk)
                    if total != before.st_size:
                        raise RuntimeError('media_changed')
                    digest = hasher.hexdigest()
                # Both the open handle and current authorized pathname must still
                # refer to the same unchanged file before publishing a digest.
                _, current = self.resolve(item_id)
                if (current != path or self.file_signature(os.fstat(stream.fileno())) != signature
                        or self.file_signature(current.stat()) != path_signature):
                    raise RuntimeError('media_changed')
                with self.lock:
                    self.identity_cache[item_id] = (signature, path_signature, digest)
                    self.identity_cache.move_to_end(item_id)
                    while len(self.identity_cache) > 256:
                        self.identity_cache.popitem(last=False)
                return {'media_id': item_id, 'name': path.name, 'size': before.st_size, 'sha256': digest}


class State:
    def __init__(self, roots, key, enable_audio=False, factory=audio_factory, calibration_file=None, allow_no_code=False, preload_participants=2, audio_owner=None, *, test_audio_route=None, test_only_audio_route=False, _test_only_audio_backend=False, clock_domain_id=None, preload_required=False, calibration_store_path=None, dynamic_roster=False, streaming_audio=None):
        # Injection is deliberately unavailable through create_server and HTTP.
        # The normal PC player must never coexist with this experiment.
        if test_audio_route is not None and (test_only_audio_route is not True or enable_audio or audio_owner not in (None, 'none')):
            raise ValueError('test audio route requires explicit opt-in and PC audio disabled')
        if test_audio_route is None and test_only_audio_route:
            raise ValueError('test audio route adapter required')
        if audio_owner is None:
            audio_owner = 'pc' if enable_audio else 'none'
        if audio_owner not in ('none', 'pc', 'quest'):
            raise ValueError('invalid audio owner')
        if audio_owner == 'quest':
            raise ValueError('Quest audio unavailable: exclusive client route not verified')
        if bool(enable_audio) != (audio_owner == 'pc'):
            raise ValueError('audio owner conflicts with PC audio setting')
        if _test_only_audio_backend is not False and _test_only_audio_backend is not True:
            raise ValueError('invalid test-only audio backend opt-in')
        if enable_audio and _test_only_audio_backend is not True:
            raise ValueError('shared PC audio disabled; custom backends are test-only')
        if _test_only_audio_backend is True and (not enable_audio or factory is audio_factory):
            raise ValueError('test-only audio backend requires enabled audio and an injected fake factory')
        self.audio_owner = audio_owner
        if clock_domain_id is None:
            clock_domain_id = secrets.token_hex(16)
        if not isinstance(clock_domain_id, str) or not re.fullmatch(r'[0-9a-f]{32}', clock_domain_id):
            raise ValueError('invalid server clock domain')
        self.clock_domain_id = clock_domain_id
        if type(preload_participants) is not int or preload_participants not in (1, 2):
            raise ValueError('preload participants must be 1 or 2')
        if type(preload_required) is not bool:
            raise ValueError('preload requirement must be boolean')
        self.preload_participants = preload_participants
        self.dynamic_roster = bool(dynamic_roster)
        self._streaming_audio = streaming_audio
        self.library = Library(roots, key, calibration_file)
        self.lock = threading.RLock()
        self._test_audio_route = test_audio_route
        if test_audio_route is not None and hasattr(test_audio_route, 'set_cleanup_gate'):
            test_audio_route.set_cleanup_gate(self.lock)
        self.tokens = set()
        self._playback_roster_generation = 0
        self._clock_generation = 0
        self._live_start_ticket_ledger = StateLiveStartTicketLedger(
            allow_dynamic_roster=self.dynamic_roster)
        self._live_start_ticket = None
        self._live_start_clock_ns = audio_host_clock_ns
        self._live_start_clock_seconds = time.monotonic
        self._live_start_timer_factory = threading.Timer
        self._live_start_deadline_timer = None
        # Local automation credentials can browse/control but cannot fetch or
        # enroll as playback participants. They are not a LAN security boundary.
        self.control_tokens = set()
        self._token_last_seen = {}
        self._calibration_store_path = Path(calibration_store_path) if calibration_store_path else None
        self.calibration_delay_ms = 0
        self.calibration_updated_at_ms = 0
        self.auto_calib = None
        self._load_calibration_store()
        # Clock samples are diagnostic inputs only; they never release playback.
        # Token ownership prevents one paired participant from overwriting another.
        self.clock_client_ids = {}
        self.clock_pending = {}
        self.clock_samples = {}
        self.clock_sample_server_ids = {}
        self.clock_sample_capacity = 8
        self._accepted_commands = OrderedDict()
        self.allow_no_code = allow_no_code
        self.no_code_grants = 0
        self.code = None
        self.expiry = 0
        self.failures = 0
        self.media_id = None
        self.media_name = None
        self.media_generation = 0
        self.selected_audio_stream = None
        self.selected_audio_track_ordinal = None
        self._selected_audio_profile = None
        self._selected_audio_source = None
        self._audio_probe_slot = threading.Lock()
        self.position = 0.0
        self.playing = False
        self.revision = 0
        self.anchor = time.monotonic()
        self.updated_at = time.time()
        self.audio_enabled = enable_audio
        self.audio = None
        self.audio_error = None
        self.closed = False
        self.readiness_clients = {}
        self.seek_barrier = None
        self.seek_epoch = 0
        self.live_audio_rebootstrap_required = False
        self.paused_seek_revision = None
        self.barrier_timer = None
        self.barrier_error = None
        self.readiness_timer = None
        self._readiness_watchdog_generation = 0
        self.readiness_required = False
        self.preload_required = preload_required
        self.preload_epoch = 0
        self.preload_clients = {}
        self.preload_error = None
        self.preload_timer = None
        self._audio_worker = None
        self._audio_running = False
        self._audio_accepted = False
        self._silent_start_delay = None
        self._silent_prepare_revision = None
        self._silent_helper = None
        self._silent_helper_unresolved = False
        self._scheduled_start = None
        self._scheduled_acks = set()
        self._start_timer = None
        if _test_only_audio_backend:
            self._audio_worker = StateAudioWorker(self.lock, factory, self._publish_audio,
                                                  self._publish_audio_ack)

    def _install_test_audio_worker(self, factory):
        """In-process seam only. No HTTP, CLI, or GUI can enable this worker."""
        with self.lock:
            if self.closed or self.revision or self.audio_enabled or self._test_audio_route or self._audio_worker:
                raise ValueError('audio worker requires a fresh silent state')
            self._audio_worker = StateAudioWorker(self.lock, factory, self._publish_audio,
                                                  self._publish_audio_ack)

    def _sync_streaming_audio(self):
        player = self._streaming_audio
        if player is None:
            return
        try:
            path = None
            if not self.closed and self.media_id is not None:
                _, resolved = self.library.resolve(self.media_id)
                path = str(resolved)
            pos = self.position + (max(0.0, time.monotonic() - self.anchor) if self.playing else 0.0)
            player.sync(
                path=path,
                stream_index=self.selected_audio_stream,
                position=pos,
                playing=self.playing and not self.closed,
                streaming_mode=not self.preload_required,
                anchor_monotonic=self.anchor,
                base_position=self.position,
                delay_ms=self.calibration_delay_ms,
            )
        except Exception:
            pass

    def _queue_audio(self):
        if self._audio_worker:
            self._audio_running = False
            self._audio_accepted = False
            self._audio_worker.submit(PlaybackIntent(self.revision, self.media_generation, self.media_id,
                                                     self.selected_audio_stream, self.position, self.playing))

    def _install_silent_pcm_probe(self, *, start_delay=None):
        """Exercise real FFmpeg and the Windows job from a fresh test State.

        The fixed target decodes to a discard sink; it cannot open speakers.
        No request, CLI flag or GUI control exposes this harness.
        """
        from audio_process import isolated_worker_sink
        from pcm_stream import stream_pcm

        if start_delay is not None and not .05 <= start_delay <= 5:
            raise ValueError('invalid silent start delay')
        self._install_test_audio_worker(lambda: isolated_worker_sink(
            self._resolve_audio_intent, self._report_audio_exit,
            progressed=self._report_audio_progress, _run=stream_pcm))
        self._silent_start_delay = start_delay

    def _cancel_scheduled_start(self, *, retain_helper=False):
        if self._start_timer is not None:
            self._start_timer.cancel()
        self._start_timer = self._scheduled_start = None
        self._scheduled_acks.clear()
        if not retain_helper and self._silent_helper is not None:
            self._silent_helper[0].set()

    def _release_scheduled_start(self, ticket):
        revision, deadline, roster, media, stream, source = ticket
        with self.lock:
            if self.closed or self._scheduled_start is not ticket:
                return
        # Filesystem lookup can block. Recheck the exact reservation after I/O.
        try:
            source_valid = self._silent_source_matches(media, source)
        except RuntimeError:
            # A resolver failure must not strand a primed helper behind a dead timer.
            source_valid = False
        with self.lock:
            if self.closed or self._scheduled_start is not ticket:
                return
            acknowledged = self._scheduled_acks == roster
            helper = self._silent_helper
            valid_helper = helper is None or not helper[0].is_set()
            now = time.monotonic()
            if now < deadline:
                # Timer callbacks may wake early. Preserve this exact reservation
                # and retry at its deadline rather than failing a valid start.
                self._start_timer = threading.Timer(
                    deadline - now, self._release_scheduled_start, args=(ticket,))
                self._start_timer.daemon = True
                self._start_timer.start()
                return
            self._cancel_scheduled_start(retain_helper=True)
            rejected = (not acknowledged or not valid_helper or revision != self.revision or now > deadline + .25
                    or not source_valid or (media, stream, source) != (
                        self.media_id, self.selected_audio_stream, self._selected_audio_source)
                    or roster != self.preload_clients.keys() or not self._preload_ready()
                    or not roster.issubset(self.tokens)
                    or any(self.readiness_clients.get(token, 0) <= now for token in roster))
            if rejected:
                self.barrier_error = 'scheduled_start_invalidated'
                if helper is not None:
                    helper[0].set()
            else:
                # Publish the same frame-aligned offset that the helper will discard.
                if helper is None:
                    self.position += now - deadline
                else:
                    from pcm_preview import RATE
                    helper[1].skip_frames = int((now - deadline) * RATE)
                    helper[1].monotonic_deadline = deadline
                    self.position += helper[1].skip_frames / RATE
                self.playing = True
                self.anchor = now
                self.audio_error = None
            self.revision += 1
            self.updated_at = time.time()
            if not rejected:
                if helper is None:
                    self._queue_audio()
                else:
                    helper[1].set()
            self._sync_readiness_watchdog()

    def _silent_source_matches(self, media, source):
        try:
            _, path = self.library.resolve(media)
            return source == (path, self.library.file_signature(path.stat()))
        except (OSError, ValueError):
            return False

    def selected_audio_source_is_current(self):
        """Check that the explicitly selected track still describes this file.

        Snapshot State under its lock, stat the authorized path outside the
        lock, then verify the selection did not change during the filesystem
        check. This keeps replaced media from reusing stale ffprobe metadata.
        """
        with self.lock:
            media = self.media_id
            source = self._selected_audio_source
            selection = (self.media_generation, self.revision,
                         self.selected_audio_stream,
                         self.selected_audio_track_ordinal,
                         self._selected_audio_profile)
            if (media is None or source is None or
                    type(self.selected_audio_stream) is not int or
                    self.selected_audio_stream < 0):
                return False
        try:
            _, path = self.library.resolve(media)
            current_source = path, self.library.file_signature(path.stat())
        except (OSError, ValueError):
            return False
        if current_source != source:
            return False
        with self.lock:
            return (self.media_id == media and
                    self._selected_audio_source == source and
                    selection == (self.media_generation, self.revision,
                                  self.selected_audio_stream,
                                  self.selected_audio_track_ordinal,
                                  self._selected_audio_profile))

    def _prepare_silent_start(self, revision, media, stream, source, position, roster):
        from audio_process import play_isolated
        from pcm_stream import PCMTeardownError

        with self.lock:
            helper = self._silent_helper
        cancel, release, _ = helper

        def prepared():
            try:
                source_valid = self._silent_source_matches(media, source)
            except RuntimeError:
                source_valid = False
            with self.lock:
                if cancel.is_set() or self.closed or revision != self.revision:
                    return
                now = time.monotonic()
                self.revision += 1
                self.updated_at = time.time()
                if (not source_valid or roster != self.preload_clients.keys() or not self._preload_ready()
                        or any(self.readiness_clients.get(token, 0) <= now for token in roster)):
                    self.barrier_error = 'silent_audio_prepare_failed'
                    cancel.set()
                    return
                ticket = (self.revision, now + self._silent_start_delay, roster, media, stream, source)
                self._scheduled_start = ticket
                self._start_timer = threading.Timer(max(0, ticket[1] - time.monotonic()),
                                                    self._release_scheduled_start, args=(ticket,))
                self._start_timer.daemon = True
                self._start_timer.start()

        def progressed():
            with self.lock:
                if not cancel.is_set() and not self.closed and self.playing and release.is_set():
                    self._audio_running = True

        error = None
        try:
            if self._silent_source_matches(media, source):
                play_isolated(source[0], stream, position, cancel, silent_release=release,
                              on_prepared=prepared, on_progress=progressed)
            else:
                error = 'silent_audio_prepare_failed'
        except PCMTeardownError:
            error = 'audio_teardown_unresolved'
        except Exception:
            error = 'silent_audio_prepare_failed'
        with self.lock:
            self._silent_helper = None
            self._silent_prepare_revision = None
            if error == 'audio_teardown_unresolved':
                self._silent_helper_unresolved = True
            if self.closed or cancel.is_set() or (revision != self.revision and not release.is_set()
                                                   and self._scheduled_start is None):
                return
            self._cancel_scheduled_start()
            if self.playing:
                self.position += max(0, time.monotonic() - self.anchor)
            self.playing = self._audio_running = False
            self.barrier_error = error or (None if release.is_set() else 'silent_audio_prepare_failed')
            self.revision += 1
            self.updated_at = time.time()

    def _publish_audio(self, intent, running, error):
        if self.closed or (intent.revision, intent.media_generation) != (self.revision, self.media_generation):
            return
        self._audio_running = running
        self._audio_accepted = running or self._audio_accepted
        if error or intent.playing:
            self.audio_error = error
        if error and self.playing:
            self.position += max(0, time.monotonic() - self.anchor)
            self.playing = False
            self.revision += 1
            self.updated_at = time.time()

    def _publish_audio_ack(self, intent, accepted):
        if self.closed or (intent.revision, intent.media_generation) != (self.revision, self.media_generation):
            return False
        self._audio_accepted = accepted
        return True

    def _resolve_audio_intent(self, intent):
        """Authorize the immutable worker intent against its selected source."""
        with self.lock:
            if (self.closed or not self._audio_worker or not self._audio_worker.owns(intent)
                    or (intent.revision, intent.media_generation, intent.media_id, intent.stream_index)
                    != (self.revision, self.media_generation, self.media_id, self.selected_audio_stream)
                    or intent.stream_index is None or self._selected_audio_source is None):
                raise AudioUnavailable('audio_selection_unavailable')
            source = self._selected_audio_source
        _, path = self.library.resolve(intent.media_id)
        if source != (path, self.library.file_signature(path.stat())) or intent.cancel.is_set():
            raise AudioUnavailable('stale_audio_source')
        return path

    def _report_audio_progress(self, intent):
        """Accept the first delivered block only for the current playing lease."""
        with self.lock:
            if (self.closed or not self.playing or not self._audio_worker
                    or not self._audio_worker.owns(intent)
                    or (intent.revision, intent.media_generation) != (self.revision, self.media_generation)):
                return False
            self._publish_audio(intent, True, None)
            self._audio_accepted = True
            return True

    def _report_audio_exit(self, intent, error='audio_process_stopped'):
        """Worker/backend notification; reject exits for a superseded lease."""
        if error is not None and error not in (
                'audio_process_stopped', 'audio_unavailable', 'audio_teardown_unresolved'):
            error = 'audio_unavailable'
        with self.lock:
            if (self.closed or not self._audio_worker or not self.playing or not self._audio_worker.owns(intent)
                    or (intent.revision, intent.media_generation) != (self.revision, self.media_generation)):
                return False
            if error is None:
                # Clean decoder EOF is not a backend crash. The recording-only
                # consumer flushes here; a real device must report drained EOF.
                self.position += max(0, time.monotonic() - self.anchor)
                self.playing = self._audio_running = False
                self._audio_accepted = False
                self.audio_error = None
                self.revision += 1
                self.updated_at = time.time()
            else:
                self._publish_audio(intent, False, error)
                self._audio_accepted = False
            self._queue_audio()
            return True

    def _preload_ready(self):
        now = time.monotonic()
        active = list(self.preload_clients.values())
        connected = self.tokens - self.control_tokens
        if self.dynamic_roster:
            min_ok = len(active) >= 1 and set(self.preload_clients) == connected
        else:
            min_ok = len(active) >= self.preload_participants
        return (min_ok and all(token in self.tokens for token in self.preload_clients)
                and all(v['expiry'] > now and v['mode'] == 'ready' for v in active)
                and len({(v['sha256'], v['size']) for v in active}) == 1)

    def _preload_hold(self):
        self._invalidate_test_audio_route()
        self._cancel_barrier()
        if self._silent_helper is not None:
            self._silent_helper[0].set()
        if self._scheduled_start is not None or self._silent_prepare_revision == self.revision:
            self._cancel_scheduled_start()
            self.revision += 1
            self.updated_at = time.time()
        if self.playing:
            self.position += max(0, time.monotonic() - self.anchor)
            self.playing = False
            self.anchor = time.monotonic()
            self.revision += 1
            self.updated_at = time.time()
            self._queue_audio()
        self.preload_error = 'preload_not_ready'

    def _hold_expired_silent_start(self, now):
        if self._silent_start_delay is None or not (self.playing or self._scheduled_start is not None
                                                     or self._silent_prepare_revision == self.revision):
            return
        if not self._preload_ready():
            self._preload_hold()
        elif any(self.readiness_clients.get(token, 0) <= now for token in self.preload_clients):
            self._preload_hold()
            self.barrier_error = 'silent_readiness_lost'

    def _preload_tick(self, epoch):
        with self.lock:
            if self.closed or not self.preload_required or epoch != self.preload_epoch:
                return
            now = time.monotonic()
            expired = [token for token, lease in self.preload_clients.items()
                       if lease['expiry'] <= now]
            # Also evict orphaned participant tokens left behind after a media_id
            # switch clears preload_clients (keeping a 6 s grace period for joins).
            orphaned = [
                token for token in (self.tokens - self.control_tokens)
                if token not in self.preload_clients
                and self.readiness_clients.get(token, 0) <= now
                and (now - self._token_last_seen.get(token, now)) >= 6.0
            ]
            expired_all = list(dict.fromkeys(expired + orphaned))
            if expired_all:
                revision = self.revision
                for token in expired_all:
                    # A preload lease is the participant heartbeat. Keeping its
                    # bearer token after expiry lets a killed/restarted client
                    # leave stale identities in the exact playback roster; a
                    # later join then cannot match the fresh 2-viewer preload.
                    if not self.leave_participant(token):
                        self.preload_clients.pop(token, None)
                        self.readiness_clients.pop(token, None)
                        self.clock_client_ids.pop(token, None)
                        self.clock_pending.pop(token, None)
                        self.clock_samples.pop(token, None)
                        self.clock_sample_server_ids.pop(token, None)
                        self._token_last_seen.pop(token, None)
                self._preload_hold()
                if self.revision == revision:
                    self.revision += 1
                    self.updated_at = time.time()
            elif not self._preload_ready():
                self._preload_hold()
            else:
                self._hold_expired_silent_start(now)
            self.preload_timer = threading.Timer(.5, self._preload_tick, args=(epoch,))
            self.preload_timer.daemon = True
            self.preload_timer.start()

    def preload(self, token, data):
        if not isinstance(data, dict) or data.get('mode') not in ('pending', 'ready'):
            raise ValueError('invalid preload')
        expected = {'mode', 'media_id', 'epoch'}
        if data['mode'] == 'ready':
            expected |= {'sha256', 'size'}
        if (set(data) != expected or type(data['epoch']) is not int
                or not isinstance(data['media_id'], str)):
            raise ValueError('invalid preload')
        with self.lock:
            if (self.closed or token not in self.tokens or not self.preload_required
                    or data['epoch'] != self.preload_epoch or data['media_id'] != self.media_id):
                raise RuntimeError('stale_preload')
        if data['mode'] == 'ready':
            if (not isinstance(data['sha256'], str) or not re.fullmatch(r'[0-9a-f]{64}', data['sha256'])
                    or type(data['size']) is not int or data['size'] < 0):
                raise ValueError('invalid preload')
            identity = self.library.identity(data['media_id'])
            if (identity['size'], identity['sha256']) != (data['size'], data['sha256']):
                raise RuntimeError('stale_preload')
        with self.lock:
            if (self.closed or token not in self.tokens or not self.preload_required
                    or data['epoch'] != self.preload_epoch or data['media_id'] != self.media_id):
                raise RuntimeError('stale_preload')
            # A new participant must not join an already released or in-flight
            # seek without a fresh barrier covering the expanded roster.
            if token not in self.preload_clients:
                self._invalidate_test_audio_route()
                if (self.playing or self.seek_barrier or self._scheduled_start is not None
                        or self._silent_prepare_revision == self.revision):
                    self._preload_hold()
            self._hold_expired_silent_start(time.monotonic())
            self.preload_clients[token] = dict(mode=data['mode'], expiry=time.monotonic() + 6,
                                               sha256=data.get('sha256'), size=data.get('size'))
            if not self._preload_ready():
                self._preload_hold()
            else:
                self.preload_error = None
            return self.snapshot()

    def reset_preload_roster(self, data):
        if (not isinstance(data, dict) or set(data) != {'epoch', 'expected_revision'}
                or type(data['epoch']) is not int or type(data['expected_revision']) is not int):
            raise ValueError('invalid roster reset')
        with self.lock:
            if (self.closed or not self.preload_required or data['epoch'] != self.preload_epoch
                    or data['expected_revision'] != self.revision):
                raise RuntimeError('stale_roster_reset')
            self._preload_hold()
            if self.preload_timer:
                self.preload_timer.cancel()
                self.preload_timer = None
            self._invalidate_test_audio_route()
            self.preload_epoch += 1
            self.preload_clients.clear()
            self.readiness_clients.clear()
            self.revision += 1
            self.updated_at = time.time()
            self._preload_tick(self.preload_epoch)
            return self.snapshot()

    def _cancel_barrier(self, error=None):
        if self.barrier_timer:
            self.barrier_timer.cancel()
            self.barrier_timer = None
        self.seek_barrier = None
        self.barrier_error = error

    def _barrier_tick(self, epoch):
        with self.lock:
            barrier = self.seek_barrier
            if not barrier or barrier['epoch'] != epoch or self.closed:
                return
            now = time.monotonic()
            if now >= barrier['deadline'] or any(
                token not in self.tokens or self.readiness_clients.get(token, 0) <= now for token in barrier['required']
            ):
                self._invalidate_test_audio_route()
                self._cancel_barrier('seek_readiness_timeout')
                self.revision += 1
                self.updated_at = time.time()
                return
            self.barrier_timer = threading.Timer(.5, self._barrier_tick, args=(epoch,))
            self.barrier_timer.daemon = True
            self.barrier_timer.start()

    def _sync_readiness_watchdog(self):
        """Maintain the readiness lease watcher while opted-in playback is active."""
        self._readiness_watchdog_generation += 1
        generation = self._readiness_watchdog_generation
        timer = self.readiness_timer
        self.readiness_timer = None
        if timer is not None:
            timer.cancel()
        if self.closed or not self.readiness_required or not self.playing:
            return
        timer = threading.Timer(.5, self._readiness_tick, args=(generation,))
        timer.daemon = True
        self.readiness_timer = timer
        timer.start()

    def _expire_readiness_session(self, now):
        """Fail closed once an active readiness-required participant lease expires."""
        if self.closed or not self.readiness_required or not self.playing:
            return False
        participants = self.tokens - self.control_tokens
        if participants and all(self.readiness_clients.get(token, 0) > now
                                for token in participants):
            return False
        self._invalidate_test_audio_route()
        self._cancel_barrier('seek_readiness_timeout')
        self.position += max(0, now - self.anchor)
        self.playing = self._audio_running = False
        self.anchor, self.updated_at = now, time.time()
        self.barrier_error = 'seek_readiness_timeout'
        self.revision += 1
        self._queue_audio()
        self._sync_readiness_watchdog()
        return True

    def _readiness_tick(self, generation=None):
        with self.lock:
            if generation is None:
                generation = self._readiness_watchdog_generation
            if generation != self._readiness_watchdog_generation:
                return
            self.readiness_timer = None
            if self.closed or not self.readiness_required or not self.playing:
                return
            now = time.monotonic()
            if self._expire_readiness_session(now):
                return
            self._sync_readiness_watchdog()

    def readiness(self, token, data):
        if isinstance(data, dict) and data.get('capability') == 'silent_start_v1':
            if (set(data) != {'capability', 'revision', 'muted'} or type(data['revision']) is not int
                    or data['muted'] is not True):
                raise ValueError('invalid silent start acknowledgement')
            with self.lock:
                ticket = self._scheduled_start
                now = time.monotonic()
                if (self.closed or ticket is None or data['revision'] != self.revision
                        or data['revision'] != ticket[0] or now >= ticket[1]
                        or token not in self.tokens or token not in ticket[2]):
                    raise RuntimeError('stale_silent_start')
                self._hold_expired_silent_start(now)
                if self._scheduled_start is not ticket:
                    raise RuntimeError('stale_silent_start')
                self._scheduled_acks.add(token)
                return self.snapshot()
        if not isinstance(data, dict) or data.get('capability') != 'seek_landing_v1':
            raise ValueError('invalid readiness')
        with self.lock:
            if self.closed or token not in self.tokens:
                raise RuntimeError('readiness_unavailable')
            now = time.monotonic()
            if self._expire_readiness_session(now):
                raise RuntimeError('readiness_lease_expired')
            barrier = self.seek_barrier
            if barrier and (now >= barrier['deadline'] or any(
                    t not in self.tokens or self.readiness_clients.get(t, 0) <= now for t in barrier['required'])):
                self._invalidate_test_audio_route()
                self._cancel_barrier('seek_readiness_timeout')
                self.revision += 1
                self.updated_at = time.time()
                route = self._test_audio_route
                if route is not None and getattr(route, 'mode', None) == 'live_pcm_51_v1':
                    self.live_audio_rebootstrap_required = True
            barrier = self.seek_barrier
            if set(data) == {'capability'}:
                self._hold_expired_silent_start(now)
                self.readiness_clients[token] = now + 6
                self._sync_readiness_watchdog()
                return self.snapshot()
            if set(data) != {'capability', 'token', 'epoch', 'target_seconds', 'landed_pts_seconds'}:
                raise ValueError('invalid readiness')
            target, landed = data['target_seconds'], data['landed_pts_seconds']
            if (not barrier or token not in barrier['required'] or now >= barrier['deadline']
                    or any(self.readiness_clients.get(t, 0) <= now for t in barrier['required'])
                    or data['token'] != barrier['token'] or type(data['epoch']) is not int
                    or data['epoch'] != barrier['epoch'] or type(target) not in (int, float)
                    or target != barrier['target_seconds'] or type(landed) not in (int, float)
                    or not math.isfinite(landed) or not target <= landed <= target + 2):
                raise RuntimeError('stale_seek_readiness')
            self.readiness_clients[token] = now + 6
            barrier['ready'].add(token)
            self._sync_readiness_watchdog()
            if barrier['ready'] == barrier['required']:
                if self.preload_required and (not self._preload_ready()
                                              or barrier['required'] != set(self.preload_clients)):
                    self._preload_hold()
                    return self.snapshot()
                position = barrier['target_seconds']
                if barrier.get('silent_bootstrap'):
                    route = self._test_audio_route
                    if route is None or not hasattr(route, 'bootstrap_landed'):
                        raise RuntimeError('silent bootstrap unavailable')
                    route.bootstrap_landed(barrier)
                    self._cancel_barrier()
                    # Removing a barrier is an observable session transition. The
                    # client rejects a changed barrier at the same revision.
                    self.revision += 1
                    self.updated_at = time.time()
                    route.bootstrap_revision_advanced()
                    return self.snapshot()
                self._cancel_barrier()
                if self.live_audio_rebootstrap_required:
                    # Landing alone cannot resume playback after a live PCM
                    # route/decoder epoch was revoked by a seek.
                    self.position = position
                    self.playing = False
                    self.anchor, self.updated_at = time.monotonic(), time.time()
                    self.barrier_error = 'live_audio_rebootstrap_required'
                    self.revision += 1
                    self._sync_readiness_watchdog()
                    return self.snapshot()
                if self._silent_start_delay is not None:
                    self.position = position
                    self.revision += 1
                    self.updated_at = time.time()
                    if (self._silent_helper is not None or self._silent_helper_unresolved or self.selected_audio_stream is None
                            or self._selected_audio_source is None):
                        self.barrier_error = 'silent_audio_prepare_unavailable'
                    else:
                        self._silent_prepare_revision = self.revision
                        thread = threading.Thread(target=self._prepare_silent_start, daemon=True,
                                         args=(self.revision, self.media_id, self.selected_audio_stream,
                                               self._selected_audio_source, position,
                                                frozenset(barrier['required'])))
                        self._silent_helper = (threading.Event(), threading.Event(), thread)
                        thread.start()
                    return self.snapshot()
                self.position, self.playing = position, True
                self.anchor, self.updated_at = time.monotonic(), time.time()
                self.audio_error = None
                self.revision += 1
                self._queue_audio()
                self._sync_readiness_watchdog()
                route = self._test_audio_route
                if route is not None and hasattr(route, 'barrier_released'):
                    route.barrier_released()
            return self.snapshot()

    def new_code(self):
        with self.lock:
            self.code = f'{secrets.randbelow(100):02d}'
            self.expiry = time.monotonic() + 2 * 60 * 60
            self.failures = 0
            return self.code

    def _pause_for_readiness_roster_change(self):
        """Fence playback/barriers before an opted-in participant roster changes."""
        if (self.readiness_required and
                (self.playing or self.seek_barrier is not None or self._scheduled_start is not None)):
            self.update({'playing': False})

    def pair(self, code):
        with self.lock:
            if not self.code or time.monotonic() >= self.expiry or self.failures >= 5:
                return None
            if not isinstance(code, str) or not code.isascii() or not secrets.compare_digest(code, self.code):
                self.failures += 1
                return None
            self.code = None
            token = secrets.token_urlsafe(32)
            self._revoke_route_for_participant_change()
            self._pause_for_readiness_roster_change()
            self.tokens.add(token)
            self._token_last_seen[token] = time.monotonic()
            self._playback_roster_generation += 1
            return token

    def join(self):
        with self.lock:
            if not self.allow_no_code or self.closed or self.no_code_grants >= 64:
                return None
            token = secrets.token_urlsafe(32)
            self._revoke_route_for_participant_change()
            self._pause_for_readiness_roster_change()
            self.tokens.add(token)
            self._token_last_seen[token] = time.monotonic()
            self._playback_roster_generation += 1
            self.no_code_grants += 1
            return token

    def leave_participant(self, token):
        """Revoke one playback principal and pause before changing its roster."""
        with self.lock:
            if (self.closed or not isinstance(token, str) or token not in self.tokens
                    or token in self.control_tokens):
                return False
            self._revoke_route_for_participant_change()
            if self.playing or self.seek_barrier or self._scheduled_start is not None:
                self.update({'playing': False})
            self.tokens.remove(token)
            self._token_last_seen.pop(token, None)
            self._playback_roster_generation += 1
            self.readiness_clients.pop(token, None)
            self.preload_clients.pop(token, None)
            self.clock_client_ids.pop(token, None)
            self.clock_pending.pop(token, None)
            self.clock_samples.pop(token, None)
            self.clock_sample_server_ids.pop(token, None)
            return True

    def issue_clock_exchange(self, token, client_clock_id, client_send_ns,
                             server_clock_id):
        """Issue one receipt-verifiable sample and bind its client clock epoch."""
        with self.lock:
            ticket = self._live_start_ticket
            if (ticket is not None and self._live_start_ticket_ledger.phase(ticket) in
                    (LiveStartPhase.SCHEDULED, LiveStartPhase.RELEASED,
                     LiveStartPhase.CONSUMED)):
                return None
            if self.closed or token not in self.tokens or token in self.control_tokens:
                return None
            server_receive_ns = self._live_start_clock_ns()
            previous_clock_id = self.clock_client_ids.get(token)
            if previous_clock_id != client_clock_id:
                # A process/clock-origin change invalidates that token's old epoch.
                self.clock_pending.pop(token, None)
                self.clock_samples.pop(token, None)
                self.clock_sample_server_ids.pop(token, None)
                self.clock_client_ids[token] = client_clock_id
                self._clock_generation += 1
            if self.clock_sample_server_ids.get(token) != server_clock_id:
                # Never combine samples from different server monotonic epochs.
                self.clock_pending.pop(token, None)
                self.clock_samples.pop(token, None)
                self.clock_sample_server_ids[token] = server_clock_id
                self._clock_generation += 1
            server_send_ns = self._live_start_clock_ns()
            pending = {
                'client_clock_id': client_clock_id,
                'client_send_ns': client_send_ns,
                'server_clock_id': server_clock_id,
                'server_receive_ns': server_receive_ns,
                'server_send_ns': server_send_ns,
            }
            self.clock_pending[token] = pending
            return dict(pending)

    def retain_clock_receipt(self, token, receipt):
        """Retain t4 only when it acknowledges this token's latest issued t1/t2/t3."""
        with self.lock:
            pending = self.clock_pending.get(token)
            route = self._test_audio_route
            if (self.closed or token not in self.tokens or token in self.control_tokens
                    or (self._live_start_ticket is not None and
                        self._live_start_ticket_ledger.phase(self._live_start_ticket) in
                        (LiveStartPhase.SCHEDULED, LiveStartPhase.RELEASED,
                         LiveStartPhase.CONSUMED))
                    or (route is not None and getattr(route, 'mode', None) == 'live_pcm_51_v1'
                        and getattr(route, 'phase', None) == 'playing')
                    or pending is None
                    or self.clock_client_ids.get(token) != receipt['client_clock_id']
                    or any(receipt[key] != pending[key] for key in pending)):
                return False
            if receipt['client_receive_ns'] < receipt['client_send_ns']:
                return False
            sample = {
                'client_send_ns': pending['client_send_ns'],
                'server_receive_ns': pending['server_receive_ns'],
                'server_send_ns': pending['server_send_ns'],
                'client_receive_ns': receipt['client_receive_ns'],
                'server_clock_id': pending['server_clock_id'],
            }
            samples = self.clock_samples.get(token)
            if samples is None:
                samples = deque(maxlen=self.clock_sample_capacity)
                self.clock_samples[token] = samples
            samples.append(sample)
            self.clock_sample_server_ids[token] = pending['server_clock_id']
            self.clock_pending.pop(token, None)
            self._clock_generation += 1
            return True

    def clear_clock_measurements(self):
        """Discard diagnostic clock history at a playback-output transition."""
        with self.lock:
            ticket = self._live_start_ticket
            if (ticket is not None and self._live_start_ticket_ledger.phase(ticket) in
                    (LiveStartPhase.SCHEDULED, LiveStartPhase.RELEASED)):
                self._revoke_live_start_ticket('state_changed')
            self.clock_pending.clear()
            self.clock_samples.clear()
            self.clock_sample_server_ids.clear()
            self._clock_generation += 1

    def clock_roster_snapshot(self, server_clock_id):
        """Return raw participant samples only for an exact two-player roster."""
        with self.lock:
            participants = self.tokens - self.control_tokens
            route = self._test_audio_route
            ticket = self._live_start_ticket
            roster_ok = (len(participants) >= 1 if self.dynamic_roster else len(participants) == 2)
            if (self.closed or not roster_ok or
                    (ticket is not None and self._live_start_ticket_ledger.phase(ticket) in
                     (LiveStartPhase.SCHEDULED, LiveStartPhase.RELEASED,
                      LiveStartPhase.CONSUMED)) or
                    (route is not None and getattr(route, 'mode', None) == 'live_pcm_51_v1'
                     and getattr(route, 'phase', None) == 'playing')):
                return None
            result = []
            by_clock_id = {}
            for token in participants:
                client_clock_id = self.clock_client_ids.get(token)
                if client_clock_id is None:
                    return None
                retained = list(self.clock_samples.get(token, ()))
                if (self.clock_sample_server_ids.get(token) not in (None, server_clock_id)
                        or any(sample['server_clock_id'] != server_clock_id for sample in retained)):
                    return None
                by_clock_id[client_clock_id] = {
                    'client_clock_id': client_clock_id,
                    'samples': [{key: sample[key] for key in (
                        'client_send_ns', 'server_receive_ns', 'server_send_ns',
                        'client_receive_ns')} for sample in retained],
                }
            if len(by_clock_id) != len(participants):
                return None
            result = [by_clock_id[clock_id] for clock_id in sorted(by_clock_id)]
            return {'server_clock_id': server_clock_id, 'participants': result}

    def _auto_calibration_snapshot(self, token):
        job = self.auto_calib
        if job is None:
            return None
        active_token = job['queue'][job['index']] if job['index'] < len(job['queue']) else None
        return {
            'run_id': job['run_id'],
            'active': job['phase'] == 'running',
            'phase': job['phase'],
            'index': job['index'],
            'total': len(job['queue']),
            'target_self': (token is not None and token == active_token and job['phase'] == 'running'),
            'results': list(job['results']),
            'return_media_id': job.get('return_media_id'),
            'return_preload': job.get('return_preload'),
        }

    def start_auto_calibration(self, token, body):
        with self.lock:
            if self.closed:
                raise AudioUnavailable('server_stopped')
            if token not in self.tokens or token in self.control_tokens:
                raise RuntimeError('participant_only')
            now = time.monotonic()
            enrolled = [
                t for t in (self.tokens - self.control_tokens)
                if (now - self._token_last_seen.get(t, now)) < 6.0
            ]
            if token not in enrolled:
                enrolled.insert(0, token)
            queue = [token] + sorted(t for t in enrolled if t != token)
            return_media_id = body.get('return_media_id') if isinstance(body, dict) else None
            if return_media_id is not None and not isinstance(return_media_id, str):
                return_media_id = None
            return_preload = body.get('return_preload') if isinstance(body, dict) else None
            if not isinstance(return_preload, bool):
                return_preload = bool(self.preload_required)
            run_id = secrets.token_hex(8)
            self.auto_calib = {
                'run_id': run_id,
                'phase': 'running',
                'queue': queue,
                'index': 0,
                'results': [],
                'return_media_id': return_media_id,
                'return_preload': return_preload,
                'started_at': time.time(),
            }
            self.revision += 1
            self.updated_at = time.time()
            return self._auto_calibration_snapshot(token)

    def report_auto_calibration(self, token, body):
        if not isinstance(body, dict):
            raise ValueError('invalid auto calibration report')
        with self.lock:
            job = self.auto_calib
            if job is None or job['phase'] != 'running':
                return self._auto_calibration_snapshot(token)
            if body.get('run_id') != job['run_id']:
                return self._auto_calibration_snapshot(token)
            active_token = job['queue'][job['index']] if job['index'] < len(job['queue']) else None
            if token != active_token:
                raise RuntimeError('not_active_calibration_target')
            entry = {
                'headset': f"H{job['index'] + 1}",
                'ok': bool(body.get('ok', False)),
                'delay_ms': int(body['delay_ms']) if type(body.get('delay_ms')) is int else None,
                'delta_ms': float(body['delta_ms']) if type(body.get('delta_ms')) in (int, float) else None,
                'pulses': int(body['pulses']) if type(body.get('pulses')) is int else 0,
                'spread_ms': float(body['spread_ms']) if type(body.get('spread_ms')) in (int, float) else None,
                'error': str(body['error'])[:160] if body.get('error') else None,
            }
            job['results'].append(entry)
            # Pause & revoke active Denon route so the next headset cleanly restarts chirps from 0.0 s.
            if self._test_audio_route is not None and getattr(self._test_audio_route, 'binding', None) is not None:
                self._invalidate_test_audio_route()
            self.playing = False
            self.position = 0.0
            self._cancel_barrier()
            self._cancel_scheduled_start()
            next_idx = job['index'] + 1
            while next_idx < len(job['queue']) and job['queue'][next_idx] not in self.tokens:
                next_idx += 1
            job['index'] = next_idx
            if next_idx >= len(job['queue']):
                job['phase'] = 'completed'
            self.revision += 1
            self.updated_at = time.time()
            return self._auto_calibration_snapshot(token)

    def cancel_auto_calibration(self, token):
        with self.lock:
            if self.auto_calib is not None:
                self.auto_calib['phase'] = 'cancelled'
                self.revision += 1
                self.updated_at = time.time()
            return self._auto_calibration_snapshot(token)

    def _load_calibration_store(self):
        path = self._calibration_store_path
        if path is None or not path.is_file():
            return
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
            if (isinstance(data, dict) and type(data.get('audio_delay_ms')) is int
                    and -500 <= data['audio_delay_ms'] <= 500
                    and type(data.get('updated_at_ms')) is int
                    and data['updated_at_ms'] >= 0):
                self.calibration_delay_ms = data['audio_delay_ms']
                self.calibration_updated_at_ms = data['updated_at_ms']
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
            pass

    def _save_calibration_store(self):
        path = self._calibration_store_path
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix('.tmp')
            tmp.write_text(json.dumps({
                'audio_delay_ms': self.calibration_delay_ms,
                'updated_at_ms': self.calibration_updated_at_ms,
            }, indent=2) + '\n', encoding='utf-8')
            tmp.replace(path)
        except OSError:
            pass

    def get_calibration(self):
        with self.lock:
            return {
                'audio_delay_ms': self.calibration_delay_ms,
                'updated_at_ms': self.calibration_updated_at_ms,
            }

    def set_calibration(self, delay_ms, updated_at_ms):
        if type(delay_ms) is not int or not -500 <= delay_ms <= 500:
            raise ValueError('audio_delay_ms must be an integer between -500 and 500')
        if type(updated_at_ms) is not int or updated_at_ms < 0:
            raise ValueError('updated_at_ms must be a non-negative integer')
        with self.lock:
            if updated_at_ms > self.calibration_updated_at_ms:
                self.calibration_delay_ms = delay_ms
                self.calibration_updated_at_ms = updated_at_ms
                self._save_calibration_store()
                return {
                    'audio_delay_ms': self.calibration_delay_ms,
                    'updated_at_ms': self.calibration_updated_at_ms,
                    'updated': True,
                }
            return {
                'audio_delay_ms': self.calibration_delay_ms,
                'updated_at_ms': self.calibration_updated_at_ms,
                'updated': False,
            }

    def authorized(self, token):
        with self.lock:
            ok = token.isascii() and any(secrets.compare_digest(token, t) for t in self.tokens)
            if ok:
                self._token_last_seen[token] = time.monotonic()
            return ok

    def join_local_control(self):
        with self.lock:
            if self.closed or len(self.control_tokens) >= 16:
                return None
            token = secrets.token_urlsafe(32)
            self.tokens.add(token)
            self.control_tokens.add(token)
            return token

    def release_local_control(self, token):
        with self.lock:
            if token not in self.control_tokens:
                return False
            self.control_tokens.remove(token)
            self.tokens.discard(token)
            return True

    def snapshot(self):
        with self.lock:
            now = time.monotonic()
            deadline = self._scheduled_start[1] if self._scheduled_start else None
            position = self.position + (max(0, now - self.anchor) if self.playing else 0)
            audio_status = {}
            if self._audio_worker:
                audio_status = dict(reference_clock_valid=False, audio_process_running=self._audio_running,
                                    audio_command_accepted=self._audio_accepted,
                                    audio_error=self.audio_error)
            result = dict(media_id=self.media_id, media_name=self.media_name, media_generation=self.media_generation,
                          selected_audio_stream=self.selected_audio_stream,
                          selected_audio_track_ordinal=self.selected_audio_track_ordinal,
                          selected_audio_profile=self._selected_audio_profile,
                          position=position, playing=self.playing,
                          paused_seek_revision=(self.paused_seek_revision if not self.closed and not self.playing
                                                and self.seek_barrier is None else None),
                          **({'silent_pcm_probe': True, 'server_monotonic_seconds': now,
                              'silent_start_preparing': not self.closed and self._silent_prepare_revision == self.revision,
                              'scheduled_start_monotonic_seconds': deadline}
                             if self._silent_start_delay is not None else {}),
                          scheduled_start_in=max(0, deadline - now) if deadline is not None else None,
                          revision=self.revision, updated_at=self.updated_at,
                          server_time=time.time(), rate=1.0, audio_enabled=self.audio_enabled, audio_owner=self.audio_owner,
                          seek_barrier=({k: self.seek_barrier[k] for k in ('epoch', 'token', 'target_seconds')}
                                        if self.seek_barrier else None),
                          seek_barrier_error=self.barrier_error,
                          live_audio_rebootstrap_required=self.live_audio_rebootstrap_required,
                          readiness_required=self.readiness_required,
                          preload_required=self.preload_required, preload_epoch=self.preload_epoch,
                          preload_participants_required=(max(1, len(self.tokens - self.control_tokens))
                                                         if self.dynamic_roster else self.preload_participants),
                          preload_participants_enrolled=len(self.preload_clients),
                          preload_ready=self.preload_required and self._preload_ready(), preload_error=self.preload_error,
                          audio_delay_ms=self.calibration_delay_ms,
                          audio_delay_updated_at_ms=self.calibration_updated_at_ms,
                          **audio_status)
            route = self._test_audio_route
            lifecycle = (getattr(route, 'teardown_status', None)
                         if route is not None else None)
            if callable(lifecycle):
                result['quest_audio_lifecycle'] = lifecycle()
            elif route is not None and callable(getattr(route, 'snapshot', None)):
                snapshot = route.snapshot()
                result['quest_audio_lifecycle'] = {
                    key: snapshot[key] for key in ('phase', 'teardown_pending', 'poisoned')}
            return result

    def _invalidate_test_audio_route(self, epoch=None):
        self._revoke_live_start_ticket('state_changed')
        if self._test_audio_route is not None:
            return self._test_audio_route.invalidate(epoch)
        return False

    def _live_start_binding_locked(self):
        """Return the exact current live route/state identity or fail closed.

        This internal host seam does not publish a ticket over HTTP, schedule a
        callback, or authorize output at the route boundary.
        """
        route = self._test_audio_route
        route_binding = getattr(route, 'binding', None) if route is not None else None
        participants = frozenset(self.tokens - self.control_tokens)
        ticket = self._live_start_ticket
        ticket_phase = (self._live_start_ticket_ledger.phase(ticket)
                        if ticket is not None else None)
        consumed = ticket_phase is LiveStartPhase.CONSUMED
        if (self.closed or route is None or
                getattr(route, 'mode', None) != 'live_pcm_51_v1' or
                getattr(route, 'phase', None) != ('playing' if consumed else 'await_attach') or
                not isinstance(route_binding, tuple) or len(route_binding) != 5 or
                self.playing is not consumed or self.seek_barrier is not None or
                self.media_id is None or self.selected_audio_stream is None or
                type(self.selected_audio_stream) is not int or self.selected_audio_stream < 0 or
                (len(participants) < 1 if self.dynamic_roster else len(participants) != 2) or
                getattr(route, '_participants', None) != participants):
            raise RuntimeError('live start ticket prerequisites unavailable')
        route_epoch, _principal, route_session, route_media_id, route_revision = route_binding
        if (type(route_epoch) is not int or route_epoch <= 0 or
                not isinstance(route_session, str) or not route_session or
                (route_media_id, route_revision) != (self.media_id, self.revision) or
                self.revision <= 0):
            raise RuntimeError('live route binding is stale')
        return LiveStartBinding(
            clock_domain_id=self.clock_domain_id,
            route_epoch=route_epoch,
            route_session=route_session,
            state_revision=self.revision,
            media_id=self.media_id,
            media_generation=self.media_generation,
            stream_index=self.selected_audio_stream,
            roster_generation=self._playback_roster_generation,
            participants=participants,
        )

    def _reserve_live_start_ticket(self):
        """Reserve one exact two-viewer start identity for host lifecycle work."""
        with self.lock:
            binding = self._live_start_binding_locked()
            self._live_start_ticket = self._live_start_ticket_ledger.reserve(binding)
            return self._live_start_ticket

    def _qualify_live_start_clocks(self, ticket, deadline_ns, policy):
        """Select fresh server-domain evidence for both ticket participants.

        All limits come from the explicit policy argument. This helper does not
        choose product timing limits or authorize route/output admission.
        """
        if not isinstance(policy, LiveStartClockPolicy):
            return None
        with self.lock:
            if (self._live_start_ticket is not ticket or
                    self._live_start_ticket_ledger.phase(ticket) is not LiveStartPhase.PREPARING):
                return None
            try:
                binding = self._live_start_binding_locked()
                now_ns = self._live_start_clock_ns()
            except Exception:
                return None
            if (binding != ticket.binding or
                    type(deadline_ns) is not int or type(now_ns) is not int or now_ns < 0 or
                    deadline_ns - now_ns < policy.minimum_lead_ns):
                _logger = logging.getLogger(__name__)
                _logger.info(
                    'live_start_clock_reject reason=lead_or_binding binding_ok=%s lead_ns=%s min_lead_ns=%s',
                    binding == ticket.binding,
                    (deadline_ns - now_ns) if (type(deadline_ns) is int and type(now_ns) is int) else None,
                    policy.minimum_lead_ns)
                return None

            client_clock_ids = {}
            estimates = []
            sample_counts = []
            try:
                for participant in ticket.binding.participants:
                    client_clock_id = self.clock_client_ids.get(participant)
                    if (not isinstance(client_clock_id, str) or
                            not re.fullmatch(r'[0-9a-f]{32}', client_clock_id)):
                        logging.getLogger(__name__).info(
                            'live_start_clock_reject reason=missing_client_clock_id')
                        return None
                    client_clock_ids[participant] = client_clock_id
                    if self.clock_sample_server_ids.get(participant) not in (
                            None, ticket.binding.clock_domain_id):
                        logging.getLogger(__name__).info(
                            'live_start_clock_reject reason=server_clock_domain_mismatch')
                        return None
                    p_samples = tuple(self.clock_samples.get(participant, ()))
                    sample_counts.append(len(p_samples))
                    for sample in p_samples:
                        if sample.get('server_clock_id') != ticket.binding.clock_domain_id:
                            logging.getLogger(__name__).info(
                                'live_start_clock_reject reason=sample_domain_mismatch')
                            return None
                        estimates.append(estimate_clock_exchange(
                            sample['client_send_ns'], sample['server_receive_ns'],
                            sample['server_send_ns'], sample['client_receive_ns'],
                            client_clock_id=client_clock_id,
                            server_clock_id=sample['server_clock_id']))
                expected_roster_size = len(ticket.binding.participants) if self.dynamic_roster else 2
                if (len(client_clock_ids) != expected_roster_size or
                        len(set(client_clock_ids.values())) != expected_roster_size):
                    logging.getLogger(__name__).info(
                        'live_start_clock_reject reason=clock_id_count count=%d unique=%d',
                        len(client_clock_ids), len(set(client_clock_ids.values())))
                    return None
                selected = select_roster_clock_estimates_server_time(
                    estimates,
                    client_clock_ids=tuple(client_clock_ids.values()),
                    server_clock_id=ticket.binding.clock_domain_id,
                    # Keep both selected exchanges fresh through the actual release,
                    # then validate again against the present server clock below.
                    now_server_ns=deadline_ns,
                    max_age_ns=policy.max_sample_age_ns,
                    max_uncertainty_twice_ns=policy.max_uncertainty_twice_ns,
                    max_offset_deviation_twice_ns=policy.max_offset_deviation_twice_ns,
                    allow_single=self.dynamic_roster)
                if selected is None:
                    stats = []
                    for cid in client_clock_ids.values():
                        c_ests = [e for e in estimates if e.client_clock_id == cid]
                        if not c_ests:
                            stats.append({'count': 0})
                        else:
                            latest = max(c_ests, key=lambda e: e.server_sample_ns or 0)
                            sample_ns = latest.server_sample_ns
                            age_now_ms = round((now_ns - sample_ns) / 1e6, 2) if sample_ns is not None else None
                            age_dl_ms = round((deadline_ns - sample_ns) / 1e6, 2) if sample_ns is not None else None
                            min_unc_ms = round(min(e.uncertainty_twice_ns for e in c_ests) / 1e6, 2)
                            max_unc_ms = round(max(e.uncertainty_twice_ns for e in c_ests) / 1e6, 2)
                            stats.append({
                                'count': len(c_ests),
                                'latest_age_now_ms': age_now_ms,
                                'latest_age_dl_ms': age_dl_ms,
                                'min_unc2_ms': min_unc_ms,
                                'max_unc2_ms': max_unc_ms,
                            })
                    logging.getLogger(__name__).info(
                        'live_start_clock_reject reason=selection_none lead_ms=%.1f max_age_ms=%.1f max_unc2_ms=%.1f stats=%r',
                        (deadline_ns - now_ns) / 1e6,
                        policy.max_sample_age_ns / 1e6,
                        policy.max_uncertainty_twice_ns / 1e6,
                        stats)
                    return None
                participant_by_clock_id = {
                    clock_id: participant
                    for participant, clock_id in client_clock_ids.items()}
                windows = []
                selected_samples = []
                for clock_id, estimate in selected.items():
                    window = candidate_local_deadline_window_ns(
                        estimate,
                        client_clock_id=clock_id,
                        server_clock_id=ticket.binding.clock_domain_id,
                        server_deadline_ns=deadline_ns,
                        now_server_ns=now_ns,
                        max_sample_age_ns=policy.max_sample_age_ns,
                        max_total_uncertainty_twice_ns=policy.max_total_uncertainty_twice_ns,
                        max_relative_drift_ppb=policy.max_relative_drift_ppb)
                    if window is None:
                        sample_ns = estimate.server_sample_ns
                        logging.getLogger(__name__).info(
                            'live_start_clock_reject reason=window_none unc2_ms=%.2f age_dl_ms=%s',
                            estimate.uncertainty_twice_ns / 1e6,
                            round((deadline_ns - sample_ns) / 1e6, 2) if sample_ns is not None else None)
                        return None
                    participant = participant_by_clock_id[clock_id]
                    windows.append((participant, window[0], window[1]))
                    selected_samples.append((
                        participant, clock_id, estimate.server_sample_ns,
                        estimate.server_minus_client_offset_twice_ns,
                        estimate.uncertainty_twice_ns))
                qualification = LiveStartClockQualification(
                    binding=ticket.binding,
                    policy=policy,
                    server_clock_id=ticket.binding.clock_domain_id,
                    deadline_ns=deadline_ns,
                    clock_generation=self._clock_generation,
                    deadline_windows_ns=tuple(sorted(windows)),
                    selected_samples=tuple(sorted(selected_samples)))
            except (ClockExchangeError, KeyError, TypeError, ValueError) as exc:
                widths = [round((hi - lo) / 1e6, 2) for _, lo, hi in windows]
                logging.getLogger(__name__).info(
                    'live_start_clock_reject reason=qualification_exception type=%s detail=%s widths_ms=%r',
                    type(exc).__name__, str(exc), widths)
                return None
            return qualification

    def _qualify_live_start_pipeline(self, ticket, clock_qualification,
                                     evidence, policy):
        """Bind a queued contiguous PCM snapshot to this ticket's exact deadline."""
        if (not isinstance(policy, LiveStartPipelinePolicy) or
                not isinstance(evidence, MappedPcmPrimingEvidence) or
                not isinstance(clock_qualification, LiveStartClockQualification)):
            return None
        with self.lock:
            if (self._live_start_ticket is not ticket or
                    self._live_start_ticket_ledger.phase(ticket) is not LiveStartPhase.PREPARING or
                    clock_qualification.binding != ticket.binding or
                    clock_qualification.server_clock_id != self.clock_domain_id or
                    clock_qualification.clock_generation != self._clock_generation or
                    evidence.pipeline_binding != ticket.binding or
                    evidence.decoder_identity.route_epoch != ticket.binding.route_epoch or
                    evidence.start_ns != clock_qualification.deadline_ns or
                    evidence.queued_samples < policy.minimum_queued_samples):
                return None
            try:
                binding = self._live_start_binding_locked()
                now_ns = self._live_start_clock_ns()
            except Exception:
                return None
            if (binding != ticket.binding or type(now_ns) is not int or now_ns < 0 or
                    now_ns < evidence.observed_ns or
                    now_ns - evidence.observed_ns > policy.maximum_evidence_age_ns or
                    now_ns >= clock_qualification.deadline_ns):
                return None
            try:
                return LiveStartPipelineQualification(
                    binding=ticket.binding,
                    policy=policy,
                    deadline_ns=clock_qualification.deadline_ns,
                    evidence=evidence,
                )
            except ValueError:
                return None

    def _acknowledge_live_start_ticket(self, ticket, kind, participant):
        with self.lock:
            if self._live_start_ticket is not ticket:
                return False
            try:
                binding = self._live_start_binding_locked()
            except RuntimeError:
                self._live_start_ticket_ledger.revoke(ticket, 'stale_binding')
                self._cancel_live_start_deadline_locked()
                return False
            if binding != ticket.binding:
                self._live_start_ticket_ledger.revoke(ticket, 'stale_binding')
                self._cancel_live_start_deadline_locked()
                return False
            return self._live_start_ticket_ledger.acknowledge(ticket, kind, participant)

    def _arm_live_start_deadline_locked(self, ticket):
        deadline = self._live_start_ticket_ledger.release_deadline(ticket)
        now_ns = self._live_start_clock_ns()
        if (type(deadline) is not int or type(now_ns) is not int or now_ns < 0):
            raise RuntimeError('live start clock unavailable')
        delay = max(0, deadline - now_ns) / 1_000_000_000
        timer = self._live_start_timer_factory(
            delay, self._live_start_deadline_fired, args=(ticket,))
        timer.daemon = True
        self._live_start_deadline_timer = timer
        timer.start()

    def _cancel_live_start_deadline_locked(self):
        timer, self._live_start_deadline_timer = self._live_start_deadline_timer, None
        if timer is not None:
            try:
                timer.cancel()
            except Exception:
                pass

    def _live_start_deadline_fired(self, ticket):
        """Revalidate and release one ticket; this callback performs no I/O."""
        with self.lock:
            if (self._live_start_ticket is not ticket or
                    self._live_start_ticket_ledger.phase(ticket) is not LiveStartPhase.SCHEDULED):
                return
            self._live_start_deadline_timer = None
            try:
                now_ns = self._live_start_clock_ns()
            except Exception:
                self._live_start_ticket_ledger.revoke(ticket, 'route_failed')
                return
            if type(now_ns) is not int or now_ns < 0:
                self._live_start_ticket_ledger.revoke(ticket, 'route_failed')
                return
            released = self._release_live_start_ticket(ticket, now_ns)
            if (not released and
                    self._live_start_ticket_ledger.phase(ticket) is LiveStartPhase.SCHEDULED):
                try:
                    self._arm_live_start_deadline_locked(ticket)
                except Exception:
                    self._live_start_ticket_ledger.revoke(ticket, 'route_failed')
                    self._cancel_live_start_deadline_locked()
            route = self._test_audio_route
            complete = getattr(route, 'complete_scheduled_start', None)
            coordinated = self._live_start_ticket_ledger.arming_deadline(ticket) is not None
        # The route consumes and commits its primed receiver before presentation.
        # No headset HTTP round trip is needed on this deadline callback.
        if released and coordinated and callable(complete):
            complete(ticket)

    def _schedule_live_start_ticket(self, ticket, clock_qualification,
                                    pipeline_qualification, *, arming_deadline_ns=None):
        with self.lock:
            if self._live_start_ticket is not ticket:
                return False
            try:
                binding = self._live_start_binding_locked()
            except RuntimeError:
                self._live_start_ticket_ledger.revoke(ticket, 'stale_binding')
                self._cancel_live_start_deadline_locked()
                return False
            if binding != ticket.binding:
                self._live_start_ticket_ledger.revoke(ticket, 'stale_binding')
                self._cancel_live_start_deadline_locked()
                return False
            if (not isinstance(clock_qualification, LiveStartClockQualification) or
                    clock_qualification.binding != ticket.binding or
                    clock_qualification.server_clock_id != self.clock_domain_id or
                    clock_qualification.clock_generation != self._clock_generation or
                    not isinstance(pipeline_qualification, LiveStartPipelineQualification) or
                    pipeline_qualification.binding != ticket.binding or
                    pipeline_qualification.deadline_ns != clock_qualification.deadline_ns or
                    any(self.clock_client_ids.get(participant) != sample[1]
                        for sample in clock_qualification.selected_samples
                        for participant in (sample[0],))):
                return False
            try:
                now_ns = self._live_start_clock_ns()
            except Exception:
                self._live_start_ticket_ledger.revoke(ticket, 'route_failed')
                return False
            if type(now_ns) is not int or now_ns < 0:
                self._live_start_ticket_ledger.revoke(ticket, 'route_failed')
                return False
            if not self._live_start_ticket_ledger.schedule(
                ticket, clock_qualification, pipeline_qualification, now_ns,
                arming_deadline_ns=arming_deadline_ns):
                return False
            try:
                self._arm_live_start_deadline_locked(ticket)
            except Exception:
                self._live_start_ticket_ledger.revoke(ticket, 'route_failed')
                self._cancel_live_start_deadline_locked()
                return False
            return True

    def _acknowledge_live_start_plan(self, ticket, participant, client_clock_id,
                                     arming_deadline_ns, presentation_ns):
        with self.lock:
            if self._live_start_ticket is not ticket:
                return False
            ledger = self._live_start_ticket_ledger
            qualification = ledger.clock_qualification(ticket)
            try:
                binding = self._live_start_binding_locked()
                now_ns = self._live_start_clock_ns()
            except Exception:
                return False
            if (qualification is None or binding != ledger.admission_binding(ticket) or
                    qualification.clock_generation != self._clock_generation or
                    self.clock_client_ids.get(participant) != client_clock_id or
                    not any(p == participant and clock_id == client_clock_id
                            for p, clock_id, *_ in qualification.selected_samples)):
                return False
            return ledger.acknowledge_start(
                ticket, participant, now_ns, arming_deadline_ns=arming_deadline_ns,
                presentation_ns=presentation_ns)

    def _release_live_start_ticket(self, ticket, now_ns):
        with self.lock:
            if self._live_start_ticket is not ticket:
                return False
            try:
                binding = self._live_start_binding_locked()
            except RuntimeError:
                binding = None
            if binding != ticket.binding:
                self._live_start_ticket_ledger.revoke(ticket, 'stale_binding')
                self._cancel_live_start_deadline_locked()
                return False
            released = self._live_start_ticket_ledger.release(ticket, now_ns, binding)
            if (released or self._live_start_ticket_ledger.phase(ticket) is not
                    LiveStartPhase.SCHEDULED):
                self._cancel_live_start_deadline_locked()
            if self._live_start_ticket_ledger.phase(ticket) is LiveStartPhase.REVOKING:
                self.barrier_error = 'live_start_not_ready'
                self._invalidate_test_audio_route(ticket.binding.route_epoch)
            if released and self._live_start_ticket_ledger.arming_deadline(ticket) is not None:
                try:
                    self._arm_live_start_commit_timer_locked(ticket)
                except Exception:
                    self._live_start_ticket_ledger.revoke(ticket, 'route_failed')
                    self._invalidate_test_audio_route(ticket.binding.route_epoch)
                    return False
            return released

    def _arm_live_start_commit_timer_locked(self, ticket):
        ledger = self._live_start_ticket_ledger
        expiry_ns = ledger.arming_deadline(ticket) + ledger.max_lateness_ns + 1
        now_ns = self._live_start_clock_ns()
        if type(now_ns) is not int or now_ns < 0:
            raise RuntimeError('live start clock unavailable')
        timer = self._live_start_timer_factory(
            max(0, expiry_ns - now_ns) / 1_000_000_000,
            self._live_start_commit_expired, args=(ticket,))
        timer.daemon = True
        self._live_start_deadline_timer = timer
        timer.start()

    def _live_start_commit_expired(self, ticket):
        """Cancel a missing route commit even if the leader never polls again."""
        with self.lock:
            if self._live_start_ticket is not ticket or ticket.revoked:
                return
            self._live_start_deadline_timer = None
            route = self._test_audio_route
            gate = getattr(route, '_ticket_output_gate', None)
            if gate is not None and gate[0] is ticket and gate[1].allows(ticket):
                return
            try:
                expired = self._live_start_ticket_ledger.commit_expired(
                    ticket, self._live_start_clock_ns())
                if not expired:
                    self._arm_live_start_commit_timer_locked(ticket)
                    return
            except Exception:
                self._live_start_ticket_ledger.revoke(ticket, 'route_failed')
            # State.update handles position and publishes a paused revision.
            # Route invalidation schedules external teardown on its worker.
            self.update({'playing': False})
            self.barrier_error = 'live_start_commit_timeout'

    def _consume_live_start_ticket(self, ticket):
        """Consume a released ticket as one exact paused-to-playing state change."""
        with self.lock:
            if (self._live_start_ticket is not ticket or
                    self._live_start_ticket_ledger.phase(ticket) is not LiveStartPhase.RELEASED):
                return False
            try:
                binding = self._live_start_binding_locked()
                now_ns = self._live_start_clock_ns()
            except Exception:
                binding = None
                now_ns = None
            if (binding != ticket.binding or type(now_ns) is not int or now_ns < 0 or
                    not self._live_start_ticket_authorizes_admission(ticket)):
                self._live_start_ticket_ledger.revoke(ticket, 'stale_binding')
                self._cancel_live_start_deadline_locked()
                return False
            deadline_ns = self._live_start_ticket_ledger.deadline(ticket)
            next_binding = LiveStartBinding(
                clock_domain_id=binding.clock_domain_id,
                route_epoch=binding.route_epoch,
                route_session=binding.route_session,
                state_revision=binding.state_revision + 1,
                media_id=binding.media_id,
                media_generation=binding.media_generation,
                stream_index=binding.stream_index,
                roster_generation=binding.roster_generation,
                participants=binding.participants,
            )
            if not self._live_start_ticket_ledger.consume(
                    ticket, now_ns, binding, next_binding):
                return False
            route = self._test_audio_route
            route_binding = route.binding
            route.binding = (route_binding[0], route_binding[1], route_binding[2],
                             route_binding[3], next_binding.state_revision)
            route.phase = 'playing'
            self.playing = True
            self.anchor = deadline_ns / 1_000_000_000
            self.updated_at = time.time()
            self.revision = next_binding.state_revision
            self.live_audio_rebootstrap_required = False
            self._sync_readiness_watchdog()
            return True

    def _live_start_ticket_authorizes_admission(self, ticket):
        with self.lock:
            if self._live_start_ticket is not ticket:
                return False
            try:
                binding = self._live_start_binding_locked()
            except RuntimeError:
                binding = None
            expected_binding = self._live_start_ticket_ledger.admission_binding(ticket)
            if binding != expected_binding:
                self._live_start_ticket_ledger.revoke(ticket, 'stale_binding')
                self._cancel_live_start_deadline_locked()
                return False
            qualification = self._live_start_ticket_ledger.clock_qualification(ticket)
            if (qualification is None or
                    qualification.clock_generation != self._clock_generation or
                    qualification.server_clock_id != self.clock_domain_id or
                    any(self.clock_client_ids.get(participant) != client_clock_id
                        for participant, client_clock_id, *_ in qualification.selected_samples)):
                self._live_start_ticket_ledger.revoke(ticket, 'stale_binding')
                self._cancel_live_start_deadline_locked()
                return False
            return self._live_start_ticket_ledger.authorizes_admission(ticket, binding)

    def _request_live_start_ticket_revoke(self, ticket, reason='cancelled'):
        with self.lock:
            if self._live_start_ticket is not ticket:
                return False
            revoked = self._live_start_ticket_ledger.revoke(ticket, reason)
            if revoked:
                self._cancel_live_start_deadline_locked()
            return revoked

    def _acknowledge_live_start_teardown(self, ticket):
        with self.lock:
            if self._live_start_ticket is not ticket:
                return False
            if not self._live_start_ticket_ledger.acknowledge_teardown(ticket):
                return False
            self._cancel_live_start_deadline_locked()
            self._live_start_ticket = None
            return True

    def _quarantine_live_start_ticket(self, ticket, reason='teardown_failed'):
        with self.lock:
            if self._live_start_ticket is not ticket:
                return False
            quarantined = self._live_start_ticket_ledger.quarantine(ticket, reason)
            if quarantined:
                self._cancel_live_start_deadline_locked()
            return quarantined

    def _resolve_live_start_quarantine(self, ticket, *, teardown_confirmed):
        with self.lock:
            if self._live_start_ticket is not ticket:
                return False
            if not self._live_start_ticket_ledger.resolve_quarantine(
                    ticket, teardown_confirmed=teardown_confirmed):
                return False
            self._cancel_live_start_deadline_locked()
            self._live_start_ticket = None
            return True

    def _revoke_live_start_ticket(self, reason):
        ticket = self._live_start_ticket
        if ticket is not None:
            self._live_start_ticket_ledger.revoke(ticket, reason)
            self._cancel_live_start_deadline_locked()

    def _revoke_route_for_participant_change(self):
        """Keep a new participant outside an active route's mute quorum."""
        self._revoke_live_start_ticket('participant_lost')
        route = self._test_audio_route
        binding = getattr(route, 'binding', None) if route is not None else None
        if binding is not None and hasattr(route, 'revoke_and_pause'):
            route.revoke_and_pause(binding[0])
        else:
            self._invalidate_test_audio_route()

    def test_request_audio_route(self, owner, source=None):
        """In-process test harness only; never exposed on the HTTP handler."""
        reservation = None
        route = None
        prepare_route = None
        with self.lock:
            if self.closed or self._test_audio_route is None:
                raise RuntimeError('test audio route unavailable')
            if owner not in ('none', 'quest'):
                raise ValueError('test route must not start PC audio')
            if owner == 'quest' and not self.playing:
                raise RuntimeError('playback not active')
            route = self._test_audio_route
            if (owner == 'quest' and callable(getattr(route, 'reserve_request', None)) and
                    callable(getattr(route, 'prepare_reserved_request', None))):
                reservation = route.reserve_request(source, wait_pending=False)
                prepare_route = route.prepare_reserved_request
            elif (owner == 'quest' and callable(getattr(route, 'reserve', None)) and
                  callable(getattr(route, 'prepare', None))):
                reservation = route.reserve(owner, source)
                prepare_route = route.prepare
            else:
                return route.request(owner, source)
        # Split-capable session routes reserve their epoch while State is locked,
        # then perform listener/accept setup after releasing that lock.
        return prepare_route(reservation)

    def test_audio_route_failed(self, epoch):
        """Receiver disconnect callback, fenced so old failures cannot pause a new route."""
        with self.lock:
            route = self._test_audio_route
            if self.closed or route is None:
                return False
            control = getattr(route, 'control', None)
            snapshot = control.snapshot() if control is not None else route.snapshot()
            if type(epoch) is not int or snapshot.get('epoch') != epoch:
                return False
            if self.playing or self.seek_barrier:
                self.update({'playing': False})
            else:
                if not self._invalidate_test_audio_route(epoch):
                    return False
            return True

    def test_audio_route_muted(self, epoch, source):
        with self.lock:
            if self.closed or self._test_audio_route is None:
                raise RuntimeError('test audio route unavailable')
            self._test_audio_route.headset_muted(epoch, source)

    def test_audio_route_ready(self, epoch):
        with self.lock:
            if self.closed or self._test_audio_route is None:
                raise RuntimeError('test audio route unavailable')
            self._test_audio_route.receiver_ready(epoch)

    def test_audio_route_commit(self, epoch):
        with self.lock:
            if self.closed or self._test_audio_route is None or not self.playing:
                raise RuntimeError('test audio route unavailable')
            self._test_audio_route.commit(epoch)

    def audio_tracks(self, selection=None):
        """Probe the selected library file outside State.lock; never create output."""
        with self.lock:
            if self.closed or self.audio_enabled:
                raise AudioUnavailable('track_selection_unavailable')
            route = self._test_audio_route
            if route is not None and getattr(route, 'binding', None) is not None:
                raise AudioUnavailable('track_selection_unavailable')
            media, generation = self.media_id, self.media_generation
            if media is None:
                raise RuntimeError('no_media_selected')
            if selection is not None:
                if (not isinstance(selection, dict) or set(selection) != {
                        'media_id', 'media_generation', 'expected_revision', 'stream_index'}
                        or type(selection['media_generation']) is not int
                        or type(selection['expected_revision']) is not int
                        or type(selection['stream_index']) is not int or selection['stream_index'] < 0):
                    raise ValueError('invalid track selection')
                if (selection['media_id'], selection['media_generation'], selection['expected_revision']) != (
                        media, generation, self.revision):
                    raise RuntimeError('revision_conflict')
        if not self._audio_probe_slot.acquire(blocking=False):
            raise AudioUnavailable('audio_probe_busy')
        try:
            try:
                _, path = self.library.resolve(media)
                source = path, self.library.file_signature(path.stat())
                streams = probe_audio_streams(path)
            except (ValueError, OSError, AudioProbeError) as exc:
                raise AudioUnavailable('audio_probe_unavailable') from exc
            try:
                _, current = self.library.resolve(media)
                unchanged = source == (current, self.library.file_signature(current.stat()))
            except (ValueError, OSError):
                unchanged = False
            with self.lock:
                if self.closed or (media, generation) != (self.media_id, self.media_generation):
                    raise RuntimeError('stale_media')
                if route is not None and getattr(route, 'binding', None) is not None:
                    raise RuntimeError('stale_route')
                if not unchanged:
                    raise RuntimeError('stale_media')
                if selection is None:
                    return dict(media_id=media, media_generation=generation, revision=self.revision,
                                selected_audio_stream=(self.selected_audio_stream
                                                       if source == self._selected_audio_source else None),
                                selected_audio_track_ordinal=(self.selected_audio_track_ordinal
                                    if source == self._selected_audio_source else None),
                                selected_audio_profile=(self._selected_audio_profile
                                    if source == self._selected_audio_source else None),
                                streams=[asdict(stream) for stream in streams])
                if selection['expected_revision'] != self.revision:
                    raise RuntimeError('revision_conflict')
                stream = select_audio_stream(streams, selection['stream_index'])
                self.update({'playing': False})
                self._selected_audio_source = source
                self.selected_audio_stream = stream.index
                self.selected_audio_track_ordinal = next(
                    ordinal for ordinal, candidate in enumerate(streams)
                    if candidate.index == stream.index)
                self._selected_audio_profile = asdict(stream)
                return self.snapshot()
        finally:
            self._audio_probe_slot.release()

    def participant_select_audio_track(self, token, selection):
        """Allow an enrolled headset to change the movie soundtrack for all viewers."""
        if (not isinstance(selection, dict)
                or set(selection) != {'media_id', 'media_generation', 'expected_revision', 'track_ordinal'}
                or type(selection['media_generation']) is not int
                or type(selection['expected_revision']) is not int
                or type(selection['track_ordinal']) is not int
                or selection['track_ordinal'] < 0):
            raise ValueError('invalid track selection')
        with self.lock:
            if self.closed or self.audio_enabled:
                raise AudioUnavailable('track_selection_unavailable')
            if token not in self.tokens or token in self.control_tokens:
                raise RuntimeError('participant_only')
            media, generation = self.media_id, self.media_generation
            if media is None:
                raise RuntimeError('no_media_selected')
            if (selection['media_id'], selection['media_generation']) != (media, generation):
                raise RuntimeError('stale_media')
            if selection['expected_revision'] != self.revision:
                raise RuntimeError('revision_conflict')
        if not self._audio_probe_slot.acquire(blocking=False):
            raise AudioUnavailable('audio_probe_busy')
        try:
            try:
                _, path = self.library.resolve(media)
                source = path, self.library.file_signature(path.stat())
                streams = probe_audio_streams(path)
            except (ValueError, OSError, AudioProbeError) as exc:
                raise AudioUnavailable('audio_probe_unavailable') from exc
            ordinal = selection['track_ordinal']
            if ordinal >= len(streams):
                raise ValueError('track ordinal out of range')
            stream = streams[ordinal]
            with self.lock:
                if self.closed or (media, generation) != (self.media_id, self.media_generation):
                    raise RuntimeError('stale_media')
                if selection['expected_revision'] != self.revision:
                    raise RuntimeError('revision_conflict')
                # Pause and cleanly revoke any active Denon route before switching tracks.
                if self._test_audio_route is not None and getattr(self._test_audio_route, 'binding', None) is not None:
                    self._invalidate_test_audio_route()
                if self.playing:
                    self.position += max(0.0, time.monotonic() - self.anchor)
                    self.playing = False
                self._cancel_barrier()
                self._cancel_scheduled_start()
                self._revoke_live_start_ticket('audio_track_changed')
                self._selected_audio_source = source
                self.selected_audio_stream = stream.index
                self.selected_audio_track_ordinal = ordinal
                self._selected_audio_profile = asdict(stream)
                self.anchor, self.updated_at = time.monotonic(), time.time()
                self.revision += 1
                self._sync_streaming_audio()
                return self.snapshot()
        finally:
            self._audio_probe_slot.release()

    def control_update(self, principal, data):
        """Apply a versioned gesture or acknowledge an already accepted retry."""
        if not isinstance(data, dict) or not ({'command_id', 'expected_media_generation'} & data.keys()):
            return self.update(data)
        command_id = data.get('command_id')
        expected = data.get('expected_revision')
        generation = data.get('expected_media_generation')
        payload = {key: value for key, value in data.items()
                   if key not in ('command_id', 'expected_media_generation')}
        if (not isinstance(command_id, str) or not re.fullmatch(r'[a-zA-Z0-9_-]{1,64}', command_id)
                or type(expected) is not int or expected < 0
                or not ({'media_id', 'position', 'playing'} & payload.keys())
                or ((('position' in payload and 'media_id' not in payload) or 'expected_media_generation' in data)
                    and (type(generation) is not int or generation < 0))):
            raise ValueError('invalid control command')
        with self.lock:
            if self.closed:
                raise AudioUnavailable('server_stopped')
            if principal not in self.tokens:
                raise RuntimeError('stale_controller')
            key = principal, command_id
            fingerprint = json.dumps(data, sort_keys=True, separators=(',', ':'))
            if key in self._accepted_commands:
                previous, revision = self._accepted_commands[key]
                if previous != fingerprint:
                    raise RuntimeError('command_id_conflict')
                return dict(self.snapshot(), command_revision=revision, command_replayed=True)
            if expected != self.revision:
                raise RuntimeError('revision_conflict')
            if generation is not None and generation != self.media_generation:
                raise RuntimeError('stale_media')
            result = self.update(payload, seek_generation=generation if 'position' in payload and 'media_id' not in payload else None)
            self._accepted_commands[key] = fingerprint, result['revision']
            if len(self._accepted_commands) > 256:
                self._accepted_commands.popitem(last=False)
            return dict(result, command_revision=result['revision'], command_replayed=False)

    def update(self, data, *, seek_generation=None):
        if not isinstance(data, dict) or set(data) - {'media_id', 'position', 'playing', 'expected_revision', 'readiness_required', 'preload_required'}:
            raise ValueError('invalid fields')
        with self.lock:
            if self.closed:
                raise AudioUnavailable('server_stopped')
            current = self.snapshot()
            if 'expected_revision' in data and (type(data['expected_revision']) is not int or data['expected_revision'] != self.revision):
                raise RuntimeError('revision_conflict')
            readiness_required = data.get('readiness_required', self.readiness_required)
            preload_required = data.get('preload_required', self.preload_required)
            if type(preload_required) is not bool:
                raise ValueError('invalid preload policy')
            if type(readiness_required) is not bool:
                raise ValueError('invalid readiness policy')
            media = data.get('media_id', self.media_id)
            if media is not None:
                if not isinstance(media, str):
                    raise ValueError('invalid media')
                _, path = self.library.resolve(media)
                if not path.is_file():
                    raise ValueError('media must be a file')
            changed = media != self.media_id
            if not changed and media is not None and self._selected_audio_source is not None:
                changed = self._selected_audio_source != (path, self.library.file_signature(path.stat()))
            if seek_generation is not None and (changed or media is None or seek_generation != self.media_generation):
                raise RuntimeError('stale_media')
            position = data.get('position', 0.0 if changed else current['position'])
            playing = data.get('playing', False if changed else self.playing)
            if type(position) not in (int, float) or not math.isfinite(position) or position < 0 or type(playing) is not bool:
                raise ValueError('invalid playback state')
            if media is None and playing:
                raise ValueError('no media selected')
            if changed:
                self.media_generation += 1
                self.selected_audio_stream = None
                self.selected_audio_track_ordinal = None
                self._selected_audio_profile = None
                self._selected_audio_source = None
            if changed or preload_required != self.preload_required:
                self.preload_epoch += 1
                self.preload_clients.clear()
                if self.preload_timer:
                    self.preload_timer.cancel()
                    self.preload_timer = None
                self.preload_required = preload_required
                self.preload_error = 'preload_not_ready' if preload_required else None
                if not preload_required:
                    self.live_audio_rebootstrap_required = False
                if preload_required:
                    self._preload_tick(self.preload_epoch)
            now = time.monotonic()
            fresh_seek = {t for t, expiry in self.readiness_clients.items() if expiry > now and t in self.tokens}
            required = set(self.preload_clients) if preload_required else fresh_seek
            # Every accepted control command revokes the experimental route; there
            # is no implicit resume after pause, seek, media change, or play.
            route = self._test_audio_route
            preserve = (route is not None and hasattr(route, 'allow_authorized_update')
                        and route.allow_authorized_update(data))
            live_route_seek = bool(
                route is not None and getattr(route, 'mode', None) == 'live_pcm_51_v1'
                and getattr(route, 'binding', None) is not None
                and 'position' in data and self.playing and not changed)
            # A new control command supersedes any pending epoch; pause never auto-resumes.
            self._cancel_barrier()
            self._cancel_scheduled_start()
            # Keep an unobserved paused seek across harmless control updates.
            # Its original revision is the seek identity, not the snapshot revision.
            if changed or playing or 'position' in data:
                self.paused_seek_revision = None
            needs_start = changed or 'position' in data or not self.playing or (readiness_required and not self.readiness_required)
            preload_blocked = bool(preload_required and playing and not self._preload_ready())
            seek_enabled = self.audio_enabled or readiness_required or preload_required
            seek_missing = not required or not required.issubset(fresh_seek)
            blocked = bool(preload_blocked or (seek_enabled and playing and readiness_required and seek_missing)
                           or (preload_required and playing and seek_missing)
                           or (playing and self._silent_start_delay is not None and not preload_required)
                           or (playing and self.live_audio_rebootstrap_required and not preserve))
            defer = bool(not blocked and seek_enabled and playing and required and
                         (needs_start or self._silent_start_delay is not None))
            # Preserve an enabled safety policy even if stopping/starting audio fails.
            self.readiness_required = readiness_required
            self.media_id, self.position, self.playing = media, float(position), playing and not defer and not blocked
            if self.playing:
                # A fresh committed play supersedes the prior worker's terminal error.
                self.audio_error = None
            if blocked:
                if preload_blocked:
                    self.preload_error = 'preload_not_ready'
                elif self.live_audio_rebootstrap_required and playing and not preserve:
                    self.barrier_error = 'live_audio_rebootstrap_required'
                else:
                    self.barrier_error = 'seek_readiness_no_participants'
            self.media_name = path.name if media is not None else None
            self.anchor, self.updated_at = time.monotonic(), time.time()
            self._revoke_live_start_ticket('state_changed')
            self.revision += 1
            # Publish the new paused/seek/media revision before the asynchronous
            # route teardown worker begins external cleanup.
            if not preserve:
                if live_route_seek:
                    self.live_audio_rebootstrap_required = True
                self._invalidate_test_audio_route()
            self._queue_audio()
            self._sync_streaming_audio()
            self._sync_readiness_watchdog()
            if preserve:
                route.authorized_update_complete()
            if seek_generation is not None and not playing and not changed:
                self.paused_seek_revision = self.revision
            if defer:
                self.seek_epoch += 1
                self.seek_barrier = dict(epoch=self.seek_epoch, token=secrets.token_urlsafe(24),
                                         target_seconds=float(position), required=required, ready=set(),
                                         deadline=time.monotonic() + 10)
                self._barrier_tick(self.seek_epoch)
            return self.snapshot()

    def close(self):
        route = self._test_audio_route
        with self.lock:
            self._revoke_live_start_ticket('closed')
            helper = self._silent_helper
            worker = self._audio_worker
            streaming_audio = self._streaming_audio
            if worker and not self.closed:
                if self.playing:
                    self.position += max(0, time.monotonic() - self.anchor)
                self.playing = self._audio_running = False
                self.revision += 1
                self.updated_at = time.time()
                worker.request_close()
            self.closed = True
            self.clock_client_ids.clear()
            self.clock_pending.clear()
            self.clock_samples.clear()
            self.clock_sample_server_ids.clear()
            self._readiness_watchdog_generation += 1
            if self.readiness_timer is not None:
                self.readiness_timer.cancel()
                self.readiness_timer = None
            self._cancel_scheduled_start()
            self._invalidate_test_audio_route()
            if self.preload_timer:
                self.preload_timer.cancel()
                self.preload_timer = None
            self._cancel_barrier()
        route_ok = True
        if route is not None and hasattr(route, 'wait_teardown'):
            try:
                route.wait_teardown(timeout=5)
            except Exception:
                route_ok = False
        if streaming_audio is not None:
            streaming_audio.close()
        if helper is not None:
            helper[2].join(1.5)
        if (not route_ok or (worker and not worker.join(.2)) or (helper and helper[2].is_alive())
                or self._silent_helper_unresolved):
            with self.lock:
                self.audio_error = 'audio_teardown_unresolved'
            return False
        return True


_SAFE_QUEST_ROUTE_REJECTION_REASONS = {
    # Keep logs useful without copying exception text, request IDs, or credentials.
    'stale or unauthorized route': 'stale_route',
    'stale route': 'stale_route',
    'stale or unauthorized participant': 'stale_participant',
    'armed lease expired': 'armed_lease_expired',
    'live start reservation binding missing': 'reservation_binding_missing',
    'live start reservation phase invalid': 'reservation_phase_invalid',
    'live start reservation session playing': 'reservation_session_playing',
    'live start reservation seek barrier active': 'reservation_seek_barrier_active',
    'live start reservation preload disabled': 'reservation_preload_disabled',
    'live start reservation preload incomplete': 'reservation_preload_incomplete',
    'live start reservation preload roster mismatch': 'reservation_preload_roster_mismatch',
    'live start reservation landed roster mismatch': 'reservation_landed_roster_mismatch',
    'live start reservation readiness lease expired': 'reservation_readiness_expired',
    'live start reservation requires the route leader': 'route_leader_required',
    'exact ready two-viewer route required for scheduled start': 'scheduled_route_not_ready',
    'live start reservation still owned': 'ticket_already_owned',
    'scheduled live ticket rejected readiness evidence': 'ticket_readiness_rejected',
    'scheduled live reservation was revoked': 'ticket_revoked',
    'scheduled live reservation is stale': 'ticket_stale',
    'scheduled live ticket is no longer current': 'ticket_missing',
    'scheduled live ticket generation is stale': 'ticket_generation_stale',
    'scheduled live ticket rejected armed acknowledgement': 'ticket_armed_ack_rejected',
}


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def end_headers(self):
        if self.close_connection:
            self.send_header('Connection', 'close')
        super().end_headers()

    def log_message(self, fmt, *args):
        pass  # Never log bearer tokens or user paths.

    def respond(self, status, data):
        payload = json.dumps(data, allow_nan=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(payload)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(payload)

    def body(self):
        if self.headers.get('Transfer-Encoding'):
            raise ValueError('unsupported transfer encoding')
        size = int(self.headers.get('Content-Length', '-1'))
        if size < 0 or size > 8192:
            raise ValueError('invalid content length')
        return json.loads(self.rfile.read(size))

    def dispatch(self):
        path = urlsplit(self.path).path
        state = self.server.state
        if self.command == 'POST' and path == '/api/v1/pair':
            data = self.body()
            token = state.pair(data.get('code') if isinstance(data, dict) else None)
            return self.respond(200, {'token': token}) if token else self.respond(403, {'error': 'pairing_failed'})
        if self.command == 'POST' and path == '/api/v1/join':
            # Browsers cannot submit this cross-origin without a CORS preflight.
            if self.headers.get('Origin') or self.headers.get('Content-Type', '').split(';', 1)[0].strip().lower() != 'application/json':
                return self.respond(403, {'error': 'join_denied'})
            data = self.body()
            if not isinstance(data, dict):
                raise ValueError('invalid join request')
            token = state.join()
            return self.respond(200, {'token': token}) if token else self.respond(403, {'error': 'join_denied'})
        if self.command == 'POST' and path == '/api/v1/local-control':
            if (self.client_address[0] not in ('127.0.0.1', '::1') or self.headers.get('Origin') or
                    self.headers.get('Content-Type', '').split(';', 1)[0].strip().lower() != 'application/json'):
                return self.respond(403, {'error': 'join_denied'})
            if self.body() != {}:
                raise ValueError('invalid control request')
            token = state.join_local_control()
            return self.respond(200, {'token': token}) if token else self.respond(403, {'error': 'join_denied'})
        auth = self.headers.get('Authorization', '')
        if path == '/api/v1/quest-audio/observe' and self.command == 'GET':
            observer = getattr(self.server, 'quest_audio_observer_token', None)
            if (observer is None or not auth.startswith('Bearer ') or not auth[7:].isascii() or
                    not secrets.compare_digest(auth[7:].encode('utf-8'), observer.encode('utf-8'))):
                return self.respond(401, {'error': 'unauthorized'})
            route = self.server.quest_audio_route
            with state.lock:
                binding = route.binding
                if binding and route.control.snapshot()['epoch'] != binding[0]:
                    route.revoke_and_pause(binding[0])
                    binding = None
                result = {'playing': state.playing, 'audio_enabled': state.audio_enabled,
                          'preload_required': state.preload_required,
                          'preload_ready': state._preload_ready(), 'active': binding is not None,
                          'preload_enrolled': len(state.preload_clients),
                          'barrier_required': len(state.seek_barrier['required']) if state.seek_barrier else 0,
                          'barrier_ready': len(state.seek_barrier['ready']) if state.seek_barrier else 0,
                          'barrier_error': state.barrier_error}
                if callable(getattr(route, 'teardown_status', None)):
                    result['route_lifecycle'] = route.teardown_status()
                if binding:
                    result.update(epoch=binding[0], phase=route.phase,
                                  **route.test_status(binding[1], binding[0], binding[2]))
            return self.respond(200, result)
        if not auth.startswith('Bearer ') or not state.authorized(auth[7:]):
            self.close_connection = True
            return self.respond(401, {'error': 'unauthorized'})
        if auth[7:] in state.control_tokens and not (
                (path in ('/api/v1/session', '/api/v1/session/audio-tracks', '/api/v1/calibration') and self.command in ('GET', 'HEAD', 'POST')) or
                (self.command in ('GET', 'HEAD') and (path == '/api/v1/library' or path.startswith('/api/v1/library/'))) or
                (self.command == 'POST' and path == '/api/v1/local-control/release')):
            self.close_connection = True
            return self.respond(403, {'error': 'control_only'})
        if path == '/api/v1/calibration':
            if self.command in ('GET', 'HEAD'):
                return self.respond(200, state.get_calibration())
            if self.command == 'POST':
                data = self.body()
                if not isinstance(data, dict) or set(data) != {'audio_delay_ms', 'updated_at_ms'}:
                    raise ValueError('invalid calibration payload')
                return self.respond(200, state.set_calibration(data['audio_delay_ms'], data['updated_at_ms']))
        if path == '/api/v1/clock/exchange' and self.command == 'POST':
            data = self.body()
            if (not isinstance(data, dict) or set(data) != {'client_clock_id', 'client_send_ns'} or
                    not isinstance(data['client_clock_id'], str) or
                    not re.fullmatch(r'[0-9a-f]{32}', data['client_clock_id']) or
                    type(data['client_send_ns']) is not int or
                    not 0 <= data['client_send_ns'] < (1 << 63)):
                raise ValueError('invalid clock exchange')
            result = state.issue_clock_exchange(
                auth[7:], data['client_clock_id'], data['client_send_ns'],
                self.server.clock_domain_id)
            if result is None:
                return self.respond(403, {'error': 'clock_participant_required'})
            return self.respond(200, result)
        if path == '/api/v1/clock/receipt' and self.command == 'POST':
            data = self.body()
            keys = {'client_clock_id', 'client_send_ns', 'server_clock_id',
                    'server_receive_ns', 'server_send_ns', 'client_receive_ns'}
            if (not isinstance(data, dict) or set(data) != keys or
                    not isinstance(data['client_clock_id'], str) or
                    not re.fullmatch(r'[0-9a-f]{32}', data['client_clock_id']) or
                    not isinstance(data['server_clock_id'], str) or
                    not re.fullmatch(r'[0-9a-f]{32}', data['server_clock_id']) or
                    any(type(data[key]) is not int or not 0 <= data[key] < (1 << 63)
                        for key in keys - {'client_clock_id', 'server_clock_id'})):
                raise ValueError('invalid clock receipt')
            accepted = state.retain_clock_receipt(auth[7:], data)
            return self.respond(200, {'accepted': accepted})
        if path == '/api/v1/clock/roster' and self.command == 'GET':
            roster = state.clock_roster_snapshot(self.server.clock_domain_id)
            if roster is None:
                logging.getLogger(__name__).info('clock_roster GET -> 409 incomplete')
                return self.respond(409, {'error': 'clock_roster_incomplete'})
            logging.getLogger(__name__).info(
                'clock_roster GET -> 200 counts=%r',
                [len(p['samples']) for p in roster['participants']])
            return self.respond(200, roster)
        if path == '/api/v1/local-control/release' and self.command == 'POST':
            if (self.client_address[0] not in ('127.0.0.1', '::1') or self.headers.get('Origin') or
                    self.body() != {} or not state.release_local_control(auth[7:])):
                return self.respond(403, {'error': 'control_only'})
            return self.respond(200, {'released': True})
        # A local-only token must not be usable by a remote bearer if it is
        # accidentally disclosed; enforce the role on every request.
        if auth[7:] in state.control_tokens and self.client_address[0] not in ('127.0.0.1', '::1'):
            self.close_connection = True
            return self.respond(403, {'error': 'control_only'})
        if path == '/api/v1/participant/leave' and self.command == 'POST':
            if self.headers.get('Origin') or self.body() != {}:
                raise ValueError('invalid participant leave request')
            with state.lock:
                if not state.leave_participant(auth[7:]):
                    response = (403, {'error': 'participant_only'})
                else:
                    response = (200, {'left': True, 'revision': state.revision,
                                      'playing': state.playing})
            return self.respond(*response)
        if path == '/api/v1/auto-calibrate/start' and self.command == 'POST':
            if self.headers.get('Origin'):
                raise ValueError('invalid origin')
            return self.respond(200, state.start_auto_calibration(auth[7:], self.body()))
        if path == '/api/v1/auto-calibrate/report' and self.command == 'POST':
            if self.headers.get('Origin'):
                raise ValueError('invalid origin')
            return self.respond(200, state.report_auto_calibration(auth[7:], self.body()))
        if path == '/api/v1/auto-calibrate/cancel' and self.command == 'POST':
            if self.headers.get('Origin'):
                raise ValueError('invalid origin')
            return self.respond(200, state.cancel_auto_calibration(auth[7:]))
        if path == '/api/v1/participant/audio-track' and self.command == 'POST':
            if self.headers.get('Origin'):
                raise ValueError('invalid origin')
            selection = self.body()
            if not isinstance(selection, dict):
                raise ValueError('invalid track selection')
            return self.respond(200, state.participant_select_audio_track(auth[7:], selection))
        if path == '/api/v1/session/audio-tracks':
            if auth[7:] not in state.control_tokens or self.headers.get('Origin'):
                return self.respond(403, {'error': 'control_only'})
            if self.command == 'POST':
                selection = self.body()
                if not isinstance(selection, dict):
                    raise ValueError('invalid track selection')
                return self.respond(200, state.audio_tracks(selection))
            if self.command in ('GET', 'HEAD'):
                return self.respond(200, state.audio_tracks())
        if self.command in ('GET', 'HEAD') and path == '/api/v1/library':
            return self.respond(200, {'entries': state.library.browse()})
        if self.command in ('GET', 'HEAD') and path.startswith('/api/v1/library/'):
            return self.respond(200, {'entries': state.library.browse(path.rsplit('/', 1)[-1])})
        if self.command == 'GET' and re.fullmatch(r'/api/v1/media/[0-9a-f]{64}/identity', path):
            return self.respond(200, state.library.identity(path.split('/')[-2]))
        if self.command in ('GET', 'HEAD') and path.startswith('/api/v1/media/'):
            return self.media(path.rsplit('/', 1)[-1])
        if path == '/api/v1/session':
            if self.command in ('GET', 'HEAD'):
                with state.lock:
                    route = getattr(self.server, 'quest_audio_route', None)
                    if route is not None:
                        binding = route.binding
                        if binding and route.control.snapshot()['epoch'] != binding[0]:
                            route.revoke_and_pause(binding[0])
                            binding = None
                    result = state.snapshot()
                    result['auto_calibration'] = state._auto_calibration_snapshot(auth[7:])
                    if auth[7:] in state.control_tokens:
                        barrier = state.seek_barrier
                        if barrier is None:
                            barrier_diagnostics = {
                                'required_count': 0,
                                'ready_count': 0,
                                'fresh_required_count': 0,
                                'deadline_remaining_seconds': None,
                            }
                        else:
                            now = time.monotonic()
                            required = set(barrier['required'])
                            ready = set(barrier['ready'])
                            fresh_required = sum(
                                1 for participant in required
                                if participant in state.tokens and
                                state.readiness_clients.get(participant, 0) > now
                            )
                            barrier_diagnostics = {
                                'required_count': len(required),
                                'ready_count': len(ready & required),
                                'fresh_required_count': fresh_required,
                                'deadline_remaining_seconds': round(
                                    max(0.0, barrier['deadline'] - now), 3),
                            }
                        result['seek_barrier_diagnostics'] = barrier_diagnostics
                    if route is not None:
                        quest_audio = ({'epoch': binding[0], 'session': binding[2],
                                        'phase': route.phase}
                                       if binding else None)
                        if callable(getattr(route, 'teardown_status', None)):
                            lifecycle = route.teardown_status()
                            if quest_audio is None and lifecycle['phase'] != 'idle':
                                quest_audio = {'route_lifecycle': lifecycle}
                        result['quest_audio'] = quest_audio
                        if binding and getattr(route, 'mode', None) == 'live_pcm_51_v1':
                            result['quest_audio']['mode'] = route.mode
                            result['quest_audio']['leader'] = auth[7:] == binding[1]
                            result['quest_audio']['participant'] = auth[7:] in route._participants
                            live_start_ticket = route.live_start_status()
                            if live_start_ticket is not None:
                                result['quest_audio']['live_start_ticket'] = live_start_ticket
                return self.respond(200, result)
            if self.command == 'POST':
                result = state.control_update(auth[7:], self.body())
                route = getattr(self.server, 'quest_audio_route', None)
                if (route is not None and getattr(route, 'mode', None) == 'live_pcm_51_v1'
                        and result.get('media_id') is not None
                        and result.get('selected_audio_stream') is None
                        and (not result.get('playing') or not result.get('preload_required'))):
                    target_mid = result['media_id']
                    target_gen = result['media_generation']
                    target_rev = result['revision']
                    target_preload = bool(result.get('preload_required'))

                    def _auto_select_ac3():
                        try:
                            probed = state.audio_tracks()
                            streams = probed.get('streams', [])
                            match = next(
                                (st for st in streams
                                 if st.get('codec_name') == 'ac3'
                                 and st.get('channels') == 6
                                 and st.get('sample_rate') == 48000
                                 and st.get('channel_layout') == '5.1(side)'),
                                None,
                            )
                            # In Streaming mode, the Windows server decodes ANY audio codec
                            # (DTS, E-AC-3, TrueHD, AC-3, AAC) via FFmpeg to Denon 5.1.
                            if match is None and not target_preload and streams:
                                match = next(
                                    (st for st in streams if (st.get('channels') or 0) >= 6),
                                    streams[0],
                                )
                            if (match is not None
                                    and probed.get('media_id') == target_mid
                                    and probed.get('media_generation') == target_gen):
                                if not target_preload:
                                    # Streaming mode: attach stream without pausing playback,
                                    # and immediately start StreamingAvrAudioPlayer.
                                    with state.lock:
                                        if (not state.closed
                                                and not state.preload_required
                                                and (state.media_id, state.media_generation) == (target_mid, target_gen)
                                                and state.selected_audio_stream is None):
                                            ordinal = next(
                                                (i for i, st in enumerate(streams) if st.get('index') == match['index']),
                                                0,
                                            )
                                            state.selected_audio_stream = match['index']
                                            state.selected_audio_track_ordinal = ordinal
                                            state._selected_audio_profile = dict(match)
                                            state.revision += 1
                                            state.updated_at = time.time()
                                            state._sync_streaming_audio()
                                else:
                                    state.audio_tracks({
                                        'media_id': target_mid,
                                        'media_generation': target_gen,
                                        'expected_revision': probed.get('revision', target_rev),
                                        'stream_index': match['index'],
                                    })
                        except Exception:
                            pass

                    threading.Thread(target=_auto_select_ac3, daemon=True).start()
                return self.respond(200, result)
        if path.startswith('/api/v1/quest-audio/') and self.command == 'POST':
            route = getattr(self.server, 'quest_audio_route', None)
            if route is None:
                return self.respond(404, {'error': 'not_found'})
            data = self.body()
            if not isinstance(data, dict):
                raise ValueError('invalid request')
            principal = auth[7:]
            ticket_generation = data.get('ticket_generation')
            if ('ticket_generation' in data and
                    (type(ticket_generation) is not int or ticket_generation <= 0)):
                raise ValueError('invalid live start ticket generation')

            def require_current_ticket_generation(*, allow_preparing_snapshot_race=False,
                                                   epoch=None, session=None):
                ticket = state._live_start_ticket
                if ticket is None:
                    if ticket_generation is not None:
                        raise RuntimeError('scheduled live ticket is no longer current')
                    return
                if ticket_generation != ticket.generation:
                    route_binding = getattr(route, 'binding', None)
                    ticket_binding = getattr(ticket, 'binding', None)
                    current_preparing_ticket = (
                        allow_preparing_snapshot_race and
                        ticket_generation is None and
                        state._live_start_ticket_ledger.phase(ticket) is LiveStartPhase.PREPARING and
                        isinstance(route_binding, tuple) and len(route_binding) == 5 and
                        route_binding[0] == epoch and route_binding[2] == session and
                        getattr(ticket_binding, 'route_epoch', None) == epoch and
                        getattr(ticket_binding, 'route_session', None) == session
                    )
                    if not current_preparing_ticket:
                        raise RuntimeError('scheduled live ticket generation is stale')

            if path == '/api/v1/quest-audio/status':
                epoch, session = data.get('epoch'), data.get('session')
                if type(epoch) is not int or not isinstance(session, str):
                    raise ValueError('invalid lease')
                # Route status revalidates under State.lock itself. Dispatch it
                # outside the handler's lock scope so socket writes cannot block
                # session transitions.
                return self.respond(200, route.test_status(principal, epoch, session))
            if path == '/api/v1/quest-audio/attached':
                epoch, session = data.get('epoch'), data.get('session')
                if type(epoch) is not int or not isinstance(session, str):
                    raise ValueError('invalid lease')
                # attached() validates and commits under State.lock internally;
                # keep network response I/O outside the session lock.
                if getattr(route, 'mode', None) == 'live_pcm_51_v1':
                    return self.respond(200, route.attached(
                        principal, epoch, session,
                        ticket_generation=ticket_generation))
                with state.lock:
                    require_current_ticket_generation()
                return self.respond(200, route.attached(principal, epoch, session))
            if path == '/api/v1/quest-audio/start-ready':
                expected = {'epoch', 'session', 'ticket_generation', 'client_clock_id',
                            'arming_deadline_monotonic_ns', 'deadline_monotonic_ns'}
                if (set(data) != expected or type(data.get('epoch')) is not int or
                        not isinstance(data.get('session'), str) or ticket_generation is None or
                        not isinstance(data.get('client_clock_id'), str) or
                        not re.fullmatch(r'[0-9a-f]{32}', data['client_clock_id']) or
                        any(type(data.get(key)) is not int or data[key] < 0 for key in
                            ('arming_deadline_monotonic_ns', 'deadline_monotonic_ns'))):
                    raise ValueError('invalid scheduled start receipt')
                if getattr(route, 'mode', None) != 'live_pcm_51_v1':
                    return self.respond(404, {'error': 'not_found'})
                status = route.start_ready(
                    principal, data['epoch'], data['session'], ticket_generation,
                    client_clock_id=data['client_clock_id'],
                    arming_deadline_ns=data['arming_deadline_monotonic_ns'],
                    presentation_ns=data['deadline_monotonic_ns'])
                logging.getLogger(__name__).info(
                    'start_ready POST -> 200 status=%r', status)
                return self.respond(200, status)
            if path == '/api/v1/quest-audio/reserve-start':
                epoch, session = data.get('epoch'), data.get('session')
                if (type(epoch) is not int or not isinstance(session, str) or
                        set(data) != {'epoch', 'session'}):
                    raise ValueError('invalid live route reservation')
                if getattr(route, 'mode', None) != 'live_pcm_51_v1':
                    return self.respond(404, {'error': 'not_found'})
                ticket, _output_gate = route.reserve_scheduled_start(principal, epoch, session)
                with state.lock:
                    if state._live_start_ticket is not ticket or ticket.revoked:
                        raise RuntimeError('scheduled live reservation was revoked')
                    ticket_status = route.live_start_status()
                    if ticket_status is None:
                        raise RuntimeError('scheduled live reservation is stale')
                return self.respond(200, ticket_status)
            if path.endswith('/request'):
                with state.lock:
                    if route.binding and route.control.snapshot()['epoch'] != route.binding[0]:
                        route.revoke_and_pause(route.binding[0])
                    route._paused_snapshot()
                    reservation = route.reserve_request(
                        principal, require_paused=True, wait_pending=False)
                # Virtual post-reservation setup preserves route-specific hooks
                # (e.g. silent auto-commit) without running listener work under lock.
                lease = route.prepare_reserved_request(reservation)
                response = (200, lease)
            else:
                wait_teardown = False
                with state.lock:
                    epoch, session = data.get('epoch'), data.get('session')
                    if type(epoch) is not int or not isinstance(session, str):
                        raise ValueError('invalid lease')
                    if path == '/api/v1/quest-audio/armed' and getattr(route, 'mode', None) == 'live_pcm_51_v1':
                        # The follower may have fetched /session just before the
                        # leader reserved this route's PREPARING ticket. Its
                        # authenticated route lease still identifies the exact
                        # participant, and route.armed revalidates that binding
                        # under this same lock before recording the ACK.
                        require_current_ticket_generation(
                            allow_preparing_snapshot_race=True,
                            epoch=epoch, session=session)
                        route.armed(principal, epoch, session)
                        response = (200, {'armed': True})
                    elif path == '/api/v1/quest-audio/muted' and getattr(route, 'mode', None) == 'live_pcm_51_v1':
                        require_current_ticket_generation()
                        route.muted(principal, epoch, session)
                        response = (200, {'muted': True})
                    elif path == '/api/v1/quest-audio/unavailable' and getattr(route, 'mode', None) == 'live_pcm_51_v1':
                        if not route.participant_unavailable(principal, epoch, session):
                            raise RuntimeError('stale or unauthorized participant')
                        response = (200, {'cancelled': True})
                        wait_teardown = True
                    elif path.endswith('/cancel'):
                        # A session pause can revoke this lease before the
                        # sender's asynchronous cancel reaches us. Accept only
                        # its exact recorded terminal identity, then wait for
                        # teardown below before acknowledging cancellation.
                        if not route.cancelled_binding_matches(principal, epoch, session):
                            route._check(principal, epoch, session)
                            route.invalidate(epoch)
                            if state.playing or state.seek_barrier:
                                state.update({'playing': False})
                        response = (200, {'cancelled': True})
                        wait_teardown = True
                    else:
                        route._check(principal, epoch, session)
                        if path == '/api/v1/quest-audio/commit' and getattr(route, 'mode', None) == 'live_pcm_51_v1':
                            require_current_ticket_generation()
                            route.commit_live(principal, epoch, session)
                            response = (200, route.test_status(principal, epoch, session))
                        elif path == '/api/v1/quest-audio/bootstrap':
                            response = (200, route.bootstrap(principal, epoch, session))
                        elif path == '/api/v1/quest-audio/test-commit':
                            route.test_commit(principal, epoch, session)
                            response = (200, route.test_status(principal, epoch, session))
                        elif path.endswith('/start'):
                            if getattr(route, 'mode', None) == 'live_pcm_51_v1':
                                raise RuntimeError('live route requires bootstrap and armed participants')
                            grant = route.grant_silent_start(principal, epoch, session)
                            response = (200, route.start_silent(principal, epoch, session, grant))
                        else:
                            response = (404, {'error': 'not_found'})
                if wait_teardown:
                    # Preserve synchronous cancel acknowledgement without holding
                    # State.lock while the receiver worker and sink finalize.
                    route.wait_teardown()
                    response = (200, {'cancelled': True, 'teardown_complete': True})
            return self.respond(*response)
        if path == '/api/v1/readiness' and self.command == 'POST':
            return self.respond(200, state.readiness(auth[7:], self.body()))
        if path == '/api/v1/preload' and self.command == 'POST':
            return self.respond(200, state.preload(auth[7:], self.body()))
        if path == '/api/v1/preload/reset' and self.command == 'POST':
            return self.respond(200, state.reset_preload_roster(self.body()))
        self.respond(404, {'error': 'not_found'})

    def media(self, item_id):
        _, path = self.server.state.library.resolve(item_id)
        if not path.is_file():
            raise ValueError('not a file')
        with path.open('rb') as stream:
            size = os.fstat(stream.fileno()).st_size
            start, end, status = 0, size - 1, 200
            range_header = self.headers.get('Range')
            if range_header:
                match = re.fullmatch(r'bytes=(\d*)-(\d*)', range_header.strip())
                if not match or not any(match.groups()) or size == 0:
                    return self.bad_range(size)
                left, right = match.groups()
                if left:
                    start = int(left)
                    end = min(int(right), size - 1) if right else size - 1
                else:
                    suffix = int(right)
                    start = max(0, size - suffix)
                    end = size - 1
                if start >= size or start > end:
                    return self.bad_range(size)
                status = 206
            self.send_response(status)
            self.send_header('Content-Type', mimetypes.guess_type(path.name)[0] or 'application/octet-stream')
            self.send_header('Accept-Ranges', 'bytes')
            self.send_header('Content-Length', str(max(0, end - start + 1)))
            if status == 206:
                self.send_header('Content-Range', f'bytes {start}-{end}/{size}')
            self.end_headers()
            if self.command == 'HEAD':
                return
            stream.seek(start)
            remaining = max(0, end - start + 1)
            try:
                while remaining:
                    chunk = stream.read(min(1024 * 1024, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                # Normal when FFmpeg closes an HTTP Range request during probe or seek.
                return

    def bad_range(self, size):
        self.send_response(416)
        self.send_header('Content-Range', f'bytes */{size}')
        self.send_header('Content-Length', '0')
        self.end_headers()

    def handle_request(self):
        # Never interpret an unread request body as a subsequent request.
        # Streaming still works; each request simply uses its own connection.
        self.close_connection = True
        try:
            self.dispatch()
        except AudioUnavailable as exc:
            self.respond(503, {'error': str(exc)})
        except RuntimeError as exc:
            request_path = self.path.split('?', 1)[0]
            if self.command == 'POST' and request_path in {
                    '/api/v1/quest-audio/armed', '/api/v1/quest-audio/muted',
                    '/api/v1/quest-audio/commit', '/api/v1/quest-audio/reserve-start'}:
                with self.server.quest_route_diagnostic_lock:
                    if self.server.quest_route_http_diagnostics < 128:
                        self.server.quest_route_http_diagnostics += 1
                        endpoint = request_path.rsplit('/', 1)[-1]
                        reason = _SAFE_QUEST_ROUTE_REJECTION_REASONS.get(str(exc), 'other')
                        # The standalone launcher leaves INFO disabled; use a
                        # bounded warning so a rejection remains observable there.
                        logging.getLogger(__name__).warning(
                            'quest_route_http endpoint=%s result=rejected reason=%s',
                            endpoint, reason)
            self.respond(409, {'error': str(exc)})
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except (ValueError, OSError, UnicodeError, json.JSONDecodeError):
            self.close_connection = True
            self.respond(400, {'error': 'invalid_request'})

    do_GET = do_HEAD = do_POST = handle_request


def create_server(host, port, roots, key, enable_audio=False, factory=audio_factory, calibration_file=None, allow_no_code=False, preload_participants=2, audio_owner=None, *, quest_audio_silent=False, quest_audio_observer_token=None, quest_audio_live=None, _test_live_route=None, _ticketed_live_pipeline=None, _quest_audio_route_epoch_range=None, calibration_store_path=None, dynamic_roster=False, streaming_audio=None, preload_required=False):
    if type(enable_audio) is not bool or type(allow_no_code) is not bool:
        raise ValueError('invalid server boolean option')
    if type(preload_participants) is not int or preload_participants not in (1, 2):
        raise ValueError('preload participants must be 1 or 2')
    if audio_owner not in (None, 'none', 'pc', 'quest'):
        raise ValueError('invalid audio owner')
    if audio_owner == 'quest':
        raise ValueError('Quest audio unavailable: exclusive client route not verified')
    if _test_live_route is not None and _test_live_route is not True:
        raise ValueError('invalid test route opt-in')
    # The legacy backend is synchronous and can block State.lock. Keep the
    # production server entry point silent even when a caller injects a factory;
    # direct State fake-backend tests remain available for characterization.
    if enable_audio or audio_owner == 'pc':
        raise ValueError('shared PC audio disabled until the worker lifecycle is qualified')
    if _test_live_route is not None and (quest_audio_silent or quest_audio_live is not None or enable_audio or audio_owner not in (None, 'none')):
        raise ValueError('test route requires exclusive PC-audio-off mode')
    if type(quest_audio_silent) is not bool:
        raise ValueError('invalid Quest audio opt-in')
    if quest_audio_live is not None and (not isinstance(quest_audio_live, dict) or quest_audio_silent):
        raise ValueError('choose exactly one Quest audio route')
    if quest_audio_live is not None:
        if set(quest_audio_live) != {'endpoint', 'device_index', 'confirm_audible'}:
            raise ValueError('invalid live route configuration')
        endpoint = quest_audio_live['endpoint']
        device_index = quest_audio_live['device_index']
        if not isinstance(endpoint, str) or not endpoint.strip() or type(device_index) is not int or device_index < 0:
            raise ValueError('invalid live route configuration')
        if quest_audio_live['confirm_audible'] is not True:
            raise ValueError('invalid live route configuration')
    if _quest_audio_route_epoch_range is None:
        route_epoch_start, route_epoch_limit = 0, None
    else:
        if (type(_quest_audio_route_epoch_range) not in (tuple, list) or
                len(_quest_audio_route_epoch_range) != 2):
            raise ValueError('invalid Quest audio route epoch range')
        route_epoch_start, route_epoch_limit = _quest_audio_route_epoch_range
        if (type(route_epoch_start) is not int or type(route_epoch_limit) is not int or
                not 0 <= route_epoch_start < route_epoch_limit <= (1 << 63)):
            raise ValueError('invalid Quest audio route epoch range')
        if not (quest_audio_silent or quest_audio_live is not None):
            raise ValueError('Quest route epoch range supplied without a Quest audio route')
    if _ticketed_live_pipeline is not None:
        if quest_audio_live is None:
            raise ValueError('ticketed live PCM requires the explicit live route')
        try:
            from .live_session_quest_route import TicketedLivePcmPipeline
        except ImportError:
            from live_session_quest_route import TicketedLivePcmPipeline
        if not isinstance(_ticketed_live_pipeline, TicketedLivePcmPipeline):
            raise ValueError('invalid ticketed live PCM pipeline')
    if (quest_audio_silent or quest_audio_live is not None) and (enable_audio or audio_owner not in (None, 'none')):
        raise ValueError('Quest audio requires PC audio disabled')
    if quest_audio_observer_token is not None and (not (quest_audio_silent or _test_live_route is not None) or
            not isinstance(quest_audio_observer_token, str) or
            not re.fullmatch(r'[0-9a-f]{64}', quest_audio_observer_token)):
        raise ValueError('observer requires silent mode and a 32-byte hex token')
    server = ThreadingHTTPServer((host, port), Handler)
    server.clock_domain_id = secrets.token_hex(16)
    server.quest_route_diagnostic_lock = threading.Lock()
    server.quest_route_http_diagnostics = 0
    try:
        route = None
        if _test_live_route is not None:
            from live_route_silent_probe import make_silent_live_route
            route = make_silent_live_route(bind_host=host)
        elif quest_audio_silent:
            try:
                from .silent_session_quest_route import SilentSessionQuestRoute
            except ImportError:
                from silent_session_quest_route import SilentSessionQuestRoute
            route = SilentSessionQuestRoute(
                bind_host=host, initial_epoch=route_epoch_start,
                epoch_limit=route_epoch_limit)
        elif quest_audio_live is not None:
            try:
                from .live_session_quest_route import LiveSessionQuestRoute
            except ImportError:
                from live_session_quest_route import LiveSessionQuestRoute
            route = LiveSessionQuestRoute(
                bind_host=host, ticketed_pcm_pipeline=_ticketed_live_pipeline,
                initial_epoch=route_epoch_start, epoch_limit=route_epoch_limit,
                **quest_audio_live)
        server.state = State(roots, key, enable_audio, factory, calibration_file, allow_no_code, preload_participants, audio_owner,
                             test_audio_route=route, test_only_audio_route=bool(route),
                             clock_domain_id=server.clock_domain_id,
                             preload_required=preload_required,
                             calibration_store_path=calibration_store_path,
                             dynamic_roster=dynamic_roster,
                             streaming_audio=streaming_audio)
        if route:
            route.bind(server.state)
            server.quest_audio_route = route
            server.quest_audio_observer_token = quest_audio_observer_token
    except Exception:
        server.server_close()
        raise
    original_close = server.server_close

    def close():
        try:
            server.state.close()
        finally:
            original_close()
    server.server_close = close
    return server
