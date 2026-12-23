"""Unit tests for SyncService — all external dependencies are mocked."""

from datetime import UTC, date
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

from comdirect_api.models.orders import Order, Orders
from functions.sync.mongo_repo import MongoRepo, _date_to_datetime, _decimal_to_str
from functions.sync.sync_service import SyncService

# ---------------------------------------------------------------------------
# Helpers to build lightweight mock Pydantic-like objects
# ---------------------------------------------------------------------------

def _account_balance(
    account_id: str,
    value: Decimal,
    unit: str = "EUR",
    iban: str = "DE00",
    available_cash_value: Decimal | None = None,
):
    account = MagicMock()
    account.account_id = account_id
    account.iban = iban
    account.account_type.text = "Girokonto"

    balance = MagicMock()
    balance.value = value
    balance.unit = unit

    ab = MagicMock()
    ab.account = account
    ab.balance = balance
    ab.available_cash_amount.value = (
        value if available_cash_value is None else available_cash_value
    )
    ab.available_cash_amount.unit = unit
    return ab


def _position(
    position_id: str,
    wkn: str,
    quantity: Decimal,
    current_value: Decimal,
    purchase_price: Decimal = Decimal("1.00"),
    current_price: Decimal = Decimal("1.00"),
    isin: str = "DE000TEST001",
    instrument_name: str = "Test Instrument",
):
    pos = MagicMock()
    pos.position_id = position_id
    pos.wkn = wkn
    pos.quantity.value = quantity
    pos.quantity.unit = "XXX"
    pos.current_value.value = current_value
    pos.current_value.unit = "EUR"
    pos.purchase_price.value = purchase_price
    pos.purchase_price.unit = "EUR"
    pos.current_price.price.value = current_price
    pos.current_price.price.unit = "EUR"
    pos.current_price.price_datetime = "2026-03-15T22:00:00"
    pos.instrument.name = instrument_name
    pos.instrument.isin = isin
    return pos


def _transaction(
    transaction_id: str,
    wkn: str = "A1B2C3",
    quantity: Decimal = Decimal("1000"),
    execution_price: Decimal = Decimal("5.00"),
    booking_date: date = date(2026, 3, 1),
    transaction_type: str = "BUY",
):
    txn = MagicMock()
    txn.transaction_id = transaction_id
    txn.quantity.value = quantity
    txn.quantity.unit = "XXX"
    txn.execution_price.value = execution_price
    txn.execution_price.unit = "EUR"
    txn.booking_date = booking_date
    txn.transaction_type = transaction_type
    txn.instrument.wkn = wkn
    return txn


# ---------------------------------------------------------------------------
# sync_account_balances
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_sync_balances_new_account_inserts():
    """First sync for an account — no existing doc — should insert."""
    client = AsyncMock()
    repo = AsyncMock()

    ab = _account_balance("ACC1", Decimal("100.00"))
    client.get_account_balances.return_value = MagicMock(values=[ab])
    repo.get_latest_balance.return_value = None  # no existing doc

    service = SyncService(client, repo, account_name="TEST")
    result = await service.sync_account_balances()

    repo.insert_balance.assert_called_once_with(
        account_id="ACC1",
        account_name="TEST",
        display_name=None,
        iban="DE00",
        account_type="Girokonto",
        value=Decimal("100.00"),
        unit="EUR",
        available_cash_value=Decimal("100.00"),
        available_cash_unit="EUR",
    )
    repo.touch_balance_last_synced.assert_not_called()
    assert result == {"inserted": 1, "touched": 0}


@pytest.mark.asyncio
async def test_sync_balances_unchanged_touches():
    """Balance unchanged — should only touch last_synced_at, not insert."""
    client = AsyncMock()
    repo = AsyncMock()

    ab = _account_balance("ACC1", Decimal("100.00"))
    client.get_account_balances.return_value = MagicMock(values=[ab])
    repo.get_latest_balance.return_value = {
        "balance": {"value": "100.00"},
        "available_cash_amount": {"value": "100.00", "unit": "EUR"},
    }

    service = SyncService(client, repo, account_name="TEST")
    result = await service.sync_account_balances()

    repo.insert_balance.assert_not_called()
    repo.touch_balance_last_synced.assert_called_once_with("ACC1")
    assert result == {"inserted": 0, "touched": 1}


@pytest.mark.asyncio
async def test_sync_balances_changed_inserts():
    """Balance changed — should insert a new snapshot."""
    client = AsyncMock()
    repo = AsyncMock()

    ab = _account_balance("ACC1", Decimal("200.00"))
    client.get_account_balances.return_value = MagicMock(values=[ab])
    repo.get_latest_balance.return_value = {
        "balance": {"value": "100.00"},
        "available_cash_amount": {"value": "200.00", "unit": "EUR"},
    }

    service = SyncService(client, repo, account_name="TEST")
    result = await service.sync_account_balances()

    repo.insert_balance.assert_called_once()
    repo.touch_balance_last_synced.assert_not_called()
    assert result == {"inserted": 1, "touched": 0}


@pytest.mark.asyncio
async def test_sync_balances_multiple_accounts():
    """Multiple accounts: one changed, one unchanged."""
    client = AsyncMock()
    repo = AsyncMock()

    ab1 = _account_balance("ACC1", Decimal("100.00"))
    ab2 = _account_balance("ACC2", Decimal("500.00"))
    client.get_account_balances.return_value = MagicMock(values=[ab1, ab2])

    repo.get_latest_balance.side_effect = lambda acc_id: (
        {
            "balance": {"value": "100.00"},
            "available_cash_amount": {"value": "100.00", "unit": "EUR"},
        } if acc_id == "ACC1"
        else None
    )

    service = SyncService(client, repo, account_name="TEST")
    result = await service.sync_account_balances()

    assert result == {"inserted": 1, "touched": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize("available_cash", ["153360.47", "10000.00", "0.00"])
async def test_sync_balances_available_cash_only_change_inserts(available_cash):
    client = AsyncMock()
    repo = AsyncMock()
    balance = _account_balance(
        "ACC1", Decimal("61817.47"), available_cash_value=Decimal(available_cash)
    )
    client.get_account_balances.return_value = MagicMock(values=[balance])
    repo.get_latest_balance.return_value = {
        "balance": {"value": "61817.47"},
        "available_cash_amount": {"value": "61817.47", "unit": "EUR"},
    }

    result = await SyncService(client, repo, account_name="TEST").sync_account_balances()

    assert result == {"inserted": 1, "touched": 0}
    repo.touch_balance_last_synced.assert_not_called()
    repo.insert_balance.assert_called_once()
    assert repo.insert_balance.call_args.kwargs["available_cash_value"] == Decimal(available_cash)
    assert repo.insert_balance.call_args.kwargs["available_cash_unit"] == "EUR"


@pytest.mark.asyncio
async def test_sync_balances_legacy_snapshot_inserts():
    client = AsyncMock()
    repo = AsyncMock()
    client.get_account_balances.return_value = MagicMock(
        values=[_account_balance("ACC1", Decimal("100.00"))]
    )
    repo.get_latest_balance.return_value = {"balance": {"value": "100.00"}}

    result = await SyncService(client, repo, account_name="TEST").sync_account_balances()

    assert result == {"inserted": 1, "touched": 0}
    repo.insert_balance.assert_called_once()
    repo.touch_balance_last_synced.assert_not_called()


@pytest.mark.asyncio
async def test_insert_balance_stores_available_cash():
    repo = MongoRepo.__new__(MongoRepo)
    collection = AsyncMock()
    repo._db = {"account_balances": collection}

    await repo.insert_balance(
        account_id="ACC1",
        account_name="TEST",
        display_name=None,
        iban="DE00",
        account_type="Verrechnungskonto",
        value=Decimal("61817.47"),
        unit="EUR",
        available_cash_value=Decimal("153360.47"),
        available_cash_unit="EUR",
    )

    collection.insert_one.assert_awaited_once()
    document = collection.insert_one.call_args.args[0]
    assert document["balance"] == {"value": "61817.47", "unit": "EUR"}
    assert document["available_cash_amount"] == {"value": "153360.47", "unit": "EUR"}
    assert document["recorded_at"] == document["last_synced_at"]


# ---------------------------------------------------------------------------
# sync_depot_positions (snapshot design)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_sync_positions_no_snapshot_inserts():
    """No existing snapshot — should insert a new one with all position fields."""
    client = AsyncMock()
    repo = AsyncMock()

    pos = _position("POS1", "A1B2C3", Decimal("1000"), Decimal("5000.00"),
                    current_price=Decimal("5.00"))
    client.get_depot_positions.return_value = MagicMock(values=[pos])
    repo.get_latest_depot_snapshot.return_value = None

    service = SyncService(client, repo, account_name="TEST")
    result = await service.sync_depot_positions("DEPOT1")

    repo.insert_depot_snapshot.assert_called_once()
    repo.touch_depot_last_synced.assert_not_called()
    assert result == {"inserted": 1, "touched": 0}

    # Verify snapshot contents include current_price alongside current_value
    call_kwargs = repo.insert_depot_snapshot.call_args.kwargs
    assert call_kwargs["depot_id"] == "DEPOT1"
    assert call_kwargs["account_name"] == "TEST"
    positions = call_kwargs["positions"]
    assert len(positions) == 1
    p = positions[0]
    assert p["position_id"] == "POS1"
    assert p["quantity"] == {"value": "1000", "unit": "XXX"}
    assert p["current_price"]["value"] == "5.00"
    assert p["current_price"]["unit"] == "EUR"
    assert p["current_price"]["price_datetime"] == "2026-03-15T22:00:00"
    assert p["current_value"] == {"value": "5000.00", "unit": "EUR"}
    assert p["average_purchase_price"] == {"value": "1.00", "unit": "EUR"}
    assert p["held_since_date"] is None
    assert p["purchase_price_at_entry"] == {"value": None, "unit": None}


@pytest.mark.asyncio
async def test_sync_positions_derives_held_since_and_entry_buy_price():
    """Derive held_since_date and purchase_price_at_entry from transaction history."""
    client = AsyncMock()
    repo = AsyncMock()

    pos = _position("POS1", "A1B2C3", Decimal("50"), Decimal("5000.00"))
    client.get_depot_positions.return_value = MagicMock(values=[pos])
    repo.get_latest_depot_snapshot.return_value = None

    buy_old = _transaction(
        "TXN1",
        wkn="A1B2C3",
        quantity=Decimal("30"),
        execution_price=Decimal("10.00"),
        booking_date=date(2026, 1, 10),
        transaction_type="BUY",
    )
    sell = _transaction(
        "TXN2",
        wkn="A1B2C3",
        quantity=Decimal("30"),
        execution_price=Decimal("11.00"),
        booking_date=date(2026, 2, 10),
        transaction_type="SELL",
    )
    buy_entry = _transaction(
        "TXN3",
        wkn="A1B2C3",
        quantity=Decimal("50"),
        execution_price=Decimal("12.34"),
        booking_date=date(2026, 3, 10),
        transaction_type="BUY",
    )
    depot_transactions = MagicMock(values=[buy_old, sell, buy_entry])

    service = SyncService(client, repo, account_name="TEST")
    result = await service.sync_depot_positions(
        "DEPOT1",
        depot_transactions=depot_transactions,
    )

    assert result == {"inserted": 1, "touched": 0}

    call_kwargs = repo.insert_depot_snapshot.call_args.kwargs
    p = call_kwargs["positions"][0]
    assert p["held_since_date"] == "2026-03-10"
    assert p["purchase_price_at_entry"] == {"value": "12.34", "unit": "EUR"}


@pytest.mark.asyncio
async def test_sync_positions_entry_unknown_without_sufficient_history():
    """If lookback does not reach the entry, leave held_since/entry price empty."""
    client = AsyncMock()
    repo = AsyncMock()

    pos = _position("POS1", "A1B2C3", Decimal("100"), Decimal("5000.00"))
    client.get_depot_positions.return_value = MagicMock(values=[pos])
    repo.get_latest_depot_snapshot.return_value = None

    # Only a partial sell in the available window; no identifiable entry BUY.
    sell = _transaction(
        "TXN2",
        wkn="A1B2C3",
        quantity=Decimal("20"),
        execution_price=Decimal("11.00"),
        booking_date=date(2026, 2, 10),
        transaction_type="SELL",
    )
    depot_transactions = MagicMock(values=[sell])

    service = SyncService(client, repo, account_name="TEST")
    result = await service.sync_depot_positions(
        "DEPOT1",
        depot_transactions=depot_transactions,
    )

    assert result == {"inserted": 1, "touched": 0}
    call_kwargs = repo.insert_depot_snapshot.call_args.kwargs
    p = call_kwargs["positions"][0]
    assert p["held_since_date"] is None
    assert p["purchase_price_at_entry"] == {"value": None, "unit": None}


@pytest.mark.asyncio
async def test_sync_positions_unchanged_touches():
    """Depot composition unchanged — should only touch last_synced_at."""
    client = AsyncMock()
    repo = AsyncMock()

    pos = _position("POS1", "A1B2C3", Decimal("1000"), Decimal("6000.00"))
    client.get_depot_positions.return_value = MagicMock(values=[pos])
    repo.get_latest_depot_snapshot.return_value = {
        "positions": [{"position_id": "POS1", "quantity": {"value": "1000"}}]
    }

    service = SyncService(client, repo, account_name="TEST")
    result = await service.sync_depot_positions("DEPOT1")

    repo.insert_depot_snapshot.assert_not_called()
    repo.touch_depot_last_synced.assert_called_once_with("DEPOT1")
    assert result == {"inserted": 0, "touched": 1}


@pytest.mark.asyncio
async def test_sync_positions_inserts_when_held_since_backfills_late():
    """Late-arriving transactions should trigger a new snapshot with held_since_date."""
    client = AsyncMock()
    repo = AsyncMock()

    pos = _position("POS1", "A1B2C3", Decimal("50"), Decimal("5000.00"))
    client.get_depot_positions.return_value = MagicMock(values=[pos])
    repo.get_latest_depot_snapshot.return_value = {
        "positions": [
            {
                "position_id": "POS1",
                "quantity": {"value": "50", "unit": "XXX"},
                "held_since_date": None,
                "purchase_price_at_entry": {"value": None, "unit": None},
            }
        ]
    }

    buy_entry = _transaction(
        "TXN3",
        wkn="A1B2C3",
        quantity=Decimal("50"),
        execution_price=Decimal("12.34"),
        booking_date=date(2026, 3, 10),
        transaction_type="BUY",
    )
    depot_transactions = MagicMock(values=[buy_entry])

    service = SyncService(client, repo, account_name="TEST")
    result = await service.sync_depot_positions(
        "DEPOT1",
        depot_transactions=depot_transactions,
    )

    assert result == {"inserted": 1, "touched": 0}
    call_kwargs = repo.insert_depot_snapshot.call_args.kwargs
    p = call_kwargs["positions"][0]
    assert p["held_since_date"] == "2026-03-10"
    assert p["purchase_price_at_entry"] == {"value": "12.34", "unit": "EUR"}


@pytest.mark.asyncio
async def test_sync_positions_preserves_entry_metadata_when_derivation_missing():
    """Do not regress held_since/entry price to null when quantity is unchanged."""
    client = AsyncMock()
    repo = AsyncMock()

    pos = _position("POS1", "A1B2C3", Decimal("50"), Decimal("5000.00"))
    client.get_depot_positions.return_value = MagicMock(values=[pos])
    repo.get_latest_depot_snapshot.return_value = {
        "positions": [
            {
                "position_id": "POS1",
                "quantity": {"value": "50", "unit": "XXX"},
                "held_since_date": "2026-03-10",
                "purchase_price_at_entry": {"value": "12.34", "unit": "EUR"},
            }
        ]
    }

    # Only non-entry history in window; derivation would otherwise return None.
    sell = _transaction(
        "TXN2",
        wkn="A1B2C3",
        quantity=Decimal("20"),
        execution_price=Decimal("11.00"),
        booking_date=date(2026, 7, 30),
        transaction_type="SELL",
    )
    depot_transactions = MagicMock(values=[sell])

    service = SyncService(client, repo, account_name="TEST")
    result = await service.sync_depot_positions(
        "DEPOT1",
        depot_transactions=depot_transactions,
    )

    repo.insert_depot_snapshot.assert_not_called()
    repo.touch_depot_last_synced.assert_called_once_with("DEPOT1")
    assert result == {"inserted": 0, "touched": 1}


@pytest.mark.asyncio
async def test_sync_positions_quantity_changed_inserts():
    """Quantity changed — should insert a new snapshot."""
    client = AsyncMock()
    repo = AsyncMock()

    pos = _position("POS1", "A1B2C3", Decimal("2000"), Decimal("10000.00"))
    client.get_depot_positions.return_value = MagicMock(values=[pos])
    repo.get_latest_depot_snapshot.return_value = {
        "positions": [{"position_id": "POS1", "quantity": {"value": "1000"}}]
    }

    service = SyncService(client, repo, account_name="TEST")
    result = await service.sync_depot_positions("DEPOT1")

    repo.insert_depot_snapshot.assert_called_once()
    repo.touch_depot_last_synced.assert_not_called()
    assert result == {"inserted": 1, "touched": 0}


@pytest.mark.asyncio
async def test_sync_positions_new_position_inserts():
    """New position appeared — should insert a new snapshot."""
    client = AsyncMock()
    repo = AsyncMock()

    pos1 = _position("POS1", "A1B2C3", Decimal("1000"), Decimal("5000.00"))
    pos2 = _position("POS2", "X9Y8Z7", Decimal("500"), Decimal("2000.00"))
    client.get_depot_positions.return_value = MagicMock(values=[pos1, pos2])
    repo.get_latest_depot_snapshot.return_value = {
        "positions": [{"position_id": "POS1", "quantity": {"value": "1000"}}]
    }

    service = SyncService(client, repo, account_name="TEST")
    result = await service.sync_depot_positions("DEPOT1")

    repo.insert_depot_snapshot.assert_called_once()
    assert result == {"inserted": 1, "touched": 0}


@pytest.mark.asyncio
async def test_sync_positions_sold_position_inserts():
    """Position sold (gone from API response) — should insert a new snapshot."""
    client = AsyncMock()
    repo = AsyncMock()

    # API now returns only POS1; POS2 was previously in snapshot (fully sold)
    pos1 = _position("POS1", "A1B2C3", Decimal("1000"), Decimal("5000.00"))
    client.get_depot_positions.return_value = MagicMock(values=[pos1])
    repo.get_latest_depot_snapshot.return_value = {
        "positions": [
            {"position_id": "POS1", "quantity": {"value": "1000"}},
            {"position_id": "POS2", "quantity": {"value": "500"}},
        ]
    }

    service = SyncService(client, repo, account_name="TEST")
    result = await service.sync_depot_positions("DEPOT1")

    repo.insert_depot_snapshot.assert_called_once()
    assert result == {"inserted": 1, "touched": 0}


# ---------------------------------------------------------------------------
# sync_depot_transactions
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_sync_transactions_new_inserts():
    """New transaction not yet in DB — should insert."""
    client = AsyncMock()
    repo = AsyncMock()

    txn = _transaction("TXN1")
    client.get_depot_transactions.return_value = MagicMock(
        values=[txn], paging={"index": 0, "matches": 1}
    )
    repo.transaction_exists.return_value = False

    service = SyncService(client, repo, account_name="TEST")
    result = await service.sync_depot_transactions("DEPOT1")

    repo.insert_transaction.assert_called_once()
    assert result == {"inserted": 1, "skipped": 0}


@pytest.mark.asyncio
async def test_sync_transactions_existing_skipped():
    """Transaction already in DB — should skip."""
    client = AsyncMock()
    repo = AsyncMock()

    txn = _transaction("TXN1")
    client.get_depot_transactions.return_value = MagicMock(
        values=[txn], paging={"index": 0, "matches": 1}
    )
    repo.transaction_exists.return_value = True

    service = SyncService(client, repo, account_name="TEST")
    result = await service.sync_depot_transactions("DEPOT1")

    repo.insert_transaction.assert_not_called()
    assert result == {"inserted": 0, "skipped": 1}


@pytest.mark.asyncio
async def test_sync_transactions_mixed():
    """One new, one existing — insert one, skip one."""
    client = AsyncMock()
    repo = AsyncMock()

    txn1 = _transaction("TXN1")
    txn2 = _transaction("TXN2")
    client.get_depot_transactions.return_value = MagicMock(
        values=[txn1, txn2], paging={"index": 0, "matches": 2}
    )
    repo.transaction_exists.side_effect = lambda txn_id: txn_id == "TXN2"

    service = SyncService(client, repo, account_name="TEST")
    result = await service.sync_depot_transactions("DEPOT1")

    assert result == {"inserted": 1, "skipped": 1}


@pytest.mark.asyncio
async def test_fetch_depot_transactions_follows_paging():
    """More matches than one page — all pages are fetched and merged."""
    client = AsyncMock()
    repo = AsyncMock()

    page1 = MagicMock(values=[_transaction("TXN1")], paging={"index": 0, "matches": 2})
    page2 = MagicMock(values=[_transaction("TXN2")], paging={"index": 1, "matches": 2})
    client.get_depot_transactions.side_effect = [page1, page2]

    service = SyncService(client, repo, account_name="TEST")
    result = await service._fetch_depot_transactions_with_retry("DEPOT1", "2025-01-01")

    assert [t.transaction_id for t in result.values] == ["TXN1", "TXN2"]
    assert client.get_depot_transactions.call_args_list[1].kwargs["paging_first"] == 1


# ---------------------------------------------------------------------------
# helpers in mongo_repo (pure functions, no DB needed)
# ---------------------------------------------------------------------------


def test_decimal_to_str_none():
    assert _decimal_to_str(None) is None


def test_decimal_to_str_value():
    assert _decimal_to_str(Decimal("123.45")) == "123.45"


def test_date_to_datetime_none():
    assert _date_to_datetime(None) is None


def test_date_to_datetime_converts_to_midnight_utc():
    result = _date_to_datetime(date(2026, 3, 15))
    assert result.year == 2026
    assert result.month == 3
    assert result.day == 15
    assert result.hour == 0
    assert result.minute == 0
    assert result.tzinfo == UTC


def _order(order_id="ORDER1", **changes):
    data = {
        "orderId": order_id,
        "depotId": "DEPOT1",
        "orderStatus": "OPEN",
        "orderType": "LIMIT",
        "side": "BUY",
        "instrument": {"isin": "DE000A1C34X7", "wkn": "A1C34X"},
        "quantity": {"value": "10", "unit": "XXC"},
        "executedQuantity": {"value": "0", "unit": "XXC"},
        "openQuantity": {"value": "10", "unit": "XXC"},
    }
    data.update(changes)
    return data


def _orders(*values, matches=None, index=0):
    return Orders(paging={"index": index, "matches": len(values) if matches is None else matches},
                  values=list(values))


@pytest.mark.asyncio
async def test_order_snapshot_empty_is_complete():
    client, repo = AsyncMock(), AsyncMock()
    client.get_depot_orders.return_value = _orders()
    repo.start_order_snapshot.return_value = "attempt"

    result = await SyncService(client, repo, "test").sync_depot_orders("DEPOT1", "ACC1")

    assert result == {"status": "complete", "order_count": 0}
    client.get_depot_orders.assert_awaited_once_with(depot_id="DEPOT1", with_attr="instrument")
    repo.start_order_snapshot.assert_awaited_once_with("test", None, "ACC1", "DEPOT1", None)
    repo.finish_order_snapshot.assert_awaited_once_with("attempt", "complete", [], None)


@pytest.mark.asyncio
async def test_order_snapshot_preserves_split_orders_and_partial_fills():
    client, repo = AsyncMock(), AsyncMock()
    partial = _order(
        "ORDER2",
        orderStatus="PARTIALLY_EXECUTED",
        executedQuantity={"value": "3", "unit": "XXC"},
        openQuantity={"value": "7", "unit": "XXC"},
    )
    terminal = _order(
        "ORDER3", orderStatus="EXECUTED", openQuantity={"value": "0", "unit": "XXC"}
    )
    client.get_depot_orders.return_value = _orders(_order(), partial, terminal)
    repo.start_order_snapshot.return_value = "attempt"

    await SyncService(client, repo, "test").sync_depot_orders("DEPOT1", "ACC1")

    snapshot = repo.finish_order_snapshot.await_args.args[2]
    assert [order["order_id"] for order in snapshot] == ["ORDER1", "ORDER2"]
    assert snapshot[1] == {
        "order_id": "ORDER2",
        "status": "PARTIALLY_EXECUTED",
        "side": "BUY",
        "isin": "DE000A1C34X7",
        "wkn": "A1C34X",
        "requested_quantity": {"value": "10", "unit": "XXC"},
        "executed_quantity": {"value": "3", "unit": "XXC"},
        "open_quantity": {"value": "7", "unit": "XXC"},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        _orders(_order(), matches=2),
        _orders(_order(), index=1),
        Orders(paging={"index": 0, "matches": 0}),
        Orders(values=[]),
        _orders(_order(orderStatus="UNKNOWN")),
        _orders(_order(orderStatus="NEW_STATUS")),
        _orders(_order(order_id="")),
        _orders(_order(), _order()),
        _orders(_order(instrument=None, instrumentId="uuid")),
        _orders(_order(instrument={"isin": " "}, instrumentId="uuid")),
        _orders(_order(executedQuantity=None)),
        _orders(_order(orderStatus="PARTIALLY_EXECUTED")),
        _orders(_order(orderStatus="OPEN", executedQuantity={"value": "1", "unit": "XXC"})),
        _orders(_order(orderStatus="EXECUTED")),
        _orders(_order(orderType="ONE_CANCELS_OTHER")),
        _orders(_order(subOrders=[_order("LEG")])),
    ],
)
async def test_order_snapshot_rejects_incomplete_or_ambiguous_responses(response):
    client, repo = AsyncMock(), AsyncMock()
    client.get_depot_orders.return_value = response
    repo.start_order_snapshot.return_value = "attempt"

    with pytest.raises(ValueError):
        await SyncService(client, repo, "test").sync_depot_orders("DEPOT1", "ACC1")

    repo.finish_order_snapshot.assert_awaited_once_with(
        "attempt", "failed", None, "order_sync_failed"
    )


@pytest.mark.asyncio
async def test_order_snapshot_records_request_and_missing_account_failures():
    client, repo = AsyncMock(), AsyncMock()
    repo.start_order_snapshot.return_value = "attempt"
    client.get_depot_orders.side_effect = RuntimeError("request failed")
    service = SyncService(client, repo, "test")

    with pytest.raises(RuntimeError, match="request failed"):
        await service.sync_depot_orders("DEPOT1", "ACC1")
    with pytest.raises(ValueError, match="settlement account"):
        await service.sync_depot_orders("DEPOT1", None)
    assert repo.finish_order_snapshot.await_count == 2
    assert all(call.args[1:] == ("failed", None, "order_sync_failed")
               for call in repo.finish_order_snapshot.await_args_list)


@pytest.mark.asyncio
async def test_order_snapshot_accepts_recognizable_instrument_id():
    client, repo = AsyncMock(), AsyncMock()
    client.get_depot_orders.return_value = _orders(
        _order(instrument=None, instrumentId="DE000A1C34X7")
    )
    await SyncService(client, repo, "test").sync_depot_orders("DEPOT1", "ACC1")
    order = repo.finish_order_snapshot.await_args.args[2][0]
    assert order["isin"] == "DE000A1C34X7"
    assert order["wkn"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["quantity", "executedQuantity", "openQuantity"])
async def test_order_snapshot_fetches_details_for_missing_list_quantity(missing):
    client, repo = AsyncMock(), AsyncMock()
    client.get_depot_orders.return_value = _orders(_order(**{missing: None}))
    client.get_order.return_value = Order(**_order())
    repo.start_order_snapshot.return_value = "attempt"

    await SyncService(client, repo, "test").sync_depot_orders("DEPOT1", "ACC1")

    client.get_order.assert_awaited_once_with("ORDER1")
    order = repo.finish_order_snapshot.await_args.args[2][0]
    assert order["requested_quantity"] == {"value": "10", "unit": "XXC"}
    assert order["executed_quantity"] == {"value": "0", "unit": "XXC"}
    assert order["open_quantity"] == {"value": "10", "unit": "XXC"}


@pytest.mark.asyncio
async def test_order_snapshot_rejects_missing_detail_quantity_without_guessing():
    client, repo = AsyncMock(), AsyncMock()
    partial = _order(orderStatus="PARTIALLY_EXECUTED", executedQuantity=None)
    client.get_depot_orders.return_value = _orders(partial)
    client.get_order.return_value = Order(**partial)
    repo.start_order_snapshot.return_value = "attempt"

    with pytest.raises(ValueError, match="executed_quantity"):
        await SyncService(client, repo, "test").sync_depot_orders("DEPOT1", "ACC1")

    repo.finish_order_snapshot.assert_awaited_once_with(
        "attempt", "failed", None, "order_sync_failed"
    )


@pytest.mark.asyncio
async def test_order_snapshot_derives_zero_for_documented_unfilled_open_status():
    client, repo = AsyncMock(), AsyncMock()
    unfilled = _order(executedQuantity=None)
    client.get_depot_orders.return_value = _orders(unfilled)
    client.get_order.return_value = Order(**unfilled)

    await SyncService(client, repo, "test").sync_depot_orders("DEPOT1", "ACC1")

    result = repo.finish_order_snapshot.await_args.args[2][0]
    assert result["executed_quantity"] == {"value": "0", "unit": "XXC"}
    assert result["open_quantity"] == {"value": "10", "unit": "XXC"}


@pytest.mark.asyncio
async def test_order_snapshot_does_not_infer_zero_from_malformed_quantity_object():
    client, repo = AsyncMock(), AsyncMock()
    malformed = _order(executedQuantity={"unit": "XXC"})
    client.get_depot_orders.return_value = _orders(malformed)
    client.get_order.return_value = Order(**malformed)

    with pytest.raises(ValueError, match="executed_quantity"):
        await SyncService(client, repo, "test").sync_depot_orders("DEPOT1", "ACC1")

    assert repo.finish_order_snapshot.await_args.args[1] == "failed"


@pytest.mark.asyncio
async def test_order_snapshot_rejects_changed_detail_status():
    client, repo = AsyncMock(), AsyncMock()
    client.get_depot_orders.return_value = _orders(_order(executedQuantity=None))
    client.get_order.return_value = Order(**_order(orderStatus="PENDING"))

    with pytest.raises(ValueError, match="do not match"):
        await SyncService(client, repo, "test").sync_depot_orders("DEPOT1", "ACC1")

    assert repo.finish_order_snapshot.await_args.args[1] == "failed"


@pytest.mark.asyncio
async def test_order_snapshot_mongo_attempt_and_atomic_finalization():
    repo = MongoRepo.__new__(MongoRepo)
    collection = AsyncMock()
    repo._db = {"depot_order_snapshots": collection}
    collection.insert_one.return_value.inserted_id = "attempt"
    collection.update_one.return_value.matched_count = 1

    attempt = await repo.start_order_snapshot("test", None, "ACC1", "DEPOT1")
    await repo.finish_order_snapshot(attempt, "complete", [], None)

    document = collection.insert_one.await_args.args[0]
    assert document["status"] == "in_progress"
    assert document["orders"] is None
    assert document["sync_started_at"].tzinfo == UTC
    query, update = collection.update_one.await_args.args
    assert query == {"_id": "attempt", "status": "in_progress"}
    assert update["$set"]["status"] == "complete"
    assert update["$set"]["orders"] == []
    assert update["$set"]["sync_completed_at"].tzinfo == UTC
    collection.update_one.return_value.matched_count = 0
    with pytest.raises(RuntimeError, match="could not be finalized"):
        await repo.finish_order_snapshot(attempt, "complete", [], None)


@pytest.mark.asyncio
async def test_order_snapshot_surfaces_mongo_finalization_failure():
    client, repo = AsyncMock(), AsyncMock()
    client.get_depot_orders.return_value = _orders()
    repo.finish_order_snapshot.side_effect = RuntimeError("database unavailable")

    with pytest.raises(RuntimeError, match="database unavailable"):
        await SyncService(client, repo, "test").sync_depot_orders("DEPOT1", "ACC1")


@pytest.mark.asyncio
async def test_full_sync_reports_order_failure_after_existing_depot_work():
    client, repo = AsyncMock(), AsyncMock()
    depot = MagicMock(depot_id="DEPOT1", default_settlement_account_id="ACC1")
    client.get_account_depots.return_value = MagicMock(
        values=[depot], paging=MagicMock(index=0, matches=1)
    )
    client.get_account_balances.return_value = MagicMock(values=[])
    client.get_depot_orders.side_effect = RuntimeError("request failed")
    client.get_depot_transactions.return_value = MagicMock(
        values=[], paging={"index": 0, "matches": 0}
    )
    client.get_depot_positions.return_value = MagicMock(values=[])
    repo.get_latest_depot_snapshot.return_value = None

    with pytest.raises(RuntimeError, match="order syncs failed"):
        await SyncService(client, repo, "test").run_full_sync()

    repo.finish_order_snapshot.assert_awaited_once()
    assert repo.finish_order_snapshot.await_args.args[1] == "failed"
    repo.insert_depot_snapshot.assert_awaited_once()


@pytest.mark.asyncio
async def test_full_sync_includes_order_snapshot_result():
    client, repo = AsyncMock(), AsyncMock()
    client.get_account_depots.return_value = MagicMock(
        values=[MagicMock(depot_id="DEPOT1", default_settlement_account_id="ACC1")],
        paging=MagicMock(index=0, matches=1),
    )
    client.get_account_balances.return_value = MagicMock(values=[])
    client.get_depot_orders.return_value = _orders()
    client.get_depot_transactions.return_value = MagicMock(
        values=[], paging={"index": 0, "matches": 0}
    )
    client.get_depot_positions.return_value = MagicMock(values=[])
    repo.get_latest_depot_snapshot.return_value = None

    result = await SyncService(client, repo, "test").run_full_sync()

    assert result["depots"][0]["orders"] == {"status": "complete", "order_count": 0}


@pytest.mark.asyncio
async def test_full_sync_attempts_all_depot_order_books_before_other_depot_work():
    client, repo = AsyncMock(), AsyncMock()
    depots = [
        MagicMock(depot_id="DEPOT1", default_settlement_account_id="ACC1"),
        MagicMock(depot_id="DEPOT2", default_settlement_account_id="ACC2"),
    ]
    client.get_account_depots.return_value = MagicMock(
        values=depots, paging=MagicMock(index=0, matches=2)
    )
    client.get_account_balances.return_value = MagicMock(values=[])
    client.get_depot_orders.return_value = _orders()
    client.get_depot_transactions.side_effect = RuntimeError("transactions failed")

    with pytest.raises(RuntimeError, match="transactions failed"):
        await SyncService(client, repo, "test").run_full_sync()

    assert client.get_depot_orders.await_count == 4
    assert repo.finish_order_snapshot.await_count == 2


@pytest.mark.asyncio
async def test_full_sync_attempts_orders_even_if_balance_sync_fails():
    client, repo = AsyncMock(), AsyncMock()
    client.get_account_balances.side_effect = RuntimeError("balances failed")
    client.get_account_depots.return_value = MagicMock(
        values=[MagicMock(depot_id="DEPOT1", default_settlement_account_id="ACC1")],
        paging=MagicMock(index=0, matches=1),
    )
    client.get_depot_orders.return_value = _orders()

    with pytest.raises(RuntimeError, match="balances failed"):
        await SyncService(client, repo, "test").run_full_sync()

    repo.finish_order_snapshot.assert_awaited_once()
    client.get_depot_transactions.assert_not_awaited()
