from __future__ import annotations

from unittest.mock import Mock, PropertyMock

import pytest
from eth_account import Account
from web3.exceptions import TimeExhausted, Web3RPCError

from mandate_gateway import fuji
from mandate_gateway.domain import Cents
from mandate_gateway.fuji import XSGD_CONTRACT_ADDRESS, FujiClient, FujiError

TX_HASH_BYTES = bytes.fromhex("ab" * 32)
TX_HASH = "0x" + TX_HASH_BYTES.hex()


def _mock_client() -> tuple[FujiClient, Mock, Mock]:
    client = FujiClient("http://127.0.0.1:0")
    eth = Mock()
    eth.gas_price = 25_000_000_000
    eth.get_balance.return_value = 10**18
    eth.get_transaction_count.return_value = 7
    eth.send_raw_transaction.return_value = TX_HASH_BYTES
    fn = Mock()
    fn.estimate_gas.return_value = 65_000
    fn.build_transaction.side_effect = lambda params: {**params, "to": XSGD_CONTRACT_ADDRESS, "value": 0}
    token = Mock()
    token.functions.balanceOf.return_value.call.return_value = 20_000_000
    token.functions.transfer.return_value = fn
    client._web3 = Mock(eth=eth)
    client._token = token
    return client, eth, token


def test_transfer_wraps_offline_gas_error() -> None:
    client, eth, _ = _mock_client()
    type(eth).gas_price = PropertyMock(side_effect=ConnectionError("rpc offline"))

    with pytest.raises(FujiError):
        client.transfer_xsgd(Account.create().key.hex(), Account.create().address, Cents(500))

    eth.send_raw_transaction.assert_not_called()


def test_send_failure_raises_unknown_with_derived_hash_and_no_retry() -> None:
    client, eth, _ = _mock_client()
    eth.send_raw_transaction.side_effect = TimeoutError("send timed out")

    with pytest.raises(FujiError, match=r"0x[0-9a-f]{64}") as error:
        client.transfer_xsgd(Account.create().key.hex(), Account.create().address, Cents(500))

    assert isinstance(error.value, fuji.FujiTxUnknown)
    assert eth.send_raw_transaction.call_count == 1


def test_receipt_failure_raises_unknown_with_hash_and_no_second_send() -> None:
    client, eth, _ = _mock_client()
    eth.wait_for_transaction_receipt.side_effect = TimeExhausted("not mined")

    with pytest.raises(FujiError, match=TX_HASH) as error:
        client.transfer_xsgd(Account.create().key.hex(), Account.create().address, Cents(500))

    assert isinstance(error.value, fuji.FujiTxUnknown)
    assert eth.send_raw_transaction.call_count == 1


def test_authorization_used_wraps_rpc_failure() -> None:
    client, _, token = _mock_client()
    token.functions.authorizationState.return_value.call.side_effect = Web3RPCError("rpc error")

    with pytest.raises(FujiError):
        client.authorization_used(Account.create().address, "0x" + "11" * 32)
