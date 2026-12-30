"""Source-contract checks; do not compile or replace device/JNI tests."""
import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]


class DiagnosticPaths(unittest.TestCase):
    def test_kotlin_poll_paths_and_numeric_only_bridge(self):
        text = (ROOT / 'app/src/main/java/com/tucavr/VRActivity.kt').read_text(encoding='utf-8')
        for code in range(100, 113):
            self.assertIn(f'syncPath({code}', text)
        self.assertIn('if (isDebuggable) nativeSyncDiagnostic(code, value)', text)
        self.assertIn('syncPath(110, result)', text)
        self.assertNotIn('nativeSyncDiagnostic(code, path', text)

    def test_both_jni_backends_link_same_writer(self):
        for file in ('vr_player_app.cpp', 'vr_player_jni_vulkan.cpp'):
            text = (ROOT / 'native/src' / file).read_text(encoding='utf-8')
            self.assertIn('Java_com_tucavr_VRActivity_nativeSyncDiagnostic', text)
            self.assertIn('sync_diagnostics_path(code, value)', text)
            self.assertIn('sync_diagnostics_path(210, 0)', text)
            self.assertIn('sync_diagnostics_path(211, 0)', text)

    def test_rust_early_returns_and_typed_schema(self):
        text = (ROOT / 'rust/bridge/src/lib.rs').read_text(encoding='utf-8')
        for code in range(201, 208):
            self.assertIn(f'sync_diagnostics_path({code},', text)
        schema = (ROOT / 'rust/media-logic/src/sync_diagnostics.rs').read_text(encoding='utf-8')
        self.assertIn('Path { code: i32, value: i32 }', schema)
        self.assertIn('path code={code} value={value}', schema)


if __name__ == '__main__':
    unittest.main()