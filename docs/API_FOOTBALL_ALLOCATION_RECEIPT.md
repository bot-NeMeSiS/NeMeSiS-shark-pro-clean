# Claim allocation evidence in existing cycle receipts

The odds and statistics claims calculate account allocation once in their existing
transaction. Each runner carries a closed projection of that calculation to its
existing result, App compact payload and master receipt. There is no additional
SQL, account snapshot, status call or provider request to fill this metadata.

A receipt says CALCULATED_AT_CLAIM even when the admission outcome is PACED or
DAILY_BUDGET. This does not mean a request was admitted or a provider was called.
An early return before calculation stays UNKNOWN with null fields. Reusing a
receipt container first clears the prior evaluation, so fields from different
claims cannot be combined.

- claim_at_utc uses the claim's existing aware clock, not a new clock read.
- feature_allocation is the odds feature allocation from the common allocator;
  shared_allocation is its shared allocation. Both are policy slices, not a
  provider balance. They do not replace the existing operational guard results.
- account_usage_upper_bound projects the allocator's internal provider_usage,
  which is a conservative upper bound including reservations and uncertainty.
  It is not a count of paid HTTP responses or a verified account bill.
- Numeric and subscription observations keep their own states and clocks. A
  serialized receipt never refreshes them or changes them to CURRENT_CYCLE.
- Missing values remain null/UNKNOWN. Explicit zero and false are retained.
  Counters accept only nonnegative integers (booleans are not integers here).
- Only fixed enums, typed counts, aware timestamps and closed observation fields
  survive projection. No key, credential hash, raw header, payload, environment,
  path or cookie is copied. An absent name or documentary claim is not inferred
  from numeric capacity.

The same projection is applied at App and master boundaries without reevaluating
allocation. The existing odds lane and Sports statistics/API-Football-odds lanes
carry separate receipts. No new route, schedule, service or UI action is added.

Explicit98, AUTO state, caps, pacing, TTLs, reservations, leases, transport and
business eligibility are unchanged. Tests compare actual SQL traces and claim
outputs with and without metadata, exercise the real App/master chain with
simulated transports, and reject secret-shaped and malformed values.

A subsequent natural receipt can expose an allocation that actually ran. It
cannot recover a missing historical baseline, certify a subscription document,
activate AUTO, approve a pick or demonstrate a delivered Telegram message.
