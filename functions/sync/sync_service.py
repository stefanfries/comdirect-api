"""Sync orchestration logic — testable independently of the Azure Function trigger."""

import asyncio
import logging
import re
from datetime import UTC, date, datetime
from decimal import Decimal

import httpx
from bson import ObjectId

from comdirect_api.client import ComdirectClient
from comdirect_api.models.base import AmountValue
from comdirect_api.models.orders import Order, Orders
from comdirect_api.settings import AccountSettings
from functions.sync.mongo_repo import MongoRepo

logger = logging.getLogger(__name__)

ACTIVE_ORDER_STATUSES = {"PENDING", "OPEN", "PARTIALLY_EXECUTED", "WAITING"}
TERMINAL_ORDER_STATUSES = {
    "EXECUTED", "SETTLED", "CANCELLED_USER", "EXPIRED",
    "CANCELLED_SYSTEM", "CANCELLED_TRADE",
}


async def run_account_syncs(
    repo: MongoRepo, accounts: dict[str, AccountSettings], lookback: str
) -> dict:
    """Record all selected accounts before sequential authentication and parallel sync."""
    run_ids = {name: await repo.start_account_sync(name) for name in accounts}
    clients: dict[str, ComdirectClient] = {}
    try:
        for name, account in accounts.items():
            logger.info("Authenticating %s — approve push TAN on your phone...", name)
            clients[name] = await ComdirectClient.create(
                zugangsnummer=account.zugangsnummer.get_secret_value(),
                pin=account.pin.get_secret_value(),
            )
    except Exception:
        for account_name, run_id in run_ids.items():
            code = "authentication_failed" if account_name == name else "sync_aborted"
            try:
                await repo.finish_account_sync(run_id, "failed", code)
            except Exception as exc:
                logger.error("Could not finalize account sync: %s", type(exc).__name__)
        raise

    async def sync_one(name: str, client: ComdirectClient) -> dict:
        run_id = run_ids[name]
        try:
            result = await SyncService(
                client,
                repo,
                account_name=name,
                display_name=accounts[name].display_name,
                depot_transactions_lookback=lookback,
                run_id=run_id,
            ).run_full_sync()
        except Exception:
            try:
                await repo.finish_account_sync(run_id, "failed", "sync_failed")
            except Exception as exc:
                logger.error("Could not finalize account sync: %s", type(exc).__name__)
            raise
        status = result["status"]
        error_code = "order_fill_incomplete" if status == "partial" else None
        await repo.finish_account_sync(run_id, status, error_code)
        if status == "partial":
            logger.warning("Account sync is partial: execution details are incomplete")
        return result

    results = await asyncio.gather(
        *(sync_one(name, client) for name, client in clients.items()), return_exceptions=True
    )
    for result in results:
        if isinstance(result, BaseException):
            raise result
    return dict(zip(clients, results))


class SyncService:
    """
    Orchestrates fetching data from the Comdirect API and persisting it to Atlas.

    Sync rules:
    - account_balances  : insert a new snapshot when balance or available cash changes.
      If unchanged, only last_synced_at is updated on the latest document.
      Full time series is retained for charting; last_synced_at acts as a heartbeat.
    - depot_snapshots   : insert a new snapshot of the ENTIRE depot when the
      composition changes (quantity change on any position, new position, or a
      position fully sold/closed). Otherwise only last_synced_at is updated.
      Latest state = most recent document for that depot_id.
    - transactions      : insert-only, idempotent (skipped if transaction_id exists).
    """

    # Largest paging-count the brokerage transactions endpoint accepts (1000 is rejected).
    PAGE_SIZE = 500

    def __init__(
        self,
        client: ComdirectClient,
        repo: MongoRepo,
        account_name: str,
        display_name: str | None = None,
        depot_transactions_lookback: str = "-3650d",
        run_id: ObjectId | None = None,
    ) -> None:
        self._client = client
        self._repo = repo
        self._account_name = account_name
        self._display_name = display_name
        self._depot_transactions_lookback = depot_transactions_lookback
        self._run_id = run_id

    @staticmethod
    def _validate_order_list(orders: Orders, depot_id: str) -> None:
        """Validate order-book pagination and identities before fetching details."""
        paging = orders.paging
        if (
            "values" not in orders.model_fields_set
            or not isinstance(paging, dict)
            or type(paging.get("index")) is not int
            or type(paging.get("matches")) is not int
            or paging["index"] != 0
            or paging["matches"] != len(orders.values)
        ):
            raise ValueError("Incomplete order-book response")

        seen: set[str] = set()
        for order in orders.values:
            if not order.order_id or not order.order_id.strip() or order.order_id in seen:
                raise ValueError("Missing or duplicate order identifier")
            seen.add(order.order_id)
            if order.depot_id and order.depot_id != depot_id:
                raise ValueError("Order belongs to a different depot")
            if order.sub_orders or order.order_type in {"ONE_CANCELS_OTHER", "NEXT_ORDER"}:
                raise ValueError("Combination order cannot be resolved safely")
            if order.order_status in TERMINAL_ORDER_STATUSES:
                if (
                    order.open_quantity is not None
                    and (order.open_quantity.value is None
                         or not order.open_quantity.value.is_finite()
                         or order.open_quantity.value != 0)
                ):
                    raise ValueError("Terminal order has inconsistent open quantity")
                continue
            if order.order_status not in ACTIVE_ORDER_STATUSES:
                raise ValueError("Unrecognized or ambiguous order status")

    @staticmethod
    def _order_book(orders: Orders, depot_id: str) -> list[dict]:
        """Validate completeness before exposing any order as a snapshot."""
        SyncService._validate_order_list(orders, depot_id)
        result = []
        for order in orders.values:
            if order.order_status in ACTIVE_ORDER_STATUSES:
                result.append(SyncService._active_order(order))
        return result

    @staticmethod
    def _invalid_order_quantities(order: Order) -> list[str]:
        invalid = []
        for name in ("quantity", "executed_quantity", "open_quantity"):
            amount = getattr(order, name)
            if (
                amount is None or amount.value is None or not amount.value.is_finite()
                or amount.value < 0 or not amount.unit
            ):
                invalid.append(name)
        return invalid

    async def _resolve_order_book(self, orders: Orders, depot_id: str) -> tuple[Orders, list[dict]]:
        """Resolve missing list quantities from a matching single-order response."""
        self._validate_order_list(orders, depot_id)
        resolved = []
        for listed in orders.values:
            if (
                listed.order_status not in ACTIVE_ORDER_STATUSES
                or not self._invalid_order_quantities(listed)
            ):
                resolved.append(listed)
                continue
            detail = await self._get_order_detail_with_retry(listed.order_id)
            if (
                detail.order_id != listed.order_id
                or (detail.depot_id and detail.depot_id != depot_id)
                or detail.order_status != listed.order_status
                or (detail.side and detail.side != listed.side)
            ):
                raise ValueError("Order details do not match the order-book entry")
            if (
                detail.order_status == "OPEN"
                and listed.executed_quantity is None
                and detail.executed_quantity is None
                and detail.open_quantity is not None
                and detail.open_quantity.unit
            ):
                # Comdirect documents OPEN as having zero executed quantity.
                detail = detail.model_copy(update={
                    "executed_quantity": AmountValue(
                        value=Decimal(0), unit=detail.open_quantity.unit
                    )
                })
            invalid_detail = self._invalid_order_quantities(detail)
            if invalid_detail:
                raise ValueError(
                    "Missing or invalid order quantities: list="
                    + ",".join(self._invalid_order_quantities(listed))
                    + "; detail="
                    + ",".join(invalid_detail)
                )
            resolved.append(listed.model_copy(update={
                "quantity": detail.quantity,
                "executed_quantity": detail.executed_quantity,
                "open_quantity": detail.open_quantity,
            }))
        result = orders.model_copy(update={"values": resolved})
        return result, self._order_book(result, depot_id)

    @staticmethod
    def _active_order(order: Order) -> dict:
        if order.side not in {"BUY", "SELL"}:
            raise ValueError("Missing or unrecognized order side")
        isin = (order.instrument.isin or "").strip() if order.instrument else ""
        wkn = (order.instrument.wkn or "").strip() if order.instrument else ""
        if (
            (isin and not re.fullmatch(r"[A-Z]{2}[A-Z0-9]{9}[0-9]", isin))
            or (wkn and not re.fullmatch(r"[A-Z0-9]{6}", wkn))
        ):
            raise ValueError("Invalid order instrument identifier")
        instrument_id = order.instrument_id or ""
        if not isin and re.fullmatch(r"[A-Z]{2}[A-Z0-9]{9}[0-9]", instrument_id):
            isin = instrument_id
        if not wkn and re.fullmatch(r"[A-Z0-9]{6}", instrument_id):
            wkn = instrument_id
        if not (isin or wkn):
            raise ValueError("Missing order instrument identifier")

        amounts = (order.quantity, order.executed_quantity, order.open_quantity)
        invalid = SyncService._invalid_order_quantities(order)
        if invalid:
            raise ValueError("Missing or invalid order quantities: " + ", ".join(invalid))
        requested, executed, open_quantity = amounts
        if (
            requested.value <= 0
            or len({amount.unit for amount in amounts}) != 1
            or (order.order_status in {"OPEN", "PARTIALLY_EXECUTED"}
                and open_quantity.value <= 0)
            or (order.order_status == "PARTIALLY_EXECUTED" and executed.value <= 0)
            or (order.order_status == "OPEN" and executed.value != 0)
        ):
            raise ValueError("Inconsistent order quantities")

        def amount_dict(amount):
            return {"value": str(amount.value), "unit": amount.unit}

        return {
            "order_id": order.order_id,
            "status": order.order_status,
            "side": order.side,
            "isin": isin or None,
            "wkn": wkn or None,
            "requested_quantity": amount_dict(requested),
            "executed_quantity": amount_dict(executed),
            "open_quantity": amount_dict(open_quantity),
        }

    async def sync_depot_orders(self, depot_id: str, account_id: str | None) -> dict:
        snapshot_id = await self._repo.start_order_snapshot(
            self._account_name, self._display_name, account_id, depot_id, self._run_id
        )
        try:
            if not account_id or not account_id.strip():
                raise ValueError("Missing settlement account identifier")
            orders = await self._client.get_depot_orders(depot_id=depot_id, with_attr="instrument")
            _, snapshot = await self._resolve_order_book(orders, depot_id)
        except Exception:
            try:
                await self._repo.finish_order_snapshot(
                    snapshot_id, "failed", None, "order_sync_failed"
                )
            except Exception:
                logger.exception("Could not record order sync failure for depot %s", depot_id)
            raise
        await self._repo.finish_order_snapshot(snapshot_id, "complete", snapshot, None)
        return {"status": "complete", "order_count": len(snapshot)}

    @staticmethod
    def _order_fill_document(order: Order, listed: Order, account_name: str,
                             display_name: str | None, depot_id: str) -> dict:
        if order.order_id != listed.order_id or (order.depot_id and order.depot_id != depot_id):
            raise ValueError("Order detail identifier does not match the order book")
        if order.order_status not in ACTIVE_ORDER_STATUSES | TERMINAL_ORDER_STATUSES:
            raise ValueError("Unrecognized order detail status")
        if order.side not in {"BUY", "SELL"}:
            raise ValueError("Missing or invalid order detail side")
        if order.sub_orders or order.order_type in {"ONE_CANCELS_OTHER", "NEXT_ORDER"}:
            raise ValueError("Combination order cannot be resolved safely")
        if (
            order.order_status == listed.order_status == "OPEN"
            and order.executed_quantity is None
            and listed.executed_quantity is not None
            and listed.executed_quantity.value == 0
            and listed.executed_quantity.unit
        ):
            order = order.model_copy(update={"executed_quantity": listed.executed_quantity})

        def amount(value, *, required=False):
            if value is None or value.value is None or not value.unit:
                if required:
                    raise ValueError("Missing order or execution amount")
                return None
            if not value.value.is_finite() or value.value < 0:
                raise ValueError("Invalid order or execution amount")
            return {"value": str(value.value), "unit": value.unit}

        quantity = amount(order.quantity, required=True)
        cancelled_statuses = TERMINAL_ORDER_STATUSES - {"EXECUTED", "SETTLED"}
        executed = amount(
            order.executed_quantity,
            required=not (order.order_status in cancelled_statuses
                          and order.executed_quantity is None),
        )
        if (
            Decimal(quantity["value"]) <= 0
            or (executed is not None and quantity["unit"] != executed["unit"])
        ):
            raise ValueError("Inconsistent order detail quantities")
        open_quantity = amount(order.open_quantity)
        cancelled_quantity = amount(order.cancelled_quantity)
        if any(
            item is not None and item["unit"] != quantity["unit"]
            for item in (open_quantity, cancelled_quantity)
        ):
            raise ValueError("Inconsistent order detail quantity units")
        if (
            (order.order_status in {"OPEN", "PARTIALLY_EXECUTED"} and (
                open_quantity is None or Decimal(open_quantity["value"]) <= 0
            ))
            or (order.order_status == "OPEN"
                and (executed is None or Decimal(executed["value"]) != 0))
            or (order.order_status == "PARTIALLY_EXECUTED"
                and (executed is None or Decimal(executed["value"]) <= 0))
            or (order.order_status in TERMINAL_ORDER_STATUSES and open_quantity is not None
                and Decimal(open_quantity["value"]) != 0)
        ):
            raise ValueError("Inconsistent order detail status")

        complete = order.executions is not None and executed is not None
        execution_rows = None
        if order.executions is not None:
            execution_rows = []
            total = Decimal(0)
            for execution in order.executions:
                fill_quantity = amount(execution.executed_quantity)
                price = amount(execution.execution_price)
                if (
                    not fill_quantity or fill_quantity["unit"] != quantity["unit"]
                    or Decimal(fill_quantity["value"]) <= 0 or not price
                    or not execution.execution_timestamp
                    or execution.execution_status not in {"EXECUTED", "SETTLED"}
                    or (not execution.execution_id and execution.execution_number is None)
                ):
                    complete = False
                if fill_quantity and fill_quantity["unit"] == quantity["unit"]:
                    total += Decimal(fill_quantity["value"])
                execution_rows.append({
                    "execution_id": execution.execution_id,
                    "execution_number": execution.execution_number,
                    "execution_status": execution.execution_status,
                    "executed_quantity": fill_quantity,
                    "execution_price": price,
                    "execution_timestamp": execution.execution_timestamp,
                    "fees": None,
                })
            if executed is None or total != Decimal(executed["value"]):
                complete = False
            keys = [
                ("id", row["execution_id"]) if row["execution_id"]
                else ("number", row["execution_number"])
                for row in execution_rows
                if row["execution_id"] or row["execution_number"] is not None
            ]
            if len(keys) != len(set(keys)):
                raise ValueError("Duplicate execution identifier")

        instrument = listed.instrument
        return {
            "account_name": account_name,
            "display_name": display_name,
            "depot_id": depot_id,
            "order_id": order.order_id,
            "creation_timestamp": order.creation_timestamp,
            "side": order.side,
            "order_type": order.order_type,
            "order_status": order.order_status,
            "instrument_id": order.instrument_id or listed.instrument_id,
            "isin": instrument.isin if instrument else None,
            "wkn": instrument.wkn if instrument else None,
            "venue_id": order.venue_id,
            "quantity": quantity,
            "executed_quantity": executed,
            "open_quantity": open_quantity,
            "cancelled_quantity": cancelled_quantity,
            "executions": execution_rows,
            "execution_details_complete": complete,
        }

    async def _get_order_detail_with_retry(self, order_id: str) -> Order:
        for attempt in range(4):
            try:
                return await self._client.get_order(order_id)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code != 429 or attempt == 3:
                    raise
                wait = 2 ** (attempt + 1)
                logger.warning("Order detail rate limited, retrying in %ds", wait)
                await asyncio.sleep(wait)
        raise RuntimeError("Order detail retry exhausted")

    async def sync_depot_order_fills(self, depot_id: str) -> dict:
        started_at = datetime.now(UTC)
        started_at = started_at.replace(microsecond=started_at.microsecond // 1000 * 1000)
        attempt_id = await self._repo.start_order_fill_sync(
            self._account_name, depot_id, started_at, self._run_id
        )
        counts = {"discovered": 0, "inserted": 0, "updated": 0, "unchanged": 0, "failed": 0}
        detail_failures = False
        try:
            orders = await self._client.get_depot_orders(depot_id=depot_id, with_attr="instrument")
            orders, _ = await self._resolve_order_book(orders, depot_id)
            counts["discovered"] = len(orders.values)
            for listed in orders.values:
                try:
                    detail = await self._get_order_detail_with_retry(listed.order_id)
                    document = self._order_fill_document(
                        detail, listed, self._account_name, self._display_name, depot_id
                    )
                    outcome, complete = await self._repo.upsert_depot_order(
                        document, started_at, attempt_id
                    )
                    counts[outcome] += 1
                    if not complete:
                        counts["failed"] += 1
                        if document["executed_quantity"] is None:
                            reason = "missing executed quantity"
                        elif document["executions"] is None:
                            reason = "missing executions"
                        elif not document["execution_details_complete"]:
                            reason = "invalid or inconsistent execution details"
                        else:
                            reason = "execution history conflicts with previously stored fills"
                        logger.warning(
                            "Incomplete execution details for order %s: %s",
                            listed.order_id, reason,
                        )
                except Exception as exc:
                    detail_failures = True
                    counts["failed"] += 1
                    logger.error(
                        "Order detail sync failed for %s: %s", listed.order_id, type(exc).__name__
                    )
            if detail_failures:
                raise ValueError("One or more order details could not be synchronized completely")
        except Exception:
            try:
                await self._repo.finish_order_fill_sync(
                    attempt_id, "failed", counts, "order_fill_sync_failed"
                )
            except Exception:
                logger.exception("Could not record order fill sync failure for depot %s", depot_id)
            raise
        status = "partial" if counts["failed"] else "complete"
        error_code = "order_fill_incomplete" if status == "partial" else None
        await self._repo.finish_order_fill_sync(attempt_id, status, counts, error_code)
        return {"status": status, **counts}

    @staticmethod
    def _extract_instrument_identifiers(txn) -> tuple[str | None, str | None]:
        """Return (wkn, isin) from transaction instrument payload/object."""
        instrument = getattr(txn, "instrument", None)
        if not instrument:
            return (None, None)
        if isinstance(instrument, dict):
            return (instrument.get("wkn"), instrument.get("isin"))
        return (getattr(instrument, "wkn", None), getattr(instrument, "isin", None))

    @staticmethod
    def _booking_date_key(txn) -> tuple[date, str]:
        """Sorting key for transactions: booking date ascending, then transaction id."""
        value = getattr(txn, "booking_date", None)
        if isinstance(value, datetime):
            d = value.date()
        elif isinstance(value, date):
            d = value
        else:
            d = date.min
        return d, getattr(txn, "transaction_id", "") or ""

    @staticmethod
    def _signed_quantity(txn) -> Decimal | None:
        """Return signed quantity for a depot transaction."""
        quantity = getattr(txn, "quantity", None)
        value = getattr(quantity, "value", None) if quantity else None
        if value is None:
            return None

        txn_type = getattr(txn, "transaction_type", None)
        if txn_type in {"BUY", "TRANSFER_IN"}:
            return Decimal(value)
        if txn_type in {"SELL", "TRANSFER_OUT"}:
            return Decimal(value) * Decimal("-1")
        return None

    def _derive_entry_metadata(self, position, transactions) -> dict[str, dict | str | None]:
        """
        Derive held_since_date and purchase_price_at_entry for current holding.

        The algorithm walks matching transactions backwards from the current quantity
        and finds the BUY/TRANSFER_IN event where the previous balance was <= 0.
        """
        quantity = getattr(position, "quantity", None)
        current_qty_raw = getattr(quantity, "value", None) if quantity else None
        if current_qty_raw is None:
            return {
                "held_since_date": None,
                "purchase_price_at_entry": {"value": None, "unit": None},
            }

        current_qty = Decimal(current_qty_raw)
        if current_qty <= 0:
            return {
                "held_since_date": None,
                "purchase_price_at_entry": {"value": None, "unit": None},
            }

        pos_wkn = getattr(position, "wkn", None)
        pos_isin = getattr(getattr(position, "instrument", None), "isin", None)

        matching = []
        for txn in transactions:
            signed_qty = self._signed_quantity(txn)
            if signed_qty is None:
                continue

            txn_wkn, txn_isin = self._extract_instrument_identifiers(txn)
            if pos_isin and txn_isin == pos_isin:
                matching.append(txn)
                continue
            if pos_wkn and txn_wkn == pos_wkn:
                matching.append(txn)

        if not matching:
            return {
                "held_since_date": None,
                "purchase_price_at_entry": {"value": None, "unit": None},
            }

        balance_after = current_qty
        for txn in sorted(matching, key=self._booking_date_key, reverse=True):
            signed_qty = self._signed_quantity(txn)
            if signed_qty is None:
                continue

            balance_before = balance_after - signed_qty
            if signed_qty > 0 and balance_before <= 0 < balance_after:
                execution_price = getattr(txn, "execution_price", None)
                booking_date = getattr(txn, "booking_date", None)
                held_since_date = booking_date.isoformat() if booking_date else None
                return {
                    "held_since_date": held_since_date,
                    "purchase_price_at_entry": {
                        "value": (
                            str(execution_price.value)
                            if execution_price and execution_price.value is not None
                            else None
                        ),
                        "unit": execution_price.unit if execution_price else None,
                    },
                }
            balance_after = balance_before

        return {
            "held_since_date": None,
            "purchase_price_at_entry": {"value": None, "unit": None},
        }

    def _log_transactions(self, depot_id: str, min_booking_date: str, txns) -> None:
        """Log what Comdirect actually delivered for a depot transactions request."""
        values = getattr(txns, "values", []) or []
        paging = getattr(txns, "paging", {}) or {}
        dates = [t.booking_date for t in values if getattr(t, "booking_date", None)]
        logger.info(
            "Depot %s transactions: %d returned (paging=%s), min-bookingDate=%s, "
            "booking_date range %s … %s",
            depot_id,
            len(values),
            paging,
            min_booking_date,
            min(dates).isoformat() if dates else "n/a",
            max(dates).isoformat() if dates else "n/a",
        )
        for txn in sorted(values, key=self._booking_date_key):
            wkn, isin = self._extract_instrument_identifiers(txn)
            logger.info(
                "  txn %s | booking=%s business=%s settlement=%s | %s | "
                "wkn=%s isin=%s | qty=%s | price=%s %s",
                txn.transaction_id,
                txn.booking_date,
                getattr(txn, "business_date", None),
                getattr(txn, "settlement_date", None),
                txn.transaction_type,
                wkn,
                isin,
                txn.quantity.value if txn.quantity else None,
                txn.execution_price.value if txn.execution_price else None,
                txn.execution_price.unit if txn.execution_price else None,
            )

    async def _fetch_depot_transactions_page(
        self,
        depot_id: str,
        min_booking_date: str,
        paging_first: int,
    ):
        """Fetch one page of depot transactions with retry on 429."""
        for attempt in range(4):
            try:
                return await self._client.get_depot_transactions(
                    depot_id=depot_id,
                    min_booking_date=min_booking_date,
                    paging_first=paging_first,
                    paging_count=self.PAGE_SIZE,
                )
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code == 429 and attempt < 3:
                    wait = 2 ** (attempt + 1)
                    logger.warning(
                        (
                            "Rate limited fetching depot %s transactions, "
                            "retrying in %ds (attempt %d/3)…"
                        ),
                        depot_id,
                        wait,
                        attempt + 1,
                    )
                    await asyncio.sleep(wait)
                else:
                    raise

    async def _fetch_depot_transactions_with_retry(
        self,
        depot_id: str,
        min_booking_date: str,
    ):
        """Fetch all pages of depot transactions; the API caps a page at PAGE_SIZE."""
        page = await self._fetch_depot_transactions_page(depot_id, min_booking_date, 0)
        matches = (page.paging or {}).get("matches", len(page.values))

        while len(page.values) < matches:
            next_page = await self._fetch_depot_transactions_page(
                depot_id, min_booking_date, len(page.values)
            )
            if not next_page.values:
                break
            page.values.extend(next_page.values)

        self._log_transactions(depot_id, min_booking_date, page)
        return page

    async def sync_account_balances(self) -> dict:
        """Fetch all account balances. Insert snapshot on change, touch timestamp otherwise."""
        balances = await self._client.get_account_balances()
        inserted = 0
        touched = 0

        for ab in balances.values:
            account_id = ab.account.account_id if ab.account else None
            if not account_id:
                continue

            new_value = ab.balance.value if ab.balance else None
            available_cash = ab.available_cash_amount
            available_cash_value = available_cash.value if available_cash else None
            available_cash_unit = available_cash.unit if available_cash else None
            latest = await self._repo.get_latest_balance(account_id)

            if (
                latest
                and latest.get("balance", {}).get("value") == str(new_value)
                and latest.get("available_cash_amount") == {
                    "value": (
                        str(available_cash_value) if available_cash_value is not None else None
                    ),
                    "unit": available_cash_unit,
                }
            ):
                await self._repo.touch_balance_last_synced(account_id)
                touched += 1
                continue

            await self._repo.insert_balance(
                account_id=account_id,
                account_name=self._account_name,
                display_name=self._display_name,
                iban=ab.account.iban if ab.account else None,
                account_type=(
                    ab.account.account_type.text
                    if ab.account and ab.account.account_type
                    else None
                ),
                value=new_value,
                unit=ab.balance.unit if ab.balance else None,
                available_cash_value=available_cash_value,
                available_cash_unit=available_cash_unit,
            )
            inserted += 1
            logger.info("Balance snapshot inserted for account %s", account_id)

        return {"inserted": inserted, "touched": touched}

    async def sync_depot_positions(self, depot_id: str, depot_transactions=None) -> dict:
        """
        Snapshot the entire depot.

        Insert a new snapshot document when the composition changes:
          - any position's quantity is different from the latest snapshot
          - held-since / entry price metadata changes after late-arriving transactions
          - a new position appears
          - a position is gone (fully sold)
        Otherwise only touch last_synced_at on the latest snapshot.
        """
        for attempt in range(4):
            try:
                positions = await self._client.get_depot_positions(
                    depot_id=depot_id, with_attr="instrument"
                )
                break
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code == 429 and attempt < 3:
                    wait = 2 ** (attempt + 1)  # 2, 4, 8 seconds
                    logger.warning(
                        "Rate limited fetching depot %s positions, retrying in %ds (attempt %d/3)…",
                        depot_id, wait, attempt + 1,
                    )
                    await asyncio.sleep(wait)
                else:
                    raise

        # Build full position list for the new snapshot
        def _v(amount_value) -> str | None:
            """Return str(value) or None from an AmountValue-like object."""
            if amount_value and amount_value.value is not None:
                return str(amount_value.value)
            return None

        def _u(amount_value) -> str | None:
            """Return unit or None from an AmountValue-like object."""
            return amount_value.unit if amount_value else None

        tx_values = depot_transactions.values if depot_transactions else []

        snapshot_positions = []
        for pos in positions.values:
            if not pos.position_id:
                continue
            cp = pos.current_price  # shorthand to keep lines short
            entry_metadata = self._derive_entry_metadata(pos, tx_values)
            snapshot_positions.append({
                "position_id": pos.position_id,
                "wkn": pos.wkn,
                "isin": pos.instrument.isin if pos.instrument else None,
                "instrument_name": pos.instrument.name if pos.instrument else None,
                "quantity": {
                    "value": _v(pos.quantity),
                    "unit": _u(pos.quantity),
                },
                "current_price": {
                    "value": _v(cp.price) if cp else None,
                    "unit": _u(cp.price) if cp else None,
                    "price_datetime": cp.price_datetime if cp else None,
                },
                "current_value": {
                    "value": _v(pos.current_value),
                    "unit": _u(pos.current_value),
                },
                # Explicit average cost basis from Comdirect position payload.
                "average_purchase_price": {
                    "value": _v(pos.purchase_price),
                    "unit": _u(pos.purchase_price),
                },
                "held_since_date": entry_metadata["held_since_date"],
                # First BUY price of the current holding period.
                "purchase_price_at_entry": entry_metadata[
                    "purchase_price_at_entry"
                ],
            })

        # Compare the current enriched snapshot against the latest stored snapshot.
        # We only treat entry metadata as change drivers here; market price changes
        # are already captured in current_price and would create too many snapshots.
        latest = await self._repo.get_latest_depot_snapshot(depot_id)
        if latest:
            previous_by_id = {
                p["position_id"]: p for p in latest.get("positions", []) if p.get("position_id")
            }
            current_by_id = {
                p["position_id"]: p for p in snapshot_positions if p.get("position_id")
            }

            # Preserve known entry metadata if current derivation is missing and
            # the position quantity is unchanged (typically a lookback/window gap).
            for position_id, current in current_by_id.items():
                previous = previous_by_id.get(position_id)
                if not previous:
                    continue

                if (
                    current.get("quantity", {}).get("value")
                    != previous.get("quantity", {}).get("value")
                ):
                    continue

                if (
                    current.get("held_since_date") is None
                    and previous.get("held_since_date") is not None
                ):
                    current["held_since_date"] = previous.get("held_since_date")

                current_entry = current.get("purchase_price_at_entry", {})
                previous_entry = previous.get("purchase_price_at_entry", {})
                if (
                    current_entry.get("value") is None
                    and current_entry.get("unit") is None
                    and (
                        previous_entry.get("value") is not None
                        or previous_entry.get("unit") is not None
                    )
                ):
                    current["purchase_price_at_entry"] = {
                        "value": previous_entry.get("value"),
                        "unit": previous_entry.get("unit"),
                    }

            def _entry_signature(position: dict) -> tuple:
                return (
                    position.get("quantity", {}).get("value"),
                    position.get("held_since_date"),
                    position.get("purchase_price_at_entry", {}).get("value"),
                    position.get("purchase_price_at_entry", {}).get("unit"),
                )

            changed = set(current_by_id) != set(previous_by_id)
            if not changed:
                changed = any(
                    _entry_signature(current_by_id[position_id])
                    != _entry_signature(previous_by_id[position_id])
                    for position_id in current_by_id
                )
        else:
            changed = True  # no snapshot yet

        if not changed:
            await self._repo.touch_depot_last_synced(depot_id)
            logger.info("Depot %s unchanged — touched last_synced_at", depot_id)
            return {"inserted": 0, "touched": 1}

        await self._repo.insert_depot_snapshot(
            depot_id=depot_id,
            account_name=self._account_name,
            display_name=self._display_name,
            positions=snapshot_positions,
        )
        logger.info(
            "Depot %s snapshot inserted — %d positions",
            depot_id, len(snapshot_positions),
        )
        return {"inserted": 1, "touched": 0}

    async def sync_depot_transactions(
        self,
        depot_id: str,
        min_booking_date: str | None = None,
        depot_transactions=None,
    ) -> dict:
        """Insert any new depot transactions (idempotent)."""
        booking_date_filter = min_booking_date or self._depot_transactions_lookback
        txns = depot_transactions or await self._fetch_depot_transactions_with_retry(
            depot_id=depot_id,
            min_booking_date=booking_date_filter,
        )
        inserted = 0
        skipped = 0

        for txn in txns.values:
            if not txn.transaction_id:
                continue
            if await self._repo.transaction_exists(txn.transaction_id):
                skipped += 1
                continue

            await self._repo.insert_transaction(
                transaction_id=txn.transaction_id,
                depot_id=depot_id,
                account_name=self._account_name,
                display_name=self._display_name,
                wkn=self._extract_instrument_identifiers(txn)[0],
                booking_date=txn.booking_date,
                transaction_type=txn.transaction_type,
                quantity=txn.quantity.value if txn.quantity else None,
                quantity_unit=txn.quantity.unit if txn.quantity else None,
                execution_price=(
                    txn.execution_price.value if txn.execution_price else None
                ),
                price_unit=(
                    txn.execution_price.unit if txn.execution_price else None
                ),
            )
            inserted += 1

        return {"inserted": inserted, "skipped": skipped}

    async def run_full_sync(self) -> dict:
        """Run a complete sync: balances and each depot's orders, positions and transactions."""
        result: dict = {"status": "complete", "account_balances": {}, "depots": []}

        balance_failure = None
        try:
            result["account_balances"] = await self.sync_account_balances()
        except Exception as exc:
            balance_failure = exc
            logger.error("Account balance sync failed: %s", type(exc).__name__)

        depots = await self._client.get_account_depots()
        if depots.paging.index != 0 or depots.paging.matches != len(depots.values):
            raise ValueError("Incomplete depot list")
        depot_ids = [depot.depot_id for depot in depots.values]
        if any(not isinstance(depot_id, str) or not depot_id.strip() for depot_id in depot_ids):
            raise ValueError("Missing depot identifier")
        if len(set(depot_ids)) != len(depot_ids):
            raise ValueError("Duplicate depot identifier")
        if self._run_id is not None:
            await self._repo.set_account_sync_depots(self._run_id, depot_ids)
        order_failures = []
        order_results = []
        fill_results = []
        for depot in depots.values:
            depot_id = depot.depot_id
            try:
                if not depot_id:
                    raise ValueError("Missing depot identifier")
                orders_result = await self.sync_depot_orders(
                    depot_id, depot.default_settlement_account_id
                )
            except Exception as exc:
                logger.error("Order sync failed for depot %s: %s", depot_id, type(exc).__name__)
                order_failures.append(exc)
                orders_result = {"status": "failed"}
            order_results.append(orders_result)

        for depot in depots.values:
            depot_id = depot.depot_id
            try:
                if not depot_id:
                    raise ValueError("Missing depot identifier")
                fill_result = await self.sync_depot_order_fills(depot_id)
            except Exception as exc:
                logger.error(
                    "Order fill sync failed for depot %s: %s", depot_id, type(exc).__name__
                )
                order_failures.append(exc)
                fill_result = {"status": "failed"}
            fill_results.append(fill_result)
            if fill_result["status"] == "partial":
                result["status"] = "partial"

        if balance_failure is not None:
            raise balance_failure

        for depot, orders_result, fill_result in zip(depots.values, order_results, fill_results):
            depot_id = depot.depot_id
            depot_transactions = await self._fetch_depot_transactions_with_retry(
                depot_id=depot_id,
                min_booking_date=self._depot_transactions_lookback,
            )
            positions_result = await self.sync_depot_positions(
                depot_id,
                depot_transactions=depot_transactions,
            )
            transactions_result = await self.sync_depot_transactions(
                depot_id,
                depot_transactions=depot_transactions,
            )
            result["depots"].append({
                "depot_id": depot_id,
                "orders": orders_result,
                "order_fills": fill_result,
                "positions": positions_result,
                "transactions": transactions_result,
            })
            logger.info(
                "Depot %s synced: positions %s, %s new transactions",
                depot_id,
                positions_result,
                transactions_result["inserted"],
            )

        if order_failures:
            raise RuntimeError("One or more depot order syncs failed") from order_failures[0]
        return result
