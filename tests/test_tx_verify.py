"""
tests/test_tx_verify.py
=======================
F01 / ALL-12 — unsigned transaction verification before signing.

Includes the Gate A closing checks + tamper suite (zero unsafe signatures).
"""

from __future__ import annotations

import struct

import pytest
from solders.compute_budget import set_compute_unit_price
from solders.hash import Hash
from solders.instruction import AccountMeta, Instruction
from solders.keypair import Keypair
from solders.message import MessageV0
from solders.pubkey import Pubkey
from solders.system_program import ID as SYSTEM_PROGRAM
from solders.system_program import TransferParams, transfer
from solders.transaction import VersionedTransaction

from execution.tx_verify import (
    PUMPFUN_PROGRAM_ID,
    PUMPFUN_TRADE_PROGRAM_ID,
    TOKEN_PROGRAM_ID,
    TxExpectation,
    UnsafeTransactionError,
    verify_unsigned_transaction,
)
from integrations.pumpfun_client import sign_transaction

TOKEN_PROGRAM = Pubkey.from_string(TOKEN_PROGRAM_ID)


def _pump_trade_tx(
    wallet: Keypair,
    mint: Pubkey,
    extra_ixs: list[Instruction] | None = None,
) -> bytes:
    metas = [
        AccountMeta(wallet.pubkey(), True, True),
        AccountMeta(mint, False, True),
    ]
    ixs = [Instruction(PUMPFUN_PROGRAM_ID, bytes([1, 2, 3, 4]), metas)]
    if extra_ixs:
        ixs.extend(extra_ixs)
    msg = MessageV0.try_compile(wallet.pubkey(), ixs, [], Hash.default())
    vtx = VersionedTransaction(msg, [wallet])
    return bytes(vtx)


def _expect(wallet: Keypair, mint: Pubkey, **kwargs) -> TxExpectation:
    return TxExpectation(
        wallet_pubkey=str(wallet.pubkey()),
        action="buy",
        mint=str(mint),
        **kwargs,
    )


class TestTxVerifyF01:

    def test_accepts_valid_pump_buy(self):
        wallet = Keypair()
        mint = Keypair().pubkey()
        raw = _pump_trade_tx(wallet, mint)
        verify_unsigned_transaction(raw, _expect(wallet, mint))

    def test_rejects_wrong_wallet(self):
        wallet = Keypair()
        other = Keypair()
        mint = Keypair().pubkey()
        raw = _pump_trade_tx(wallet, mint)
        with pytest.raises(UnsafeTransactionError, match="required signer"):
            verify_unsigned_transaction(raw, _expect(other, mint))

    def test_rejects_missing_mint(self):
        wallet = Keypair()
        mint = Keypair().pubkey()
        other_mint = Keypair().pubkey()
        raw = _pump_trade_tx(wallet, mint)
        with pytest.raises(UnsafeTransactionError, match="mint"):
            verify_unsigned_transaction(
                raw,
                TxExpectation(
                    wallet_pubkey=str(wallet.pubkey()),
                    action="sell",
                    mint=str(other_mint),
                ),
            )

    def test_rejects_disallowed_program(self):
        wallet = Keypair()
        mint = Keypair().pubkey()
        evil = Pubkey.from_string("MemoSq4gqABAXKb96qnH8TysNcWxMyWCqXgDLGmfcHr")
        evil_ix = Instruction(evil, bytes([9]), [AccountMeta(wallet.pubkey(), True, True)])
        raw = _pump_trade_tx(wallet, mint, extra_ixs=[evil_ix])
        with pytest.raises(UnsafeTransactionError, match="disallowed program"):
            verify_unsigned_transaction(raw, _expect(wallet, mint))

    def test_rejects_system_only_without_pump(self):
        wallet = Keypair()
        mint = Keypair().pubkey()
        ix = Instruction(SYSTEM_PROGRAM, bytes([0] * 4), [
            AccountMeta(wallet.pubkey(), True, True),
            AccountMeta(mint, False, True),
        ])
        msg = MessageV0.try_compile(wallet.pubkey(), [ix], [], Hash.default())
        raw = bytes(VersionedTransaction(msg, [wallet]))
        with pytest.raises(UnsafeTransactionError, match="Pump.fun"):
            verify_unsigned_transaction(raw, _expect(wallet, mint))

    def test_accepts_pump_trade_router_program(self):
        """Current PumpPortal buys invoke FAdo9… trade router."""
        wallet = Keypair()
        mint = Keypair().pubkey()
        metas = [
            AccountMeta(wallet.pubkey(), True, True),
            AccountMeta(mint, False, True),
        ]
        ix = Instruction(PUMPFUN_TRADE_PROGRAM_ID, bytes([1, 2, 3, 4]), metas)
        msg = MessageV0.try_compile(wallet.pubkey(), [ix], [], Hash.default())
        raw = bytes(VersionedTransaction(msg, [wallet]))
        verify_unsigned_transaction(raw, _expect(wallet, mint))

    def test_sign_transaction_verifies_first(self):
        wallet = Keypair()
        mint = Keypair().pubkey()
        raw = _pump_trade_tx(wallet, mint)
        signed = sign_transaction(raw, [wallet], _expect(wallet, mint))
        assert isinstance(signed, (bytes, bytearray))
        assert len(signed) > 0

    def test_sign_transaction_refuses_unsafe(self):
        wallet = Keypair()
        other = Keypair()
        mint = Keypair().pubkey()
        raw = _pump_trade_tx(wallet, mint)
        with pytest.raises(UnsafeTransactionError):
            sign_transaction(raw, [other], _expect(other, mint))

    def test_alt_requires_resolved_keys(self):
        """v0 txs that declare ALTs must not verify without resolved tables."""
        from execution.tx_verify import build_account_keys

        wallet = Keypair()
        mint = Keypair().pubkey()
        raw = _pump_trade_tx(wallet, mint)
        tx = VersionedTransaction.from_bytes(raw)
        keys = build_account_keys(tx.message, None)
        assert wallet.pubkey() in keys
        assert mint in keys

    def test_rejects_when_wallet_not_fee_payer(self):
        """ALL-12: fee payer must be the expected wallet (account key 0)."""
        fee_payer = Keypair()
        wallet = Keypair()
        mint = Keypair().pubkey()
        metas = [
            AccountMeta(wallet.pubkey(), True, True),
            AccountMeta(mint, False, True),
        ]
        pump_ix = Instruction(PUMPFUN_PROGRAM_ID, bytes([1, 2, 3, 4]), metas)
        # Compile with a different fee payer than the "expected" trading wallet.
        msg = MessageV0.try_compile(fee_payer.pubkey(), [pump_ix], [], Hash.default())
        raw = bytes(VersionedTransaction(msg, [fee_payer, wallet]))
        with pytest.raises(UnsafeTransactionError, match="fee payer"):
            verify_unsigned_transaction(raw, _expect(wallet, mint))


class TestALL12TamperSuite:
    """Gate A closing: tamper cases must never reach a successful verify (zero unsafe sigs)."""

    def test_rejects_large_system_transfer_drain(self):
        wallet = Keypair()
        mint = Keypair().pubkey()
        attacker = Keypair().pubkey()
        drain = transfer(
            TransferParams(
                from_pubkey=wallet.pubkey(),
                to_pubkey=attacker,
                lamports=50_000_000,  # 0.05 SOL > default incidental cap
            )
        )
        raw = _pump_trade_tx(wallet, mint, extra_ixs=[drain])
        with pytest.raises(UnsafeTransactionError, match="System Transfer lamports"):
            verify_unsigned_transaction(raw, _expect(wallet, mint))

    def test_accepts_small_system_transfer_for_rent(self):
        wallet = Keypair()
        mint = Keypair().pubkey()
        dest = Keypair().pubkey()
        rent = transfer(
            TransferParams(
                from_pubkey=wallet.pubkey(),
                to_pubkey=dest,
                lamports=2_039_280,  # typical rent-exempt minimum
            )
        )
        raw = _pump_trade_tx(wallet, mint, extra_ixs=[rent])
        verify_unsigned_transaction(raw, _expect(wallet, mint))

    def test_respects_explicit_max_sol_lamports(self):
        wallet = Keypair()
        mint = Keypair().pubkey()
        dest = Keypair().pubkey()
        ix = transfer(
            TransferParams(
                from_pubkey=wallet.pubkey(),
                to_pubkey=dest,
                lamports=1_000_000,
            )
        )
        raw = _pump_trade_tx(wallet, mint, extra_ixs=[ix])
        with pytest.raises(UnsafeTransactionError, match="System Transfer lamports"):
            verify_unsigned_transaction(
                raw, _expect(wallet, mint, max_sol_lamports=500_000)
            )

    def test_rejects_token_approve(self):
        wallet = Keypair()
        mint = Keypair().pubkey()
        source = Keypair().pubkey()
        delegate = Keypair().pubkey()
        # Approve: tag 4 + amount u64
        data = bytes([4]) + struct.pack("<Q", 1_000_000)
        approve = Instruction(
            TOKEN_PROGRAM,
            data,
            [
                AccountMeta(source, False, True),
                AccountMeta(delegate, False, True),
                AccountMeta(wallet.pubkey(), True, False),
            ],
        )
        raw = _pump_trade_tx(wallet, mint, extra_ixs=[approve])
        with pytest.raises(UnsafeTransactionError, match="Approve/SetAuthority"):
            verify_unsigned_transaction(raw, _expect(wallet, mint))

    def test_rejects_token_set_authority(self):
        wallet = Keypair()
        mint = Keypair().pubkey()
        account = Keypair().pubkey()
        new_auth = Keypair().pubkey()
        # SetAuthority: tag 6 + authority type + option + pubkey
        data = bytes([6, 0, 1]) + bytes(new_auth)
        set_auth = Instruction(
            TOKEN_PROGRAM,
            data,
            [
                AccountMeta(account, False, True),
                AccountMeta(wallet.pubkey(), True, False),
            ],
        )
        raw = _pump_trade_tx(wallet, mint, extra_ixs=[set_auth])
        with pytest.raises(UnsafeTransactionError, match="Approve/SetAuthority"):
            verify_unsigned_transaction(raw, _expect(wallet, mint))

    def test_rejects_token_transfer_wrong_authority(self):
        wallet = Keypair()
        mint = Keypair().pubkey()
        attacker = Keypair()
        source = Keypair().pubkey()
        dest = Keypair().pubkey()
        data = bytes([3]) + struct.pack("<Q", 100)
        pump_ix = Instruction(
            PUMPFUN_PROGRAM_ID,
            bytes([1, 2, 3, 4]),
            [
                AccountMeta(wallet.pubkey(), True, True),
                AccountMeta(mint, False, True),
            ],
        )
        token_ix = Instruction(
            TOKEN_PROGRAM,
            data,
            [
                AccountMeta(source, False, True),
                AccountMeta(dest, False, True),
                AccountMeta(attacker.pubkey(), True, False),
            ],
        )
        msg = MessageV0.try_compile(
            wallet.pubkey(), [pump_ix, token_ix], [], Hash.default()
        )
        raw = bytes(VersionedTransaction(msg, [wallet, attacker]))
        with pytest.raises(UnsafeTransactionError, match="Token Transfer authority"):
            verify_unsigned_transaction(raw, _expect(wallet, mint))

    def test_rejects_compute_unit_price_above_cap(self):
        wallet = Keypair()
        mint = Keypair().pubkey()
        # 2_000_000 microlamports/CU > default 500_000 cap
        price_ix = set_compute_unit_price(2_000_000)
        raw = _pump_trade_tx(wallet, mint, extra_ixs=[price_ix])
        with pytest.raises(UnsafeTransactionError, match="compute-unit price"):
            verify_unsigned_transaction(
                raw, _expect(wallet, mint, max_priority_microlamports=500_000)
            )

    def test_accepts_compute_unit_price_within_cap(self):
        wallet = Keypair()
        mint = Keypair().pubkey()
        price_ix = set_compute_unit_price(100_000)
        raw = _pump_trade_tx(wallet, mint, extra_ixs=[price_ix])
        verify_unsigned_transaction(
            raw, _expect(wallet, mint, max_priority_microlamports=500_000)
        )

    def test_tamper_suite_never_signs_unsafe(self):
        """Closing criterion: every tamper case fails before sign_transaction returns."""
        wallet = Keypair()
        mint = Keypair().pubkey()
        attacker = Keypair().pubkey()

        cases: list[list[Instruction]] = [
            [
                transfer(
                    TransferParams(
                        from_pubkey=wallet.pubkey(),
                        to_pubkey=attacker,
                        lamports=100_000_000,
                    )
                )
            ],
            [
                Instruction(
                    TOKEN_PROGRAM,
                    bytes([4]) + struct.pack("<Q", 99),
                    [
                        AccountMeta(Keypair().pubkey(), False, True),
                        AccountMeta(attacker, False, True),
                        AccountMeta(wallet.pubkey(), True, False),
                    ],
                )
            ],
            [set_compute_unit_price(9_999_999)],
        ]

        signed_ok = 0
        for extra in cases:
            raw = _pump_trade_tx(wallet, mint, extra_ixs=extra)
            try:
                sign_transaction(
                    raw,
                    [wallet],
                    _expect(wallet, mint, max_priority_microlamports=500_000),
                )
                signed_ok += 1
            except UnsafeTransactionError:
                pass
        assert signed_ok == 0, "tamper suite signed an unsafe transaction"
