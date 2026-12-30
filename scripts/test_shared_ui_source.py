"""Source-only regression checks; these do not render Android views."""
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]


class SharedUiSourceTest(unittest.TestCase):
    def test_preload_modes_and_cache_controls_use_client_boundary(self):
        ui = (ROOT / 'app/src/main/java/com/tucavr/screens/NetworkHomeScreen.kt').read_text(encoding='utf-8')
        self.assertIn('R.string.shared_streaming', ui)
        self.assertIn('R.string.shared_preloaded', ui)
        self.assertIn('activity.isSharedPreloadMode()', ui)
        self.assertIn('activity.setSharedPreloadMode(false)', ui)
        self.assertIn('activity.setSharedPreloadMode(true)', ui)
        self.assertIn('activity.cancelSharedPreload()', ui)
        self.assertIn('activity.sharedPreloadStatus()', ui)
        self.assertIn('activity.sharedPreloadFiles()', ui)
        self.assertIn('activity.deleteSharedPreload(file)', ui)
        self.assertIn('R.string.shared_confirm_delete', ui)
        self.assertIn('R.string.shared_delete_failed', ui)
        self.assertIn('R.string.shared_verification', ui)
        self.assertIn('removeCallbacks(statusRefresh)', ui)

    def test_scan_runs_on_entry_and_http_preference_is_user_controllable(self):
        ui = (ROOT / 'app/src/main/java/com/tucavr/screens/NetworkHomeScreen.kt').read_text(encoding='utf-8')
        shared = ui.split('private fun renderShared()', 1)[1].split('private fun renderUrl()', 1)[0]
        self.assertIn('R.string.shared_scan', shared)
        self.assertIn('SharedServerDiscovery.scan()', shared)
        self.assertIn('address.setText(server)', shared)
        self.assertIn('val allowHttp = insecure.isChecked', shared)
        self.assertIn('R.string.shared_http_warning', shared)
        self.assertIn('scanButton.performClick()', shared)
        self.assertIn('httpPrefs.getBoolean("allow_http", true)', shared)
        self.assertIn('putBoolean("allow_http", checked)', shared)

    def test_shared_server_is_a_dedicated_sidebar_destination(self):
        sidebar = (ROOT / 'app/src/main/java/com/tucavr/screens/components/SidebarView.kt').read_text(encoding='utf-8')
        presentation = (ROOT / 'app/src/main/java/com/tucavr/VRPresentation.kt').read_text(encoding='utf-8')
        self.assertIn('destination = Destination.SharedServer', sidebar)
        self.assertIn('is Destination.SharedServer -> networkHomeScreen.openSharedSection()', presentation)

    def test_entry_is_outside_horizontal_actions_and_routes_to_shared(self):
        source = (ROOT / 'app/src/main/java/com/tucavr/screens/NetworkHomeScreen.kt').read_text(encoding='utf-8')
        listing = source.split('private fun renderList()', 1)[1].split('private fun buildActionsRow()', 1)[0]
        self.assertLess(listing.index('R.string.shared_server'), listing.index('content.addView(buildActionsRow())'))
        self.assertIn('setOnClickListener { mode = HomeMode.Shared; renderCurrent() }', listing)
        self.assertIn('is HomeMode.Shared -> renderShared()', source)

    def test_pairing_code_stays_a_string_and_is_validated(self):
        ui = (ROOT / 'app/src/main/java/com/tucavr/screens/NetworkHomeScreen.kt').read_text(encoding='utf-8')
        client = (ROOT / 'app/src/main/java/com/tucavr/sync/SharedServerClient.kt').read_text(encoding='utf-8')
        self.assertIn('SharedServerClient.isValidPairingCode(pin)', ui)
        self.assertIn("code.length == 2 && code.all { it in '0'..'9' }", client)
        self.assertIn('body.put("code", code)', client)

    def test_selection_joins_and_calibration_is_connection_gated(self):
        ui = (ROOT / 'app/src/main/java/com/tucavr/screens/NetworkHomeScreen.kt').read_text(encoding='utf-8')
        client = (ROOT / 'app/src/main/java/com/tucavr/sync/SharedServerClient.kt').read_text(encoding='utf-8')
        self.assertIn('connect(server)', ui)
        self.assertIn('SharedServerClient.join(origin, "tucaVR Quest", allowHttp)', ui)
        self.assertIn('"/api/v1/join"', client)
        self.assertIn('visibility = View.GONE', ui)
        self.assertIn('calibration.visibility = View.VISIBLE', ui)
        self.assertIn('Audio_Video_Sync_Test.mp4', ui)
        self.assertIn('nativeSyncCalibrationStep(-1)', ui)
        self.assertIn('nativeSyncCalibrationStep(1)', ui)


if __name__ == '__main__':
    unittest.main()