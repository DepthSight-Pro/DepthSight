"""Run the wallet SDK with its own dependencies when the API uses a separate environment."""

import json
import sys


def main():
    operation, network = sys.argv[1:]
    if network not in {"testnet", "mainnet"}:
        raise ValueError("Unexpected Decibel network")
    if operation == "delegate":
        from aptos_sdk.account import Account

        key = Account.generate()
        value = {"address": str(key.address()), "private_key": str(key.private_key)}
    elif operation == "delegate-address":
        from aptos_sdk.account import Account

        value = {"address": str(Account.load_key(sys.stdin.read()).address())}
    elif operation == "config":
        from decibel import MAINNET_CONFIG, TESTNET_CONFIG

        config = TESTNET_CONFIG if network == "testnet" else MAINNET_CONFIG
        value = {"chain_id": config.chain_id, "fullnode_url": config.fullnode_url}
    else:
        raise ValueError("Unexpected wallet SDK operation")
    print(json.dumps(value))


if __name__ == "__main__":
    main()
