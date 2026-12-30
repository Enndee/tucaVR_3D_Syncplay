//! Synchronous queue reset. This does not flush buffers already handed to Oboe.
use crate::callback_gate::CallbackGate;
use crate::stereo_frames::{self, StereoFrame};
use crossbeam_channel::{bounded, Receiver, Sender, TrySendError};
use std::sync::{Arc, atomic::{AtomicU64, Ordering}};
use std::time::{Duration, Instant};

struct Gates { callback: CallbackGate, producer: CallbackGate, generation: AtomicU64 }

#[derive(Clone)]
pub struct FrameSender { sender: Sender<StereoFrame>, gates: Arc<Gates>, generation: u64 }
pub struct FrameReceiver { receiver: Receiver<StereoFrame>, gates: Arc<Gates> }

#[derive(Debug, PartialEq)]
pub enum SendError { Closed, Stale, Full, Disconnected }
#[derive(Debug, PartialEq)]
pub enum FlushError { AlreadyClosed, TimedOut, GenerationExhausted }

pub fn queue(capacity: usize) -> (FrameSender, FrameReceiver) {
    let (sender, receiver) = bounded(capacity);
    let gates = Arc::new(Gates { callback: CallbackGate::new(), producer: CallbackGate::new(), generation: AtomicU64::new(0) });
    (FrameSender { sender, gates: gates.clone(), generation: 0 }, FrameReceiver { receiver, gates })
}

impl FrameSender {
    pub fn len(&self) -> usize { self.sender.len() }
    pub(crate) fn current_generation(&self) -> Self {
        Self { sender: self.sender.clone(), gates: self.gates.clone(), generation: self.gates.generation.load(Ordering::Acquire) }
    }
    pub fn try_send(&self, frame: StereoFrame) -> Result<(), SendError> {
        let _permit = self.gates.producer.enter_producer().ok_or(SendError::Closed)?;
        if self.generation != self.gates.generation.load(Ordering::Acquire) { return Err(SendError::Stale); }
        self.sender.try_send(frame).map_err(|error| match error {
            TrySendError::Full(_) => SendError::Full,
            TrySendError::Disconnected(_) => SendError::Disconnected,
        })
    }
}

impl FrameReceiver {
    /// The permit includes all output-buffer accesses, including route muting.
    pub fn with_callback(&self, output: &mut [StereoFrame], f: impl FnOnce(&Receiver<StereoFrame>, &mut [StereoFrame])) {
        if let Some(_permit) = self.gates.callback.try_enter() {
            f(&self.receiver, output);
        } else {
            output.fill((0.0, 0.0));
        }
    }
    pub fn render(&self, output: &mut [StereoFrame], volume: f32, underruns: &AtomicU64, finish: impl FnOnce(&mut [StereoFrame])) {
        self.with_callback(output, |receiver, output| {
            stereo_frames::render(receiver, output, volume, underruns);
            finish(output);
        });
    }
    /// Closes both gates before waiting. Any failure leaves admission closed.
    pub fn flush(&self, timeout: Duration) -> Result<(), FlushError> {
        let callback = self.gates.callback.try_close().ok_or(FlushError::AlreadyClosed)?;
        let producer = self.gates.producer.try_close().ok_or(FlushError::AlreadyClosed)?;
        let start = Instant::now();
        while !callback.is_quiescent() || !producer.is_quiescent() {
            if start.elapsed() >= timeout { return Err(FlushError::TimedOut); }
            std::thread::sleep(Duration::from_millis(1).min(timeout.saturating_sub(start.elapsed())));
        }
        let next = self.gates.generation.load(Ordering::Relaxed).checked_add(1).ok_or(FlushError::GenerationExhausted)?;
        while self.receiver.try_recv().is_ok() {}
        self.gates.generation.store(next, Ordering::Release);
        // Open the callback before producers; there is no deferred drain.
        callback.reopen().map_err(|_| FlushError::AlreadyClosed)?;
        producer.reopen().map_err(|_| FlushError::AlreadyClosed)?;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::mpsc;
    use std::thread;

    #[test]
    fn concurrent_callback_flush_drains_old_and_preserves_new_frames() {
        let (tx, rx) = queue(4);
        let rx = Arc::new(rx);
        tx.try_send((1.0, 2.0)).unwrap();
        let (entered_tx, entered_rx) = mpsc::channel();
        let (release_tx, release_rx) = mpsc::channel();
        let callback_rx = rx.clone();
        let callback = thread::spawn(move || {
            let mut output = [(0.0, 0.0)];
            callback_rx.with_callback(&mut output, |_, _| {
                entered_tx.send(()).unwrap();
                release_rx.recv().unwrap();
            });
        });
        entered_rx.recv().unwrap();
        let flush_rx = rx.clone();
        let (done_tx, done_rx) = mpsc::channel();
        let flush = thread::spawn(move || done_tx.send(flush_rx.flush(Duration::from_secs(2))).unwrap());
        // Wait until producer admission is closed; flush must still wait for callback.
        let deadline = Instant::now() + Duration::from_secs(1);
        while tx.try_send((3.0, 4.0)) != Err(SendError::Closed) {
            assert!(Instant::now() < deadline, "flush did not close producer admission");
            thread::yield_now();
        }
        assert!(done_rx.try_recv().is_err());
        let mut silent = [(9.0, 9.0)];
        rx.with_callback(&mut silent, |_, _| panic!("closed callback admitted"));
        assert_eq!(silent, [(0.0, 0.0)]);
        release_tx.send(()).unwrap();
        callback.join().unwrap();
        assert_eq!(done_rx.recv_timeout(Duration::from_secs(2)).unwrap(), Ok(()));
        flush.join().unwrap();
        assert_eq!(tx.try_send((7.0, 8.0)), Err(SendError::Stale));
        let tx = tx.current_generation();
        tx.try_send((5.0, 6.0)).unwrap();
        let mut output = [(0.0, 0.0)];
        rx.render(&mut output, 1.0, &AtomicU64::new(0), |_| {});
        assert_eq!(output, [(5.0, 6.0)]);
    }

    #[test]
    fn timeout_leaves_both_sides_closed_and_does_not_drain() {
        let (tx, rx) = queue(2);
        let rx = Arc::new(rx);
        tx.try_send((1.0, 2.0)).unwrap();
        let (entered_tx, entered_rx) = mpsc::channel();
        let (release_tx, release_rx) = mpsc::channel();
        let callback_rx = rx.clone();
        let callback = thread::spawn(move || {
            callback_rx.with_callback(&mut [(0.0, 0.0)], |_, _| {
                entered_tx.send(()).unwrap();
                release_rx.recv().unwrap();
            });
        });
        entered_rx.recv().unwrap();
        assert_eq!(rx.flush(Duration::from_millis(10)), Err(FlushError::TimedOut));
        release_tx.send(()).unwrap();
        callback.join().unwrap();
        assert_eq!(tx.len(), 1);
        assert_eq!(tx.try_send((3.0, 4.0)), Err(SendError::Closed));
        assert_eq!(rx.flush(Duration::ZERO), Err(FlushError::AlreadyClosed));
        let mut output = [(9.0, 9.0)];
        rx.render(&mut output, 1.0, &AtomicU64::new(0), |_| panic!("closed"));
        assert_eq!(output, [(0.0, 0.0)]);
    }
}