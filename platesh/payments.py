"""Ядро: создание счетов Stars/CryptoBot/Platega (СБП), приём оплат, выдача покупок, возвраты."""

from __future__ import annotations

import json
import logging
import secrets
import time
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any, Callable

from aiogram.exceptions import TelegramAPIError
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, LabeledPrice, User

from .access import AccessService
from .config import CRYPTO, FIAT_CURRENCIES, SBP, STARS, Config, Product
from .cryptopay import CryptoPayClient, CryptoPayError, invoice_url, verify_signature
from .db import Database
from .delivery import deliver
from .models import EXPIRED, FAILED, PAID, PENDING, REFUNDED, Invoice, parse_payload
from .notifier import Notifier
from .platega import PlategaClient, PlategaError, extract_pay_url, extract_transaction_id, verify_headers
from .texts import asset_name, format_amount

if TYPE_CHECKING:
    from .bots.registry import BotRegistry, BotRuntime

log = logging.getLogger(__name__)

STARS_CURRENCY = "XTR"
STARS_REUSE_WINDOW = 3600
# Не переиспользуем крипто/СБП-счёт, если до его истечения осталось меньше запаса.
CRYPTO_REUSE_MARGIN = 300
SBP_REUSE_MARGIN = 60
KNOWN_USERS_LIMIT = 100_000


class PaymentError(Exception):
    """Ошибка, текст которой можно показать покупателю или клиенту API."""


def new_invoice_id() -> str:
    return secrets.token_hex(6)


def _inline_btn(text: str, *, style: str | None = None, **kwargs: Any) -> InlineKeyboardButton:
    fields = getattr(InlineKeyboardButton, "model_fields", {})
    extra = {"style": style} if style and "style" in fields else {}
    return InlineKeyboardButton(text=text, **kwargs, **extra)


class PaymentService:
    def __init__(
        self,
        cfg: Config,
        db: Database,
        registry: BotRegistry,
        notifier: Notifier,
        *,
        crypto_factory: Callable[..., CryptoPayClient] = CryptoPayClient,
        platega_factory: Callable[..., PlategaClient] = PlategaClient,
    ) -> None:
        self.cfg = cfg
        self.db = db
        self.registry = registry
        self.notifier = notifier
        self.access = AccessService(db, registry, notifier)
        self.proxy = cfg.proxy_url
        self._crypto_factory = crypto_factory
        self._platega_factory = platega_factory
        self._crypto: dict[tuple[str, bool], CryptoPayClient] = {}
        self._platega: dict[tuple[str, str, str], PlategaClient] = {}
        self._known_users: dict[tuple[str, int], tuple[str | None, str | None]] = {}

    # ------------------------------------------------------------------ crypto / platega clients

    def crypto(self, rt: BotRuntime) -> CryptoPayClient:
        c = rt.cfg.crypto
        if not c.token:
            raise PaymentError(rt.cfg.text("method_unavailable"))
        key = (c.token, c.testnet)
        if key not in self._crypto:
            self._crypto[key] = self._crypto_factory(c.token, testnet=c.testnet, proxy=self.proxy)
        return self._crypto[key]

    def crypto_clients(self) -> list[CryptoPayClient]:
        for rt in self.registry.all():
            if rt.cfg.crypto.enabled:
                self.crypto(rt)
        return list(self._crypto.values())

    def platega(self, rt: BotRuntime) -> PlategaClient:
        p = rt.cfg.platega
        if not p.enabled:
            raise PaymentError(rt.cfg.text("method_unavailable"))
        key = (p.merchant_id, p.secret, p.base_url.rstrip("/"))
        if key not in self._platega:
            self._platega[key] = self._platega_factory(
                p.merchant_id, p.secret, base_url=p.base_url, proxy=self.proxy
            )
        return self._platega[key]

    def platega_clients(self) -> list[PlategaClient]:
        for rt in self.registry.all():
            if rt.cfg.platega.enabled:
                self.platega(rt)
        return list(self._platega.values())

    async def close(self) -> None:
        for client in self._crypto.values():
            await client.close()
        for client in self._platega.values():
            await client.close()

    # ------------------------------------------------------------------ users

    async def remember_user(self, rt: BotRuntime, user: User | None) -> None:
        if user is None or user.is_bot:
            return
        key, value = (rt.name, user.id), (user.username, user.first_name)
        if self._known_users.get(key) == value:
            return
        await self.db.upsert_user(rt.name, user.id, user.username, user.first_name)
        if len(self._known_users) >= KNOWN_USERS_LIMIT:
            self._known_users.clear()
        self._known_users[key] = value

    # ------------------------------------------------------------------ invoices

    async def create_invoice(
        self,
        rt: BotRuntime,
        *,
        method: str,
        user_id: int | None = None,
        product: Product | None = None,
        amount: Decimal | int | str | None = None,
        currency: str | None = None,
        title: str | None = None,
        description: str | None = None,
        payload: str | None = None,
        stars_link: bool = True,
        reuse: bool = False,
        asset: str | None = None,
    ) -> Invoice:
        """Создаёт счёт. Для товара цена берётся из конфига, иначе нужны amount и title.

        asset — монета, которую выбрал покупатель (цена в фиате, например 5 USD, CryptoBot пересчитает по курсу).
        """
        cfg = rt.cfg
        if not cfg.method_enabled(method):
            raise PaymentError(cfg.text("method_unavailable"))
        if asset:
            asset = asset.upper()
            if method != CRYPTO or asset not in cfg.crypto_assets():
                raise PaymentError(cfg.text("method_unavailable"))

        if product is not None:
            if method not in cfg.methods_for(product):
                raise PaymentError(cfg.text("method_unavailable"))
            if method == STARS:
                amount = product.price_stars
            elif method == SBP:
                amount = product.price_sbp
            else:
                amount = product.price_crypto
            title, description = product.title, product.description
        elif amount is None or not title:
            raise PaymentError("Укажи product_id или amount и title")

        try:
            value = Decimal(str(amount))
        except (InvalidOperation, ValueError):
            raise PaymentError("amount должен быть числом") from None
        if not value.is_finite() or value <= 0:
            raise PaymentError("amount должен быть больше нуля")
        if method == STARS:
            if value != value.to_integral_value():
                raise PaymentError("Сумма в Stars должна быть целым числом")
            currency = STARS_CURRENCY
        elif method == SBP:
            currency = (currency or cfg.platega.currency).upper()
        else:
            currency = (currency or cfg.crypto.currency).upper()

        if reuse and product is not None and user_id is not None and asset is None:
            if method == STARS:
                window = STARS_REUSE_WINDOW
            elif method == SBP:
                window = max(60, cfg.platega.expires_in - SBP_REUSE_MARGIN)
            else:
                window = cfg.crypto.expires_in - CRYPTO_REUSE_MARGIN
            existing = await self.db.find_reusable(rt.name, user_id, product.id, method, int(time.time()) - window)
            if existing is not None and (method == STARS or existing.pay_url):
                return existing

        inv = Invoice(
            id=new_invoice_id(),
            bot=rt.name,
            method=method,
            amount=value,
            currency=currency,
            title=title,
            description=description or "",
            user_id=user_id,
            product_id=product.id if product else None,
            payload=payload,
            created_at=int(time.time()),
        )
        await self.db.add_invoice(inv)
        try:
            if method == STARS:
                if stars_link:
                    inv.pay_url = await rt.bot.create_invoice_link(**self._stars_invoice_args(inv))
            elif method == SBP:
                p = cfg.platega
                data = await self.platega(rt).create_transaction(
                    value,
                    currency=currency,
                    payment_method=p.payment_method,
                    description=title,
                    payload=inv.tg_payload,
                    return_url=p.return_url or rt.link,
                    failed_url=p.failed_url or rt.link,
                )
                inv.external_id = extract_transaction_id(data)
                inv.pay_url = extract_pay_url(data)
                if not inv.external_id or not inv.pay_url:
                    raise PlategaError("createTransaction", None, "ответ Platega без id или ссылки оплаты")
            else:
                c = cfg.crypto
                data = await self.crypto(rt).create_invoice(
                    value,
                    currency=currency,
                    is_fiat=currency in FIAT_CURRENCIES,
                    accepted_assets=(asset,) if asset else c.accepted_assets,
                    description=title,
                    payload=inv.tg_payload,
                    expires_in=c.expires_in,
                    paid_btn_url=rt.link,
                )
                inv.external_id = str(data["invoice_id"])
                inv.pay_url = invoice_url(data)
        except (TelegramAPIError, CryptoPayError, PlategaError, OSError, KeyError) as exc:
            log.error("Бот «%s»: не удалось создать счёт %s (%s): %s", rt.name, inv.id, method, exc)
            await self.db.set_status(inv.id, FAILED, expected=PENDING)
            raise PaymentError(cfg.text("payment_error")) from exc
        if inv.pay_url or inv.external_id:
            await self.db.set_payment_link(inv.id, inv.pay_url, inv.external_id)
        log.info("Бот «%s»: создан счёт %s — %s, %s", rt.name, inv.id, inv.price, inv.title)
        return inv

    @staticmethod
    def _stars_invoice_args(inv: Invoice) -> dict[str, Any]:
        # Ограничения Telegram: title 1–32 символа, description 1–255.
        title = inv.title[:32]
        return {
            "title": title,
            "description": (inv.description or inv.title)[:255],
            "payload": inv.tg_payload,
            "currency": STARS_CURRENCY,
            "prices": [LabeledPrice(label=title, amount=int(inv.amount))],
        }

    async def send_invoice(self, rt: BotRuntime, inv: Invoice, chat_id: int, asset: str | None = None) -> None:
        """Отправляет счёт в чат: нативный Stars, ссылка CryptoBot или ссылка СБП (Platega)."""
        if inv.method == STARS:
            await rt.bot.send_invoice(chat_id, **self._stars_invoice_args(inv))
            return
        if inv.method == SBP:
            rows = [[_inline_btn(text=rt.cfg.text("sbp_pay_button"), url=inv.pay_url, style="success")]]
            if rt.cfg.managed:
                rows.append([_inline_btn(text=rt.cfg.text("check_button"), callback_data=f"chk:{inv.id}")])
            text = rt.cfg.text(
                "sbp_invoice",
                amount=format_amount(inv.amount),
                currency="₽" if inv.currency == "RUB" else inv.currency,
                minutes=max(1, rt.cfg.platega.expires_in // 60),
            )
            await rt.bot.send_message(chat_id, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
            return
        rows = [[_inline_btn(text=rt.cfg.text("crypto_pay_button"), url=inv.pay_url, style="primary")]]
        if rt.cfg.managed:
            # Кнопку «проверить» обрабатывает Platesh, поэтому только у ботов, которые он запускает.
            rows.append([_inline_btn(text=rt.cfg.text("check_button"), callback_data=f"chk:{inv.id}")])
        text = rt.cfg.text(
            "crypto_invoice",
            amount=format_amount(inv.amount),
            currency=inv.currency,
            minutes=rt.cfg.crypto.expires_in // 60,
            pay_in=rt.cfg.text("crypto_pay_in", asset=asset_name(asset)) if asset else "",
        )
        await rt.bot.send_message(chat_id, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))

    # ------------------------------------------------------------------ paid handling

    async def _on_paid(self, rt: BotRuntime, inv: Invoice) -> None:
        log.info("Бот «%s»: счёт %s оплачен (%s)", rt.name, inv.id, inv.price)
        product = rt.cfg.products.get(inv.product_id) if inv.product_id else None
        access, renewed = None, False
        if product is not None and inv.user_id is not None:
            access, renewed = await self.access.grant(rt, inv.user_id, product)
        try:
            await deliver(rt, self.access, inv.user_id, product, access=access, renewed=renewed, tag=inv.id)
        except Exception as exc:  # выдача не должна ломать приём платежа
            log.exception("Бот «%s»: не удалось выдать покупку по счёту %s", rt.name, inv.id)
            await self.notifier.alert(
                rt,
                f"⚠️ Счёт <code>{inv.id}</code> оплачен, но выдать покупку не удалось: "
                f"<code>{type(exc).__name__}: {exc}</code>\nВыдай вручную покупателю <code>{inv.user_id}</code>.",
            )
        self.notifier.payment_received(rt, inv, access)

    # ------------------------------------------------------------------ Telegram Stars

    async def validate_pre_checkout(self, rt: BotRuntime, payload: str, currency: str, total_amount: int) -> str | None:
        """None — можно принимать оплату, иначе текст ошибки для покупателя."""
        inv_id = parse_payload(payload)
        inv = await self.db.get_invoice(inv_id) if inv_id else None
        if (
            inv is None
            or inv.bot != rt.name
            or inv.method != STARS
            or inv.status != PENDING
            or currency != STARS_CURRENCY
            or total_amount != int(inv.amount)
        ):
            return rt.cfg.text("precheckout_error")
        return None

    async def process_stars_payment(
        self,
        rt: BotRuntime,
        *,
        payload: str,
        charge_id: str,
        total_amount: int,
        currency: str,
        user_id: int,
    ) -> Invoice | None:
        inv_id = parse_payload(payload)
        inv = await self.db.get_invoice(inv_id) if inv_id else None
        if inv is None or inv.bot != rt.name or currency != STARS_CURRENCY or total_amount != int(inv.amount):
            await self._refund_orphan(rt, user_id, charge_id, total_amount, "оплата не соответствует ни одному счёту")
            return None
        paid = await self.db.mark_paid(inv.id, charge_id=charge_id, user_id=user_id)
        inv = await self.db.get_invoice(inv.id)
        if paid:
            await self._on_paid(rt, inv)
        elif inv.charge_id != charge_id:
            await self._refund_orphan(rt, user_id, charge_id, total_amount, f"повторная оплата счёта {inv.id}")
        return inv

    async def _refund_orphan(self, rt: BotRuntime, user_id: int, charge_id: str, amount: int, reason: str) -> None:
        log.warning("Бот «%s»: возврат %s ⭐ пользователю %s — %s", rt.name, amount, user_id, reason)
        try:
            await rt.bot.refund_star_payment(user_id, charge_id)
            result = "деньги автоматически возвращены"
        except TelegramAPIError as exc:
            result = f"автовозврат не удался: {exc}"
        await self.notifier.alert(
            rt,
            f"⚠️ Получено {amount} ⭐ от <code>{user_id}</code>: {reason}; {result}.\n"
            f"charge_id: <code>{charge_id}</code>",
        )

    # ------------------------------------------------------------------ CryptoBot

    async def _apply_crypto_status(self, rt: BotRuntime, inv: Invoice, item: dict[str, Any]) -> None:
        status = item.get("status")
        if status == "paid":
            charge_id = item.get("hash") or str(item.get("invoice_id"))
            paid = await self.db.mark_paid(
                inv.id,
                charge_id=charge_id,
                paid_asset=item.get("paid_asset"),
                paid_amount=item.get("paid_amount"),
            )
            if paid:
                await self._on_paid(rt, await self.db.get_invoice(inv.id))
        elif status == "expired":
            await self.db.set_status(inv.id, EXPIRED, expected=PENDING)

    # ------------------------------------------------------------------ Platega (СБП)

    async def _apply_platega_status(self, rt: BotRuntime, inv: Invoice, data: dict[str, Any]) -> None:
        status = str(data.get("status") or "").upper()
        if status in ("CONFIRMED", "SUCCESS", "PAID"):
            details = data.get("paymentDetails") if isinstance(data.get("paymentDetails"), dict) else data
            paid_amt = details.get("amount")
            paid_cur = details.get("currency")
            if paid_cur is not None and str(paid_cur).upper() != inv.currency.upper():
                log.warning("Platega: несовпадение валюты для счёта %s (%s != %s)", inv.id, paid_cur, inv.currency)
                return
            if paid_amt is not None:
                try:
                    if Decimal(str(paid_amt)) < inv.amount:
                        log.warning("Platega: неполная оплата для счёта %s (%s < %s)", inv.id, paid_amt, inv.amount)
                        return
                except (InvalidOperation, ValueError):
                    log.warning("Platega: некорректная сумма для счёта %s: %r", inv.id, paid_amt)
                    return
            charge_id = extract_transaction_id(data) or inv.external_id or inv.id
            paid = await self.db.mark_paid(
                inv.id,
                charge_id=charge_id,
                paid_asset=str(paid_cur).upper() if paid_cur else inv.currency,
                paid_amount=format_amount(paid_amt) if paid_amt is not None else format_amount(inv.amount),
            )
            if paid:
                await self._on_paid(rt, await self.db.get_invoice(inv.id))
        elif status in ("CANCELED", "CANCELLED", "EXPIRED", "FAILED", "CHARGEBACKED"):
            await self.db.set_status(inv.id, EXPIRED, expected=PENDING)

    async def refresh(self, inv: Invoice) -> Invoice:
        """Сразу проверяет статус счёта (CryptoBot или Platega СБП)."""
        rt = self.registry.get(inv.bot)
        if rt is None or inv.status != PENDING or not inv.external_id:
            return inv
        if inv.method == SBP:
            try:
                data = await self.platega(rt).get_transaction(inv.external_id)
            except (PlategaError, OSError) as exc:
                log.warning("Не удалось проверить СБП-счёт %s: %s", inv.id, exc)
                return inv
            await self._apply_platega_status(rt, inv, data)
            return await self.db.get_invoice(inv.id) or inv
        if inv.method != CRYPTO:
            return inv
        try:
            items = await self.crypto(rt).get_invoices([inv.external_id])
        except (CryptoPayError, OSError) as exc:
            log.warning("Не удалось проверить счёт %s: %s", inv.id, exc)
            return inv
        for item in items:
            if str(item.get("invoice_id")) == inv.external_id:
                await self._apply_crypto_status(rt, inv, item)
        return await self.db.get_invoice(inv.id) or inv

    async def poll_crypto(self) -> None:
        """Опрашивает CryptoBot по всем ожидающим счетам (работает и без вебхука)."""
        groups: dict[int, tuple[CryptoPayClient, list[tuple[BotRuntime, Invoice]]]] = {}
        for inv in await self.db.pending_crypto():
            rt = self.registry.get(inv.bot)
            if rt is None or not rt.cfg.crypto.enabled:
                continue
            client = self.crypto(rt)
            groups.setdefault(id(client), (client, []))[1].append((rt, inv))
        for client, entries in groups.values():
            try:
                items = await client.get_invoices([inv.external_id for _, inv in entries])
            except (CryptoPayError, OSError) as exc:
                log.warning("Опрос CryptoBot не удался: %s", exc)
                continue
            by_id = {str(item.get("invoice_id")): item for item in items}
            for rt, inv in entries:
                item = by_id.get(inv.external_id)
                if item is not None:
                    await self._apply_crypto_status(rt, inv, item)

    async def poll_platega(self) -> None:
        """Опрашивает Platega по всем ожидающим СБП-счетам (работает и без вебхука)."""
        for inv in await self.db.pending_sbp():
            rt = self.registry.get(inv.bot)
            if rt is None or not rt.cfg.platega.enabled or not inv.external_id:
                continue
            try:
                data = await self.platega(rt).get_transaction(inv.external_id)
            except (PlategaError, OSError) as exc:
                log.warning("Опрос Platega не удался для счёта %s: %s", inv.id, exc)
                continue
            await self._apply_platega_status(rt, inv, data)

    async def handle_crypto_webhook(self, body: bytes, signature: str | None) -> bool:
        """Обработка вебхука CryptoBot. False — подпись не подошла ни к одному токену."""
        signer = next((c for c in self.crypto_clients() if verify_signature(c.token, body, signature)), None)
        if signer is None:
            return False
        try:
            update = json.loads(body)
        except ValueError:
            return True
        if update.get("update_type") != "invoice_paid":
            return True
        item = update.get("payload") or {}
        external_id = str(item.get("invoice_id"))
        inv_id = parse_payload(item.get("payload"))
        inv = await self.db.get_invoice(inv_id) if inv_id else None
        if inv is None:
            inv = await self.db.find_by_external(CRYPTO, external_id)
        if inv is None or inv.method != CRYPTO or inv.external_id != external_id:
            log.warning("Вебхук CryptoBot: неизвестный счёт %s", external_id)
            return True
        rt = self.registry.get(inv.bot)
        if rt is None or not rt.cfg.crypto.enabled or self.crypto(rt) is not signer:
            log.warning("Вебхук CryptoBot: счёт %s подписан чужим токеном", inv.id)
            return True
        await self._apply_crypto_status(rt, inv, item)
        return True

    async def handle_platega_webhook(
        self, body: bytes, given_merchant_id: str | None, given_secret: str | None
    ) -> bool:
        """Обработка вебхука Platega. False — заголовки X-MerchantId/X-Secret не подошли."""
        signer = next(
            (c for c in self.platega_clients() if verify_headers(c.merchant_id, c.secret, given_merchant_id, given_secret)),
            None,
        )
        if signer is None:
            return False
        try:
            data = json.loads(body)
        except ValueError:
            return True
        if not isinstance(data, dict):
            return True
        external_id = extract_transaction_id(data)
        inv_id = parse_payload(data.get("payload"))
        inv = await self.db.get_invoice(inv_id) if inv_id else None
        if inv is None and external_id:
            inv = await self.db.find_by_external(SBP, external_id)
        if inv is None or inv.method != SBP or (external_id and inv.external_id != external_id):
            log.warning("Вебхук Platega: неизвестный счёт %s", external_id)
            return True
        rt = self.registry.get(inv.bot)
        if rt is None or not rt.cfg.platega.enabled or self.platega(rt) is not signer:
            log.warning("Вебхук Platega: счёт %s подписан чужим ключом", inv.id)
            return True
        await self._apply_platega_status(rt, inv, data)
        return True

    # ------------------------------------------------------------------ refunds

    async def refund(self, inv: Invoice) -> Invoice:
        if inv.status != PAID:
            raise PaymentError("Вернуть можно только оплаченный счёт")
        if inv.method != STARS:
            if inv.method == SBP:
                raise PaymentError("Автовозврат доступен только для Stars. Платежи СБП верни вручную в кабинете Platega")
            raise PaymentError("Автовозврат доступен только для Stars. Крипту верни вручную через @CryptoBot")
        rt = self.registry.get(inv.bot)
        if rt is None:
            raise PaymentError(f"Бот «{inv.bot}» не подключён")
        try:
            await rt.bot.refund_star_payment(inv.user_id, inv.charge_id)
        except TelegramAPIError as exc:
            raise PaymentError(f"Telegram отклонил возврат: {exc.message}") from exc
        await self.db.set_status(inv.id, REFUNDED, expected=PAID)
        inv = await self.db.get_invoice(inv.id)
        if inv.product_id and inv.user_id:
            # Деньги вернули — доступ закрываем (и удаляем из закрытого чата).
            await self.access.revoke(rt, inv.user_id, inv.product_id)
        try:
            await rt.bot.send_message(inv.user_id, rt.cfg.text("refunded", title=inv.title, amount=inv.price))
        except TelegramAPIError:
            pass
        self.notifier.refunded(rt, inv)
        return inv
