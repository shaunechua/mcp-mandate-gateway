from decimal import Decimal
from typing import Any, Callable

from web3 import Web3
from web3.exceptions import ContractLogicError


FUJI_RPC_URL = "https://api.avax-test.network/ext/bc/C/rpc"
WALLET_ADDRESS = "0x71D41559B55920603298e74Dd4777eaD1f0Ae03b"
XSGD_CONTRACT_ADDRESS = "0xd769410dc8772695A7f55a304d2125320A65c2a5"

ERC20_ABI = [
    {
        "name": "balanceOf",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"name": "account", "type": "address"}],
        "outputs": [{"name": "", "type": "uint256"}],
    },
    {
        "name": "decimals",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"name": "", "type": "uint8"}],
    },
    {
        "name": "symbol",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"name": "", "type": "string"}],
    },
    {
        "name": "name",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"name": "", "type": "string"}],
    },
    {
        "name": "version",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"name": "", "type": "string"}],
    },
    {
        "name": "DOMAIN_SEPARATOR",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"name": "", "type": "bytes32"}],
    },
    {
        "name": "authorizationState",
        "type": "function",
        "stateMutability": "view",
        "inputs": [
            {"name": "authorizer", "type": "address"},
            {"name": "nonce", "type": "bytes32"},
        ],
        "outputs": [{"name": "", "type": "bool"}],
    },
]

web3 = Web3(Web3.HTTPProvider(FUJI_RPC_URL))

if not web3.is_connected():
    raise RuntimeError("Could not connect to Avalanche Fuji")

wallet = Web3.to_checksum_address(WALLET_ADDRESS)
token_address = Web3.to_checksum_address(XSGD_CONTRACT_ADDRESS)
token = web3.eth.contract(address=token_address, abi=ERC20_ABI)


def call_optional(call: Callable[[], Any]) -> Any | None:
    try:
        return call()
    except ContractLogicError:
        return None


raw_balance = token.functions.balanceOf(wallet).call()
decimals = token.functions.decimals().call()
symbol = token.functions.symbol().call()
name = token.functions.name().call()
version = call_optional(token.functions.version().call)
domain_separator = call_optional(token.functions.DOMAIN_SEPARATOR().call)
zero_nonce_used = call_optional(
    token.functions.authorizationState(wallet, bytes(32)).call
)
balance = Decimal(raw_balance) / (Decimal(10) ** decimals)
avax_balance = Decimal(web3.eth.get_balance(wallet)) / Decimal(10**18)
bytecode = web3.eth.get_code(token_address)

print(f"Network chain ID: {web3.eth.chain_id}")
print(f"Wallet: {wallet}")
print(f"AVAX balance: {avax_balance} AVAX")
print(f"Token name: {name}")
print(f"Token: {symbol}")
print(f"EIP-712 version view: {version or 'not exposed'}")
print(f"Decimals: {decimals}")
print(f"Balance: {balance} {symbol}")
print(
    "DOMAIN_SEPARATOR:",
    Web3.to_hex(domain_separator) if domain_separator else "not exposed",
)
print(f"Contract bytecode size: {len(bytecode)} bytes")
print(
    "authorizationState interface:",
    (
        f"available (zero nonce used: {zero_nonce_used})"
        if zero_nonce_used is not None
        else "not exposed"
    ),
)