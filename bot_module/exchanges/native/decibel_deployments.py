"""Pin published Decibel Move deployments independently from the SDK version.

The historical Python SDK still carries an older testnet address. The
official TypeScript SDK's checked-in testnet ABI verifies the new package
and its delegated trading/conditional entry points.
"""

from .catalog import NETWORKS, NativeVenueError, aptos_address

PACKAGES = {
    "mainnet": "0x50ead22afd6ffd9769e3b3d6e0e64a2a350d68e8b102c4e72e33d0b8cfdfdb06",
    "testnet": "0xd368b820fdfbfe004679cdb0facef4b920c4fc0c2c80bd2fecf3843a93427bd1",
}


def decibel_package(network):
    if NETWORKS.get(("decibel", network.name)) != network:
        raise NativeVenueError("Unexpected Decibel deployment network")
    return aptos_address(PACKAGES[network.name])
