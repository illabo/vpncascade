"""Offline regression tests. No real inventory, SSH, or cloud calls."""
import json
import tempfile
import unittest
from unittest.mock import patch

from fleet import cli, config, ops, render, router
from fleet.state import State
from fleet.util import FleetError, now
from orchestrator import router_stats


def node(label, ip, age):
    return dict(id=label, name=label, provider=label, provider_id=label, ipv4=ip, port=8443,
                created_at=now() - age * 3600, status="live", serving=True, transport="tcp",
                reality_public="key", reality_sni="example.org", xhttp_mode="", xhttp_path="",
                xhttp_host="")


class BridgeTest(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.inv = config.Inventory(config.Defaults(drain_seconds=0), config.EntrySpec(),
                                    config.ExitPolicy(), [], root.name, "inventory.toml",
                                    mode="direct", router=config.RouterSpec(backend="xray"))
        self.state = State(self.inv.state_path)
        self.state.add_client(dict(name="beryl", uuid="user", short_id="ab"))
        self.state.add_exit(node("first", "1.1.1.1", 80))
        self.state.add_exit(node("oldest", "8.8.8.8", 90))
        self.state.save()
        self.ssh = self.mock(router, "_ssh_stdin")
        self.provider = self.mock(ops, "_check_provider_identity")
        self.create = self.mock(ops, "provision_exit")
        self.create.side_effect = self.provision
        self.retire = self.mock(ops, "retire_exit")
        self.retire.side_effect = lambda inv, state, old, reason: state.drop_exit(old["id"])
        self.mock(cli, "_load").return_value = self.inv, self.state

    def mock(self, target, name):
        p = patch.object(target, name)
        self.addCleanup(p.stop)
        return p.start()

    def provision(self, inv, state, **kw):
        new = node("new", "9.9.9.9", 0)
        new.update(serving=False, provider=kw["want_provider"])
        state.add_exit(new)
        state.save()
        return new

    def serving(self):
        return [n["id"] for n in State(self.inv.state_path).serving_exits()]

    def test_rotation_keeps_position_and_cools_down(self):
        self.assertEqual(cli.cmd_cron(None), 0)
        self.assertEqual(self.serving(), ["first", "new"])
        self.assertEqual([x.args[2].split()[-1] for x in self.ssh.call_args_list],
                         ["verify", "update", "verify"])
        slots = json.loads(self.ssh.call_args_list[1].args[1])["slots"]
        self.assertEqual([s["outbounds"][0]["tag"] for s in slots], ["first", "new"])
        for i, slot in enumerate(slots, 1):
            self.assertEqual(slot["inbounds"][0]["listen"], "127.0.0.1")
            self.assertEqual(slot["inbounds"][0]["port"], 10800 + i)
        self.assertEqual(self.retire.call_args.args[2]["id"], "oldest")
        cli.cmd_cron(None)
        self.create.assert_called_once()

    def test_no_spend_on_preflight_failure(self):
        self.ssh.side_effect = FleetError("offline")
        with self.assertRaises(FleetError):
            cli.cmd_cron(None)
        self.create.assert_not_called()

    def test_failed_update_preserves_pair_and_blocks_retries(self):
        self.ssh.side_effect = [None, FleetError("unverified")]
        with self.assertRaises(FleetError):
            cli.cmd_cron(None)
        self.assertEqual(self.serving(), ["first", "oldest"])
        with self.assertRaises(FleetError):
            ops.rotate(self.inv, State(self.inv.state_path))
        self.create.assert_called_once()
        self.retire.assert_not_called()

    def test_resume_reuses_only_idle_candidate(self):
        self.ssh.side_effect = [None, FleetError("trial failed")]
        with self.assertRaises(FleetError):
            cli.cmd_cron(None)
        self.ssh.side_effect = None
        with self.assertRaises(FleetError):
            ops.resume_bridge(self.inv, self.state, "first")
        ops.resume_bridge(self.inv, self.state, "new")
        self.assertEqual(self.serving(), ["first", "new"])
        self.create.assert_called_once()
        self.retire.assert_called_once()
        self.assertNotIn("pending_rotation", State(self.inv.state_path).data)

    def test_post_drain_failure_keeps_old_server(self):
        self.ssh.side_effect = [None, None, FleetError("lost")]
        with self.assertRaises(FleetError):
            cli.cmd_cron(None)
        self.assertEqual(self.serving(), ["first", "new"])
        self.retire.assert_not_called()
        self.assertEqual(State(self.inv.state_path).data["pending_rotation"], "oldest")

    def test_provider_timeout_stops_later_billing(self):
        self.create.side_effect = FleetError("timeout")
        for _ in range(2):
            with self.assertRaises(FleetError):
                ops.rotate(self.inv, State(self.inv.state_path))
        self.create.assert_called_once()

    def test_reject_duplicate_or_missing_paths(self):
        a, b = router.resolve_uris(self.inv, self.state)
        for uris in ([a], [a, a], [a, b.replace("security=reality", "security=none")]):
            with self.assertRaises(FleetError):
                render.xray_slots(uris, "version")

    def test_dashboard_slots(self):
        self.mock(router_stats, "_get_json").side_effect = [{"proxies": {
            "main-1-out": {"type": "SOCKS"}, "other": {"type": "SOCKS"},
            "main-2-out": {"type": "SOCKS"}, "url": {"type": "URLTest", "now": "main-1-out"}
        }}, {}]
        snapshot = router_stats.clash_snapshot("test")
        self.assertEqual(len(snapshot["exits"]), 2)
        self.assertEqual(snapshot["selected"], "main-1-out")
