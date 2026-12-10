"""
On/off + status for the Pre-Scope / Scope sniper.

Usage:
  python scripts/sniper_ctl.py status
  python scripts/sniper_ctl.py enable
  python scripts/sniper_ctl.py disable
  python scripts/sniper_ctl.py enable --also-env   # remind which .env line to set
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from config import settings


PM2_NAME = "sniper"


def _env_enabled() -> bool:
    return os.getenv("SNIPER_ENABLED", "true").lower() == "true"


def _pm2_status() -> str:
    try:
        out = subprocess.check_output(
            ["pm2", "jlist"], text=True, stderr=subprocess.DEVNULL
        )
        import json

        for app in json.loads(out or "[]"):
            if app.get("name") == PM2_NAME:
                return str(app.get("pm2_env", {}).get("status", "unknown"))
    except (FileNotFoundError, subprocess.CalledProcessError, ValueError):
        pass
    return "n/a (pm2 not available)"


def cmd_status() -> int:
    env_on = _env_enabled()
    cfg_on = bool(settings.SNIPER_ENABLED)
    pm2 = _pm2_status()
    print(f"SNIPER_ENABLED (process env): {env_on}")
    print(f"settings.SNIPER_ENABLED:      {cfg_on}")
    print(f"PM2 '{PM2_NAME}' status:      {pm2}")
    print()
    print("Armed = SNIPER_ENABLED=true AND pm2 process running")
    print("Off   = SNIPER_ENABLED=false  OR  pm2 stop sniper")
    print()
    print(f"Wallet key set: {bool(settings.SNIPER_WALLET_PRIVATE_KEY)}")
    print(
        f"Buy zone: {settings.SNIPER_BUY_MIN_PCT:g}–{settings.SNIPER_BUY_MAX_PCT:g}% | "
        f"prescope {settings.SNIPER_PRESCOPE_PCT:g}%"
    )
    return 0


def cmd_set(enabled: bool, also_env: bool) -> int:
    verb = "ENABLED" if enabled else "DISABLED"
    val = "true" if enabled else "false"
    print(f"Sniper {verb}.")
    print(f"Set in .env / PM2 env: SNIPER_ENABLED={val}")
    if enabled:
        print("Then: pm2 restart sniper --update-env   (or: pm2 start sniper)")
    else:
        print("Then: pm2 stop sniper")
    if also_env:
        print("(No .env file was rewritten — edit SNIPER_ENABLED manually or via your deploy path.)")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Pre-Scope sniper on/off control")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status")

    p_en = sub.add_parser("enable")
    p_en.add_argument("--also-env", action="store_true")

    p_dis = sub.add_parser("disable")
    p_dis.add_argument("--also-env", action="store_true")

    args = parser.parse_args()
    if args.cmd == "status":
        return cmd_status()
    if args.cmd == "enable":
        return cmd_set(True, args.also_env)
    if args.cmd == "disable":
        return cmd_set(False, args.also_env)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
