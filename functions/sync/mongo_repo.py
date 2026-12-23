"""MongoDB Atlas repository for the Comdirect sync function."""

from datetime import UTC, date, datetime
from decimal import Decimal

from bson import ObjectId
from pymongo import ASCENDING, DESCENDING
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.asynchronous.mongo_client import AsyncMongoClient
from pymongo.errors import DuplicateKeyError


def _now() -> datetime:
    return datetime.now(UTC)


def _decimal_to_str(v: Decimal | None) -> str | None:
    return str(v) if v is not None else None


def _date_to_datetime(d: date | None) -> datetime | None:
    """Convert a bare date to midnight UTC datetime for native MongoDB storage."""
    if d is None:
        return None
    return datetime(d.year, d.month, d.day, tzinfo=UTC)


def _merge_executions(
    previous: list[dict] | None, incoming: list[dict] | None, complete: bool
) -> tuple[list[dict] | None, bool]:
    """Never erase fills when a detail response omits or ambiguously changes them."""
    if incoming is None:
        return previous, False
    if not previous:
        return incoming, complete
    if not complete:
        return previous, False
    if not incoming:
        return previous, False

    def key(execution: dict):
        if execution["execution_id"]:
            return ("id", execution["execution_id"])
        if execution["execution_number"] is not None:
            return ("number", execution["execution_number"])
        return None

    old_keys = [key(execution) for execution in previous]
    new_keys = [key(execution) for execution in incoming]
    if None in old_keys or None in new_keys:
        return (incoming, complete) if previous == incoming else (previous, False)
    if len(set(old_keys)) != len(old_keys) or len(set(new_keys)) != len(new_keys):
        return previous, False
    if not set(old_keys).issubset(new_keys):
        return previous, False
    old_by_key = dict(zip(old_keys, previous))
    merged = []
    for execution, execution_key in zip(incoming, new_keys):
        old = old_by_key.get(execution_key, {})
        merged.append({
            **execution,
            "execution_id": execution["execution_id"] or old.get("execution_id"),
            "execution_number": (
                execution["execution_number"]
                if execution["execution_number"] is not None else old.get("execution_number")
            ),
        })
    return merged, complete


class MongoRepo:
    """All Atlas read/write operations for the sync service."""

    def __init__(self, connection_string: str, database: str) -> None:
        self._client = AsyncMongoClient(connection_string)
        self._db: AsyncDatabase = self._client[database]

    async def initialize(self) -> None:
        """Create indexes. Call once before first use."""
        await self._db["account_sync_attempts"].create_index(
            [("account_name", ASCENDING), ("sync_started_at", DESCENDING), ("_id", DESCENDING)]
        )
        await self._db["account_balances"].create_index(
            [("account_id", ASCENDING), ("recorded_at", DESCENDING)]
        )
        await self._db["depot_snapshots"].create_index(
            [("depot_id", ASCENDING), ("recorded_at", DESCENDING)]
        )
        await self._db["depot_order_snapshots"].create_index(
            [("account_name", ASCENDING), ("depot_id", ASCENDING),
             ("sync_started_at", DESCENDING), ("_id", DESCENDING)]
        )
        await self._db["depot_orders"].create_index(
            [("account_name", ASCENDING), ("depot_id", ASCENDING), ("order_id", ASCENDING)],
            unique=True,
        )
        await self._db["depot_order_fill_syncs"].create_index(
            [("account_name", ASCENDING), ("depot_id", ASCENDING),
             ("sync_started_at", DESCENDING), ("_id", DESCENDING)]
        )
        await self._db["transactions"].create_index("transaction_id", unique=True)

    async def close(self) -> None:
        await self._client.aclose()

    async def start_account_sync(self, account_name: str) -> ObjectId:
        result = await self._db["account_sync_attempts"].insert_one({
            "account_name": account_name,
            "sync_started_at": _now(),
            "sync_completed_at": None,
            "status": "in_progress",
            "depot_ids": None,
            "error_code": None,
        })
        return result.inserted_id

    async def set_account_sync_depots(self, run_id: ObjectId, depot_ids: list[str]) -> None:
        result = await self._db["account_sync_attempts"].update_one(
            {"_id": run_id, "status": "in_progress"},
            {"$set": {"depot_ids": depot_ids}},
        )
        if result.matched_count != 1:
            raise RuntimeError("Account sync attempt could not record depots")

    async def finish_account_sync(
        self, run_id: ObjectId, status: str, error_code: str | None
    ) -> None:
        result = await self._db["account_sync_attempts"].update_one(
            {"_id": run_id, "status": "in_progress"},
            {"$set": {
                "status": status,
                "sync_completed_at": _now(),
                "error_code": error_code,
            }},
        )
        if result.matched_count != 1:
            raise RuntimeError("Account sync attempt could not be finalized")

    async def start_order_snapshot(
        self, account_name: str, display_name: str | None, account_id: str | None, depot_id: str,
        run_id: ObjectId | None = None,
    ):
        """Record an attempt before contacting the broker."""
        result = await self._db["depot_order_snapshots"].insert_one({
            "account_name": account_name,
            "display_name": display_name,
            "account_id": account_id,
            "depot_id": depot_id,
            "run_id": run_id,
            "sync_started_at": _now(),
            "sync_completed_at": None,
            "status": "in_progress",
            "orders": None,
            "error_code": None,
        })
        return result.inserted_id

    async def finish_order_snapshot(
        self, snapshot_id, status: str, orders: list[dict] | None, error_code: str | None
    ) -> None:
        """Publish the outcome and entire order book in one atomic document update."""
        result = await self._db["depot_order_snapshots"].update_one(
            {"_id": snapshot_id, "status": "in_progress"},
            {"$set": {
                "sync_completed_at": _now(),
                "status": status,
                "orders": orders,
                "error_code": error_code,
            }},
        )
        if result.matched_count != 1:
            raise RuntimeError("Order snapshot attempt could not be finalized")

    async def start_order_fill_sync(
        self, account_name: str, depot_id: str, started_at: datetime,
        run_id: ObjectId | None = None,
    ):
        result = await self._db["depot_order_fill_syncs"].insert_one({
            "account_name": account_name,
            "depot_id": depot_id,
            "run_id": run_id,
            "sync_started_at": started_at,
            "sync_completed_at": None,
            "status": "in_progress",
            "counts": None,
            "error_code": None,
        })
        return result.inserted_id

    async def finish_order_fill_sync(
        self, attempt_id, status: str, counts: dict, error_code: str | None
    ) -> None:
        result = await self._db["depot_order_fill_syncs"].update_one(
            {"_id": attempt_id, "status": "in_progress"},
            {"$set": {
                "status": status,
                "sync_completed_at": _now(),
                "counts": counts,
                "error_code": error_code,
            }},
        )
        if result.matched_count != 1:
            raise RuntimeError("Order fill sync attempt could not be finalized")

    async def upsert_depot_order(
        self, document: dict, started_at: datetime, attempt_id
    ) -> tuple[str, bool]:
        """Merge observed executions using an optimistic per-order revision."""
        collection = self._db["depot_orders"]
        key = {name: document[name] for name in ("account_name", "depot_id", "order_id")}
        for _ in range(5):
            previous = await collection.find_one(key)
            if previous:
                previous_start = previous["sync_started_at"]
                if previous_start.tzinfo is None:
                    previous_start = previous_start.replace(tzinfo=UTC)
                previous_key = (previous_start, str(previous["sync_attempt_id"]))
                current_key = (started_at, str(attempt_id))
                if previous_key > current_key:
                    raise ValueError("A newer order sync has already been stored")
            executions, complete = _merge_executions(
                previous.get("executions") if previous else None,
                document["executions"],
                document["execution_details_complete"],
            )
            data = {**document, "executions": executions, "execution_details_complete": complete}
            now = _now()
            if previous is None:
                try:
                    await collection.insert_one({
                        **data,
                        "recorded_at": now,
                        "last_synced_at": now if complete else None,
                        "last_attempted_at": now,
                        "sync_started_at": started_at,
                        "sync_attempt_id": attempt_id,
                        "revision": 1,
                    })
                    return "inserted", complete
                except DuplicateKeyError:
                    continue
            changed = any(previous.get(name) != value for name, value in data.items())
            last_synced_at = now if complete else previous.get("last_synced_at")
            update = await collection.update_one(
                {"_id": previous["_id"], "revision": previous["revision"]},
                {"$set": {**data, "last_synced_at": last_synced_at,
                          "last_attempted_at": now, "sync_started_at": started_at,
                          "sync_attempt_id": attempt_id},
                 "$inc": {"revision": 1}},
            )
            if update.matched_count == 1:
                return ("updated" if changed else "unchanged"), complete
        raise RuntimeError("Concurrent order updates could not be reconciled")
    # ------------------------------------------------------------------
    # account_balances — insert-only time series
    # ------------------------------------------------------------------

    async def get_latest_balance(self, account_id: str) -> dict | None:
        """Return the most recently inserted balance document for an account."""
        return await self._db["account_balances"].find_one(
            {"account_id": account_id},
            sort=[("recorded_at", DESCENDING)],
        )

    async def insert_balance(
        self,
        account_id: str,
        account_name: str,
        display_name: str | None,
        iban: str | None,
        account_type: str | None,
        value: Decimal | None,
        unit: str | None,
        available_cash_value: Decimal | None,
        available_cash_unit: str | None,
    ) -> None:
        """Insert a new balance snapshot. Sets both recorded_at and last_synced_at."""
        now = _now()
        await self._db["account_balances"].insert_one({
            "account_id": account_id,
            "account_name": account_name,
            "display_name": display_name,
            "iban": iban,
            "account_type": account_type,
            "balance": {
                "value": _decimal_to_str(value),
                "unit": unit,
            },
            "available_cash_amount": {
                "value": _decimal_to_str(available_cash_value),
                "unit": available_cash_unit,
            },
            "recorded_at": now,
            "last_synced_at": now,
        })

    async def touch_balance_last_synced(self, account_id: str) -> None:
        """Update last_synced_at on the latest balance doc without inserting a new one."""
        doc = await self._db["account_balances"].find_one(
            {"account_id": account_id},
            sort=[("recorded_at", DESCENDING)],
        )
        if doc:
            await self._db["account_balances"].update_one(
                {"_id": doc["_id"]},
                {"$set": {"last_synced_at": _now()}},
            )

    # ------------------------------------------------------------------
    # depot_snapshots — insert-only; one document = entire depot state
    # ------------------------------------------------------------------

    async def get_latest_depot_snapshot(self, depot_id: str) -> dict | None:
        """Return the most recently inserted snapshot for a depot."""
        return await self._db["depot_snapshots"].find_one(
            {"depot_id": depot_id},
            sort=[("recorded_at", DESCENDING)],
        )

    async def insert_depot_snapshot(
        self,
        depot_id: str,
        account_name: str,
        display_name: str | None,
        positions: list[dict],
    ) -> None:
        """
        Insert a new depot snapshot containing all current positions.

        Each position dict should carry:
          position_id, wkn, isin, instrument_name,
          quantity  : {value: str, unit: str},
          current_value : {value: str, unit: str},
                    average_purchase_price: {value: str, unit: str},
                    purchase_price_at_entry: {value: str, unit: str}
        """
        now = _now()
        await self._db["depot_snapshots"].insert_one({
            "depot_id": depot_id,
            "account_name": account_name,
            "display_name": display_name,
            "positions": positions,
            "recorded_at": now,
            "last_synced_at": now,
        })

    async def touch_depot_last_synced(self, depot_id: str) -> None:
        """Update last_synced_at on the latest snapshot without inserting a new one."""
        doc = await self._db["depot_snapshots"].find_one(
            {"depot_id": depot_id},
            sort=[("recorded_at", DESCENDING)],
        )
        if doc:
            await self._db["depot_snapshots"].update_one(
                {"_id": doc["_id"]},
                {"$set": {"last_synced_at": _now()}},
            )

    # ------------------------------------------------------------------
    # transactions — insert-only, keyed by transaction_id
    # ------------------------------------------------------------------

    async def transaction_exists(self, transaction_id: str) -> bool:
        return (
            await self._db["transactions"].count_documents(
                {"transaction_id": transaction_id}, limit=1
            )
            > 0
        )

    async def insert_transaction(
        self,
        transaction_id: str,
        depot_id: str,
        account_name: str,
        display_name: str | None,
        wkn: str | None,
        booking_date: date | None,
        transaction_type: str | None,
        quantity: Decimal | None,
        quantity_unit: str | None,
        execution_price: Decimal | None,
        price_unit: str | None,
    ) -> None:
        if await self.transaction_exists(transaction_id):
            return
        await self._db["transactions"].insert_one({
            "transaction_id": transaction_id,
            "depot_id": depot_id,
            "account_name": account_name,
            "display_name": display_name,
            "wkn": wkn,
            "booking_date": _date_to_datetime(booking_date),
            "transaction_type": transaction_type,
            "quantity": _decimal_to_str(quantity),
            "quantity_unit": quantity_unit,
            "execution_price": _decimal_to_str(execution_price),
            "price_unit": price_unit,
            "recorded_at": _now(),
        })
