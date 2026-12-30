//! Offline-only sender queue experiment for a future committed audio route.
//!
//! Not connected to playback or the existing TQA2 sender. The caller must tag
//! each packet when it is observed, not later when it is sent. Pre-commit
//! observations may be staged under their sender-local admission generation,
//! but a commit discards them rather than relabeling them with a future permit.
//! This cannot establish the provenance or physical timing of upstream data.
use std::collections::VecDeque;

const DEFAULT_MAX_PACKET_BYTES: usize = 262_144;
const DEFAULT_MAX_QUEUE_BYTES: usize = 1_048_576;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Stamp(u64);

#[derive(Debug, PartialEq, Eq)]
pub enum QueueError {
    StaleEpoch,
    InvalidPacket,
    Overflow,
}

pub struct CommitPacketQueue {
    epoch: u64,
    committed: bool,
    staging_allowed: bool,
    permit: Option<[u8; 32]>,
    min_pts: i64,
    last_pts: Option<i64>,
    limit: usize,
    max_packet_bytes: usize,
    max_queue_bytes: usize,
    queued_bytes: usize,
    packets: VecDeque<(Stamp, i64, Vec<u8>)>,
}

impl CommitPacketQueue {
    pub fn new(limit: usize) -> Self {
        Self::with_limits(limit, DEFAULT_MAX_PACKET_BYTES, DEFAULT_MAX_QUEUE_BYTES)
    }

    /// Create a queue with explicit record, per-packet, and aggregate byte bounds.
    pub fn with_limits(limit: usize, max_packet_bytes: usize, max_queue_bytes: usize) -> Self {
        assert!(limit > 0 && max_packet_bytes > 0 && max_queue_bytes > 0);
        Self {
            epoch: 0,
            committed: false,
            staging_allowed: true,
            permit: None,
            min_pts: 0,
            last_pts: None,
            limit,
            max_packet_bytes,
            max_queue_bytes,
            queued_bytes: 0,
            packets: VecDeque::new(),
        }
    }

    pub fn queued_bytes(&self) -> usize {
        self.queued_bytes
    }

    /// Capture the current generation at packet observation, even before commit.
    pub fn stamp(&self) -> Stamp {
        Stamp(self.epoch)
    }

    /// Commit fences every previous stamp and clears all queued observations.
    pub fn commit(&mut self, epoch: u64, permit: [u8; 32], min_pts: i64) -> Result<(), QueueError> {
        if epoch == 0 || epoch <= self.epoch {
            return Err(QueueError::StaleEpoch);
        }
        self.packets.clear();
        self.queued_bytes = 0;
        self.epoch = epoch;
        self.permit = Some(permit);
        self.min_pts = min_pts;
        self.last_pts = None;
        self.committed = true;
        self.staging_allowed = true;
        Ok(())
    }

    /// Stage an observation using the admission generation captured when the
    /// packet was observed. Packets may be observed before commit, but they
    /// remain uncommitted and are discarded by `commit`.
    pub fn observe(&mut self, stamp: Stamp, pts: i64, packet: Vec<u8>) -> Result<(), QueueError> {
        if stamp.0 != self.epoch || (!self.committed && !self.staging_allowed) {
            return Err(QueueError::StaleEpoch);
        }
        if packet.is_empty()
            || packet.len() > self.max_packet_bytes
            || (self.committed && pts < self.min_pts)
            || self.last_pts.is_some_and(|last| pts < last)
        {
            self.revoke();
            return Err(QueueError::InvalidPacket);
        }
        let next_bytes = self.queued_bytes.checked_add(packet.len());
        if self.packets.len() >= self.limit
            || next_bytes.is_none_or(|bytes| bytes > self.max_queue_bytes)
        {
            self.revoke();
            return Err(QueueError::Overflow);
        }
        self.last_pts = Some(pts);
        self.queued_bytes = next_bytes.expect("validated queue byte count");
        self.packets.push_back((stamp, pts, packet));
        Ok(())
    }

    pub fn pop(&mut self) -> Option<(u64, [u8; 32], i64, Vec<u8>)> {
        if !self.committed {
            return None;
        }
        let permit = self.permit?;
        while self
            .packets
            .front()
            .is_some_and(|(stamp, _, _)| stamp.0 != self.epoch)
        {
            if let Some((_, _, data)) = self.packets.pop_front() {
                self.queued_bytes -= data.len();
            }
        }
        self.packets.pop_front().map(|(_, pts, data)| {
            self.queued_bytes -= data.len();
            (self.epoch, permit, pts, data)
        })
    }

    pub fn revoke(&mut self) {
        self.committed = false;
        self.staging_allowed = false;
        self.permit = None;
        self.packets.clear();
        self.queued_bytes = 0;
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn precommit_stamps_cannot_be_relabeled() {
        let mut q = CommitPacketQueue::new(2);
        let old = q.stamp();
        q.observe(old, 100, vec![1]).unwrap();
        assert_eq!(q.pop(), None);
        q.commit(1, [7; 32], 100).unwrap();
        assert_eq!(q.queued_bytes(), 0);
        assert_eq!(q.observe(old, 100, vec![1]), Err(QueueError::StaleEpoch));
        let fresh = q.stamp();
        q.observe(fresh, 101, vec![2]).unwrap();
        assert_eq!(q.pop(), Some((1, [7; 32], 101, vec![2])));
    }

    #[test]
    fn discontinuity_and_overflow_fail_closed_and_clear() {
        let mut q = CommitPacketQueue::new(1);
        q.commit(1, [1; 32], 10).unwrap();
        let stamp = q.stamp();
        q.observe(stamp, 10, vec![1]).unwrap();
        assert_eq!(q.observe(stamp, 11, vec![2]), Err(QueueError::Overflow));
        assert_eq!(q.pop(), None);
        assert_eq!(q.observe(stamp, 12, vec![3]), Err(QueueError::StaleEpoch));
        q.commit(2, [2; 32], 20).unwrap();
        assert_eq!(q.observe(stamp, 20, vec![1]), Err(QueueError::StaleEpoch));
        let fresh = q.stamp();
        assert_eq!(
            q.observe(fresh, 19, vec![1]),
            Err(QueueError::InvalidPacket)
        );
        assert_eq!(q.pop(), None);
        assert_eq!(q.commit(2, [3; 32], 0), Err(QueueError::StaleEpoch));
    }

    #[test]
    fn a_new_commit_discards_queued_packets() {
        let mut q = CommitPacketQueue::new(2);
        q.commit(1, [1; 32], 0).unwrap();
        q.observe(q.stamp(), 0, vec![1]).unwrap();
        assert_eq!(q.queued_bytes(), 1);
        q.commit(2, [2; 32], 0).unwrap();
        assert_eq!(q.pop(), None);
        assert_eq!(q.queued_bytes(), 0);
    }

    #[test]
    fn byte_limit_overflow_revokes_and_clears_the_queue() {
        let mut q = CommitPacketQueue::with_limits(4, 4, 5);
        q.commit(1, [1; 32], 0).unwrap();
        let stamp = q.stamp();
        q.observe(stamp, 0, vec![1, 2, 3]).unwrap();
        assert_eq!(q.queued_bytes(), 3);
        assert_eq!(
            q.observe(stamp, 1, vec![4, 5, 6]),
            Err(QueueError::Overflow)
        );
        assert_eq!(q.queued_bytes(), 0);
        assert_eq!(q.pop(), None);
        assert_eq!(q.observe(stamp, 2, vec![7]), Err(QueueError::StaleEpoch));
    }

    #[test]
    fn packet_size_is_bounded_and_pop_releases_byte_budget() {
        let mut q = CommitPacketQueue::with_limits(4, 3, 5);
        q.commit(1, [1; 32], 0).unwrap();
        let stamp = q.stamp();
        assert_eq!(
            q.observe(stamp, 0, vec![1, 2, 3, 4]),
            Err(QueueError::InvalidPacket)
        );
        assert_eq!(q.queued_bytes(), 0);

        q.commit(2, [2; 32], 0).unwrap();
        let fresh = q.stamp();
        q.observe(fresh, 0, vec![1, 2, 3]).unwrap();
        assert_eq!(q.pop(), Some((2, [2; 32], 0, vec![1, 2, 3])));
        assert_eq!(q.queued_bytes(), 0);
        q.observe(fresh, 1, vec![4, 5, 6]).unwrap();
        assert_eq!(q.queued_bytes(), 3);
    }

    #[test]
    fn default_packet_and_aggregate_byte_limits_are_enforced() {
        let mut q = CommitPacketQueue::new(8);
        q.commit(1, [1; 32], 0).unwrap();
        let stamp = q.stamp();
        let max_packet = vec![7; DEFAULT_MAX_PACKET_BYTES];
        for pts in 0..4 {
            q.observe(stamp, pts, max_packet.clone()).unwrap();
        }
        assert_eq!(q.queued_bytes(), DEFAULT_MAX_QUEUE_BYTES);
        assert_eq!(q.observe(stamp, 4, vec![8]), Err(QueueError::Overflow));
        assert_eq!(q.queued_bytes(), 0);
        assert_eq!(q.pop(), None);

        q.commit(2, [2; 32], 0).unwrap();
        assert_eq!(
            q.observe(q.stamp(), 0, vec![9; DEFAULT_MAX_PACKET_BYTES + 1]),
            Err(QueueError::InvalidPacket)
        );
        assert_eq!(q.queued_bytes(), 0);
    }
}
