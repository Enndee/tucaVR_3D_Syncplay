//! Selection only: never invent a rate the runtime did not enumerate.
pub fn select(rates: &[f32], movie_fps: f32, auto: bool, preferred: f32) -> Option<f32> {
    let valid: Vec<f32> = rates.iter().copied().filter(|v| v.is_finite() && *v > 0.0).collect();
    if valid.is_empty() { return None; }
    let fallback = valid.iter().copied().filter(|r| *r <= preferred + 0.01)
        .max_by(|a, b| a.total_cmp(b))
        .or_else(|| valid.iter().copied().min_by(|a, b| a.total_cmp(b)));
    if !auto || !movie_fps.is_finite() || movie_fps < 1.0 || movie_fps > 240.0 { return fallback; }
    // Allow fractional film rates (23.976, 29.97, 59.94), but reject bad cadence.
    valid.iter().copied().filter(|rate| {
        let multiple = (*rate / movie_fps).round();
        multiple >= 1.0 && (*rate - multiple * movie_fps).abs() <= 0.15 * multiple
    }).min_by(|a, b| (a - preferred).abs().total_cmp(&(b - preferred).abs())
        .then_with(|| a.total_cmp(b))).or(fallback)
}

#[cfg(test)]
mod tests {
    use super::select;
    #[test] fn defaults_and_fallbacks() {
        assert_eq!(select(&[120., 72., 90.], 24., false, 90.), Some(90.));
        assert_eq!(select(&[120., 72.], 0., false, 90.), Some(72.));
        assert_eq!(select(&[120.], 0., false, 90.), Some(120.));
        assert_eq!(select(&[f32::NAN, 0.], 24., true, 90.), None);
    }
    #[test] fn movie_cadence_and_unknown() {
        let rates = [72., 90., 120.];
        assert_eq!(select(&rates, 23.976, true, 90.), Some(72.));
        assert_eq!(select(&rates, 29.97, true, 90.), Some(90.));
        assert_eq!(select(&rates, 59.94, true, 90.), Some(120.));
        assert_eq!(select(&rates, 90., true, 90.), Some(90.));
        assert_eq!(select(&rates, 25., true, 90.), Some(90.));
        assert_eq!(select(&rates, f32::NAN, true, 90.), Some(90.));
    }
    #[test] fn preferred_override_is_retained_when_auto_disabled() {
        assert_eq!(select(&[72., 90., 120.], 24., false, 72.), Some(72.));
    }
}