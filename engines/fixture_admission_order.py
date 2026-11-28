"""SQL admission hints for bounded fixture reads, never lifecycle authority.

Only trusted schema columns are accepted. Rows keep all original fields and the
canonical reader remains responsible for identity, state and freshness. No I/O.
"""
from datetime import timezone

_CLOCK_COLUMNS = ('kickoff_iso', 'commence_time', 'start_time', 'datetime', 'date_time')


def scheduled_admission_order(columns, now, scheduled_sql, *, upcoming_only=False):
    """Defer elapsed/unknown scheduled rows before LIMIT, without raising it.

    Aware timestamps compare instants; naive timestamps compare Madrid wall
    clocks. Canonical lifecycle logic still resolves validity and DST ambiguity. This only ranks candidates: it never authorizes LIVE, odds,
    a pick or a provider request. Missing/invalid clocks do not outrank a proved
    future scheduled candidate. Other statuses retain their original priority in
    shared snapshots; upcoming-only readers rank future scheduled rows first.
    """
    from engines.v935_launch_trust_engine import madrid_now
    current = madrid_now(now)
    utc = current.astimezone(timezone.utc).isoformat()
    local = current.replace(tzinfo=None).isoformat()
    expressions = []
    params = []

    def delta(value):
        params.extend((utc, local))
        return (
            "CASE WHEN instr(substr(" + value + ",11),'+')>0"
            " OR instr(substr(" + value + ",11),'-')>0"
            " OR upper(substr(" + value + ",-1))='Z'"
            " THEN julianday(" + value + ")-julianday(?)"
            " ELSE julianday(" + value + ")-julianday(?) END"
        )

    for name in _CLOCK_COLUMNS:
        if name in columns:
            expressions.append(delta('NULLIF(TRIM(CAST("' + name + '" AS TEXT)),\'\')'))
    date_columns = [name for name in ('match_date', 'date') if name in columns]
    time_columns = [name for name in ('kickoff_time', 'match_time', 'calendar_time', 'client_time_label') if name in columns]
    if date_columns and time_columns:
        def present(names):
            values = ['NULLIF(TRIM(CAST("' + name + '" AS TEXT)),\'\')' for name in names]
            return values[0] if len(values) == 1 else 'COALESCE(' + ','.join(values) + ')'
        value = '(' + present(date_columns) + "||'T'||substr(" + present(time_columns) + ",1,5)||':00')"
        expressions.append(delta(value))
    if len(expressions) == 1:
        future_delta = expressions[0]
    elif expressions:
        future_delta = 'COALESCE(' + ','.join(expressions) + ')'
    else:
        future_delta = 'NULL'
    other = '1' if upcoming_only else '0'
    return ('CASE WHEN ' + scheduled_sql + ' THEN CASE WHEN (' + future_delta + ')>0 THEN 0 ELSE 1 END ELSE ' + other + ' END', params)
