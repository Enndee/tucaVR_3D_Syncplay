r"""Bounded zero-PCM WASAPI timing probe using the production output stack.

This tool never emits nonzero audio, never modifies configuration files, and
never opens network sockets. It exercises cold open, warm reopen, and repeated
close/reopen cycles against the single compatible 6-channel WASAPI endpoint
discovered on this host, recording signed projection, sample age, bracket
width, DAC lead, drift residual, block submission slack, and callback fill
counters.

Usage (from shared_server):
    ..\.conda\python.exe wasapi_silent_timing_probe.py --cycles 3 --hold-seconds 2.0
"""

import argparse
import json
import sys
import threading
import time

from audio_timing import ScheduledPcmBlock
from host_audio_clock import audio_host_clock_ns
from portaudio_clock_bridge import PortAudioClockPolicy, PortAudioMonotonicClockBridge
from portaudio_scheduled_output import PortAudioScheduledOutput
from scheduled_pcm_output import BYTES_PER_FRAME, SAMPLE_RATE, ScheduledPcmOutputBuffer
from timestamped_decode_session import DecoderGeneration
from wasapi_live_endpoints import list_six_channel_wasapi_endpoints
from preflight import endpoint_id_fingerprint


def _run_single_cycle(
        candidate, *,
        cycle_index,
        check_interval_seconds,
        max_future_projection_ns,
        hold_seconds,
        blocksize_frames=256,
        submit_ahead_ns=40_000_000,
        max_lateness_ns=15_000_000,
        poll_seconds=0.005,
        minimum_queued_samples=9_600):
    policy = PortAudioClockPolicy(
        sample_window=8,
        minimum_samples=4,
        minimum_span_ns=50_000_000,
        maximum_sample_age_ns=1_000_000_000,
        maximum_uncertainty_ns=20_000_000,
        maximum_relative_drift_ppb=100_000,
        maximum_future_projection_ns=max_future_projection_ns,
    )
    bridge = PortAudioMonotonicClockBridge(policy)
    pcm_buffer = ScheduledPcmOutputBuffer(
        max_lateness_ns=max_lateness_ns,
        max_blocks=64,
        max_bytes=2_097_152,
    )
    output = PortAudioScheduledOutput(
        endpoint_id=candidate["endpoint_id"],
        device_index=candidate["device_index"],
        pcm_buffer=pcm_buffer,
        clock_bridge=bridge,
        endpoint_check_interval_seconds=check_interval_seconds,
        blocksize_frames=blocksize_frames,
    )
    identity = DecoderGeneration(route_epoch=100 + cycle_index, generation=1)
    active = [True]
    can_render = lambda: active[0]
    block_frames = 1_536  # Match one AC-3 48 kHz frame (32 ms).
    zero_pcm = bytes(block_frames * BYTES_PER_FRAME)

    t0 = time.monotonic()
    clock_ready = False
    ready_elapsed = None
    submitted_blocks = 0
    min_slack_ns = None
    max_slack_ns = None
    start_error = None
    probe_error = None
    first_fill_elapsed = None

    try:
        output.start()
        clock_ready = output.wait_clock_ready(timeout_seconds=3.0)
        ready_elapsed = round(time.monotonic() - t0, 4)
        if clock_ready:
            # Schedule zero-valued blocks starting 150 ms after clock readiness.
            start_ns = audio_host_clock_ns() + 150_000_000
            total_frames = max(minimum_queued_samples, int(hold_seconds * SAMPLE_RATE))
            next_sample = 0
            hold_deadline = time.monotonic() + hold_seconds + 0.35
            while time.monotonic() < hold_deadline and output.healthy:
                now_ns = audio_host_clock_ns()
                while next_sample < total_frames:
                    deadline_ns = start_ns + (next_sample * 1_000_000_000 // SAMPLE_RATE)
                    if deadline_ns - now_ns > submit_ahead_ns:
                        break
                    block = ScheduledPcmBlock(
                        identity=identity,
                        sample_offset=next_sample,
                        sample_count=block_frames,
                        pcm_f32le=zero_pcm,
                        deadline_ns=deadline_ns,
                    )
                    slack_ns = deadline_ns - now_ns
                    if min_slack_ns is None or slack_ns < min_slack_ns:
                        min_slack_ns = slack_ns
                    if max_slack_ns is None or slack_ns > max_slack_ns:
                        max_slack_ns = slack_ns
                    if not output.submit(block, can_render):
                        probe_error = f"submit_rejected_at_sample_{next_sample}"
                        break
                    submitted_blocks += 1
                    next_sample += block_frames
                status = output.status_snapshot()
                if first_fill_elapsed is None and status.pcm.callback_filled_sample_frames > 0:
                    first_fill_elapsed = round(time.monotonic() - t0, 4)
                if probe_error or next_sample >= total_frames:
                    if next_sample >= total_frames:
                        # Mark the final silent sample so callbacks drain cleanly
                        # instead of flagging end-of-probe as an underflow.
                        pcm_buffer.begin_drain()
                        drain_deadline = min(hold_deadline, time.monotonic() + 0.5)
                        while (time.monotonic() < drain_deadline and
                               output.status_snapshot().pcm.pending_blocks > 0 and
                               output.healthy):
                            time.sleep(0.01)
                        time.sleep(0.05)
                    break
                time.sleep(poll_seconds)
    except Exception as exc:
        start_error = f"{type(exc).__name__}: {exc}"
    finally:
        active[0] = False
        pre_close_status = output.status_snapshot()
        try:
            output.cancel()
        except Exception as exc:
            start_error = start_error or f"cancel_error: {type(exc).__name__}: {exc}"
        post_close_status = output.status_snapshot()

    clock_summary = bridge.summary()
    return {
        "cycle": cycle_index,
        "check_interval_seconds": check_interval_seconds,
        "max_future_projection_ns": max_future_projection_ns,
        "clock_ready": clock_ready,
        "ready_elapsed_seconds": ready_elapsed,
        "first_fill_elapsed_seconds": first_fill_elapsed,
        "submitted_blocks": submitted_blocks,
        "submitted_sample_frames": pre_close_status.pcm.submitted_sample_frames,
        "callback_filled_sample_frames": pre_close_status.pcm.callback_filled_sample_frames,
        "pending_blocks_before_close": pre_close_status.pcm.pending_blocks,
        "submission_slack_ns": {
            "min": min_slack_ns,
            "max": max_slack_ns,
        },
        "failure_reason": pre_close_status.failure_reason,
        "closed_cleanly": post_close_status.closed,
        "start_error": start_error,
        "probe_error": probe_error,
        "clock_summary": clock_summary,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cycles", type=int, default=3, help="number of cold/warm open cycles")
    parser.add_argument("--hold-seconds", type=float, default=1.5, help="duration of silent PCM scheduling per cycle")
    parser.add_argument("--check-interval", type=float, default=0.1, help="monitor sampling interval in seconds (0.01..0.1)")
    parser.add_argument("--max-future-projection-ns", type=int, default=1_000_000_000, help="PortAudio future projection bound in ns")
    parser.add_argument("--endpoint-index", type=int, default=None, help="optional explicit WASAPI index (defaults to unique candidate)")
    args = parser.parse_args(argv)

    candidates = list_six_channel_wasapi_endpoints()
    if args.endpoint_index is not None:
        matches = [c for c in candidates if c["device_index"] == args.endpoint_index]
        if len(matches) != 1:
            print(json.dumps({"ok": False, "error": "requested endpoint index not found"}), file=sys.stderr)
            return 2
        candidate = matches[0]
    elif len(candidates) == 1:
        candidate = candidates[0]
    else:
        print(json.dumps({"ok": False, "error": f"expected 1 compatible WASAPI endpoint, found {len(candidates)}"}), file=sys.stderr)
        return 2

    results = []
    for idx in range(1, args.cycles + 1):
        results.append(_run_single_cycle(
            candidate,
            cycle_index=idx,
            check_interval_seconds=args.check_interval,
            max_future_projection_ns=args.max_future_projection_ns,
            hold_seconds=args.hold_seconds,
        ))
        time.sleep(0.1)

    report = {
        "ok": all(
            r["clock_ready"] and r["failure_reason"] is None and r["closed_cleanly"]
            and r["start_error"] is None and r["probe_error"] is None
            and r["callback_filled_sample_frames"] > 0
            for r in results
        ),
        "endpoint": {
            "name": candidate["name"],
            "device_index": candidate["device_index"],
            "fingerprint": endpoint_id_fingerprint(candidate["endpoint_id"]),
        },
        "zero_pcm_only": True,
        "cycles": results,
    }
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
