"""Shared policy for recording permission. No consent means no recording."""
from datetime import datetime, timezone

RECORDING_CONSENT = "speech_recording"


def recording_allowed(records, now=None):
    now = now or datetime.now(timezone.utc)
    relevant = [record for record in records if record.consent_type == RECORDING_CONSENT]
    if not relevant:
        return False
    latest = max(relevant, key=lambda record: (record.created_at, not record.granted, str(record.id)))
    return latest.granted and (latest.expires_at is None or latest.expires_at > now)
