import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import auto_backup as ab  # noqa: E402


def at(day, hh, mm):  # Nepal time
    return datetime(2026, 11, day, hh, mm, tzinfo=ab.NEPAL).astimezone(timezone.utc)


def st(ok=None, tried=None, failures=0):
    return {"last_ok": ok and ok.isoformat(), "last_try": tried and tried.isoformat(), "failures": failures}


def test_runs_at_the_scheduled_time():
    good = st(ok=at(23, 12, 30), tried=at(23, 12, 30))
    assert ab.when_due(good, at(23, 20, 0)) == at(24, 2, 30)
    just_after = at(24, 2, 30) + timedelta(seconds=1)
    assert ab.when_due(good, just_after) == just_after


def test_never_run_is_due_now():
    assert ab.when_due({}, at(24, 9, 0)) == at(24, 9, 0)


def test_failures_retry_then_wait_for_the_next_night():
    tried = at(24, 2, 30)
    assert ab.when_due(st(at(23, 2, 30), tried, 1), tried) == tried + timedelta(minutes=30)
    given_up = st(at(23, 2, 30), tried, ab.MAX_TRIES)
    assert ab.when_due(given_up, at(24, 5, 0)) == at(25, 2, 30)
    assert ab.when_due(given_up, at(25, 2, 31)) == at(25, 2, 31)
