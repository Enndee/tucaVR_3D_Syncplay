//! Bounded, best-effort diagnostics. Only typed numeric events can be recorded.
use std::fs::{self, OpenOptions};
use std::io::Write;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::mpsc::{self, SyncSender};
use std::sync::OnceLock;
use std::time::{SystemTime, UNIX_EPOCH};

const LIMIT: u64 = 1024 * 1024;
static SENDER: OnceLock<SyncSender<(u128, Event)>> = OnceLock::new();
static DROPPED: AtomicU64 = AtomicU64::new(0);
static NEXT_ANCHOR_GENERATION: AtomicU64 = AtomicU64::new(1);
static START_LOCK: std::sync::Mutex<()> = std::sync::Mutex::new(());

// Never log io::Error's Display: it may include a private filename.
fn report(stage: &str, kind: std::io::ErrorKind) {
    let message = format!("sync diagnostics {stage} failed: {kind:?}");
    #[cfg(target_os = "android")]
    unsafe {
        extern "C" { fn __android_log_write(priority: i32, tag: *const std::ffi::c_char, text: *const std::ffi::c_char) -> i32; }
        let text = std::ffi::CString::new(message).expect("static diagnostic message");
        __android_log_write(6, b"tucaVR\0".as_ptr().cast(), text.as_ptr());
    }
    #[cfg(not(target_os = "android"))]
    eprintln!("{message}");
}

#[derive(Clone, Copy)]
pub enum Event {
    Path { code: i32, value: i32 },
    /// Quest-origin sender telemetry, distinct from generic path codes.
    QuestAudioSender { code: i32, value: i32 },
    Decision { target: f64, current: f64, duration: f64, playing: bool, allow_seek: bool, seek: bool, offset: i32, pending: bool },
    Wait { target: f64, current: f64, duration: f64, playing: bool, allow_seek: bool, offset: i32 },
    Submission { target: f64, current: f64, submitted: bool },
    Landing { epoch: u64, pts: f64, master: f64 },
    AudioAnchor { generation: u64, epoch: u64, sequence: u64, packet_pts: Option<i64>, packet_dts: Option<i64>, time_base: f64, chosen_pts: f64, queue_samples: usize, queue_sec: f64, decoded_samples: usize, speed: f64, anchor: f64, before: f64, after: f64 },
    VideoAnchor { generation: u64, epoch: u64, sequence: u64, pts: f64, before: f64, after: f64 },
    /// kind 1: cumulative demux barrier skip snapshots; kind 2: one attach drain.
    PacketDiscard { generation: u64, epoch: u64, kind: u8, final_snapshot: bool, invalid: bool, reason: u8, time_base: f64, ledger: PacketLedger },
    AttachDiscard { generation: u64, epoch: u64, start_epoch: u64, end_epoch: u64, attached: bool, budget_exhausted: bool, time_base: f64, ledger: PacketLedger },
}

/// One discard run in dequeue/demux order, not a sorted PTS interval.
/// Missing timestamps and mixed tagged epochs remain visible rather than guessed.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct PacketLedger {
    pub count: u64,
    pub missing_pts: u64,
    pub first_pts: Option<i64>,
    pub last_pts: Option<i64>,
    pub first_epoch: Option<u64>,
    pub last_epoch: Option<u64>,
    pub other_epoch: u64,
}

impl PacketLedger {
    pub fn push(&mut self, expected_epoch: u64, epoch: u64, pts: Option<i64>) {
        if self.count == 0 { self.first_pts = pts; self.first_epoch = Some(epoch); }
        self.last_pts = pts;
        self.last_epoch = Some(epoch);
        self.count = self.count.saturating_add(1);
        if pts.is_none() { self.missing_pts = self.missing_pts.saturating_add(1); }
        if epoch != expected_epoch { self.other_epoch = self.other_epoch.saturating_add(1); }
    }
    /// At most 64 incremental snapshots for a u64 count, plus one final snapshot.
    pub fn milestone(&self) -> bool { self.count.is_power_of_two() }
}

/// Per-playback limits; separate budgets preserve rare video landings even if
/// audio consumes its budget. Sequence is shared across the two threads.
pub struct AnchorBudget {
    audio: AtomicU64,
    video: AtomicU64,
    discard_attach: AtomicU64,
    sequence: AtomicU64,
}

impl AnchorBudget {
    pub fn new() -> Self {
        Self { audio: AtomicU64::new(0), video: AtomicU64::new(0), discard_attach: AtomicU64::new(0), sequence: AtomicU64::new(0) }
    }
    fn reserve(&self, counter: &AtomicU64, limit: u64) -> Option<u64> {
        counter.fetch_update(Ordering::Relaxed, Ordering::Relaxed, |n| (n < limit).then_some(n + 1)).ok()?;
        Some(self.sequence.fetch_add(1, Ordering::Relaxed) + 1)
    }
    pub fn audio(&self) -> Option<u64> { self.reserve(&self.audio, 512) }
    pub fn video(&self) -> Option<u64> { self.reserve(&self.video, 64) }
    /// 0: detailed record, 1: one exhaustion marker, 2: suppressed.
    pub fn discard_attach(&self) -> u8 {
        match self.discard_attach.fetch_update(Ordering::Relaxed, Ordering::Relaxed, |n| (n < 65).then_some(n + 1)) {
            Ok(n) if n < 64 => 0,
            Ok(_) => 1,
            Err(_) => 2,
        }
    }
}

/// Only enabled when the existing debuggable-app diagnostics writer started.
pub fn enabled() -> bool { SENDER.get().is_some() }
/// Process-local identifier; never derived from a media path or session token.
pub fn next_anchor_generation() -> u64 { NEXT_ANCHOR_GENERATION.fetch_add(1, Ordering::Relaxed) }

fn line(event: Event, timestamp: u128, dropped: u64) -> String {
    let body = match event {
        Event::Path { code, value } => format!("path code={code} value={value}"),
        Event::QuestAudioSender { code, value } => format!("quest_audio_sender code={code} value={value}"),
        Event::Decision { target, current, duration, playing, allow_seek, seek, offset, pending } => format!("decision target={target:?} current={current:?} error={:?} duration={duration:?} playing={playing} allow_seek={allow_seek} seek={seek} offset_ms={offset} calibration_pending={pending}", target-current),
        Event::Wait { target, current, duration, playing, allow_seek, offset } => format!("wait target={target:?} current={current:?} error={:?} duration={duration:?} playing={playing} allow_seek={allow_seek} offset_ms={offset}", target-current),
        Event::Submission { target, current, submitted } => format!("seek_submission target={target:?} current={current:?} submitted={submitted}"),
        Event::Landing { epoch, pts, master } => format!("frame_landing epoch={epoch} frame_pts={pts:?} master_before={master:?}"),
        Event::AudioAnchor { generation, epoch, sequence, packet_pts, packet_dts, time_base, chosen_pts, queue_samples, queue_sec, decoded_samples, speed, anchor, before, after } => format!("audio_anchor generation={generation} epoch={epoch} sequence={sequence} packet_pts={packet_pts:?} packet_dts={packet_dts:?} time_base={time_base:?} chosen_pts={chosen_pts:?} queue_samples={queue_samples} queue_sec={queue_sec:?} decoded_samples={decoded_samples} speed={speed:?} anchor={anchor:?} master_before={before:?} master_after={after:?}"),
        Event::VideoAnchor { generation, epoch, sequence, pts, before, after } => format!("video_anchor generation={generation} epoch={epoch} sequence={sequence} frame_pts={pts:?} master_before={before:?} master_after={after:?}"),
        Event::PacketDiscard { generation, epoch, kind, final_snapshot, invalid, reason, time_base, ledger } => format!("packet_discard generation={generation} epoch={epoch} kind={kind} final={final_snapshot} invalid={invalid} reason={reason} time_base={time_base:?} count={} missing_pts={} first_pts={:?} last_pts={:?} first_packet_epoch={:?} last_packet_epoch={:?} other_epoch={}", ledger.count, ledger.missing_pts, ledger.first_pts, ledger.last_pts, ledger.first_epoch, ledger.last_epoch, ledger.other_epoch),
        Event::AttachDiscard { generation, epoch, start_epoch, end_epoch, attached, budget_exhausted, time_base, ledger } => format!("attach_discard generation={generation} epoch={epoch} start_epoch={start_epoch} end_epoch={end_epoch} tap_started_epoch_valid={attached} budget_exhausted={budget_exhausted} time_base={time_base:?} count={} missing_pts={} first_pts={:?} last_pts={:?} first_packet_epoch={:?} last_packet_epoch={:?} other_epoch={}", ledger.count, ledger.missing_pts, ledger.first_pts, ledger.last_pts, ledger.first_epoch, ledger.last_epoch, ledger.other_epoch),
    };
    format!("unix_ms={timestamp} dropped={dropped} {body}\n")
}

/// Nonblocking on playback threads; overflow is counted, never retried there.
pub fn record(event: Event) {
    if let Some(tx) = SENDER.get() {
        let timestamp = SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default().as_millis();
        if tx.try_send((timestamp, event)).is_err() { DROPPED.fetch_add(1, Ordering::Relaxed); }
    }
}

fn append(dir: &Path, text: &str) -> std::io::Result<()> {
    if text.len() as u64 > LIMIT {
        return Err(std::io::Error::new(std::io::ErrorKind::InvalidInput, "record too large"));
    }
    fs::create_dir_all(dir)?;
    let current = dir.join("sync-current.log");
    let previous = dir.join("sync-previous.log");
    let size = match fs::metadata(&current) {
        Ok(m) => m.len(),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => 0,
        Err(e) => return Err(e),
    };
    if size.saturating_add(text.len() as u64) > LIMIT {
        match fs::remove_file(&previous) {
            Ok(()) => (),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => (),
            Err(e) => return Err(e),
        }
        if size > LIMIT { fs::remove_file(&current)?; }
        else if size > 0 { fs::rename(&current, &previous)?; }
    }
    let mut file = OpenOptions::new().create(true).append(true).open(current)?;
    file.write_all(text.as_bytes())
}

/// Starts a process-lifetime writer; activity recreation does not spawn another.
/// The worker writes a startup probe before receiving any playback events.
pub fn start(dir: PathBuf) -> std::io::Result<()> {
    let _guard = START_LOCK.lock().unwrap_or_else(|e| e.into_inner());
    if SENDER.get().is_some() { return Ok(()); }
    let (tx, rx) = mpsc::sync_channel(256);
    std::thread::Builder::new().name("sync-diagnostics".into()).spawn(move || {
            let timestamp = SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default().as_millis();
            if let Err(e) = append(&dir, &format!("unix_ms={timestamp} startup=1\n")) {
                report("startup probe", e.kind());
            }
            while let Ok((timestamp, event)) = rx.recv() {
                let dropped = DROPPED.swap(0, Ordering::Relaxed);
                if let Err(e) = append(&dir, &line(event, timestamp, dropped)) {
                    report("write", e.kind());
                    DROPPED.fetch_add(dropped.saturating_add(1), Ordering::Relaxed);
                }
            }
        })?;
    let _ = SENDER.set(tx);
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn anchor_budgets_are_separate_bounded_and_sequenced() {
        let budget = AnchorBudget::new();
        assert_eq!(budget.audio(), Some(1));
        assert_eq!(budget.video(), Some(2));
        for _ in 1..512 { assert!(budget.audio().is_some()); }
        assert_eq!(budget.audio(), None);
        for _ in 1..64 { assert!(budget.video().is_some()); }
        assert_eq!(budget.video(), None);
    }

    #[test]
    fn concurrent_reservations_have_unique_bounded_sequences() {
        let budget = std::sync::Arc::new(AnchorBudget::new());
        let threads: Vec<_> = (0..8).map(|_| {
            let budget = budget.clone();
            std::thread::spawn(move || (0..100).filter_map(|_| budget.audio()).collect::<Vec<_>>())
        }).collect();
        let mut sequences: Vec<_> = threads.into_iter().flat_map(|t| t.join().unwrap()).collect();
        sequences.sort_unstable();
        assert_eq!(sequences, (1..=512).collect::<Vec<_>>());
        assert_eq!(budget.video(), Some(513));
    }

    #[test]
    fn anchor_schema_is_numeric_and_retains_missing_timestamps() {
        let s = line(Event::AudioAnchor { generation: 7, epoch: 2, sequence: 3, packet_pts: None, packet_dts: Some(42), time_base: 0.001, chosen_pts: 0.042, queue_samples: 48000, queue_sec: 0.5, decoded_samples: 3072, speed: 1.0, anchor: 0.0, before: 1.0, after: 0.0 }, 9, 0);
        for field in ["generation=7", "epoch=2", "sequence=3", "packet_pts=None", "packet_dts=Some(42)", "queue_sec=0.5", "master_before=1.0", "master_after=0.0"] { assert!(s.contains(field), "{field}"); }
        assert!(!s.contains("http"));
        let v = line(Event::VideoAnchor { generation: 7, epoch: 2, sequence: 4, pts: 1.5, before: 1.0, after: 1.5 }, 10, 0);
        assert!(v.contains("video_anchor generation=7 epoch=2 sequence=4 frame_pts=1.5"));
    }
    #[test]
    fn numeric_schema_has_error_and_no_untrusted_strings() {
        let s = line(Event::Decision { target: 3.25, current: 1.0, duration: 10.0, playing: true, allow_seek: false, seek: false, offset: 0, pending: false }, 42, 7);
        assert!(s.contains("unix_ms=42 dropped=7 decision target=3.25 current=1.0 error=2.25"));
        assert!(!s.contains("http"));
        assert_eq!(line(Event::Path { code: 101, value: -1 }, 42, 0), "unix_ms=42 dropped=0 path code=101 value=-1\n");
        assert_eq!(line(Event::Path { code: 403, value: 3 }, 42, 0), "unix_ms=42 dropped=0 path code=403 value=3\n");
        assert_eq!(line(Event::QuestAudioSender { code: 403, value: 3 }, 42, 0), "unix_ms=42 dropped=0 quest_audio_sender code=403 value=3\n");
    }
    #[test]
    fn packet_discard_ledger_tracks_order_missing_and_epoch_mismatch() {
        let mut ledger = PacketLedger::default();
        assert!(!ledger.milestone());
        ledger.push(7, 6, Some(90));
        assert!(ledger.milestone());
        ledger.push(7, 7, None);
        assert!(ledger.milestone());
        ledger.push(7, 7, Some(12));
        assert!(!ledger.milestone());
        assert_eq!((ledger.count, ledger.missing_pts, ledger.first_pts, ledger.last_pts), (3, 1, Some(90), Some(12)));
        assert_eq!((ledger.first_epoch, ledger.last_epoch, ledger.other_epoch), (Some(6), Some(7), 1));
        let output = line(Event::PacketDiscard { generation: 4, epoch: 7, kind: 1, final_snapshot: true, invalid: true, reason: 1, time_base: 0.001, ledger }, 42, 0);
        for field in ["packet_discard generation=4 epoch=7 kind=1", "invalid=true reason=1", "count=3", "missing_pts=1", "first_pts=Some(90)", "last_pts=Some(12)", "other_epoch=1"] { assert!(output.contains(field), "{field}"); }
        assert!(!output.contains("http"));
        let fresh = PacketLedger::default();
        assert_eq!(fresh.count, 0);
        assert_eq!(fresh.first_pts, None);
        let budget = AnchorBudget::new();
        for _ in 0..64 { assert_eq!(budget.discard_attach(), 0); }
        assert_eq!(budget.discard_attach(), 1);
        assert_eq!(budget.discard_attach(), 2);
        let attach = line(Event::AttachDiscard { generation: 4, epoch: 7, start_epoch: 7, end_epoch: 8, attached: false, budget_exhausted: true, time_base: 0.001, ledger }, 42, 0);
        assert!(attach.contains("start_epoch=7 end_epoch=8 tap_started_epoch_valid=false budget_exhausted=true"));
    }
    #[test]
    fn rotates_and_bounds_existing_file() {
        let dir = std::env::temp_dir().join(format!("tuca-sync-test-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        fs::write(dir.join("sync-current.log"), vec![b'x'; LIMIT as usize]).unwrap();
        append(&dir, "new\n").unwrap();
        assert_eq!(fs::read(dir.join("sync-current.log")).unwrap(), b"new\n");
        assert_eq!(fs::metadata(dir.join("sync-previous.log")).unwrap().len(), LIMIT);
        fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn startup_probe_is_written_without_events_and_start_is_idempotent() {
        let dir = std::env::temp_dir().join(format!("tuca-sync-start-{}", std::process::id()));
        let other = std::env::temp_dir().join(format!("tuca-sync-other-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        let _ = fs::remove_dir_all(&other);
        start(dir.clone()).unwrap();
        start(other.clone()).unwrap();
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(5);
        let content = loop {
            if let Ok(s) = fs::read_to_string(dir.join("sync-current.log")) {
                if s.contains("startup=1\n") { break s; }
            }
            assert!(std::time::Instant::now() < deadline, "startup probe not written");
            std::thread::sleep(std::time::Duration::from_millis(10));
        };
        assert_eq!(content.matches("startup=1").count(), 1);
        assert!(!other.exists());
        fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn rejects_oversized_records_and_reports_io_failures() {
        let dir = std::env::temp_dir().join(format!("tuca-sync-errors-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        assert_eq!(append(&dir, &"x".repeat(LIMIT as usize + 1)).unwrap_err().kind(), std::io::ErrorKind::InvalidInput);
        let blocker = dir.join("blocker");
        fs::write(&blocker, b"x").unwrap();
        assert!(append(&blocker, "startup\n").is_err());
        fs::write(dir.join("sync-current.log"), vec![b'x'; LIMIT as usize + 1]).unwrap();
        append(&dir, "startup\n").unwrap();
        assert_eq!(fs::read(dir.join("sync-current.log")).unwrap(), b"startup\n");
        assert!(!dir.join("sync-previous.log").exists());
        fs::remove_dir_all(dir).unwrap();
    }
}