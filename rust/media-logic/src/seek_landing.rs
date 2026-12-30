//! Correlates a decoded frame with one explicitly submitted seek, not presentation.
pub const STATUS_REQUEST_ACTIVE: u32 = 1 << 0;
pub const STATUS_EPOCH_BOUND: u32 = 1 << 1;
pub const STATUS_VIDEO_CANDIDATE: u32 = 1 << 2;
pub const STATUS_AUDIO_RESET: u32 = 1 << 3;
pub const STATUS_SEALED: u32 = 1 << 4;
#[derive(Default)]
pub struct SeekLanding {
    request: Option<(u64, f64)>,
    landed: Option<(u64, f64)>,
    serial: u64,
    epoch: Option<u64>,
    audio_reset: bool,
    sealed: bool,
    max_request_id: u64,
}

impl SeekLanding {
    /// Call under the same running -> landing lock order as `terminate`.
    /// IDs strictly increase during this controller's lifetime, including across
    /// cancellations and playback generations. Delayed older submissions fail closed.
    pub fn begin_unique(&mut self, id: u64, target: f64) -> Option<u64> {
        if id == 0 || id <= self.max_request_id { return None; }
        self.max_request_id = id;
        Some(self.begin(id, target))
    }
    /// Fatal worker failures serialize against submission and result polling.
    pub fn terminate(running: &std::sync::Mutex<bool>, landing: &std::sync::Mutex<Self>) {
        let mut running = running.lock().unwrap();
        let mut landing = landing.lock().unwrap();
        *running = false;
        landing.cancel();
    }
    pub fn begin(&mut self, id: u64, target: f64) -> u64 {
        self.serial = self.serial.checked_add(1).expect("seek submission counter exhausted");
        self.request = Some((id, target));
        self.landed = None;
        self.epoch = None;
        self.audio_reset = false;
        self.sealed = false;
        self.serial
    }
    pub fn cancel(&mut self) { self.request = None; self.landed = None; self.epoch = None; self.audio_reset = false; self.sealed = false; }
    pub fn cancel_epoch(&mut self, epoch: u64) {
        if self.epoch == Some(epoch) { self.cancel(); }
    }
    pub fn bind(&mut self, serial: u64, epoch: u64) {
        if self.serial == serial && self.request.is_some() { self.epoch = Some(epoch); }
    }
    pub fn reset_audio(&mut self, epoch: u64) {
        if self.epoch == Some(epoch) { self.audio_reset = true; }
    }
    /// Record the audio worker's reset and immediately settle the paused seek
    /// if the video candidate arrived first. This callback must not depend on
    /// another demux read to revisit the landing state.
    pub fn reset_audio_and_update(&mut self, epoch: u64, playing: bool) -> bool {
        self.reset_audio(epoch);
        self.update_for_play_state(epoch, playing, false)
    }
    pub fn seal(&mut self, epoch: u64) {
        if self.epoch == Some(epoch) && self.landed.is_some() && self.audio_reset { self.sealed = true; }
    }
    pub fn candidate_ready(&self, epoch: u64) -> bool {
        self.epoch == Some(epoch) && self.audio_reset && self.landed.is_some()
    }
    /// Caller holds the play-state mutex while applying this decision.
    pub fn update_for_play_state(&mut self, epoch: u64, playing: bool, sealed: bool) -> bool {
        if sealed { return true; }
        if playing {
            self.cancel_epoch(epoch);
            false
        } else if self.candidate_ready(epoch) {
            self.seal(epoch);
            true
        } else {
            false
        }
    }
    pub fn land(&mut self, epoch: u64, id: u64, target: f64, pts: f64) {
        if self.epoch == Some(epoch) && self.request == Some((id, target)) && pts.is_finite() && pts >= target && pts <= target + 2.0 {
            self.landed = Some((id, pts));
        }
    }
    /// Record the video candidate and immediately settle the paused seek if
    /// audio reset arrived first.
    pub fn land_and_update(&mut self, epoch: u64, id: u64, target: f64, pts: f64, playing: bool) -> bool {
        self.land(epoch, id, target, pts);
        self.update_for_play_state(epoch, playing, false)
    }
    pub fn result(&self, id: u64) -> Option<f64> {
        if !self.audio_reset || !self.sealed { return None; }
        self.landed.filter(|(request, _)| *request == id).map(|(_, pts)| pts)
    }
    /// Credential-free gate snapshot for diagnosing a paused bootstrap seek.
    /// Bits describe only the supplied request; no IDs, targets, or media data escape.
    pub fn status(&self, id: u64) -> u32 {
        if self.request.map(|(request, _)| request) != Some(id) { return 0; }
        let mut status = STATUS_REQUEST_ACTIVE;
        if self.epoch.is_some() { status |= STATUS_EPOCH_BOUND; }
        if self.landed.map(|(request, _)| request) == Some(id) { status |= STATUS_VIDEO_CANDIDATE; }
        if self.audio_reset { status |= STATUS_AUDIO_RESET; }
        if self.sealed { status |= STATUS_SEALED; }
        status
    }
}

/// FIFO owned by demux. Overflow is terminal until explicitly cleared.
pub struct AudioPrefix<T> {
    packets: std::collections::VecDeque<(T, usize)>,
    bytes: usize,
    packet_limit: usize,
    byte_limit: usize,
    failed: bool,
}

/// Result of one nonblocking prefix handoff attempt. `Full` returns ownership.
pub enum HandoffSend<T> { Sent, Full(T), Disconnected(T) }
#[derive(Debug, PartialEq, Eq)]
pub enum HandoffStep { Empty, Paused, Sent, Full, Disconnected }

impl<T> AudioPrefix<T> {
    pub fn new(packet_limit: usize, byte_limit: usize) -> Self {
        Self { packets: Default::default(), bytes: 0, packet_limit, byte_limit, failed: false }
    }
    pub fn push(&mut self, value: T, bytes: usize) -> bool {
        if self.failed || self.packets.len() >= self.packet_limit || bytes > self.byte_limit.saturating_sub(self.bytes) {
            self.failed = true;
            return false;
        }
        self.bytes += bytes;
        self.packets.push_back((value, bytes));
        true
    }
    pub fn pop(&mut self) -> Option<(T, usize)> {
        let (item, bytes) = self.packets.pop_front()?;
        self.bytes -= bytes;
        Some((item, bytes))
    }
    /// Try at most one send; pause, full channel and disconnect preserve FIFO
    /// ownership. The caller must serialize the pause check with transitions.
    /// `allow_paused_live_export` is an explicit opt-in for the ticketed live
    /// route to hand already-landed compressed packets to its bounded sender
    /// pre-roll while the local movie remains paused.
    pub fn handoff<F>(&mut self, playing: bool, allow_paused_live_export: bool, mut send: F) -> HandoffStep
    where F: FnMut(T, usize) -> HandoffSend<T> {
        if !playing && !allow_paused_live_export { return HandoffStep::Paused; }
        if self.packets.is_empty() { return HandoffStep::Empty; }
        let (item, bytes) = self.packets.pop_front().unwrap();
        match send(item, bytes) {
            HandoffSend::Sent => { self.bytes -= bytes; HandoffStep::Sent }
            HandoffSend::Full(item) => { self.packets.push_front((item, bytes)); HandoffStep::Full }
            HandoffSend::Disconnected(item) => { self.packets.push_front((item, bytes)); HandoffStep::Disconnected }
        }
    }
    pub fn clear(&mut self) { self.packets.clear(); self.bytes = 0; self.failed = false; }
    pub fn failed(&self) -> bool { self.failed }
    pub fn fail(&mut self) { self.failed = true; }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test] fn status_reports_each_landing_gate_without_leaking_identity() {
        let mut s = SeekLanding::default();
        let serial = s.begin(42, 0.0);
        assert_eq!(s.status(42), STATUS_REQUEST_ACTIVE);
        assert_eq!(s.status(99), 0);
        s.bind(serial, 7);
        assert_eq!(s.status(42), STATUS_REQUEST_ACTIVE | STATUS_EPOCH_BOUND);
        s.land(7, 42, 0.0, 0.05);
        assert_eq!(s.status(42), STATUS_REQUEST_ACTIVE | STATUS_EPOCH_BOUND | STATUS_VIDEO_CANDIDATE);
        s.reset_audio(7);
        assert_eq!(s.status(42), STATUS_REQUEST_ACTIVE | STATUS_EPOCH_BOUND | STATUS_VIDEO_CANDIDATE | STATUS_AUDIO_RESET);
        s.seal(7);
        assert_eq!(s.status(42), STATUS_REQUEST_ACTIVE | STATUS_EPOCH_BOUND | STATUS_VIDEO_CANDIDATE | STATUS_AUDIO_RESET | STATUS_SEALED);
        s.cancel();
        assert_eq!(s.status(42), 0);
    }
    #[test] fn stale_and_early_frames_never_acknowledge() {
        let mut s = SeekLanding::default();
        s.begin(1, 10.0); let serial = s.begin(2, 10.0); s.bind(serial, 2);
        s.reset_audio(2);
        s.land(2, 1, 10.0, 10.1); s.land(2, 2, 9.0, 10.1); s.land(2, 2, 10.0, 9.9);
        assert_eq!(s.result(2), None);
        s.land(2, 2, 10.0, 10.1); s.seal(2); assert_eq!(s.result(2), Some(10.1));
        s.cancel(); assert_eq!(s.result(2), None);
    }
    #[test] fn bounded_fifo_overflow_is_terminal_until_clear() {
        let mut q = AudioPrefix::new(2, 5);
        assert!(q.push(1, 2)); assert!(q.push(2, 3));
        assert!(!q.push(3, 1)); assert!(q.failed());
        assert_eq!(q.pop(), Some((1, 2))); assert!(!q.push(4, 1));
        assert_eq!(q.pop(), Some((2, 3))); q.clear(); assert!(q.push(5, 5));
        assert!(!q.push(6, 1));
    }
    #[test] fn joint_seal_waits_for_both_and_is_epoch_fenced() {
        let mut s = SeekLanding::default();
        let serial = s.begin(9, 1.0); s.bind(serial, 4);
        s.land(4, 9, 1.0, 1.1); s.seal(4);
        assert_eq!(s.result(9), None);
        s.reset_audio(3); assert!(!s.candidate_ready(4));
        s.reset_audio(4); assert!(s.candidate_ready(4));
        s.seal(3); assert_eq!(s.result(9), None);
        s.seal(4); assert_eq!(s.result(9), Some(1.1));
        s.cancel_epoch(3); assert_eq!(s.result(9), Some(1.1));
        s.cancel_epoch(4); assert_eq!(s.result(9), None);
    }
    #[test] fn delayed_audio_reset_can_seal_after_prefix_handoff_finishes() {
        let mut s = SeekLanding::default();
        let serial = s.begin(12, 0.0);
        s.bind(serial, 6);
        assert!(!s.land_and_update(6, 12, 0.0, 0.05, false));
        assert!(s.reset_audio_and_update(6, false));
        assert_eq!(s.result(12), Some(0.05));
    }
    #[test] fn either_landing_signal_can_complete_seal_without_another_demux_iteration() {
        let mut audio_last = SeekLanding::default();
        let serial = audio_last.begin(13, 0.0);
        audio_last.bind(serial, 7);
        assert!(!audio_last.land_and_update(7, 13, 0.0, 0.05, false));
        assert!(audio_last.reset_audio_and_update(7, false));
        assert_eq!(audio_last.status(13), STATUS_REQUEST_ACTIVE | STATUS_EPOCH_BOUND |
            STATUS_VIDEO_CANDIDATE | STATUS_AUDIO_RESET | STATUS_SEALED);

        let mut video_last = SeekLanding::default();
        let serial = video_last.begin(14, 0.0);
        video_last.bind(serial, 8);
        assert!(!video_last.reset_audio_and_update(8, false));
        assert!(video_last.land_and_update(8, 14, 0.0, 0.05, false));
        assert_eq!(video_last.result(14), Some(0.05));
    }
    #[test] fn callback_update_cancels_a_candidate_if_playback_is_already_active() {
        let mut s = SeekLanding::default();
        let serial = s.begin(15, 0.0);
        s.bind(serial, 9);
        assert!(!s.reset_audio_and_update(9, false));
        assert!(!s.land_and_update(9, 15, 0.0, 0.05, true));
        assert_eq!(s.status(15), 0);
        assert_eq!(s.result(15), None);
    }
    #[test] fn reused_request_cannot_bind_old_submission_or_publish_before_seal() {
        let mut s = SeekLanding::default();
        let old = s.begin(7, 3.0);
        let new = s.begin(7, 3.0);
        s.bind(old, 1); s.reset_audio(1); s.land(1, 7, 3.0, 3.1); s.seal(1);
        assert_eq!(s.result(7), None);
        s.bind(new, 2); s.land(2, 7, 3.0, 3.1); s.reset_audio(2);
        assert_eq!(s.result(7), None);
        s.seal(2); assert_eq!(s.result(7), Some(3.1));
    }
    #[test] fn handoff_backpressure_pause_resume_and_order() {
        use std::sync::mpsc::{sync_channel, TrySendError};
        let (tx, rx) = sync_channel(300);
        let mut prefix = AudioPrefix::new(400, 400);
        for n in 0..350 { assert!(prefix.push(n, 1)); }
        let mut send = |n, _| match tx.try_send(n) {
            Ok(()) => HandoffSend::Sent,
            Err(TrySendError::Full(n)) => HandoffSend::Full(n),
            Err(TrySendError::Disconnected(n)) => HandoffSend::Disconnected(n),
        };
        for _ in 0..300 { assert_eq!(prefix.handoff(true, false, &mut send), HandoffStep::Sent); }
        assert_eq!(prefix.handoff(true, false, &mut send), HandoffStep::Full);
        for _ in 0..10 { assert_eq!(prefix.handoff(false, false, &mut send), HandoffStep::Paused); }
        let mut received: Vec<_> = rx.try_iter().collect();
        for _ in 0..50 { assert_eq!(prefix.handoff(true, false, &mut send), HandoffStep::Sent); }
        assert_eq!(prefix.handoff(true, false, &mut send), HandoffStep::Empty);
        received.extend(rx.try_iter());
        assert_eq!(received, (0..350).collect::<Vec<_>>());
    }
    #[test] fn handoff_seek_clear_and_stop_leave_no_old_packet() {
        let mut prefix = AudioPrefix::new(4, 4);
        assert!(prefix.push(1, 1)); assert!(prefix.push(2, 1));
        assert_eq!(prefix.handoff(true, false, |n, _| HandoffSend::Full(n)), HandoffStep::Full);
        // Seek/stop are processed by the owner before another handoff.
        prefix.clear();
        assert_eq!(prefix.handoff(true, false, |_, _| panic!("stale packet")), HandoffStep::Empty);
        assert!(prefix.push(3, 1));
        assert_eq!(prefix.handoff(false, false, |_, _| panic!("paused send")), HandoffStep::Paused);
        prefix.clear();
        assert_eq!(prefix.handoff(true, false, |_, _| panic!("stopped packet")), HandoffStep::Empty);
    }
    #[test] fn handoff_disconnect_preserves_head() {
        let mut prefix = AudioPrefix::new(2, 2);
        assert!(prefix.push(7, 1));
        assert_eq!(prefix.handoff(true, false, |n, _| HandoffSend::Disconnected(n)), HandoffStep::Disconnected);
        assert_eq!(prefix.pop(), Some((7, 1)));
    }
    #[test] fn empty_prefix_still_parks_if_pause_won_the_race() {
        let mut prefix = AudioPrefix::<u8>::new(2, 2);
        assert_eq!(prefix.handoff(false, false, |_, _| panic!("paused send")), HandoffStep::Paused);
        assert_eq!(prefix.handoff(true, false, |_, _| panic!("empty send")), HandoffStep::Empty);
    }

    #[test]
    fn paused_prefix_handoff_requires_live_export_opt_in() {
        let mut prefix = AudioPrefix::new(4, 4);
        assert!(prefix.push(7, 1));
        assert_eq!(prefix.handoff(false, false, |_, _| panic!("unarmed paused send")), HandoffStep::Paused);
        assert_eq!(prefix.handoff(false, true, |value, _| {
            assert_eq!(value, 7);
            HandoffSend::Sent
        }), HandoffStep::Sent);
        assert_eq!(prefix.handoff(false, true, |_, _| panic!("empty prefix")), HandoffStep::Empty);
    }
    #[test] fn play_state_decision_uses_current_state_not_previous_snapshot() {
        let mut s = SeekLanding::default();
        let serial = s.begin(7, 1.0); s.bind(serial, 5);
        s.land(5, 7, 1.0, 1.1); s.reset_audio(5);
        let stale_playing = true;
        let current_playing = false;
        assert!(stale_playing && !current_playing);
        assert!(s.update_for_play_state(5, current_playing, false));
        assert_eq!(s.result(7), Some(1.1));
        let serial = s.begin(8, 2.0); s.bind(serial, 6);
        assert!(!s.update_for_play_state(6, true, false));
        s.land(6, 8, 2.0, 2.1); s.reset_audio(6); s.seal(6);
        assert_eq!(s.result(8), None);
    }
    #[test] fn unique_ids_survive_cancel_and_reject_reuse() {
        let mut s = SeekLanding::default();
        assert!(s.begin_unique(4, 1.0).is_some());
        s.cancel();
        assert!(s.begin_unique(4, 1.0).is_none());
        assert!(s.begin_unique(3, 1.0).is_none());
        assert!(s.begin_unique(5, 1.0).is_some());
    }
    #[test] fn concurrent_failure_serializes_with_submission_and_poll() {
        use std::sync::{Arc, Barrier, Mutex};
        let running = Arc::new(Mutex::new(true));
        let landing = Arc::new(Mutex::new(SeekLanding::default()));
        let entered = Arc::new(Barrier::new(2));
        let release = Arc::new(Barrier::new(2));
        let (tx, rx) = std::sync::mpsc::channel();
        let r = running.clone(); let l = landing.clone();
        let e = entered.clone(); let b = release.clone();
        let submit = std::thread::spawn(move || {
            let running = r.lock().unwrap();
            let mut state = l.lock().unwrap();
            e.wait(); b.wait();
            let accepted = *running && state.begin_unique(1, 0.0).is_some();
            tx.send(accepted).unwrap();
        });
        entered.wait();
        let r = running.clone(); let l = landing.clone();
        let fail = std::thread::spawn(move || SeekLanding::terminate(&r, &l));
        release.wait();
        assert!(rx.recv().unwrap());
        submit.join().unwrap(); fail.join().unwrap();
        let running = running.lock().unwrap();
        let mut state = landing.lock().unwrap();
        assert!(!*running);
        assert_eq!(state.result(1), None);
        assert!(!(*running && state.begin_unique(2, 0.0).is_some()));
    }
}
