"""Pure rules for developer API keys. No database or Flask imports, so every rule here can be unit tested.

Policy (set by the owner):
- Every key expires. The longest allowed life is 60 days, for everyone including the admin. There is no "never".
- A user's first API key starts a 30-day free trial. Trial calls are not charged to credit.
- After the trial, the key only works while the user has paid credit (minimum top-up is set elsewhere, 2,000 naira by default).
"""
from datetime import datetime, timedelta, timezone

KEY_EXPIRY_CHOICES = (7, 30, 60)   # days a person may pick when creating a key
KEY_EXPIRY_DEFAULT = 30
KEY_EXPIRY_MAX = 60                # hard ceiling, enforced on the server whatever the client sends
TRIAL_DAYS_DEFAULT = 30

# Billing modes returned by billing_mode()
TRIAL = "trial"                    # inside the free window: no credit is charged
PAID = "paid"                      # trial over, credit is available: normal per-token billing
RECHARGE_REQUIRED = "recharge_required"  # trial over and no credit: the key is paused until the user recharges


def _aware(dt):
    if dt is None: return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def parse_expiry_days(value, choices=KEY_EXPIRY_CHOICES, default=KEY_EXPIRY_DEFAULT, maximum=KEY_EXPIRY_MAX):
    """Turn what the client sent into a number of days, or raise ValueError with a message safe to show the user.

    Missing -> the default. 'never', 0, negative, fractional, boolean or anything above the maximum is rejected.
    """
    if value is None or value == "": return default
    if isinstance(value, bool): raise ValueError("Pick how long the key should last: " + ", ".join(str(c) for c in choices) + " days.")
    if isinstance(value, str):
        s = value.strip().lower()
        if s in ("never", "none", "infinite", "infinity", "forever", "no expiry", "unlimited"):
            raise ValueError(f"Keys cannot last forever. The longest allowed is {maximum} days.")
        try: value = int(s)
        except ValueError: raise ValueError("Pick how long the key should last: " + ", ".join(str(c) for c in choices) + " days.")
    if isinstance(value, float):
        if value != int(value): raise ValueError("Pick a whole number of days.")
        value = int(value)
    if not isinstance(value, int): raise ValueError("Pick how long the key should last: " + ", ".join(str(c) for c in choices) + " days.")
    if value > maximum: raise ValueError(f"Keys cannot last longer than {maximum} days.")
    if value not in choices: raise ValueError("Pick how long the key should last: " + ", ".join(str(c) for c in choices) + " days.")
    return value


def expiry_for(days, now=None):
    """The moment a key made now with this life stops working. Never later than now + the maximum."""
    now = _aware(now) or datetime.now(timezone.utc)
    return now + timedelta(days=min(int(days), KEY_EXPIRY_MAX))


def key_state(expires_at, revoked, now=None):
    """'active', 'expired' or 'revoked'. A key with no expiry date counts as expired: 'never' is not allowed."""
    now = _aware(now) or datetime.now(timezone.utc)
    if revoked: return "revoked"
    exp = _aware(expires_at)
    if exp is None or exp <= now: return "expired"
    return "active"


def days_left(expires_at, now=None):
    now = _aware(now) or datetime.now(timezone.utc)
    exp = _aware(expires_at)
    if exp is None: return 0
    secs = (exp - now).total_seconds()
    return 0 if secs <= 0 else int(-(-secs // 86400))  # round up: 'expires in 1 day' until it is really gone


def trial_window(started_at, days=TRIAL_DAYS_DEFAULT):
    """(started_at, ends_at) for a trial that begins at started_at."""
    s = _aware(started_at) or datetime.now(timezone.utc)
    return s, s + timedelta(days=days)


def billing_mode(trial_ends_at, balance_micro, now=None):
    """Decide how a request is paid for.

    trial_ends_at is None when the user never started a trial (they have no key yet, so this is only reached by accident):
    treat that like a finished trial so nothing is ever free by mistake.
    """
    now = _aware(now) or datetime.now(timezone.utc)
    end = _aware(trial_ends_at)
    if end is not None and end > now: return TRIAL
    if int(balance_micro or 0) > 0: return PAID
    return RECHARGE_REQUIRED


def trial_summary(trial_started_at, trial_ends_at, now=None):
    """Small dict for the UI."""
    now = _aware(now) or datetime.now(timezone.utc)
    end = _aware(trial_ends_at)
    if _aware(trial_started_at) is None or end is None: return {"started": False, "active": False, "daysLeft": 0, "endsAt": None}
    active = end > now
    return {"started": True, "active": active, "daysLeft": days_left(end, now) if active else 0, "endsAt": end.isoformat()}
