from eth_account import Account


account = Account.create()

print(f"WALLET_ADDRESS={account.address}")
print(f"WALLET_PRIVATE_KEY={account.key.hex()}")