//! Nonblocking callback admission fence for an externally serialized seek owner.
//!
//! This does not pause Oboe, flush Android buffers, fence a producer, or prove
//! that a callback has returned to Oboe. The callback must hold its permit
//! through its final access to the queue, output buffer and epoch state. A
//! rejected callback must produce silence and not access epoch-owned state.
//! The seek owner must park/fence producers before draining and must not publish
//! readiness until the queue reset and all other seek barriers are complete.

use std::sync::atomic::{AtomicUsize, Ordering};

const CLOSED: usize = 1usize << (usize::BITS - 1);
const COUNT: usize = CLOSED - 1;

pub struct CallbackGate {
    state: AtomicUsize,
}

impl CallbackGate {
    pub const fn new() -> Self {
        Self { state: AtomicUsize::new(0) }
    }

    /// A single attempt: bounded callback work even under contention.
    pub fn try_enter(&self) -> Option<CallbackPermit<'_>> {
        let state = self.state.load(Ordering::Acquire);
        if state & CLOSED != 0 || state & COUNT == COUNT {
            return None;
        }
        self.state.compare_exchange(state, state + 1, Ordering::AcqRel, Ordering::Acquire)
            .ok().map(|_| CallbackPermit { gate: self })
    }

    /// Producer-side admission retries contention; never use on the callback.
    pub fn enter_producer(&self) -> Option<CallbackPermit<'_>> {
        let mut state = self.state.load(Ordering::Acquire);
        loop {
            if state & CLOSED != 0 || state & COUNT == COUNT { return None; }
            match self.state.compare_exchange_weak(state, state + 1, Ordering::AcqRel, Ordering::Acquire) {
                Ok(_) => return Some(CallbackPermit { gate: self }),
                Err(current) => state = current,
            }
        }
    }

    /// Claim exclusive reset ownership. A concurrent/unfinished reset fails.
    /// This method is not for the real-time callback.
    pub fn try_close(&self) -> Option<ClosedGate<'_>> {
        let old = self.state.fetch_or(CLOSED, Ordering::AcqRel);
        if old & CLOSED == 0 { Some(ClosedGate { gate: self }) } else { None }
    }
}

impl Default for CallbackGate {
    fn default() -> Self { Self::new() }
}

pub struct CallbackPermit<'a> { gate: &'a CallbackGate }

impl Drop for CallbackPermit<'_> {
    fn drop(&mut self) {
        self.gate.state.fetch_sub(1, Ordering::Release);
    }
}

/// Dropping this token leaves admission closed (fail-closed). Poll off the
/// callback thread, with cancellation/timeout managed by the caller.
pub struct ClosedGate<'a> { gate: &'a CallbackGate }

impl ClosedGate<'_> {
    pub fn is_quiescent(&self) -> bool {
        self.gate.state.load(Ordering::Acquire) == CLOSED
    }

    /// Reopen only after quiescence and reset. On failure the token is returned.
    pub fn reopen(self) -> Result<(), Self> {
        if self.gate.state.compare_exchange(CLOSED, 0, Ordering::AcqRel, Ordering::Acquire).is_ok() {
            Ok(())
        } else {
            Err(self)
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::{Arc, mpsc};
    use std::thread;

    #[test]
    fn paused_without_callbacks_can_reset_and_reopen() {
        let gate = CallbackGate::new();
        let closed = gate.try_close().unwrap();
        assert!(closed.is_quiescent());
        assert!(gate.try_enter().is_none());
        assert!(closed.reopen().is_ok());
        assert!(gate.try_enter().is_some());
    }

    #[test]
    fn in_flight_callback_fences_reset_and_new_callbacks_render_silence() {
        let gate = Arc::new(CallbackGate::new());
        let (entered_tx, entered_rx) = mpsc::channel();
        let (release_tx, release_rx) = mpsc::channel();
        let callback_gate = gate.clone();
        let callback = thread::spawn(move || {
            let _permit = callback_gate.try_enter().unwrap();
            entered_tx.send(()).unwrap();
            release_rx.recv().unwrap(); // models an in-flight old buffer write
        });
        entered_rx.recv().unwrap();
        let closed = gate.try_close().unwrap();
        assert!(!closed.is_quiescent());
        let closed = match closed.reopen() { Err(token) => token, Ok(()) => panic!("early reopen") };
        let mut output = [7.0_f32; 4];
        if gate.try_enter().is_none() { output.fill(0.0); }
        assert_eq!(output, [0.0; 4]);
        assert!(gate.try_close().is_none());
        release_tx.send(()).unwrap();
        callback.join().unwrap();
        assert!(closed.is_quiescent());
        assert!(closed.reopen().is_ok());
        assert!(gate.try_enter().is_some());
    }

    #[test]
    fn abandoned_reset_stays_closed() {
        let gate = CallbackGate::new();
        drop(gate.try_close().unwrap());
        assert!(gate.try_enter().is_none());
        assert!(gate.try_close().is_none());
    }
}