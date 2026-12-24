"""Минимальный клиент Platega API (оплата по СБП / QR)."""

from __future__ import annotations

import asyncio
import hmac
import logging
from decimal import Decimal
from typing import Any
from urllib.parse import quote

import aiohttp

from .net import proxy_connector, proxy_errors

log = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://app.platega.io"
SBP_METHOD_CODE = 2


class PlategaError(Exception):
    def __init__(self, action: str, code: int | None, message: str) -> None:
        super().__init__(f"Platega {action}: {message}" + (f" ({code})" if code is not None else ""))
        self.action = action
        self.code = code
        self.message = message


def verify_headers(
    expected_merchant_id: str | None,
    expected_secret: str | None,
    given_merchant_id: str | None,
    given_secret: str | None,
) -> bool:
    """Проверка заголовков X-MerchantId и X-Secret вебхука Platega."""
    if not expected_merchant_id or not expected_secret or not given_merchant_id or not given_secret:
        return False
    m_ok = hmac.compare_digest(expected_merchant_id.encode("utf-8"), given_merchant_id.strip().encode("utf-8"))
    s_ok = hmac.compare_digest(expected_secret.encode("utf-8"), given_secret.strip().encode("utf-8"))
    return m_ok and s_ok


def extract_transaction_id(data: dict[str, Any]) -> str | None:
    raw = data.get("transactionId") or data.get("id")
    return str(raw) if raw not in (None, "") else None


def extract_pay_url(data: dict[str, Any]) -> str | None:
    raw = data.get("redirect") or data.get("url") or data.get("redirectUrl")
    return str(raw) if raw else None


class PlategaClient:
    def __init__(
        self,
        merchant_id: str,
        secret: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        proxy: str | None = None,
    ) -> None:
        self.merchant_id = merchant_id
        self.secret = secret
        self.proxy = proxy
        self.base_url = (base_url or DEFAULT_BASE_URL).rstrip("/")
        self._session: aiohttp.ClientSession | None = None

    def _headers(self) -> dict[str, str]:
        return {
            "X-MerchantId": self.merchant_id,
            "X-Secret": self.secret,
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                connector=proxy_connector(self.proxy) if self.proxy else None,
                timeout=aiohttp.ClientTimeout(total=20),
            )
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()

    async def _request(self, method: str, path: str, *, action: str, json_body: dict[str, Any] | None = None) -> dict[str, Any]:
        session = await self._get_session()
        try:
            async with session.request(
                method,
                f"{self.base_url}{path}",
                json=json_body,
                headers=self._headers(),
            ) as resp:
                try:
                    data = await resp.json(content_type=None)
                except ValueError:
                    raise PlategaError(action, resp.status, f"HTTP {resp.status}") from None
                if resp.status >= 400:
                    msg = (
                        data.get("message") or data.get("error") or data.get("detail") or f"HTTP {resp.status}"
                        if isinstance(data, dict)
                        else f"HTTP {resp.status}"
                    )
                    raise PlategaError(action, resp.status, str(msg))
        except (aiohttp.ClientError, asyncio.TimeoutError, *proxy_errors()) as exc:
            raise PlategaError(action, None, f"нет связи с Platega: {exc}") from exc
        if not isinstance(data, dict):
            raise PlategaError(action, None, "неожиданный формат ответа")
        return data

    async def create_transaction(
        self,
        amount: Decimal,
        *,
        currency: str = "RUB",
        payment_method: int = SBP_METHOD_CODE,
        description: str = "",
        payload: str | None = None,
        return_url: str | None = None,
        failed_url: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "paymentMethod": int(payment_method),
            "paymentDetails": {
                "amount": float(amount),
                "currency": currency.upper(),
            },
            "description": (description or "")[:255],
        }
        if return_url:
            body["return"] = return_url
        if failed_url:
            body["failedUrl"] = failed_url
        if payload:
            body["payload"] = payload
        return await self._request("POST", "/transaction/process", action="createTransaction", json_body=body)

    async def get_transaction(self, transaction_id: str) -> dict[str, Any]:
        safe_id = quote(str(transaction_id), safe="")
        return await self._request("GET", f"/transaction/{safe_id}", action="getTransaction")
