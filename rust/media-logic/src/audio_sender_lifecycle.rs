//! Small, hardware-free rules for retiring an encoded-audio sender.

use std::time::{Duration, Instant};

/// Bounded window for the first live audio callback to confirm zeroing after
/// playback transitions from a paused, armed mute gate to `playing = true`.
pub const LIVE_START_CONFIRM_GRACE: Duration = Duration::from_millis(250);

/// Export status 4 means ended and status 5 means failed/cancelled.
/// The active statuses (disabled/configured/connecting/ready) still own a tap.
pub fn is_terminal_export_status(status: u8) -> bool {
    matches!(status, 4 | 5)
}

/// Tracks the bounded transition from a paused, armed mute gate to the first
/// live output callback confirmation. Fails closed if the armed gate drops,
/// if callback confirmation does not arrive within `grace`, or if confirmation
/// is lost after having been observed.
#[derive(Debug, Default)]
pub struct LiveStartMuteGuard {
    active_since: Option<Instant>,
    confirmed_seen: bool,
}

impl LiveStartMuteGuard {
    pub fn allow(
        &mut self,
        live_prestart: bool,
        active: bool,
        armed: bool,
        confirmed: bool,
        now: Instant,
        grace: Duration,
    ) -> bool {
        if !live_prestart {
            return active && confirmed;
        }
        if !active {
            return armed;
        }
        if confirmed {
            self.confirmed_seen = true;
            return true;
        }
        if self.confirmed_seen || !armed {
            return false;
        }
        let since = *self.active_since.get_or_insert(now);
        now.saturating_duration_since(since) < grace
    }
}

#[cfg(test)]
mod tests {
    use super::{is_terminal_export_status, LiveStartMuteGuard, LIVE_START_CONFIRM_GRACE};
    use std::time::{Duration, Instant};

    #[test]
    fn only_ended_or_failed_exports_are_retirable() {
        for active in [0, 1, 2, 3] {
            assert!(!is_terminal_export_status(active));
        }
        for terminal in [4, 5] {
            assert!(is_terminal_export_status(terminal));
        }
    }

    #[test]
    fn live_start_guard_bridges_only_bounded_armed_startup_window() {
        let mut guard = LiveStartMuteGuard::default();
        let t0 = Instant::now();
        // Paused live pre-roll requires armed gate.
        assert!(guard.allow(true, false, true, false, t0, LIVE_START_CONFIRM_GRACE));
        assert!(!guard.allow(true, false, false, false, t0, LIVE_START_CONFIRM_GRACE));

        // Transition to active before first callback: allowed only while armed and within grace.
        let t1 = t0 + Duration::from_millis(10);
        assert!(guard.allow(true, true, true, false, t1, LIVE_START_CONFIRM_GRACE));
        assert!(guard.allow(
            true,
            true,
            true,
            false,
            t1 + LIVE_START_CONFIRM_GRACE - Duration::from_millis(1),
            LIVE_START_CONFIRM_GRACE,
        ));
        // Armed dropped during grace -> fail closed immediately.
        assert!(!guard.allow(
            true,
            true,
            false,
            false,
            t1 + Duration::from_millis(20),
            LIVE_START_CONFIRM_GRACE,
        ));
        // Grace expired without confirmation -> fail closed.
        assert!(!guard.allow(
            true,
            true,
            true,
            false,
            t1 + LIVE_START_CONFIRM_GRACE,
            LIVE_START_CONFIRM_GRACE,
        ));

        // Once confirmed, losing confirmation fails closed even within grace.
        let mut confirmed_guard = LiveStartMuteGuard::default();
        assert!(confirmed_guard.allow(true, true, true, false, t0, LIVE_START_CONFIRM_GRACE));
        assert!(confirmed_guard.allow(
            true,
            true,
            true,
            true,
            t0 + Duration::from_millis(5),
            LIVE_START_CONFIRM_GRACE,
        ));
        assert!(!confirmed_guard.allow(
            true,
            true,
            true,
            false,
            t0 + Duration::from_millis(10),
            LIVE_START_CONFIRM_GRACE,
        ));

        // Non-live capture still requires active && confirmed immediately.
        let mut non_live = LiveStartMuteGuard::default();
        assert!(!non_live.allow(false, true, true, false, t0, LIVE_START_CONFIRM_GRACE));
        assert!(non_live.allow(false, true, true, true, t0, LIVE_START_CONFIRM_GRACE));
    }
}
