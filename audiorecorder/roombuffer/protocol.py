"""Shared CLI flags, exit codes, stdio protocol and UTC time helpers for the buffer worker."""

from datetime import UTC, datetime

WORKER_FLAG = "--room-buffer"

EXIT_STOPPED = 0
EXIT_DEVICE_MISSING = 3
EXIT_STREAM_FAILED = 4
EXIT_STALLED = 5
EXIT_WRITE_FAILED = 6

CMD_STOP = "stop"
CMD_ROLL = "roll"

SAMPLE_RATE = 48000
DEFAULT_BITRATE = 24000
DEFAULT_SEGMENT_SECONDS = 300.0
STALL_TIMEOUT_SECONDS = 10.0
DRIFT_THRESHOLD_SECONDS = 2.0


def utc_now() -> datetime:
    return datetime.now(UTC)


def format_utc(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc(text: str) -> datetime:
    cleaned = text.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    parsed = datetime.fromisoformat(cleaned)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)
