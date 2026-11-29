# API-Football account control V1

All five DIRECT HTTP adapters share a persistent, credential-bound physical ledger.
Daily UTC limits and rolling minute/second admission are separate from feature allocations.
Only reservations proven not to have started are refundable. Uncertain attempts remain charged.
No lock spans network I/O; no redirects, retries, probes or new jobs.

Natural, current same-credential headers establish numeric capacity and a conservative used
upper bound. Missing evidence is UNKNOWN, not zero. Old or concurrent receipts cannot restore
spent balance. Subscription expiry, lower limits, identity changes and Retry-After restrict
admission. Plan names and payment are not inferred from HTTP200.

Automatic odds/statistics allocations follow the existing five-minute cadence, per-tick
caps and maximum500 odds requests/day, bounded by verified account capacity. Each feature
does not get7500. Explicit operator overrides remain ceilings. After validation/deployment,
the authorized98 bridge must be removed or set to auto to enable automatic feature allocation;
shared600 needs no override. Existing TTL, leases, pacing, recipients and schedules remain.

Rollback: revert code and restore only that setting if changed. Preserve every ledger and
attempted request; no reset/refund. New metadata is bounded to512 attempt slots per credential,
plus daily aggregates. Unknown bootstrap carries local estimates without calling them provider usage.
External account consumers cannot be reserved for by this code; natural headers observe their usage.
Approved picks, full accumulators and customer delivery remain separate acceptance gates.

Unknown evidence uses a separate bounded capture allowance; a historical same-UTC account
ceiling is not compared to the legacy capture budget. Automatic expansion stays disabled.
Settled uncertain transports remain charged to their applicable day, without being carried
as active reservations forever. Truly pending transports still cross midnight conservatively.
Physical attempts are a floor even when provider headers report a lower count. Newer numeric
restrictions block older full-header upgrades; subscription status requires the bound response
clock and cannot override newer capacity evidence. Missing status time grants no authority.

Bootstrap allocation estimates are conservative local bounds, not unique provider calls.
They stay separate from dynamic prior-UTC physical reservations. Proven cancellations
before transport release only the identified reservation once, including after a newer
UTC receipt; attempted or uncertain requests are never refunded. No old ledger is reset.

Numeric capacity and subscription evidence have separate scopes and clocks.
VERIFIED_NATURAL_CAPACITY means current complete numeric headers, not a verified
subscription name, expiry document or invoice. Missing subscription evidence stays
UNKNOWN and does not suppress otherwise established numeric capacity. Snapshot and
allocation readers expose both observations without adding a provider request.
A bound inactive status is ordered only by plan_observed: a later numeric header
cannot discard it. Older or equal-time positive status replays cannot reactivate;
an equal-time negative is restrictive. A later valid positive status can supersede
it, subject to existing expiry and numeric guards. Existing fallback, UTC/rate caps,
refund rules, deadlines and explicit98 ceiling are unchanged. No AUTO change here.

The payload contract field names the local control protocol version, not the provider subscription.
