//! Conservative desired-state decisions for an explicitly selected remote timeline.

#[derive(Debug, PartialEq)]
pub enum SyncDecision {
    Wait,
    Apply { playing: bool, seek: bool },
}

/// Describe the requested clock correction, not the eventual displayed frame.
pub fn seek_direction(current: f64, target: f64) -> &'static str {
    if !current.is_finite() || !target.is_finite() { return "unknown"; }
    if target < current { "backward" } else if target > current { "forward" } else { "none" }
}

/// Convert a shared timeline position into a per-headset video target.
/// Invalid input remains invalid, so the normal fail-safe logic can reject it.
pub fn calibrated_target(position: f64, offset_ms: i32) -> f64 {
    if !position.is_finite() || !(0.0..1.0e9).contains(&position) {
        return position;
    }
    (position + f64::from(offset_ms.clamp(-500, 500)) / 1000.0).max(0.0)
}

/// An intentional calibration change needs a seek even below the usual 500ms
/// drift threshold. The caller still owns the seek rate gate and source check.
pub fn decide_calibrated(current: f64, duration: f64, target: f64, playing: bool, allow_seek: bool, calibration_pending: bool) -> SyncDecision {
    let decision = decide(current, duration, target, playing, allow_seek);
    match decision {
        SyncDecision::Apply { playing, seek } if calibration_pending && allow_seek
            && current.is_finite() && duration.is_finite() && duration > 0.0
            && target.is_finite() && (0.0..1.0e9).contains(&target) && target <= duration =>
            SyncDecision::Apply { playing, seek: seek || (current - target).abs() > 0.001 },
        other => other,
    }
}

/// Mode 2 is a revision-tagged explicit paused seek, not drift correction.
pub fn decide_with_seek_mode(current: f64, duration: f64, target: f64, playing: bool, mode: i32, pending: bool) -> SyncDecision {
    if mode == 2 && !playing && duration.is_finite() && duration > 0.0
        && (0.0..1.0e9).contains(&target) && target <= duration {
        return SyncDecision::Apply { playing: false, seek: true };
    }
    decide_calibrated(current, duration, target, playing, mode == 1, pending)
}

pub fn decide(
    current: f64,
    duration: f64,
    target: f64,
    playing: bool,
    allow_seek: bool,
) -> SyncDecision {
    // A stop request must not depend on usable progress or duration metadata.
    // Stale-server and invalid-clock handling rely on this fail-safe path.
    if !playing {
        let seek = allow_seek
            && current.is_finite()
            && duration.is_finite()
            && duration > 0.0
            && target.is_finite()
            && (0.0..1.0e9).contains(&target)
            && target <= duration
            && (current - target).abs() > 0.5;
        return SyncDecision::Apply { playing, seek };
    }
    if !current.is_finite()
        || !duration.is_finite()
        || !target.is_finite()
        || duration <= 0.0
        || !(0.0..1.0e9).contains(&target)
        || target > duration
    {
        return SyncDecision::Wait;
    }
    SyncDecision::Apply {
        playing,
        seek: allow_seek && (current - target).abs() > 0.5,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn explicit_paused_seek_bypasses_deadband_but_rejects_bad_target() {
        assert_eq!(decide_with_seek_mode(5.0, 30.0, 5.1, false, 2, false), SyncDecision::Apply { playing: false, seek: true });
        assert_eq!(decide_with_seek_mode(5.0, 30.0, 5.1, false, 1, false), SyncDecision::Apply { playing: false, seek: false });
        assert_eq!(decide_with_seek_mode(5.0, 30.0, 31.0, false, 2, false), SyncDecision::Apply { playing: false, seek: false });
        assert_eq!(decide_with_seek_mode(5.0, 30.0, 9.0, true, 2, false), SyncDecision::Apply { playing: true, seek: false });
    }

    #[test]
    fn direction_is_explicit_and_rejects_nonfinite_values() {
        assert_eq!(seek_direction(20.6, 20.0), "backward");
        assert_eq!(seek_direction(19.4, 20.0), "forward");
        assert_eq!(seek_direction(20.0, 20.0), "none");
        assert_eq!(seek_direction(f64::NAN, 20.0), "unknown");
    }

    #[test]
    fn calibration_updates_local_target_and_respects_seek_gate() {
        assert_eq!(calibrated_target(12.0, 10), 12.01);
        assert_eq!(calibrated_target(0.0, -10), 0.0);
        assert!(calibrated_target(f64::NAN, 10).is_nan());
        assert_eq!(decide_calibrated(12.0, 30.0, 12.01, true, false, true), SyncDecision::Apply { playing: true, seek: false });
        assert_eq!(decide_calibrated(12.0, 30.0, 12.01, true, true, true), SyncDecision::Apply { playing: true, seek: true });
        assert_eq!(decide_calibrated(12.0, 30.0, 12.01, true, true, false), SyncDecision::Apply { playing: true, seek: false });
        assert_eq!(decide_calibrated(12.0, 0.0, 12.01, false, true, true), SyncDecision::Apply { playing: false, seek: false });
    }

    #[test]
    fn rejects_invalid_positions_and_unknown_duration() {
        for (c, d, t) in [
            (0.0, 0.0, 1.0),
            (0.0, 10.0, 11.0),
            (0.0, 10.0, f64::NAN),
            (f64::NAN, 10.0, 1.0),
        ] {
            assert_eq!(decide(c, d, t, true, true), SyncDecision::Wait);
        }
    }

    #[test]
    fn threshold_and_seek_gate_are_conservative() {
        assert_eq!(
            decide(1.0, 10.0, 1.5, true, true),
            SyncDecision::Apply {
                playing: true,
                seek: false
            }
        );
        assert_eq!(
            decide(1.0, 10.0, 1.51, true, true),
            SyncDecision::Apply {
                playing: true,
                seek: true
            }
        );
        assert_eq!(
            decide(1.0, 10.0, 5.0, false, false),
            SyncDecision::Apply {
                playing: false,
                seek: false
            }
        );
    }

    #[test]
    fn ahead_progress_requests_backward_seek_only_when_gate_is_open() {
        assert_eq!(decide(20.6, 60.0, 20.0, true, true),
            SyncDecision::Apply { playing: true, seek: true });
        assert_eq!(decide(20.6, 60.0, 20.0, true, false),
            SyncDecision::Apply { playing: true, seek: false });
        assert_eq!(decide(19.4, 60.0, 20.0, true, true),
            SyncDecision::Apply { playing: true, seek: true });
    }

    #[test]
    fn pause_is_not_blocked_by_unavailable_or_out_of_range_progress() {
        for (current, duration, target) in [
            (0.0, 0.0, 1.0),
            (f64::NAN, 10.0, 1.0),
            (1.0, 10.0, 11.0),
            (1.0, 10.0, f64::NAN),
        ] {
            assert_eq!(
                decide(current, duration, target, false, true),
                SyncDecision::Apply { playing: false, seek: false }
            );
        }
    }
}
