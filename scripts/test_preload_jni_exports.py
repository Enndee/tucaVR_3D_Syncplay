import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class PreloadJniExports(unittest.TestCase):
    def test_both_renderers_forward_generation_to_rust(self):
        for name in ("vr_player_app.cpp", "vr_player_jni_vulkan.cpp"):
            source = (ROOT / "native" / "src" / name).read_text(encoding="utf-8")
            for suffix, function in (("Pause", "pause"), ("Authorize", "authorize")):
                with self.subTest(renderer=name, operation=suffix):
                    self.assertIn(f"Java_com_tucavr_VRActivity_native{suffix}Preloaded", source)
                    self.assertIn(f"{function}_preloaded(static_cast<int64_t>(request));", source)
            self.assertIn("Java_com_tucavr_VRActivity_nativeSyncApplyPreloadedState", source)
            self.assertIn("sync_apply_preloaded_state(value, position, playing, allowSeek, static_cast<int64_t>(request))", source)


if __name__ == "__main__":
    unittest.main()