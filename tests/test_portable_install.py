import argparse
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import plistlib
import portable_install as pi
from desktop_lock import InstanceLock


class InstallerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.home = Path(self.temp.name) / "Fake User"
        self.home.mkdir()

    def tearDown(self): self.temp.cleanup()

    def layout(self, system):
        return pi.Layout(self.home, system, self.home/"data path", self.home/"config path")

    def test_supported_matrix(self):
        for system, arch in [("Windows","AMD64"),("Linux","x86_64"),("Linux","aarch64"),("Darwin","x86_64"),("Darwin","arm64")]:
            self.assertTrue(pi.supported(system, arch))
        self.assertFalse(pi.supported("Windows","ARM64"))
        self.assertFalse(pi.supported("Android","arm64"))

    def test_startup_notice_only(self):
        for system in ("Windows","Linux","Darwin"):
            layout=self.layout(system)
            args=pi.gui_args(layout,"small","auto",True)
            raw=pi.startup_content(layout,args)
            self.assertIn(b"desktop_app.py",raw)
            self.assertIn(b"--reminders",raw)
            self.assertNotIn(b"--consent",raw)
            if system=="Darwin":
                self.assertTrue(plistlib.loads(raw)["RunAtLoad"])
            if system=="Windows":
                self.assertIn(b"start",raw)
            if system=="Linux":
                self.assertIn(b"Terminal=false",raw)

    def test_windows_quoting(self):
        s=pi.cmdline([r"C:\Test&A\python.exe",r"C:\User%name\script.py"],"Windows")
        self.assertIn(r'"C:\Test&A\python.exe"',s)
        self.assertIn("%%name",s)

    def test_preserves_unrelated_startup(self):
        layout=self.layout("Linux")
        layout.startup.parent.mkdir(parents=True)
        layout.startup.write_text("custom")
        with self.assertRaises(RuntimeError):
            pi.install_startup(layout,["python","desktop_app.py"])
        self.assertEqual(layout.startup.read_text(),"custom")

    def test_installed_wrappers_and_agent_skills(self):
        for system in ("Linux","Windows","Darwin"):
            layout=self.layout(system)
            pi.install_files(layout,"small","auto",True,["codex","claude"])
            self.assertTrue(layout.command("transcribe").exists())
            self.assertTrue(layout.command("collab").exists())
            self.assertTrue(layout.command("providers").exists())
            self.assertTrue((layout.root/"collab_room.py").exists())
            self.assertIn("portable.py",layout.command("transcribe").read_text())
            self.assertIn("desktop_app.py",layout.command("record").read_text())
            for agent in ("codex","claude"):
                content=pi.agent_skill(layout,agent).read_text(encoding="utf-8")
                self.assertNotIn("MEETING_TRANSCRIBE_COMMAND",content)
                self.assertIn("meeting-transcribe",content)

    def test_update_preserves_configuration_and_refuses_running_gui(self):
        layout=self.layout("Linux")
        pi.install_files(layout,"medium","ru",True,["codex"])
        layout.manifest.write_text(json.dumps({"model":"medium","language":"ru","assistant":True,"collaboration":True}))
        args=argparse.Namespace(dry_run=True,install_deps=False)
        new=pi.update_args(layout,args)
        self.assertTrue(new.collab)
        self.assertEqual(new.model,"medium")
        self.assertEqual(new.language,"ru")
        self.assertEqual(new.agent,["codex"])
        lock=InstanceLock(layout.lock)
        self.assertTrue(lock.acquire())
        try:
            with patch.object(pi,"install") as perform:
                with self.assertRaisesRegex(RuntimeError,"Close"):
                    pi.update(layout,argparse.Namespace(dry_run=False,install_deps=False))
                perform.assert_not_called()
        finally:
            lock.close()

    def test_dry_run_no_files(self):
        layout=self.layout("Linux")
        args=argparse.Namespace(assistant=True,model="small",language="auto",dry_run=True,install_deps=False,agent=[])
        with patch.object(pi,"check",return_value={"supported":True}):
            self.assertEqual(pi.install(layout,args),0)
        self.assertFalse(layout.root.exists())

    def test_duplicate_gui_lock(self):
        p=self.home/"lock"
        first,second=InstanceLock(p),InstanceLock(p)
        self.assertTrue(first.acquire())
        try:
            self.assertFalse(second.acquire())
        finally:
            first.close()
        self.assertTrue(second.acquire()); second.close()

if __name__ == "__main__": unittest.main()
