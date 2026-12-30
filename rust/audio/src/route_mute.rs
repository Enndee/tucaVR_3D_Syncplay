//! Internal callback gate. Confirmation means a callback produced zero samples,
//! not that Android's hardware buffers or speakers have become silent.
use std::sync::atomic::{AtomicBool, AtomicI32, AtomicU64, Ordering};
use std::sync::{Arc, Mutex, OnceLock};

/// Process-wide gate: a replacement output must inherit an outstanding mute.
/// This is deliberately not a remote-control interface.
pub fn shared_route_mute() -> Arc<RouteMute> {
    static GATE: OnceLock<Arc<RouteMute>> = OnceLock::new();
    GATE.get_or_init(|| Arc::new(RouteMute::default())).clone()
}

#[derive(Default)]
struct Lease {
    last_epoch: u64,
    active: Option<(u64, String, String)>,
    valid: bool,
    output_seen: bool,
}

/// Safe, non-sensitive failure categories for a paused live-route arm.
/// Values are returned to Kotlin for diagnostics; none contain route identity.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
#[repr(i32)]
pub enum CurrentOutputArmStatus {
    Ready = 1,
    LeaseLockPoisoned = 20,
    ExistingLeaseInvalid = 21,
    OutputUnavailable = 22,
    OutputNotEligible = 23,
    LeaseBusyOrEpochStale = 24,
    EmptyBinding = 25,
    RevisionExhausted = 26,
}

pub const DEFAULT_LOCAL_DELAY_MS: i32 = -30;

pub struct RouteMute {
    // Zero means normal output. Nonzero remains muted even after invalidation;
    // teardown must explicitly release only after the remote receiver is stopped.
    gate: AtomicU64,
    confirmed: AtomicU64,
    output_generation: AtomicU64,
    revision: AtomicU64,
    eligible_output: AtomicU64,
    // Secret-free one-shot reason, consumed by the sender's background worker.
    invalidation_reason: AtomicU64,
    // False by default: user controls headset muting manually via hardware volume.
    // Lease/epoch/callback confirmation fencing remains fully active either way.
    mute_samples: AtomicBool,
    // Per-headset live audio+video presentation offset relative to Denon speakers (-500..+500 ms).
    // Positive advances Quest local headphones + picture ahead of Denon (= Denon sounds later).
    local_delay_ms: AtomicI32,
    // 0 = normal, 1 = active auto-calib (emit orthogonal 6->1 kHz down-chirp), 2 = passive auto-calib (silence).
    auto_calib_mode: AtomicI32,
    lease: Mutex<Lease>,
}

impl Default for RouteMute {
    fn default() -> Self {
        Self {
            gate: AtomicU64::new(0),
            confirmed: AtomicU64::new(0),
            output_generation: AtomicU64::new(0),
            revision: AtomicU64::new(0),
            eligible_output: AtomicU64::new(0),
            invalidation_reason: AtomicU64::new(0),
            mute_samples: AtomicBool::new(false),
            local_delay_ms: AtomicI32::new(DEFAULT_LOCAL_DELAY_MS),
            auto_calib_mode: AtomicI32::new(0),
            lease: Mutex::new(Lease::default()),
        }
    }
}

impl RouteMute {
    /// `source` must come from the authenticated control session, not the UI.
    /// This API does not authenticate it. No tokens should be passed or logged.
    pub fn prepare(&self, epoch: u64, session: &str, source: &str) -> bool {
        let Ok(mut lease) = self.lease.lock() else { return false };
        if source.is_empty() || session.is_empty() || epoch == 0 || epoch <= lease.last_epoch {
            return false;
        }
        let Some(revision) = self.revision.load(Ordering::SeqCst).checked_add(1) else { return false };
        self.revision.store(revision, Ordering::SeqCst);
        lease.last_epoch = epoch;
        lease.active = Some((epoch, session.to_owned(), source.to_owned()));
        lease.valid = true;
        self.invalidation_reason.store(0, Ordering::SeqCst);
        lease.output_seen = false;
        self.eligible_output.store(0, Ordering::SeqCst);
        self.confirmed.store(0, Ordering::SeqCst);
        self.gate.store(epoch, Ordering::SeqCst);
        true
    }

    /// Prepare against an already registered output after a completed paused
    /// seek. A subsequent flush/replacement still revokes this lease.
    pub fn prepare_current_output(&self, epoch: u64, session: &str, source: &str) -> bool {
        self.prepare_current_output_status(epoch, session, source) == CurrentOutputArmStatus::Ready
    }

    /// Like `prepare_current_output`, but preserves a safe failure category for
    /// the opt-in route diagnostics. Keep the bool wrapper for existing callers.
    pub fn prepare_current_output_status(
        &self,
        epoch: u64,
        session: &str,
        source: &str,
    ) -> CurrentOutputArmStatus {
        let Ok(mut lease) = self.lease.lock() else {
            return CurrentOutputArmStatus::LeaseLockPoisoned;
        };
        let output = self.output_generation.load(Ordering::SeqCst);
        // The leader arms before attaching its sender. Attaching the same
        // binding must not reset confirmation or revive an invalidated lease.
        if lease.active.as_ref().map_or(false, |(e, s, src)|
            *e == epoch && s == session && src == source) {
            if !lease.valid {
                return CurrentOutputArmStatus::ExistingLeaseInvalid;
            }
            if output == 0 {
                return CurrentOutputArmStatus::OutputUnavailable;
            }
            if self.eligible_output.load(Ordering::SeqCst) != output {
                return CurrentOutputArmStatus::OutputNotEligible;
            }
            return CurrentOutputArmStatus::Ready;
        }
        if output == 0 {
            return CurrentOutputArmStatus::OutputUnavailable;
        }
        if epoch == 0 || epoch <= lease.last_epoch {
            return CurrentOutputArmStatus::LeaseBusyOrEpochStale;
        }
        if session.is_empty() || source.is_empty() {
            return CurrentOutputArmStatus::EmptyBinding;
        }
        let Some(revision) = self.revision.load(Ordering::SeqCst).checked_add(1) else {
            return CurrentOutputArmStatus::RevisionExhausted;
        };
        self.revision.store(revision, Ordering::SeqCst);
        // A strictly newer authenticated server epoch fences any lease left
        // behind by a server restart or a failed teardown. Rebind the lease
        // without ever clearing the sample gate; the new route must still
        // obtain fresh mute/attach acknowledgements before it can play.
        lease.last_epoch = epoch;
        lease.active = Some((epoch, session.to_owned(), source.to_owned()));
        lease.valid = true;
        self.invalidation_reason.store(0, Ordering::SeqCst);
        lease.output_seen = true;
        self.eligible_output.store(output, Ordering::SeqCst);
        self.confirmed.store(0, Ordering::SeqCst);
        self.gate.store(epoch, Ordering::SeqCst);
        CurrentOutputArmStatus::Ready
    }

    /// Register before opening an output. The first output consumes a pre-open
    /// lease; replacement outputs stay muted but revoke authorization.
    pub fn register_output(&self) -> u64 {
        let Ok(mut lease) = self.lease.lock() else { return 0 };
        if lease.active.is_some() {
            if lease.output_seen {
                lease.valid = false;
                let _ = self.invalidation_reason.compare_exchange(0, 1, Ordering::SeqCst, Ordering::SeqCst);
            }
            lease.output_seen = true;
        }
        self.confirmed.store(0, Ordering::SeqCst);
        let Some(revision) = self.revision.load(Ordering::SeqCst).checked_add(1) else {
            lease.valid = false;
            return 0;
        };
        self.revision.store(revision, Ordering::SeqCst);
        // Never wrap back to a previously valid callback generation.
        let generation = self.output_generation.load(Ordering::SeqCst);
        let Some(next) = generation.checked_add(1) else {
            lease.valid = false;
            return 0;
        };
        self.output_generation.store(next, Ordering::SeqCst);
        self.eligible_output.store(next, Ordering::SeqCst);
        next
    }

    /// Enable or disable zeroing of headset PCM samples during a live route.
    /// Defaults to false so hardware volume controls headset loudness directly.
    pub fn set_mute_samples(&self, enabled: bool) {
        self.mute_samples.store(enabled, Ordering::Relaxed);
    }

    pub fn mute_samples(&self) -> bool {
        self.mute_samples.load(Ordering::Relaxed)
    }

    pub fn set_local_delay_ms(&self, ms: i32) {
        self.local_delay_ms.store(ms.clamp(-500, 500), Ordering::Relaxed);
    }

    pub fn local_delay_ms(&self) -> i32 {
        self.local_delay_ms.load(Ordering::Relaxed)
    }

    pub fn set_auto_calib_mode(&self, mode: i32) {
        self.auto_calib_mode.store(mode.clamp(0, 2), Ordering::Relaxed);
    }

    pub fn auto_calib_mode(&self) -> i32 {
        self.auto_calib_mode.load(Ordering::Relaxed)
    }

    /// Real-time callback only: confirm the active lease, and zero samples only
    /// when local sample muting is explicitly enabled.
    pub fn silence(&self, generation: u64, samples: &mut [f32]) {
        let epoch = self.gate.load(Ordering::SeqCst);
        let revision = self.revision.load(Ordering::SeqCst);
        if epoch != 0 && !samples.is_empty() {
            // Active Auto Calibrate (mode 1) must emit its down-chirp on the headset
            // speaker even if "Mute headset during AVR" is enabled. Lease confirmation
            // fencing below remains active in all modes.
            if self.mute_samples.load(Ordering::Relaxed)
                && self.auto_calib_mode.load(Ordering::Relaxed) != 1
            {
                samples.fill(0.0);
            }
            // A stale callback cannot confirm a replacement lease.
            if generation != 0 && self.gate.load(Ordering::SeqCst) == epoch
                && self.output_generation.load(Ordering::SeqCst) == generation
                && self.eligible_output.load(Ordering::SeqCst) == generation {
                self.confirmed.store(revision, Ordering::SeqCst);
            }
        }
    }

    pub fn confirmed(&self, epoch: u64, session: &str, source: &str) -> bool {
        let Ok(lease) = self.lease.lock() else { return false };
        lease.valid && lease.active.as_ref().map_or(false, |(e, sid, s)| *e == epoch && sid == session && s == source)
            && self.gate.load(Ordering::SeqCst) == epoch
            && self.output_generation.load(Ordering::SeqCst) != 0
            && self.confirmed.load(Ordering::SeqCst) == self.revision.load(Ordering::SeqCst)
    }

    pub fn armed(&self, epoch: u64, session: &str, source: &str) -> bool {
        let Ok(lease) = self.lease.lock() else { return false };
        lease.valid && lease.active.as_ref().map_or(false, |(e, sid, s)| *e == epoch && sid == session && s == source)
            && self.eligible_output.load(Ordering::SeqCst) != 0
            && self.eligible_output.load(Ordering::SeqCst) == self.output_generation.load(Ordering::SeqCst)
    }

    /// True only while a valid mute lease actively protects the current output.
    pub fn is_armed_any(&self) -> bool {
        let Ok(lease) = self.lease.lock() else { return false };
        let output = self.output_generation.load(Ordering::SeqCst);
        lease.valid
            && lease.active.is_some()
            && output != 0
            && self.eligible_output.load(Ordering::SeqCst) == output
            && self.gate.load(Ordering::SeqCst) != 0
    }

    /// Revokes confirmation but deliberately keeps muting. Safe on pause,
    /// seek, disconnect or failure; remote output must stop before release.
    pub fn invalidate(&self) {
        self.invalidate_reason(5);
    }

    /// `reason` is a fixed local diagnostic code, not a remote identity.
    pub fn invalidate_reason(&self, reason: u64) {
        if let Ok(mut lease) = self.lease.lock() { lease.valid = false; }
        if self.gate.load(Ordering::SeqCst) != 0 {
            let _ = self.invalidation_reason.compare_exchange(0, reason, Ordering::SeqCst, Ordering::SeqCst);
        }
        self.confirmed.store(0, Ordering::SeqCst);
    }

    pub fn invalidation_reason(&self) -> u64 { self.invalidation_reason.load(Ordering::SeqCst) }

    /// Caller must have synchronously stopped the remote route first. Stale or
    /// wrong-source releases cannot unmute a different lease.
    pub fn release_after_remote_stop(&self, epoch: u64, session: &str, source: &str) -> bool {
        let Ok(mut lease) = self.lease.lock() else { return false };
        if !lease.active.as_ref().map_or(false, |(e, sid, s)| *e == epoch && sid == session && s == source) {
            return false;
        }
        lease.valid = false;
        self.confirmed.store(0, Ordering::SeqCst);
        self.gate.store(0, Ordering::SeqCst);
        lease.active = None;
        true
    }
}

// Interleaved 3-chirp layout (total 2.56 s):
//   - Denon 5.1 up-chirps (1 -> 6 kHz, 120 ms): [0.35, 0.95, 1.55] s
//   - Quest strap down-chirps (6 -> 1 kHz, 120 ms): [0.65, 1.25, 1.85] s (+300 ms offset, zero overlap!)
pub const AUTO_CALIB_PULSE_TIMES_SEC: [f64; 3] = [0.65, 1.25, 1.85];
pub const AUTO_CALIB_CHIRP_DURATION_SEC: f64 = 0.120;

/// Synthesize a sample of the orthogonal 6 kHz -> 1 kHz Hann-windowed down-chirp
/// at timeline timestamp `t_sec` so it is sample-locked to the live Oboe output.
pub fn auto_calib_downchirp_sample(t_sec: f64) -> f32 {
    if !t_sec.is_finite() || t_sec < 0.0 {
        return 0.0;
    }
    let f0 = 6000.0_f64;
    let f1 = 1000.0_f64;
    let dur = AUTO_CALIB_CHIRP_DURATION_SEC;
    let k = (f1 - f0) / dur;
    let amp = 0.65_f64; // ~-3.7 dBFS so Quest strap speakers register cleanly on mic even at mid volume
    for &start in &AUTO_CALIB_PULSE_TIMES_SEC {
        let dt = t_sec - start;
        if dt >= 0.0 && dt < dur {
            let win = 0.5 * (1.0 - (2.0 * std::f64::consts::PI * dt / dur).cos());
            let phase = 2.0 * std::f64::consts::PI * (f0 * dt + 0.5 * k * dt * dt);
            return (amp * win * phase.sin()) as f32;
        }
    }
    0.0
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn first_invalidation_reason_is_preserved_and_reset_for_new_lease() {
        let gate = RouteMute::default();
        let output = gate.register_output();
        assert!(gate.prepare_current_output(1, "s", "a"));
        gate.silence(output, &mut [1.0]);
        gate.invalidate_reason(3);
        gate.invalidate_reason(2);
        assert_eq!(gate.invalidation_reason(), 3);
        assert!(!gate.confirmed(1, "s", "a"));
        assert!(gate.release_after_remote_stop(1, "s", "a"));
        assert!(gate.prepare_current_output(2, "s", "a"));
        assert_eq!(gate.invalidation_reason(), 0);
        gate.register_output();
        assert_eq!(gate.invalidation_reason(), 1);
    }

    #[test]
    fn post_seek_prepare_binds_existing_output_and_replacement_revokes() {
        let gate = RouteMute::default();
        assert!(!gate.prepare_current_output(1, "s", "a"));
        let output = gate.register_output();
        assert!(gate.prepare_current_output(1, "s", "a"));
        assert!(!gate.confirmed(1, "s", "a"));
        gate.silence(output, &mut [1.0]);
        assert!(gate.confirmed(1, "s", "a"));
        gate.register_output();
        assert!(!gate.confirmed(1, "s", "a"));
    }

    #[test]
    fn manual_volume_mode_preserves_samples_while_confirming_lease() {
        let gate = RouteMute::default();
        assert!(!gate.mute_samples());
        assert!(gate.prepare(5, "session-m", "source-m"));
        let output = gate.register_output();
        let mut samples = [0.42, -0.25];
        gate.silence(output, &mut samples);
        assert_eq!(samples, [0.42, -0.25]);
        assert!(gate.confirmed(5, "session-m", "source-m"));
        gate.set_mute_samples(true);
        gate.silence(output, &mut samples);
        assert_eq!(samples, [0.0, 0.0]);
    }

    #[test]
    fn active_auto_calib_chirp_bypasses_local_avr_mute_while_confirming() {
        let gate = RouteMute::default();
        gate.set_mute_samples(true);
        assert!(gate.prepare(11, "session-c", "source-c"));
        let output = gate.register_output();
        // Active calibration headset (mode 1) must still emit its chirp samples.
        gate.set_auto_calib_mode(1);
        let mut chirp = [0.35, -0.35];
        gate.silence(output, &mut chirp);
        assert_eq!(chirp, [0.35, -0.35]);
        assert!(gate.confirmed(11, "session-c", "source-c"));
        // Passive headset (mode 2) and normal mode (0) stay muted.
        gate.set_auto_calib_mode(2);
        let mut passive = [0.35, -0.35];
        gate.silence(output, &mut passive);
        assert_eq!(passive, [0.0, 0.0]);
        gate.set_auto_calib_mode(0);
        let mut normal = [0.35, -0.35];
        gate.silence(output, &mut normal);
        assert_eq!(normal, [0.0, 0.0]);
    }

    #[test]
    fn actual_samples_are_zeroed_and_confirmation_is_bound() {
        let gate = RouteMute::default();
        gate.set_mute_samples(true);
        assert!(gate.prepare(9, "session-a", "source-a"));
        let output = gate.register_output();
        assert!(!gate.confirmed(9, "session-a", "source-a"));
        gate.silence(output, &mut []);
        assert!(!gate.confirmed(9, "session-a", "source-a"));
        let mut samples = [1.0, -1.0, f32::NAN];
        gate.silence(output, &mut samples);
        assert_eq!(samples, [0.0; 3]);
        assert!(gate.confirmed(9, "session-a", "source-a"));
        assert!(!gate.confirmed(8, "session-a", "source-a"));
        assert!(!gate.confirmed(9, "session-b", "source-a"));
        assert!(!gate.confirmed(9, "session-a", "source-b"));
    }

    #[test]
    fn invalidation_keeps_mute_until_bound_release_and_fences_epochs() {
        let gate = RouteMute::default();
        gate.set_mute_samples(true);
        assert!(gate.prepare(1, "s", "a"));
        let output = gate.register_output();
        gate.silence(output, &mut [1.0]);
        gate.invalidate();
        assert!(!gate.confirmed(1, "s", "a"));
        assert!(!gate.release_after_remote_stop(1, "s", "b"));
        assert!(!gate.release_after_remote_stop(1, "other", "a"));
        let mut samples = [0.75]; gate.silence(output, &mut samples);
        assert_eq!(samples, [0.0]);
        assert!(gate.release_after_remote_stop(1, "s", "a"));
        assert!(!gate.prepare(1, "s", "a"));
        assert!(gate.prepare(2, "s", "b"));
        assert!(!gate.confirmed(2, "s", "b"));
        assert!(!gate.release_after_remote_stop(1, "s", "a"));
    }

    #[test]
    fn normal_output_is_untouched() {
        let gate = RouteMute::default();
        assert!(!gate.is_armed_any());
        assert!(!gate.prepare(0, "s", "a"));
        assert!(!gate.prepare(1, "s", ""));
        assert!(!gate.prepare(1, "", "a"));
        assert!(!gate.is_armed_any());
        let mut samples = [0.5, -0.5]; gate.silence(0, &mut samples);
        assert_eq!(samples, [0.5, -0.5]);
    }

    #[test]
    fn is_armed_any_reflects_valid_current_output_lease_only() {
        let gate = RouteMute::default();
        assert!(!gate.is_armed_any());
        gate.register_output();
        assert!(!gate.is_armed_any());
        assert!(gate.prepare_current_output(10, "session", "source"));
        assert!(gate.is_armed_any());
        gate.invalidate();
        assert!(!gate.is_armed_any());
        assert!(gate.release_after_remote_stop(10, "session", "source"));
        assert!(!gate.is_armed_any());
    }

    #[test]
    fn prearmed_sender_attach_is_idempotent_but_never_revives_invalidated_gate() {
        let gate = RouteMute::default();
        let output = gate.register_output();
        assert!(gate.prepare_current_output(1, "session", "source"));
        assert!(gate.armed(1, "session", "source"));
        assert!(!gate.armed(1, "session", "other"));
        assert!(!gate.confirmed(1, "session", "source"));
        gate.silence(output, &mut [1.0]);
        assert!(gate.prepare_current_output(1, "session", "source"));
        assert!(gate.confirmed(1, "session", "source"));
        assert!(!gate.prepare_current_output(1, "other", "source"));
        gate.invalidate();
        assert!(!gate.armed(1, "session", "source"));
        assert!(!gate.prepare_current_output(1, "session", "source"));
        assert!(!gate.confirmed(1, "session", "source"));
    }

    #[test]
    fn current_output_arm_status_distinguishes_missing_output_and_invalid_lease() {
        let gate = RouteMute::default();
        assert_eq!(
            gate.prepare_current_output_status(1, "session", "source"),
            CurrentOutputArmStatus::OutputUnavailable,
        );

        gate.register_output();
        assert_eq!(
            gate.prepare_current_output_status(1, "session", "source"),
            CurrentOutputArmStatus::Ready,
        );

        gate.invalidate();
        assert_eq!(
            gate.prepare_current_output_status(1, "session", "source"),
            CurrentOutputArmStatus::ExistingLeaseInvalid,
        );
    }

    #[test]
    fn newer_route_rebinds_stale_active_lease_without_unmuting() {
        let gate = RouteMute::default();
        gate.set_mute_samples(true);
        let output = gate.register_output();
        assert_eq!(gate.prepare_current_output_status(41, "old-session", "source"),
                   CurrentOutputArmStatus::Ready);
        let mut old_samples = [0.25, -0.5];
        gate.silence(output, &mut old_samples);
        assert_eq!(old_samples, [0.0; 2]);

        assert_eq!(gate.prepare_current_output_status(9_000_000_000, "new-session", "source"),
                   CurrentOutputArmStatus::Ready);
        assert!(!gate.release_after_remote_stop(41, "old-session", "source"));
        assert!(gate.armed(9_000_000_000, "new-session", "source"));
        assert!(!gate.confirmed(9_000_000_000, "new-session", "source"));
        let mut new_samples = [1.0, -1.0];
        gate.silence(output, &mut new_samples);
        assert_eq!(new_samples, [0.0; 2]);
        assert!(gate.confirmed(9_000_000_000, "new-session", "source"));
        assert!(gate.release_after_remote_stop(9_000_000_000, "new-session", "source"));
    }

    #[test]
    fn stale_or_reused_epoch_cannot_rebind_active_lease() {
        let gate = RouteMute::default();
        gate.register_output();
        assert_eq!(gate.prepare_current_output_status(41, "old-session", "source"),
                   CurrentOutputArmStatus::Ready);
        assert_eq!(gate.prepare_current_output_status(41, "new-session", "source"),
                   CurrentOutputArmStatus::LeaseBusyOrEpochStale);
        assert_eq!(gate.prepare_current_output_status(40, "new-session", "source"),
                   CurrentOutputArmStatus::LeaseBusyOrEpochStale);
        assert!(gate.armed(41, "old-session", "source"));
        assert!(!gate.armed(41, "new-session", "source"));
    }

    #[test]
    fn shared_gate_survives_output_recreation_and_revokes_confirmation() {
        let old_output = RouteMute::default();
        old_output.set_mute_samples(true);
        assert!(old_output.prepare(8123, "session", "recreation-test"));
        let old_generation = old_output.register_output();
        old_output.silence(old_generation, &mut [1.0]);
        assert!(old_output.confirmed(8123, "session", "recreation-test"));
        let new_generation = old_output.register_output();
        old_output.silence(old_generation, &mut [1.0]);
        let mut samples = [0.5, -0.5];
        old_output.silence(new_generation, &mut samples);
        assert_eq!(samples, [0.0; 2]);
        assert!(!old_output.confirmed(8123, "session", "recreation-test"));
        assert!(old_output.release_after_remote_stop(8123, "session", "recreation-test"));
    }

    #[test]
    fn old_output_cannot_confirm_preopen_or_new_lease() {
        let gate = RouteMute::default();
        let old = gate.register_output();
        assert!(gate.prepare(1, "s", "a"));
        gate.silence(old, &mut [1.0]);
        assert!(!gate.confirmed(1, "s", "a"));
        let current = gate.register_output();
        gate.silence(old, &mut [1.0]);
        assert!(!gate.confirmed(1, "s", "a"));
        gate.silence(current, &mut [1.0]);
        assert!(gate.confirmed(1, "s", "a"));
        assert!(gate.release_after_remote_stop(1, "s", "a"));
        assert!(gate.prepare(2, "s", "a"));
        gate.silence(current, &mut [1.0]);
        assert!(!gate.confirmed(2, "s", "a"));
    }
}
