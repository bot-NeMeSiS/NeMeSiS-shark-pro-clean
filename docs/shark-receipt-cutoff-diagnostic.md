# Internal SHARK receipt-cutoff diagnostic

Optional `receipt_cutoff` (aware ISO-8601) selects a separate archive-only mode in
the existing evaluator. Existing callers/default evaluation are unchanged.
There is no new route, job, provider request, pick, customer approval or delivery.

It reads fixture revisions and archive gaps in one read-only SQLite transaction.
No schema initialization or current matches/index/warehouse/live-cache fallback.
The last intact revision strictly before each cutoff is used. Conflicting
same-instant revisions are unknown. Later corrections affect only later cuts.
Envelope integrity is stream-checked, including later rows, so retiming a corrupt
header cannot silently resurrect an older result. SQL CASE bounds oversized BLOBs
before Python; only latest metadata is retained, never all compressed payloads.

Provider/native fixture, ordered teams/names, league, aware kickoff, optional
provider timestamp and archived receipt context must agree. Explicit fulltime
90-minute scores include genuine 0-0; AET/PEN totals are not regulation results.
Training uses receipts before the cutoff and matches from prior Madrid days.
Revisions do not count as extra games. The existing reference's conservative
sporting-identity conflict/deduplication and prior-day Elo primitives are reused.

Corrupt integrity, missing/unverifiable gap history, applicable aggregate fixture
gaps, scan overflow or the five-second SQL/processing deadline return UNKNOWN.
An earlier scoped fixture gap conservatively excludes that fixture even with a
later receipt; absence of gaps does not certify coverage. Limits cannot guarantee
interruption of an OS-stalled filesystem call.

Outputs are admitted identities, exclusion counts and reference-state digest.
An optional native forecast fixture must itself have a verified archived NS
revision before the cutoff and kickoff after it. Sufficient prior history may
expose explicitly uncalibrated research-reference probabilities. No calibration,
hindsight evaluation metrics, EV, confidence label, stake or publication.
Conflicting as_of_day plus receipt_cutoff is rejected.

Always: can_publish=false, validated_for_customer=false, coverage_complete=false,
historical_commit_availability_verified=false,
historical_decision_replay_verified=false. The hash binds caller-supplied local
received_at; it authenticates neither provider publication time nor SQLite commit
visibility. This is not commercial PIT certification, a validated customer model,
real-data historical evaluation or a first approved pick.

No change to automatic15s, A300/B300,4GiB, budgets60/600, resources or consumed
manual backup/restore permissions. Tests use owned SQLite fixtures only.
