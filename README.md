# joseph-trading-gw

A trading gateway host with no fill logic. The order owner calls a checked `GatewaySession`;
the session dispatches to exactly one `GatewayPlugin`, discovered by entry point. Plugins carry
orders and reports; the owner retains order state, positions, and accounting. A session requires
the plugin gateway ID and every report gateway ID to match its registered entry-point name.

```python
from joseph_trading_gw import open_session

session = open_session(gateway_name, **run_inputs)
session.submit(order_command)
for report in session.reports():
    handle_report(report)
```

The caller supplies the gateway name, construction inputs, command and report handler. The public
contract is `contracts/trading-gateway-protocol.md` in the public documentation repository.

An opt-in `open_checked_session` Tick profile can declare `resolution="nanosecond"`.
Both the source factory and discovered plugin must advertise `checked_tick_ns_v1=True`
before either is invoked. Its window, Tick, submission, activation and report clocks
must be the exact UTC epoch-nanosecond type from Joseph API. Groups remain keyed by
receipt. The explicit fill policy determines which same-contract quote is eligible.
The microsecond profile accepts built-in Python datetime clocks. It rejects datetime
subclasses at admission and during the session to prevent submicrosecond truncation.

The `joseph-trading-gw-bar` workspace plugin supplies `NaiveBarGateway` for bar-based execution. Each
session requires one explicit `fill_timing`: `same_close` fills at the order's `as_of` bar close,
`next_open` holds an order until the next eligible bar, including across a session boundary, and
`next_close` uses the following trading session's daily close. Order commands carry `as_of` and order
intent, never a fill policy. Fill configuration does not set look-ahead metadata. `bar_class="daily"`
enables `next_close`; other bar classes reject that policy at submission. Daily `next_open`
rejects positive participation limits because a daily bar does not establish opening volume.
### Capacity-bearing opening execution

For a separate physical opening observation, call `validate_gateway_execution` with
trusted `bar_class="daily", observation="open"` and pass its result to `open_session`.
The matching factory API `resolve_gateway_execution` returns both session arguments
and the validated public settings. The Core translates this combination to the
`opening_point` adapter token accepted by the existing Bar plugin interface.
This token remains supported for callers and does not grant Tick access.
Ordinary daily feeds without an observation role retain their existing behavior.
Opening sessions reject incomparable command and feed clocks before mutation.
After a failed batch, resend the complete corrected input because feed reads
cannot be rolled back.
The caller supplies `fill_timing="next_open"` and an explicit `participation` in (0, 1].
The resolved gateway must advertise `accepts_opening_capacity=True`. A caller cannot
supply that flag or set the execution class in its pricing configuration.

Use a single price for OHLC and zero volume. Set `execution_point="open"`,
`open_time=timestamp` and a separate finite positive `opening_capacity` in lots.
A valuation carries `execution_point="valuation"` and no opening capacity. It does
not match orders. The plugin shares the floored participation budget across orders
at the same physical opening. It checks the entire input batch before emitting
reports, refusing repeated openings per contract and trading day, invalid points and
backwards timestamps across polls. Orders submitted before the opening can match
on that poll. Orders at the same timestamp cannot. Amount orders, linked
funding pairs and synthetic fills are outside this mode.

### Unlimited daily openings

Omitting `participation` selects unlimited volume for a daily `next_open` session. Such a session accepts a full daily bar with `open_time` before its timestamp, or an explicit opening point marked `is_opening_point=True`, with `open_time` equal to its timestamp, all OHLC prices equal to the raw open, and zero volume. The effective parameters expose `accepts_opening_points=True` for this mode.
The gateway uses that opening time for fills and fees, and only orders received before the
opening are eligible. Amount orders, ordinary funding pairs and fill synthesis are unsupported in this mode.
Bars and window end are construction inputs via an owner-controlled feed: the owner pushes the bars
of one moment together and polls after them; orders still held at the window end are cancelled with
`window end`. Once window end has been processed, later submissions are cancelled without execution.
Window end creates no finalization order or extra fill. The owner values and retains open positions
and publishes their warning separately from unresolved-order cancellation.
An order may name the orders that must fill first; it is placed only once they have filled at or
before its own bar, and until then it is not placed and holds no share of the bar's participation
budget. Cash-budget buys use a single fill at the
maximum affordable quantity in 1e-12 steps, including fees rounded half-up to cents; they cancel
if participation cannot accommodate the full quantity. A daily `next_close` buy may instead name
one full exact-quantity sell as its funding source; both decision bars and a jointly tradable later
close are required. The sell executes first, and its net proceeds fund one buy fill. A failed buy
after the sell is reported to the order owner, who retains responsibility for cash accounting.
Duplicate funding claims, split sources, partial sells and synthetic amount fills are unsupported.

`NaiveBarGateway` requires a `cost_inputs` object with `cost(symbol, trading_day, at)` and a
`receipt` containing a `joseph_api.RevisionRecord`. The caller can associate that receipt with
its input identity; the gateway does not verify a revision or read its files. `at` is each fill's
actual venue clock. The returned record has `symbol`, `trading_date`, `known_at`, `rate`,
`fixed_per_lot` and a positive `multiplier`, plus optional `close_rate`, `close_today_rate`,
`close_fixed_per_lot` and `close_today_fixed_per_lot`. Missing close overrides fall back to the
corresponding base value. Missing close-today overrides fall back first to the corresponding
close value, then to the base value. Each field falls back independently; zero is an override. Missing, mismatched, future or
invalid inputs fail closed. Each fill costs `price × quantity × multiplier × rate + quantity ×
fixed_per_lot`, rounded individually using decimal arithmetic. The caller supplies the adapter;
the plugin neither opens a data provider nor reads its configuration.

An account owner can call `session.bind_fill_economics(resolver)` before submitting orders.
The session returns `False` for plugins without this capability. Pass `None` to unbind.
For each fill the bar plugin calls the resolver with keyword arguments `symbol`, `side`,
`offset`, `trading_day`, `quantity` (actual fill size) and `multiplier` (from the cost record).
The owner validates the multiplier against its contract and returns the quantity closing
today's position. Return zero for `OPEN` and `CLOSE_YESTERDAY`, the entire fill for
`CLOSE_TODAY`, and a finite value from zero through the fill size for `CLOSE`.
Mixed closes combine both decimal fee components before rounding once per fill.
Estimates and budget searches skip the resolver. The owner must apply each fill before
requesting the next report, including synthetic splits. The gateway keeps no positions.
Without a binding, only explicit `CLOSE_TODAY` orders use the close-today schedule.

A resolver may also implement `review_purchase(*, order_id, at, price, quantity, fee)`.
For ordinary quantity-based BUY OPEN fills, the bar plugin calls it once after calculating the
actual slippage-adjusted price and fee, before placement. Return `None` to allow or a nonempty
string to cancel with that reason; exceptions and invalid results fail closed. A cancellation
uses no participation volume and does not satisfy dependent orders. Process each fill before
requesting the next report so the next review sees the updated account. Plugins declaring
`session.supports_purchase_review()` true must yield each fill or cancellation before reviewing
the next order. The host returns false when the plugin does not explicitly support this. The bar
plugin reports false for synthetic fills; amount orders and next-close funding pairs are outside this review. Linked-open quantity buys do receive purchase review.
Existing opening restrictions still apply.

Both paths apply configured slippage, exchange price limits and any explicit participation cap.
Without `synthesis`, the order's limit price is also enforced strictly.
Passing `FillSynthesisConfig` explicitly enables synthetic fills: `greedy` uses
`fills_per_bar`, while `sample` uses `min_fills`, `max_fills`, `seed`, and
`price_tolerance_bps`. Sampled prices use the intersection of the tolerance around the
slippage-adjusted target and the applicable price bounds when feasible. Neither OHLC nor
sampling can undo configured adverse slippage. Synthetic quantities sum to the available
fill quantity with `math.fsum`. Greedy splits use equal sizes whenever their
accurate sum matches the budget. For example, splitting one unit into ten fills
at 0.05 per unit gives ten fills of 0.1, each charged 0.01 under default half-up
rounding. Historical splits can differ at rounding boundaries. Use an order
manager with accurate cumulative fill accounting before enabling synthetic
fills. Sequential float addition may leave a remainder or exceed the order.
Sampled fill times lie
between order eligibility, the bar's optional `open_time`, and the bar time; when `open_time`
is absent, the bar time is used. Every synthetic fill reports its actual volume-weighted
average price deviation and any unmet constraints as a review warning. `fee_decimals` and
`fee_rounding` configure per-fill rounding (default two decimals, half up). Synthetic
relaxation is an approximation, not a guarantee of venue execution.

### Pricing options

Before opening a session, call `validate_gateway_params(name, params)` from
`joseph_trading_gw`. It returns the selected factory's public settings for the run record.
Keep the original parameters to open the session. A plugin without a
`validate_params(params)` hook accepts an empty settings mapping only. Runtime objects such
as the feed and admitted cost inputs are supplied separately.

```python
from joseph_trading_gw import open_session, validate_gateway_params

params = {"fill_timing": "same_close", "commission_bp": 0, "slippage_bp": 2}
effective = validate_gateway_params("NaiveBarGateway", params)
session = open_session("NaiveBarGateway", feed=feed, cost_inputs=cost_inputs, **params)
```

When the execution feed is known, call `validate_gateway_execution(name, params,
bar_class=...)` before execution and use its returned parameter mapping to open the
session. Supply `daily`, `minute`, or `None` when the execution feed class is unknown;
this is an independently established fact for the whole session, not the strategy's signal
frequency. Check each execution input against that fact and fail if the class changes; do not
recreate a session holding pending orders. This check and preservation of orders across days
belong to the caller; this validation function cannot inspect future feed inputs. An opening
point alone does not establish a daily or minute bar class. The Bar gateway rejects conflicting declarations
and requires confirmed daily execution bars for `next_close`, including when there are no
orders. It supplies the confirmed daily class in the returned session parameters when omitted.
Plugins may implement `validate_execution(params, *, bar_class)` to check this context and
return session parameters; plugins without the hook retain their original parameters and do
not gain additional execution checks. An older Bar plugin without the hook can therefore
silently accept an unsupported combination. Use matching core and Bar releases and verify the
installed plugin before relying on this validation; arbitrary mixed installations are not
protected by the host. Returned parameters are checked again through the
plugin's parameter validator. Invalid settings raise `ValueError` or `GatewayError` and must
invalidate the run. Plugin exception text is not necessarily safe to expose; callers should
translate it to a controlled diagnostic without displaying configuration values.

By default the bar gateway rounds fees to cents unless fill synthesis specifies another precision.
Set `round_fees: false` to disable fee rounding for both estimates and fills.

The default commission source is `execution-costs`. Explicit `commission_bp` replaces
both the variable and fixed charge on each opening and closing leg. Zero overrides the
historical fee. All cases require an eligible cost record and its contract multiplier.
`slippage_bp` defaults to zero and adjusts the execution price once. The Python constructor
also accepts fractional `slippage` instead of `slippage_bp`. With `bar_class="daily"`,
the bar gateway applies slippage in decimal arithmetic before returning the adjusted
price as a float. Estimates, order limit checks and matching use this same price.
For example, buying 100 units at 2.20 with five basis points of slippage costs
220.11 before fees. Other bar classes retain their existing float pricing.
The optional `participation`
fraction ranges from zero to one. The host session's optional
`estimate_execution_price(side=..., price=...)` applies slippage to a raw mark. It falls
back to the mark for plugins without a price estimator. Pass this adjusted estimate to
`estimate_opening_fee`. Opening estimates use the supplied price and the same
rate and precision as a single fill. Actual split fills can differ through per-fill rounding.
Only the fee on a fill is a charge.

A plugin may also support `session.snapshot_estimates(symbols=..., trading_day=..., at=...)`.
The returned read-only snapshot freezes that decision's price and fee inputs, including the Decimal
precision and rounding context, and computes the same prices and continuous-quantity fees as live
estimation without retaining the owner, day context, session, or plugin. Use a new snapshot for a new decision. A session whose plugin lacks this
optional operation raises `GatewayError` when a snapshot is requested.

```python
snapshot = session.snapshot_estimates(
    symbols=frozenset({"ABC"}), trading_day=trading_day, at=at
)
price = snapshot.estimate_price("BUY", mark)
config = snapshot.cost("ABC", at)
fee = snapshot.estimate_fee(config, at, price, quantity)
```

### Cash quotes

For offline daily cash-instrument quotes, call `joseph_trading_gw.discover_cash_gateways()`
to find `CashBarGateway` through the separate `joseph_trading_gw.cash_gateways` group.
Read the instance's `effective_params` to record pricing settings and sources. Defaults are
`fill_timing="next_close"` (the only supported timing), `commission_bp=5`, and `slippage_bp=0`;
both rates are numeric basis points in [0, 10000). Call `quote` with a
symbol, a previous day, a later execution day, a positive finite `Decimal` close, and a signed integer
quantity. It returns signed notional and nonnegative commission as unrounded `Decimal` values, with
adverse slippage applied to the close. The caller checks trading-calendar adjacency and owns sizing,
market data, and accounting. This interface is independent of `NaiveBarGateway` session discovery.

For daily `next_close` decisions made after the close, opt in with
`post_close_time="15:00"` (local bar time) when constructing the gateway. The feed must
already have supplied the actual close bar for that symbol and trading date, timestamped at
that time; the decision must be later on the same local date. The next eligible real daily
close supplies execution price and volume, and a zero-volume close cannot fill. No bar is
fabricated. Without this setting the decision timestamp must equal the bar timestamp.
After-close funding pairs are not supported. The feed must supply each actual trading-day
close in order; the gateway does not provide a trading calendar.

### Linked daily opening orders

The account owner can query `session.supports_linked_open()` and, when true, submit
`session.submit_linked_open(sell, buy, account_id=account, available_cash=cash, lot_size=1)`.
For example, after reserving `Decimal("2903")` for `account`, an owner can submit a 970-share
sell and a capped 970-share buy with `session.submit_linked_open(sell, buy,
account_id=account, available_cash=Decimal("2903"), lot_size=1)`.

Both commands are same-decision market orders with ordinary whole-lot quantities, distinct IDs
and symbols, no funding references or dependencies, and the buy quantity is a maximum. The owner
must validate the shared cash account, reserve that account's available `Decimal` cash once, and
perform risk and position checks before the atomic submission. The account identifier and reservation
are assertions from the owner; this gateway does not own or independently verify account balances.

For `NaiveBarGateway` this capability is limited to daily `next_open`. Both opening bars must
share a trading day and opening time after submission. The full sell must fill first; failure or a
partial sell cancels the buy. Confirmed net sale proceeds plus the reserved cash limit the buy,
including fees and lot rounding. After a reduced buy fill, the remaining original quantity is
cancelled so the owner can release its reservation. Price limits, suspension checks and purchase
review still apply.
If an opening is missing, the owner must cancel either order when its opening batch is complete,
or end the feed; an empty poll alone does not mean that a symbol is suspended. Both orders then
receive cancellations. Reports include cancellation reasons, and each sell report must be applied by the owner before
requesting the buy report. This is a same-batch simulation assumption, not broker settlement.
Older callers continue to use ordinary submission. Hosts must fail closed when the capability is
absent; they must not silently switch execution policy.

For opening sessions, convert ambiguous or nonexistent local wall times to
verified instants before submission. Send UTC or explicit offsets for repeated
hours. The adapter rejects both folds of an ambiguous local timestamp before
any batch reports. Core compares aware report clocks as absolute instants
and validates execution class and timing even for plugins without an execution hook.
An explicit fill timing must survive in both session arguments and effective settings.
### Checked tick sessions

`joseph_trading_gw.checked` provides an optional, bounded tick-session seam. It does not
change ordinary gateway or Bar sessions. Declare `CheckedConfig` with `mode="tick"`, an
explicit `fill_policy`, a clock resolution and an inclusive window. Both the source and
gateway factories must declare `checked_tick_v1 = True`. Exact nanosecond sessions also
require `checked_tick_ns_v1 = True` from both. Configuration is checked before the source
opens.

The source owns its cursor and returns immutable whole receipt groups by the requested
cutoff, without consuming later data. The session sends groups only to the plugin and
passes eligible order identifiers. Eligible orders use the final snapshot for their symbol
within each group.

- `next_fresh_tick` requires the receipt and the final event clocks for the symbol to be
  strictly later than actual submission. Activation can follow receipt and must be no
  later than the group's visible clock, which is the matching clock.
- `current_book` allows the plugin to use the latest visible snapshot at activation with
  its remaining capacity. Specify `current_book_max_age_ns` as a nonnegative integer.
  Age is measured from visibility and is inclusive. Orders already active before a
  visibility clock can match each receipt group in order. Orders activating at that
  clock wait until all its groups have been installed, then use the remaining capacity
  of the latest snapshot for their symbol. The session validates that a fill at activation
  uses an eligible symbol and clock. The plugin owns price, capacity, trading-day
  eligibility and cancellation of immediate remainders.

Plugins that opt into selectable modes declare `checked_tick_fill_policies` as a frozen
set and take `fill_mode` and `current_book_max_age_ns` from the session. A current-book
plugin also implements `match_current(at=..., eligible=...)`. It can cancel market
remainders if no eligible book is available. A book's remaining capacity is shared across
new-group matches and activation-time matches. Polling reports does not replenish it.

Tick payload bytes are opaque to the host; an input adapter and its
plugin agree on their encoding. Untrusted payloads must never directly determine booked
fees: fee calculation uses separately trusted execution economics. The plugin preserves
group matching and supplies synchronous reports through a read-only drain; delayed asynchronous
fill reports are unsupported and fail closed. Call `advance(until=...)` before
`submit(..., submitted_at=...)` at that clock; `reports()` drains only already produced
reports. `finish()` advances only through the inclusive end and requests cancellation of
remainders in original submission order, skipping orders already terminal when their turn
arrives. The session passes the actual cancellation clock to the plugin for requested
and window-end cancellations. A new synchronous cancellation report for the requested
order must carry that request clock; earlier exact duplicates and independently generated
reports keep their own clocks. A terminal fill with an unaccounted remainder is rejected
and stops the session; ordinary partial fills retain their remainder until filled or cancelled.
A host can call `advance_before(before=...)` to reconcile earlier activation reports
before invoking a decision for the next clock. This leaves the new clock's receipt
groups unread.
A contract failure stops the session. The hosting application still owns
report reconciliation, rollback, terminal valuation and publication.

For ordinary daily `next_open` or `next_close` fixed-quantity buy-open orders, a bound
fill economics resolver may also provide `purchase_budget(order_id=..., at=...)`.
Check `session.supports_purchase_budget()` before relying on this hook; the host returns
`False` for plugins that do not declare support. The bar gateway supports it only for
non-synthetic daily next-open and next-close sessions. Return `None` to retain the usual
behavior, or `(Decimal budget, integer lot_size)`
to cap the fill to affordable whole lots including estimated fees. The actual fill is
still reviewed through `review_purchase` when supplied. A partial fill cancels the
unaffordable remainder and does not satisfy dependent orders; zero affordable lots
cancel the order. Exact-quantity and synthetic orders do not use this hook.
