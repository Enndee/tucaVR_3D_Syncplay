//! Opt-in per-headset video-target calibration, independent of server state.
//!
//! The caller must show the offset, persist it per headset if desired, and add
//! `offset_ms / 1000.0` to its local video target. Positive advances the
//! video relative to the shared timeline. This module does not wire input or
//! change playback by itself.

pub const STEP_MS: i32 = 10;
pub const LIMIT_MS: i32 = 500;

#[derive(Debug, Default)]
pub struct ThumbstickCalibration {
    offset_ms: i32,
    latched: bool,
}

impl ThumbstickCalibration {
    pub fn new(offset_ms: i32) -> Self {
        Self { offset_ms: offset_ms.clamp(-LIMIT_MS, LIMIT_MS), latched: false }
    }

    pub fn offset_ms(&self) -> i32 { self.offset_ms }

    /// Explicit UI step, independent of the thumbstick's deflection latch.
    pub fn step(&mut self, direction: i32) -> i32 {
        self.offset_ms = (self.offset_ms + direction.signum() * STEP_MS)
            .clamp(-LIMIT_MS, LIMIT_MS);
        self.offset_ms
    }

    /// Set an absolute offset (e.g. loaded from persistent storage or server sync).
    pub fn set_offset_ms(&mut self, offset_ms: i32) -> i32 {
        self.offset_ms = offset_ms.clamp(-LIMIT_MS, LIMIT_MS);
        self.offset_ms
    }

    /// One step per deflection; return to the dead zone before the next step.
    /// Disable when calibration UI is closed to avoid stealing normal controls.
    pub fn update(&mut self, enabled: bool, axis: f32) -> i32 {
        if !enabled || !axis.is_finite() {
            // Require a neutral input before accepting a new deflection.
            self.latched = true;
        } else if axis.abs() <= 0.3 {
            self.latched = false;
        } else if !self.latched && axis.abs() >= 0.7 {
            self.step(if axis > 0.0 { 1 } else { -1 });
            self.latched = true;
        }
        self.offset_ms
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn explicit_steps_share_offset_and_preserve_stick_latch() {
        let mut c = ThumbstickCalibration::default();
        assert_eq!(c.step(0), 0);
        assert_eq!(c.update(true, 1.0), 10);
        assert_eq!(c.step(-1), 0);
        assert_eq!(c.update(true, 1.0), 0);
        c.update(true, 0.0);
        assert_eq!(c.update(true, -1.0), -10);
        assert_eq!(ThumbstickCalibration::new(500).step(i32::MAX), 500);
        assert_eq!(ThumbstickCalibration::new(-500).step(i32::MIN), -500);
        assert_eq!(c.set_offset_ms(120), 120);
        assert_eq!(c.set_offset_ms(999), 500);
        assert_eq!(c.set_offset_ms(-999), -500);
    }

    #[test]
    fn steps_once_per_deflection_and_rearms_at_neutral() {
        let mut c = ThumbstickCalibration::default();
        assert_eq!(c.update(true, 0.8), 10);
        assert_eq!(c.update(true, 1.0), 10);
        assert_eq!(c.update(true, -1.0), 10);
        assert_eq!(c.update(true, 0.0), 10);
        assert_eq!(c.update(true, -0.8), 0);
    }

    #[test]
    fn disabled_and_invalid_input_require_neutral_before_adjusting() {
        let mut c = ThumbstickCalibration::default();
        assert_eq!(c.update(false, 0.0), 0);
        assert_eq!(c.update(true, 1.0), 0);
        c.update(true, 0.0);
        assert_eq!(c.update(true, f32::NAN), 0);
        assert_eq!(c.update(true, -1.0), 0);
        c.update(true, 0.0);
        assert_eq!(c.update(true, -1.0), -10);
    }

    #[test]
    fn bounds_and_hysteresis() {
        let mut c = ThumbstickCalibration::new(999);
        assert_eq!(c.update(true, 0.69), 500);
        assert_eq!(c.update(true, 1.0), 500);
        c.update(true, 0.0);
        assert_eq!(c.update(true, -1.0), 490);
        let mut low = ThumbstickCalibration::new(-999);
        assert_eq!(low.update(true, -1.0), -500);
    }
}