from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Any, Protocol


@dataclass
class OrderResult:
    ok: bool
    dry_run: bool
    order_id: str | None
    token_id: str
    amount_usd: float
    price: float
    shares: float
    raw: dict[str, Any] | None = None
    error: str | None = None


class Trader(Protocol):
    def buy_market(self, token_id: str, amount_usd: float, *, price_hint: float) -> OrderResult: ...

    def collateral_balance(self) -> float | None: ...


class DryRunTrader:
    """Records would-be orders without contacting the CLOB."""

    def __init__(self) -> None:
        self.orders: list[OrderResult] = []

    def buy_market(self, token_id: str, amount_usd: float, *, price_hint: float) -> OrderResult:
        shares = amount_usd / price_hint if price_hint > 0 else 0.0
        result = OrderResult(
            ok=True,
            dry_run=True,
            order_id=f"dry-{len(self.orders)+1}",
            token_id=token_id,
            amount_usd=amount_usd,
            price=price_hint,
            shares=shares,
            raw={"status": "dry_run"},
        )
        self.orders.append(result)
        return result

    def collateral_balance(self) -> float | None:
        return None


class LiveClobTrader:
    """Thin wrapper around py_clob_client_v2 for market buys."""

    def __init__(self, client: Any) -> None:
        self._client = client

    @classmethod
    def from_env(cls) -> LiveClobTrader:
        try:
            from py_clob_client_v2 import ApiCreds, ClobClient
        except ImportError as exc:
            raise RuntimeError(
                "py_clob_client_v2 is required for live trading. "
                "pip install 'steamroller[trading]' or py-clob-client-v2"
            ) from exc

        pk = os.environ.get("POLYMARKET_PRIVATE_KEY") or os.environ.get("PK")
        if not pk:
            raise RuntimeError("Set POLYMARKET_PRIVATE_KEY (or PK) for live trading")

        host = os.environ.get("POLYMARKET_HOST", "https://clob.polymarket.com")
        chain_id = int(os.environ.get("POLYMARKET_CHAIN_ID", "137"))
        funder = os.environ.get("POLYMARKET_FUNDER") or os.environ.get("FUNDER")
        sig_raw = os.environ.get("POLYMARKET_SIGNATURE_TYPE")
        signature_type = int(sig_raw) if sig_raw is not None else None

        kwargs: dict[str, Any] = {
            "host": host,
            "chain_id": chain_id,
            "key": pk,
        }
        if funder:
            kwargs["funder"] = funder
        if signature_type is not None:
            kwargs["signature_type"] = signature_type

        api_key = os.environ.get("POLYMARKET_API_KEY") or os.environ.get("CLOB_API_KEY")
        api_secret = os.environ.get("POLYMARKET_API_SECRET") or os.environ.get("CLOB_SECRET")
        api_passphrase = (
            os.environ.get("POLYMARKET_API_PASSPHRASE")
            or os.environ.get("CLOB_PASS_PHRASE")
            or os.environ.get("CLOB_PASSPHRASE")
        )

        client = ClobClient(**kwargs)
        if api_key and api_secret and api_passphrase:
            client.set_api_creds(
                ApiCreds(api_key=api_key, api_secret=api_secret, api_passphrase=api_passphrase)
            )
        else:
            creds = client.create_or_derive_api_key()
            client.set_api_creds(creds)

        return cls(client)

    def collateral_balance(self) -> float | None:
        try:
            from py_clob_client_v2 import AssetType, BalanceAllowanceParams

            result = self._client.get_balance_allowance(
                BalanceAllowanceParams(asset_type=AssetType.COLLATERAL)
            )
            bal = result.get("balance") if isinstance(result, dict) else None
            if bal is None:
                return None
            return float(bal) / 1e6
        except Exception:
            return None

    def buy_market(self, token_id: str, amount_usd: float, *, price_hint: float) -> OrderResult:
        try:
            from py_clob_client_v2 import (
                MarketOrderArgs,
                OrderType,
                PartialCreateOrderOptions,
                Side,
            )
        except ImportError as exc:
            return OrderResult(
                ok=False,
                dry_run=False,
                order_id=None,
                token_id=token_id,
                amount_usd=amount_usd,
                price=price_hint,
                shares=0.0,
                error=str(exc),
            )

        tick = os.environ.get("POLYMARKET_TICK_SIZE", "0.01")
        try:
            resp = self._client.create_and_post_market_order(
                order_args=MarketOrderArgs(
                    token_id=token_id,
                    amount=float(amount_usd),
                    side=Side.BUY,
                    price=float(price_hint),
                    order_type=OrderType.FAK,
                ),
                options=PartialCreateOrderOptions(tick_size=tick),
            )
        except Exception as exc:
            return OrderResult(
                ok=False,
                dry_run=False,
                order_id=None,
                token_id=token_id,
                amount_usd=amount_usd,
                price=price_hint,
                shares=amount_usd / price_hint if price_hint else 0.0,
                error=str(exc),
            )

        raw = resp if isinstance(resp, dict) else {"response": str(resp)}
        order_id = None
        if isinstance(resp, dict):
            order_id = (
                resp.get("orderID")
                or resp.get("order_id")
                or resp.get("id")
                or (resp.get("order") or {}).get("id")
            )
        shares = amount_usd / price_hint if price_hint else 0.0
        return OrderResult(
            ok=True,
            dry_run=False,
            order_id=str(order_id) if order_id else None,
            token_id=token_id,
            amount_usd=amount_usd,
            price=price_hint,
            shares=shares,
            raw=raw,
        )


def make_trader(*, live: bool) -> Trader:
    if live:
        return LiveClobTrader.from_env()
    return DryRunTrader()


def dump_order(result: OrderResult) -> str:
    return json.dumps(
        {
            "ok": result.ok,
            "dry_run": result.dry_run,
            "order_id": result.order_id,
            "amount_usd": result.amount_usd,
            "price": result.price,
            "shares": result.shares,
            "error": result.error,
        }
    )
