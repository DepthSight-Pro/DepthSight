"""Narrow owner-consent protocol, separate from the worker's signed order transport."""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
from functools import lru_cache
import json
import os
from pathlib import Path
import re
import subprocess
import time
from types import SimpleNamespace

import aiohttp
from eth_account import Account
from eth_account.messages import encode_typed_data

from .accounts import NativeAccounts, _payload
from .decibel_deployments import decibel_package
from .decibel_onchain import read_scoped_grant, read_testnet_grant
from .catalog import Network, NativeVenueError, aptos_address, integer
from .onboarding import (
    SignerChallenge,
    decibel_trading_delegate,
    rise_signed_registration,
    rise_signer_challenge,
    rise_wallet_fee_consent,
)
from .public import NativePublicMarket, decibel_api_token
from .signing import evm_address, minimum_native_fee_units


# A manual RISEx testnet key is governed by the venue's live delegation status.
# Positive fees additionally require a verified current owner fee cap.
RISEX_STATUS_ONLY = 0


def risex_status_only(venue, network, expires_at, fee_units, builder):
    return (
        venue == "risex"
        and network == "testnet"
        and expires_at == RISEX_STATUS_ONLY
        and (
            (fee_units == 0 and builder is None)
            or (fee_units > 0 and builder is not None)
        )
    )


@dataclass(frozen=True)
class BuilderPolicy:
    recipient: str
    max_units: int
    builder_id: int = 0
    slug: str = ""
    owner: str | None = None

    def __post_init__(self):
        integer(self.max_units, 0, 65535)


def configured_builder(network: Network, env=os.environ) -> BuilderPolicy | None:
    prefix = f"DEPTH_{network.venue.upper()}_{network.name.upper()}_BUILDER_"
    recipient = env.get(prefix + "RECIPIENT")
    if not recipient:
        return None
    cap = integer(
        env.get(prefix + "MAX_UNITS", "0"),
        0,
        1000 if network.venue == "decibel" else 65535,
    )
    if network.venue == "decibel":
        owner = env.get(prefix + "OWNER")
        return BuilderPolicy(
            aptos_address(recipient), cap, owner=aptos_address(owner) if owner else None
        )
    slug = env.get(prefix + "SLUG", "")
    if not re.fullmatch(r"[a-z0-9_-]{3,32}", slug):
        raise NativeVenueError("Configured RISEx builder slug invalid")
    return BuilderPolicy(
        evm_address(recipient), cap, integer(env.get(prefix + "ID"), 1, 65535), slug
    )


def checked_builder_selection(network, policy, units):
    minimum = minimum_native_fee_units(network)
    if minimum:
        if not policy or policy.max_units < minimum:
            raise NativeVenueError(
                "Mainnet builder fee is not configured; contact the administrator"
            )
        if type(units) is not int or units < minimum:
            raise NativeVenueError(
                "Mainnet builder fee must be at least 0.01%; approve the selected fee"
            )
    return integer(units, 0, policy.max_units if policy else 0)


def checked_builder_binding(network, policy, binding):
    units = checked_builder_selection(network, policy, binding["fee_units"])
    if units and (not policy or binding["builder"] != policy.recipient):
        raise NativeVenueError(
            "Native wallet fee recipient differs from current configuration; reconnect the wallet"
        )
    return units


def scope(network, owner, account):
    if network.venue == "risex":
        wallet = evm_address(owner)
        if account and evm_address(account) != wallet:
            raise NativeVenueError("RISEx account must be the connected wallet")
        return wallet, wallet
    wallet, subaccount = aptos_address(owner), aptos_address(account)
    if wallet == subaccount:
        raise NativeVenueError(
            "Select a Decibel trading subaccount, not the wallet itself"
        )
    return wallet, subaccount


def generate_delegate(network):
    if network.venue == "risex":
        key = Account.create()
        return evm_address(key.address), "0x" + bytes(key.key).hex()
    sdk_python = os.getenv("DEPTH_NATIVE_WALLET_SDK_PYTHON")
    if sdk_python:
        data = _run_wallet_sdk(sdk_python, "delegate", network.name)
        return aptos_address(data["address"]), data["private_key"]
    from aptos_sdk.account import Account as AptosAccount

    key = AptosAccount.generate()
    # Persist only the dedicated delegate, never owner material.
    return aptos_address(str(key.address())), str(key.private_key)


def normalize_hash(value):
    if not isinstance(value, str) or not re.fullmatch(r"0x[0-9a-fA-F]{64}", value):
        raise NativeVenueError("Invalid transaction hash")
    return value.lower()


def normalize_evm_sig(value):
    if not isinstance(value, str) or not re.fullmatch(r"0x[0-9a-fA-F]{130}", value):
        raise NativeVenueError("Expected a 65-byte owner signature")
    return value.lower()


def _run_wallet_sdk(python, operation, network, *, secret=None):
    try:
        input_options = {} if secret is None else {"input": secret.encode("ascii")}
        completed = subprocess.run(
            [
                python,
                "-I",
                str(Path(__file__).with_name("wallet_sdk.py")),
                operation,
                network,
            ],
            env={},
            capture_output=True,
            check=True,
            timeout=8,
            **input_options,
        )
        return json.loads(completed.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        raise NativeVenueError("Decibel wallet SDK is unavailable") from None


@lru_cache(maxsize=2)
def _decibel_config(network):
    sdk_python = os.getenv("DEPTH_NATIVE_WALLET_SDK_PYTHON")
    if sdk_python:
        data = _run_wallet_sdk(sdk_python, "config", network.name)
        config = SimpleNamespace(**data)
    else:
        from decibel import MAINNET_CONFIG, TESTNET_CONFIG

        config = TESTNET_CONFIG if network.name == "testnet" else MAINNET_CONFIG
    if config.chain_id != network.chain_id:
        raise NativeVenueError("Decibel SDK network mismatch")
    return config


def _move_function(value):
    raw = value.split("::")
    if len(raw) != 3:
        raise NativeVenueError("Unexpected Move function")
    return (aptos_address(raw[0]), raw[1], raw[2])


def _move_object_address(value):
    """Decode the ABI's Object<Subaccount> REST value, not arbitrary addresses."""
    if isinstance(value, dict):
        if set(value) != {"inner"}:
            raise NativeVenueError("Malformed Decibel trading subaccount object")
        value = value["inner"]
    return aptos_address(value)


def _move_option(value):
    if isinstance(value, dict):
        value = value.get("vec")
    if not isinstance(value, list) or len(value) != 1:
        raise NativeVenueError("Cannot prove a time-bounded Aptos delegation")
    return integer(value[0], 1, 2**64 - 1)


class OwnerProtocol:
    def __init__(self, network, session, *, policy, public=None, aptos_rpc=None):
        self.network, self.policy = network, policy
        self.public = public or NativePublicMarket(
            network.venue, sandbox=network.name == "testnet", session=session
        )
        self._session = session
        self._mock_rpc = aptos_rpc
        self._builder_identity_cache = None

    async def _aptos(self, method, path, data=None):
        if self._mock_rpc:
            return await self._mock_rpc(method, path, data)
        uri = _decibel_config(self.network).fullnode_url.rstrip("/") + path
        token = (
            decibel_api_token(self.network) if self.network.name == "mainnet" else None
        )
        async with self._session.request(
            method,
            uri,
            json=data,
            **({"headers": {"Authorization": "Bearer " + token}} if token else {}),
            timeout=aiohttp.ClientTimeout(total=10),
            allow_redirects=False,
        ) as resp:
            if not 200 <= resp.status < 300:
                raise NativeVenueError("Aptos confirmation not available yet")
            return await resp.json()

    async def _rise_context(self, owner):
        left, mid, right = await asyncio.gather(
            self.public.get("/v1/auth/eip712-domain"),
            self.public.get("/v1/system/config"),
            self.public.get(f"/v1/nonce-state/{owner}"),
        )
        domain, config, nonce = map(_payload, (left, mid, right))
        cfg = config.get("addresses", config)
        if evm_address(cfg["auth"]) != evm_address(
            domain.get("verifying_contract", domain.get("verifyingContract"))
        ):
            raise NativeVenueError(
                "RISEx domain does not match the venue configuration"
            )
        index = integer(nonce["current_bitmap_index"], 0, 208)
        anchor = integer(nonce["nonce_anchor"], 0, 2**48 - 1)
        if index == 208:
            anchor, index = integer(anchor + 1, 0, 2**48 - 1), 0
        return domain, evm_address(cfg["router"]), anchor, index

    async def delegation(self, record, now):
        if self.network.venue == "decibel":
            await NativeAccounts(
                self.public, account=record["account"], owner_wallet=record["owner"]
            ).verify_binding()
            package = decibel_package(self.network)
            prepared = decibel_trading_delegate(
                self.network,
                package=package,
                owner=record["owner"],
                subaccount=record["account"],
                delegate=record["delegate"],
                expires_at=record["expires_at"],
                now=now,
            )
            return {"kind": "aptos", "value": prepared["payload"]}
        domain, _, anchor, bit = await self._rise_context(record["owner"])
        intent = SignerChallenge(
            self.network,
            record["owner"],
            record["delegate"],
            record["expires_at"],
            anchor,
            bit,
            f"DepthSight perpetual trading: {record['id']}",
        )
        owner, _ = rise_signer_challenge(intent, domain=domain, now=now)
        return {
            "kind": "evm",
            "value": owner,
            "domain": domain,
            "anchor": anchor,
            "bit": bit,
            "label": intent.message,
        }

    async def fee(self, record, now):
        units, policy = record["fee_units"], self.policy
        if (
            not policy
            or units > policy.max_units
            or record["builder"] != policy.recipient
        ):
            raise NativeVenueError("Builder configuration has changed")
        if self.network.venue == "decibel":
            method = (
                "approve_max_builder_fee_for_subaccount"
                if units
                else "revoke_max_builder_fee_for_subaccount"
            )
            args = [record["account"], policy.recipient]
            if units:
                args.append(str(units))
            return {
                "kind": "aptos",
                "value": {
                    "function": f"{aptos_address(decibel_package(self.network))}::dex_accounts_entry::{method}",
                    "type_arguments": [],
                    "arguments": args,
                },
            }
        await self._rise_builder(record["owner"])
        domain, router, anchor, bit = await self._rise_context(record["owner"])
        return {
            "kind": "evm",
            "value": rise_wallet_fee_consent(
                self.network,
                domain=domain,
                router=router,
                owner=record["owner"],
                builder_id=policy.builder_id,
                max_units=units,
                nonce_anchor=anchor,
                nonce_bit=bit,
                expires_at=record["challenge_expiry"],
                now=now,
            ),
        }

    async def _rise_builder(self, owner):
        policy = self.policy
        info = _payload(
            await self.public.get(f"/v1/builders/{policy.slug}", {"account": owner})
        )
        b = info["builder"]
        if (
            b["is_active"] is not True
            or integer(b["builder_id"], 1, 65535) != policy.builder_id
            or evm_address(b["fee_recipient"]) != policy.recipient
        ):
            raise NativeVenueError("RISEx builder identity not verified")
        return info

    def signed_rise_payload(self, record, action, signature, *, now, decrypt):
        env = record["envelope"]
        signature = normalize_evm_sig(signature)
        if action == "delegate":
            intent = SignerChallenge(
                self.network,
                record["owner"],
                record["delegate"],
                record["expires_at"],
                env["anchor"],
                env["bit"],
                env["label"],
            )
            _, typed = rise_signer_challenge(intent, domain=env["domain"], now=now)
            key = Account.from_key(decrypt(record["sealed_key"]))
            signed = key.sign_message(encode_typed_data(full_message=typed))
            return "/v1/auth/register-signer", rise_signed_registration(
                intent,
                domain=env["domain"],
                now=now,
                owner_signature=signature,
                delegate_signature="0x" + bytes(signed.signature).hex(),
            )
        policy = self.policy
        if (
            not policy
            or record["builder"] != policy.recipient
            or record["fee_units"] > policy.max_units
        ):
            raise NativeVenueError("Builder changed after approval request")
        typed = env["value"]
        try:
            recovered = evm_address(
                Account.recover_message(
                    encode_typed_data(full_message=typed), signature=signature
                )
            )
        except (TypeError, ValueError) as exc:
            raise NativeVenueError("Invalid RISEx owner signature") from exc
        if recovered != record["owner"]:
            raise NativeVenueError("Fee approval signed by a different wallet")
        signed = typed["message"]
        return "/v1/orders/builder-fee/approve", {
            "builder_id": policy.builder_id,
            "max_fee_bps": record["fee_units"],
            "permit": {
                "account": record["owner"],
                "signer": record["owner"],
                "nonce_anchor": str(signed["nonceAnchor"]),
                "nonce_bitmap_index": signed["nonceBitmap"],
                "deadline": signed["deadline"],
                "signature": base64.b64encode(bytes.fromhex(signature[2:])).decode(),
            },
        }

    async def send_rise(self, path, body):
        if self.network.venue != "risex" or path not in {
            "/v1/auth/register-signer",
            "/v1/orders/builder-fee/approve",
        }:
            raise NativeVenueError("Unexpected owner wallet relay")
        async with self._session.post(
            self.network.rest_url + path,
            json=body,
            allow_redirects=False,
            timeout=aiohttp.ClientTimeout(total=12),
        ) as resp:
            if not 200 <= resp.status < 300:
                raise NativeVenueError(
                    "Venue did not confirm the approval; check wallet status"
                )
            # API request acceptance is NOT proof of authority. Caller re-reads proof.
            await resp.read()

    async def verify_delegation(self, record, now):
        if self.network.venue == "risex":
            row = _payload(
                await self.public.get(
                    "/v1/auth/session-key-status",
                    {"account": record["owner"], "signer": record["delegate"]},
                )
            )
            if integer(row["status"], 0, 3) != 1:
                raise NativeVenueError("RISEx delegation is not confirmed")
            return
        if self.network.name == "testnet":
            await read_testnet_grant(
                self._aptos,
                self.network,
                account=record["account"],
                owner=record["owner"],
                delegate=record["delegate"],
                expected_expiry=record["expires_at"],
                now=now,
            )
            return
        expiry = await self._mainnet_decibel_grant(
            record["account"], record["owner"], record["delegate"], now
        )
        if expiry != record["expires_at"]:
            raise NativeVenueError("Decibel Mainnet delegation expiry changed")

    async def _mainnet_decibel_grant(self, account, owner, delegate, now):
        if self.network.name != "mainnet" or self.network.venue != "decibel":
            raise NativeVenueError("Wrong Decibel Mainnet grant network")
        if len({account, owner, delegate}) != 3:
            raise NativeVenueError("Only a delegated Decibel API wallet can be used")
        await NativeAccounts(
            self.public, account=account, owner_wallet=owner
        ).verify_binding()
        return await read_scoped_grant(
            self._aptos,
            self.network,
            account=account,
            owner=owner,
            delegate=delegate,
            now=now,
        )

    async def verify_imported_mainnet_delegate(self, account, secret, now):
        """Verify a venue-issued trade delegate, never accept the owner secret."""
        if self.network.name != "mainnet":
            raise NativeVenueError("Unexpected Mainnet import network")
        if self.network.venue == "risex":
            owner = account = evm_address(account)
            if not re.fullmatch(r"0x[0-9a-fA-F]{64}", secret):
                raise NativeVenueError("Expected a RISEx API wallet private key")
            try:
                delegate = evm_address(Account.from_key(secret).address)
            except ValueError:
                raise NativeVenueError("Invalid RISEx API wallet private key") from None
            if owner == delegate:
                raise NativeVenueError(
                    "The owner key cannot be imported as a trading key"
                )
            await self.verify_delegation({"owner": owner, "delegate": delegate}, now)
            # Venue status proves active/revoked, not a TTL. Bound local authorization.
            return owner, account, delegate, now + 86_000

        account = aptos_address(account)
        if not re.fullmatch(r"(?:ed25519-priv-)?0x[0-9a-fA-F]{64}", secret):
            raise NativeVenueError("Expected a Decibel Ed25519 API wallet private key")
        sdk_python = os.getenv("DEPTH_NATIVE_WALLET_SDK_PYTHON")
        if sdk_python:
            result = await asyncio.to_thread(
                _run_wallet_sdk,
                sdk_python,
                "delegate-address",
                "mainnet",
                secret=secret,
            )
            delegate = aptos_address(result["address"])
        else:
            from aptos_sdk.account import Account as AptosAccount

            try:
                delegate = aptos_address(str(AptosAccount.load_key(secret).address()))
            except (TypeError, ValueError):
                raise NativeVenueError(
                    "Invalid Decibel API wallet private key"
                ) from None
        await self._assert_aptos_chain()
        resource = await self._aptos(
            "GET", f"/accounts/{account}/resource/0x1::object::ObjectCore"
        )
        owner = aptos_address(resource["data"]["owner"])
        expiry = await self._mainnet_decibel_grant(account, owner, delegate, now)
        return owner, account, delegate, expiry

    async def verify_imported_delegate(self, account, secret, now):
        if self.network.name != "testnet":
            raise NativeVenueError("Trading key import is limited to testnet")
        if self.network.venue == "risex":
            owner = account = evm_address(account)
            if not re.fullmatch(r"0x[0-9a-fA-F]{64}", secret):
                raise NativeVenueError("Expected a RISEx API wallet private key")
            try:
                delegate = evm_address(Account.from_key(secret).address)
            except ValueError:
                raise NativeVenueError("Invalid RISEx API wallet private key") from None
            if delegate == owner:
                raise NativeVenueError(
                    "The owner key cannot be imported as a trading key"
                )
            await self.verify_delegation({"owner": owner, "delegate": delegate}, now)
            return owner, account, delegate, RISEX_STATUS_ONLY

        account = aptos_address(account)
        if not re.fullmatch(r"(?:ed25519-priv-)?0x[0-9a-fA-F]{64}", secret):
            raise NativeVenueError("Expected a Decibel Ed25519 API wallet private key")
        sdk_python = os.getenv("DEPTH_NATIVE_WALLET_SDK_PYTHON")
        if sdk_python:
            result = await asyncio.to_thread(
                _run_wallet_sdk,
                sdk_python,
                "delegate-address",
                "testnet",
                secret=secret,
            )
            delegate = aptos_address(result["address"])
        else:
            from aptos_sdk.account import Account as AptosAccount

            delegate = aptos_address(str(AptosAccount.load_key(secret).address()))
        await self._assert_aptos_chain()
        resource = await self._aptos(
            "GET", f"/accounts/{account}/resource/0x1::object::ObjectCore"
        )
        owner = aptos_address(resource["data"]["owner"])
        expiry = await read_testnet_grant(
            self._aptos,
            self.network,
            account=account,
            owner=owner,
            delegate=delegate,
            now=now,
        )
        return owner, account, delegate, expiry

    async def delegate_apt_balance(self, delegate):
        """Read native APT gas funds at one fresh ledger version, never sign."""
        if self.network.venue != "decibel":
            raise NativeVenueError("APT gas balance is only available for Decibel")
        delegate = aptos_address(delegate)
        ledger = await self._aptos("GET", "")
        if integer(ledger["chain_id"], 0, 255) != self.network.chain_id:
            raise NativeVenueError("Aptos RPC chain mismatch")
        version = integer(ledger["ledger_version"], 1, 2**64 - 1)
        stamp = integer(ledger["ledger_timestamp"], 1, 2**64 - 1) / 1_000_000
        if not -5 <= time.time() - stamp <= 30:
            raise NativeVenueError("Aptos balance ledger is not current")
        result = await self._aptos(
            "POST",
            f"/view?ledger_version={version}",
            {
                "function": "0x1::coin::balance",
                "type_arguments": ["0x1::aptos_coin::AptosCoin"],
                "arguments": [delegate],
            },
        )
        if (
            not isinstance(result, list)
            or len(result) != 1
            or not isinstance(result[0], str)
            or not re.fullmatch(r"[0-9]{1,20}", result[0])
            or not -5 <= time.time() - stamp <= 30
        ):
            raise NativeVenueError("Aptos gas balance is unverified")
        return integer(result[0], 0, 2**64 - 1)

    async def delegate_gas_baseline(self):
        """Informational reserve floor for a basic lifecycle, not a strategy guarantee."""
        from .decibel_gas import (
            DECIBEL_BASE_FUTURE_OPERATIONS,
            gas_price_from_estimate,
            reserve_octas,
        )

        if self.network.venue != "decibel":
            raise NativeVenueError("APT gas estimate is only available for Decibel")
        await self._assert_aptos_chain()
        price = gas_price_from_estimate(await self._aptos("GET", "/estimate_gas_price"))
        operations = DECIBEL_BASE_FUTURE_OPERATIONS + 1
        return price, operations, reserve_octas(price, operations)

    async def _assert_aptos_chain(self):
        ledger = await self._aptos("GET", "")
        if integer(ledger["chain_id"], 0, 255) != self.network.chain_id:
            raise NativeVenueError("Aptos RPC chain mismatch")

    async def confirm_aptos_tx(
        self, record, action, tx_hash, now, *, require_original_window=False
    ):
        await self._assert_aptos_chain()
        tx_hash = normalize_hash(tx_hash)
        tx = await self._aptos("GET", "/transactions/by_hash/" + tx_hash)
        if (
            tx.get("type") != "user_transaction"
            or tx.get("success") is not True
            or normalize_hash(tx["hash"]) != tx_hash
            or aptos_address(tx["sender"]) != record["owner"]
        ):
            raise NativeVenueError(
                "Expected a finalized transaction from the connected Aptos wallet"
            )
        timestamp = integer(tx["timestamp"], 1, 2**64 - 1) // 1_000_000
        latest = (
            min(now + 10, record["challenge_expiry"])
            if require_original_window
            else now + 10
        )
        if not record["challenge_started"] <= timestamp <= latest:
            raise NativeVenueError(
                "Approval transaction does not belong to this fresh wallet action"
            )
        expect, p = record["envelope"]["value"], tx["payload"]
        if (
            p.get("type") != "entry_function_payload"
            or p.get("type_arguments") != []
            or _move_function(p["function"]) != _move_function(expect["function"])
        ):
            raise NativeVenueError("Wrong Decibel authorization entry point")
        args, e = p["arguments"], expect["arguments"]
        conv = _move_option if action == "delegate" else lambda v: integer(v, 0, 1000)
        expected_len = 2 if action == "fee" and record["fee_units"] == 0 else 3
        # Builder approve/revoke ABI takes Object<Subaccount>, whose
        # finalized Aptos REST representation may be the Move struct
        # {"inner": address}. The challenge uses the SDK's address string.
        # Only decode this ABI argument as an object; owner/builder/delegate
        # addresses remain strict and every signed value must still match.
        first_address = _move_object_address if action == "fee" else aptos_address
        if (
            not isinstance(args, list)
            or not isinstance(e, list)
            or len(args) != expected_len
            or len(e) != expected_len
            or first_address(args[0]) != aptos_address(e[0])
            or aptos_address(args[1]) != aptos_address(e[1])
            or (expected_len == 3 and conv(args[2]) != conv(e[2]))
        ):
            raise NativeVenueError("Decibel transaction consent arguments differ")

    async def discover_fee_scope(self, owner=None, account=None):
        """Identify a real trading account; never accept an arbitrary owner claim."""
        if self.network.venue == "risex":
            return scope(self.network, owner or account, account)
        account = aptos_address(account or "")
        await self._assert_aptos_chain()
        resource = await self._aptos(
            "GET", f"/accounts/{account}/resource/0x1::object::ObjectCore"
        )
        actual_owner = aptos_address(resource["data"]["owner"])
        if owner is not None and aptos_address(owner) != actual_owner:
            raise NativeVenueError("Decibel account is owned by another wallet")
        owner, account = scope(self.network, actual_owner, account)
        await NativeAccounts(
            self.public,
            account=account,
            owner_wallet=owner,
        ).verify_binding()
        return owner, account

    async def verify_builder_identity(self):
        """Verify only the server-configured recipient on the requested network."""
        policy = self.policy
        if policy is None:
            raise NativeVenueError("Builder is not configured")
        if self.network.venue == "risex":
            await self._rise_builder(policy.recipient)
            return policy.recipient, policy.recipient
        now = time.monotonic()
        cache = self._builder_identity_cache
        if cache and cache[0] == policy and now < cache[1]:
            return cache[2]
        verified = await self.discover_fee_scope(
            owner=policy.owner, account=policy.recipient
        )
        self._builder_identity_cache = (policy, time.monotonic() + 5.0, verified)
        return verified

    async def approved_fee_cap(self, owner, account):
        """Return the venue's approval state and cap in exact native units."""
        policy = self.policy
        if not policy:
            raise NativeVenueError("Builder is not configured")
        owner, account = scope(self.network, owner, account)
        if self.network.venue == "risex":
            info = await self._rise_builder(owner)
            approved = info.get("has_approval") is True
            allowed = integer(info["user_max_fee_bps"], 0, 65535) if approved else 0
        else:
            await self._assert_aptos_chain()
            prefix = aptos_address(decibel_package(self.network))
            result = await self._aptos(
                "POST",
                "/view",
                {
                    "function": f"{prefix}::builder_code_registry::get_approved_max_fee",
                    "type_arguments": [],
                    "arguments": [account, policy.recipient],
                },
            )
            if (
                not isinstance(result, list)
                or len(result) != 1
                or not isinstance(result[0], dict)
            ):
                raise NativeVenueError("Cannot verify Decibel builder fee limit")
            vec = result[0].get("vec")
            if not isinstance(vec, list) or len(vec) > 1:
                raise NativeVenueError("Malformed Decibel fee approval")
            approved, allowed = bool(vec), integer(vec[0], 0, 1000) if vec else 0
            if approved and allowed:
                await self.verify_builder_identity()
        return approved, allowed

    async def verify_fee(self, record, *, exact=False):
        # Runtime and imported delegate selection may be lower than the
        # on-chain owner maximum. A fresh signed selection is checked exactly
        # by the onboarding state machine after its signed arguments are proved.
        policy = self.policy
        units = integer(record["fee_units"], 0, policy.max_units if policy else 0)
        if not policy or record["builder"] != policy.recipient:
            raise NativeVenueError(
                "Builder policy differs from the signed wallet selection"
            )
        approved, allowed = await self.approved_fee_cap(
            record["owner"], record["account"]
        )
        if exact and allowed != units:
            raise NativeVenueError(
                "On-chain fee cap does not equal the signed selection"
            )
        if (units and not approved) or allowed < units:
            raise NativeVenueError(
                "On-chain fee cap does not cover the selected builder fee"
            )
        return allowed
