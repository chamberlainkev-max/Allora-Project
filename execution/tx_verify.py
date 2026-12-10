"""
execution/tx_verify.py
======================
F01 / ALL-12 — decode and verify unsigned PumpPortal transactions before local signing.

Rejects transactions that:
  - cannot be decoded
  - use address-lookup tables that cannot be resolved
  - invoke a program outside the allowlist
  - do not invoke the Pump.fun program
  - are not signed / fee-paid by the expected wallet
  - do not reference the expected mint (buy / sell / create)
  - include unexpected System SOL transfers (source / amount cap)
  - include SPL Token Approve / SetAuthority (delegation takeovers)
  - set a compute-unit price above the configured cap

v0 transactions with ALTs are allowed when the caller supplies resolved
lookup-table addresses (fetched from RPC) so account keys can be expanded safely.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Mapping, Sequence

from solders.pubkey import Pubkey
from solders.transaction import VersionedTransaction

# Pump.fun bonding-curve program (mainnet)
PUMPFUN_PROGRAM_ID = Pubkey.from_string("6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P")
# Pump.fun trade router used by current PumpPortal local txs
PUMPFUN_TRADE_PROGRAM_ID = Pubkey.from_string("FAdo9NCw1ssek6Z6yeWzWjhLVsr8uiCwcWNUnKgzTnHe")

SYSTEM_PROGRAM_ID = "11111111111111111111111111111111"
TOKEN_PROGRAM_ID = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN_2022_PROGRAM_ID = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
ASSOCIATED_TOKEN_PROGRAM_ID = "ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL"
COMPUTE_BUDGET_PROGRAM_ID = "ComputeBudget111111111111111111111111111111"

_PUMP_PROGRAMS = frozenset({
    str(PUMPFUN_PROGRAM_ID),
    str(PUMPFUN_TRADE_PROGRAM_ID),
})

_ALLOWED_PROGRAMS = frozenset({
    str(PUMPFUN_PROGRAM_ID),
    str(PUMPFUN_TRADE_PROGRAM_ID),
    SYSTEM_PROGRAM_ID,
    TOKEN_PROGRAM_ID,
    TOKEN_2022_PROGRAM_ID,
    ASSOCIATED_TOKEN_PROGRAM_ID,
    COMPUTE_BUDGET_PROGRAM_ID,
})

_TOKEN_PROGRAMS = frozenset({TOKEN_PROGRAM_ID, TOKEN_2022_PROGRAM_ID})

# SPL Token instruction discriminators (single-byte)
_TOKEN_IX_APPROVE = 4
_TOKEN_IX_SET_AUTHORITY = 6
_TOKEN_IX_TRANSFER = 3
_TOKEN_IX_APPROVE_CHECKED = 13
_TOKEN_IX_TRANSFER_CHECKED = 12

# System Program: Transfer = 2 (u32 LE)
_SYSTEM_IX_TRANSFER = 2

# ComputeBudget: SetComputeUnitPrice = 3 (u8)
_CB_SET_COMPUTE_UNIT_PRICE = 3

# Without an explicit spend cap, only tiny System transfers (ATA rent dust) are allowed.
_DEFAULT_MAX_INCIDENTAL_LAMPORTS = 10_000_000  # 0.01 SOL
_DEFAULT_MAX_PRIORITY_MICROLAMPORTS = 500_000


class UnsafeTransactionError(ValueError):
    """Raised when an unsigned transaction fails F01 verification."""


@dataclass(frozen=True)
class TxExpectation:
    """What the caller intends the unsigned transaction to do."""

    wallet_pubkey: str
    action: str  # "buy" | "sell" | "create"
    mint: str
    # Optional: max lamports any System Transfer may move from the wallet.
    # If omitted, only incidental rent-sized transfers (<= 0.01 SOL) are allowed.
    max_sol_lamports: int | None = None
    # Optional: max microlamports-per-CU for SetComputeUnitPrice.
    max_priority_microlamports: int | None = None


def build_account_keys(
    message,
    lookup_addresses: Mapping[str, Sequence[Pubkey]] | None = None,
) -> list[Pubkey]:
    """
    Expand a v0 message's account keys using resolved address-lookup tables.
    Order: static keys, then all writable ALT accounts, then all readonly ALT accounts.
    """
    keys = list(message.account_keys)
    lookups = getattr(message, "address_table_lookups", None) or []
    if not lookups:
        return keys

    if not lookup_addresses:
        raise UnsafeTransactionError("address lookup tables require resolved account keys")

    writable: list[Pubkey] = []
    readonly: list[Pubkey] = []
    for lookup in lookups:
        table_id = str(lookup.account_key)
        addrs = lookup_addresses.get(table_id)
        if addrs is None:
            raise UnsafeTransactionError(f"missing lookup table: {table_id}")
        for idx in lookup.writable_indexes:
            if idx < 0 or idx >= len(addrs):
                raise UnsafeTransactionError("lookup writable index out of range")
            writable.append(addrs[idx])
        for idx in lookup.readonly_indexes:
            if idx < 0 or idx >= len(addrs):
                raise UnsafeTransactionError("lookup readonly index out of range")
            readonly.append(addrs[idx])
    return keys + writable + readonly


def _ix_accounts(ix, keys: Sequence[Pubkey]) -> list[Pubkey]:
    out: list[Pubkey] = []
    for idx in ix.accounts:
        if idx < 0 or idx >= len(keys):
            raise UnsafeTransactionError("instruction account index out of range")
        out.append(keys[idx])
    return out


def _check_compute_budget(data: bytes, max_price: int) -> None:
    if not data:
        return
    kind = data[0]
    if kind != _CB_SET_COMPUTE_UNIT_PRICE:
        return
    if len(data) < 9:
        raise UnsafeTransactionError("invalid SetComputeUnitPrice data")
    price = struct.unpack_from("<Q", data, 1)[0]
    if price > max_price:
        raise UnsafeTransactionError(
            f"compute-unit price {price} exceeds cap {max_price}"
        )


def _check_system_transfer(
    data: bytes,
    accounts: Sequence[Pubkey],
    wallet: Pubkey,
    max_lamports: int,
) -> None:
    if len(data) < 4:
        return
    disc = struct.unpack_from("<I", data, 0)[0]
    if disc != _SYSTEM_IX_TRANSFER:
        return
    if len(data) < 12:
        raise UnsafeTransactionError("invalid System Transfer data")
    if len(accounts) < 2:
        raise UnsafeTransactionError("System Transfer missing accounts")
    source = accounts[0]
    lamports = struct.unpack_from("<Q", data, 4)[0]
    if source != wallet:
        raise UnsafeTransactionError("System Transfer source is not the expected wallet")
    if lamports > max_lamports:
        raise UnsafeTransactionError(
            f"System Transfer lamports {lamports} exceed cap {max_lamports}"
        )


def _check_token_instruction(
    data: bytes,
    accounts: Sequence[Pubkey],
    wallet: Pubkey,
) -> None:
    if not data:
        return
    kind = data[0]
    # Fail closed on delegation / authority changes (ALL-12 / F14 path).
    if kind in {_TOKEN_IX_APPROVE, _TOKEN_IX_APPROVE_CHECKED, _TOKEN_IX_SET_AUTHORITY}:
        raise UnsafeTransactionError("token Approve/SetAuthority is not allowed")

    if kind == _TOKEN_IX_TRANSFER:
        # accounts: source, destination, authority
        if len(accounts) < 3:
            raise UnsafeTransactionError("Token Transfer missing accounts")
        if accounts[2] != wallet:
            raise UnsafeTransactionError("Token Transfer authority is not the expected wallet")
        return

    if kind == _TOKEN_IX_TRANSFER_CHECKED:
        # accounts: source, mint, destination, authority
        if len(accounts) < 4:
            raise UnsafeTransactionError("Token TransferChecked missing accounts")
        if accounts[3] != wallet:
            raise UnsafeTransactionError(
                "Token TransferChecked authority is not the expected wallet"
            )


def _inspect_instructions(
    instructions,
    keys: Sequence[Pubkey],
    wallet: Pubkey,
    *,
    max_sol_lamports: int,
    max_priority_microlamports: int,
) -> list[Pubkey]:
    program_ids: list[Pubkey] = []
    for ix in instructions:
        idx = ix.program_id_index
        if idx < 0 or idx >= len(keys):
            raise UnsafeTransactionError("instruction program_id_index out of range")
        program_id = keys[idx]
        program_ids.append(program_id)
        pid = str(program_id)
        data = bytes(ix.data)
        accounts = _ix_accounts(ix, keys)

        if pid == COMPUTE_BUDGET_PROGRAM_ID:
            _check_compute_budget(data, max_priority_microlamports)
        elif pid == SYSTEM_PROGRAM_ID:
            _check_system_transfer(data, accounts, wallet, max_sol_lamports)
        elif pid in _TOKEN_PROGRAMS:
            _check_token_instruction(data, accounts, wallet)
        # Pump + ATA: presence/allowlist checked below; deep CPI decode is out of band.
    return program_ids


def verify_unsigned_transaction(
    unsigned_tx_bytes: bytes,
    expected: TxExpectation,
    *,
    lookup_addresses: Mapping[str, Sequence[Pubkey]] | None = None,
    account_keys: Sequence[Pubkey] | None = None,
) -> None:
    """
    Decode unsigned tx bytes and verify they match the caller's intent.
    Raises UnsafeTransactionError on any mismatch.

    For v0 txs with ALTs, pass either:
      - lookup_addresses: {lookup_table_pubkey: [addresses...]} from RPC, or
      - account_keys: fully expanded key list (static + writable ALTs + readonly ALTs)
    """
    action = expected.action.lower().strip()
    if action not in {"buy", "sell", "create"}:
        raise UnsafeTransactionError(f"unsupported action: {expected.action}")

    try:
        wallet = Pubkey.from_string(expected.wallet_pubkey)
        mint = Pubkey.from_string(expected.mint)
    except Exception as exc:
        raise UnsafeTransactionError(f"invalid wallet/mint pubkey: {exc}") from exc

    try:
        tx = VersionedTransaction.from_bytes(unsigned_tx_bytes)
    except Exception as exc:
        raise UnsafeTransactionError(f"cannot decode transaction: {exc}") from exc

    message = tx.message
    lookups = getattr(message, "address_table_lookups", None) or []

    if account_keys is not None:
        keys = list(account_keys)
    else:
        try:
            keys = build_account_keys(message, lookup_addresses)
        except UnsafeTransactionError:
            raise
        except Exception as exc:
            raise UnsafeTransactionError(f"cannot expand account keys: {exc}") from exc

    if lookups and len(keys) <= len(message.account_keys):
        raise UnsafeTransactionError("address lookup tables require resolved account keys")

    if not keys:
        raise UnsafeTransactionError("transaction has no account keys")

    header = message.header
    num_signers = header.num_required_signatures
    signer_keys = keys[:num_signers]
    if wallet not in signer_keys:
        raise UnsafeTransactionError("expected wallet is not a required signer")

    # Fee payer is always account key 0 on Solana.
    if keys[0] != wallet:
        raise UnsafeTransactionError("expected wallet is not the fee payer")

    if mint not in keys:
        raise UnsafeTransactionError("expected mint is not present in transaction accounts")

    instructions = list(message.instructions)
    if not instructions:
        raise UnsafeTransactionError("transaction has no instructions")

    max_sol = (
        expected.max_sol_lamports
        if expected.max_sol_lamports is not None
        else _DEFAULT_MAX_INCIDENTAL_LAMPORTS
    )
    if max_sol < 0:
        raise UnsafeTransactionError("max_sol_lamports must be >= 0")

    if expected.max_priority_microlamports is not None:
        max_price = expected.max_priority_microlamports
    else:
        try:
            from config import settings
            max_price = int(settings.MAX_PRIORITY_FEE_MICROLAMPORTS)
        except Exception:
            max_price = _DEFAULT_MAX_PRIORITY_MICROLAMPORTS

    program_ids = _inspect_instructions(
        instructions,
        keys,
        wallet,
        max_sol_lamports=max_sol,
        max_priority_microlamports=max_price,
    )

    for program_id in program_ids:
        if str(program_id) not in _ALLOWED_PROGRAMS:
            raise UnsafeTransactionError(f"disallowed program: {program_id}")

    if not any(str(pid) in _PUMP_PROGRAMS for pid in program_ids):
        raise UnsafeTransactionError("Pump.fun program is not invoked")
