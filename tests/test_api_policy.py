from datetime import datetime, timedelta, timezone

import pytest

import vyra_api_policy as p

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)


# ---- expiry choice: 30 / 60 days, never "never", never above 60 ----
@pytest.mark.parametrize("value,expected", [(None, 30), ("", 30), (7, 7), (30, 30), (60, 60), ("30", 30), ("60", 60), (60.0, 60)])
def test_valid_expiry(value, expected):
    assert p.parse_expiry_days(value) == expected


@pytest.mark.parametrize("value", ["never", "Never", "forever", "unlimited", "infinity", 0, -1, 61, 90, 365, 10**9, "90", "abc", 30.5, True, False, [], {}, "1e3"])
def test_rejected_expiry(value):
    with pytest.raises(ValueError):
        p.parse_expiry_days(value)


def test_never_message_names_the_limit():
    with pytest.raises(ValueError, match="60"):
        p.parse_expiry_days("never")


def test_expiry_is_never_later_than_60_days():
    assert p.expiry_for(60, NOW) == NOW + timedelta(days=60)
    assert p.expiry_for(10_000, NOW) == NOW + timedelta(days=60)  # even a bad caller cannot go past the ceiling


# ---- key state ----
def test_key_states():
    assert p.key_state(NOW + timedelta(days=1), False, NOW) == "active"
    assert p.key_state(NOW - timedelta(seconds=1), False, NOW) == "expired"
    assert p.key_state(NOW, False, NOW) == "expired"            # the exact end moment is already over
    assert p.key_state(NOW + timedelta(days=1), True, NOW) == "revoked"
    assert p.key_state(None, False, NOW) == "expired"           # no date = "never" = not allowed
    assert p.key_state(datetime(2027, 1, 1), False, NOW) == "active"  # naive datetimes are treated as UTC


def test_days_left_rounds_up_and_floors_at_zero():
    assert p.days_left(NOW + timedelta(hours=1), NOW) == 1
    assert p.days_left(NOW + timedelta(days=29, hours=1), NOW) == 30
    assert p.days_left(NOW - timedelta(days=3), NOW) == 0
    assert p.days_left(None, NOW) == 0


# ---- trial and billing ----
def test_trial_then_recharge_flow():
    start, end = p.trial_window(NOW, 30)
    assert end == NOW + timedelta(days=30)
    assert p.billing_mode(end, 0, NOW + timedelta(days=29)) == p.TRIAL
    assert p.billing_mode(end, 0, NOW + timedelta(days=31)) == p.RECHARGE_REQUIRED   # key stops until they recharge
    assert p.billing_mode(end, 2_000_000, NOW + timedelta(days=31)) == p.PAID        # recharged: works again


def test_trial_is_free_even_with_zero_credit():
    assert p.billing_mode(NOW + timedelta(days=5), 0, NOW) == p.TRIAL


def test_no_trial_record_is_never_free():
    assert p.billing_mode(None, 0, NOW) == p.RECHARGE_REQUIRED
    assert p.billing_mode(None, 500, NOW) == p.PAID


def test_trial_summary():
    s = p.trial_summary(NOW, NOW + timedelta(days=30), NOW + timedelta(days=10))
    assert s["started"] and s["active"] and s["daysLeft"] == 20
    ended = p.trial_summary(NOW, NOW + timedelta(days=30), NOW + timedelta(days=40))
    assert ended["started"] and not ended["active"] and ended["daysLeft"] == 0
    assert p.trial_summary(None, None, NOW) == {"started": False, "active": False, "daysLeft": 0, "endsAt": None}


def test_limits_match_the_owner_policy():
    assert p.KEY_EXPIRY_MAX == 60
    assert max(p.KEY_EXPIRY_CHOICES) == 60
    assert p.KEY_EXPIRY_DEFAULT == 30
    assert p.TRIAL_DAYS_DEFAULT == 30
