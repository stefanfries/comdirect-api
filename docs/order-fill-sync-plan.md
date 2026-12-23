# Read-Only Comdirect Order and Fill Sync Plan

**Status:** Implemented conservatively; live API verification and the rollout exit gate remain open.
**Scope:** Read Comdirect depot orders and executions, then persist them to MongoDB.

The actual [fill feed contract](ARCHITECTURE.md#depot_orders-and-depot_order_fill_syncs--fill-aware-order-feed)
supersedes the proposal below. The separate active-order snapshot feed is also implemented. The
fill feed tracks attempts in `depot_order_fill_syncs`, retains known fills on incomplete responses,
and surfaces incomplete order details as failed attempts. It reads all orders returned by the
unfiltered broker order book, including terminal orders, without claiming a verified history window.
Broker pagination, complete detail history, fee fields and execution timestamp semantics are not
verified live. In particular, the documentation mentions execution statuses while Swagger does
not define them; missing status causes a filled order to remain incomplete. Sanitized real
unfilled, partial, filled and cancelled responses and a live read-only run are still needed before
the plan's verification and rollout gates can be considered complete.
A live read-only check has since confirmed an `OPEN` order with omitted `executedQuantity` and an
empty executions array; no real response payload was retained.

The sections below preserve the original proposal; see the contract above for implemented behavior
and remaining verification.

## Goal

Make actual broker order status and fill details available in MongoDB for downstream
analysis by Alpha Agents. Preserve the existing manual order-placement workflow and
keep the Comdirect sync strictly read-only.

The first increment should provide a reliable source of actual filled quantity, price,
and execution time. It should not attempt to automatically decide which Alpha Agents
execution a broker order belongs to.

## Original Baseline

- `ComdirectClient.get_depot_orders()` and `get_order()` already read broker orders.
- `models/orders.py` already models order status, side, instrument ID, requested and
  executed quantities, and individual execution IDs/numbers, quantities, prices, and
  timestamps.
- The CLI in `src/comdirect_api/main.py` can display executions, but it fetches details
  only for orders whose status is exactly `EXECUTED`; it does not persist orders or fills.
- `functions/sync/` persists depot transactions in the `transactions` collection with
  WKN, type, quantity, execution price, and booking date. These transactions do not
  provide a reliable Alpha Agents execution link or the broker order's full status and
  execution history.
- The existing `transactions` collection is insert-only. An order can change status
  and gain partial fills, so order records need update/upsert semantics rather than
  transaction-style append-only handling.

## Scope and Non-Goals

### In scope

- Fetch the order list for each configured depot during the existing sync workflow.
- Fetch detailed executions for orders that are open, partially filled, or have
  executed quantity, as required by the verified API response behavior.
- Persist normalized order state and fills in a dedicated MongoDB collection.
- Reconcile changed order status and newly observed fills idempotently.
- Report incomplete or failed order reads in the sync result and logs.

### Out of scope

- Submitting, changing, or cancelling orders.
- Storing credentials, access tokens, TAN challenges, or unfiltered raw API responses.
- Inferring fees when Comdirect does not provide an explicit fee value.
- Automatically matching a broker order to an Alpha Agents execution.
- Changes to Alpha Agents or its MongoDB consumer. That integration follows after this
  feed is stable.

## Proposed Data Contract

Use a dedicated `depot_orders` collection, with one current-state document per broker
order and the order's known executions embedded in that document. This keeps the order
status and its fills together while allowing the order record to be refreshed.

Proposed document shape:

```json
{
  "account_name": "depot11",
  "display_name": "Megatrend Folger",
  "depot_id": "67890",
  "order_id": "ORDER-123",
  "creation_timestamp": "<Comdirect timestamp>",
  "side": "BUY",
  "order_type": "QUOTE",
  "order_status": "PARTIALLY_EXECUTED",
  "instrument_id": "A1C34X",
  "venue_id": "VENUE-1",
  "quantity": { "value": "10", "unit": "XXC" },
  "executed_quantity": { "value": "4", "unit": "XXC" },
  "open_quantity": { "value": "6", "unit": "XXC" },
  "cancelled_quantity": { "value": "0", "unit": "XXC" },
  "executions": [
    {
      "execution_id": "FILL-1",
      "execution_number": 1,
      "executed_quantity": { "value": "4", "unit": "XXC" },
      "execution_price": { "value": "2.50", "unit": "EUR" },
      "execution_timestamp": "<Comdirect timestamp>"
    }
  ],
  "recorded_at": "<UTC datetime — first observed>",
  "last_synced_at": "<UTC datetime — most recent successful refresh>"
}
```

Rules:

- Store monetary and quantity values as decimal strings with their Comdirect units,
  following the existing `transactions` convention.
- Create a unique compound index on `(account_name, depot_id, order_id)`. Add query
  indexes for depot/order creation time and depot/status if supported by real query
  patterns.
- Upsert the current order state by that key. Do not create a new order document for
  every poll.
- Treat a detailed execution list returned by `get_order()` as the source of truth.
  If the API omits execution details, preserve previously persisted fills rather than
  replacing them with an empty list. Verify whether an explicit empty list is
  authoritative before allowing it to clear stored fills.
- Preserve `execution_id` and `execution_number` where present. If both are missing,
  replace the order's execution list only from a complete authoritative response; do
  not append duplicate anonymous fills across syncs.
- Store source timestamps separately from `recorded_at` / `last_synced_at`. Do not
  treat an order creation or fill timestamp as the time the sync observed it.
- The current execution model has no explicit fee field. Determine whether a separate
  Comdirect transaction or response field provides fees. Until verified, record fees
  as unavailable rather than deriving them from price differences.

## Sync Behavior

1. Keep the existing account/depot authentication and sync lifecycle.
2. For each depot, fetch its broker order list using the existing client method.
   Confirm pagination, default history window, status coverage, and whether executions
   are included in list responses before selecting request parameters.
3. Fetch detailed order data for orders with non-zero executed quantity and for active
   orders that may receive additional partial fills. Also backfill terminal orders
   within the API's available history window.
4. Normalize only the required fields into the `depot_orders` schema.
5. Upsert each order and its latest known fills. A repeated sync with unchanged API
   data must not duplicate documents or executions.
6. Refresh open and partially executed orders on later runs so status and fills can
   advance. Do not rely only on a creation-time cursor for these orders.
7. Return counts for orders discovered, inserted, updated, unchanged, and failed.
   A failed detail read must be visible in the sync result; it must not be silently
   treated as a successful complete fill sync.

The existing depot transaction sync remains in place. Its `booking_date` represents
booking, not execution time, and should not be substituted for an execution timestamp.

## Implementation Phases

### Phase 0 — Verify Comdirect response behavior

- Confirm order-list pagination and available order-history window.
- Confirm which statuses are returned and how partial fills are represented.
- Verify whether `get_depot_orders()` includes executions by default and whether
  `get_order()` returns the complete fill history for open, partially filled, and
  terminal orders.
- Verify the semantics and units of execution price, executed quantity, and any
  transaction-value or fee fields using sanitized fixtures or official documentation.
- Decide the minimal history backfill and refresh policy based on API limits.

**Exit gate:** documented response semantics and sanitized fixtures for an unfilled,
partially filled, fully executed, and cancelled order.

### Phase 1 — Models and repository

- Add or refine typed response fields only where actual payloads require them.
- Add `depot_orders` unique/query indexes in `MongoRepo.initialize()`.
- Add repository methods for order upsert and lookup, using decimal-string serialization.
- Define how missing execution details differ from a complete empty execution list.

**Exit gate:** repository tests prove stable keys, updates to order status, and safe
preservation of previously known fills when a response omits execution details.

### Phase 2 — Sync orchestration

- Add a testable `sync_depot_orders()` method to `SyncService`.
- Reuse the existing authenticated `ComdirectClient`; do not add order-write methods to
  the sync workflow.
- Include the order sync in `run_full_sync()` and in the per-depot result summary.
- Refresh active/partially filled orders and backfill the agreed terminal-order window.
- Apply bounded retry behavior for transient API throttling if verified API behavior
  requires it; surface exhausted failures.

**Exit gate:** mocked sync tests show correct insert/update behavior, partial-fill
refresh, idempotency, multi-depot isolation, and visible failures.

### Phase 3 — Documentation and rollout

- Document the `depot_orders` collection in `docs/ARCHITECTURE.md`.
- Update the sync behavior and limitations in `README.md`.
- Keep this plan's status current and record the actual API history/fee limitations.
- Run the complete test suite and Ruff before enabling the sync in the scheduled workflow.

**Exit gate:** clean full test/lint run and a successful read-only sync against a
test/sanitized account with no order mutation endpoints called.

## Test Plan

- Model tests for missing, null, and populated order/execution fields.
- Repository tests for insert, status update, fill update, decimal serialization, and
  unique order identity across depots/accounts.
- Sync tests for:
  - no orders and orders without fills;
  - an open order with a partial fill;
  - multiple fills on one order;
  - the same response synced repeatedly without duplicates;
  - additional fills and status changes on a later sync;
  - missing execution details without erasing known fills;
  - one order detail failure being reported without hiding other sync results.
- Keep tests mocked; never submit an order in CI.

## Downstream Integration

After this feed is stable, Alpha Agents may read `depot_orders` for fill analysis.
Because orders are placed manually, matching a broker order to a planned Alpha Agents
order must be explicit or visibly reviewable; matching only by instrument and date is
not guaranteed to be unique. Keep this reconciliation and any fill-cost analysis in a
separate Alpha Agents change.

Any future database-driven order placement must use a separate order-intent collection
and a separate write-capable service. It must not be added to `functions/sync/` or the
read-only sync workflow. See [Order Placement Plan](order-placement-plan.md).
