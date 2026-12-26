"""Development adapter; deployment emits the canonical implementation standalone."""
from contextrail.event_stream import SCHEMA, capture_record, list_events, get_event, read_event_range, native_timeline, reindex_timeline


def is_final_message(payload):
    """Match the Codex phase/channel rule used by the native event recorder."""
    return payload.get('phase', payload.get('channel')) in ('final', 'final_answer')
