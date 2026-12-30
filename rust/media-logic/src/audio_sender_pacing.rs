//! Host-testable pacing policy for the selected-track audio sender.
//!
//! The paused startup prefix must cover the server's scheduled presentation lead
//! plus its minimum PCM priming window, while remaining inside a bounded queue.

/// Maximum movie-time lead while the shared session remains paused.
///
/// 1.5 s covers the host's 1 s presentation lead, its 200 ms PCM priming
/// minimum and a 300 ms scheduling margin. AC-3 at 48 kHz carries 1,536
/// samples per packet (32 ms), so the prefix is at most 48 records including
/// the initial boundary packet, below the receiver's 64-record queue. Keep
/// this aligned with the live-audio policy on the host.
pub const LIVE_PRESTART_AHEAD_SECONDS: f64 = 1.5;

#[derive(Debug, PartialEq)]
pub enum Pace {
    Wait,
    Send,
    Abort,
}

/// Decide whether one selected-track packet is timely for the shared clock.
pub fn pace(
    pts_seconds: f64,
    master_seconds: f64,
    pts: i64,
    dts: Option<i64>,
    previous_pts: Option<i64>,
    previous_dts: Option<i64>,
    max_ahead_seconds: f64,
) -> Pace {
    if !master_seconds.is_finite()
        || !pts_seconds.is_finite()
        || pts_seconds < master_seconds - 1.0
        || !max_ahead_seconds.is_finite()
        || !(0.0..=LIVE_PRESTART_AHEAD_SECONDS).contains(&max_ahead_seconds)
        || previous_pts.map_or(false, |old| pts < old)
        || dts.zip(previous_dts).map_or(false, |(d, old)| d < old)
    {
        Pace::Abort
    } else if pts_seconds <= master_seconds + max_ahead_seconds {
        Pace::Send
    } else {
        Pace::Wait
    }
}

#[cfg(test)]
mod tests {
    use super::{pace, Pace, LIVE_PRESTART_AHEAD_SECONDS};

    #[test]
    fn paused_prefix_covers_scheduled_start_and_primes_without_filling_queue() {
        const RECEIVER_QUEUE_RECORDS: usize = 64;
        const AC3_FRAME_SECONDS: f64 = 1_536.0 / 48_000.0;
        const PRESENTATION_LEAD_SECONDS: f64 = 1.0;
        const MINIMUM_PRIME_SECONDS: f64 = 9_600.0 / 48_000.0;
        let maximum_records = (LIVE_PRESTART_AHEAD_SECONDS / AC3_FRAME_SECONDS).ceil() as usize + 1;

        assert!(LIVE_PRESTART_AHEAD_SECONDS >=
            PRESENTATION_LEAD_SECONDS + MINIMUM_PRIME_SECONDS + 0.3);
        assert!(maximum_records < RECEIVER_QUEUE_RECORDS);
        assert!(maximum_records < crate::encoded_audio_transport::MAX_QUEUED_RECORDS);
        assert_eq!(crate::encoded_audio_transport::MAX_QUEUED_RECORDS, RECEIVER_QUEUE_RECORDS);
        assert_eq!(
            pace(1.45, 0.0, 145, Some(145), None, None, LIVE_PRESTART_AHEAD_SECONDS),
            Pace::Send,
        );
        assert_eq!(
            pace(1.51, 0.0, 151, Some(151), None, None, LIVE_PRESTART_AHEAD_SECONDS),
            Pace::Wait,
        );
    }

    #[test]
    fn pacing_waits_for_clock_and_aborts_regression_or_stale_data() {
        assert_eq!(pace(2.0, 1.0, 2, Some(2), Some(1), Some(1), 0.050), Pace::Wait);
        assert_eq!(pace(1.04, 1.0, 2, Some(2), Some(1), Some(1), 0.050), Pace::Send);
        assert_eq!(pace(1.0, 1.0, 0, None, Some(1), None, 0.050), Pace::Abort);
        assert_eq!(pace(0.0, 2.0, 2, None, None, None, 0.050), Pace::Abort);
        assert_eq!(pace(1.0, f64::NAN, 2, None, None, None, 0.050), Pace::Abort);
        assert_eq!(pace(1.2, 0.0, 120, Some(120), None, None, 1.6), Pace::Abort);
    }
}
