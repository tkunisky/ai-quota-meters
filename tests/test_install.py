"""Exercise both installers without using the desktop session or user settings."""

from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
UUID = "ai-quota-meters@local"


class InstallTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.data = self.home / "data"
        self.env = {
            "HOME": tmp.name,
            "XDG_DATA_HOME": str(self.data),
            "XDG_CONFIG_HOME": str(self.home / "config"),
            "GSETTINGS_BACKEND": "keyfile",
            "PATH": f"{self.home}:/usr/bin:/bin",
        }

    def command(self, *args, check=True):
        return subprocess.run(args, env=self.env, check=check, capture_output=True, text=True)

    def test_gnome(self):
        self.env["XDG_CURRENT_DESKTOP"] = "ubuntu:GNOME"
        # Record requested operations without talking to GNOME Shell.
        stub = self.home / "gnome-extensions"
        stub.write_text('#!/bin/sh\necho "$@" >> "$HOME/actions"\n')
        stub.chmod(0o755)
        link = self.data / "gnome-shell/extensions" / UUID
        link.parent.mkdir(parents=True)
        legacy = link.with_name("quota-meters@legacy")
        legacy.symlink_to(ROOT / "extension")
        unrelated = link.with_name("quota-meters@other")
        unrelated.symlink_to(self.home)
        self.command(ROOT / "install.sh", "install")
        self.assertFalse(legacy.is_symlink())
        self.assertTrue(unrelated.is_symlink())
        self.assertTrue((link / "extension.js").samefile(ROOT / "gnome/extension.js"))
        self.assertTrue((link / "shared/indicator.js").samefile(ROOT / "shared/indicator.js"))
        self.command(ROOT / "install.sh", "uninstall")
        self.assertFalse(link.is_symlink())
        self.assertEqual(
            (self.home / "actions").read_text(),
            f"disable {legacy.name}\nenable {UUID}\ndisable {UUID}\n",
        )

    def test_cinnamon(self):
        if not shutil.which("gsettings"):
            self.skipTest("GSettings unavailable")
        schemas = self.command("gsettings", "list-schemas").stdout.splitlines()
        if "org.cinnamon" not in schemas:
            self.skipTest("Cinnamon settings unavailable")
        self.env["XDG_CURRENT_DESKTOP"] = "X-Cinnamon"
        link = self.data / "cinnamon/applets" / UUID
        original = "['panel2:right:0:clock:4', 'panel1:left:0:menu:5']"
        self.command("gsettings", "set", "org.cinnamon", "enabled-applets", original)
        self.command("gsettings", "set", "org.cinnamon", "next-applet-id", "6")
        self.command("gsettings", "set", "org.cinnamon", "panels-enabled", "['1:0:left']")
        result = self.command(ROOT / "install.sh", "install", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(link.is_symlink())

        self.command("gsettings", "set", "org.cinnamon", "panels-enabled", "['1:0:left', '2:0:bottom']")
        self.command(ROOT / "install.sh", "install")
        self.command(ROOT / "install.sh", "install", "cinnamon")
        self.assertTrue((link / "shared/indicator.js").samefile(ROOT / "shared/indicator.js"))
        get = ("gsettings", "get", "org.cinnamon", "enabled-applets")
        self.assertEqual(self.command(*get).stdout.strip(), original[:-1] + f", 'panel2:right:-1:{UUID}:6']")
        self.command(ROOT / "install.sh", "uninstall")
        self.assertEqual(self.command(*get).stdout.strip(), original)
        self.assertFalse(link.is_symlink())

    def test_preserves_unrelated_install(self):
        directory = self.data / "cinnamon/applets" / UUID
        directory.mkdir(parents=True)
        for action in ("install", "uninstall"):
            result = self.command(ROOT / "install.sh", action, "cinnamon", check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertTrue(directory.is_dir())
