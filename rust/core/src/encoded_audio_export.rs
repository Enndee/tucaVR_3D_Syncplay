//! Explicitly configured experimental selected-track export. The debug Activity
//! reaches this API only after private opt-in files; there is no release UI.
//! Callers must obtain informed consent for plaintext LAN.
use crate::sync::SyncManager;
use media_logic::audio_sender_pacing::{pace, Pace};
use media_logic::encoded_audio_transport::{Config, Sender, SourceIdentity};
use std::net::SocketAddr;
use std::sync::atomic::{AtomicBool, AtomicU8, AtomicU32, AtomicU64, Ordering};
use std::sync::{mpsc, Arc, Mutex};
use std::time::Duration;

#[derive(Clone)]
pub struct ExportOptions {
    pub address: SocketAddr,
    pub token: String,
    /// Exact path passed to the playback controller for this one load.
    pub expected_path: String,
    /// These must be bound by the caller to the actual loaded playback.
    pub route_epoch: u64,
    pub session: String,
    pub source: String,
    /// Present only for live host-track export; silent capture stays compatible.
    pub source_identity: Option<SourceIdentity>,
    /// Explicit consent: the destination and token are not authenticated or encrypted.
    pub allow_plaintext_lan: bool,
}

// Post-seek options cannot be consumed by a concurrent ordinary load.
static OPTIONS: Mutex<Option<(ExportOptions, bool)>> = Mutex::new(None);
static STATUS: Mutex<Option<Arc<AtomicU8>>> = Mutex::new(None);
static LIVE_PREBUFFER_ENABLED: AtomicBool = AtomicBool::new(false);

/// Bound encoded movie audio sent ahead while local playback is paused. The
/// 1.5 s prefix covers the host's 1 s presentation lead, 200 ms minimum PCM
/// priming window and 300 ms scheduling margin; the host queue is bounded at
/// 64 records. This is not permission to start playback or open the host sink.
pub(crate) use media_logic::audio_sender_pacing::LIVE_PRESTART_AHEAD_SECONDS;

pub(crate) fn paused_live_prebuffer_enabled() -> bool {
    LIVE_PREBUFFER_ENABLED.load(Ordering::Acquire)
}

/// 0 disabled, 1 configured, 2 connecting, 3 ready, 4 ended, 5 failed.
/// Ready means the receiver acknowledged its decoder reset, not audible output.
pub fn status() -> u8 { STATUS.lock().ok().and_then(|s| s.as_ref().map(|v| v.load(Ordering::Acquire))).unwrap_or(0) }

/// Affects the next playback session. None disables export. Never log token.
pub fn configure_next_session(options: Option<ExportOptions>) {
    if let Ok(mut current) = OPTIONS.lock() {
        LIVE_PREBUFFER_ENABLED.store(
            options.as_ref().map_or(false, |value| value.source_identity.is_some()),
            Ordering::Release,
        );
        if let Ok(mut status) = STATUS.lock() { *status = options.as_ref().map(|_| Arc::new(AtomicU8::new(1))); }
        *current = options.map(|value| (value, false));
    }
}

pub fn configure_post_seek(options: ExportOptions) {
    if let Ok(mut current) = OPTIONS.lock() {
        LIVE_PREBUFFER_ENABLED.store(options.source_identity.is_some(), Ordering::Release);
        if let Ok(mut status) = STATUS.lock() { *status = Some(Arc::new(AtomicU8::new(1))); }
        *current = Some((options, true));
    }
}

/// Cancel a pending or already-consumed lab configuration. Keep the output
/// muted: a local cancellation cannot establish that the remote sink is empty.
pub fn cancel_lab_session() {
    LIVE_PREBUFFER_ENABLED.store(false, Ordering::Release);
    if let Ok(mut current) = OPTIONS.lock() {
        *current = None;
        if let Ok(status) = STATUS.lock() {
            if let Some(status) = status.as_ref() { status.store(5, Ordering::Release); }
        }
        // take_options prepares the mute under the same OPTIONS lock, so a
        // concurrently opening session cannot prepare after this revocation.
        audio::route_mute::shared_route_mute().invalidate_reason(6);
    }
}

pub(crate) fn status_handle() -> Option<Arc<AtomicU8>> {
    STATUS.lock().ok()?.clone()
}

/// A timed-out or superseded attach must not revoke a newer configuration.
pub(crate) fn cancel_if_current(expected: &Arc<AtomicU8>) {
    if let Ok(mut options) = OPTIONS.lock() {
        if let Ok(status) = STATUS.lock() {
            if status.as_ref().map_or(false, |current| Arc::ptr_eq(current, expected)) {
                LIVE_PREBUFFER_ENABLED.store(false, Ordering::Release);
                *options = None;
                expected.store(5, Ordering::Release);
                audio::route_mute::shared_route_mute().invalidate_reason(7);
            }
        }
    }
}

pub(crate) fn take_options(path: &str) -> Option<(ExportOptions, Arc<AtomicU8>)> {
    let mut options = OPTIONS.lock().ok()?;
    let status = STATUS.lock().ok()?.as_ref()?.clone();
    if options.as_ref()?.1 { return None; }
    let (o, _) = options.take()?;
    // Consume even on mismatch or a failed open; never transfer to another load.
    status.store(5, Ordering::Release);
    if o.expected_path != path {
        crate::log_info!("audio_lab: load_path_mismatch");
        return None;
    }
    if !audio::route_mute::shared_route_mute().prepare(o.route_epoch, &o.session, &o.source) {
        crate::log_info!("audio_lab: mute_prepare_failed");
        return None;
    }
    crate::log_info!("audio_lab: mute_prepared");
    Some((o, status))
}

/// Consumed by the current audio thread only, after its seek flush completed.
pub(crate) fn take_post_seek_options(path: &str, expected: &Arc<AtomicU8>) -> Option<(ExportOptions, Arc<AtomicU8>)> {
    let mut options = match OPTIONS.lock() {
        Ok(options) => options,
        Err(_) => { crate::log_warn!("audio_lab: post_seek_options_lock_failed"); return None; }
    };
    let status = match STATUS.lock() {
        Ok(status) => match status.as_ref() {
            Some(status) => status.clone(),
            None => { crate::log_info!("audio_lab: post_seek_status_missing"); return None; }
        },
        Err(_) => { crate::log_warn!("audio_lab: post_seek_status_lock_failed"); return None; }
    };
    if !Arc::ptr_eq(&status, expected) {
        crate::log_info!("audio_lab: post_seek_status_stale");
        return None;
    }
    match options.as_ref() {
        Some((_, true)) => {}
        Some((_, false)) => { crate::log_info!("audio_lab: post_seek_mode_mismatch"); return None; }
        None => { crate::log_info!("audio_lab: post_seek_options_missing"); return None; }
    }
    let (o, _) = options.take()?;
    if o.expected_path != path {
        status.store(5, Ordering::Release);
        crate::log_info!("audio_lab: post_seek_path_mismatch");
        return None;
    }
    if !audio::route_mute::shared_route_mute()
        .prepare_current_output(o.route_epoch, &o.session, &o.source) {
        status.store(5, Ordering::Release);
        crate::log_info!("audio_lab: post_seek_mute_prepare_failed");
        return None;
    }
    Some((o, status))
}

/// Read only the identity for a path-matched post-seek attach. This lets the
/// next local demux load be selected before the sender is attached.
pub(crate) fn pending_post_seek_source_identity(path: &str) -> Option<SourceIdentity> {
    let options = OPTIONS.lock().ok()?;
    let (configured, post_seek) = options.as_ref()?;
    if !*post_seek || configured.expected_path != path {
        return None;
    }
    configured.source_identity.clone()
}

pub(crate) fn unsupported(status: &AtomicU8) { status.store(5, Ordering::Release); }

// Numeric, bounded and secret-free diagnostics; use the existing asynchronous
// writer rather than logging packet contents, paths, peers or credentials.
fn sender_event(value: i32) {
    media_logic::sync_diagnostics::record(media_logic::sync_diagnostics::Event::QuestAudioSender { code: 401, value });
}

fn sender_packet_counts(enqueued: u64, sent: u64) {
    media_logic::sync_diagnostics::record(media_logic::sync_diagnostics::Event::QuestAudioSender {
        code: 404, value: enqueued.min(i32::MAX as u64) as i32,
    });
    media_logic::sync_diagnostics::record(media_logic::sync_diagnostics::Event::QuestAudioSender {
        code: 405, value: sent.min(i32::MAX as u64) as i32,
    });
}

fn sender_queue_depth(queued: usize) {
    media_logic::sync_diagnostics::record(media_logic::sync_diagnostics::Event::QuestAudioSender {
        code: 406, value: queued.min(i32::MAX as usize) as i32,
    });
}

struct Packet { epoch: u64, pts: i64, dts: Option<i64>, bytes: Vec<u8> }

pub(crate) struct Tap {
    tx: mpsc::SyncSender<Packet>,
    failed: Arc<AtomicBool>,
    status: Arc<AtomicU8>,
    live_prestart: bool,
    binding: (u64, String, String),
}

impl Tap {
    /// The playback audio thread owns this tap. Retire it after its route ends
    /// or fails so a later, separately consented route can attach in the same
    /// paused playback session.
    pub(crate) fn is_terminal(&self) -> bool {
        media_logic::audio_sender_lifecycle::is_terminal_export_status(
            self.status.load(Ordering::Acquire))
    }

    /// The paused path may export a bounded pre-roll only for the exact live
    /// route whose native output mute gate is armed. This is not callback
    /// confirmation and does not authorize local speaker output.
    pub(crate) fn live_prestart_armed(&self) -> bool {
        self.live_prestart && audio::route_mute::shared_route_mute()
            .armed(self.binding.0, &self.binding.1, &self.binding.2)
    }

    pub(crate) fn start(options: ExportOptions, status: Arc<AtomicU8>, num: i32, den: i32,
        clock: Arc<SyncManager>, epoch: Arc<AtomicU64>, playing: Arc<Mutex<bool>>,
        running: Arc<Mutex<bool>>, speed: Arc<AtomicU32>) -> Option<Self> {
        let config = Config { sample_rate: 48000, channels: 6, layout: "5.1(side)".into(),
            time_base_num: num, time_base_den: den, extradata: Vec::new(), token: options.token };
        // Reject non-loopback destinations unless an explicitly consenting caller
        // supplies the opt-in. Credentials and audio have no confidentiality.
        if !options.address.ip().is_loopback() && !options.allow_plaintext_lan { unsupported(&status); return None; }
        if options.route_epoch == 0 || options.session.is_empty() || options.source.is_empty() {
            unsupported(&status); return None;
        }
        let source_identity = options.source_identity.clone();
        let live_prestart = source_identity.is_some();
        let tap_binding = (options.route_epoch, options.session.clone(), options.source.clone());
        let (tx, rx) = mpsc::sync_channel::<Packet>(64);
        let failed = Arc::new(AtomicBool::new(false));
        let worker_failed = failed.clone();
        let tap_status = status.clone();
        let generation = epoch.load(Ordering::SeqCst);
        std::thread::spawn(move || {
            let mute = audio::route_mute::shared_route_mute();
            let binding = (options.route_epoch, options.session, options.source);
            if live_prestart {
                // The exact pre-start mute gate must be armed before opening
                // the server transport. The server output latch remains closed
                // until the ticketed queue and both client plans are ready.
                while !mute.armed(binding.0, &binding.1, &binding.2) {
                    if worker_failed.load(Ordering::Acquire)
                        || !running.lock().map(|v| *v).unwrap_or(false)
                        || epoch.load(Ordering::SeqCst) != generation {
                        crate::log_info!("audio_lab: stopped_before_live_prebuffer_arm");
                        unsupported(&status); return;
                    }
                    std::thread::sleep(Duration::from_millis(10));
                }
                crate::log_info!("audio_lab: live_prestart_gate_armed");
            } else {
                // Non-live laboratory capture remains staged until playback.
                while !playing.lock().map(|v| *v).unwrap_or(false) {
                    if worker_failed.load(Ordering::Acquire)
                        || !running.lock().map(|v| *v).unwrap_or(false)
                        || epoch.load(Ordering::SeqCst) != generation {
                        crate::log_info!("audio_lab: stopped_before_play");
                        unsupported(&status); return;
                    }
                    std::thread::sleep(Duration::from_millis(10));
                }
                // Bounded callback wait, never on the decoder or Oboe callback.
                let deadline = std::time::Instant::now() + Duration::from_secs(2);
                crate::log_info!("audio_lab: waiting_for_mute_callback");
                while !mute.confirmed(binding.0, &binding.1, &binding.2) {
                    if std::time::Instant::now() >= deadline || worker_failed.load(Ordering::Acquire)
                        || !running.lock().map(|v| *v).unwrap_or(false)
                        || epoch.load(Ordering::SeqCst) != generation {
                        crate::log_info!("audio_lab: mute_wait_failed");
                        unsupported(&status); return;
                    }
                    std::thread::sleep(Duration::from_millis(10));
                }
            }
            let guard_mute = mute.clone();
            let guard_playing = playing.clone();
            let guard_binding = binding.clone();
            let guard_state = Arc::new(Mutex::new(
                media_logic::audio_sender_lifecycle::LiveStartMuteGuard::default(),
            ));
            let guard: Arc<dyn Fn() -> bool + Send + Sync> = Arc::new(move || {
                let active = guard_playing.lock().map(|value| *value).unwrap_or(false);
                let armed = guard_mute.armed(
                    guard_binding.0, &guard_binding.1, &guard_binding.2);
                let confirmed = guard_mute.confirmed(
                    guard_binding.0, &guard_binding.1, &guard_binding.2);
                let Ok(mut state) = guard_state.lock() else { return false };
                state.allow(
                    live_prestart,
                    active,
                    armed,
                    confirmed,
                    std::time::Instant::now(),
                    media_logic::audio_sender_lifecycle::LIVE_START_CONFIRM_GRACE,
                )
            });
            status.store(2, Ordering::Release);
            if live_prestart {
                crate::log_info!("audio_lab: connecting_receiver_prestart");
            } else {
                crate::log_info!("audio_lab: mute_callback_confirmed; connecting_receiver");
            }
            let sender = match Sender::connect_guarded_with_source_identity(
                options.address, config, source_identity, guard.clone()) {
                Ok(sender) => sender, Err(_) => { unsupported(&status); return; }
            };
            let mut was_playing = false;
            let mut previous_pts = None;
            let mut previous_dts = None;
            let mut pending: Option<Packet> = None;
            loop {
                // Snapshot worker failure before local cancellation can obscure it.
                let transport_status = sender.status();
                match transport_status {
                    1 => status.store(3, Ordering::Release),
                    3 => {
                        let failure = sender.failure_code();
                        sender_packet_counts(sender.enqueued_packets(), sender.sent_packets());
                        sender_queue_depth(sender.queued_packets());
                        if failure == 9 {
                            sender_event(14);
                        } else if failure == 8 {
                            sender_event(9);
                        } else {
                            media_logic::sync_diagnostics::record(media_logic::sync_diagnostics::Event::QuestAudioSender {
                                code: 401, value: 13,
                            });
                            media_logic::sync_diagnostics::record(media_logic::sync_diagnostics::Event::QuestAudioSender {
                                code: 403, value: failure as i32,
                            });
                        }
                        unsupported(&status);
                        return;
                    }
                    _ => {}
                }
                if transport_status == 2 {
                    // The receiver ended before this live pre-start stream was ready.
                    sender_event(17);
                    unsupported(&status);
                    return;
                }
                if worker_failed.load(Ordering::Acquire) {
                    sender_event(1);
                    sender_packet_counts(sender.enqueued_packets(), sender.sent_packets());
                    sender_queue_depth(sender.queued_packets());
                    sender.abort();
                    unsupported(&status);
                    return;
                }
                if !guard() {
                    // Narrow the race where transport fails after the loop's
                    // initial status snapshot but before this guard check.
                    if sender.status() == 3 {
                        let failure = sender.failure_code();
                        sender_packet_counts(sender.enqueued_packets(), sender.sent_packets());
                        sender_queue_depth(sender.queued_packets());
                        if failure == 9 {
                            sender_event(14);
                        } else if failure == 8 {
                            sender_event(9);
                        } else {
                            media_logic::sync_diagnostics::record(media_logic::sync_diagnostics::Event::QuestAudioSender {
                                code: 401, value: 13,
                            });
                            media_logic::sync_diagnostics::record(media_logic::sync_diagnostics::Event::QuestAudioSender {
                                code: 403, value: failure as i32,
                            });
                        }
                    }
                    sender_event(2);
                    media_logic::sync_diagnostics::record(media_logic::sync_diagnostics::Event::QuestAudioSender {
                        code: 402, value: mute.invalidation_reason() as i32,
                    });
                    sender.abort(); unsupported(&status); return;
                }
                // Keep compressed pre-roll in local bounded staging until the
                // receiver acknowledges this generation. The 1.5-second startup
                // window needs at most 48 AC-3 records; both client transport and
                // host decoder queues are bounded at 64 records.
                if !sender.ready_for_packets() {
                    std::thread::sleep(Duration::from_millis(10));
                    continue;
                }
                if !running.lock().map(|v| *v).unwrap_or(false) { break; }
                let rate = f32::from_bits(speed.load(Ordering::Relaxed));
                if !rate.is_finite() || (rate - 1.0).abs() > 0.001 {
                    sender_event(4);
                    sender.abort(); unsupported(&status); return;
                }
                let now_epoch = epoch.load(Ordering::SeqCst);
                let active = playing.lock().map(|v| *v).unwrap_or(false);
                if now_epoch != generation || (was_playing && !active) {
                    // A v2 RESET is ordered behind prior TCP bytes and cannot
                    // retract endpoint audio. Never carry a generation across it.
                    sender_event(if now_epoch != generation { 5 } else { 6 });
                    sender.abort(); unsupported(&status); return;
                }
                was_playing = active;
                if !active && !live_prestart {
                    std::thread::sleep(Duration::from_millis(10)); continue;
                }
                if pending.is_none() { pending = rx.try_recv().ok(); }
                if let Some(ref p) = pending {
                    if p.epoch != generation { pending = None; continue; }
                    let pts_sec = p.pts as f64 * num as f64 / den as f64;
                    let master = clock.get_master_clock();
                    let max_ahead_sec = if active {
                        if live_prestart { 0.750 } else { 0.050 }
                    } else {
                        LIVE_PRESTART_AHEAD_SECONDS
                    };
                    match pace(pts_sec, master, p.pts, p.dts, previous_pts, previous_dts, max_ahead_sec) {
                      Pace::Abort => { sender_event(7); sender.abort(); unsupported(&status); return; }
                      Pace::Send => {
                         let enqueued_before = sender.enqueued_packets();
                         if !sender.packet(Some(p.pts), p.dts, &p.bytes) {
                             sender_packet_counts(sender.enqueued_packets(), sender.sent_packets());
                             sender_queue_depth(sender.queued_packets());
                             if sender.failure_code() == 10 {
                                 sender_event(15);
                             } else {
                                 sender_event(8);
                             }
                             unsupported(&status); return;
                         }
                         if sender.enqueued_packets() != enqueued_before
                             && sender.enqueued_packets().is_power_of_two() {
                             sender_event(16);
                             sender_queue_depth(sender.queued_packets());
                         }
                        previous_pts = Some(p.pts);
                        if p.dts.is_some() { previous_dts = p.dts; }
                        pending = None;
                        continue;
                      }
                      Pace::Wait => {}
                    }
                }
                std::thread::sleep(Duration::from_millis(10));
            }
            // Stop is a discontinuity as well; do not drain stale queued audio.
            sender_event(9);
            sender.abort();
            status.store(4, Ordering::Release);
        });
        Some(Self { tx, failed, status: tap_status, live_prestart, binding: tap_binding })
    }

    pub(crate) fn packet(&mut self, epoch: u64, packet: &ffmpeg_next::Packet) -> bool {
        if self.failed.load(Ordering::Acquire) { return false; }
        let data = packet.pts().zip(packet.data());
        if let Some((pts, bytes)) = data {
            if !bytes.is_empty() && bytes.len() <= 262_144 - 24 {
                if self.tx.try_send(Packet { epoch, pts, dts: packet.dts(), bytes: bytes.to_vec() }).is_ok() { return true; }
                sender_event(10);
            } else { sender_event(11); }
        } else {
            sender_event(12);
        }
        // Disconnect the worker rather than continue with a hole.
        self.failed.store(true, Ordering::Release);
        false
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sender_tap_is_retirable_only_after_ended_or_failed_status() {
        let (tx, _rx) = mpsc::sync_channel(1);
        let status = Arc::new(AtomicU8::new(1));
        let tap = Tap { tx, failed: Arc::new(AtomicBool::new(false)), status: status.clone(),
            live_prestart: false, binding: (1, "s".into(), "source".into()) };

        for active in [1, 2, 3] {
            status.store(active, Ordering::Release);
            assert!(!tap.is_terminal());
        }
        for terminal in [4, 5] {
            status.store(terminal, Ordering::Release);
            assert!(tap.is_terminal());
        }
    }

    #[test]
    fn configuration_is_consumed_even_if_open_never_completes() {
        // A route for one shared/preloaded path must never silently attach to a
        // later, different load, even if that load subsequently uses the right path.
        configure_next_session(Some(ExportOptions { address: "127.0.0.1:18776".parse().unwrap(),
            token: "ef".repeat(32), expected_path: "shared-a".into(), route_epoch: 1, session: "s".into(), source: "a".into(), source_identity: None, allow_plaintext_lan: false }));
        assert!(take_options("shared-b").is_none());
        assert_eq!(status(), 5);
        assert!(take_options("shared-a").is_none());

        configure_next_session(Some(ExportOptions { address: "127.0.0.1:18776".parse().unwrap(),
            token: "ab".repeat(32), expected_path: "a".into(), route_epoch: 1, session: "s".into(), source: "a".into(), source_identity: None, allow_plaintext_lan: false }));
        assert_eq!(status(), 1);
        let (_, old_status) = take_options("a").unwrap();
        assert_eq!(status(), 5);
        assert!(take_options("a").is_none());
        assert!(audio::route_mute::shared_route_mute().release_after_remote_stop(1, "s", "a"));
        configure_next_session(Some(ExportOptions { address: "127.0.0.1:18776".parse().unwrap(),
            token: "cd".repeat(32), expected_path: "a".into(), route_epoch: 2, session: "s".into(), source: "a".into(), source_identity: None, allow_plaintext_lan: false }));
        old_status.store(3, Ordering::Release);
        assert_eq!(status(), 1);
        configure_next_session(None);
    }

    #[test]
    fn stale_attach_cannot_cancel_new_config_and_load_cannot_consume_post_seek() {
        let options = |epoch| ExportOptions { address: "127.0.0.1:18776".parse().unwrap(),
            token: "ab".repeat(32), expected_path: "a".into(), route_epoch: epoch,
            session: "s".into(), source: "a".into(), source_identity: None, allow_plaintext_lan: false };
        configure_post_seek(options(10));
        let old = status_handle().unwrap();
        assert!(take_options("a").is_none());
        assert_eq!(status(), 1);
        configure_post_seek(options(11));
        cancel_if_current(&old);
        assert_eq!(status(), 1);
        let new = status_handle().unwrap();
        assert!(take_post_seek_options("a", &old).is_none());
        assert_eq!(status(), 1);
        cancel_if_current(&new);
        assert_eq!(status(), 5);
    }
}
