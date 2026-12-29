"""
PAY-16: kill switch for new subscriptions. Gates create_subscription only.

Deliberately NOT consulted by:
  - razorpay_webhook — an existing paid subscriber must keep syncing
    (activation, renewal, cancellation) in every mode, or they fall out of
    sync with what they already paid for.
  - subscription_status — reading your own status is never destructive.
  - SESS-04's release endpoint — an already-entitled user is unaffected by
    this switch regardless of mode; it only ever blocks new checkouts.
"""
from django.conf import settings

MODE_OFF = "off"
MODE_ALLOWLIST = "allowlist"
MODE_ON = "on"


def payments_enabled_for_user(user_id, mode: str | None = None, allowlist=None) -> bool:
    """
    `mode`/`allowlist` are overridable for testing "what if PAYMENTS_MODE
    were unset" without monkeypatching Django settings; production callers
    should never pass them and just rely on the settings-backed defaults.
    """
    if mode is None:
        mode = getattr(settings, "PAYMENTS_MODE", MODE_OFF)
    if allowlist is None:
        allowlist = getattr(settings, "PAYMENTS_ALLOWLIST", frozenset())

    if mode == MODE_ON:
        return True
    if mode == MODE_ALLOWLIST:
        return str(user_id) in allowlist
    return False  # "off", or any unrecognized value — fail closed