"""Offline regression tests. No real inventory, SSH, or cloud calls."""
import json
import tempfile
import unittest
from unittest.mock import patch

from fleet import bridge_health, cli, config, ops, render, router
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

    def monitored(self, replace):
        self.inv.router.health_watch = True
        rd = self.mock(bridge_health, "read")
        rd.return_value = bridge_health.Verdict(replace is None, replace, "test")

    def test_health_beats_age_but_obeys_cooldown(self):
        self.monitored(0)
        self.state.exits[0]["created_at"] = now() - 9*3600
        self.state.data["last_bridge_rotation"] = now() - 120
        cli.cmd_cron(None)
        self.create.assert_not_called()
        self.state.data["last_bridge_rotation"] = 0
        cli.cmd_cron(None)
        self.assertEqual(self.serving(), ["new", "oldest"])
        self.assertEqual(self.ssh.call_args_list[0].args[2].split()[-1], "keep2")

    def test_ambiguous_create_stays_blocked(self):
        self.monitored(0)
        self.create.side_effect = FleetError("timeout")
        for _ in range(2):
            with self.assertRaises(FleetError):
                cli.cmd_cron(None)
        self.create.assert_called_once()

    def test_same_provider_pool_recovers_diversity(self):
        self.monitored(None)
        self.state.exits[1]["provider"] = "first"
        self.inv.exits.providers = [config.ProviderSpec(n, n) for n in ("first", "other")]
        cli.cmd_cron(None)
        self.assertEqual(self.create.call_args.kwargs["want_provider"], "other")

    def test_strikes_survive_cooldown_without_counting_same_window_twice(self):
        self.monitored(0)
        self.inv.exits.providers = [config.ProviderSpec(n, n) for n in ("first", "oldest")]
        self.state.data["last_bridge_rotation"] = now()
        cli.cmd_cron(None)
        cli.cmd_cron(None)
        hits = self.state.data["bridge_faults"]["first"]
        self.assertEqual(len(hits), 1)
        self.create.assert_not_called()
        hits[0] -= 16 * 60
        self.state.data["last_bridge_rotation"] = 0
        cli.cmd_cron(None)
        self.assertEqual(self.create.call_args.kwargs["want_provider"], "oldest")
        restored = State(self.inv.state_path)
        self.assertEqual(ops._bridge_penalties(restored, None), {"first"})
        with patch.object(ops, "now", return_value=now() + 86401):
            self.assertFalse(ops._bridge_penalties(restored, None))

    def test_healthy_age_rotation_waits_instead_of_stacking(self):
        self.monitored(None)
        self.inv.exits.providers = [config.ProviderSpec(n, n) for n in ("first", "oldest")]
        self.state.data["bridge_faults"] = {"oldest": [now()-1800, now()-60]}
        cli.cmd_cron(None)
        self.create.assert_not_called()
        self.ssh.assert_not_called()
        self.inv.exits.providers.append(config.ProviderSpec("third", "third"))
        cli.cmd_cron(None)
        self.assertEqual(self.create.call_args.kwargs["want_provider"], "third")

    def test_recycled_ip_requires_two_trials_with_no_extra_create(self):
        self.monitored(1)
        self.state.data["bridge_retired"] = {"9.9.9.9": now()+86400}
        cli.cmd_cron(None)
        self.assertEqual(self.serving(), ["first", "oldest"])
        self.assertEqual(self.ssh.call_args.args[2].split()[-1], "trial")
        self.assertNotIn("router_fingerprint", self.state.data)
        self.retire.assert_not_called()
        self.state = State(self.inv.state_path)
        ops.rotate(self.inv, self.state)
        self.assertEqual(self.serving(), ["first", "oldest"])
        self.state.get_exit("new")["bridge_trial_passed"] -= 601
        ops.rotate(self.inv, self.state)
        self.assertEqual(self.serving(), ["first", "new"])
        self.create.assert_called_once()
        self.retire.assert_called_once()

    def test_expired_ip_does_not_delay_update(self):
        self.monitored(1)
        self.state.data["bridge_retired"] = {"9.9.9.9": now()-1}
        cli.cmd_cron(None)
        self.assertEqual(self.serving(), ["first", "new"])

    def test_automatic_retry_without_second_purchase(self):
        self.monitored(1)
        self.ssh.side_effect = [None, None, FleetError("trial failed")]
        with self.assertRaises(FleetError):
            cli.cmd_cron(None)
        self.assertEqual(self.serving(), ["first", "oldest"])
        self.ssh.side_effect = None
        cli.cmd_cron(None)
        self.assertEqual(self.serving(), ["first", "new"])
        self.create.assert_called_once()
        self.retire.assert_called_once()

    def test_repeated_trial_failure_retires_only_idle_candidate(self):
        self.monitored(1)
        def reject(inv, payload, cmd, **kw):
            if cmd.endswith(" update"):
                raise FleetError("failed trial")
        self.ssh.side_effect = reject
        for _ in range(3):
            with self.assertRaises(FleetError):
                cli.cmd_cron(None)
        cli.cmd_cron(None)
        cli.cmd_cron(None)
        self.assertEqual(self.serving(), ["first", "oldest"])
        self.assertEqual(self.retire.call_args.args[2]["id"], "new")
        self.create.assert_called_once()

    def test_drain_retry_requires_stable_pair(self):
        self.monitored(None)
        self.ssh.side_effect = [None, None, None, FleetError("drain failed")]
        with self.assertRaises(FleetError):
            cli.cmd_cron(None)
        self.ssh.side_effect = None
        bridge_health.read.return_value = bridge_health.Verdict(False, 0, "fault")
        with self.assertRaises(FleetError):
            cli.cmd_cron(None)
        self.retire.assert_not_called()
        bridge_health.read.return_value = bridge_health.Verdict(True, None, "ok")
        cli.cmd_cron(None)
        self.retire.assert_called_once()
        self.create.assert_called_once()
        self.assertEqual(self.serving(), ["first", "new"])

    def test_dashboard_pin_overrides_urltest(self):
        self.mock(router_stats, "_get_json").side_effect = [{"proxies": {
            "main-out": {"type": "Selector", "now": "main-1-out"},
            "main-urltest-out": {"type": "URLTest", "now": "main-2-out"}
        }}, {}]
        self.assertEqual(router_stats.clash_snapshot("test")["selected"], "main-1-out")

    def test_dashboard_slots(self):
        self.mock(router_stats, "_get_json").side_effect = [{"proxies": {
            "main-1-out": {"type": "SOCKS"}, "other": {"type": "SOCKS"},
            "main-2-out": {"type": "SOCKS"}, "url": {"type": "URLTest", "now": "main-1-out"}
        }}, {}]
        snapshot = router_stats.clash_snapshot("test")
        self.assertEqual(len(snapshot["exits"]), 2)
        self.assertEqual(snapshot["selected"], "main-1-out")
