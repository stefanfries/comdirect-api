"""Tests for the read-only, fill-aware order feed."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from pymongo.errors import DuplicateKeyError

from comdirect_api.models.base import AmountValue
from comdirect_api.models.orders import Order, Orders
from functions.sync.mongo_repo import MongoRepo
from functions.sync.sync_service import SyncService


def order(order_id="ORDER1", status="PARTIALLY_EXECUTED", executed="3", executions=None):
    return Order(
        orderId=order_id,
        depotId="DEPOT1",
        orderStatus=status,
        orderType="LIMIT",
        side="BUY",
        instrumentId="DE000A1C34X7",
        quantity={"value": "10", "unit": "XXC"},
        executedQuantity={"value": executed, "unit": "XXC"},
        openQuantity={"value": "7" if status == "PARTIALLY_EXECUTED" else "0", "unit": "XXC"},
        executions=executions,
    )


def fill(fill_id="FILL1", quantity="3", timestamp="2026-03-19T11:00:00,000000+01"):
    return {
        "executionId": fill_id,
        "executionStatus": "EXECUTED",
        "executedQuantity": {"value": quantity, "unit": "XXC"},
        "executionPrice": {"value": "2.50", "unit": "EUR"},
        "executionTimestamp": timestamp,
    }


class OrderCollection:
    """Minimal MongoDB behavior for exercising insert and optimistic updates."""

    def __init__(self):
        self.docs = []

    async def find_one(self, query):
        return next((deepcopy(doc) for doc in self.docs
                     if all(doc.get(key) == value for key, value in query.items())), None)

    async def insert_one(self, document):
        key = ("account_name", "depot_id", "order_id")
        if any(all(doc[k] == document[k] for k in key) for doc in self.docs):
            raise DuplicateKeyError("duplicate key")
        self.docs.append({"_id": len(self.docs) + 1, **deepcopy(document)})

    async def update_one(self, query, update):
        for doc in self.docs:
            if all(doc.get(key) == value for key, value in query.items()):
                doc.update(deepcopy(update["$set"]))
                doc["revision"] += update["$inc"]["revision"]
                return MagicMock(matched_count=1)
        return MagicMock(matched_count=0)


def repository():
    repo = MongoRepo.__new__(MongoRepo)
    repo._db = {"depot_orders": OrderCollection()}
    return repo


def document(detail, listed=None):
    return SyncService._order_fill_document(detail, listed or detail, "test", None, "DEPOT1")


@pytest.mark.asyncio
async def test_order_upsert_refreshes_and_preserves_known_fills():
    repo = repository()
    start = datetime(2026, 3, 19, tzinfo=UTC)
    detail = order(executions=[fill()])
    assert await repo.upsert_depot_order(document(detail), start, "01") == ("inserted", True)
    assert await repo.upsert_depot_order(
        document(detail), start + timedelta(seconds=1), "02"
    ) == ("unchanged", True)

    added = order(executed="5", executions=[fill(), fill("FILL2", "2")])
    assert await repo.upsert_depot_order(
        document(added), start + timedelta(seconds=2), "03"
    ) == ("updated", True)
    stored = repo._db["depot_orders"].docs[0]
    assert len(stored["executions"]) == 2
    assert stored["executions"][0]["execution_price"] == {"value": "2.50", "unit": "EUR"}
    assert stored["executions"][0]["fees"] is None
    assert stored["executed_quantity"]["value"] == "5"
    successful = stored["last_synced_at"]

    missing = order(status="CANCELLED_USER", executed="5", executions=None)
    assert await repo.upsert_depot_order(
        document(missing), start + timedelta(seconds=3), "04"
    ) == ("updated", False)
    stored = repo._db["depot_orders"].docs[0]
    assert len(stored["executions"]) == 2
    assert stored["order_status"] == "CANCELLED_USER"
    assert stored["execution_details_complete"] is False
    assert stored["last_synced_at"] == successful
    assert stored["recorded_at"] <= stored["last_attempted_at"]

    empty = order(status="CANCELLED_USER", executed="0", executions=[])
    assert (await repo.upsert_depot_order(
        document(empty), start + timedelta(seconds=4), "05"
    ))[1] is False
    assert len(repo._db["depot_orders"].docs[0]["executions"]) == 2


@pytest.mark.asyncio
async def test_cancelled_order_missing_executed_quantity_preserves_known_fills():
    repo = repository()
    start = datetime(2026, 3, 19, tzinfo=UTC)
    await repo.upsert_depot_order(document(order(executions=[fill()])), start, "01")
    cancelled = order(status="CANCELLED_USER", executions=[])
    cancelled.executed_quantity = None
    cancelled.open_quantity = None
    cancelled.cancelled_quantity = AmountValue(value=Decimal("7"), unit="XXC")

    outcome, complete = await repo.upsert_depot_order(
        document(cancelled), start + timedelta(seconds=1), "02"
    )

    assert (outcome, complete) == ("updated", False)
    stored = repo._db["depot_orders"].docs[0]
    assert stored["order_status"] == "CANCELLED_USER"
    assert stored["executed_quantity"] is None
    assert [execution["execution_id"] for execution in stored["executions"]] == ["FILL1"]
    assert stored["execution_details_complete"] is False


@pytest.mark.parametrize("status", ["EXECUTED", "SETTLED", "PARTIALLY_EXECUTED"])
def test_missing_executed_quantity_rejected_for_filled_statuses(status):
    detail = order(status=status, executions=[fill()])
    detail.executed_quantity = None

    with pytest.raises(ValueError, match="Missing order or execution amount"):
        document(detail)


def test_cancelled_order_fills_without_aggregate_remain_incomplete():
    cancelled = order(status="CANCELLED_USER", executions=[fill()])
    cancelled.executed_quantity = None
    cancelled.open_quantity = None

    result = document(cancelled)

    assert result["executed_quantity"] is None
    assert result["execution_details_complete"] is False
    assert result["executions"][0]["execution_id"] == "FILL1"


@pytest.mark.asyncio
async def test_order_upsert_separates_depots_and_rejects_stale_updates():
    repo = repository()
    start = datetime(2026, 3, 19, tzinfo=UTC)
    row = document(order(executions=[fill()]))
    await repo.upsert_depot_order(row, start, "02")
    await repo.upsert_depot_order({**row, "depot_id": "DEPOT2"}, start, "02")
    await repo.upsert_depot_order({**row, "account_name": "other"}, start, "02")
    assert len(repo._db["depot_orders"].docs) == 3
    with pytest.raises(ValueError, match="newer order sync"):
        await repo.upsert_depot_order(row, start, "01")


@pytest.mark.asyncio
async def test_order_upsert_refreshes_unfilled_to_terminal():
    repo = repository()
    start = datetime(2026, 3, 19, tzinfo=UTC)
    unfilled = order(status="OPEN", executed="0", executions=[])
    unfilled.open_quantity.value = Decimal("10")
    await repo.upsert_depot_order(document(unfilled), start, "01")
    partial = order(executions=[fill()])
    await repo.upsert_depot_order(document(partial), start + timedelta(seconds=1), "02")
    terminal = order(status="EXECUTED", executed="10", executions=[fill(), fill("FILL2", "7")])
    await repo.upsert_depot_order(document(terminal), start + timedelta(seconds=2), "03")
    assert len(repo._db["depot_orders"].docs) == 1
    stored = repo._db["depot_orders"].docs[0]
    assert stored["order_status"] == "EXECUTED"
    assert [item["execution_id"] for item in stored["executions"]] == ["FILL1", "FILL2"]


@pytest.mark.asyncio
async def test_order_refresh_preserves_execution_number_if_later_omitted():
    repo = repository()
    start = datetime(2026, 3, 19, tzinfo=UTC)
    original = fill()
    original["executionNumber"] = 1
    await repo.upsert_depot_order(document(order(executions=[original])), start, "01")
    await repo.upsert_depot_order(
        document(order(executions=[fill()])), start + timedelta(seconds=1), "02"
    )
    assert repo._db["depot_orders"].docs[0]["executions"][0]["execution_number"] == 1


@pytest.mark.asyncio
async def test_ambiguous_anonymous_fills_are_not_duplicated_or_erased():
    repo = repository()
    start = datetime(2026, 3, 19, tzinfo=UTC)
    anonymous = order(executions=[fill(None)])
    await repo.upsert_depot_order(document(anonymous), start, "01")
    same = await repo.upsert_depot_order(document(anonymous), start + timedelta(seconds=1), "02")
    assert same == ("unchanged", False)
    changed = order(executed="5", executions=[fill(None), fill(None, "2")])
    result = await repo.upsert_depot_order(document(changed), start + timedelta(seconds=2), "03")
    assert result == ("updated", False)
    assert len(repo._db["depot_orders"].docs[0]["executions"]) == 1


@pytest.mark.asyncio
async def test_fill_sync_processes_terminal_and_active_orders_and_reports_counts():
    client, repo = AsyncMock(), AsyncMock()
    active = order(executions=[fill()])
    terminal = order("ORDER2", "EXECUTED", "10", [fill("FILL2", "10")])
    client.get_depot_orders.return_value = Orders(
        paging={"index": 0, "matches": 2}, values=[active, terminal]
    )
    client.get_order.side_effect = [active, terminal]
    repo.start_order_fill_sync.return_value = "attempt"
    repo.upsert_depot_order.return_value = ("inserted", True)

    result = await SyncService(client, repo, "test").sync_depot_order_fills("DEPOT1")

    assert result == {
        "status": "complete", "discovered": 2, "inserted": 2,
        "updated": 0, "unchanged": 0, "failed": 0,
    }
    assert [call.args[0] for call in client.get_order.await_args_list] == ["ORDER1", "ORDER2"]
    repo.finish_order_fill_sync.assert_awaited_once()
    assert repo.finish_order_fill_sync.await_args.args[1] == "complete"


@pytest.mark.asyncio
async def test_fill_sync_detail_failure_does_not_skip_other_orders():
    client, repo = AsyncMock(), AsyncMock()
    first = order()
    second = order("ORDER2", executions=[fill()])
    client.get_depot_orders.return_value = Orders(
        paging={"index": 0, "matches": 2}, values=[first, second]
    )
    client.get_order.side_effect = [RuntimeError("failed"), second]
    repo.upsert_depot_order.return_value = ("inserted", True)
    repo.start_order_fill_sync.return_value = "attempt"

    with pytest.raises(ValueError, match="order details"):
        await SyncService(client, repo, "test").sync_depot_order_fills("DEPOT1")

    assert client.get_order.await_count == 2
    attempt, status, counts, code = repo.finish_order_fill_sync.await_args.args
    assert (attempt, status, code) == ("attempt", "failed", "order_fill_sync_failed")
    assert counts["discovered"] == 2 and counts["inserted"] == 1 and counts["failed"] == 1


@pytest.mark.asyncio
async def test_incomplete_details_do_not_mask_order_request_failure():
    client, repo = AsyncMock(), AsyncMock()
    incomplete = order(executions=None)
    other = order("ORDER2", executions=[fill()])
    client.get_depot_orders.return_value = Orders(
        paging={"index": 0, "matches": 2}, values=[incomplete, other]
    )
    client.get_order.side_effect = [incomplete, RuntimeError("request failed")]
    repo.upsert_depot_order.return_value = ("inserted", False)

    with pytest.raises(ValueError, match="order details"):
        await SyncService(client, repo, "test").sync_depot_order_fills("DEPOT1")

    assert repo.finish_order_fill_sync.await_args.args[1] == "failed"
    assert repo.finish_order_fill_sync.await_args.args[2]["failed"] == 2


@pytest.mark.asyncio
async def test_cancelled_order_missing_executed_quantity_marks_fill_attempt_partial(caplog):
    client = AsyncMock()
    repo = repository()
    attempts = AsyncMock()
    attempts.insert_one.return_value.inserted_id = "attempt"
    attempts.update_one.return_value.matched_count = 1
    repo._db["depot_order_fill_syncs"] = attempts
    cancelled = order(status="CANCELLED_USER", executions=[])
    cancelled.executed_quantity = None
    cancelled.open_quantity = None
    cancelled.cancelled_quantity = AmountValue(value=Decimal("10"), unit="XXC")
    client.get_depot_orders.return_value = Orders(
        paging={"index": 0, "matches": 1}, values=[cancelled]
    )
    client.get_order.return_value = cancelled

    result = await SyncService(client, repo, "test").sync_depot_order_fills("DEPOT1")

    stored = repo._db["depot_orders"].docs[0]
    assert stored["order_status"] == "CANCELLED_USER"
    assert stored["executed_quantity"] is None
    assert stored["execution_details_complete"] is False
    assert result["status"] == "partial" and result["failed"] == 1
    update = attempts.update_one.await_args.args[1]["$set"]
    assert (update["status"], update["error_code"]) == ("partial", "order_fill_incomplete")
    assert "Incomplete execution details for order ORDER1: missing executed quantity" in caplog.text


@pytest.mark.asyncio
async def test_fill_sync_reports_conflict_with_previously_stored_fills(caplog):
    client, repo = AsyncMock(), AsyncMock()
    detail = order(executions=[fill()])
    client.get_depot_orders.return_value = Orders(
        paging={"index": 0, "matches": 1}, values=[detail]
    )
    client.get_order.return_value = detail
    repo.upsert_depot_order.return_value = ("updated", False)

    result = await SyncService(client, repo, "test").sync_depot_order_fills("DEPOT1")

    assert result["status"] == "partial"
    assert "execution history conflicts with previously stored fills" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "executions",
    [None, [], [fill(timestamp=None)], [fill(quantity="2")]],
)
async def test_missing_or_inconsistent_execution_details_are_partial(executions):
    client, repo = AsyncMock(), AsyncMock()
    listed = order()
    client.get_depot_orders.return_value = Orders(
        paging={"index": 0, "matches": 1}, values=[listed]
    )
    client.get_order.return_value = order(executions=executions)
    repo.upsert_depot_order.side_effect = lambda row, *_: (
        "inserted", row["execution_details_complete"]
    )

    result = await SyncService(client, repo, "test").sync_depot_order_fills("DEPOT1")
    assert result["status"] == "partial"
    assert repo.finish_order_fill_sync.await_args.args[1] == "partial"
    assert repo.upsert_depot_order.await_args.args[0]["execution_details_complete"] is False


@pytest.mark.asyncio
async def test_missing_execution_status_is_not_claimed_complete():
    client, repo = AsyncMock(), AsyncMock()
    listed = order()
    no_status = fill()
    del no_status["executionStatus"]
    client.get_depot_orders.return_value = Orders(
        paging={"index": 0, "matches": 1}, values=[listed]
    )
    client.get_order.return_value = order(executions=[no_status])
    repo.upsert_depot_order.side_effect = lambda row, *_: (
        "inserted", row["execution_details_complete"]
    )
    result = await SyncService(client, repo, "test").sync_depot_order_fills("DEPOT1")
    assert result["status"] == "partial"
    row = repo.upsert_depot_order.await_args.args[0]
    assert row["execution_details_complete"] is False
    assert row["executions"][0]["execution_status"] is None


@pytest.mark.asyncio
async def test_truncated_order_list_fails_without_reading_details():
    client, repo = AsyncMock(), AsyncMock()
    client.get_depot_orders.return_value = Orders(
        paging={"index": 0, "matches": 2}, values=[order()]
    )
    with pytest.raises(ValueError, match="Incomplete order-book"):
        await SyncService(client, repo, "test").sync_depot_order_fills("DEPOT1")
    client.get_order.assert_not_awaited()
    assert repo.finish_order_fill_sync.await_args.args[1] == "failed"


@pytest.mark.asyncio
async def test_empty_fill_book_is_a_successful_attempt():
    client, repo = AsyncMock(), AsyncMock()
    client.get_depot_orders.return_value = Orders(paging={"index": 0, "matches": 0}, values=[])
    result = await SyncService(client, repo, "test").sync_depot_order_fills("DEPOT1")
    assert result["status"] == "complete"
    assert result["discovered"] == 0
    client.get_order.assert_not_awaited()


@pytest.mark.asyncio
async def test_fill_sync_resolves_missing_list_quantities_via_details():
    client, repo = AsyncMock(), AsyncMock()
    listed = order(executions=[fill()])
    listed.open_quantity = None
    detail = order(executions=[fill()])
    client.get_depot_orders.return_value = Orders(
        paging={"index": 0, "matches": 1}, values=[listed]
    )
    client.get_order.return_value = detail
    repo.upsert_depot_order.return_value = ("inserted", True)

    result = await SyncService(client, repo, "test").sync_depot_order_fills("DEPOT1")

    assert result["status"] == "complete"
    assert client.get_order.await_count == 2
    assert repo.upsert_depot_order.await_args.args[0]["open_quantity"]["value"] == "7"


@pytest.mark.asyncio
async def test_fill_sync_accepts_open_without_executed_quantity_when_executions_empty():
    client, repo = AsyncMock(), AsyncMock()
    unfilled = order(status="OPEN", executed="0", executions=[])
    unfilled.executed_quantity = None
    unfilled.open_quantity.value = Decimal("10")
    client.get_depot_orders.return_value = Orders(
        paging={"index": 0, "matches": 1}, values=[unfilled]
    )
    client.get_order.return_value = unfilled
    repo.upsert_depot_order.side_effect = lambda row, *_: (
        "inserted", row["execution_details_complete"]
    )

    result = await SyncService(client, repo, "test").sync_depot_order_fills("DEPOT1")

    assert result["status"] == "complete"
    stored = repo.upsert_depot_order.await_args.args[0]
    assert stored["executed_quantity"] == {"value": "0", "unit": "XXC"}
    assert stored["executions"] == []


@pytest.mark.asyncio
async def test_duplicate_execution_ids_are_rejected():
    duplicate = order(executions=[fill(), fill()])
    with pytest.raises(ValueError, match="Duplicate execution identifier"):
        document(duplicate)


@pytest.mark.asyncio
async def test_order_detail_rate_limit_is_retried():
    client, repo = AsyncMock(), AsyncMock()
    request = httpx.Request("GET", "https://example.test/order")
    response = httpx.Response(429, request=request)
    client.get_order.side_effect = [
        httpx.HTTPStatusError("rate limited", request=request, response=response),
        order(executions=[fill()]),
    ]
    with patch("functions.sync.sync_service.asyncio.sleep", new_callable=AsyncMock) as sleep:
        detail = await SyncService(client, repo, "test")._get_order_detail_with_retry("ORDER1")
    assert detail.order_id == "ORDER1"
    sleep.assert_awaited_once_with(2)


@pytest.mark.asyncio
async def test_mongo_initializes_unique_order_and_attempt_indexes():
    repo = MongoRepo.__new__(MongoRepo)
    collections = {
        name: AsyncMock() for name in (
            "account_balances", "depot_snapshots", "depot_order_snapshots",
            "depot_orders", "depot_order_fill_syncs", "transactions", "account_sync_attempts",
        )
    }
    repo._db = collections
    await repo.initialize()
    keys = collections["depot_orders"].create_index.await_args
    assert keys.args[0] == [("account_name", 1), ("depot_id", 1), ("order_id", 1)]
    assert keys.kwargs == {"unique": True}
    collections["depot_order_fill_syncs"].create_index.assert_awaited_once()


@pytest.mark.asyncio
async def test_full_sync_exposes_partial_fills_without_invalidating_order_snapshot():
    client, repo = AsyncMock(), AsyncMock()
    client.get_account_balances.return_value = MagicMock(values=[])
    client.get_account_depots.return_value = MagicMock(
        values=[MagicMock(depot_id="DEPOT1", default_settlement_account_id="ACC1")],
        paging=MagicMock(index=0, matches=1),
    )
    listed = order(executions=[fill()])
    client.get_depot_orders.return_value = Orders(
        paging={"index": 0, "matches": 1}, values=[listed]
    )
    client.get_order.return_value = order(executions=None)
    repo.upsert_depot_order.return_value = ("inserted", False)
    client.get_depot_transactions.return_value = MagicMock(
        values=[], paging={"index": 0, "matches": 0}
    )
    client.get_depot_positions.return_value = MagicMock(values=[])
    repo.get_latest_depot_snapshot.return_value = None

    result = await SyncService(client, repo, "test").run_full_sync()

    assert result["status"] == "partial"
    assert result["depots"][0]["order_fills"]["status"] == "partial"
    assert repo.finish_order_snapshot.await_args.args[1] == "complete"
    assert repo.finish_order_fill_sync.await_args.args[1] == "partial"
    repo.insert_depot_snapshot.assert_awaited_once()
