//! Shared producer/callback operations. Queue units are always complete frames.
use crossbeam_channel::Receiver;
use std::sync::atomic::{AtomicU64, Ordering};

pub type StereoFrame = (f32, f32);

/// Ignore an incomplete trailing sample rather than pairing it with a later buffer.
pub fn frames(samples: &[f32]) -> impl Iterator<Item = StereoFrame> + '_ {
    samples.chunks_exact(2).map(|pair| (pair[0], pair[1]))
}

/// Underruns are counted in scalar samples, as in the original callback.
pub fn render(receiver: &Receiver<StereoFrame>, output: &mut [StereoFrame], volume: f32, underruns: &AtomicU64) {
    for frame in output {
        let (left, right) = receiver.try_recv().unwrap_or_else(|_| {
            underruns.fetch_add(2, Ordering::Relaxed);
            (0.0, 0.0)
        });
        *frame = (left * volume, right * volume);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crossbeam_channel::bounded;
    use std::sync::atomic::Ordering;

    #[test]
    fn producer_and_callback_keep_pairs_and_count_scalar_underruns() {
        let (tx, rx) = bounded(2);
        for f in frames(&[1.0, 2.0, 3.0, 4.0, 99.0]) { tx.send(f).unwrap(); }
        assert_eq!(tx.len() * 2, 4);
        let count = AtomicU64::new(0);
        let mut out = [(9.0, 9.0); 3];
        render(&rx, &mut out, 0.5, &count);
        assert_eq!(out, [(0.5, 1.0), (1.5, 2.0), (0.0, 0.0)]);
        assert_eq!(count.load(Ordering::Relaxed), 2);
    }

    #[test]
    fn full_queue_cannot_accept_half_a_frame_and_recovery_preserves_order() {
        let (tx, rx) = bounded(1);
        tx.send((1.0, 2.0)).unwrap();
        assert!(tx.try_send((3.0, 4.0)).is_err());
        let count = AtomicU64::new(0);
        let mut out = [(0.0, 0.0)];
        render(&rx, &mut out, 1.0, &count);
        assert_eq!(out[0], (1.0, 2.0));
        tx.send((3.0, 4.0)).unwrap();
        render(&rx, &mut out, 1.0, &count);
        assert_eq!(out[0], (3.0, 4.0));
    }
}