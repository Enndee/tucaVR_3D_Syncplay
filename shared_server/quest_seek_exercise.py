"""Bounded paused seek/resume exercise for an already joined silent Quest.

Caller supplies a full-control session client. This does not enable Quest audio,
open a speaker, reset participants, or claim physical A/V synchronization.
"""
import math
import time

from quest_silent_session_runner import TestError


def exercise(client, positions, *, timeout=12, play_seconds=0, clock=time.monotonic, sleep=time.sleep):
    if not positions or len(positions) > 8 or not 0 < timeout <= 30 or not 0 <= play_seconds <= 5:
        raise ValueError('bounded positions and timeout required')
    if any(type(p) not in (int, float) or not math.isfinite(p) or not 0 <= p < 1e9 for p in positions):
        raise ValueError('invalid position')

    def snapshot():
        state = client.request('/api/v1/session')
        if state.get('audio_enabled') is not False or state.get('preload_required') is not True:
            raise TestError('silent preload session required')
        return state

    def update(body):
        state = snapshot()
        return client.request('/api/v1/session', dict(body, expected_revision=state['revision']))

    completed = []
    for position in positions:
        state = snapshot()
        if state.get('playing') is not False or state.get('preload_ready') is not True:
            raise TestError('paused ready preload required')
        positioned = update(dict(position=float(position), playing=False))
        actual = positioned.get('position')
        if (positioned.get('playing') is not False or type(actual) not in (int, float)
                or not math.isfinite(actual) or abs(actual - float(position)) > 1e-6):
            raise TestError('position update was not applied')
        started = update(dict(playing=True, readiness_required=True))
        barrier = started.get('seek_barrier')
        if (not isinstance(barrier, dict) or type(barrier.get('epoch')) is not int or
                type(barrier.get('target_seconds')) not in (int, float) or
                abs(barrier['target_seconds'] - float(position)) > 1e-6):
            raise TestError('seek barrier was not created for requested position')
        deadline = clock() + timeout
        while clock() < deadline:
            state = snapshot()
            if state.get('barrier_error') or state.get('seek_barrier_error'):
                raise TestError('seek readiness failed')
            if state.get('playing') is True and state.get('seek_barrier') is None:
                completed.append(float(position))
                break
            sleep(.2)
        else:
            raise TestError('seek readiness timeout')
        if play_seconds:
            sleep(play_seconds)
        update(dict(playing=False))
    return completed