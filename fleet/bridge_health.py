"""Conservative replacement policy for paired, router-side measurements."""
from __future__ import annotations

from dataclasses import dataclass
import json

from . import router
from .util import FleetError, now


@dataclass(frozen=True)
class Verdict:
    # Only a fully healthy pair is eligible for age-based rotation.
    healthy: bool
    replace: int | None
    reason: str


def _ok(path: dict) -> bool:
    return path["ip"].isdigit() and path["web"].isdigit() and path["live"] > 0


def assess(report: dict, names: list[str], timestamp: int) -> Verdict:
    """Decide from independent rounds, never from the selector's cached delay."""
    rows = report["history"][-10:]
    if (not rows or report["version"] != 2 or report["names"] != names or len(names) != 2 or len(set(names)) != 2
            or not 0 <= timestamp - rows[-1]["t"] <= 150
            or any(not 35 <= b["t"] - a["t"] <= 150 for a, b in zip(rows, rows[1:]))):
        raise FleetError("missing, stale or mismatched bridge measurements")
    errors = {"local", "timeout", "tls", "dns", "transport", "status", "wrong_ip"}
    for row in rows:
        if ([p["name"] for p in row["paths"]] != names or type(row["control"]) is not bool
                or type(row["alternate"]) is not bool):
            raise FleetError("unexpected bridge sample")
        for path in row["paths"]:
            for v in (path["ip"], path["web"]):
                if v not in errors and not (v.isdigit() and 0 < int(v) <= 10000):
                    raise FleetError("invalid HTTPS measurement")
            if type(path["live"]) is not int or path["live"] < 0:
                raise FleetError("invalid sing-box measurement")
    if len(rows) < 6:
        return Verdict(False, None, "waiting for six fresh health rounds")
    if not all(r["control"] for r in rows[-2:]):
        return Verdict(False, None, "direct HTTPS or local DNS unhealthy")
    stable = []
    reasons = []
    for i in (0, 1):
        # Compare only simultaneous probes. Shared outages, a dead local SOCKS
        # listener, and a failed sing-box API alone must never buy a server.
        matched = [r for r in rows if r["control"] and _ok(r["paths"][1-i])]
        failures, slow = [], []
        endpoints = set()
        for row in matched:
            path, peer = row["paths"][i], row["paths"][1-i]
            if "local" in (path["ip"], path["web"]):
                continue
            # HTTP refusals alone can be endpoint policy. Require independent
            # destinations and a transport, TLS, timeout or identity failure.
            bad = [key for key in ("ip", "web")
                   if path[key] in {"timeout", "transport", "tls", "wrong_ip"}]
            if bad:
                failures.append(row)
                endpoints.update((key, row["alternate"]) for key in bad)
            elif _ok(path) and int(path["web"]) >= max(3500, 2 * int(peer["web"])):
                slow.append(row)
        # Require a recent problem, not just the tail of a recovered incident.
        recent = rows[-3]["t"]
        if len(failures) >= 3 and len(endpoints) >= 2 and failures[-1]["t"] >= recent:
            reasons.append((i, f"{len(failures)} asymmetric HTTPS or exit IP failures"))
        elif (len(slow) >= 5 and len({r["alternate"] for r in slow}) == 2
              and slow[-1]["t"] >= recent):
            reasons.append((i, f"{len(slow)} HTTPS probes over 3.5s and twice as slow as peer"))
        good = [r["control"] and _ok(r["paths"][i]) for r in rows]
        stable.append(all(good[-2:]) and sum(good) >= len(rows) - 1 and len(slow) < 3)
    if len(reasons) == 1:
        i, reason = reasons[0]
        if stable[1-i]:
            return Verdict(False, i, f"{names[i]}: {reason}")
    if all(stable):
        return Verdict(True, None, "both paths stable")
    return Verdict(False, None, "insufficient healthy controls or intermittent/shared fault, holding rotation")


def read(inv, state) -> Verdict:
    data = router._ssh(inv, "cat /tmp/fleet-watch/health.json", timeout=15).stdout
    try:
        return assess(json.loads(data), [n["name"] for n in state.serving_exits()], now())
    except (ValueError, TypeError, KeyError, AttributeError, IndexError) as e:
        raise FleetError("invalid bridge health history") from e
