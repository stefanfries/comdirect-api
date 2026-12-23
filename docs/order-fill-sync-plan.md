# Read-Only Order and Fill Sync Status

## Implemented

- The sync records active order-book snapshots in `depot_order_snapshots` and
  maintains fill-aware order records in `depot_orders`.
- `depot_order_fill_syncs` records fill-sync attempts and their outcome. Missing or
  ambiguous execution details mark the attempt partial without deleting known fills;
  request and storage errors still fail.
- `account_sync_attempts` records one overall attempt per selected account before
  authentication; active-order and fill attempts carry its run ID. Consumers must
  validate both feeds against the latest overall attempt when using the combined feed.
  Active-order-only consumers may follow the partial-attempt procedure in the overall
  contract. Consumers must not fall back after a partial attempt, failure or interruption.
- A live read-only check confirmed an `OPEN` order can omit `executedQuantity` and
  return an empty execution list. The sync handles this documented zero-execution
  case; the user has since reported a successful GitHub sync.
- A `CANCELLED_USER` response omitted both executed and open quantities and had an
  empty execution list. The fill feed records the order as incomplete rather than
  assuming no fills. The overall account attempt is partial if all other work succeeds.
- Order placement, modification, cancellation, and matching orders to Alpha Agents
  executions remain out of scope.

See the [overall sync contract](ARCHITECTURE.md#account_sync_attempts--overall-account-sync-contract-for-alpha-agents)
for the exact consumer checks and failure handling. A failure before an attempt is recorded,
including a MongoDB outage, may leave no evidence of a newer run; when the outcome is uncertain,
an operator must check relevant workflow and local/legacy invocations and MongoDB availability.
MongoDB alone cannot prove that no later sync failed.

## Remaining verification

- [x] Probe undocumented order-book paging parameters: one live response ignored
  `paging-first=1` and `paging-count=1`; this does not establish general behavior.
- [x] Observe and test the missing-quantity shape of a cancelled order without
  treating its empty execution list as proof of zero fills.
- [x] Check the [official Swagger specification](https://www.comdirect.de/cms/media/comdirect_rest_api_swagger.json):
  it does not list order-book paging parameters or an `executionStatus` field, and
  describes `executionTimestamp` as an order-entry timestamp.
- [ ] Confirm supported pagination, history limits, status coverage, and behavior
  when orders change during a sync.
- [ ] Verify sanitized real responses for partial fills, full executions, and
  cancellations, including whether detail responses contain complete fill histories.
- [ ] Verify `executionStatus` availability and execution timestamp semantics. Until
  then, missing execution status or timestamp makes a filled order incomplete.
- [ ] Verify execution price and quantity units and whether explicit fee data exists.
- [ ] Verify fill-aware synchronization against real filled orders before relying on
  it for downstream fill analysis.
