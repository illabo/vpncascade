"""Paired failure and selector simulations. No live clients or provider calls."""
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from fleet import config, ops
from fleet.bridge_health import assess
from fleet.state import State
from fleet.util import FleetError


def sample():
    return {"version": 2, "names": ["a", "b"], "history": [
        {"t": 10000 + n*55, "control": True, "alternate": bool(n % 2),
         "paths": [dict(name=name, web="1200", ip="1550", live=1250) for name in "ab"]}
        for n in range(10)]}


class HealthTest(unittest.TestCase):
    def test_retirement_tracks_only_confirmed_destruction_and_prunes_old_ips(self):
        with tempfile.TemporaryDirectory() as root:
            inv = config.Inventory(config.Defaults(), config.EntrySpec(), config.ExitPolicy(),
                                   [], root, "inventory.toml",
                                   router=config.RouterSpec(backend="xray", health_watch=True))
            state = State(inv.state_path)
            node = dict(id="old", name="old", provider="example", provider_id="test",
                        ipv4="192.0.2.1", serving=False, status="draining")
            state.add_exit(node)
            state.data["bridge_retired"] = {"192.0.2.2": 1}
            with patch.object(ops, "now", return_value=2000), patch.object(ops, "unpin_host_key"), \
                    patch.object(ops.providers, "get") as driver:
                driver.return_value.destroy.side_effect = FleetError("unavailable")
                with self.assertRaises(FleetError):
                    ops.retire_exit(inv, state, node)
                self.assertNotIn(node["ipv4"], State(inv.state_path).data["bridge_retired"])
                driver.return_value.destroy.side_effect = None
                ops.retire_exit(inv, state, node)
            self.assertEqual(State(inv.state_path).data["bridge_retired"],
                             {"192.0.2.1": 2000 + 72 * 3600})

    def check(self, data):
        return assess(data, ["a", "b"], 10500)

    def test_interleaved_timeouts(self):
        data = sample()
        for n in (2, 5, 8):
            data["history"][n]["paths"][1]["web"] = "timeout"
        self.assertEqual(self.check(data).replace, 1)

    def test_repeated_remote_failures(self):
        for key, cause in [("ip", "wrong_ip"), ("web", "tls"), ("web", "transport"),
                           ("ip", "timeout"), ("web", "4300")]:
            data = sample()
            for row in data["history"][-5:]:
                row["paths"][0][key] = cause
            self.assertEqual(self.check(data).replace, 0, cause)

    def test_no_purchase_for_local_or_shared_outage(self):
        for mode in ("shared", "local", "controller", "direct", "single_site", "status"):
            data = sample()
            for row in data["history"]:
                a, b = row["paths"]
                if mode == "shared":
                    a["web"] = b["web"] = "timeout"
                if mode == "direct":
                    row["control"] = False
                    a["web"] = "timeout"
                if mode == "local":
                    a["ip"] = a["web"] = "local"
                if mode == "controller":
                    a["live"] = 0
                if mode == "single_site" and row["alternate"]:
                    a["web"] = "timeout"
                if mode == "status":
                    a["web"] = "status"
            verdict = self.check(data)
            self.assertFalse(verdict.healthy, mode)
            self.assertIsNone(verdict.replace, mode)

    def test_no_stale_or_cross_slot_decisions(self):
        data = sample()
        self.assertTrue(self.check(data).healthy)
        for names, date in [(["b", "a"], 10500), (["a", "b"], 11000)]:
            with self.assertRaises(FleetError):
                assess(data, names, date)
        data["history"][-1]["t"] = data["history"][-2]["t"]
        with self.assertRaises(FleetError):
            self.check(data)


@unittest.skipUnless(shutil.which("jq"), "install jq to exercise the router scorer")
class SelectionTest(unittest.TestCase):
    def setUp(self):
        self.data = {}
        self.t = 10000

    def tick(self, a="1200 1200 1250", b="1300 1300 1300"):
        self.t += 55
        scorer = Path(__file__).resolve().parents[1] / "router/fleet-score.jq"
        active = self.data.get("selected", "main-1-out")
        r = subprocess.run(["jq", "-ce", "--arg", "active", active, "--argjson", "now", str(self.t),
                            "--arg", "samples", f"a {a}\nb {b}\n",
                            "--arg", "direct", "380", "--arg", "dns", "yes", "-f", str(scorer)],
                           input=json.dumps(self.data), text=True, capture_output=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.data = json.loads(r.stdout)
        return int(self.data["selected"][5])

    def test_fast_failover_sticky_recovery(self):
        self.assertEqual(self.tick("timeout timeout 0"), 2)
        for _ in range(7):
            self.assertEqual(self.tick("600 600 600"), 2)
        self.assertEqual(self.tick(b="tls timeout 0"), 1)

    def test_flapping_and_small_gains(self):
        for _ in range(8):
            self.assertEqual(self.tick(b="1100 1100 1100"), 1)
        self.assertEqual(self.tick("timeout 1200 1300"), 1)
        self.assertEqual(self.tick(), 1)
        self.assertEqual(self.tick("timeout 1200 1300"), 2)

    def test_real_latency_lead_and_identity_failure(self):
        for _ in range(3):
            self.assertEqual(self.tick(b="850 850 900"), 1)
        self.assertEqual(self.tick(b="850 850 900"), 2)
        self.assertEqual(self.tick(b="wrong_ip 900 900"), 1)

    def test_shared_failure_does_not_flip(self):
        self.assertEqual(self.tick("timeout timeout 0", "timeout timeout 0"), 1)
