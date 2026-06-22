from __future__ import annotations

from pathlib import Path

from eth_account import Account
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


def test_replacing_a_mandate_returns_old_funds_and_funds_the_new_wallet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    treasury = Account.create()
    monkeypatch.setenv("WALLET_PRIVATE_KEY", "0x" + treasury.key.hex())
    monkeypatch.setenv("MANDATE_GATEWAY_HOME", str(tmp_path))
    monkeypatch.setattr(cli, "load_dotenv", lambda: None)
    monkeypatch.setattr(cli, "FujiClient", _FakeFuji)
    _FakeFuji.balances = {treasury.address: 1000}

    create = ["mandate", "create", "--budget", "10", "--per-purchase", "10", "--ttl-hours", "4"]
    assert cli.main(create) == 0
    assert cli.main([*create, "--replace"]) == 0

    new, old = list_mandates(tmp_path)
    assert old.state.revoked_at is not None
    assert _FakeFuji.balances[old.terms.agent_wallet] == 0
    assert _FakeFuji.balances[new.terms.agent_wallet] == 1000
    assert _FakeFuji.balances[treasury.address] == 0
