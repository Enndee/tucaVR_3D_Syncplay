//! Experimental, explicitly enabled TQA1 AC-3 packet transport.
//!
//! This is a transport primitive, not a playback integration: the caller must
//! supply selected-track metadata, paced packets and discontinuities. It never
//! decodes, remixes, drops individual packets, or blocks the playback thread.
//! TCP and the token are plaintext; use only on a trusted isolated network.

use std::io::{self, Read, Write};
use std::net::{Shutdown, SocketAddr, TcpStream};
use std::sync::atomic::{AtomicBool, AtomicU8, AtomicU64, AtomicUsize, Ordering};
use std::sync::{mpsc, Arc, Mutex};
use std::time::{Duration, Instant};

#[cfg(test)]
#[path = "../../audio/src/route_mute.rs"]
mod test_route_mute;

const MAX_PAYLOAD: usize = 262_144;
const MAX_QUEUED_BYTES: usize = 1_048_576;
/// Bound the sender's startup burst to match the host's 64-record decoder queue.
/// At 48 kHz, the 1.5-second paused prebuffer needs at most 48 AC-3 frames.
pub(crate) const MAX_QUEUED_RECORDS: usize = 64;
const QUEUE_RECORDS: usize = MAX_QUEUED_RECORDS;
const UNKNOWN_TIMESTAMP: i64 = i64::MIN;

// A socket read timeout alone restarts on each read. A peer trickling an ACK
// must not hold the real sender in its handshake indefinitely.
fn read_ack(
    stream: &mut TcpStream,
    timeout: Duration,
    guard: impl Fn() -> bool,
    failure: &AtomicU8,
) -> io::Result<[u8; 13]> {
    let deadline = Instant::now() + timeout;
    let mut ack = [0; 13];
    let mut offset = 0;
    while offset < ack.len() {
        if !guard() {
            record_guard_revocation(failure);
            return Err(io::ErrorKind::Interrupted.into());
        }
        let remaining = deadline.saturating_duration_since(Instant::now());
        if remaining.is_zero() {
            return Err(io::ErrorKind::TimedOut.into());
        }
        // Poll the route guard while retaining the absolute handshake deadline;
        // a revoked route must not remain open for the full ACK timeout.
        stream.set_read_timeout(Some(remaining.min(Duration::from_millis(50))))?;
        match stream.read(&mut ack[offset..]) {
            Ok(0) => return Err(io::ErrorKind::UnexpectedEof.into()),
            Ok(n) => offset += n,
            Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
            Err(e)
                if e.kind() == io::ErrorKind::TimedOut
                    || e.kind() == io::ErrorKind::WouldBlock =>
            {
                continue;
            }
            Err(e) => return Err(e),
        }
    }
    Ok(ack)
}

/// Validate every complete AC-3 syncframe, rather than assuming six channels
/// in container metadata imply the advertised 3/2+LFE layout.
pub fn valid_ac3_51(data: &[u8]) -> bool {
    const RATES: [usize; 19] = [32,40,48,56,64,80,96,112,128,160,192,224,256,320,384,448,512,576,640];
    let mut pos = 0;
    while pos < data.len() {
        if data.len() - pos < 7 || data[pos..pos+2] != [0x0b, 0x77] { return false; }
        let code = data[pos+4];
        if code >> 6 != 0 || code & 63 >= 38 || data[pos+5] >> 3 > 10
            || data[pos+6] >> 5 != 7 || data[pos+6] & 1 != 1 { return false; }
        let size = RATES[(code & 63) as usize / 2] * 4;
        if size > data.len() - pos { return false; }
        pos += size;
    }
    pos != 0
}

/// Metadata must describe the actual selected AC-3 stream, not decoded PCM.
pub struct Config {
    pub sample_rate: u32,
    pub channels: u8,
    pub layout: String,
    pub time_base_num: i32,
    pub time_base_den: i32,
    pub extradata: Vec<u8>,
    /// High entropy shared secret represented as 64 lowercase hexadecimal digits.
    pub token: String,
}

/// Host-selected source identity asserted by the elected headset. The host
/// compares this against the exact live-start ticket before decoder admission.
#[derive(Clone, Debug, Eq, PartialEq)]
pub struct SourceIdentity {
    pub media_id: String,
    pub media_generation: u64,
    pub stream_index: u32,
}

impl Config {
    #[cfg(test)]
    fn encode(&self) -> io::Result<Vec<u8>> {
        self.encode_with_source_identity(None)
    }

    fn encode_with_source_identity(&self, source_identity: Option<&SourceIdentity>) -> io::Result<Vec<u8>> {
        if self.sample_rate != 48_000 || self.channels != 6 || self.layout != "5.1(side)"
            || self.time_base_num <= 0 || self.time_base_den <= 0 || self.time_base_num > 1_000_000_000 || self.time_base_den > 1_000_000_000 || !self.extradata.is_empty()
            || self.token.len() != 64 || !self.token.bytes().all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
        {
            return Err(io::Error::new(io::ErrorKind::InvalidInput, "unsupported AC-3 stream or token"));
        }
        let source_fields = if let Some(identity) = source_identity {
            if identity.media_id.len() != 64 ||
                !identity.media_id.bytes().all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b)) ||
                identity.media_generation == 0 || identity.media_generation > i64::MAX as u64 ||
                identity.stream_index > i32::MAX as u32 {
                return Err(io::Error::new(io::ErrorKind::InvalidInput, "invalid source identity"));
            }
            format!(",\"source_identity_version\":1,\"media_id\":\"{}\",\"media_generation\":{},\"stream_index\":{}",
                identity.media_id, identity.media_generation, identity.stream_index)
        } else {
            String::new()
        };
        Ok(format!("{{\"codec\":\"ac3\",\"sample_rate\":48000,\"channels\":6,\"layout\":\"5.1(side)\",\"time_base_num\":{},\"time_base_den\":{},\"extradata_hex\":\"\",\"token\":\"{}\"{}}}", self.time_base_num, self.time_base_den, self.token, source_fields).into_bytes())
    }
}

fn record(kind: u8, payload: &[u8]) -> io::Result<Vec<u8>> {
    if payload.len() > MAX_PAYLOAD {
        return Err(io::Error::new(io::ErrorKind::InvalidInput, "record too large"));
    }
    let mut result = Vec::with_capacity(5 + payload.len());
    result.push(kind);
    result.extend_from_slice(&(payload.len() as u32).to_be_bytes());
    result.extend_from_slice(payload);
    Ok(result)
}

/// Single-producer transport. Overflow, I/O failure, or invalid packet terminates
/// the entire stream instead of silently introducing an encoded discontinuity.
pub struct Sender {
    tx: mpsc::SyncSender<Vec<u8>>,
    alive: Arc<AtomicBool>,
    status: Arc<AtomicU8>,
    failure: Arc<AtomicU8>,
    enqueued_packets: Arc<AtomicU64>,
    sent_packets: Arc<AtomicU64>,
    queued_packets: Arc<AtomicUsize>,
    queued_bytes: Arc<AtomicUsize>,
    socket: Arc<Mutex<Option<TcpStream>>>,
}

// Stable, secret-free worker failure categories for caller diagnostics.
// Zero means no cause recorded; codes intentionally avoid OS-specific raw errors.
const FAILURE_PEER_EOF: u8 = 1;
const FAILURE_TIMEOUT: u8 = 2;
const FAILURE_INVALID_DATA: u8 = 3;
const FAILURE_CONNECT: u8 = 4;
const FAILURE_SOCKET_CLOSED: u8 = 5;
const FAILURE_INTERRUPTED: u8 = 6;
const FAILURE_OTHER: u8 = 7;
const FAILURE_LOCAL_ABORT: u8 = 8;
const FAILURE_GUARD_REVOKED: u8 = 9;
const FAILURE_QUEUE_OVERFLOW: u8 = 10;
const STATUS_READY: u8 = 1;

fn packet_admission_ready(status: u8) -> bool { status == STATUS_READY }

fn failure_code(kind: io::ErrorKind) -> u8 {
    match kind {
        io::ErrorKind::UnexpectedEof => FAILURE_PEER_EOF,
        io::ErrorKind::TimedOut | io::ErrorKind::WouldBlock => FAILURE_TIMEOUT,
        io::ErrorKind::InvalidData | io::ErrorKind::InvalidInput => FAILURE_INVALID_DATA,
        io::ErrorKind::ConnectionRefused | io::ErrorKind::AddrNotAvailable
        | io::ErrorKind::NotConnected => FAILURE_CONNECT,
        io::ErrorKind::ConnectionReset | io::ErrorKind::ConnectionAborted
        | io::ErrorKind::BrokenPipe => FAILURE_SOCKET_CLOSED,
        io::ErrorKind::Interrupted => FAILURE_INTERRUPTED,
        _ => FAILURE_OTHER,
    }
}

fn record_guard_revocation(failure: &AtomicU8) {
    let _ = failure.compare_exchange(0, FAILURE_GUARD_REVOKED, Ordering::AcqRel, Ordering::Acquire);
}

fn reserve_queue(queued_bytes: &AtomicUsize, bytes: usize) -> bool {
    let mut current = queued_bytes.load(Ordering::Acquire);
    loop {
        let Some(next) = current.checked_add(bytes) else { return false; };
        if next > MAX_QUEUED_BYTES { return false; }
        match queued_bytes.compare_exchange_weak(current, next, Ordering::AcqRel, Ordering::Acquire) {
            Ok(_) => return true,
            Err(observed) => current = observed,
        }
    }
}

enum AdmissionError<E> {
    ByteLimit,
    Queue(E),
}

fn try_send_counted<T, E>(
    is_packet: bool,
    message_bytes: usize,
    queued_packets: &AtomicUsize,
    queued_bytes: &AtomicUsize,
    send: impl FnOnce() -> Result<T, E>,
) -> Result<T, AdmissionError<E>> {
    if !reserve_queue(queued_bytes, message_bytes) {
        return Err(AdmissionError::ByteLimit);
    }
    if is_packet {
        // Reserve the queue count before making the record visible to the
        // worker, which can dequeue it immediately on another thread.
        queued_packets.fetch_add(1, Ordering::AcqRel);
    }
    match send() {
        Ok(value) => Ok(value),
        Err(error) => {
            if is_packet {
                queued_packets.fetch_sub(1, Ordering::AcqRel);
            }
            queued_bytes.fetch_sub(message_bytes, Ordering::AcqRel);
            Err(AdmissionError::Queue(error))
        }
    }
}

impl Sender {
    /// Starts a worker only when explicitly called. Connection establishment
    /// and writes are off-thread; a failed session is never silently resumed.
    pub fn connect(address: SocketAddr, config: Config) -> io::Result<Self> {
        Self::connect_guarded(address, config, Arc::new(|| true))
    }

    /// Guard is checked by the network worker before connection, handshake and
    /// every dequeued record. Revocation cannot retract a write already in flight.
    pub fn connect_guarded(address: SocketAddr, config: Config, guard: Arc<dyn Fn() -> bool + Send + Sync>) -> io::Result<Self> {
        Self::connect_guarded_with_source_identity(address, config, None, guard)
    }

    /// Ticketed live sender variant; the identity travels in the initial
    /// CONFIG before RESET/ACK so the host can reject mismatches before READY.
    pub fn connect_guarded_with_source_identity(
        address: SocketAddr,
        config: Config,
        source_identity: Option<SourceIdentity>,
        guard: Arc<dyn Fn() -> bool + Send + Sync>,
    ) -> io::Result<Self> {
        let config = record(1, &config.encode_with_source_identity(source_identity.as_ref())?)?;
        let (tx, rx) = mpsc::sync_channel::<Vec<u8>>(QUEUE_RECORDS);
        let alive = Arc::new(AtomicBool::new(true));
        let worker_alive = alive.clone();
        let status = Arc::new(AtomicU8::new(0)); // connecting, ready, ended, failed
        let worker_status = status.clone();
        let failure = Arc::new(AtomicU8::new(0));
        let worker_failure = failure.clone();
        let enqueued_packets = Arc::new(AtomicU64::new(0));
        let sent_packets = Arc::new(AtomicU64::new(0));
        let worker_sent_packets = sent_packets.clone();
        let queued_packets = Arc::new(AtomicUsize::new(0));
        let worker_queued_packets = queued_packets.clone();
        let queued_bytes = Arc::new(AtomicUsize::new(0));
        let worker_queued_bytes = queued_bytes.clone();
        let socket = Arc::new(Mutex::new(None));
        let worker_socket = socket.clone();
        std::thread::spawn(move || {
            let run = || -> io::Result<()> {
                if !guard() { record_guard_revocation(&worker_failure); return Err(io::ErrorKind::Interrupted.into()); }
                let mut stream = TcpStream::connect_timeout(&address, Duration::from_secs(2))?;
                stream.set_write_timeout(Some(Duration::from_secs(2)))?;
                stream.set_read_timeout(Some(Duration::from_secs(2)))?;
                { let mut slot = worker_socket.lock().map_err(|_| io::ErrorKind::Other)?;
                  if !worker_alive.load(Ordering::Acquire) { return Err(io::ErrorKind::Interrupted.into()); }
                  *slot = Some(stream.try_clone()?); }
                if !guard() { record_guard_revocation(&worker_failure); return Err(io::ErrorKind::Interrupted.into()); }
                stream.write_all(b"TQA2")?;
                if !guard() { record_guard_revocation(&worker_failure); return Err(io::ErrorKind::Interrupted.into()); }
                stream.write_all(&config)?;
                if !guard() { record_guard_revocation(&worker_failure); return Err(io::ErrorKind::Interrupted.into()); }
                stream.write_all(&record(3, &1u64.to_be_bytes())?)?;
                let ack = read_ack(
                    &mut stream,
                    Duration::from_secs(2),
                    || guard(),
                    &worker_failure,
                )?;
                if ack != [5, 0, 0, 0, 8, 0, 0, 0, 0, 0, 0, 0, 1] {
                    return Err(io::Error::new(io::ErrorKind::InvalidData, "invalid generation ACK"));
                }
                if !worker_alive.load(Ordering::Acquire) { return Err(io::ErrorKind::Interrupted.into()); }
                if !guard() { record_guard_revocation(&worker_failure); return Err(io::ErrorKind::Interrupted.into()); }
                worker_status.store(1, Ordering::Release);
                loop {
                    if !worker_alive.load(Ordering::Acquire) { return Err(io::ErrorKind::Interrupted.into()); }
                    if !guard() { record_guard_revocation(&worker_failure); return Err(io::ErrorKind::Interrupted.into()); }
                    let message = match rx.recv_timeout(Duration::from_millis(10)) {
                        Ok(message) => message,
                        Err(mpsc::RecvTimeoutError::Timeout) => continue,
                        Err(mpsc::RecvTimeoutError::Disconnected) => break,
                    };
                    if message.first() == Some(&2) {
                        worker_queued_packets.fetch_sub(1, Ordering::AcqRel);
                    }
                    worker_queued_bytes.fetch_sub(message.len(), Ordering::AcqRel);
                    if !worker_alive.load(Ordering::Acquire) { return Err(io::ErrorKind::Interrupted.into()); }
                    if !guard() { record_guard_revocation(&worker_failure); return Err(io::ErrorKind::Interrupted.into()); }
                    stream.write_all(&message)?;
                    if message.first() == Some(&2) {
                        worker_sent_packets.fetch_add(1, Ordering::AcqRel);
                    }
                    if message[0] == 4 { worker_status.store(2, Ordering::Release); return Ok(()); }
                }
                Err(io::ErrorKind::Interrupted.into())
            };
            if let Err(error) = run() {
                let code = failure_code(error.kind());
                let _ = worker_failure.compare_exchange(0, code, Ordering::AcqRel, Ordering::Acquire);
                worker_status.store(3, Ordering::Release);
            }
            worker_alive.store(false, Ordering::Release);
            if let Ok(mut slot) = worker_socket.lock() { *slot = None; }
        });
        Ok(Self { tx, alive, status, failure, enqueued_packets, sent_packets, queued_packets,
                  queued_bytes, socket })
    }

    fn send(&self, message: io::Result<Vec<u8>>) -> bool {
        if !self.alive.load(Ordering::Acquire) { return false; }
        match message {
            Ok(message) => {
                let is_packet = message.first() == Some(&2);
                let message_bytes = message.len();
                match try_send_counted(is_packet, message_bytes, &self.queued_packets, &self.queued_bytes, || self.tx.try_send(message)) {
                Ok(()) => {
                    if is_packet {
                        self.enqueued_packets.fetch_add(1, Ordering::AcqRel);
                    }
                    return true;
                }
                Err(AdmissionError::ByteLimit) => {
                    let _ = self.failure.compare_exchange(0, FAILURE_QUEUE_OVERFLOW, Ordering::AcqRel, Ordering::Acquire);
                }
                Err(AdmissionError::Queue(mpsc::TrySendError::Full(_))) => {
                    let _ = self.failure.compare_exchange(0, FAILURE_QUEUE_OVERFLOW, Ordering::AcqRel, Ordering::Acquire);
                }
                Err(AdmissionError::Queue(mpsc::TrySendError::Disconnected(_))) => {}
                }
            }
            Err(error) => {
                let _ = self.failure.compare_exchange(0, failure_code(error.kind()), Ordering::AcqRel, Ordering::Acquire);
            }
        }
        self.abort();
        false
    }

    /// Packet bytes are sent verbatim; timestamps are in CONFIG's time base.
    pub fn packet(&self, pts: Option<i64>, dts: Option<i64>, bytes: &[u8]) -> bool {
        if pts.is_none() || pts == Some(UNKNOWN_TIMESTAMP) || dts == Some(UNKNOWN_TIMESTAMP) || bytes.len() > MAX_PAYLOAD - 24 || !valid_ac3_51(bytes) {
            return self.send(Err(io::Error::new(io::ErrorKind::InvalidInput, "invalid packet size")));
        }
        let mut payload = Vec::with_capacity(24 + bytes.len());
        payload.extend_from_slice(&1u64.to_be_bytes());
        payload.extend_from_slice(&pts.unwrap_or(UNKNOWN_TIMESTAMP).to_be_bytes());
        payload.extend_from_slice(&dts.unwrap_or(UNKNOWN_TIMESTAMP).to_be_bytes());
        payload.extend_from_slice(bytes);
        self.send(record(2, &payload))
    }

    /// Ordered flush for a seek within the same track; track changes require
    /// END and a fresh CONFIG/connection. Receiver may already have buffered
    /// or played earlier packets: RESET cannot retract those bytes.
    pub fn end(&self) -> bool { self.send(record(4, &[])) }
    /// Abort queued writes after a local failure; an in-flight TCP write cannot
    /// be retracted. The receiver sees a truncated session rather than END.
    pub fn abort(&self) {
        let _ = self.failure.compare_exchange(0, FAILURE_LOCAL_ABORT, Ordering::AcqRel, Ordering::Acquire);
        self.alive.store(false, Ordering::Release);
        self.status.store(3, Ordering::Release);
        if let Ok(slot) = self.socket.lock() { if let Some(stream) = slot.as_ref() { let _ = stream.shutdown(Shutdown::Both); } }
    }
    /// 0 connecting, 1 handshake complete, 2 ended, 3 failed/aborted.
    pub fn status(&self) -> u8 { self.status.load(Ordering::Acquire) }
    /// Do not admit media packets until the receiver has acknowledged CONFIG/RESET.
    pub fn ready_for_packets(&self) -> bool { packet_admission_ready(self.status()) }
    /// Stable category: 1 peer EOF, 2 timeout, 3 invalid data, 4 connect,
    /// 5 socket closed, 6 interrupted I/O, 7 other I/O, 8 local abort,
    /// 9 route guard revoked, 10 bounded queue overflow; 0 unknown.
    pub fn failure_code(&self) -> u8 { self.failure.load(Ordering::Acquire) }
    /// Monotonic count of packet records admitted to the bounded transport queue.
    pub fn enqueued_packets(&self) -> u64 { self.enqueued_packets.load(Ordering::Acquire) }
    /// Monotonic count of packet records whose TCP `write_all` returned success.
    /// This is not an acknowledgement of receiver validation or playback.
    pub fn sent_packets(&self) -> u64 { self.sent_packets.load(Ordering::Acquire) }
    /// Current queued packet count; admission is bounded by both records and bytes.
    pub fn queued_packets(&self) -> usize { self.queued_packets.load(Ordering::Acquire) }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn packet_admission_waits_for_receiver_ready_ack() {
        assert!(!packet_admission_ready(0)); // connecting / waiting for ACK
        assert!(packet_admission_ready(1));  // exact generation ACK received
        assert!(!packet_admission_ready(2)); // ended
        assert!(!packet_admission_ready(3)); // failed
    }

    #[test]
    fn worker_failure_categories_are_stable_and_secret_free() {
        assert_eq!(failure_code(io::ErrorKind::UnexpectedEof), FAILURE_PEER_EOF);
        assert_eq!(failure_code(io::ErrorKind::TimedOut), FAILURE_TIMEOUT);
        assert_eq!(failure_code(io::ErrorKind::InvalidData), FAILURE_INVALID_DATA);
        assert_eq!(failure_code(io::ErrorKind::ConnectionRefused), FAILURE_CONNECT);
        assert_eq!(failure_code(io::ErrorKind::ConnectionReset), FAILURE_SOCKET_CLOSED);
        assert_eq!(failure_code(io::ErrorKind::Interrupted), FAILURE_INTERRUPTED);
        assert_eq!(failure_code(io::ErrorKind::Other), FAILURE_OTHER);
    }

    #[test]
    fn guard_revocation_does_not_overwrite_an_already_observed_io_failure() {
        let failure = AtomicU8::new(0);
        let io_failure = failure_code(io::ErrorKind::UnexpectedEof);
        assert_eq!(failure.compare_exchange(0, io_failure, Ordering::AcqRel, Ordering::Acquire), Ok(0));
        record_guard_revocation(&failure);
        assert_eq!(failure.load(Ordering::Acquire), FAILURE_PEER_EOF);

        let guard_failure = AtomicU8::new(0);
        record_guard_revocation(&guard_failure);
        assert_eq!(guard_failure.load(Ordering::Acquire), FAILURE_GUARD_REVOKED);
        assert!(guard_failure.compare_exchange(0, FAILURE_LOCAL_ABORT, Ordering::AcqRel, Ordering::Acquire).is_err());
        assert_eq!(guard_failure.load(Ordering::Acquire), FAILURE_GUARD_REVOKED);
    }

    fn config() -> Config {
        Config { sample_rate: 48_000, channels: 6, layout: "5.1(side)".into(),
            time_base_num: 1, time_base_den: 90_000, extradata: vec![], token: "ab".repeat(32) }
    }

    #[test]
    fn trickled_ack_cannot_extend_handshake_deadline() {
        use std::net::TcpListener;
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let address = listener.local_addr().unwrap();
        let server = std::thread::spawn(move || {
            let (mut stream, _) = listener.accept().unwrap();
            for byte in [5, 0, 0, 0, 8, 0, 0, 0, 0, 0, 0, 0, 1] {
                if stream.write_all(&[byte]).is_err() { break; }
                std::thread::sleep(Duration::from_millis(100));
            }
        });
        let mut client = TcpStream::connect(address).unwrap();
        let start = Instant::now();
        let failure = AtomicU8::new(0);
        assert!(read_ack(&mut client, Duration::from_millis(250), || true, &failure).is_err());
        assert!(start.elapsed() < Duration::from_secs(1));
        drop(client);
        server.join().unwrap();
    }

    #[test]
    fn guard_revocation_during_ack_wait_closes_connection_promptly() {
        use std::net::TcpListener;
        use std::sync::mpsc;

        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let address = listener.local_addr().unwrap();
        let (reset_tx, reset_rx) = mpsc::channel();
        let server = std::thread::spawn(move || {
            let (mut stream, _) = listener.accept().unwrap();
            stream.set_read_timeout(Some(Duration::from_secs(2))).unwrap();
            let mut magic = [0; 4];
            stream.read_exact(&mut magic).unwrap();
            assert_eq!(&magic, b"TQA2");
            let mut header = [0; 5];
            stream.read_exact(&mut header).unwrap();
            assert_eq!(header[0], 1);
            let config_len = u32::from_be_bytes(header[1..].try_into().unwrap()) as usize;
            let mut config = vec![0; config_len];
            stream.read_exact(&mut config).unwrap();
            stream.read_exact(&mut header).unwrap();
            assert_eq!(header, [3, 0, 0, 0, 8]);
            let mut generation = [0; 8];
            stream.read_exact(&mut generation).unwrap();
            assert_eq!(generation, 1u64.to_be_bytes());
            // Deliver only a partial ACK, then require prompt close after revoke.
            stream.write_all(&[5, 0, 0]).unwrap();
            reset_tx.send(()).unwrap();
            let mut byte = [0; 1];
            assert_eq!(stream.read(&mut byte).unwrap(), 0);
        });

        let guard_active = Arc::new(AtomicBool::new(true));
        let worker_guard = Arc::clone(&guard_active);
        let sender = Sender::connect_guarded(
            address,
            config(),
            Arc::new(move || worker_guard.load(Ordering::Acquire)),
        ).unwrap();
        reset_rx.recv_timeout(Duration::from_secs(2)).unwrap();
        let mut frame = vec![0; 128];
        frame[..2].copy_from_slice(&[0x0b, 0x77]);
        frame[6] = 0xe1;
        assert!(sender.packet(Some(42), None, &frame));
        assert_eq!(sender.enqueued_packets(), 1);
        let revoked_at = Instant::now();
        guard_active.store(false, Ordering::Release);
        server.join().unwrap();

        let deadline = Instant::now() + Duration::from_secs(1);
        while sender.status() != 3 && Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(5));
        }
        assert_eq!(sender.status(), 3);
        assert_eq!(sender.failure_code(), FAILURE_GUARD_REVOKED);
        assert_eq!(sender.enqueued_packets(), 1);
        assert_eq!(sender.sent_packets(), 0);
        assert!(revoked_at.elapsed() < Duration::from_secs(1));
    }

    #[test]
    fn local_abort_during_partial_ack_closes_connection_and_keeps_first_cause() {
        use std::net::TcpListener;
        use std::sync::mpsc;

        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let address = listener.local_addr().unwrap();
        let (partial_ack_tx, partial_ack_rx) = mpsc::channel();
        let server = std::thread::spawn(move || {
            let (mut stream, _) = listener.accept().unwrap();
            stream.set_read_timeout(Some(Duration::from_secs(2))).unwrap();
            let mut magic = [0; 4];
            stream.read_exact(&mut magic).unwrap();
            assert_eq!(&magic, b"TQA2");
            let mut header = [0; 5];
            stream.read_exact(&mut header).unwrap();
            assert_eq!(header[0], 1);
            let config_len = u32::from_be_bytes(header[1..].try_into().unwrap()) as usize;
            let mut config = vec![0; config_len];
            stream.read_exact(&mut config).unwrap();
            stream.read_exact(&mut header).unwrap();
            assert_eq!(header, [3, 0, 0, 0, 8]);
            let mut generation = [0; 8];
            stream.read_exact(&mut generation).unwrap();
            assert_eq!(generation, 1u64.to_be_bytes());

            stream.write_all(&[5, 0, 0]).unwrap();
            partial_ack_tx.send(()).unwrap();
            let mut byte = [0; 1];
            assert_eq!(stream.read(&mut byte).unwrap(), 0);
        });

        let sender = Sender::connect(address, config()).unwrap();
        partial_ack_rx.recv_timeout(Duration::from_secs(2)).unwrap();
        let aborted_at = Instant::now();
        sender.abort();
        server.join().unwrap();

        assert!(aborted_at.elapsed() < Duration::from_secs(1));
        assert_eq!(sender.status(), 3);
        assert_eq!(sender.failure_code(), FAILURE_LOCAL_ABORT);
        assert_eq!(sender.enqueued_packets(), 0);
        assert_eq!(sender.sent_packets(), 0);
    }

    #[test]
    fn sender_reports_peer_eof_during_ack() {
        use std::net::TcpListener;
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let address = listener.local_addr().unwrap();
        let server = std::thread::spawn(move || {
            let (mut stream, _) = listener.accept().unwrap();
            stream.set_read_timeout(Some(Duration::from_secs(2))).unwrap();
            let mut magic = [0; 4];
            stream.read_exact(&mut magic).unwrap();
            assert_eq!(&magic, b"TQA2");
            let mut header = [0; 5];
            stream.read_exact(&mut header).unwrap();
            assert_eq!(header[0], 1);
            let len = u32::from_be_bytes(header[1..].try_into().unwrap()) as usize;
            let mut config = vec![0; len];
            stream.read_exact(&mut config).unwrap();
            let mut reset = [0; 13];
            stream.read_exact(&mut reset).unwrap();
            assert_eq!(reset[0], 3);
            stream.write_all(&[5, 0, 0]).unwrap();
        });
        let sender = Sender::connect(address, config()).unwrap();
        let deadline = Instant::now() + Duration::from_secs(3);
        while sender.status() != 3 && Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(10));
        }
        assert_eq!(sender.status(), 3);
        assert_eq!(sender.failure_code(), FAILURE_PEER_EOF);
        server.join().unwrap();
    }

    #[test]
    fn sender_rejects_wrong_generation_ack_without_sending_prequeued_data() {
        use std::net::TcpListener;
        use std::sync::mpsc;

        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let address = listener.local_addr().unwrap();
        let (reset_tx, reset_rx) = mpsc::channel();
        let (ack_tx, ack_rx) = mpsc::channel();
        let server = std::thread::spawn(move || {
            let (mut stream, _) = listener.accept().unwrap();
            stream.set_read_timeout(Some(Duration::from_secs(2))).unwrap();
            let mut magic = [0; 4];
            stream.read_exact(&mut magic).unwrap();
            assert_eq!(&magic, b"TQA2");
            let mut header = [0; 5];
            stream.read_exact(&mut header).unwrap();
            assert_eq!(header[0], 1);
            let mut config = vec![0; u32::from_be_bytes(header[1..].try_into().unwrap()) as usize];
            stream.read_exact(&mut config).unwrap();
            stream.read_exact(&mut header).unwrap();
            assert_eq!(header, [3, 0, 0, 0, 8]);
            let mut generation = [0; 8];
            stream.read_exact(&mut generation).unwrap();
            assert_eq!(generation, 1u64.to_be_bytes());
            reset_tx.send(()).unwrap();
            ack_rx.recv_timeout(Duration::from_secs(2)).unwrap();

            // A syntactically valid ACK for the wrong generation is not READY.
            stream
                .write_all(&[5, 0, 0, 0, 8, 0, 0, 0, 0, 0, 0, 0, 2])
                .unwrap();
            let mut byte = [0; 1];
            assert_eq!(stream.read(&mut byte).unwrap(), 0);
        });

        let sender = Sender::connect(address, config()).unwrap();
        reset_rx.recv_timeout(Duration::from_secs(2)).unwrap();
        let mut frame = vec![0; 128];
        frame[..2].copy_from_slice(&[0x0b, 0x77]);
        frame[6] = 0xe1;
        assert!(sender.packet(Some(42), None, &frame));
        assert_eq!(sender.enqueued_packets(), 1);
        ack_tx.send(()).unwrap();
        let deadline = Instant::now() + Duration::from_secs(2);
        while sender.status() != 3 && Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(5));
        }
        assert_eq!(sender.status(), 3);
        assert_eq!(sender.failure_code(), FAILURE_INVALID_DATA);
        assert_eq!(sender.enqueued_packets(), 1);
        assert_eq!(sender.sent_packets(), 0);
        server.join().unwrap();
    }

    #[test]
    fn config_rejects_unverified_layout_and_injection() {
        let mut c = config();
        assert!(c.encode().is_ok());
        c.channels = 2;
        assert!(c.encode().is_err());
        c.channels = 6;
        c.token = "\"".repeat(64);
        assert!(c.encode().is_err());
    }

    #[test]
    fn config_encodes_and_validates_host_source_identity() {
        let c = config();
        let identity = SourceIdentity {
            media_id: "a".repeat(64),
            media_generation: 7,
            stream_index: 2,
        };
        let encoded = String::from_utf8(
            c.encode_with_source_identity(Some(&identity)).unwrap()).unwrap();
        assert!(encoded.contains("\"source_identity_version\":1"));
        assert!(encoded.contains(&format!("\"media_id\":\"{}\"", identity.media_id)));
        assert!(encoded.contains("\"media_generation\":7"));
        assert!(encoded.contains("\"stream_index\":2"));

        for invalid in [
            SourceIdentity { media_id: "A".repeat(64), ..identity.clone() },
            SourceIdentity { media_generation: 0, ..identity.clone() },
            SourceIdentity { stream_index: i32::MAX as u32 + 1, ..identity.clone() },
        ] {
            assert!(c.encode_with_source_identity(Some(&invalid)).is_err());
        }
    }

    #[test]
    fn framing_preserves_bytes_and_signed_timestamps() {
        let mut payload = Vec::new();
        payload.extend_from_slice(&(-7i64).to_be_bytes());
        payload.extend_from_slice(&UNKNOWN_TIMESTAMP.to_be_bytes());
        payload.extend_from_slice(&[0x0b, 0x77, 0, 255]);
        let wire = record(2, &payload).unwrap();
        assert_eq!(&wire[..5], &[2, 0, 0, 0, 20]);
        assert_eq!(&wire[5..], &payload);
        assert!(record(2, &vec![0; MAX_PAYLOAD + 1]).is_err());
    }

    #[test]
    fn queue_overflow_aborts_instead_of_dropping_a_packet() {
        let (tx, _rx) = mpsc::sync_channel(1);
        let sender = Sender { tx, alive: Arc::new(AtomicBool::new(true)), status: Arc::new(AtomicU8::new(0)), failure: Arc::new(AtomicU8::new(0)), enqueued_packets: Arc::new(AtomicU64::new(0)), sent_packets: Arc::new(AtomicU64::new(0)), queued_packets: Arc::new(AtomicUsize::new(0)), queued_bytes: Arc::new(AtomicUsize::new(0)), socket: Arc::new(Mutex::new(None)) };
        let mut frame = vec![0; 128]; frame[0..2].copy_from_slice(&[0x0b, 0x77]); frame[6] = 0xe1;
        assert!(sender.packet(Some(1), None, &frame));
        assert_eq!(sender.enqueued_packets(), 1);
        assert_eq!(sender.queued_packets(), 1);
        assert!(!sender.packet(Some(2), None, &frame));
        assert_eq!(sender.status(), 3);
        assert_eq!(sender.failure_code(), FAILURE_QUEUE_OVERFLOW);
    }

    #[test]
    fn abort_reports_local_abort_without_overwriting_worker_cause() {
        let (tx, _rx) = mpsc::sync_channel(1);
        let sender = Sender { tx, alive: Arc::new(AtomicBool::new(true)), status: Arc::new(AtomicU8::new(0)), failure: Arc::new(AtomicU8::new(0)), enqueued_packets: Arc::new(AtomicU64::new(0)), sent_packets: Arc::new(AtomicU64::new(0)), queued_packets: Arc::new(AtomicUsize::new(0)), queued_bytes: Arc::new(AtomicUsize::new(0)), socket: Arc::new(Mutex::new(None)) };
        sender.abort();
        assert_eq!(sender.failure_code(), FAILURE_LOCAL_ABORT);
        sender.abort();
        assert_eq!(sender.failure_code(), FAILURE_LOCAL_ABORT);
    }

    #[test]
    fn queue_overflow_has_a_distinct_failure_category() {
        let (tx, _rx) = mpsc::sync_channel(1);
        let mut frame = vec![0; 128];
        frame[..2].copy_from_slice(&[0x0b, 0x77]);
        frame[6] = 0xe1;
        let sender = Sender {
            tx,
            alive: Arc::new(AtomicBool::new(true)),
            status: Arc::new(AtomicU8::new(1)),
            failure: Arc::new(AtomicU8::new(0)),
            enqueued_packets: Arc::new(AtomicU64::new(0)),
            sent_packets: Arc::new(AtomicU64::new(0)),
            queued_packets: Arc::new(AtomicUsize::new(0)),
            queued_bytes: Arc::new(AtomicUsize::new(0)),
            socket: Arc::new(Mutex::new(None)),
        };
        assert!(sender.packet(Some(1), None, &frame));
        assert_eq!(sender.enqueued_packets(), 1);
        assert_eq!(sender.sent_packets(), 0);
        assert!(!sender.packet(Some(2), None, &frame));
        assert_eq!(sender.status(), 3);
        assert_eq!(sender.failure_code(), FAILURE_QUEUE_OVERFLOW);
        assert_eq!(sender.enqueued_packets(), 1);
        assert_eq!(sender.queued_packets(), 1);
    }

    #[test]
    fn queue_count_is_reserved_before_visibility_and_rolled_back_on_failure() {
        use std::sync::atomic::AtomicUsize;

        let queued = AtomicUsize::new(0);
        let queued_bytes = AtomicUsize::new(0);
        let observed = try_send_counted(true, 5, &queued, &queued_bytes, || {
            assert_eq!(queued.load(Ordering::Acquire), 1);
            assert_eq!(queued_bytes.load(Ordering::Acquire), 5);
            queued.fetch_sub(1, Ordering::AcqRel); // worker dequeues immediately
            queued_bytes.fetch_sub(5, Ordering::AcqRel);
            Ok::<_, ()>(())
        });
        assert!(matches!(observed, Ok(())));
        assert_eq!(queued.load(Ordering::Acquire), 0);
        assert_eq!(queued_bytes.load(Ordering::Acquire), 0);

        let failed = try_send_counted(true, 7, &queued, &queued_bytes, || {
            assert_eq!(queued.load(Ordering::Acquire), 1);
            assert_eq!(queued_bytes.load(Ordering::Acquire), 7);
            Err::<(), _>(mpsc::TrySendError::Full(()))
        });
        assert!(matches!(failed, Err(AdmissionError::Queue(mpsc::TrySendError::Full(())))));
        assert_eq!(queued.load(Ordering::Acquire), 0);
        assert_eq!(queued_bytes.load(Ordering::Acquire), 0);

        // Non-packet control records do not consume the packet-depth counter.
        let control = try_send_counted(false, 3, &queued, &queued_bytes, || Ok::<_, ()>(()));
        assert!(matches!(control, Ok(())));
        assert_eq!(queued.load(Ordering::Acquire), 0);
        assert_eq!(queued_bytes.load(Ordering::Acquire), 3);
    }

    #[test]
    fn sender_byte_limit_is_fail_closed_and_releases_budget_on_dequeue() {
        let (tx, rx) = mpsc::sync_channel(QUEUE_RECORDS);
        let sender = Sender {
            tx,
            alive: Arc::new(AtomicBool::new(true)),
            status: Arc::new(AtomicU8::new(1)),
            failure: Arc::new(AtomicU8::new(0)),
            enqueued_packets: Arc::new(AtomicU64::new(0)),
            sent_packets: Arc::new(AtomicU64::new(0)),
            queued_packets: Arc::new(AtomicUsize::new(0)),
            queued_bytes: Arc::new(AtomicUsize::new(0)),
            socket: Arc::new(Mutex::new(None)),
        };
        let frame = vec![0x0b, 0x77, 0, 0, 0, 0x40, 0xe1]
            .into_iter().chain(std::iter::repeat(0).take(121)).collect::<Vec<_>>();
        let packet = frame.repeat(2047);
        let expected_record_bytes = packet.len() + 24 + 5;
        assert!(expected_record_bytes < MAX_PAYLOAD);

        for pts in 0..4 {
            assert!(sender.packet(Some(pts), None, &packet));
        }
        assert_eq!(sender.queued_packets(), 4);
        assert_eq!(sender.queued_bytes.load(Ordering::Acquire), expected_record_bytes * 4);
        assert!(!sender.packet(Some(4), None, &packet));
        assert_eq!(sender.status(), 3);
        assert_eq!(sender.failure_code(), FAILURE_QUEUE_OVERFLOW);
        assert_eq!(sender.enqueued_packets(), 4);

        for _ in 0..4 {
            let message = rx.try_recv().unwrap();
            sender.queued_packets.fetch_sub(1, Ordering::AcqRel);
            sender.queued_bytes.fetch_sub(message.len(), Ordering::AcqRel);
        }
        assert_eq!(sender.queued_packets(), 0);
        assert_eq!(sender.queued_bytes.load(Ordering::Acquire), 0);
    }

    #[test]
    fn rejects_incomplete_stereo_and_non_ac3_frames() {
        let mut frame = vec![0; 128]; frame[0..2].copy_from_slice(&[0x0b, 0x77]); frame[6] = 0xe1;
        assert!(valid_ac3_51(&frame));
        assert!(!valid_ac3_51(&frame[..127]));
        frame[6] = 0x40; assert!(!valid_ac3_51(&frame));
        frame[6] = 0xe1; frame[5] = 11 << 3; assert!(!valid_ac3_51(&frame));
    }

    #[test]
    fn handshake_ack_precedes_generation_packet() {
        use std::net::TcpListener;
        use std::sync::mpsc;
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let address = listener.local_addr().unwrap();
        let (reset_tx, reset_rx) = mpsc::channel();
        let (ack_tx, ack_rx) = mpsc::channel();
        let server = std::thread::spawn(move || {
            let (mut stream, _) = listener.accept().unwrap();
            stream.set_read_timeout(Some(Duration::from_secs(2))).unwrap();
            let mut magic = [0; 4]; stream.read_exact(&mut magic).unwrap(); assert_eq!(&magic, b"TQA2");
            let mut header = [0; 5]; stream.read_exact(&mut header).unwrap(); assert_eq!(header[0], 1);
            let length = u32::from_be_bytes(header[1..5].try_into().unwrap()) as usize;
            let mut config = vec![0; length]; stream.read_exact(&mut config).unwrap();
            let mut reset = [0; 13]; stream.read_exact(&mut reset).unwrap();
            assert_eq!(reset, [3,0,0,0,8,0,0,0,0,0,0,0,1]);
            reset_tx.send(()).unwrap();
            ack_rx.recv_timeout(Duration::from_secs(2)).unwrap();
            stream.write_all(&[5,0,0,0,8,0,0,0,0,0,0,0,1]).unwrap();
            stream.read_exact(&mut header).unwrap(); assert_eq!(header[0], 2);
            let length = u32::from_be_bytes(header[1..5].try_into().unwrap()) as usize;
            let mut body = vec![0; length]; stream.read_exact(&mut body).unwrap();
            assert_eq!(&body[..8], &1u64.to_be_bytes());
            assert_eq!(&body[8..16], &42i64.to_be_bytes());
        });
        let sender = Sender::connect(address, config()).unwrap();
        reset_rx.recv_timeout(Duration::from_secs(2)).unwrap();
        assert!(!sender.ready_for_packets());
        ack_tx.send(()).unwrap();
        let deadline = Instant::now() + Duration::from_secs(2);
        while !sender.ready_for_packets() && Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(5));
        }
        assert!(sender.ready_for_packets());
        let mut frame = vec![0; 128]; frame[..2].copy_from_slice(&[0x0b, 0x77]); frame[6] = 0xe1;
        assert!(sender.packet(Some(42), None, &frame));
        assert_eq!(sender.enqueued_packets(), 1);
        server.join().unwrap();
        assert_eq!(sender.sent_packets(), 1);
        assert_eq!(sender.queued_packets(), 0);
    }

    #[test]
    fn denied_guard_prevents_connection() {
        use std::net::TcpListener;
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        listener.set_nonblocking(true).unwrap();
        let sender = Sender::connect_guarded(listener.local_addr().unwrap(), config(), Arc::new(|| false)).unwrap();
        let deadline = std::time::Instant::now() + Duration::from_secs(2);
        while sender.status() != 3 && std::time::Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(5));
        }
        assert_eq!(sender.status(), 3);
        assert_eq!(sender.failure_code(), FAILURE_GUARD_REVOKED);
        assert_eq!(listener.accept().unwrap_err().kind(), io::ErrorKind::WouldBlock);
    }

    #[test]
    fn actual_mute_confirmation_is_bound_and_revocable() {
        let gate = Arc::new(test_route_mute::RouteMute::default());
        assert!(gate.prepare(8, "session", "source"));
        let generation = gate.register_output();
        assert!(!gate.confirmed(8, "session", "source"));
        gate.silence(generation, &mut [0.5]);
        assert!(gate.confirmed(8, "session", "source"));
        assert!(!gate.confirmed(8, "other", "source"));
        assert!(!gate.confirmed(8, "session", "other"));
        assert!(!gate.confirmed(9, "session", "source"));
        gate.invalidate();
        gate.silence(generation, &mut [0.5]);
        assert!(!gate.confirmed(8, "session", "source"));
    }

    #[test]
    fn revoked_guard_closes_idle_connection() {
        use std::net::TcpListener;
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let allowed = Arc::new(AtomicBool::new(true));
        let check = allowed.clone();
        let sender = Sender::connect_guarded(listener.local_addr().unwrap(), config(), Arc::new(move || check.load(Ordering::Acquire))).unwrap();
        let (mut stream, _) = listener.accept().unwrap();
        stream.set_read_timeout(Some(Duration::from_secs(2))).unwrap();
        let mut magic = [0; 4]; stream.read_exact(&mut magic).unwrap();
        let mut header = [0; 5]; stream.read_exact(&mut header).unwrap();
        let mut body = vec![0; u32::from_be_bytes(header[1..5].try_into().unwrap()) as usize];
        stream.read_exact(&mut body).unwrap();
        let mut reset = [0; 13]; stream.read_exact(&mut reset).unwrap();
        stream.write_all(&[5,0,0,0,8,0,0,0,0,0,0,0,1]).unwrap();
        allowed.store(false, Ordering::Release);
        let mut byte = [0; 1];
        assert_eq!(stream.read(&mut byte).unwrap(), 0);
        let deadline = std::time::Instant::now() + Duration::from_secs(2);
        while sender.status() != 3 && std::time::Instant::now() < deadline { std::thread::sleep(Duration::from_millis(5)); }
        assert_eq!(sender.status(), 3);
        assert_eq!(sender.failure_code(), FAILURE_GUARD_REVOKED);
    }
}
