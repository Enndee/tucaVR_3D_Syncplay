#[derive(Debug, Default)]
pub struct PrerollState {
    awaiting_landing: bool,
    catching_up: bool,
}

impl PrerollState {
    pub fn idle() -> Self {
        Self {
            awaiting_landing: false,
            catching_up: false,
        }
    }

    pub fn begin(&mut self) {
        self.awaiting_landing = true;
        self.catching_up = true;
    }

    pub fn is_awaiting_landing(&self) -> bool {
        self.awaiting_landing
    }

    pub fn is_active(&self) -> bool {
        self.catching_up
    }

    pub fn should_skip_packet(&mut self, is_key: bool, lag: f64, threshold: f64) -> bool {
        if self.catching_up {
            if lag <= threshold {
                self.catching_up = false;
            } else {
                return false;
            }
        }
        lag > threshold && !is_key
    }

    pub fn take_landing(&mut self) -> bool {
        if self.awaiting_landing {
            self.awaiting_landing = false;
            true
        } else {
            false
        }
    }
}

/// A sync seek decodes from an earlier keyframe, but must not present it as
/// the requested position. `None` preserves ordinary player seek behavior.
pub fn before_sync_target(pts: f64, target: Option<f64>) -> bool {
    matches!(target, Some(t) if pts.is_finite() && t.is_finite() && pts < t)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sync_seek_drops_early_decoded_frames_but_not_the_target() {
        let target = Some(205.353925);
        assert!(before_sync_target(202.826736, target));
        assert!(before_sync_target(205.353924, target));
        assert!(!before_sync_target(205.353925, target));
        assert!(!before_sync_target(205.37, target));
        assert!(!before_sync_target(202.826736, None));
        assert!(!before_sync_target(f64::NAN, target));
    }

    #[test]
    fn inactive_by_default_never_claims_a_landing_frame() {
        let mut preroll = PrerollState::idle();
        assert!(!preroll.is_active());
        assert!(!preroll.take_landing());
        assert!(!preroll.take_landing());
    }

    #[test]
    fn first_output_frame_after_begin_is_the_landing_frame() {
        let mut preroll = PrerollState::idle();
        preroll.begin();

        assert!(preroll.take_landing());
    }

    #[test]
    fn only_the_first_output_frame_is_claimed() {
        let mut preroll = PrerollState::idle();
        preroll.begin();
        preroll.take_landing();

        assert!(!preroll.take_landing());
        assert!(!preroll.take_landing());
    }

    #[test]
    fn does_not_resume_skipping_immediately_after_the_landing_frame() {
        let mut preroll = PrerollState::idle();
        preroll.begin();
        preroll.take_landing();

        assert!(preroll.is_active());
        assert!(!preroll.should_skip_packet(false, 3.0, 0.5));
        assert!(!preroll.should_skip_packet(false, 2.5, 0.5));
    }

    #[test]
    fn should_skip_packet_stays_disabled_while_catching_up() {
        let mut preroll = PrerollState::idle();
        preroll.begin();

        assert!(!preroll.should_skip_packet(false, 5.0, 0.5));
        assert!(!preroll.should_skip_packet(true, 5.0, 0.5));
        assert!(preroll.is_active());
    }

    #[test]
    fn should_skip_packet_ends_catch_up_once_lag_settles_and_resumes_normal_behavior() {
        let mut preroll = PrerollState::idle();
        preroll.begin();
        preroll.take_landing();

        assert!(!preroll.should_skip_packet(false, 1.0, 0.5));
        assert!(!preroll.should_skip_packet(false, 0.5, 0.5));
        assert!(!preroll.is_active());

        assert!(preroll.should_skip_packet(false, 0.6, 0.5));
        assert!(!preroll.should_skip_packet(true, 0.6, 0.5));
    }

    #[test]
    fn should_skip_packet_matches_prior_catch_up_behavior_outside_preroll() {
        let mut preroll = PrerollState::idle();

        assert!(preroll.should_skip_packet(false, 0.6, 0.5));
        assert!(!preroll.should_skip_packet(true, 0.6, 0.5));
        assert!(!preroll.should_skip_packet(false, 0.4, 0.5));
    }

    #[test]
    fn repeated_seeks_rearm_awaiting_landing_and_catching_up() {
        let mut preroll = PrerollState::idle();

        // Primeiro seek / início de reprodução
        preroll.begin();
        assert!(preroll.is_awaiting_landing());
        assert!(preroll.is_active());
        assert!(preroll.take_landing());
        assert!(!preroll.is_awaiting_landing());

        // Segundo seek (ex.: backward seek)
        preroll.begin();
        assert!(preroll.is_awaiting_landing());
        assert!(preroll.is_active());
        assert!(preroll.take_landing());
        assert!(!preroll.is_awaiting_landing());
    }
}
