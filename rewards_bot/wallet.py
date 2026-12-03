"""Read-only checks of a Polymarket deposit wallet (SIGNATURE_TYPE=3) on Polygon.

Orders from a deposit wallet are signed by its owner key and checked by the wallet contract
itself (ERC-1271 `isValidSignature`). When Polymarket answers "invalid POLY_1271 signature",
these checks ask the wallet directly, before any order is sent, why it does not accept the
signature: not deployed yet, a different owner than PRIVATE_KEY, or a signature format the
wallet does not take. Nothing here sends a transaction; it only uses eth_call / eth_getCode.
"""
from __future__ import annotations

import os

import requests

RPCS = (
    "https://polygon-bor-rpc.publicnode.com",
    "https://polygon-rpc.com",
    "https://polygon.drpc.org",
    "https://1rpc.io/matic",
)
MAGIC = "1626ba7e"                 # isValidSignature(bytes32,bytes) selector = "valid" answer
OWNER = "0x8da5cb5b"               # owner()
DELEGATED = "0xef0100"             # EIP-7702 delegation code prefix

# Set by install_hooks(): the typed data of the last order signed, and whether deposit-wallet
# orders are signed as a plain owner signature instead of the library's wrapped format.
last_typed: dict | None = None
plain_signatures = False


def short(addr: str) -> str:
    return f"{addr[:6]}…{addr[-4:]}" if addr and len(addr) > 12 else (addr or "?")


def rpc(method: str, params: list):
    """One JSON-RPC call to Polygon, trying POLYGON_RPC from .env first, then public nodes."""
    urls = [u for u in (os.getenv("POLYGON_RPC", "").strip(),) if u] + list(RPCS)
    last = None
    for url in urls:
        try:
            r = requests.post(url, json={"jsonrpc": "2.0", "id": 1, "method": method,
                                         "params": params}, timeout=10)
            d = r.json()
            if "result" in d:
                return d["result"]
            last = d.get("error")
            if isinstance(last, dict) and "revert" in str(last.get("message", "")).lower():
                return None          # the contract answered with a revert: no need to ask others
        except (requests.RequestException, ValueError) as e:
            last = e
    raise RuntimeError(f"no Polygon RPC answered ({last})")


def call(to: str, data: str):
    return rpc("eth_call", [{"to": to, "data": data}, "latest"])


def digest(typed: dict) -> bytes:
    """The EIP-712 hash of an order: what the exchange asks the wallet to validate."""
    from eth_account.messages import encode_typed_data
    from eth_utils import keccak
    m = encode_typed_data(full_message=typed)
    return keccak(b"\x19" + m.version + m.header + m.body)


def plain_signature(typed: dict, private_key: str) -> str:
    """The owner's ordinary signature over the order hash (no ERC-7739 wrapping)."""
    from eth_account import Account
    sig = Account._sign_hash(digest(typed), private_key=private_key).signature.hex()
    return sig if sig.startswith("0x") else "0x" + sig


def is_valid(wallet: str, h: bytes, signature: str) -> bool:
    from eth_abi import encode
    sig = bytes.fromhex(signature[2:] if signature.startswith("0x") else signature)
    res = call(wallet, "0x" + MAGIC + encode(["bytes32", "bytes"], [h, sig]).hex())
    return bool(res) and res[2:10].lower() == MAGIC


def owner_of(wallet: str) -> str | None:
    try:
        res = call(wallet, OWNER)
    except RuntimeError:
        raise
    except Exception:
        return None
    if not res or len(res) < 66 or int(res, 16) == 0:
        return None
    return "0x" + res[-40:]


def install_hooks():
    """Remember the typed data of each order the library signs, and sign deposit-wallet orders
    plainly when `plain_signatures` is on. Safe to call more than once."""
    from py_clob_client_v2.order_utils import exchange_order_builder_v2 as eob
    cls = eob.ExchangeOrderBuilderV2
    if getattr(cls, "_rewards_bot_hooked", False):
        return
    original = cls.build_order_signature

    def build_order_signature(self, typed_data):
        global last_typed
        last_typed = typed_data
        if plain_signatures and typed_data["message"]["signatureType"] == 3:
            return plain_signature(typed_data, self.signer.private_key)
        return original(self, typed_data)

    cls.build_order_signature = build_order_signature
    cls._rewards_bot_hooked = True


def diagnose(wallet: str, key_address: str, typed: dict, signature: str, private_key: str) -> dict:
    """Ask the deposit wallet whether it accepts this order's signature.

    Returns {"verdict": ..., "why": ...} with verdict
      "ok"      the wallet accepts the signature as sent,
      "plain"   it rejects the wrapped signature but accepts the owner's plain one,
      "bad"     it accepts neither (why says what is wrong),
      "unknown" Polygon could not be asked (no RPC reachable)."""
    try:
        code = rpc("eth_getCode", [wallet, "latest"]) or "0x"
        if code in ("0x", "0x0"):
            return {"verdict": "bad", "why": "not_deployed"}
        if code.lower().startswith(DELEGATED):
            return {"verdict": "bad", "why": "eip7702"}
        h = digest(typed)
        if is_valid(wallet, h, signature):
            return {"verdict": "ok", "why": ""}
        if is_valid(wallet, h, plain_signature(typed, private_key)):
            return {"verdict": "plain", "why": ""}
        owner = owner_of(wallet)
        if owner and owner.lower() != key_address.lower():
            return {"verdict": "bad", "why": "wrong_owner", "owner": owner}
        return {"verdict": "bad", "why": "rejected", "owner": owner}
    except RuntimeError as e:
        return {"verdict": "unknown", "why": str(e)[:200]}


def explain(res: dict, wallet: str, key_address: str) -> str:
    """A sentence for the panel about a "bad" diagnosis."""
    w, k = short(wallet), short(key_address)
    why = res.get("why")
    if why == "not_deployed":
        return (f"Your Polymarket account wallet {w} is not set up on Polygon yet, so it cannot "
                "sign orders. Open polymarket.com with this account, click Enable trading if it "
                "asks, and place one small trade by hand. Then start the bot again.")
    if why == "eip7702":
        return (f"Your account wallet {w} is a kind of wallet (EIP-7702) that Polymarket's trading "
                "library cannot sign orders for yet. The bot cannot trade with this account.")
    if why == "wrong_owner":
        return (f"PRIVATE_KEY in .env is the key of {k}, but your Polymarket account wallet {w} "
                f"belongs to {short(res.get('owner', ''))}. Put the private key of {short(res.get('owner', ''))} "
                "in .env: in Phantom, export the Ethereum/Polygon key of the account you sign in "
                "to polymarket.com with (not the Solana key).")
    return (f"Your account wallet {w} does not accept order signatures from the key in .env ({k}). "
            "Check that PRIVATE_KEY is the key of the wallet you sign in to polymarket.com with, "
            "and that FUNDER_ADDRESS is the address in your Polymarket profile menu.")
