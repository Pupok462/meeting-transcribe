"""Installer coverage using a temporary home; never installs real software."""
import argparse
import json
import os
import plistlib
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import install


class InstallTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.layout = install.Layout(Path(self.tmp.name) / "Fake User")
        self.layout.home.mkdir()
        self.bin = Path(self.tmp.name) / "Fake Binary Path"
        self.bin.mkdir()
        self.models = Path(self.tmp.name) / "Fake Models"
        self.models.mkdir()
        self.ffmpeg = Path(self.tmp.name) / "Fake FFmpeg"
        self.ffmpeg.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def args(self, **kw):
        data = dict(assistant=True, model=install.MODEL_NAME, dry_run=False,
                    install_deps=True, language="auto", agent=["codex", "claude"])
        data.update(kw)
        return argparse.Namespace(**data)

    def run_install(self, args):
        with patch.object(install, "mac_supported", return_value=True), \
             patch.object(install, "find_ffmpeg", return_value=self.ffmpeg), \
             patch.object(install, "find_bin", return_value=self.bin), \
             patch.object(install, "find_model", return_value=self.models), \
             patch.object(install, "start_assistant") as start:
            result = install.install(self.layout, args)
            if not args.dry_run and args.assistant:
                start.assert_called_once_with(self.layout)
            else:
                start.assert_not_called()
            return result

    def test_dry_run_never_writes_or_starts(self):
        self.assertEqual(self.run_install(self.args(dry_run=True)), 0)
        self.assertFalse(self.layout.root.exists())
        self.assertFalse(self.layout.agent.exists())

    def test_clean_install_creates_agent_skills_and_persistent_cli(self):
        self.assertEqual(self.run_install(self.args()), 0)
        config = json.loads(self.layout.config.read_text())
        self.assertEqual(config["model"], install.MODEL_NAME)
        self.assertEqual(config["language"], "auto")
        self.assertTrue(config["assistant"])
        self.assertTrue((self.layout.root / "collab_room.py").is_file())
        plist = plistlib.loads(self.layout.agent.read_bytes())
        self.assertTrue(plist["RunAtLoad"])
        self.assertTrue(plist["ProgramArguments"][1].endswith("assistant.py"))
        self.assertNotIn("record.py", str(plist))
        self.assertEqual(plist["EnvironmentVariables"]["MT_BIN_DIR"], str(self.bin))
        for agent in ("codex", "claude"):
            path = install.agent_skill(self.layout, agent)
            self.assertTrue(path.exists())
            self.assertIn("Meeting Transcribe/bin/meeting-transcribe", path.read_text())
            self.assertNotIn("MEETING_TRANSCRIBE_COMMAND", path.read_text())
        for name in ("transcribe", "record", "setup", "doctor", "compress", "collab", "providers"):
            path = self.layout.root / "bin" / f"meeting-{name}"
            self.assertTrue(path.is_file())
            self.assertTrue(os.access(path, os.X_OK))
            subprocess.run(["/bin/sh", "-n", str(path)], check=True)
            self.assertEqual((self.layout.home / ".local/bin" / path.name).resolve(), path.resolve())

    def test_reinstall_is_idempotent_and_preserves_other_commands(self):
        self.run_install(self.args())
        custom = self.layout.home / ".local/bin/meeting-record"
        custom.unlink()
        custom.write_text("# custom command\n")
        self.run_install(self.args())
        self.assertEqual(custom.read_text(), "# custom command\n")
        self.assertTrue(self.layout.agent.exists())

    def test_does_not_replace_custom_skill(self):
        path = install.agent_skill(self.layout, "codex")
        path.parent.mkdir(parents=True)
        path.write_text("custom skill")
        self.run_install(self.args())
        self.assertEqual(path.read_text(), "custom skill")

    def test_update_preserves_existing_configuration_and_refuses_active_lease(self):
        self.run_install(self.args(language="ru",agent=["claude"]))
        args=argparse.Namespace(dry_run=True,install_deps=False)
        new=install.update_args(self.layout,args)
        self.assertEqual(new.language,"ru")
        self.assertEqual(new.agent,["claude"])
        self.assertTrue(new.assistant)
        with patch.object(install,"install",return_value=0) as perform:
            self.assertEqual(install.update(self.layout,args),0)
            perform.assert_called_once()
        lease=self.layout.run/"synthetic.json"
        lease.write_text(json.dumps({"expires":time.monotonic()+90}))
        with patch.object(install,"install") as perform:
            with self.assertRaisesRegex(install.InstallError,"active"):
                install.update(self.layout,argparse.Namespace(dry_run=False,install_deps=False))
            perform.assert_not_called()

    def test_download_asset_validation(self):
        legit = {"name": "OpenWhispr-arm64.dmg",
                 "browser_download_url": install.ASSET_PREFIX + "v1/example.dmg"}
        self.assertEqual(install.choose_dmg([legit], arch="arm64"), legit)
        intel = dict(legit, name="OpenWhispr-x64.dmg")
        self.assertEqual(install.choose_dmg([legit, intel], arch="x64"), intel)
        with self.assertRaises(install.InstallError):
            install.choose_dmg([dict(legit, browser_download_url="https://example.com/not-official")], arch="arm64")

    def test_unrelated_install_dir_not_overwritten(self):
        self.layout.root.mkdir(parents=True)
        (self.layout.root / "user-file").write_text("keep")
        with self.assertRaises(install.InstallError):
            self.run_install(self.args())
        self.assertEqual((self.layout.root / "user-file").read_text(), "keep")


if __name__ == "__main__":
    unittest.main()
