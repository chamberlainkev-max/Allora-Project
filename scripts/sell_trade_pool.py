"""
Sell 100% of a mint from every wallet in a trade-pool tier (Kevin exit / reset).

Usage:
  python scripts/sell_trade_pool.py --tier 20 --mint <MINT> --dry-run
  python scripts/sell_trade_pool.py --tier 20 --mint <MINT> --live
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from solders.pubkey import Pubkey

from config import settings
from execution.priority_fee import calculate_priority_fee_sol
from execution.rpc_client import SolanaRPCClient
from execution.trade_pool import TIERS, is_tier_enabled, load_state, save_state, wallets_for_tier
from execution.tx_verify import TxExpectation
from integrations.pumpfun_client import PumpFunClient, sign_transaction_async
from logging_config.logger import get_logger

log = get_logger(__name__)

_TOKEN_PROGRAMS = (
    "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",
    "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",
)


async def token_ui_amount(rpc: SolanaRPCClient, owner: str, mint: str) -> float:
    total = 0.0
    for program in _TOKEN_PROGRAMS:
        try:
            raw = await rpc._raw_call(  # noqa: SLF001
                "getTokenAccountsByOwner",
                [owner, {"programId": program}, {"encoding": "jsonParsed"}],
            )
        except Exception:
            continue
        for v in (raw or {}).get("value") or []:
            info = v["account"]["data"]["parsed"]["info"]
            if info.get("mint") != mint:
                continue
            total += float(info["tokenAmount"].get("uiAmount") or 0)
    return total


async def run_sell(tier: int, mint: str, live: bool, stagger: float) -> int:
    if tier not in TIERS:
        print(f"Bad tier {tier}")
        return 1
    if not is_tier_enabled(tier):
        print(f"Tier {tier} not armed. Enable via trade_pool_ctl + env, then retry.")
        return 1

    allowed = (settings.TRADE_POOL_ALLOWED_MINT or "").strip()
    if live:
        if not allowed:
            print("LIVE blocked: set TRADE_POOL_ALLOWED_MINT first.")
            return 1
        if mint != allowed:
            print(f"LIVE blocked: mint {mint} != allowed {allowed}")
            return 1

    wallets = wallets_for_tier(tier)
    print(f"Tier {tier} | wallets={len(wallets)} | sell=100% | mint={mint}")
    print(f"Mode: {'LIVE' if live else 'DRY-RUN'} | stagger={stagger}s")

    fills = 0
    fails = 0
    skips = 0

    if not live:
        for w in wallets:
            print(f"[{w.index}] {w.pubkey[:10]}… dry-run: would sell 100%")
            fills += 1
        state = load_state()
        state["last_sell"] = {
            "tier": tier,
            "mint": mint,
            "live": False,
            "fills": fills,
            "fails": 0,
            "skips": 0,
            "ts": int(time.time()),
        }
        save_state(state)
        print(f"Done sell dry-run: fills={fills}")
        return 0

    pf = PumpFunClient()
    async with SolanaRPCClient() as rpc:
        for w in wallets:
            kp = w.keypair()
            try:
                tok = await token_ui_amount(rpc, w.pubkey, mint)
                sol = await rpc.get_balance(Pubkey.from_string(w.pubkey)) / 1e9
            except Exception as exc:
                print(f"[{w.index}] balance failed: {exc}")
                fails += 1
                continue

            print(f"[{w.index}] {w.pubkey[:10]}… tokens={tok:.4f} sol={sol:.6f}")
            if tok <= 0:
                print("       skip: no tokens")
                skips += 1
                continue
            if sol < 0.004:
                print("       FAIL: need ~0.004 SOL for sell fees")
                fails += 1
                continue

            try:
                # Keep fee tiny — wallets only have residual SOL after buys.
                priority = min(await calculate_priority_fee_sol(rpc), 0.00005)
                unsigned = await pf.get_unsigned_trade_tx(
                    wallet_pubkey=w.pubkey,
                    token_mint=mint,
                    action="sell",
                    amount="100%",
                    slippage_pct=max(int(settings.TRADE_POOL_BUY_SLIPPAGE_PCT), 30),
                    priority_fee_sol=priority,
                    denominated_in_sol=False,
                    pool="auto",
                )
                signed = await sign_transaction_async(
                    unsigned,
                    [kp],
                    TxExpectation(wallet_pubkey=w.pubkey, action="sell", mint=mint),
                    rpc,
                )
                sig = await rpc.send_raw_transaction(signed)
                ok = await rpc.confirm_transaction(sig)
                log.info(
                    "trade_pool_sell",
                    tier=tier,
                    index=w.index,
                    mint=mint[:12],
                    sig=str(sig),
                    confirmed=ok,
                )
                print(f"       sell sig={sig} confirmed={ok}")
                if ok:
                    fills += 1
                else:
                    fails += 1
            except Exception as exc:
                fails += 1
                log.error("trade_pool_sell_failed", index=w.index, reason=str(exc))
                print(f"       FAIL: {exc}")

            if stagger > 0:
                await asyncio.sleep(stagger)

    state = load_state()
    state["last_sell"] = {
        "tier": tier,
        "mint": mint,
        "live": True,
        "fills": fills,
        "fails": fails,
        "skips": skips,
        "ts": int(time.time()),
    }
    save_state(state)
    print(f"Done sell tier {tier}: fills={fills} fails={fails} skips={skips}")
    return 0 if fails == 0 else 2


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--tier", type=int, required=True, choices=TIERS)
    p.add_argument("--mint", default="", help="defaults to TRADE_POOL_ALLOWED_MINT")
    p.add_argument("--live", action="store_true")
    p.add_argument("--dry-run", action="store_true", default=True)
    p.add_argument("--stagger", type=float, default=None)
    args = p.parse_args()
    mint = (args.mint or settings.TRADE_POOL_ALLOWED_MINT or "").strip()
    if not mint:
        print("Provide --mint or set TRADE_POOL_ALLOWED_MINT")
        return 1
    stagger = (
        float(args.stagger)
        if args.stagger is not None
        else max(float(settings.TRADE_POOL_STAGGER_SECONDS), 8.0)
    )
    return asyncio.run(run_sell(args.tier, mint, bool(args.live), stagger))


if __name__ == "__main__":
    raise SystemExit(main())
