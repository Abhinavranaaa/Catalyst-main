import razorpay
from django.conf import settings


class PlanModeMismatchError(Exception):
    """Raised when a Plan's stored mode doesn't match the active Razorpay key's mode."""


def get_razorpay_client():
    return razorpay.Client(auth=(settings.RAZORPAY_KEY_ID, settings.RAZORPAY_KEY_SECRET))


def current_mode() -> str:
    """
    Derives "test" or "live" from the configured RAZORPAY_KEY_ID prefix.
    Raises on a key that matches neither prefix — a malformed/unset key
    must fail loudly here rather than silently defaulting to one mode.
    """
    key_id = settings.RAZORPAY_KEY_ID
    if key_id.startswith("rzp_live_"):
        return "live"
    if key_id.startswith("rzp_test_"):
        return "test"
    raise PlanModeMismatchError(f"RAZORPAY_KEY_ID has an unrecognized prefix: {key_id!r}")


def assert_plan_mode_matches_active_key(plan) -> None:
    """
    PAY-08 mode guard: a live key must never be used with a test plan id,
    or the other way round. Call before any Razorpay API call that uses
    plan.razorpay_plan_id.
    """
    mode = current_mode()
    if plan.mode != mode:
        raise PlanModeMismatchError(
            f"Plan {plan.plan_key!r} is mode={plan.mode!r} but the active Razorpay key is mode={mode!r}"
        )