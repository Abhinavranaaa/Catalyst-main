import hashlib
import hmac
import json
import os
import threading
import uuid
from datetime import datetime
from unittest import mock

from django.conf import settings
from django.core.management import call_command
from django.db.models.query import QuerySet
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from payments.constants import ENTITLEMENT_KEYS, PLAN_DEFINITIONS, PLAN_ENTITLEMENTS
from payments.entitlement_coverage import collect_has_entitlement_keys
from payments.entitlements import has_entitlement
from payments.kill_switch import payments_enabled_for_user
from payments.models import Plan, PlanEntitlement, ProcessedWebhookEvent, Subscription
from payments.policy import (
    MULTI_SESSION_ENTITLEMENT_KEY,
    can_release_extra,
    course_access_allowed,
)
from payments.razorpay_client import PlanModeMismatchError, assert_plan_mode_matches_active_key, current_mode
from users.models import User

# Same trick enrollments/tests.py uses: strip CloudflareShieldMiddleware (no
# shield secret needed in tests) and point at a local urlconf so the system
# check doesn't drag in notifications' heavy deps (torch/numpy).
_TEST_MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
]
_TEST_URLS = 'payments.test_urls'
_WEBHOOK_SECRET = 'test-webhook-secret'


def _make_user(suffix=''):
    return User.objects.create(
        email=f"pay_{suffix or uuid.uuid4().hex[:8]}@example.com",
        name="Test User",
    )


def _sign(body: bytes, secret: str = _WEBHOOK_SECRET) -> str:
    return hmac.new(key=secret.encode(), msg=body, digestmod=hashlib.sha256).hexdigest()


def _subscription_event(event_type, rp_subscription_id, **entity_overrides):
    entity = {
        "id": rp_subscription_id,
        "entity": "subscription",
        "status": "active",
        "current_end": 1572892200,
    }
    entity.update(entity_overrides)
    return {
        "entity": "event",
        "event": event_type,
        "contains": ["subscription"],
        "payload": {"subscription": {"entity": entity}},
        "created_at": 1567690383,
    }


class HasEntitlementTests(TestCase):
    def setUp(self):
        self.plan = Plan.objects.create(
            plan_key="test_plan_placeholder",
            mode="test",
            razorpay_plan_id="test_plan_placeholder",
            name="Test Plan",
            amount_paise=0,
        )

    def test_no_subscription_returns_false(self):
        self.assertFalse(has_entitlement("user-without-subscription", "extra_courses"))

    def test_active_subscription_with_entitlement_returns_true(self):
        PlanEntitlement.objects.create(plan=self.plan, entitlement_key="extra_courses")
        Subscription.objects.create(user_id="user-1", plan=self.plan, status="active")

        self.assertTrue(has_entitlement("user-1", "extra_courses"))

    def test_cancelled_subscription_returns_false(self):
        PlanEntitlement.objects.create(plan=self.plan, entitlement_key="extra_courses")
        Subscription.objects.create(user_id="user-2", plan=self.plan, status="cancelled")

        self.assertFalse(has_entitlement("user-2", "extra_courses"))


@override_settings(
    MIDDLEWARE=_TEST_MIDDLEWARE,
    ROOT_URLCONF=_TEST_URLS,
    RAZORPAY_WEBHOOK_SECRET=_WEBHOOK_SECRET,
    # PAY-08 mode guard: must match self.plan's mode="test" below regardless
    # of whatever the real environment's RAZORPAY_KEY_ID happens to be.
    RAZORPAY_KEY_ID="rzp_test_fixture",
    # Not testing PAY-16 here — those tests live in CreateSubscriptionKillSwitchTests.
    PAYMENTS_MODE="on",
)
class CreateSubscriptionViewTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.user = _make_user()
        self.client.force_authenticate(user=self.user)
        self.plan = Plan.objects.create(
            plan_key="pro_monthly_fixture", mode="test",
            razorpay_plan_id="plan_test123", name="Pro", amount_paise=49900,
        )

    @mock.patch("payments.views.get_razorpay_client")
    def test_returns_razorpay_subscription_id_for_valid_plan(self, mock_get_client):
        mock_client = mock.Mock()
        mock_client.subscription.create.return_value = {"id": "sub_test123"}
        mock_get_client.return_value = mock_client

        resp = self.client.post("/api/payments/subscriptions", {"plan_id": str(self.plan.id)})

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["razorpay_subscription_id"], "sub_test123")
        self.assertTrue(
            Subscription.objects.filter(
                razorpay_subscription_id="sub_test123",
                plan=self.plan,
                user_id=str(self.user.id),
                status="created",
            ).exists()
        )
        mock_client.subscription.create.assert_called_once_with({
            "plan_id": "plan_test123",
            "customer_notify": 1,
            "total_count": 12,
        })

    def test_unknown_plan_returns_404(self):
        resp = self.client.post("/api/payments/subscriptions", {"plan_id": str(uuid.uuid4())})
        self.assertEqual(resp.status_code, 404)

    def test_inactive_plan_returns_404(self):
        self.plan.is_active = False
        self.plan.save()
        resp = self.client.post("/api/payments/subscriptions", {"plan_id": str(self.plan.id)})
        self.assertEqual(resp.status_code, 404)

    def test_requires_authentication(self):
        # CookieJWTAuthentication doesn't declare authenticate_header, so DRF's
        # IsAuthenticated denial falls back to 403 rather than 401 — same
        # behavior every other authenticated endpoint in this codebase has.
        self.client.force_authenticate(user=None)
        resp = self.client.post("/api/payments/subscriptions", {"plan_id": str(self.plan.id)})
        self.assertEqual(resp.status_code, 403)


@override_settings(
    MIDDLEWARE=_TEST_MIDDLEWARE,
    ROOT_URLCONF=_TEST_URLS,
    RAZORPAY_WEBHOOK_SECRET=_WEBHOOK_SECRET,
)
class SubscriptionStatusViewTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.user = _make_user()
        self.client.force_authenticate(user=self.user)
        self.plan = Plan.objects.create(
            plan_key="plan_test123", mode="test",
            razorpay_plan_id="plan_test123", name="Pro", amount_paise=49900,
        )

    def test_no_subscription_returns_inactive_cleanly(self):
        resp = self.client.get("/api/payments/subscriptions/status")

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {
            "has_active_subscription": False,
            "status": None,
            "plan_name": None,
            "current_period_end": None,
        })

    def test_active_subscriber_returns_correct_data(self):
        period_end = timezone.now().replace(microsecond=0)
        Subscription.objects.create(
            user_id=str(self.user.id),
            plan=self.plan,
            razorpay_subscription_id="sub_test123",
            status="active",
            current_period_end=period_end,
        )

        resp = self.client.get("/api/payments/subscriptions/status")

        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body["has_active_subscription"])
        self.assertEqual(body["status"], "active")
        self.assertEqual(body["plan_name"], "Pro")
        self.assertEqual(
            datetime.fromisoformat(body["current_period_end"].replace("Z", "+00:00")),
            period_end,
        )

    def test_reads_through_the_same_subscription_model_pay02_writes_to(self):
        # No separate read-model / cache — this endpoint must reflect whatever
        # razorpay_webhook (PAY-02) last wrote to Subscription, directly.
        subscription = Subscription.objects.create(
            user_id=str(self.user.id),
            plan=self.plan,
            razorpay_subscription_id="sub_test123",
            status="created",
        )

        resp = self.client.get("/api/payments/subscriptions/status")
        self.assertFalse(resp.json()["has_active_subscription"])

        # Simulate what razorpay_webhook does on subscription.activated.
        subscription.status = "active"
        subscription.save()

        resp = self.client.get("/api/payments/subscriptions/status")
        self.assertTrue(resp.json()["has_active_subscription"])
        self.assertEqual(resp.json()["status"], "active")

    def test_cancelled_only_subscriber_reports_inactive_with_last_known_status(self):
        Subscription.objects.create(
            user_id=str(self.user.id),
            plan=self.plan,
            razorpay_subscription_id="sub_test123",
            status="cancelled",
        )

        resp = self.client.get("/api/payments/subscriptions/status")

        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertFalse(body["has_active_subscription"])
        self.assertEqual(body["status"], "cancelled")
        self.assertEqual(body["plan_name"], "Pro")

    def test_active_row_preferred_over_older_cancelled_row(self):
        Subscription.objects.create(
            user_id=str(self.user.id),
            plan=self.plan,
            razorpay_subscription_id="sub_old",
            status="cancelled",
        )
        Subscription.objects.create(
            user_id=str(self.user.id),
            plan=self.plan,
            razorpay_subscription_id="sub_new",
            status="active",
        )

        resp = self.client.get("/api/payments/subscriptions/status")

        body = resp.json()
        self.assertTrue(body["has_active_subscription"])
        self.assertEqual(body["status"], "active")

    def test_does_not_leak_other_users_subscriptions(self):
        Subscription.objects.create(
            user_id="some-other-user",
            plan=self.plan,
            razorpay_subscription_id="sub_other",
            status="active",
        )

        resp = self.client.get("/api/payments/subscriptions/status")

        self.assertFalse(resp.json()["has_active_subscription"])
        self.assertIsNone(resp.json()["status"])

    def test_requires_authentication(self):
        self.client.force_authenticate(user=None)
        resp = self.client.get("/api/payments/subscriptions/status")
        self.assertEqual(resp.status_code, 403)


@override_settings(
    MIDDLEWARE=_TEST_MIDDLEWARE,
    ROOT_URLCONF=_TEST_URLS,
    RAZORPAY_WEBHOOK_SECRET=_WEBHOOK_SECRET,
)
class RazorpayWebhookTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.plan = Plan.objects.create(
            plan_key="plan_test123", mode="test",
            razorpay_plan_id="plan_test123", name="Pro", amount_paise=49900,
        )
        self.subscription = Subscription.objects.create(
            user_id="webhook-user",
            plan=self.plan,
            razorpay_subscription_id="sub_test123",
            status="created",
        )

    def _post_webhook(self, event, event_id="evt_1", signature=None):
        body = json.dumps(event).encode()
        sig = signature if signature is not None else _sign(body)
        headers = {"HTTP_X_RAZORPAY_SIGNATURE": sig}
        if event_id is not None:
            headers["HTTP_X_RAZORPAY_EVENT_ID"] = event_id
        return self.client.generic(
            "POST", "/api/payments/webhook", data=body,
            content_type="application/json", **headers,
        )

    def test_missing_signature_returns_400(self):
        event = _subscription_event("subscription.activated", "sub_test123")
        body = json.dumps(event).encode()
        resp = self.client.generic(
            "POST", "/api/payments/webhook", data=body, content_type="application/json",
        )
        self.assertEqual(resp.status_code, 400)
        self.subscription.refresh_from_db()
        self.assertEqual(self.subscription.status, "created")

    def test_forged_signature_returns_400_and_does_not_mutate_subscription(self):
        event = _subscription_event("subscription.activated", "sub_test123")
        resp = self._post_webhook(event, signature="0" * 64)

        self.assertEqual(resp.status_code, 400)
        self.subscription.refresh_from_db()
        self.assertEqual(self.subscription.status, "created")
        self.assertFalse(ProcessedWebhookEvent.objects.exists())

    def test_activated_event_sets_status_active(self):
        event = _subscription_event("subscription.activated", "sub_test123")
        resp = self._post_webhook(event, event_id="evt_activated")

        self.assertEqual(resp.status_code, 200)
        self.subscription.refresh_from_db()
        self.assertEqual(self.subscription.status, "active")
        self.assertTrue(ProcessedWebhookEvent.objects.filter(event_id="evt_activated").exists())

    def test_charged_event_sets_active_and_current_period_end(self):
        event = _subscription_event("subscription.charged", "sub_test123", current_end=1572892200)
        resp = self._post_webhook(event, event_id="evt_charged")

        self.assertEqual(resp.status_code, 200)
        self.subscription.refresh_from_db()
        self.assertEqual(self.subscription.status, "active")
        self.assertIsNotNone(self.subscription.current_period_end)
        self.assertEqual(self.subscription.current_period_end.timestamp(), 1572892200)

    def test_cancelled_event_sets_status_cancelled(self):
        self.subscription.status = "active"
        self.subscription.save()
        event = _subscription_event("subscription.cancelled", "sub_test123")
        resp = self._post_webhook(event, event_id="evt_cancelled")

        self.assertEqual(resp.status_code, 200)
        self.subscription.refresh_from_db()
        self.assertEqual(self.subscription.status, "cancelled")

    def test_paused_event_sets_status_paused(self):
        self.subscription.status = "active"
        self.subscription.save()
        event = _subscription_event("subscription.paused", "sub_test123")
        resp = self._post_webhook(event, event_id="evt_paused")

        self.assertEqual(resp.status_code, 200)
        self.subscription.refresh_from_db()
        self.assertEqual(self.subscription.status, "paused")

    def test_duplicate_event_id_is_processed_only_once(self):
        event = _subscription_event("subscription.activated", "sub_test123")

        first = self._post_webhook(event, event_id="evt_dup")
        self.assertEqual(first.status_code, 200)
        self.subscription.refresh_from_db()
        self.assertEqual(self.subscription.status, "active")

        # Flip it back to simulate "no reprocessing happened" being observable.
        self.subscription.status = "paused"
        self.subscription.save()

        second = self._post_webhook(event, event_id="evt_dup")
        self.assertEqual(second.status_code, 200)

        self.subscription.refresh_from_db()
        self.assertEqual(
            self.subscription.status, "paused",
            "replayed event must not reprocess and flip status back to active",
        )
        self.assertEqual(
            ProcessedWebhookEvent.objects.filter(event_id="evt_dup").count(), 1
        )

    def test_unknown_razorpay_subscription_id_is_acknowledged_without_error(self):
        event = _subscription_event("subscription.activated", "sub_does_not_exist")
        resp = self._post_webhook(event, event_id="evt_unknown_sub")

        self.assertEqual(resp.status_code, 200)
        self.assertTrue(ProcessedWebhookEvent.objects.filter(event_id="evt_unknown_sub").exists())


@override_settings(
    MIDDLEWARE=_TEST_MIDDLEWARE,
    ROOT_URLCONF=_TEST_URLS,
    RAZORPAY_WEBHOOK_SECRET=_WEBHOOK_SECRET,
)
class RazorpayWebhookConcurrencyTests(TransactionTestCase):
    """
    Two near-simultaneous deliveries of the identical webhook event both pass
    the ProcessedWebhookEvent existence check before either has inserted its
    row (the TOCTOU window between the .exists() guard and the .create()
    call). The DB's unique constraint on event_id is what actually has to
    stop double-processing here — this test forces that window open with a
    barrier instead of hoping a race shows up under normal timing.
    """

    def setUp(self):
        self.plan = Plan.objects.create(
            plan_key="plan_test123", mode="test",
            razorpay_plan_id="plan_test123", name="Pro", amount_paise=49900,
        )
        self.subscription = Subscription.objects.create(
            user_id="race-user",
            plan=self.plan,
            razorpay_subscription_id="sub_test123",
            status="created",
        )

    def test_concurrent_identical_webhook_deliveries_apply_state_change_once(self):
        event = _subscription_event("subscription.activated", "sub_test123")
        body = json.dumps(event).encode()
        sig = _sign(body)
        event_id = "evt_race"

        barrier = threading.Barrier(2, timeout=10)
        real_exists = QuerySet.exists

        def synced_exists(qs_self):
            # Only the ProcessedWebhookEvent dedup lookup needs to be forced
            # into lockstep; letting every other .exists() call through
            # unsynchronized keeps this from deadlocking on unrelated queries.
            if qs_self.model is ProcessedWebhookEvent:
                barrier.wait()
            return real_exists(qs_self)

        outcomes = {}

        def send_request(key):
            client = APIClient()
            try:
                resp = client.generic(
                    "POST", "/api/payments/webhook", data=body,
                    content_type="application/json",
                    HTTP_X_RAZORPAY_SIGNATURE=sig,
                    HTTP_X_RAZORPAY_EVENT_ID=event_id,
                )
                outcomes[key] = resp.status_code
            except Exception as exc:  # noqa: BLE001 - must not vanish in the thread
                outcomes[key] = exc

        with mock.patch.object(QuerySet, "exists", synced_exists):
            t1 = threading.Thread(target=send_request, args=("a",))
            t2 = threading.Thread(target=send_request, args=("b",))
            t1.start()
            t2.start()
            t1.join(timeout=15)
            t2.join(timeout=15)

        for key, outcome in outcomes.items():
            self.assertNotIsInstance(
                outcome, Exception,
                f"request {key} raised instead of handling the race cleanly: {outcome!r}",
            )
        self.assertEqual(
            outcomes, {"a": 200, "b": 200},
            "both concurrent deliveries of the same event must be acknowledged with 200",
        )

        self.assertEqual(
            ProcessedWebhookEvent.objects.filter(event_id=event_id).count(), 1,
            "unique constraint should have let only one delivery record the event",
        )
        self.subscription.refresh_from_db()
        self.assertEqual(self.subscription.status, "active")


# ---------------------------------------------------------------------------
# payments.policy — SESS-01 revision
# ---------------------------------------------------------------------------

class CourseAccessAllowedTests(TestCase):

    def test_course_with_no_requirement_is_always_allowed(self):
        self.assertTrue(course_access_allowed("any-user", "LRDI"))

    def test_course_with_requirement_blocked_without_entitlement(self):
        with mock.patch("payments.policy.COURSE_ACCESS_REQUIREMENTS", {"LRDI": "course_access_lrdi"}):
            self.assertFalse(course_access_allowed("user-without-plan", "LRDI"))

    def test_course_with_requirement_allowed_with_entitlement(self):
        plan = Plan.objects.create(
            plan_key="lrdi_plan", mode="test",
            razorpay_plan_id="lrdi_plan", name="LRDI Plan", amount_paise=0,
        )
        PlanEntitlement.objects.create(plan=plan, entitlement_key="course_access_lrdi")
        Subscription.objects.create(user_id="user-with-lrdi", plan=plan, status="active")

        with mock.patch("payments.policy.COURSE_ACCESS_REQUIREMENTS", {"LRDI": "course_access_lrdi"}):
            self.assertTrue(course_access_allowed("user-with-lrdi", "LRDI"))


class CanReleaseExtraTests(TestCase):
    """
    Exercises can_release_extra's three refusal reasons plus the happy path.
    Uses real CourseEnrollment/DailySession rows since the policy queries
    them directly.
    """

    def setUp(self):
        from enrollments.models import CourseEnrollment

        self.user = User.objects.create(email=f"policy_{uuid.uuid4().hex[:8]}@example.com", name="Policy User")
        self.enrollment = CourseEnrollment.objects.create(user=self.user, course="Mathematics")
        self.plan = Plan.objects.create(
            plan_key="premium_plan", mode="test",
            razorpay_plan_id="premium_plan", name="Premium", amount_paise=10000,
        )

    def _grant_multi_session_entitlement(self):
        PlanEntitlement.objects.create(plan=self.plan, entitlement_key=MULTI_SESSION_ENTITLEMENT_KEY)
        Subscription.objects.create(user_id=str(self.user.id), plan=self.plan, status="active")

    def test_free_user_gets_no_entitlement(self):
        ok, reason = can_release_extra(self.user.id, self.enrollment)
        self.assertFalse(ok)
        self.assertEqual(reason, "no_entitlement")

    def test_entitled_user_with_in_progress_session_is_blocked(self):
        from catalyst.utils import india_today
        from roadmap.models import DailySession

        self._grant_multi_session_entitlement()
        DailySession.objects.create(
            user=self.user, enrollment=self.enrollment, subject="Mathematics",
            date=india_today(), payload_json={}, status=DailySession.Status.IN_PROGRESS,
        )

        ok, reason = can_release_extra(self.user.id, self.enrollment)
        self.assertFalse(ok)
        self.assertEqual(reason, "open_in_progress")

    def test_entitled_user_at_daily_cap_is_blocked(self):
        from catalyst.utils import india_today
        from roadmap.models import DailySession

        self._grant_multi_session_entitlement()
        for _ in range(5):
            DailySession.objects.create(
                user=self.user, enrollment=self.enrollment, subject="Mathematics",
                date=india_today(), payload_json={}, status=DailySession.Status.COMPLETED,
                session_date=india_today(),
            )

        ok, reason = can_release_extra(self.user.id, self.enrollment)
        self.assertFalse(ok)
        self.assertEqual(reason, "daily_limit")

    def test_entitled_user_under_cap_with_no_open_session_is_allowed(self):
        self._grant_multi_session_entitlement()

        ok, reason = can_release_extra(self.user.id, self.enrollment)
        self.assertTrue(ok)
        self.assertIsNone(reason)


# ---------------------------------------------------------------------------
# seed_plans command — PAY-08
# ---------------------------------------------------------------------------

class SeedPlansCommandTests(TestCase):
    """
    PLAN_DEFINITIONS' two plans already exist on Razorpay (live mode) — this
    command never calls the Razorpay create-plan API, it only records the
    given razorpay_plan_id and wires up entitlements.
    """

    def test_seeds_both_live_plans_with_entitlements(self):
        call_command("seed_plans", mode="live")

        pro = Plan.objects.get(plan_key="catalyst_pro_monthly", mode="live")
        self.assertEqual(pro.razorpay_plan_id, "plan_UH5zVnHRiVByh0")
        self.assertEqual(pro.amount_paise, 40000)
        self.assertEqual(pro.currency, "INR")
        self.assertEqual(pro.period, "monthly")
        self.assertEqual(pro.interval, 1)
        self.assertTrue(
            PlanEntitlement.objects.filter(
                plan=pro, entitlement_key=ENTITLEMENT_KEYS.MULTI_SESSION_PER_DAY,
            ).exists()
        )

        ace = Plan.objects.get(plan_key="catalyst_ace_quarterly", mode="live")
        self.assertEqual(ace.razorpay_plan_id, "plan_TywhyVJ3IQjaHQ")
        self.assertEqual(ace.amount_paise, 100000)
        self.assertEqual(ace.interval, 3)

    def test_rerunning_seed_creates_no_duplicates(self):
        call_command("seed_plans", mode="live")
        call_command("seed_plans", mode="live")

        self.assertEqual(Plan.objects.filter(mode="live").count(), len(PLAN_DEFINITIONS))
        for plan_key, entitlements in PLAN_ENTITLEMENTS.items():
            plan = Plan.objects.get(plan_key=plan_key, mode="live")
            self.assertEqual(PlanEntitlement.objects.filter(plan=plan).count(), len(entitlements))

    def test_mode_with_no_configured_razorpay_id_skips_without_error(self):
        # Neither plan has a test-mode razorpay_plan_id configured yet —
        # seeding test mode today must skip cleanly, not crash or create a
        # half-populated row.
        call_command("seed_plans", mode="test")
        self.assertEqual(Plan.objects.filter(mode="test").count(), 0)


# ---------------------------------------------------------------------------
# Mode guard — PAY-08
# ---------------------------------------------------------------------------

class PlanModeGuardTests(TestCase):

    def setUp(self):
        self.live_plan = Plan.objects.create(
            plan_key="mode_guard_live", mode="live",
            razorpay_plan_id="plan_live_fixture", name="Live Fixture", amount_paise=40000,
        )
        self.test_plan = Plan.objects.create(
            plan_key="mode_guard_test", mode="test",
            razorpay_plan_id="plan_test_fixture", name="Test Fixture", amount_paise=40000,
        )

    @override_settings(RAZORPAY_KEY_ID="rzp_live_fixture")
    def test_live_key_with_test_plan_raises(self):
        self.assertEqual(current_mode(), "live")
        with self.assertRaises(PlanModeMismatchError):
            assert_plan_mode_matches_active_key(self.test_plan)

    @override_settings(RAZORPAY_KEY_ID="rzp_test_fixture")
    def test_test_key_with_live_plan_raises(self):
        self.assertEqual(current_mode(), "test")
        with self.assertRaises(PlanModeMismatchError):
            assert_plan_mode_matches_active_key(self.live_plan)

    @override_settings(RAZORPAY_KEY_ID="rzp_live_fixture")
    def test_live_key_with_live_plan_does_not_raise(self):
        assert_plan_mode_matches_active_key(self.live_plan)

    @override_settings(RAZORPAY_KEY_ID="not_a_recognized_prefix")
    def test_unrecognized_key_prefix_raises(self):
        with self.assertRaises(PlanModeMismatchError):
            current_mode()

    @override_settings(
        MIDDLEWARE=_TEST_MIDDLEWARE, ROOT_URLCONF=_TEST_URLS,
        RAZORPAY_WEBHOOK_SECRET=_WEBHOOK_SECRET, RAZORPAY_KEY_ID="rzp_live_fixture",
        PAYMENTS_MODE="on",
    )
    def test_create_subscription_endpoint_refuses_mismatched_plan(self):
        client = APIClient()
        user = _make_user()
        client.force_authenticate(user=user)

        resp = client.post("/api/payments/subscriptions", {"plan_id": str(self.test_plan.id)})

        self.assertEqual(resp.status_code, 409)
        self.assertFalse(Subscription.objects.filter(plan=self.test_plan).exists())


# ---------------------------------------------------------------------------
# Subscribe -> entitlement unlock — PAY-08 DoD
# ---------------------------------------------------------------------------

@override_settings(
    MIDDLEWARE=_TEST_MIDDLEWARE,
    ROOT_URLCONF=_TEST_URLS,
    RAZORPAY_WEBHOOK_SECRET=_WEBHOOK_SECRET,
    RAZORPAY_KEY_ID="rzp_test_fixture",
    PAYMENTS_MODE="on",
)
class SubscribeUnlocksEntitlementTests(TestCase):
    """
    DoD: subscribe through the existing checkout in test mode, then
    has_entitlement(user, 'multi_session_per_day') is True. For a user who
    hasn't subscribed it's False.
    """

    def setUp(self):
        self.client = APIClient()
        self.user = _make_user()
        self.client.force_authenticate(user=self.user)
        self.plan = Plan.objects.create(
            plan_key="pro_monthly_dod", mode="test",
            razorpay_plan_id="plan_test_dod", name="Catalyst Pro", amount_paise=40000,
        )
        PlanEntitlement.objects.create(
            plan=self.plan, entitlement_key=ENTITLEMENT_KEYS.MULTI_SESSION_PER_DAY,
        )

    @mock.patch("payments.views.get_razorpay_client")
    def test_subscribing_then_activating_unlocks_entitlement(self, mock_get_client):
        mock_client = mock.Mock()
        mock_client.subscription.create.return_value = {"id": "sub_dod_test"}
        mock_get_client.return_value = mock_client

        resp = self.client.post("/api/payments/subscriptions", {"plan_id": str(self.plan.id)})
        self.assertEqual(resp.status_code, 200)

        # create_subscription only creates status="created" — activation is
        # driven by the Razorpay webhook in production; simulate that step
        # directly rather than re-deriving the webhook test here.
        Subscription.objects.filter(razorpay_subscription_id="sub_dod_test").update(status="active")

        self.assertTrue(has_entitlement(str(self.user.id), ENTITLEMENT_KEYS.MULTI_SESSION_PER_DAY))

    def test_user_without_subscription_has_no_entitlement(self):
        other_user = _make_user()
        self.assertFalse(has_entitlement(str(other_user.id), ENTITLEMENT_KEYS.MULTI_SESSION_PER_DAY))


# ---------------------------------------------------------------------------
# Entitlement-key coverage — PAY-08
# ---------------------------------------------------------------------------

class PlanEntitlementCoverageTest(TestCase):
    """
    Stops a future entitlement gate from shipping without being added to a
    plan: every entitlement_key actually passed to has_entitlement() in the
    codebase must be granted by at least one PLAN_ENTITLEMENTS entry.
    """

    def test_every_referenced_entitlement_key_is_covered_by_a_plan(self):
        root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        referenced_keys = collect_has_entitlement_keys(root_dir)
        covered_keys = set().union(*PLAN_ENTITLEMENTS.values()) if PLAN_ENTITLEMENTS else set()

        uncovered = referenced_keys - covered_keys
        self.assertEqual(
            uncovered, set(),
            f"has_entitlement() references {uncovered!r} but no PLAN_ENTITLEMENTS "
            "entry grants it — a new entitlement gate shipped without being added to a plan.",
        )


# ---------------------------------------------------------------------------
# Payments kill switch — PAY-16
# ---------------------------------------------------------------------------

class PaymentsKillSwitchUnitTests(TestCase):
    """payments_enabled_for_user directly, with mode/allowlist overridden
    per-call so "unset" can be tested without monkeypatching settings."""

    def test_unset_mode_defaults_to_off(self):
        # No override: exercises the real settings.PAYMENTS_MODE, which
        # resolves to "off" because PAYMENTS_MODE isn't set in .env —
        # this is the actual "unset means off" behavior, not a simulation.
        self.assertEqual(settings.PAYMENTS_MODE, "off")
        self.assertFalse(payments_enabled_for_user("any-user"))

    def test_off_mode_blocks_everyone(self):
        self.assertFalse(payments_enabled_for_user("user-1", mode="off"))
        self.assertFalse(payments_enabled_for_user("user-1", mode="off", allowlist={"user-1"}))

    def test_on_mode_allows_everyone(self):
        self.assertTrue(payments_enabled_for_user("whoever", mode="on"))

    def test_allowlist_mode_only_allows_listed_users(self):
        allowlist = {"user-1", "user-2"}
        self.assertTrue(payments_enabled_for_user("user-1", mode="allowlist", allowlist=allowlist))
        self.assertFalse(payments_enabled_for_user("user-3", mode="allowlist", allowlist=allowlist))

    def test_unrecognized_mode_fails_closed(self):
        self.assertFalse(payments_enabled_for_user("user-1", mode="not_a_real_mode"))


@override_settings(
    MIDDLEWARE=_TEST_MIDDLEWARE,
    ROOT_URLCONF=_TEST_URLS,
    RAZORPAY_WEBHOOK_SECRET=_WEBHOOK_SECRET,
    RAZORPAY_KEY_ID="rzp_test_fixture",
)
class CreateSubscriptionKillSwitchTests(TestCase):

    def setUp(self):
        self.client = APIClient()
        self.user = _make_user()
        self.client.force_authenticate(user=self.user)
        self.plan = Plan.objects.create(
            plan_key="kill_switch_fixture", mode="test",
            razorpay_plan_id="plan_kill_switch", name="Pro", amount_paise=40000,
        )

    def _post(self):
        return self.client.post("/api/payments/subscriptions", {"plan_id": str(self.plan.id)})

    @override_settings(PAYMENTS_MODE="off")
    def test_off_mode_returns_503(self):
        resp = self._post()
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(resp.json()["code"], "payments_disabled")
        self.assertFalse(Subscription.objects.exists())

    @override_settings(PAYMENTS_MODE="allowlist", PAYMENTS_ALLOWLIST=frozenset())
    def test_allowlist_mode_blocks_user_not_on_list(self):
        resp = self._post()
        self.assertEqual(resp.status_code, 503)
        self.assertFalse(Subscription.objects.exists())

    @mock.patch("payments.views.get_razorpay_client")
    def test_allowlist_mode_allows_listed_user(self, mock_get_client):
        mock_client = mock.Mock()
        mock_client.subscription.create.return_value = {"id": "sub_allowlisted"}
        mock_get_client.return_value = mock_client

        with override_settings(PAYMENTS_MODE="allowlist", PAYMENTS_ALLOWLIST=frozenset({str(self.user.id)})):
            resp = self._post()

        self.assertEqual(resp.status_code, 200)
        self.assertTrue(Subscription.objects.filter(razorpay_subscription_id="sub_allowlisted").exists())

    @mock.patch("payments.views.get_razorpay_client")
    def test_on_mode_allows_everyone(self, mock_get_client):
        mock_client = mock.Mock()
        mock_client.subscription.create.return_value = {"id": "sub_on_mode"}
        mock_get_client.return_value = mock_client

        with override_settings(PAYMENTS_MODE="on"):
            resp = self._post()

        self.assertEqual(resp.status_code, 200)
        self.assertTrue(Subscription.objects.filter(razorpay_subscription_id="sub_on_mode").exists())


@override_settings(
    MIDDLEWARE=_TEST_MIDDLEWARE,
    ROOT_URLCONF=_TEST_URLS,
    RAZORPAY_WEBHOOK_SECRET=_WEBHOOK_SECRET,
)
class WebhookIgnoresKillSwitchTests(TestCase):
    """
    A signed webhook must keep processing regardless of PAYMENTS_MODE — an
    existing paid subscriber syncing status/renewal/cancellation must never
    be blocked by this switch, which only ever gates NEW checkouts.
    """

    def setUp(self):
        self.client = APIClient()
        self.plan = Plan.objects.create(
            plan_key="webhook_kill_switch_fixture", mode="test",
            razorpay_plan_id="plan_webhook_kill_switch", name="Pro", amount_paise=40000,
        )

    def _post_signed_webhook(self, subscription, event_id):
        self.subscription = Subscription.objects.create(
            user_id="webhook-kill-switch-user",
            plan=self.plan,
            razorpay_subscription_id=subscription,
            status="created",
        )
        event = _subscription_event("subscription.activated", subscription)
        body = json.dumps(event).encode()
        return self.client.generic(
            "POST", "/api/payments/webhook", data=body, content_type="application/json",
            HTTP_X_RAZORPAY_SIGNATURE=_sign(body), HTTP_X_RAZORPAY_EVENT_ID=event_id,
        )

    @override_settings(PAYMENTS_MODE="off")
    def test_webhook_processes_in_off_mode(self):
        resp = self._post_signed_webhook("sub_off_mode", "evt_off_mode")
        self.assertEqual(resp.status_code, 200)
        self.subscription.refresh_from_db()
        self.assertEqual(self.subscription.status, "active")

    @override_settings(PAYMENTS_MODE="allowlist", PAYMENTS_ALLOWLIST=frozenset())
    def test_webhook_processes_in_allowlist_mode_even_when_user_not_listed(self):
        resp = self._post_signed_webhook("sub_allowlist_mode", "evt_allowlist_mode")
        self.assertEqual(resp.status_code, 200)
        self.subscription.refresh_from_db()
        self.assertEqual(self.subscription.status, "active")

    @override_settings(PAYMENTS_MODE="on")
    def test_webhook_processes_in_on_mode(self):
        resp = self._post_signed_webhook("sub_on_mode", "evt_on_mode")
        self.assertEqual(resp.status_code, 200)
        self.subscription.refresh_from_db()
        self.assertEqual(self.subscription.status, "active")
