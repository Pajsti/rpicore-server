"""install.sh and uninstall.sh: the parts that can be tried without installing anything.

Run from the server folder:  python -m unittest tests.test_installer
"""
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INSTALL = (ROOT / "install.sh").read_text(encoding="utf-8")
BASH = shutil.which("bash") if os.name != "nt" else os.environ.get("RPICORE_TEST_BASH")     # not the one of WSL


def between(start: str, end: str) -> str:
    return start + INSTALL.split(start, 1)[1].split(end, 1)[0]


@unittest.skipUnless(BASH, "needs bash")
class InstallerTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory(); self.addCleanup(d.cleanup)
        self.dir = Path(d.name)

    def bash(self, *parts: str) -> str:
        r = subprocess.run([BASH, "-c", "set -e\n" + "\n".join(parts)], capture_output=True, text=True, encoding="utf-8",
                           cwd=self.dir, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return re.sub(r"\x1b\[[\d;]*m", "", r.stdout)

    HELPERS = between('G="\\033', "ask() {")

    def test_syntax(self):
        for name in ("install.sh", "uninstall.sh", "scripts/mytail", "scripts/reset_usb", "scripts/rpifan"):
            text = (ROOT / name).read_text(encoding="utf-8")
            if "bash" in text.split("\n", 1)[0]:
                r = subprocess.run([BASH, "-n"], input=text.encode(), capture_output=True)
                self.assertEqual((r.returncode, r.stderr), (0, b""), name)

    def test_profile_of_the_board(self):
        detect = between("MODEL=$(tr ", "CUR_PROFILE=").replace("/proc/device-tree/model", "/dev/null")   # read by tr
        for model, mb, want in (
                ("Raspberry Pi 5 Model B Rev 1.0", 8000, "smooth"), ("Raspberry Pi 4 Model B Rev 1.4", 3800, "smooth"),
                ("Raspberry Pi 4 Model B Rev 1.1", 900, "lite"), ("Raspberry Pi 400 Rev 1.0", 3800, "smooth"),
                ("Raspberry Pi 500 Rev 1.0", 8000, "smooth"), ("Raspberry Pi Compute Module 4 Rev 1.0", 3800, "smooth"),
                ("Raspberry Pi 3 Model B Plus Rev 1.3", 900, "lite"), ("Raspberry Pi 3 Model A Plus Rev 1.0", 450, "lite"),
                ("Raspberry Pi Zero 2 W Rev 1.0", 480, "lite"), ("Raspberry Pi 2 Model B Rev 1.1", 900, "lite"),
                ("Raspberry Pi Model B Plus Rev 1.2", 430, "lite")):
            out = self.bash(f'tr() {{ echo "{model}"; }}; awk() {{ echo {mb * 1024}; }}; nproc() {{ echo 4; }}', detect,
                            'echo "$REC_PROFILE"')
            self.assertEqual(out.split(), [want], model)

    def test_failed_download_is_reported_and_leaves_nothing(self):
        fake = 'curl() { while [ "$1" != -o ]; do shift; done; %s; }; install() { cp "$3" "$4"; }'
        for body, code, found in ((': > "$2"; return 22', 1, ""), (': > "$2"', 1, ""), ('echo program > "$2"', 0, "program\n")):
            out = self.bash(self.HELPERS, fake % body, 'fetch https://x.test/prog ./prog && r=0 || r=1',
                            'echo "code=$r failed=${#FAILED[@]}"')
            self.assertIn(f"code={code} failed={code}", out)
            self.assertEqual("https://x.test/prog" in out, bool(code))
            p = self.dir / "prog"
            self.assertEqual(p.read_text() if p.exists() else "", found)

    def packages(self, missing: str) -> str:
        step = between("    apt-get update -qq", "    # dnsmasq je potřeba")
        apt = ('apt-get() { [ "$1" = update ] && return 0; echo "$*" >> log; local a; for a in "$@"; do [ "$a" = "' + missing
               + '" ] && return 100; done; return 0; }')
        return self.bash(self.HELPERS, apt, "PKGS=(python3-venv curl nothere mpd)", step, 'echo "failed=${#FAILED[@]}"')

    def test_one_missing_package_does_not_stop_the_others(self):
        out = self.packages("nothere")
        self.assertIn("Nenainstalované balíčky: nothere ", out); self.assertIn("failed=1", out)
        self.assertEqual(len((self.dir / "log").read_text().splitlines()), 5)               # all at once, then one by one

    def test_packages(self):
        out = self.packages("something else")
        self.assertIn("Balíčky nainstalovány", out); self.assertIn("failed=0", out)
        self.assertEqual(len((self.dir / "log").read_text().splitlines()), 1)


class UninstallerTest(unittest.TestCase):
    def test_everything_of_the_start_page_is_removed(self):
        from rpicore.modules.webui.module import _PORTAL_ICON_DIR
        text = (ROOT / "uninstall.sh").read_text(encoding="utf-8")
        for name in ("index.html", "rpicore-portal.js", _PORTAL_ICON_DIR):
            self.assertIn(f"rmf /var/www/html/{name}\n", text)


if __name__ == "__main__":
    unittest.main()
