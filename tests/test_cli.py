from __future__ import annotations

import json
from pathlib import Path
from typing import ClassVar

import pytest
from eth_account import Account
from eth_account.signers.local import LocalAccount
from web3 import HTTPProvider

from mandate_gateway import cli
from mandate_gateway.audit import AuditLog, db_path_in
from mandate_gateway.domain import ANY_SHOP, Cents, ShopHost
from mandate_gateway.fuji import FujiClient, FujiTxUnknown
from mandate_gateway.mandate import list_mandates
from mandate_gateway.store import GatewayStore


class _FakeFuji:
    """XSGD ledger keyed by address, mirroring transfer and sweep semantics."""

    balances: ClassVar[dict[str, int]] = {}
    used_nonces: ClassVar[set[str]] = set()

    def xsgd_balance(self, address: str) -> Cents:
        return Cents(self.balances.get(address, 0))

    def authorization_used(self, agent: str, nonce: str) -> bool:
        return nonce in self.used_nonces

    def transfer_xsgd(self, treasury_private_key: str, to_address: str, amount: Cents) -> str:
        treasury = Account.from_key(treasury_private_key).address
        if self.balances.get(treasury, 0) < amount:
            raise cli.FujiError("treasury has insufficient XSGD")
        self.balances[treasury] -= amount
        self.balances[to_address] = self.balances.get(to_address, 0) + amount
        return "0xfund"

    def sweep_xsgd(self, agent_private_key: str, treasury_private_key: str) -> str | None:
        agent = Account.from_key(agent_private_key).address
        treasury = Account.from_key(treasury_private_key).address
        amount = self.balances.get(agent, 0)
        if amount == 0:
            return None
        self.balances[agent] = 0
        self.balances[treasury] = self.balances.get(treasury, 0) + amount
        return "0xsweep"


@pytest.fixture
def treasury(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> LocalAccount:
    account = Account.create()
    monkeypatch.setenv("WALLET_PRIVATE_KEY", "0x" + account.key.hex())
    monkeypatch.setenv("MANDATE_GATEWAY_HOME", str(tmp_path))
    monkeypatch.delenv("MANDATE_GATEWAY_TREASURY", raising=False)
    monkeypatch.delenv("MANDATE_GATEWAY_MODE", raising=False)
    monkeypatch.setattr(cli, "load_dotenv", lambda: None)
    monkeypatch.setattr(cli, "FujiClient", _FakeFuji)
    _FakeFuji.balances = {account.address: 1000}
    _FakeFuji.used_nonces = set()
    return account


def test_corrupt_database_is_reported_without_a_traceback(
    tmp_path: Path, treasury: LocalAccount, capsys: pytest.CaptureFixture[str]
) -> None:
    db_path_in(tmp_path).write_bytes(b"not sqlite")

    assert cli.main(["mandate", "show"]) == 1
    assert "Cannot read gateway database" in capsys.readouterr().err


def test_replacing_a_mandate_returns_old_funds_and_funds_the_new_wallet(
    tmp_path: Path, treasury: LocalAccount, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MANDATE_GATEWAY_MODE", "live")
    create = ["mandate", "create", "--budget", "10", "--per-purchase", "10", "--ttl-hours", "4"]
    assert cli.main(create) == 0
    assert cli.main([*create, "--replace"]) == 0

    new, old = list_mandates(tmp_path)
    assert old.state.revoked_at is not None
    assert _FakeFuji.balances[old.terms.agent_wallet] == 0
    assert _FakeFuji.balances[new.terms.agent_wallet] == 1000
    assert _FakeFuji.balances[treasury.address] == 0


def test_mandate_create_shops_flag_and_printed_output(
    tmp_path: Path, treasury: LocalAccount, capsys: pytest.CaptureFixture[str]
) -> None:
    base = ["mandate", "create", "--budget", "10", "--per-purchase", "10", "--ttl-hours", "4"]

    assert cli.main(base) == 0
    out = capsys.readouterr().out
    assert "lazada.sg" in out
    assert list_mandates(tmp_path)[0].terms.merchants == frozenset({ShopHost("lazada.sg")})

    assert cli.main([*base, "--replace", "--shops", "https://www.shopee.sg/cart, Amazon.SG"]) == 0
    out = capsys.readouterr().out
    assert "amazon.sg, shopee.sg" in out
    assert list_mandates(tmp_path)[0].terms.merchants == frozenset(
        {ShopHost("amazon.sg"), ShopHost("shopee.sg")}
    )

    assert cli.main([*base, "--replace", "--shops", "any"]) == 0
    out = capsys.readouterr().out
    assert "any" in out
    assert list_mandates(tmp_path)[0].terms.merchants == frozenset({ANY_SHOP})

    assert cli.main([*base, "--replace", "--shops", "any,lazada.sg"]) == 1
    assert capsys.readouterr().err


@pytest.fixture
def rpc_down(treasury: LocalAccount, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_args: object) -> None:
        raise ConnectionError("connection refused")

    monkeypatch.setenv("MANDATE_GATEWAY_MODE", "live")
    monkeypatch.setattr(HTTPProvider, "make_request", refuse)
    monkeypatch.setattr(cli, "FujiClient", FujiClient)


CREATE = ["mandate", "create", "--budget", "10", "--per-purchase", "10", "--ttl-hours", "4"]


@pytest.mark.usefixtures("rpc_down")
def test_mandate_create_warns_when_the_rpc_is_down(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(CREATE) == 0

    assert "funding agent wallet" in capsys.readouterr().err
    assert len(list_mandates(tmp_path)) == 1


@pytest.mark.usefixtures("rpc_down")
def test_status_still_reports_when_the_rpc_is_down_and_the_database_is_corrupt(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(CREATE) == 0
    db_path_in(tmp_path).write_bytes(b"not sqlite")
    capsys.readouterr()

    assert cli.main(["status"]) == 0

    status = json.loads(capsys.readouterr().out)
    assert "connection refused" in status["treasury_balance_error"]
    assert "active_mandate_error" in status
    assert status["audit"]["valid"] is False


@pytest.fixture
def offline(treasury: LocalAccount, monkeypatch: pytest.MonkeyPatch) -> None:
    def forbid(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("network access forbidden outside live mode")

    monkeypatch.setattr(cli, "FujiClient", forbid)
    monkeypatch.setattr(cli, "probe_card_api", forbid)


@pytest.mark.usefixtures("offline")
def test_mock_default_cli_lifecycle_stays_offline(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(CREATE) == 0
    capsys.readouterr()
    assert cli.main(["status"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["mode"] == "mock"
    assert status["active_mandate"]["remaining_xsgd_sgd"] == "10.00"
    assert "treasury_xsgd_sgd" not in status

    first = list_mandates(tmp_path)[0]
    store = GatewayStore(tmp_path)
    store.record_payment_signed(
        agent_wallet=first.terms.agent_wallet,
        merchant="lazada.sg",
        nonce="0x" + "11" * 32,
        valid_before=1_900_000_000,
        card_amount=Cents(600),
        now=1_700_000_000,
    )
    store.record_payment_issued(
        agent_wallet=first.terms.agent_wallet,
        merchant="lazada.sg",
        nonce="0x" + "11" * 32,
        card_opaque_id="mock_card_1",
        settlement_tx="0x" + "0" * 64,
        card_amount=Cents(600),
        total=Cents(550),
        now=1_700_000_001,
    )
    assert cli.main(["mandate", "show"]) == 0
    assert json.loads(capsys.readouterr().out)["mock_xsgd_balance"] == "S$4.00"

    assert cli.main([*CREATE, "--replace"]) == 0
    assert sum(rec.state.revoked_at is None for rec in list_mandates(tmp_path)) == 1
    assert cli.main(["mandate", "revoke"]) == 0
    assert all(rec.state.revoked_at is not None for rec in list_mandates(tmp_path))
    audit = AuditLog.in_state_dir(tmp_path)
    assert not {"mandate_funded", "mandate_swept"} & {e.kind for e in audit.read_entries()}
    assert cli.main(["audit", "verify"]) == 0
    capsys.readouterr()
    assert cli.main(["audit", "export"]) == 0
    exported = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [entry["kind"] for entry in exported] == [e.kind for e in audit.read_entries()]
    assert cli.main(["probe"]) == 1
    assert "live" in capsys.readouterr().err.lower()


@pytest.mark.usefixtures("offline")
def test_mock_status_reports_corrupt_database(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(CREATE) == 0
    db_path_in(tmp_path).write_bytes(b"not sqlite")
    capsys.readouterr()
    assert cli.main(["status"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert "treasury_balance_error" not in status
    assert "active_mandate_error" in status
    assert status["audit"]["valid"] is False


@pytest.mark.usefixtures("offline")
def test_invalid_mode_fails_before_mutation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert cli.main(CREATE) == 0
    before = list_mandates(tmp_path)
    monkeypatch.setenv("MANDATE_GATEWAY_MODE", "bogus")
    assert cli.main([*CREATE, "--replace"]) == 1
    assert cli.main(["mandate", "revoke"]) == 1
    assert list_mandates(tmp_path) == before


def test_unknown_fuji_tx_stops_funding_without_manual_advice(
    treasury: LocalAccount, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fail_fund(*_args: object) -> str:
        raise FujiTxUnknown("Fuji transaction 0xdeadbeef outcome is unknown")

    monkeypatch.setenv("MANDATE_GATEWAY_MODE", "live")
    monkeypatch.setattr(HTTPProvider, "make_request", lambda *_: pytest.fail("network blocked"))
    monkeypatch.setattr(_FakeFuji, "transfer_xsgd", fail_fund)
    assert cli.main(CREATE) == 1
    out, err = capsys.readouterr()
    assert "0xdeadbeef" in err and "check" in err.lower() and "before retrying" in err.lower()
    assert "fund manually" not in out.lower()


@pytest.mark.parametrize("cmd", [[*CREATE, "--replace"], ["mandate", "revoke"]])
def test_unknown_fuji_tx_stops_further_sweeps_and_funding(
    tmp_path: Path,
    treasury: LocalAccount,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    cmd: list[str],
) -> None:
    assert cli.main(CREATE) == 0 and cli.main([*CREATE, "--replace"]) == 0
    before_count = len(list_mandates(tmp_path))
    capsys.readouterr()
    sweeps = 0

    def fail_sweep(*_args: object) -> str | None:
        nonlocal sweeps
        sweeps += 1
        raise FujiTxUnknown("Fuji transaction 0xbad5weep outcome is unknown")

    monkeypatch.setenv("MANDATE_GATEWAY_MODE", "live")
    monkeypatch.setattr(HTTPProvider, "make_request", lambda *_: pytest.fail("network blocked"))
    monkeypatch.setattr(_FakeFuji, "sweep_xsgd", fail_sweep)
    monkeypatch.setattr(_FakeFuji, "transfer_xsgd", lambda *_: pytest.fail("funding must not run"))
    assert cli.main(cmd) == 1
    out, err = capsys.readouterr()
    assert sweeps == 1
    assert len(list_mandates(tmp_path)) == before_count
    assert "0xbad5weep" in err and "check" in err.lower() and "before retrying" in err.lower()
    assert "re-run" not in out.lower()


def test_payment_pending_and_resolve_unblocks_settled_payment_while_guarding_live_unexpired(
    tmp_path: Path,
    treasury: LocalAccount,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("MANDATE_GATEWAY_MODE", "live")
    assert cli.main(CREATE) == 0
    wallet = list_mandates(tmp_path)[0].terms.agent_wallet
    nonce = "0x" + "cc" * 32
    store = GatewayStore(tmp_path)
    store.record_payment_signed(
        agent_wallet=wallet,
        merchant="lazada.sg",
        nonce=nonce,
        valid_before=4_000_000_000,
        card_amount=Cents(800),
        now=1_700_000_000,
    )
    store.record_payment_unknown(
        agent_wallet=wallet,
        nonce=nonce,
        valid_before=4_000_000_000,
        error="timeout",
        now=1_700_000_001,
    )
    capsys.readouterr()

    assert cli.main(["payment", "pending"]) == 0
    pending = json.loads(capsys.readouterr().out)
    assert len(pending) == 1
    assert pending[0]["nonce"] == nonce
    assert pending[0]["onchain_authorization_used"] is False

    # Cannot clear an unexpired, unused live authorization because StraitsX could still settle it.
    assert cli.main(["payment", "resolve", nonce, "--reason", "premature"]) == 1
    assert "still valid" in capsys.readouterr().err

    # Once confirmed settled on-chain, operator resolution clears it cleanly.
    _FakeFuji.used_nonces.add(nonce)
    assert cli.main(["payment", "resolve", nonce, "--reason", "verified on snowtrace"]) == 0
    assert "Resolved payment" in capsys.readouterr().out
    assert store.unsettled_payments(wallet) == []
    assert cli.main(["audit", "verify"]) == 0


def test_mandate_recover_sweeps_stranded_xsgd_even_after_database_is_deleted(
    tmp_path: Path,
    treasury: LocalAccount,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("MANDATE_GATEWAY_MODE", "live")
    assert cli.main(CREATE) == 0
    funded_wallet = list_mandates(tmp_path)[0].terms.agent_wallet
    assert _FakeFuji.balances[funded_wallet] == 1000
    assert _FakeFuji.balances[treasury.address] == 0

    # Wipe the entire local gateway database, simulating accidental deletion.
    for path in tmp_path.glob("gateway.db*"):
        path.unlink()
    capsys.readouterr()

    assert cli.main(["mandate", "recover", "--gap-limit", "3", "--dry-run"]) == 0
    dry_out = capsys.readouterr().out
    assert funded_wallet in dry_out
    assert _FakeFuji.balances[funded_wallet] == 1000

    assert cli.main(["mandate", "recover", "--gap-limit", "3"]) == 0
    out = capsys.readouterr().out
    assert "Recovered S$10.00 XSGD" in out
    assert _FakeFuji.balances[funded_wallet] == 0
    assert _FakeFuji.balances[treasury.address] == 1000


def test_mandate_recover_skips_active_wallet_unless_include_active_is_passed(
    tmp_path: Path,
    treasury: LocalAccount,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("MANDATE_GATEWAY_MODE", "live")
    assert cli.main(CREATE) == 0
    funded_wallet = list_mandates(tmp_path)[0].terms.agent_wallet
    capsys.readouterr()

    assert cli.main(["mandate", "recover", "--gap-limit", "3"]) == 0
    assert "Skipping active mandate wallet" in capsys.readouterr().out
    assert _FakeFuji.balances[funded_wallet] == 1000

    assert cli.main(["mandate", "recover", "--gap-limit", "3", "--include-active"]) == 0
    assert _FakeFuji.balances[funded_wallet] == 0
    assert _FakeFuji.balances[treasury.address] == 1000
