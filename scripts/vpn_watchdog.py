#!/usr/bin/env python3
"""Restart gluetun when it is stuck mid-restart.

gluetun restarts its own tunnel when the healthcheck fails, and on 2026-12-07
that restart logged `[vpn] stopping` and never got further. It sat there for
fifteen days: no VPN, no forwarded port, no downloads. Nothing was *wrong* with
the fail-safes — the VPN gate and the namespace binding held, so nothing leaked
— but nothing fixed it either, and the daily doctor alert could not get out,
because the bot's Telegram traffic goes through gluetun's own HTTP proxy.

This runs every couple of minutes from a timer. If gluetun reports `stopping`
or `stopped` on a tick and is *still* not running a grace period later, it
restarts the container, and Deluge with it (Deluge lives in gluetun's network
namespace, which a gluetun restart replaces). Afterwards it says so on
Telegram — the proxy is back by then, so the message gets through.

Deliberately narrow:

  * a normal self-restart takes seconds, so the grace period means it never
    fights one;
  * `--cooldown` caps it at one restart per hour, so a tunnel that is down for
    a reason a restart cannot fix (expired credentials, provider outage) does
    not turn into a restart loop;
  * an unreachable control server is left alone — that is a dead container,
    which docker's own restart policy handles.

    python scripts/vpn_watchdog.py             # normal, scheduled use
    python scripts/vpn_watchdog.py --dry-run   # say what it would do
"""

from __future__ import annotations

import argparse
import json
import socket
import subprocess
import sys
import time
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO_ROOT))
sys.path.insert(0, str(_REPO_ROOT / "scripts"))

STATE_PATH = _REPO_ROOT / "tmp" / "vpn_watchdog.json"
STUCK_STATES = {"stopping", "stopped"}
GRACE_SECONDS = 300
COOLDOWN_SECONDS = 3600


def decide(
    state: str | None,
    now: float,
    saved: dict,
    grace: float = GRACE_SECONDS,
    cooldown: float = COOLDOWN_SECONDS,
) -> tuple[str, dict]:
    """What to do this tick, and the state to remember.

    Returns one of "ok", "wait", "restart", "cooldown". Pure, so the timing
    rules are testable without a clock or a container.
    """
    saved = dict(saved)
    if state is None:
        # Control server unreachable: not this script's fault to fix, and not
        # evidence the stuck period ended either, so leave the clock alone.
        return "ok", saved
    if state not in STUCK_STATES:
        saved.pop("stuck_since", None)
        return "ok", saved

    since = saved.setdefault("stuck_since", now)
    if now - since < grace:
        return "wait", saved
    last = saved.get("last_restart")
    if last is not None and now - last < cooldown:
        return "cooldown", saved
    return "restart", saved


def load_state(path: Path = STATE_PATH) -> dict:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_state(state: dict, path: Path = STATE_PATH) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2))
        tmp.replace(path)
    except OSError as exc:
        print(f"could not persist watchdog state: {exc}", file=sys.stderr)


def _docker_restart(*names: str) -> str:
    """Restart containers in order. Returns "" on success, else the reason."""
    for name in names:
        try:
            proc = subprocess.run(
                ["docker", "restart", name],
                capture_output=True, text=True, timeout=120,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return f"docker restart {name}: {exc}"
        if proc.returncode != 0:
            return f"docker restart {name}: {proc.stderr.strip() or proc.returncode}"
    return ""


def _wait_running(base: str, api_key: str, seconds: int = 90) -> bool:
    from torrent_agent.vpn import _gluetun_get

    deadline = time.time() + seconds
    while time.time() < deadline:
        status = _gluetun_get(base, "/v1/vpn/status", api_key)
        if isinstance(status, dict) and status.get("status") == "running":
            return True
        time.sleep(5)
    return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("-c", "--config", default=None)
    parser.add_argument("--gluetun", default="gluetun", help="gluetun container name")
    parser.add_argument("--dependents", nargs="*", default=["deluge"],
                        help="containers in gluetun's namespace, restarted after it")
    parser.add_argument("--grace", type=float, default=GRACE_SECONDS)
    parser.add_argument("--cooldown", type=float, default=COOLDOWN_SECONDS)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    from torrent_agent.config import load_config
    from torrent_agent.vpn import _gluetun_get

    cfg = load_config(args.config).get("vpn", {})
    base = str(cfg.get("control_url") or "http://127.0.0.1:8000")
    api_key = str(cfg.get("api_key") or "")

    payload = _gluetun_get(base, "/v1/vpn/status", api_key)
    state = payload.get("status") if isinstance(payload, dict) else None

    now = time.time()
    saved = load_state()
    action, new = decide(state, now, saved, args.grace, args.cooldown)

    if action != "restart":
        if action in ("wait", "cooldown"):
            print(f"gluetun {state!r}: {action}", file=sys.stderr)
        if not args.dry_run:
            save_state(new)
        return 0

    minutes = int((now - new["stuck_since"]) // 60)
    print(f"gluetun stuck in {state!r} for {minutes} min — restarting", file=sys.stderr)
    if args.dry_run:
        print(f"would run: docker restart {args.gluetun} {' '.join(args.dependents)}")
        return 0

    # Record the attempt first: if the restart itself hangs or the script is
    # killed, the cooldown must still hold.
    new["last_restart"] = now
    save_state(new)

    problem = _docker_restart(args.gluetun, *args.dependents)
    ok = not problem and _wait_running(base, api_key)

    host = socket.gethostname()
    if ok:
        new.pop("stuck_since", None)
        save_state(new)
        text = (f"🔧 VPN on {host} was stuck in '{state}' for {minutes} min. "
                f"Restarted {args.gluetun} and {', '.join(args.dependents) or 'nothing else'}; "
                f"it is running again.")
    else:
        text = (f"⚠ VPN on {host} is stuck in '{state}' ({minutes} min) and a restart "
                f"did not fix it: {problem or 'did not return to running within 90s'}. "
                f"Downloads are blocked until someone looks.")

    from torrent_agent import error_report

    if not ok:
        error_report.record_error("vpn_watchdog", "restart failed", text)

    from doctor_alert import send

    sent = send(text)
    if sent:
        print(f"alert not delivered: {sent}", file=sys.stderr)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
