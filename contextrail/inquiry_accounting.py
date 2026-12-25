"""Scoped inquiry receipts for model calls made without a compiled task packet."""

from uuid import uuid4

# Host usage rows require an actual packet and snapshot. Inquiry can run on an
# empty task, under a reader with a distinct model. Keep that provenance in the
# existing events journal and project both kinds of receipts into one read view.
_COLUMNS = (
    'scope', 'id', 'session', 'provider', 'model', 'model_revision', 'request_id', 'run_id',
    'attempt', 'packet_sha256', 'snapshot', 'unit', 'input_units', 'cached_input_units',
    'cache_write_units', 'output_units', 'latency_ms', 'usage_known', 'at', 'request_digest',
    'observation_json', 'timestamp', 'price_version', 'request_cost', 'ttft_ms', 'tool_calls',
    'retries', 'error_code', 'strategy',
)
_EVENT_COLUMNS = ','.join(
    field if field in ('scope', 'at') else f"json_extract(metadata, '$.{field}')"
    for field in _COLUMNS
)
REQUEST_USAGE = f"""(
    SELECT {','.join(_COLUMNS)}, rowid AS sort_key, 0 AS sort_source FROM request_usage
    UNION ALL
    SELECT {_EVENT_COLUMNS}, sequence, 1 FROM events WHERE kind='telemetry.inquiry_request'
)"""


def record(tools, run_id, stage, started, latency_ms, client, reply, error):
    usage = getattr(reply, 'usage', None)
    observed = uuid4().hex
    inputs = getattr(usage, 'input_tokens', None)
    outputs = getattr(usage, 'output_tokens', None)
    with tools.store.transaction():
        tools.store.session(tools.scope, tools.session_id)
        tools.store._event(
            tools.scope, 'telemetry.inquiry_request', id=observed, session=tools.session_id,
            run_id=run_id, provider=getattr(client, 'provider', None), model=getattr(client, 'model', None),
            model_revision=getattr(client, 'model_revision', None),
            request_id=getattr(reply, 'request_id', None), timestamp=started,
            strategy='inquiry', attempt=1, unit='tokens',
            input_units=inputs, output_units=outputs, usage_known=inputs is not None and outputs is not None,
            cached_input_units=getattr(usage, 'cached_input_tokens', None),
            cache_write_units=getattr(usage, 'cache_write_tokens', None),
            latency_ms=latency_ms, ttft_ms=getattr(reply, 'ttft_ms', None),
            retries=getattr(reply, 'retries', None), error_code=error,
            observation_json={'id': observed, 'operation_id': observed, 'phase': stage, 'source': 'inquiry', 'transport': 'inquiry'},
        )
