import json
import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import core.paths as bcai_paths
import core.runtime_setup as runtime_setup
import memory.config_manager as cfg_mgr


class OneFilePathsAndMigrationTests(unittest.TestCase):
    def test_invalid_override_rejected_and_never_uses_temp(self):
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "not_a_dir.txt"
            f.write_text("hi", encoding="utf-8")
            for bad in ("", "C:\\bad\x00path", "CON", "NUL", str(f)):
                with self.assertRaises(bcai_paths.PersistentStorageError):
                    bcai_paths.validate_override_dir(bad)

            with mock.patch.dict(os.environ, {"BLACK_CYBER_AI_DATA_DIR": "CON"}, clear=False):
                with self.assertRaises(bcai_paths.PersistentStorageError):
                    bcai_paths.get_data_dir(interactive=False)

    def test_frozen_never_falls_back_to_temp_when_permanent_unwritable(self):
        env = dict(os.environ)
        env.pop("BLACK_CYBER_AI_DATA_DIR", None)
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(bcai_paths, "is_frozen", return_value=True), \
             mock.patch.object(bcai_paths, "_probe_writable_dir", return_value=False):
            with self.assertRaises(bcai_paths.PersistentStorageError):
                bcai_paths.get_data_dir(interactive=False)

    def test_non_destructive_migration_and_collision_handling(self):
        with tempfile.TemporaryDirectory() as src_td, tempfile.TemporaryDirectory() as dst_td:
            src = Path(src_td)
            dst = Path(dst_td)
            (src / "config" / "certs").mkdir(parents=True)
            (src / "memory" / "tasks").mkdir(parents=True)
            (src / "reports").mkdir(parents=True)
            (src / "config" / "certs" / "bcai.crt").write_text("CERT-SRC", encoding="utf-8")
            (src / "memory" / "long_term.json").write_text('{"identity":{"name":"src"}}', encoding="utf-8")
            (src / "memory" / "tasks" / "t1.json").write_text('{"id":"t1"}', encoding="utf-8")
            (src / "reports" / "r1.md").write_text("# report", encoding="utf-8")

            # Existing destination file must NEVER be overwritten
            (dst / "memory").mkdir(parents=True)
            (dst / "memory" / "long_term.json").write_text('{"identity":{"name":"dst-existing"}}', encoding="utf-8")

            res = bcai_paths.migrate_legacy_data_if_needed(src_root=src, dst_root=dst)
            self.assertIn("memory/long_term.json", res["skipped"])
            self.assertIn("config/certs/bcai.crt", res["copied"])
            self.assertIn("memory/tasks/t1.json", res["copied"])
            self.assertIn("reports/r1.md", res["copied"])
            self.assertEqual(res["errors"], [])

            # Existing destination untouched, source files preserved
            self.assertIn("dst-existing", (dst / "memory" / "long_term.json").read_text(encoding="utf-8"))
            self.assertTrue((src / "memory" / "long_term.json").exists())
            self.assertTrue((src / "reports" / "r1.md").exists())
            self.assertTrue((dst / ".migration_report.json").exists())


class DpapiConfigSecurityTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self._root = Path(self._td.name)
        self._orig_dir = cfg_mgr.CONFIG_DIR
        self._orig_file = cfg_mgr.CONFIG_FILE
        cfg_mgr.CONFIG_DIR = self._root / "config"
        cfg_mgr.CONFIG_FILE = cfg_mgr.CONFIG_DIR / "api_keys.json"

    def tearDown(self):
        cfg_mgr.CONFIG_DIR = self._orig_dir
        cfg_mgr.CONFIG_FILE = self._orig_file
        self._td.cleanup()

    def test_real_windows_dpapi_roundtrip_and_no_plaintext_on_disk(self):
        if sys.platform != "win32":
            self.skipTest("Windows DPAPI only")
        secret = "AIzaSyTestSecretKey_1234567890"
        cfg_mgr.save_api_keys(secret)
        raw_text = cfg_mgr.CONFIG_FILE.read_text(encoding="utf-8")
        self.assertNotIn(secret, raw_text)
        on_disk = json.loads(raw_text)
        self.assertTrue(str(on_disk["gemini_api_key"]).startswith("dpapi:"))
        self.assertEqual(cfg_mgr.get_gemini_key(), secret)

    def test_legacy_plaintext_upgrade_creates_backup_and_encrypts(self):
        if sys.platform != "win32":
            self.skipTest("Windows DPAPI only")
        cfg_mgr.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        secret = "AIzaLegacyPlaintextKey_987654321"
        cfg_mgr.CONFIG_FILE.write_text(
            json.dumps({"gemini_api_key": secret, "os_system": "windows"}),
            encoding="utf-8",
        )
        loaded = cfg_mgr.load_api_keys()
        self.assertEqual(loaded["gemini_api_key"], secret)
        raw_after = cfg_mgr.CONFIG_FILE.read_text(encoding="utf-8")
        self.assertNotIn(secret, raw_after)
        self.assertIn("dpapi:", raw_after)
        baks = list(cfg_mgr.CONFIG_DIR.glob("api_keys.json.pre_dpapi.*.bak"))
        self.assertGreaterEqual(len(baks), 1)

    def test_corrupt_ciphertext_and_wrong_user_handled_gracefully(self):
        cfg_mgr.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        cfg_mgr.CONFIG_FILE.write_text(
            json.dumps({"gemini_api_key": "dpapi:NOT_VALID_BASE64!!!", "os_system": "windows"}),
            encoding="utf-8",
        )
        loaded = cfg_mgr.load_api_keys()
        self.assertIsNone(loaded.get("gemini_api_key"))
        corrupt_baks = list(cfg_mgr.CONFIG_DIR.glob("api_keys.json.corrupt.*.bak"))
        self.assertGreaterEqual(len(corrupt_baks), 1)

        if sys.platform == "win32":
            cfg_mgr.save_api_keys("AIzaWrongUserKey_1234567890")
            with mock.patch("core.telegram.security._dpapi_unprotect_win", side_effect=OSError("wrong user")):
                loaded_wrong = cfg_mgr.load_api_keys()
                self.assertIsNone(loaded_wrong.get("gemini_api_key"))


class RuntimeSetupVerificationTests(unittest.TestCase):
    def test_ffmpeg_sha256_mismatch_aborts_before_extraction(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_zip = td_path / "ffmpeg.zip"
            with zipfile.ZipFile(fake_zip, "w") as zf:
                zf.writestr("ffmpeg/bin/ffmpeg.exe", b"MZ-FAKE")

            fake_resp = mock.MagicMock()
            fake_resp.__enter__.return_value = fake_resp
            fake_resp.__exit__.return_value = False
            fake_resp.raise_for_status.return_value = None
            fake_resp.iter_content.return_value = [fake_zip.read_bytes()]

            with mock.patch("requests.get", return_value=fake_resp), \
                 mock.patch.object(runtime_setup, "get_ffmpeg_bin_dir", return_value=td_path / "out"):
                ok, msg = runtime_setup.install_ffmpeg(expected_sha256="0" * 64)
                self.assertFalse(ok)
                self.assertIn("SHA-256", msg)
                self.assertFalse((td_path / "out" / "ffmpeg.exe").exists())

    def test_zip_slip_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            bad_zip = td_path / "evil.zip"
            with zipfile.ZipFile(bad_zip, "w") as zf:
                zf.writestr("../../evil.exe", b"bad")
            with self.assertRaises(ValueError):
                runtime_setup.safe_extract_ffmpeg(bad_zip, td_path / "out")

    def test_offline_consent_skip_never_downloads(self):
        with mock.patch.object(runtime_setup, "missing_runtime_dependencies", return_value=["ffmpeg"]), \
             mock.patch.object(runtime_setup, "install_ffmpeg") as m_ff:
            runtime_setup.prompt_and_install_runtime_dependencies_async(lambda *_: False)
            m_ff.assert_not_called()


if __name__ == "__main__":
    unittest.main()
