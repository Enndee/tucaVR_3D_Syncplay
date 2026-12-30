// Standalone host test: rustc --edition=2021 --test rust/media-logic/tests/calibration_workflow.rs
#[path = "../src/external_sync.rs"]
mod external_sync;
#[path = "../src/thumbstick_calibration.rs"]
mod thumbstick_calibration;
#[path = "../src/format3d.rs"]
mod format3d;

#[test]
fn filename_and_controller_adjust_the_local_sync_seek_target() {
    use external_sync::{calibrated_target, decide_calibrated, SyncDecision};
    assert_eq!(format3d::detect_from_filename("Warcraft.The.Beginning.3D.HOU.Testfile.mp4")
        .unwrap().to_screen_mode_index(), 4);
    let mut stick = thumbstick_calibration::ThumbstickCalibration::default();
    stick.update(false, 0.0);
    stick.update(true, 0.0);
    let offset = stick.update(true, 0.9);
    assert_eq!(offset, 10);
    let local_target = calibrated_target(120.0, offset);
    assert!((local_target - 120.01).abs() < 1e-9);
    assert_eq!(decide_calibrated(120.0, 360.0, local_target, true, false, true),
        SyncDecision::Apply { playing: true, seek: false });
    assert_eq!(decide_calibrated(120.0, 360.0, local_target, true, true, true),
        SyncDecision::Apply { playing: true, seek: true });
}