import asyncio
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from bson import ObjectId
from pydantic import SecretStr

from comdirect_api.models.orders import Order, Orders
from comdirect_api.settings import AccountSettings
from functions.sync.mongo_repo import MongoRepo
from functions.sync.sync_service import SyncService, run_account_syncs


class Collection:
    def __init__(self):
        self.docs = []

    async def insert_one(self, document):
        document = {"_id": ObjectId(), **deepcopy(document)}
        self.docs.append(document)
        return SimpleNamespace(inserted_id=document["_id"])

    async def update_one(self, query, update):
        for doc in self.docs:
            if all(doc.get(key) == value for key, value in query.items()):
                doc.update(deepcopy(update["$set"]))
                return SimpleNamespace(matched_count=1)
        return SimpleNamespace(matched_count=0)


@pytest.fixture
def repo():
    repo = MongoRepo.__new__(MongoRepo)
    repo._db = {name: Collection() for name in (
        "account_sync_attempts", "depot_order_snapshots", "depot_order_fill_syncs"
    )}
    return repo


def account():
    return AccountSettings(zugangsnummer=SecretStr("login"), pin=SecretStr("secret"))


def client(depots=("DEPOT1",)):
    client = AsyncMock()
    client.get_account_depots.return_value = MagicMock(
        values=[MagicMock(depot_id=depot, default_settlement_account_id="ACCOUNT")
                for depot in depots],
        paging=MagicMock(index=0, matches=len(depots)),
    )
    client.get_depot_orders.return_value = Orders(paging={"index": 0, "matches": 0}, values=[])
    return client


@pytest.fixture
def other_steps():
    with (
        patch.object(SyncService, "sync_account_balances", new_callable=AsyncMock),
        patch.object(
            SyncService, "_fetch_depot_transactions_with_retry", new_callable=AsyncMock
        ) as fetch_transactions,
        patch.object(SyncService, "sync_depot_positions", new_callable=AsyncMock),
        patch.object(
            SyncService, "sync_depot_transactions", new_callable=AsyncMock,
            return_value={"inserted": 0, "skipped": 0},
        ),
    ):
        yield fetch_transactions


@pytest.mark.asyncio
async def test_success_records_depots_and_correlates_both_feeds(repo, other_steps):
    broker = client(("DEPOT1", "DEPOT2"))
    with patch("functions.sync.sync_service.ComdirectClient.create", new=AsyncMock(
        return_value=broker
    )):
        await run_account_syncs(repo, {"first": account()}, "2026-01-01")

    attempt = repo._db["account_sync_attempts"].docs[0]
    assert attempt["status"] == "complete"
    assert attempt["depot_ids"] == ["DEPOT1", "DEPOT2"]
    assert attempt["sync_started_at"].tzinfo == UTC
    assert attempt["sync_completed_at"].tzinfo == UTC
    assert attempt["error_code"] is None
    for collection in ("depot_order_snapshots", "depot_order_fill_syncs"):
        feeds = repo._db[collection].docs
        assert {feed["depot_id"] for feed in feeds} == set(attempt["depot_ids"])
        assert all(feed["run_id"] == attempt["_id"] and feed["status"] == "complete"
                   for feed in feeds)
    assert "secret" not in repr(attempt) and "login" not in repr(attempt)


@pytest.mark.asyncio
async def test_incomplete_fills_record_partial_account_and_finish_other_work(repo, other_steps):
    broker = client()
    cancelled = Order(
        orderId="ORDER1", depotId="DEPOT1", orderStatus="CANCELLED_USER", side="BUY",
        quantity={"value": "10", "unit": "XXC"},
        cancelledQuantity={"value": "10", "unit": "XXC"}, executions=[],
    )
    broker.get_depot_orders.return_value = Orders(
        paging={"index": 0, "matches": 1}, values=[cancelled]
    )
    broker.get_order.return_value = cancelled
    with (
        patch("functions.sync.sync_service.ComdirectClient.create", new=AsyncMock(
            return_value=broker
        )),
        patch.object(repo, "upsert_depot_order", new=AsyncMock(return_value=("inserted", False))),
    ):
        result = await run_account_syncs(repo, {"first": account()}, "2026-01-01")

    attempt = repo._db["account_sync_attempts"].docs[0]
    fills = repo._db["depot_order_fill_syncs"].docs[0]
    active = repo._db["depot_order_snapshots"].docs[0]
    assert (attempt["status"], attempt["error_code"]) == ("partial", "order_fill_incomplete")
    assert (fills["status"], fills["error_code"], fills["run_id"]) == (
        "partial", "order_fill_incomplete", attempt["_id"]
    )
    assert fills["counts"]["failed"] == 1
    assert active["status"] == "complete" and active["run_id"] == attempt["_id"]
    assert result["first"]["status"] == "partial"
    other_steps.assert_awaited_once()


@pytest.mark.asyncio
async def test_partial_fills_do_not_mask_later_sync_failure(repo, other_steps):
    broker = client()
    cancelled = Order(
        orderId="ORDER1", depotId="DEPOT1", orderStatus="CANCELLED_USER", side="BUY",
        quantity={"value": "10", "unit": "XXC"},
        cancelledQuantity={"value": "10", "unit": "XXC"}, executions=[],
    )
    broker.get_depot_orders.return_value = Orders(
        paging={"index": 0, "matches": 1}, values=[cancelled]
    )
    broker.get_order.return_value = cancelled
    other_steps.side_effect = RuntimeError("transactions failed")
    with (
        patch("functions.sync.sync_service.ComdirectClient.create", new=AsyncMock(
            return_value=broker
        )),
        patch.object(repo, "upsert_depot_order", new=AsyncMock(return_value=("inserted", False))),
    ):
        with pytest.raises(RuntimeError, match="transactions failed"):
            await run_account_syncs(repo, {"first": account()}, "2026-01-01")

    attempt = repo._db["account_sync_attempts"].docs[0]
    assert (attempt["status"], attempt["error_code"]) == ("failed", "sync_failed")
    assert repo._db["depot_order_fill_syncs"].docs[0]["status"] == "partial"


@pytest.mark.asyncio
async def test_auth_failure_marks_all_selected_before_any_broker_work(repo):
    async def fail_auth(**kwargs):
        assert len(repo._db["account_sync_attempts"].docs) == 2
        raise ValueError("sensitive credential or TAN")

    with patch("functions.sync.sync_service.ComdirectClient.create", new=fail_auth):
        with pytest.raises(ValueError):
            await run_account_syncs(repo, {"first": account(), "second": account()}, "date")
    attempts = repo._db["account_sync_attempts"].docs
    assert [(a["status"], a["error_code"]) for a in attempts] == [
        ("failed", "authentication_failed"), ("failed", "sync_aborted")
    ]
    assert all(a["depot_ids"] is None and a["sync_completed_at"] for a in attempts)
    assert "sensitive" not in repr(attempts)


@pytest.mark.asyncio
async def test_attempt_insert_failure_prevents_authentication(repo):
    with (
        patch.object(repo, "start_account_sync", new=AsyncMock(
            side_effect=RuntimeError("database unavailable")
        )),
        patch("functions.sync.sync_service.ComdirectClient.create", new=AsyncMock()) as create,
    ):
        with pytest.raises(RuntimeError, match="database unavailable"):
            await run_account_syncs(repo, {"first": account()}, "date")
    create.assert_not_awaited()
    assert repo._db["account_sync_attempts"].docs == []


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["discovery", "feed", "other"])
async def test_failure_after_auth_does_not_complete(repo, other_steps, failure):
    broker = client()
    if failure == "discovery":
        broker.get_account_depots.side_effect = ValueError("private error")
    elif failure == "feed":
        broker.get_depot_orders.side_effect = ValueError("private error")
    else:
        other_steps.side_effect = ValueError("private error")
    with patch("functions.sync.sync_service.ComdirectClient.create", new=AsyncMock(
        return_value=broker
    )):
        with pytest.raises(Exception):
            await run_account_syncs(repo, {"first": account()}, "date")
    attempt = repo._db["account_sync_attempts"].docs[0]
    assert attempt["status"] == "failed"
    assert attempt["error_code"] == "sync_failed"
    assert attempt["depot_ids"] == (None if failure == "discovery" else ["DEPOT1"])
    assert attempt["sync_completed_at"] is not None
    assert "private" not in repr(attempt)
    if failure == "feed":
        for collection in ("depot_order_snapshots", "depot_order_fill_syncs"):
            feed = repo._db[collection].docs[0]
            assert feed["run_id"] == attempt["_id"]
            assert feed["status"] == "failed"


@pytest.mark.asyncio
async def test_interrupted_sync_remains_in_progress(repo, other_steps):
    broker = client()
    entered = asyncio.Event()

    async def interrupted():
        entered.set()
        await asyncio.Event().wait()

    broker.get_account_depots.side_effect = interrupted
    with patch("functions.sync.sync_service.ComdirectClient.create", new=AsyncMock(
        return_value=broker
    )):
        task = asyncio.create_task(run_account_syncs(repo, {"first": account()}, "date"))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    attempt = repo._db["account_sync_attempts"].docs[0]
    assert (attempt["status"], attempt["sync_completed_at"], attempt["error_code"]) == (
        "in_progress", None, None
    )


@pytest.mark.asyncio
async def test_concurrent_runs_cannot_finalize_each_other(repo, other_steps):
    first_entered, release = asyncio.Event(), asyncio.Event()
    first, second = client(), client()

    async def wait_for_second():
        first_entered.set()
        await release.wait()
        return MagicMock(
            values=[MagicMock(depot_id="DEPOT1", default_settlement_account_id="ACCOUNT")],
            paging=MagicMock(index=0, matches=1),
        )

    first.get_account_depots.side_effect = wait_for_second
    with patch("functions.sync.sync_service.ComdirectClient.create", new=AsyncMock(
        side_effect=[first, second]
    )):
        earlier = asyncio.create_task(run_account_syncs(repo, {"first": account()}, "date"))
        await first_entered.wait()
        await run_account_syncs(repo, {"first": account()}, "date")
        attempts = repo._db["account_sync_attempts"].docs
        assert [a["status"] for a in attempts] == ["in_progress", "complete"]
        release.set()
        await earlier
    assert attempts[0]["_id"] != attempts[1]["_id"]
    assert all(a["status"] == "complete" for a in attempts)
    for collection in ("depot_order_snapshots", "depot_order_fill_syncs"):
        assert {feed["run_id"] for feed in repo._db[collection].docs} == {
            a["_id"] for a in attempts
        }


@pytest.mark.asyncio
async def test_finalization_failure_leaves_attempt_in_progress(repo, other_steps):
    broker = client(())
    with (
        patch("functions.sync.sync_service.ComdirectClient.create", new=AsyncMock(
            return_value=broker
        )),
        patch.object(repo, "finish_account_sync", new=AsyncMock(
            side_effect=RuntimeError("database unavailable")
        )),
    ):
        with pytest.raises(RuntimeError, match="database unavailable"):
            await run_account_syncs(repo, {"first": account()}, "date")
    attempt = repo._db["account_sync_attempts"].docs[0]
    assert attempt["depot_ids"] == []
    assert attempt["status"] == "in_progress"


@pytest.mark.asyncio
async def test_depot_list_write_failure_prevents_feeds_and_success(repo, other_steps):
    broker = client()
    with (
        patch("functions.sync.sync_service.ComdirectClient.create", new=AsyncMock(
            return_value=broker
        )),
        patch.object(repo, "set_account_sync_depots", new=AsyncMock(
            side_effect=RuntimeError("database unavailable")
        )),
    ):
        with pytest.raises(RuntimeError, match="database unavailable"):
            await run_account_syncs(repo, {"first": account()}, "date")
    attempt = repo._db["account_sync_attempts"].docs[0]
    assert (attempt["status"], attempt["error_code"], attempt["depot_ids"]) == (
        "failed", "sync_failed", None
    )
    broker.get_depot_orders.assert_not_awaited()


@pytest.mark.asyncio
async def test_duplicate_depots_fail_before_feed_attempts(repo, other_steps):
    broker = client(("DEPOT1", "DEPOT1"))
    with patch("functions.sync.sync_service.ComdirectClient.create", new=AsyncMock(
        return_value=broker
    )):
        with pytest.raises(ValueError, match="Duplicate depot"):
            await run_account_syncs(repo, {"first": account()}, "date")
    attempt = repo._db["account_sync_attempts"].docs[0]
    assert attempt["status"] == "failed" and attempt["depot_ids"] is None
    broker.get_depot_orders.assert_not_awaited()


@pytest.mark.asyncio
async def test_one_account_failure_does_not_cancel_other_account(repo, other_steps):
    failed, successful = client(), client(())
    failed.get_account_depots.side_effect = ValueError("discovery error")
    with patch("functions.sync.sync_service.ComdirectClient.create", new=AsyncMock(
        side_effect=[failed, successful]
    )):
        with pytest.raises(ValueError, match="discovery error"):
            await run_account_syncs(repo, {"first": account(), "second": account()}, "date")
    attempts = repo._db["account_sync_attempts"].docs
    assert [(a["account_name"], a["status"]) for a in attempts] == [
        ("first", "failed"), ("second", "complete")
    ]


@pytest.mark.asyncio
async def test_new_failure_is_not_overwritten_by_older_completion(repo):
    old = await repo.start_account_sync("first")
    new = await repo.start_account_sync("first")
    attempts = repo._db["account_sync_attempts"].docs
    start = datetime.now(UTC)
    attempts[0]["sync_started_at"] = start
    attempts[1]["sync_started_at"] = start + timedelta(seconds=1)
    await repo.finish_account_sync(new, "failed", "sync_failed")
    await repo.finish_account_sync(old, "complete", None)
    latest = max(attempts, key=lambda a: (a["sync_started_at"], a["_id"]))
    assert latest["_id"] == new and latest["status"] == "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("selection,expected", [
    ("", ["first", "second"]), (" FIRST , unknown ", ["first"]), ("unknown", []),
])
async def test_entrypoint_account_selection(monkeypatch, selection, expected):
    from functions.sync import run

    fake_repo = AsyncMock()
    settings = SimpleNamespace(
        accounts={"first": account(), "second": account()},
        depot_transactions_lookback="date",
        mongodb_connection_string=SecretStr("unused"),
        mongodb_database="test",
    )
    monkeypatch.setattr(run, "settings", settings)
    monkeypatch.setattr(run, "_parse_args", lambda: SimpleNamespace(
        accounts=selection, lookback_days=None, debug=False
    ))
    monkeypatch.setattr(run, "MongoRepo", lambda **kwargs: fake_repo)
    sync = AsyncMock(return_value={})
    monkeypatch.setattr(run, "run_account_syncs", sync)
    await run.main()
    if expected:
        assert list(sync.await_args.args[1]) == expected
    else:
        sync.assert_not_awaited()
    fake_repo.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_entrypoint_announces_partial_sync_in_github_actions(monkeypatch, capsys):
    from functions.sync import run

    repo = AsyncMock()
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setattr(run, "settings", SimpleNamespace(
        accounts={"first": account()}, depot_transactions_lookback="date",
        mongodb_connection_string=SecretStr("unused"), mongodb_database="test",
    ))
    monkeypatch.setattr(run, "_parse_args", lambda: SimpleNamespace(
        accounts="", lookback_days=None, debug=False
    ))
    monkeypatch.setattr(run, "MongoRepo", lambda **kwargs: repo)
    monkeypatch.setattr(run, "run_account_syncs", AsyncMock(return_value={
        "first": {"status": "partial", "depots": []}
    }))

    await run.main()

    assert "::warning::Sync completed partially" in capsys.readouterr().out
    repo.close.assert_awaited_once()
