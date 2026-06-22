from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from eth_account import Account
from eth_account.signers.local import LocalAccount
import pytest

from mandate_gateway import cli
from mandate_gateway.domain import Cents
from mandate_gateway.mandate import list_mandates


class _FakeFuji:
    """XSGD ledger keyed by address, mirroring transfer and sweep semantics."""

    balances: dict[str, int] = {}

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

    def xsgd_balance(self, address: str) -> Cents:
        return Cents(self.balances.get(address, 0))

    def avax_balance_wei(self, address: str) -> int:
        return 10**18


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
    return account


def _json_objects(text: str) -> list[dict[str, Any]]:
    decoder = json.JSONDecoder()
    objects, idx = [], 0
    while idx < len(text.rstrip()):
        obj, idx = decoder.raw_decode(text, idx)
        objects.append(obj)
        while idx < len(text) and text[idx].isspace():
            idx += 1
    return objects


def test_status_show_revoke_and_audit_verify_report_the_mandate_lifecycle(
    tmp_path: Path, treasury: LocalAccount, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["mandate", "create", "--budget", "10", "--per-purchase", "10", "--ttl-hours", "4"]) == 0
    (record,) = list_mandates(tmp_path)
    capsys.readouterr()

    assert cli.main(["status"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["mode"] == "live"
    assert status["treasury"] == treasury.address
    assert status["treasury_xsgd_sgd"] == "0.00"
    assert status["treasury_avax"] == "1.000000"
    assert status["active_mandate"] == {
        "agent_wallet": record.terms.agent_wallet,
        "merchants": ["lazada"],
        "budget_sgd": "10.00",
        "per_purchase_cap_sgd": "10.00",
        "expires_at": record.terms.expires_at,
        "remaining_xsgd_sgd": "10.00",
    }
    assert status["audit"]["valid"] is True
    assert status["audit"]["entries"] == 2

    assert cli.main(["mandate", "show"]) == 0
    (shown,) = _json_objects(capsys.readouterr().out)
    assert shown == {
        "index": 0,
        "state": "active",
        "treasury": treasury.address,
        "agent_wallet": record.terms.agent_wallet,
        "merchants": ["lazada"],
        "budget_sgd": "10.00",
        "per_purchase_cap_sgd": "10.00",
        "expires_at": record.terms.expires_at,
        "revoked_at": None,
        "onchain_xsgd_balance": "S$10.00",
    }

    assert cli.main(["mandate", "revoke"]) == 0
    assert "Revoked mandate" in capsys.readouterr().out
    assert _FakeFuji.balances[treasury.address] == 1000
    assert cli.main(["mandate", "revoke"]) == 0
    assert "already revoked" in capsys.readouterr().out

    assert cli.main(["status"]) == 0
    assert json.loads(capsys.readouterr().out)["active_mandate"] is None

    assert cli.main(["audit", "verify"]) == 0
    assert capsys.readouterr().out.startswith("OK: 4 entries verified")


def test_corrupt_mandate_file_is_reported_without_a_traceback(
    tmp_path: Path, treasury: LocalAccount, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "mandates").mkdir()
    (tmp_path / "mandates" / "broken.json").write_text("{not json", encoding="utf-8")

    assert cli.main(["mandate", "show"]) == 1
    assert "Cannot read mandate file" in capsys.readouterr().err


def test_replacing_a_mandate_returns_old_funds_and_funds_the_new_wallet(
    tmp_path: Path, treasury: LocalAccount
) -> None:
    create = ["mandate", "create", "--budget", "10", "--per-purchase", "10", "--ttl-hours", "4"]
    assert cli.main(create) == 0
    assert cli.main([*create, "--replace"]) == 0

    new, old = list_mandates(tmp_path)
    assert old.state.revoked_at is not None
    assert _FakeFuji.balances[old.terms.agent_wallet] == 0
    assert _FakeFuji.balances[new.terms.agent_wallet] == 1000
    assert _FakeFuji.balances[treasury.address] == 0
