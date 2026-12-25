"""Owner-only RISEx OperatorHub consent and pinned, read-only testnet proof.

No approval or revocation is submitted here. Linking a signer or opting into a
builder fee must never consent to this separate notional spending authority.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from decimal import Decimal
from hashlib import sha256
import re
import time

from eth_account import Account
from eth_account.messages import encode_typed_data
from eth_utils import keccak

from .accounts import _payload
from .catalog import NativeVenueError, integer, network_for, positive
from .protection import RiseOperatorBudget, rise_prepare_tpsl
from .signing import evm_address

RISK_TESTNET = network_for("risex_testnet")
RPC_URL = "https://testnet.riselabs.xyz"
AUTH = "0x6da86f486b5e6536358f5b122dbe184522ca0ee3"
OPERATOR = "0x03dc3345375fda57b352ebbc7b33fd61daf49a38"
IMPLEMENTATION = "0x53d6c17dd1ddcf74f1a86460acd8ae64af6f3186"
IMPLEMENTATION_SHA256 = (
    "0384a089baf987052bde0e5604bf3ec5a9c16f45cbecfab6bb3fa0a6bd76bb3f"
)
OPERATOR_SHA256 = "e78eff85ff6e6bbd96cf0293a7c873392a3e95d50245aa6681573dc7f9974438"
EIP1967 = "0x360894a13ba1a3210667c828492db98dca3e2076cc3735a920a3ca505d382bbc"
ALLOWANCE_SELECTOR = keccak(text="getAllowance(address,address)")[:4].hex()
LOCKDOWN_SELECTOR = keccak(text="lockdownAllowance(address)")[:4].hex()
WAD = 10**18
MAX_USD = Decimal("1000")
MIN_TTL = 600
MAX_TTL = 3600
HUB_MAX_USD = Decimal("100000")
HUB_MAX_TTL = 365 * 86400
PROOF_AGE = 20
FINALITY_MAX_AGE = 2400
FINALITY_TTL_MARGIN = 600


def _address_word(address):
    return evm_address(address)[2:].zfill(64)


def _hex_bytes(value, size=None):
    if (
        not isinstance(value, str)
        or not re.fullmatch(r"0x(?:[0-9A-Fa-f]{2})+", value)
        or (size is not None and len(value) != 2 + size * 2)
    ):
        raise NativeVenueError("Malformed pinned RISEx RPC bytes")
    return bytes.fromhex(value[2:])


def _quantity(value):
    if not isinstance(value, str) or not re.fullmatch(
        r"0x(?:0|[1-9a-f][0-9a-f]*)", value
    ):
        raise NativeVenueError("Malformed pinned RISEx RPC quantity")
    return int(value, 16)


def decode_allowance(value):
    """Authorization returns two static ABI words, uint96 WAD then uint32 expiry."""
    words = _hex_bytes(value, 64)
    amount = integer(int.from_bytes(words[:32], "big"), 0, 2**96 - 1)
    expires = integer(int.from_bytes(words[32:], "big"), 0, 2**32 - 1)
    return Decimal(amount).scaleb(-18), expires


def _scope(scope, network=RISK_TESTNET):
    if (
        scope.network != network
        or not scope.owner_wallet
        or evm_address(scope.owner_wallet) != evm_address(scope.account)
        or evm_address(scope.account) == evm_address(scope.delegate)
    ):
        raise NativeVenueError(
            "OperatorHub allowance is restricted to the bound RISEx owner and network"
        )
    return evm_address(scope.account)


class RiseOperatorReader:
    """Read the current deployment at one pinned canonical testnet block.

    Supply an unauthenticated JSON-RPC read transport restricted to RPC_URL.
    It should never contain a wallet or signing capability. Read failures,
    stale finalized state, endpoint drift and proxy upgrades all fail closed.
    """

    def __init__(self, rpc, public, *, clock=time.time, mainnet_pin=None):
        self._network = public.network
        if public.network == RISK_TESTNET and mainnet_pin is None:
            self._pin = (
                AUTH,
                OPERATOR,
                IMPLEMENTATION,
                IMPLEMENTATION_SHA256,
                OPERATOR_SHA256,
            )
        elif public.network == network_for("risex") and mainnet_pin is not None:
            auth, operator, implementation, auth_hash, operator_hash = mainnet_pin
            if not all(
                re.fullmatch(r"[0-9a-f]{64}", h) for h in (auth_hash, operator_hash)
            ):
                raise NativeVenueError("RISEx Mainnet code pins are not configured")
            self._pin = (
                evm_address(auth),
                evm_address(operator),
                evm_address(implementation),
                auth_hash,
                operator_hash,
            )
        else:
            raise NativeVenueError(
                "RISEx OperatorHub requires explicit deployment pins"
            )
        self._rpc, self._public, self._clock = rpc, public, clock

    async def read(self, scope, operator=None):
        return await self._at(
            scope, operator or self._pin[1], "finalized", FINALITY_MAX_AGE
        )

    async def read_latest(self, scope, operator=None):
        return await self._at(scope, operator or self._pin[1], "latest", PROOF_AGE)

    async def read_existing(self, scope, operator=None):
        """Use an existing owner-issued grant without creating a new approval."""
        finalized, latest = await asyncio.gather(
            self.read(scope, operator), self.read_latest(scope, operator)
        )
        now = int(self._clock())
        if latest.expires_at <= now or latest.remaining_usd <= 0:
            raise NativeVenueError(
                "RISEx OperatorHub allowance is absent, spent or expired"
            )
        if (
            latest.expires_at != finalized.expires_at
            or latest.observed_at < finalized.observed_at
            or latest.remaining_usd > finalized.remaining_usd
        ):
            raise NativeVenueError(
                "RISEx OperatorHub allowance is not yet confirmed in finalized state"
            )
        return latest

    async def _at(self, scope, operator, tag, max_age):
        owner = _scope(scope, self._network)
        auth, pinned_operator, implementation, auth_hash, operator_hash = self._pin
        if evm_address(operator) != pinned_operator:
            raise NativeVenueError(
                "OperatorHub address does not match the pinned deployment"
            )
        chain, config, block = await asyncio.gather(
            self._rpc("eth_chainId", []),
            self._public.get("/v1/system/config"),
            self._rpc("eth_getBlockByNumber", [tag, False]),
        )
        cfg = _payload(config)
        addresses = cfg.get("addresses", cfg)
        if (
            _quantity(chain) != self._network.chain_id
            or evm_address(addresses["auth"]) != auth
            or evm_address(addresses["operator_hub"]) != pinned_operator
        ):
            raise NativeVenueError("OperatorHub deployment or network changed")
        timestamp = _quantity(block["timestamp"])
        ahead = timestamp - self._clock()
        if tag == "latest" and 0 < ahead <= 2:
            # Blocks use whole seconds and can arrive just before that time locally.
            await asyncio.sleep(ahead)
        # Query a hash, require canonical (EIP-1898); a height alone would
        # silently admit different values across a reorg or split RPC views.
        pin = {
            "blockHash": "0x" + _hex_bytes(block["hash"], 32).hex(),
            "requireCanonical": True,
        }
        if not int(self._clock()) - max_age <= timestamp <= int(self._clock()):
            raise NativeVenueError("RISEx allowance observation is stale")
        proxy_slot, auth_code, operator_code, allowance = await asyncio.gather(
            self._rpc("eth_getStorageAt", [auth, EIP1967, pin]),
            self._rpc("eth_getCode", [implementation, pin]),
            self._rpc("eth_getCode", [pinned_operator, pin]),
            self._rpc(
                "eth_call",
                [
                    {
                        "to": auth,
                        "data": "0x"
                        + ALLOWANCE_SELECTOR
                        + _address_word(owner)
                        + _address_word(pinned_operator),
                    },
                    pin,
                ],
            ),
        )
        if (
            _hex_bytes(proxy_slot, 32).hex() != _address_word(implementation)
            or sha256(_hex_bytes(auth_code)).hexdigest() != auth_hash
            or sha256(_hex_bytes(operator_code)).hexdigest() != operator_hash
        ):
            raise NativeVenueError("Pinned RISEx Authorization implementation changed")
        amount, expiration = decode_allowance(allowance)
        if not int(self._clock()) - max_age <= timestamp <= int(self._clock()):
            raise NativeVenueError(
                "RISEx allowance observation expired before verification"
            )
        return RiseOperatorBudget(
            self._network,
            owner,
            pinned_operator,
            amount,
            timestamp,
            expiration,
            pin["blockHash"],
        )

    async def verified(self, scope, operator, *, consent, domain, owner_signature):
        now = int(self._clock())
        owner = _scope(scope)
        if (
            not isinstance(consent, RiseOperatorConsent)
            or owner != consent.owner
            or not now < consent.expires_at <= now + consent.max_ttl
        ):
            raise NativeVenueError(
                "Explicit current consent from the testnet wallet owner is required"
            )
        consent.relay_payload(domain, owner_signature, now=now)
        finalized, latest = await asyncio.gather(
            self.read(scope, operator), self.read_latest(scope, operator)
        )
        if (
            finalized.expires_at != consent.expires_at
            or latest.expires_at != consent.expires_at
            or latest.observed_at < finalized.observed_at
            or not 0
            < latest.remaining_usd
            <= finalized.remaining_usd
            <= consent.usd
            <= consent.max_usd
        ):
            raise NativeVenueError(
                "Finalized allowance and fresh current state do not match the owner's limits"
            )
        return latest


@dataclass(frozen=True)
class RiseOperatorConsent:
    owner: str
    budget_wad: int
    expires_at: int
    anchor: int
    bitmap: int
    max_usd: Decimal = MAX_USD
    max_ttl: int = MAX_TTL

    @property
    def usd(self):
        return Decimal(self.budget_wad).scaleb(-18)

    def typed(self, domain):
        if (
            evm_address(
                domain.get("verifying_contract", domain.get("verifyingContract"))
            )
            != AUTH
            or domain.get("name") != "RISEx"  # pinned Testnet proxy eip712Domain()
            or domain.get("version") != "1"
            or not 0 < self.usd <= self.max_usd <= HUB_MAX_USD
            or not MIN_TTL <= self.max_ttl <= HUB_MAX_TTL
        ):
            raise NativeVenueError(
                "Unexpected pinned RISEx Authorization EIP-712 domain or budget"
            )
        return rise_prepare_tpsl(
            RISK_TESTNET,
            "PermitSingle",
            domain=domain,
            fields=(
                ("account", "address"),
                ("operator", "address"),
                ("budget", "uint96"),
                ("allowanceExpiry", "uint32"),
                ("nonceAnchor", "uint48"),
                ("nonceBitmap", "uint8"),
            ),
            msg={
                "account": evm_address(self.owner),
                "operator": OPERATOR,
                "budget": integer(self.budget_wad, 1, 2**96 - 1),
                "allowanceExpiry": integer(self.expires_at, 1, 2**32 - 1),
                "nonceAnchor": integer(self.anchor, 0, 2**48 - 1),
                "nonceBitmap": integer(self.bitmap, 0, 207),
            },
        )

    def relay_payload(self, domain, signature, *, now):
        # This builds the exact official relay input after wallet signature
        # checks; it does NOT submit it or return credentials.
        if not int(now) < self.expires_at <= int(now) + self.max_ttl:
            raise NativeVenueError("OperatorHub approval challenge is out of time")
        sig = _hex_bytes(signature, 65)
        typed = self.typed(domain)
        try:
            signer = evm_address(
                Account.recover_message(
                    encode_typed_data(full_message=typed), signature=sig
                )
            )
        except (TypeError, ValueError) as e:
            raise NativeVenueError("Invalid OperatorHub owner signature") from e
        if signer != self.owner:
            raise NativeVenueError(
                "The connected RISEx owner must sign; a delegate cannot approve"
            )
        return {
            "account": self.owner,
            "operator": OPERATOR,
            "budget": str(self.budget_wad),
            "allowance_expiry": self.expires_at,
            "nonce_anchor": str(self.anchor),
            "nonce_bitmap_index": self.bitmap,
            "signature": "0x" + sig.hex(),
        }


async def prepare_owner_consent(
    reader,
    scope,
    *,
    requested_usd,
    ttl_seconds,
    explicit,
    clock=time.time,
    max_usd=MAX_USD,
    max_ttl=MAX_TTL,
    binding_expiry=None,
    until_binding_expiry=False,
):
    """Preparation for a separate affirmative wallet confirmation (no POST)."""
    owner = _scope(scope)
    if explicit is not True:
        raise NativeVenueError(
            "OperatorHub spending consent must be separately requested"
        )
    usd = positive(requested_usd)
    if not 0 < max_usd <= HUB_MAX_USD or not MIN_TTL <= max_ttl <= HUB_MAX_TTL:
        raise NativeVenueError("Invalid RISEx Testnet allowance policy")
    budget = integer(usd.scaleb(18), 1, int(max_usd * WAD))
    if until_binding_expiry:
        if ttl_seconds is not None or binding_expiry is None:
            raise NativeVenueError(
                "Select exact remaining lifetime of a finite owner grant"
            )
    else:
        ttl = integer(ttl_seconds, MIN_TTL, max_ttl)
    current, nonce, domain = await asyncio.gather(
        reader.read_latest(scope),
        reader._public.get(f"/v1/nonce-state/{owner}"),
        reader._public.get("/v1/auth/eip712-domain"),
    )
    now = int(clock())
    if current.expires_at > now:
        raise NativeVenueError(
            "Existing OperatorHub allowance must expire or be revoked explicitly"
        )
    nonce = _payload(nonce)
    bitmap = integer(nonce["current_bitmap_index"], 0, 208)
    anchor = integer(nonce["nonce_anchor"], 0, 2**48 - 1)
    if bitmap == 208:
        anchor, bitmap = integer(anchor + 1, 0, 2**48 - 1), 0
    expiry = binding_expiry if until_binding_expiry else now + ttl
    integer(expiry - now, MIN_TTL, max_ttl)
    if binding_expiry is not None and expiry > binding_expiry:
        raise NativeVenueError(
            "Allowance duration exceeds the owner API grant; choose until key expiry"
        )
    intent = RiseOperatorConsent(
        owner, budget, integer(expiry, 1, 2**32 - 1), anchor, bitmap, max_usd, max_ttl
    )
    return intent, intent.typed(_payload(domain))


def owner_lockdown_transaction(scope):
    """Build the exact owner-sent revoke transaction without using a delegate."""
    owner = _scope(scope)
    return {
        "chainId": hex(RISK_TESTNET.chain_id),
        "from": owner,
        "to": AUTH,
        "data": "0x" + LOCKDOWN_SELECTOR + _address_word(OPERATOR),
        "value": "0x0",
    }
