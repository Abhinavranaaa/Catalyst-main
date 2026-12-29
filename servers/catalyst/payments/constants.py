"""
PAY-08: single source of truth for entitlement keys and what each plan grants.

ENTITLEMENT_KEYS — every entitlement_key string used anywhere in the
codebase must be a member of this class, referenced as ENTITLEMENT_KEYS.X
(not a bare string literal) so PlanEntitlementCoverageTest can statically
verify every has_entitlement() call site is backed by a seeded plan.

PLAN_DEFINITIONS — seed data for `seed_plans --mode test|live`. Razorpay
plan ids differ per mode; a plan_key with no id for the requested mode is
skipped (not auto-created) — these plans already exist on Razorpay, seeding
only records and wires up entitlements, it never calls the Razorpay create API.

PLAN_ENTITLEMENTS — derived from PLAN_DEFINITIONS; kept as its own name
because it's what the seed command and the coverage test both consume.
"""


class ENTITLEMENT_KEYS:
    MULTI_SESSION_PER_DAY = "multi_session_per_day"


PLAN_DEFINITIONS = {
    "catalyst_pro_monthly": {
        "name": "Catalyst Pro",
        "amount_paise": 40000,  # Rs 400.00 — final amount charged, settled (PAY-08)
        "currency": "INR",
        "period": "monthly",
        "interval": 1,
        "entitlements": [ENTITLEMENT_KEYS.MULTI_SESSION_PER_DAY],
        "razorpay_plan_id": {
            "test": None,
            "live": "plan_UH5zVnHRiVByh0",
        },
    },
    "catalyst_ace_quarterly": {
        "name": "Catalyst Ace 2027",
        "amount_paise": 100000,  # Rs 1,000.00, billed once every 3 months
        "currency": "INR",
        "period": "monthly",
        "interval": 3,
        "entitlements": [ENTITLEMENT_KEYS.MULTI_SESSION_PER_DAY],
        "razorpay_plan_id": {
            "test": None,
            "live": "plan_TywhyVJ3IQjaHQ",
        },
    },
}

PLAN_ENTITLEMENTS = {
    plan_key: definition["entitlements"]
    for plan_key, definition in PLAN_DEFINITIONS.items()
}