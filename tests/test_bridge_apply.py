"""Run the router transaction with isolated files and fake router commands."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


@unittest.skipUnless(shutil.which("jq"), "router config validation needs jq")
class ApplyTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = self.root = Path(tmp.name)
        script = (Path(__file__).resolve().parents[1] / "router/fleet-xray-apply.sh").read_text()
        for remote, local in [("/etc/fleet-xray", "slots"), ("/etc/init.d/fleet-xray", "service"),
                              ("/usr/bin/fleet-xray", "xray"), ("/etc/sing-box/config.json", "sb"),
                              ("/tmp/", "")]:
            script = script.replace(remote, str(root) + "/" + local)
        (root / "apply").write_text(script)
        (root / "slots").mkdir()
        stubs = {
            "flock": "exit 0", "chown": "exit 0", "nslookup": "exit 0", "nft": "echo podkop",
            "service": "echo reload >> reloads",
            "xray": 'case "$1 $2" in version*) echo Xray 1;; "run -test") exit 0;; *) exec /bin/sleep 10;; esac',
            "uci": "echo socks5://127.0.0.1:10801 socks5://127.0.0.1:10802",
            "sleep": "/bin/sleep 0.05",
            "curl": """case "$*" in
                *11809*generate_204*) echo 204;;
                *11809*1.1.1.1/*) echo 301;;
                *11809*) echo 9.9.9.9;;
                *main-out*) echo '{"now":"main-1-out"}';;
                *10801*) echo 9.9.9.9;;
                *10802*) echo 8.8.8.8;;
                *main-2-out*) [ -z "$FAIL_SECOND" ] || exit 1; echo '{"delay":2}';;
                *) echo '{"delay":2}';;
            esac""",
        }
        if not shutil.which("sha256sum"):
            stubs["sha256sum"] = "shasum -a 256"
        for cmd, body in stubs.items():
            (root / cmd).write_text("#!/bin/sh\n" + body + "\n")
            (root / cmd).chmod(0o700)
        self.request = {"version": "1", "slots": []}
        sb = {"experimental": {"clash_api": {"external_controller": "127.0.0.1:9090"}}, "outbounds": []}
        for i, ip in enumerate(["9.9.9.9", "8.8.8.8"], 1):
            slot = {"inbounds": [{"listen": "127.0.0.1", "protocol": "socks", "port": 10800 + i}],
                    "outbounds": [{"protocol": "vless", "settings": {"vnext": [{"address": ip}]}}]}
            self.request["slots"].append(slot)
            content = json.dumps(slot, indent=2).replace("9.9.9.9", "1.1.1.1")
            (root / f"slots/slot{i}.json").write_text(content + "\n")
            sb["outbounds"].append(dict(type="socks", version="5", tag=f"main-{i}-out",
                                        server="127.0.0.1", server_port=10800+i))
        (root / "sb").write_text(json.dumps(sb))

    def apply(self, mode, fail=""):
        return subprocess.run(["sh", "apply", mode], cwd=self.root, text=True,
                              capture_output=True, input=json.dumps(self.request), timeout=8,
                              env=dict(os.environ, PATH=str(self.root)+":"+os.environ["PATH"],
                                       FAIL_SECOND=fail))

    def test_probation_has_no_live_side_effects(self):
        slot = self.root / "slots/slot1.json"
        original = slot.read_bytes()
        result = self.apply("trial")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Candidate 1 passed", result.stdout)
        self.assertEqual(slot.read_bytes(), original)
        self.assertFalse((self.root / "reloads").exists())

    def test_failed_live_check_rolls_back_file_and_reloads(self):
        slot = self.root / "slots/slot1.json"
        original = slot.read_bytes()
        result = self.apply("update", "yes")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Restoring previous", result.stderr)
        self.assertEqual(slot.read_bytes(), original)
        self.assertEqual((self.root / "reloads").read_text().splitlines(), ["reload", "reload"])

    def test_preflight_requires_only_survivor_but_checks_both_files(self):
        self.assertEqual(self.apply("update").returncode, 0)
        self.assertEqual(self.apply("keep1", "yes").returncode, 0)
        self.assertNotEqual(self.apply("keep2", "yes").returncode, 0)
        (self.root / "slots/slot2.json").write_text("{}")
        self.assertNotEqual(self.apply("keep1").returncode, 0)

    def test_verify_is_read_only_and_update_is_idempotent(self):
        result = self.apply("verify")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.root / "reloads").exists())
        for mode in ("update", "verify", "update"):
            result = self.apply(mode)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.root / "reloads").read_text().splitlines(), ["reload"])
