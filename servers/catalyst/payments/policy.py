"""
Single home for server-side session/entitlement rules. Thin wrappers over
has_entitlement() — nothing outside this module should encode "what a paid
plan unlocks" directly.

Used by roadmap.service.dailySessionGenerator (generation gate) and the
/sessions/today endpoint (serve-time gate). SESS-03/SESS-04 build the
release endpoint and response fields on top of this.
"""
from catalyst.utils import india_today
from payments.constants import ENTITLEMENT_KEYS
from payments.entitlements import has_entitlement

# Includes the regular daily session — a premium student can release at most
# MAX_SESSIONS_PER_DAY - 1 extra sessions on top of it.
MAX_SESSIONS_PER_DAY = 5

# PAY-08: the real source of truth is ENTITLEMENT_KEYS — this name is kept
# so existing importers (this module's own calls below, tests) don't need
# to change, but it's now just an alias.
MULTI_SESSION_ENTITLEMENT_KEY = ENTITLEMENT_KEYS.MULTI_SESSION_PER_DAY

# PAY-05: course -> required entitlement_key. Empty today — no course has a
# paywall yet, so course_access_allowed() is a no-op until PAY-05 populates
# this. A course absent from this dict is always allowed.
COURSE_ACCESS_REQUIREMENTS: dict[str, str] = {}


def course_access_allowed(user_id, course: str) -> bool:
    """
    Whether `user_id` may have a session generated/served for `course`.
    Courses with no entry in COURSE_ACCESS_REQUIREMENTS are always allowed.
    """
    required_key = COURSE_ACCESS_REQUIREMENTS.get(course)
    if required_key is None:
        return True
    return has_entitlement(user_id, required_key)


def sessions_completed_today(enrollment) -> int:
    """Count of COMPLETED sessions for this enrollment with session_date == today (India)."""
    from roadmap.models import DailySession

    return DailySession.objects.filter(
        enrollment=enrollment,
        status=DailySession.Status.COMPLETED,
        session_date=india_today(),
    ).count()


def can_release_extra(user_id, enrollment) -> tuple[bool, str | None]:
    """
    Whether `user_id` may release/generate an extra (non-regular) session today
    for `enrollment`. Returns (True, None) or (False, reason), reason in
    {"no_entitlement", "open_in_progress", "daily_limit"}.
    """
    from roadmap.models import DailySession

    if not has_entitlement(user_id, ENTITLEMENT_KEYS.MULTI_SESSION_PER_DAY):
        return False, "no_entitlement"

    open_in_progress = DailySession.objects.filter(
        enrollment=enrollment, status=DailySession.Status.IN_PROGRESS,
    ).exists()
    if open_in_progress:
        return False, "open_in_progress"

    if sessions_completed_today(enrollment) >= MAX_SESSIONS_PER_DAY:
        return False, "daily_limit"

    return True, None