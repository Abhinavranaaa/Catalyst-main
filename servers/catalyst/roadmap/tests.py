import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone as dt_timezone
from types import SimpleNamespace
from unittest.mock import patch
from django.db import connection
from django.test import TestCase, TransactionTestCase
from django.utils import timezone
from rest_framework.test import APIClient
from catalyst.utils import india_today
from enrollments.models import CourseEnrollment
from question.models import AttachmentType, Question, QuestionAttachment, QuestionSet
from roadmap.models import DailySession, Roadmap, RoadmapQuestion
from users.models import User
from roadmap.service.generate import reshape_roadmap_for_response, sync_roadmap_json_with_question_status
from roadmap.service.dailySessionGenerator import (
    claim_generation_slot, resolve_set_membership, _build_and_finalize_session, _format_question,
)

# Kept so a test can run it where RealGuardTestCase has stubbed the module's copy.
REAL_FINALIZE = _build_and_finalize_session


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def make_user():
    return User.objects.create(
        email=f"test_{uuid.uuid4().hex[:8]}@example.com",
        password="testpass",
        name="Test User",
    )


def make_question(**kwargs):
    defaults = dict(
        topic="Algebra",
        subject="Mathematics",
        difficulty=3,
        options=["A", "B", "C", "D"],
        correct_index=1,
        text="What is 3 + 3?",
        explanation=None,
        distractor_explanations=None,
        bloom_level=None,
    )
    defaults.update(kwargs)
    return Question.objects.create(**defaults)


def make_raw_roadmap(question_id: str, question_text: str = "Q?", topic: str = "Algebra"):
    """Returns an LLM-style raw roadmap (input to reshape_roadmap_for_response)."""
    return {
        "roadmap_title": "Test Roadmap",
        "blocks": [
            {
                "block_title": "Block 1",
                "block_description": "Intro block",
                "questions": [
                    {
                        "question_id": question_id,
                        "question_text": question_text,
                        "topic": topic,
                    }
                ],
            }
        ],
    }


# ---------------------------------------------------------------------------
# reshape_roadmap_for_response
# ---------------------------------------------------------------------------

class ReshapeRoadmapForResponseTest(TestCase):

    def test_explanation_included_in_output(self):
        """Questions with an explanation from the FastAPI service are included in the reshaped output."""
        q = make_question(explanation="Because 3 + 3 equals 6.")
        raw = make_raw_roadmap(str(q.id), q.text, q.topic)
        question_lookup = {str(q.id): q}

        result = reshape_roadmap_for_response(raw, question_lookup)

        questions = result["roadmapItems"][0]["questions"]
        self.assertEqual(len(questions), 1)
        self.assertEqual(questions[0]["explanation"], "Because 3 + 3 equals 6.")

    def test_explanation_defaults_to_empty_string_when_null(self):
        """Questions not yet enriched return an empty string, not None."""
        q = make_question(explanation=None)
        raw = make_raw_roadmap(str(q.id))
        question_lookup = {str(q.id): q}

        result = reshape_roadmap_for_response(raw, question_lookup)

        questions = result["roadmapItems"][0]["questions"]
        self.assertEqual(questions[0]["explanation"], "")

    def test_difficulty_comes_from_db_not_llm(self):
        """Difficulty stored on the Question model is used, not whatever the LLM put in the block."""
        q = make_question(difficulty=5)
        raw = make_raw_roadmap(str(q.id))
        question_lookup = {str(q.id): q}

        result = reshape_roadmap_for_response(raw, question_lookup)

        questions = result["roadmapItems"][0]["questions"]
        self.assertEqual(questions[0]["difficulty"], "hard")

    def test_correct_index_and_options_from_db(self):
        """correct_index and options are always taken from the DB, never from the LLM payload."""
        q = make_question(options=["X", "Y", "Z"], correct_index=2)
        raw = make_raw_roadmap(str(q.id))
        question_lookup = {str(q.id): q}

        result = reshape_roadmap_for_response(raw, question_lookup)

        q_out = result["roadmapItems"][0]["questions"][0]
        self.assertEqual(q_out["options"], ["X", "Y", "Z"])
        self.assertEqual(q_out["correct_index"], 2)

    def test_unknown_question_id_is_skipped(self):
        """Questions referenced by the LLM but missing from the DB are silently dropped."""
        raw = make_raw_roadmap("00000000-0000-0000-0000-000000000000")
        result = reshape_roadmap_for_response(raw, {})
        self.assertEqual(result["roadmapItems"][0]["questions"], [])

    def test_distractor_explanations_included_in_output(self):
        q = make_question(distractor_explanations="B is wrong because..., C is wrong because...")
        raw = make_raw_roadmap(str(q.id), q.text, q.topic)

        result = reshape_roadmap_for_response(raw, {str(q.id): q})

        q_out = result["roadmapItems"][0]["questions"][0]
        self.assertEqual(q_out["distractor_explanations"], "B is wrong because..., C is wrong because...")

    def test_distractor_explanations_defaults_to_empty_string_when_null(self):
        q = make_question(distractor_explanations=None)
        raw = make_raw_roadmap(str(q.id))

        result = reshape_roadmap_for_response(raw, {str(q.id): q})

        self.assertEqual(result["roadmapItems"][0]["questions"][0]["distractor_explanations"], "")

    def test_bloom_level_included_in_output(self):
        q = make_question(bloom_level=3)
        raw = make_raw_roadmap(str(q.id))

        result = reshape_roadmap_for_response(raw, {str(q.id): q})

        self.assertEqual(result["roadmapItems"][0]["questions"][0]["bloom_level"], 3)

    def test_bloom_level_is_none_when_not_set(self):
        q = make_question(bloom_level=None)
        raw = make_raw_roadmap(str(q.id))

        result = reshape_roadmap_for_response(raw, {str(q.id): q})

        self.assertIsNone(result["roadmapItems"][0]["questions"][0]["bloom_level"])

    def test_attachments_included_in_output(self):
        q = make_question()
        QuestionAttachment.objects.create(
            question=q,
            attachment_type=AttachmentType.TEXT,
            inline_content="See diagram.",
            metadata={"format": "plain"},
            order=0,
        )
        raw = make_raw_roadmap(str(q.id))

        result = reshape_roadmap_for_response(raw, {str(q.id): q})

        attachments = result["roadmapItems"][0]["questions"][0]["attachments"]
        self.assertEqual(len(attachments), 1)
        self.assertEqual(attachments[0]["type"], "text")
        self.assertEqual(attachments[0]["content"], "See diagram.")


# ---------------------------------------------------------------------------
# sync_roadmap_json_with_question_status
# ---------------------------------------------------------------------------

class SyncRoadmapJsonTest(TestCase):

    def _make_roadmap_with_question(self, difficulty=3, explanation=None,
                                     distractor_explanations=None, bloom_level=None,
                                     status="unanswered"):
        user = make_user()
        q = make_question(
            difficulty=difficulty,
            explanation=explanation,
            distractor_explanations=distractor_explanations,
            bloom_level=bloom_level,
        )
        generated_json = {
            "roadmapItems": [
                {
                    "id": "block-001",
                    "title": "Block 1",
                    "questions": [
                        {
                            "id": str(q.id),
                            "question_text": q.text,
                            "difficulty": "easy",                  # stale — should be overwritten
                            "explanation": "old text",             # stale — should be overwritten
                            "distractor_explanations": "old text", # stale — should be overwritten
                            "bloom_level": 99,                     # stale — should be overwritten
                            "status": "unanswered",
                        }
                    ],
                }
            ]
        }
        roadmap = Roadmap.objects.create(
            user=user,
            title="Test",
            generated_json=generated_json,
            subject="Mathematics",
        )
        RoadmapQuestion.objects.create(roadmap=roadmap, question=q, status=status)
        return roadmap, q

    def test_sync_updates_explanation_from_db(self):
        """After FastAPI enriches a question, sync pulls the new explanation into the JSON."""
        roadmap, q = self._make_roadmap_with_question(explanation="Correct because 3+3=6.")

        result = sync_roadmap_json_with_question_status(roadmap)

        q_out = result["roadmapItems"][0]["questions"][0]
        self.assertEqual(q_out["explanation"], "Correct because 3+3=6.")

    def test_sync_updates_difficulty_from_db(self):
        """After FastAPI re-analyses difficulty, sync replaces the stale value in JSON."""
        roadmap, q = self._make_roadmap_with_question(difficulty=5)

        result = sync_roadmap_json_with_question_status(roadmap)

        q_out = result["roadmapItems"][0]["questions"][0]
        self.assertEqual(q_out["difficulty"], "hard")

    def test_sync_updates_status_to_answered(self):
        """Questions marked answered in RoadmapQuestion are reflected in the JSON."""
        roadmap, q = self._make_roadmap_with_question(status="answered")

        result = sync_roadmap_json_with_question_status(roadmap)

        q_out = result["roadmapItems"][0]["questions"][0]
        self.assertEqual(q_out["status"], "answered")

    def test_sync_status_defaults_to_unanswered_when_rq_missing(self):
        """If somehow a question has no RoadmapQuestion row, status falls back to 'unanswered'."""
        user = make_user()
        q = make_question()
        generated_json = {
            "roadmapItems": [
                {
                    "questions": [
                        {"id": str(q.id), "status": "answered"}
                    ]
                }
            ]
        }
        roadmap = Roadmap.objects.create(
            user=user, title="Test", generated_json=generated_json, subject="Math"
        )
        # Intentionally no RoadmapQuestion created

        result = sync_roadmap_json_with_question_status(roadmap)

        q_out = result["roadmapItems"][0]["questions"][0]
        self.assertEqual(q_out["status"], "unanswered")

    def test_sync_updates_distractor_explanations_from_db(self):
        """After enrichment, sync pulls the new distractor_explanations into the JSON."""
        roadmap, q = self._make_roadmap_with_question(distractor_explanations="B wrong, C wrong")

        result = sync_roadmap_json_with_question_status(roadmap)

        q_out = result["roadmapItems"][0]["questions"][0]
        self.assertEqual(q_out["distractor_explanations"], "B wrong, C wrong")

    def test_sync_updates_bloom_level_from_db(self):
        """After enrichment, sync pulls the new bloom_level into the JSON."""
        roadmap, q = self._make_roadmap_with_question(bloom_level=4)

        result = sync_roadmap_json_with_question_status(roadmap)

        self.assertEqual(result["roadmapItems"][0]["questions"][0]["bloom_level"], 4)

    def test_sync_returns_empty_dict_when_no_generated_json(self):
        user = make_user()
        roadmap = Roadmap.objects.create(
            user=user, title="Empty", generated_json=None, subject="Math"
        )
        result = sync_roadmap_json_with_question_status(roadmap)
        self.assertEqual(result, {})


# ---------------------------------------------------------------------------
# claim_generation_slot — SESS-01
# ---------------------------------------------------------------------------

class ClaimGenerationSlotAvailableOnTest(TestCase):

    def test_available_on_is_set_to_the_claimed_date(self):
        """A claimed GENERATING row has available_on == the date it was claimed for."""
        user = make_user()
        enrollment = CourseEnrollment.objects.create(user=user, course="Mathematics")
        today = timezone.now().date()

        session = claim_generation_slot(enrollment, today)

        self.assertEqual(session.available_on, today)
        self.assertEqual(session.status, DailySession.Status.GENERATING)

    def test_second_claim_for_same_enrollment_fails_while_first_is_open(self):
        """one_open_session_per_enrollment: a second claim is rejected while any
        GENERATING/READY/IN_PROGRESS row is open for the enrollment, regardless of date."""
        user = make_user()
        enrollment = CourseEnrollment.objects.create(user=user, course="Mathematics")
        today = timezone.now().date()

        first = claim_generation_slot(enrollment, today)
        second = claim_generation_slot(enrollment, today + timedelta(days=1))

        self.assertIsNotNone(first)
        self.assertIsNone(second)


# ---------------------------------------------------------------------------
# india_today — SESS-01
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# prepare_next_session — SESS-02
# ---------------------------------------------------------------------------

class PrepareNextSessionTest(TestCase):

    def setUp(self):
        from rest_framework.test import APIRequestFactory, force_authenticate
        self.factory = APIRequestFactory()
        self.force_authenticate = force_authenticate
        self.user = make_user()
        self.enrollment = CourseEnrollment.objects.create(user=self.user, course="Mathematics")

    def _completed_session(self, session_date=None, user=None, enrollment=None):
        session_date = session_date or india_today()
        return DailySession.objects.create(
            user=user or self.user,
            enrollment=enrollment if enrollment is not None else self.enrollment,
            subject="Mathematics",
            date=session_date,
            session_date=session_date,
            payload_json={},
            status=DailySession.Status.COMPLETED,
            is_completed=True,
        )

    def _call(self, session_id, user=None):
        from roadmap.views import prepare_next_session
        request = self.factory.post(f"/api/sessions/{session_id}/prepare-next")
        self.force_authenticate(request, user=user or self.user)
        return prepare_next_session(request, session_id)

    def test_generates_next_day_session_once(self):
        # The guard runs in a worker thread (separate DB connection), so the
        # view-layer test mocks it and asserts the seam: status + the
        # available_on/purpose it's invoked with. The guard's own
        # one-open-slot claim (generate-once under concurrency) is covered by
        # ClaimGenerationSlotAvailableOnTest / the SESS-01 guard tests.
        session = self._completed_session(session_date=india_today())

        with patch(
            "roadmap.views.generate_daily_session",
            return_value=({"sessionId": "n"}, SimpleNamespace(session_id="n", id=1)),
        ) as mock_gen:
            response = self._call(session.session_id)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["status"], "ready")
        mock_gen.assert_called_once()
        _, kwargs = mock_gen.call_args
        self.assertEqual(kwargs["available_on"], india_today() + timedelta(days=1))
        self.assertEqual(kwargs["purpose"], "NEXT_DAY")

    def test_second_call_is_already_ready_and_does_not_generate(self):
        session = self._completed_session()
        DailySession.objects.create(
            user=self.user, enrollment=self.enrollment, subject="Mathematics",
            date=india_today() + timedelta(days=1), payload_json={"sessionId": "x"},
            status=DailySession.Status.READY, available_on=india_today() + timedelta(days=1),
        )

        with patch("roadmap.views.generate_daily_session") as mock_gen:
            response = self._call(session.session_id)

        self.assertEqual(response.data["status"], "already_ready")
        mock_gen.assert_not_called()

    def test_in_progress_open_row_reports_in_progress(self):
        session = self._completed_session()
        DailySession.objects.create(
            user=self.user, enrollment=self.enrollment, subject="Mathematics",
            date=india_today(), payload_json={}, status=DailySession.Status.GENERATING,
        )

        with patch("roadmap.views.generate_daily_session") as mock_gen:
            response = self._call(session.session_id)

        self.assertEqual(response.data["status"], "in_progress")
        mock_gen.assert_not_called()

    def test_non_owner_gets_404(self):
        other = make_user()
        other_enrollment = CourseEnrollment.objects.create(user=other, course="Mathematics")
        session = self._completed_session(user=other, enrollment=other_enrollment)

        response = self._call(session.session_id, user=self.user)
        self.assertEqual(response.status_code, 404)

    def test_non_completed_session_gets_409(self):
        session = DailySession.objects.create(
            user=self.user, enrollment=self.enrollment, subject="Mathematics",
            date=india_today(), payload_json={}, status=DailySession.Status.IN_PROGRESS,
        )
        response = self._call(session.session_id)
        self.assertEqual(response.status_code, 409)

    def test_locked_when_course_access_lapsed(self):
        session = self._completed_session()
        with patch("payments.policy.COURSE_ACCESS_REQUIREMENTS", {"Mathematics": "course_access_math"}), \
             patch("roadmap.views.generate_daily_session") as mock_gen:
            response = self._call(session.session_id)

        self.assertEqual(response.data["status"], "locked")
        mock_gen.assert_not_called()

    def test_uses_session_date_plus_one_even_when_skipping_days(self):
        # session_date deliberately in the past — target must still be
        # session_date + 1, not based on today.
        past = india_today() - timedelta(days=5)
        session = self._completed_session(session_date=past)

        with patch(
            "roadmap.views.generate_daily_session",
            return_value=({"sessionId": "n"}, SimpleNamespace(session_id="n", id=1)),
        ) as mock_gen:
            response = self._call(session.session_id)

        self.assertEqual(response.data["status"], "ready")
        _, kwargs = mock_gen.call_args
        self.assertEqual(kwargs["available_on"], past + timedelta(days=1))


# ---------------------------------------------------------------------------
# get_today_session response fields — SESS-03
# ---------------------------------------------------------------------------

from django.test import override_settings


class TodaySessionStateFieldsTest(TestCase):

    def setUp(self):
        from rest_framework.test import APIRequestFactory, force_authenticate
        self.factory = APIRequestFactory()
        self.force_authenticate = force_authenticate
        self.user = make_user()
        self.enrollment = CourseEnrollment.objects.create(user=self.user, course="Mathematics")

    # ── helpers ──────────────────────────────────────────────────────────────

    def _payload(self, session_id="s"):
        return {
            "sessionId": str(session_id),
            "subject": "Mathematics",
            "questionCount": 5,
            "estimatedMinutes": 6,
            "bloomsRange": {"min": 1, "max": 3},
            "weeklyProgress": 2,
            "focusAreas": [{"topic": "Algebra", "type": "new", "questionCount": 5}],
        }

    def _session(self, status, available_on=None, session_date=None, is_completed=False):
        return DailySession.objects.create(
            user=self.user, enrollment=self.enrollment, subject="Mathematics",
            date=available_on or india_today(), payload_json=self._payload(uuid.uuid4()),
            status=status, available_on=available_on, session_date=session_date,
            is_completed=is_completed,
            completion_accuracy=80 if is_completed else None,
            completion_questions=5 if is_completed else None,
        )

    def _entitle(self):
        from payments.models import Plan, PlanEntitlement, Subscription
        from payments.policy import MULTI_SESSION_ENTITLEMENT_KEY
        plan = Plan.objects.create(
            plan_key=f"prem_{uuid.uuid4().hex[:6]}", mode="test",
            razorpay_plan_id=f"prem_{uuid.uuid4().hex[:6]}", name="Premium", amount_paise=10000,
        )
        PlanEntitlement.objects.create(plan=plan, entitlement_key=MULTI_SESSION_ENTITLEMENT_KEY)
        Subscription.objects.create(user_id=str(self.user.id), plan=plan, status="active")

    def _get(self):
        from roadmap.views import get_today_session
        req = self.factory.get("/api/sessions/today", {"enrollment_id": str(self.enrollment.id)})
        self.force_authenticate(req, user=self.user)
        return get_today_session(req)

    def _no_generation(self):
        """Patches both generation seams and asserts neither is called."""
        from contextlib import ExitStack
        stack = ExitStack()
        mock_gen = stack.enter_context(patch("roadmap.views.generate_daily_session"))
        mock_claim = stack.enter_context(patch(
            "roadmap.service.dailySessionGenerator.claim_generation_slot",
        ))
        return stack, mock_gen, mock_claim

    # ── four main branches ───────────────────────────────────────────────────

    def test_resume_branch(self):
        self._session(DailySession.Status.IN_PROGRESS)
        stack, mock_gen, mock_claim = self._no_generation()
        with stack:
            resp = self._get()
        self.assertEqual(resp.data["status"], "resume")
        self.assertEqual(resp.data["state"], "resume")
        mock_gen.assert_not_called()
        mock_claim.assert_not_called()

    def test_start_branch(self):
        self._session(DailySession.Status.READY, available_on=india_today())
        stack, mock_gen, mock_claim = self._no_generation()
        with stack:
            resp = self._get()
        self.assertEqual(resp.data["state"], "start")
        mock_gen.assert_not_called()
        mock_claim.assert_not_called()

    def test_review_branch(self):
        self._session(
            DailySession.Status.COMPLETED, session_date=india_today(), is_completed=True,
        )
        stack, mock_gen, mock_claim = self._no_generation()
        with stack:
            resp = self._get()
        self.assertEqual(resp.data["status"], "already_completed")
        self.assertEqual(resp.data["state"], "review")
        mock_gen.assert_not_called()
        mock_claim.assert_not_called()

    def test_fallback_branch_generates_and_returns_start(self):
        # Fresh enrollment, nothing open → claim + synchronous generation.
        fake_session = SimpleNamespace(status="READY", is_completed=False)
        with patch(
            "roadmap.views.generate_daily_session",
            return_value=(self._payload(uuid.uuid4()), fake_session),
        ) as mock_gen:
            resp = self._get()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["state"], "start")
        mock_gen.assert_called_once()
        _, kwargs = mock_gen.call_args
        self.assertEqual(kwargs["available_on"], india_today())

    # ── field correctness: free vs entitled ──────────────────────────────────

    def test_all_fields_present_free_user(self):
        self._session(DailySession.Status.READY, available_on=india_today())
        stack, _, _ = self._no_generation()
        with stack:
            resp = self._get()
        for key in ("state", "sessions_today", "daily_limit", "can_request_another", "upgrade_available"):
            self.assertIn(key, resp.data)
        self.assertEqual(resp.data["daily_limit"], 1)
        self.assertEqual(resp.data["can_request_another"], False)

    def test_daily_limit_five_for_entitled(self):
        self._entitle()
        self._session(DailySession.Status.READY, available_on=india_today())
        stack, _, _ = self._no_generation()
        with stack:
            resp = self._get()
        self.assertEqual(resp.data["daily_limit"], 5)

    def test_sessions_today_counts_completed_today(self):
        # two completed today + the review session itself → count reflects them
        self._session(DailySession.Status.COMPLETED, session_date=india_today(), is_completed=True)
        self._session(DailySession.Status.COMPLETED, session_date=india_today(), is_completed=True)
        stack, _, _ = self._no_generation()
        with stack:
            resp = self._get()
        self.assertEqual(resp.data["state"], "review")
        self.assertEqual(resp.data["sessions_today"], 2)

    # ── can_request_another thresholds (entitled) ────────────────────────────

    def test_entitled_can_request_another_true_below_limit(self):
        self._entitle()
        for _ in range(4):
            self._session(DailySession.Status.COMPLETED, session_date=india_today(), is_completed=True)
        stack, _, _ = self._no_generation()
        with stack:
            resp = self._get()
        self.assertEqual(resp.data["state"], "review")
        self.assertEqual(resp.data["sessions_today"], 4)
        self.assertTrue(resp.data["can_request_another"])

    def test_entitled_can_request_another_false_at_limit(self):
        self._entitle()
        for _ in range(5):
            self._session(DailySession.Status.COMPLETED, session_date=india_today(), is_completed=True)
        stack, _, _ = self._no_generation()
        with stack:
            resp = self._get()
        self.assertEqual(resp.data["sessions_today"], 5)
        self.assertFalse(resp.data["can_request_another"])

    # ── upgrade_available across the three payment modes ─────────────────────

    def _review_resp(self):
        self._session(DailySession.Status.COMPLETED, session_date=india_today(), is_completed=True)
        stack, _, _ = self._no_generation()
        with stack:
            return self._get()

    @override_settings(PAYMENTS_MODE="off")
    def test_upgrade_false_when_payments_off(self):
        self.assertFalse(self._review_resp().data["upgrade_available"])

    @override_settings(PAYMENTS_MODE="on")
    def test_upgrade_true_when_payments_on(self):
        self.assertTrue(self._review_resp().data["upgrade_available"])

    def test_upgrade_allowlist_only_for_listed_user(self):
        with override_settings(PAYMENTS_MODE="allowlist", PAYMENTS_ALLOWLIST=frozenset({str(self.user.id)})):
            self.assertTrue(self._review_resp().data["upgrade_available"])

    def test_upgrade_allowlist_false_for_unlisted_user(self):
        with override_settings(PAYMENTS_MODE="allowlist", PAYMENTS_ALLOWLIST=frozenset({"someone-else"})):
            self.assertFalse(self._review_resp().data["upgrade_available"])

    def test_entitled_user_unaffected_by_payment_mode(self):
        self._entitle()
        for mode in ("off", "allowlist", "on"):
            with override_settings(PAYMENTS_MODE=mode, PAYMENTS_ALLOWLIST=frozenset()):
                resp = self._review_resp()
                # entitled → never shown the upgrade button, always can request another
                self.assertFalse(resp.data["upgrade_available"], mode)
                self.assertTrue(resp.data["can_request_another"], mode)

    # ── edge cases: no decay when returning after a gap ───────────────────────

    def test_completed_yesterday_returns_start_today(self):
        y = india_today() - timedelta(days=1)
        self._session(DailySession.Status.COMPLETED, session_date=y, is_completed=True)
        self._session(DailySession.Status.READY, available_on=y + timedelta(days=1))
        stack, mock_gen, mock_claim = self._no_generation()
        with stack:
            resp = self._get()
        self.assertEqual(resp.data["state"], "start")
        mock_gen.assert_not_called()

    def test_skipped_days_returns_same_waiting_session_start(self):
        old = india_today() - timedelta(days=4)
        self._session(DailySession.Status.COMPLETED, session_date=old, is_completed=True)
        ready = self._session(DailySession.Status.READY, available_on=old + timedelta(days=1))
        stack, mock_gen, _ = self._no_generation()
        with stack:
            resp = self._get()
        self.assertEqual(resp.data["state"], "start")
        self.assertEqual(resp.data["sessionId"], ready.payload_json["sessionId"])
        mock_gen.assert_not_called()

    def test_review_does_not_surface_pregenerated_ready(self):
        # completed today + a READY waiting for tomorrow → review, not start
        self._session(DailySession.Status.COMPLETED, session_date=india_today(), is_completed=True)
        self._session(DailySession.Status.READY, available_on=india_today() + timedelta(days=1))
        stack, _, _ = self._no_generation()
        with stack:
            resp = self._get()
        self.assertEqual(resp.data["state"], "review")


class IndiaTodayTest(TestCase):
    """
    india_today() must always report the IST calendar date, regardless of
    the server clock (Cloud Run runs on UTC) — so day-boundary checks never
    drift against the server's midnight.
    """

    def _frozen_now(self, utc_dt):
        return patch("django.utils.timezone.now", return_value=utc_dt)

    def test_at_23_59_ist(self):
        # 23:59 IST on 2026-01-15 == 18:29 UTC same day.
        utc_dt = datetime(2026, 1, 15, 18, 29, tzinfo=dt_timezone.utc)
        with self._frozen_now(utc_dt):
            self.assertEqual(india_today(), datetime(2026, 1, 15).date())

    def test_at_00_01_ist(self):
        # 00:01 IST on 2026-01-16 == 18:31 UTC on 2026-01-15 — already rolled
        # over to the 16th in India while the server's UTC date is still the 15th.
        utc_dt = datetime(2026, 1, 15, 18, 31, tzinfo=dt_timezone.utc)
        with self._frozen_now(utc_dt):
            self.assertEqual(india_today(), datetime(2026, 1, 16).date())

    def test_at_19_00_utc(self):
        # 19:00 UTC on 2026-01-15 == 00:30 IST on 2026-01-16 — the India date
        # has already rolled over while the server's UTC date has not.
        utc_dt = datetime(2026, 1, 15, 19, 0, tzinfo=dt_timezone.utc)
        with self._frozen_now(utc_dt):
            self.assertEqual(india_today(), datetime(2026, 1, 16).date())
            self.assertNotEqual(india_today(), utc_dt.date())


# ---------------------------------------------------------------------------
# resolve_set_membership — QT-02
# ---------------------------------------------------------------------------

class ResolveSetMembershipTest(TestCase):

    def _make_set(self, n=4, topic="Employees per Department"):
        qset = QuestionSet.objects.create(
            topic=topic, difficulty="medium", directions_text="Study the table.",
        )
        members = [
            make_question(
                text=f"Q{i}", topic=topic, set=qset, position_in_set=i,
            )
            for i in range(1, n + 1)
        ]
        return qset, members

    def test_full_set_is_included_when_all_members_available(self):
        qset, members = self._make_set(n=4)

        resolved = resolve_set_membership(members, recently_answered_ids=set())

        self.assertEqual({q.id for q in resolved}, {q.id for q in members})
        self.assertEqual(len(resolved), 4)

    def test_set_dropped_entirely_when_one_member_recently_answered(self):
        """A set with one member excluded (e.g. recently answered) drops as a whole — never partial."""
        qset, members = self._make_set(n=4)
        recently_answered = {str(members[1].id)}  # exclude just one member

        resolved = resolve_set_membership(members, recently_answered_ids=recently_answered)

        self.assertEqual(resolved, [])

    def test_set_resolved_once_even_if_multiple_members_are_candidates(self):
        """Passing several members of the same set as candidates doesn't duplicate the set."""
        qset, members = self._make_set(n=3)

        resolved = resolve_set_membership(members, recently_answered_ids=set())

        self.assertEqual(len(resolved), 3)
        self.assertEqual(len({q.id for q in resolved}), 3)

    def test_set_members_returned_in_position_order(self):
        qset, members = self._make_set(n=3)
        shuffled = [members[2], members[0], members[1]]

        resolved = resolve_set_membership(shuffled, recently_answered_ids=set())

        self.assertEqual([q.position_in_set for q in resolved], [1, 2, 3])

    def test_standalone_questions_unaffected_by_set_resolution(self):
        """Regression: questions with no set pass through untouched, regardless of set logic."""
        standalone = [make_question(text="Solo 1"), make_question(text="Solo 2")]

        resolved = resolve_set_membership(standalone, recently_answered_ids=set())

        self.assertEqual({q.id for q in resolved}, {q.id for q in standalone})

    def test_mixed_standalone_and_full_set(self):
        qset, members = self._make_set(n=3)
        standalone = make_question(text="Solo")

        resolved = resolve_set_membership(members + [standalone], recently_answered_ids=set())

        self.assertEqual(len(resolved), 4)
        self.assertIn(standalone.id, {q.id for q in resolved})


# ---------------------------------------------------------------------------
# _format_question image_url embedding — QT-03
# ---------------------------------------------------------------------------

class FormatQuestionImageUrlTest(TestCase):

    def test_standalone_question_uses_its_own_image_url(self):
        q = make_question(image_url="https://example.com/diagram.png")

        formatted = _format_question(q)

        self.assertEqual(formatted["image_url"], "https://example.com/diagram.png")

    def test_standalone_question_without_image_is_none(self):
        q = make_question()

        formatted = _format_question(q)

        self.assertIsNone(formatted["image_url"])

    def test_set_member_question_uses_the_sets_image_url_not_its_own(self):
        qset = QuestionSet.objects.create(
            topic="Employees per Department",
            difficulty="medium",
            directions_text="Study the table.",
            image_url="https://example.com/dilr-table.png",
        )
        q = make_question(set=qset, position_in_set=1, image_url="https://example.com/should-be-ignored.png")

        formatted = _format_question(q)

        self.assertEqual(formatted["image_url"], "https://example.com/dilr-table.png")

    def test_every_member_of_a_set_gets_the_shared_image_url(self):
        qset = QuestionSet.objects.create(
            topic="Employees per Department",
            difficulty="medium",
            directions_text="Study the table.",
            image_url="https://example.com/dilr-table.png",
        )
        members = [
            make_question(text=f"Q{i}", set=qset, position_in_set=i)
            for i in range(1, 4)
        ]

        formatted = [_format_question(q) for q in members]

        self.assertTrue(all(f["image_url"] == "https://example.com/dilr-table.png" for f in formatted))


# ---------------------------------------------------------------------------
# generate_daily_session / release_extra_session — SESS-01 revision
# ---------------------------------------------------------------------------

class GenerateDailySessionCourseAccessGateTest(TestCase):

    def test_locked_course_creates_no_row_and_calls_no_llm(self):
        """A lapsed/missing course entitlement must short-circuit before any
        claim row is created or any LLM call is made."""
        from roadmap.service.dailySessionGenerator import generate_daily_session

        user = make_user()
        enrollment = CourseEnrollment.objects.create(user=user, course="LRDI")

        with patch("payments.policy.COURSE_ACCESS_REQUIREMENTS", {"LRDI": "course_access_lrdi"}), \
             patch("roadmap.service.dailySessionGenerator._plan_session") as mock_plan:
            payload, session = generate_daily_session(enrollment, available_on=india_today())

        self.assertIsNone(payload)
        self.assertIsNone(session)
        mock_plan.assert_not_called()
        self.assertEqual(DailySession.objects.filter(enrollment=enrollment).count(), 0)


class ReleaseExtraSessionTest(TestCase):

    def setUp(self):
        from payments.models import Plan, PlanEntitlement, Subscription
        from payments.policy import MULTI_SESSION_ENTITLEMENT_KEY

        self.user = make_user()
        self.enrollment = CourseEnrollment.objects.create(user=self.user, course="Mathematics")
        plan = Plan.objects.create(
            plan_key="premium_release_test", mode="test",
            razorpay_plan_id="premium_release_test", name="Premium", amount_paise=10000,
        )
        PlanEntitlement.objects.create(plan=plan, entitlement_key=MULTI_SESSION_ENTITLEMENT_KEY)
        Subscription.objects.create(user_id=str(self.user.id), plan=plan, status="active")

    def test_locked_without_entitlement(self):
        from roadmap.service.dailySessionGenerator import release_extra_session

        other_user = make_user()
        other_enrollment = CourseEnrollment.objects.create(user=other_user, course="Mathematics")

        outcome, session = release_extra_session(other_user, other_enrollment)

        self.assertEqual(outcome, "locked")
        self.assertIsNone(session)

    def test_releases_pre_generated_next_day_session_early(self):
        """A READY row dated tomorrow becomes available today — same session,
        not a new one."""
        from roadmap.service.dailySessionGenerator import release_extra_session

        tomorrow = india_today() + timedelta(days=1)
        pre_generated = DailySession.objects.create(
            user=self.user, enrollment=self.enrollment, subject="Mathematics",
            date=tomorrow, payload_json={"sessionId": "x"},
            status=DailySession.Status.READY, available_on=tomorrow,
        )

        outcome, session = release_extra_session(self.user, self.enrollment)

        self.assertEqual(outcome, "ready")
        self.assertEqual(session.pk, pre_generated.pk)
        self.assertEqual(session.available_on, india_today())

    def test_double_release_is_idempotent(self):
        from roadmap.service.dailySessionGenerator import release_extra_session

        tomorrow = india_today() + timedelta(days=1)
        DailySession.objects.create(
            user=self.user, enrollment=self.enrollment, subject="Mathematics",
            date=tomorrow, payload_json={"sessionId": "x"},
            status=DailySession.Status.READY, available_on=tomorrow,
        )

        first_outcome, first_session = release_extra_session(self.user, self.enrollment)
        second_outcome, second_session = release_extra_session(self.user, self.enrollment)

        self.assertEqual(first_outcome, "ready")
        self.assertEqual(second_outcome, "ready")
        self.assertEqual(first_session.pk, second_session.pk)
        self.assertEqual(DailySession.objects.filter(enrollment=self.enrollment).count(), 1)

    def test_preparing_when_generation_in_flight(self):
        from roadmap.service.dailySessionGenerator import release_extra_session

        DailySession.objects.create(
            user=self.user, enrollment=self.enrollment, subject="Mathematics",
            date=india_today(), payload_json={}, status=DailySession.Status.GENERATING,
        )

        outcome, session = release_extra_session(self.user, self.enrollment)

        self.assertEqual(outcome, "preparing")
        self.assertIsNone(session)

    def test_generates_extra_session_when_no_open_row_exists(self):
        from roadmap.service.dailySessionGenerator import release_extra_session

        fake_session = SimpleNamespace(pk=uuid.uuid4())
        with patch(
            "roadmap.service.dailySessionGenerator.generate_daily_session",
            return_value=({"sessionId": "extra"}, fake_session),
        ) as mock_gen:
            outcome, session = release_extra_session(self.user, self.enrollment)

        self.assertEqual(outcome, "ready")
        self.assertIs(session, fake_session)
        mock_gen.assert_called_once()
        _, kwargs = mock_gen.call_args
        self.assertEqual(kwargs["available_on"], india_today())
        self.assertEqual(kwargs["purpose"], "EXTRA")

    def test_open_in_progress_blocks_release(self):
        from roadmap.service.dailySessionGenerator import release_extra_session

        DailySession.objects.create(
            user=self.user, enrollment=self.enrollment, subject="Mathematics",
            date=india_today(), payload_json={"sessionId": "y"}, status=DailySession.Status.IN_PROGRESS,
        )

        outcome, session = release_extra_session(self.user, self.enrollment)

        self.assertEqual(outcome, "locked")
        self.assertIsNone(session)

    def test_daily_limit_blocks_release(self):
        from roadmap.service.dailySessionGenerator import release_extra_session

        for _ in range(5):
            DailySession.objects.create(
                user=self.user, enrollment=self.enrollment, subject="Mathematics",
                date=india_today(), payload_json={}, status=DailySession.Status.COMPLETED,
                session_date=india_today(),
            )

        outcome, session = release_extra_session(self.user, self.enrollment)

        self.assertEqual(outcome, "locked")
        self.assertIsNone(session)


# ---------------------------------------------------------------------------
# POST /api/sessions/request-another — SESS-04
# ---------------------------------------------------------------------------

@override_settings(
    ROOT_URLCONF="enrollments.test_urls",
    MIDDLEWARE=["django.middleware.common.CommonMiddleware"],
    PAYMENTS_MODE="off",
    PAYMENTS_ALLOWLIST=frozenset(),
)
class RealGuardTestCase(TransactionTestCase):
    """
    TransactionTestCase because the guard runs in a worker thread with its own
    connection, so it only sees committed rows. Only the LLM/question pipeline
    is stubbed; the claim and release logic is real.
    """

    def setUp(self):
        self.user = make_user()
        self.enrollment = CourseEnrollment.objects.create(user=self.user, course="Mathematics")
        self.today = india_today()
        self.tomorrow = self.today + timedelta(days=1)

        pipeline = patch(
            "roadmap.service.dailySessionGenerator._build_and_finalize_session",
            side_effect=self._finalize,
        )
        self.mock_pipeline = pipeline.start()
        self.addCleanup(pipeline.stop)

    # ── helpers ──────────────────────────────────────────────────────────────

    def _payload(self, session_id):
        return {
            "sessionId": str(session_id),
            "subject": "Mathematics",
            "questionCount": 5,
            "estimatedMinutes": 6,
            "bloomsRange": {"min": 1, "max": 3},
            "weeklyProgress": 2,
            "focusAreas": [{"topic": "Algebra", "type": "new", "questionCount": 5}],
        }

    def _finalize(self, enrollment, session_row, *args):
        session_row.payload_json = self._payload(session_row.session_id)
        session_row.status = DailySession.Status.READY
        session_row.save()
        return session_row.payload_json, session_row

    def _session(self, session_status, **kwargs):
        session_id = uuid.uuid4()
        return DailySession.objects.create(
            user=self.user, enrollment=self.enrollment, subject="Mathematics",
            date=self.today, session_id=session_id, payload_json=self._payload(session_id),
            status=session_status, is_completed=session_status == DailySession.Status.COMPLETED,
            **kwargs,
        )

    def _complete_today(self, count=1):
        for _ in range(count):
            self._session(DailySession.Status.COMPLETED, session_date=self.today)

    def _entitle(self):
        from payments.constants import ENTITLEMENT_KEYS
        from payments.models import Plan, PlanEntitlement, Subscription
        plan = Plan.objects.create(
            plan_key="premium", mode="test", razorpay_plan_id="premium",
            name="Premium", amount_paise=10000,
        )
        PlanEntitlement.objects.create(
            plan=plan, entitlement_key=ENTITLEMENT_KEYS.MULTI_SESSION_PER_DAY,
        )
        return Subscription.objects.create(user_id=str(self.user.id), plan=plan, status="active")

    def _client(self, user=None):
        client = APIClient()
        client.force_authenticate(user=user or self.user)
        return client

    def _post(self, user=None):
        return self._post_body({"enrollment_id": str(self.enrollment.id)}, user)

    def _post_body(self, body, user=None):
        return self._client(user).post("/api/sessions/request-another", body, format="json")

    def _get_today(self):
        return self._client().get("/api/sessions/today", {"enrollment_id": str(self.enrollment.id)})

    def _open_sessions(self):
        return DailySession.objects.filter(
            enrollment=self.enrollment, status__in=DailySession.OPEN_STATUSES,
        )

    def _concurrently(self, request):
        """Fires `request` twice at once while generation is held open."""
        barrier = threading.Barrier(2, timeout=10)

        def slow_finalize(*args):
            time.sleep(0.3)  # keep the claim open while the other request lands
            return self._finalize(*args)

        self.mock_pipeline.side_effect = slow_finalize

        def fire(_):
            try:
                barrier.wait()
                return request().status_code
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            return list(pool.map(fire, range(2)))


class RequestAnotherSessionTest(RealGuardTestCase):

    # ── refusals ─────────────────────────────────────────────────────────────

    def test_unauthenticated_is_rejected(self):
        resp = APIClient().post(
            "/api/sessions/request-another", {"enrollment_id": str(self.enrollment.id)}, format="json",
        )
        self.assertIn(resp.status_code, (401, 403))

    def test_missing_or_malformed_enrollment_id_is_400(self):
        for body in ({}, {"enrollment_id": None}, {"enrollment_id": ""}, {"enrollment_id": "nope"}, []):
            with self.subTest(body=body):
                self.assertEqual(self._post_body(body).status_code, 400)

    def test_unknown_enrollment_is_404(self):
        self.assertEqual(self._post_body({"enrollment_id": str(uuid.uuid4())}).status_code, 404)

    def test_other_users_enrollment_is_404(self):
        self.assertEqual(self._post(user=make_user()).status_code, 404)

    def test_paused_enrollment_is_403(self):
        self._entitle()
        self.enrollment.status = CourseEnrollment.Status.PAUSED
        self.enrollment.save()

        resp = self._post()

        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.data["code"], "enrollment_paused")

    def test_locked_course_is_403_even_when_entitled(self):
        self._entitle()
        with patch("payments.policy.COURSE_ACCESS_REQUIREMENTS", {"Mathematics": "course_access_math"}):
            resp = self._post()
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.data["code"], "course_locked")

    def test_free_user_is_402_in_every_payment_mode(self):
        ready = self._session(DailySession.Status.READY, available_on=self.tomorrow)
        listed = frozenset({str(self.user.id)})
        for mode, allowlist, upgrade_available in (
            ("off", listed, False),
            ("allowlist", frozenset(), False),
            ("allowlist", listed, True),
            ("on", frozenset(), True),
        ):
            with self.subTest(mode=mode, listed=bool(allowlist)), \
                 override_settings(PAYMENTS_MODE=mode, PAYMENTS_ALLOWLIST=allowlist):
                resp = self._post()
                self.assertEqual(resp.status_code, 402)
                self.assertEqual(resp.data["code"], "upgrade_required")
                self.assertEqual(resp.data["upgrade_available"], upgrade_available)
        ready.refresh_from_db()
        self.assertEqual(ready.available_on, self.tomorrow)

    def test_session_in_progress_is_409(self):
        self._entitle()
        self._session(DailySession.Status.IN_PROGRESS)

        resp = self._post()

        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.data["code"], "session_in_progress")

    def test_sixth_session_is_429(self):
        self._entitle()
        self._complete_today(5)
        ready = self._session(DailySession.Status.READY, available_on=self.tomorrow)

        resp = self._post()

        self.assertEqual(resp.status_code, 429)
        self.assertEqual(resp.data["code"], "daily_limit_reached")
        ready.refresh_from_db()
        self.assertEqual(ready.available_on, self.tomorrow)

    # ── release ──────────────────────────────────────────────────────────────

    def test_unlocks_pregenerated_session_and_today_serves_it(self):
        self._entitle()
        self._complete_today()
        ready = self._session(DailySession.Status.READY, available_on=self.tomorrow)
        self.assertEqual(self._get_today().data["state"], "review")

        for mode in ("off", "allowlist", "on"):
            with self.subTest(mode=mode), override_settings(PAYMENTS_MODE=mode):
                DailySession.objects.filter(pk=ready.pk).update(available_on=self.tomorrow)
                resp = self._post()
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.data["state"], "start")
                self.assertEqual(resp.data["sessionId"], str(ready.session_id))

        today_resp = self._get_today()
        self.assertEqual(today_resp.data["state"], "start")
        self.assertEqual(today_resp.data["sessionId"], str(ready.session_id))
        self.mock_pipeline.assert_not_called()

    def test_double_tap_releases_one_session(self):
        self._entitle()
        self._complete_today()
        self._session(DailySession.Status.READY, available_on=self.tomorrow)

        first, second = self._post(), self._post()

        self.assertEqual((first.status_code, second.status_code), (200, 200))
        self.assertEqual(first.data["sessionId"], second.data["sessionId"])
        self.assertEqual(self._open_sessions().count(), 1)
        self.mock_pipeline.assert_not_called()

    def test_released_session_survives_lapse_but_next_release_is_refused(self):
        subscription = self._entitle()
        self._complete_today()
        released = self._session(DailySession.Status.READY, available_on=self.tomorrow)
        self.assertEqual(self._post().status_code, 200)

        subscription.status = "cancelled"
        subscription.save()

        self.assertEqual(self._get_today().data["state"], "start")
        # Opened, then resumed.
        DailySession.objects.filter(pk=released.pk).update(status=DailySession.Status.IN_PROGRESS)
        self.assertEqual(self._get_today().data["state"], "resume")
        # Finished: the following session stays locked.
        DailySession.objects.filter(pk=released.pk).update(
            status=DailySession.Status.COMPLETED, session_date=self.today,
        )
        self._session(DailySession.Status.READY, available_on=self.tomorrow)
        self.assertEqual(self._post().status_code, 402)

    # ── generation ───────────────────────────────────────────────────────────

    def test_generates_for_today_when_nothing_is_open(self):
        self._entitle()
        self._complete_today()

        with self.assertLogs("roadmap.views", level="INFO") as logs:
            resp = self._post()

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["state"], "start")
        session = self._open_sessions().get()
        self.assertEqual(session.status, DailySession.Status.READY)
        self.assertEqual(session.available_on, self.today)
        self.mock_pipeline.assert_called_once()
        self.assertTrue(any(
            "extra_session_requested" in line and "sessions_today=1" in line for line in logs.output
        ))

    def test_concurrent_double_tap_generates_one_session(self):
        self._entitle()
        self._complete_today()

        codes = self._concurrently(self._post)

        self.assertIn(200, codes)
        self.assertLessEqual(set(codes), {200, 202})
        self.assertEqual(self.mock_pipeline.call_count, 1)
        self.assertEqual(self._open_sessions().count(), 1)

    def test_generation_in_flight_returns_202(self):
        self._entitle()
        self._session(DailySession.Status.GENERATING)

        resp = self._post()

        self.assertEqual(resp.status_code, 202)
        self.assertEqual(resp.data["state"], "preparing")
        self.mock_pipeline.assert_not_called()

    def test_abandoned_generation_is_replaced(self):
        self._entitle()
        dead = self._session(DailySession.Status.GENERATING)
        DailySession.objects.filter(pk=dead.pk).update(
            generated_at=timezone.now() - timedelta(minutes=10),
        )

        self.assertEqual(self._post().status_code, 200)

        dead.refresh_from_db()
        self.assertEqual(dead.status, DailySession.Status.SUPERSEDED)

    def test_request_pulls_tomorrows_generation_to_today(self):
        """Asked while prepare-next is still running: Today waits, then starts it."""
        self._entitle()
        self._complete_today()
        row = self._session(DailySession.Status.GENERATING, available_on=self.tomorrow)
        self.assertEqual(self._get_today().data["state"], "review")

        self.assertEqual(self._post().status_code, 202)

        row.refresh_from_db()
        self.assertEqual(row.available_on, self.today)
        waiting = self._get_today()
        self.assertEqual((waiting.status_code, waiting.data["state"]), (202, "preparing"))

        DailySession.objects.filter(pk=row.pk).update(status=DailySession.Status.READY)
        started = self._get_today()
        self.assertEqual(started.data["state"], "start")
        self.assertEqual(started.data["sessionId"], str(row.session_id))
        self.mock_pipeline.assert_not_called()

    def test_real_finalize_keeps_the_pulled_forward_date(self):
        """The generator started for tomorrow must not write that date back."""
        from roadmap.service.dailySessionGenerator import generate_daily_session
        self.mock_pipeline.side_effect = None
        self._entitle()
        self._complete_today()

        def plan_while_student_asks(*args):
            self.assertEqual(self._post().status_code, 202)
            return [{"topic": "Algebra", "type": "new", "questionCount": 1}]

        generator = "roadmap.service.dailySessionGenerator."
        with patch(generator + "_build_and_finalize_session", REAL_FINALIZE), \
             patch(generator + "get_session_topic_accuracy", return_value=[]), \
             patch(generator + "_plan_session", side_effect=plan_while_student_asks), \
             patch(generator + "_fetch_questions_for_area", return_value=[]):
            generate_daily_session(self.enrollment, available_on=self.tomorrow)

        session = self._open_sessions().get()
        self.assertEqual(session.status, DailySession.Status.READY)
        self.assertEqual(session.available_on, self.today)

    def test_timeout_returns_202_then_the_same_session(self):
        self._entitle()
        self._complete_today()
        unblock, finished = threading.Event(), threading.Event()

        def blocked_finalize(*args):
            unblock.wait(timeout=10)
            try:
                return self._finalize(*args)
            finally:
                finished.set()

        self.mock_pipeline.side_effect = blocked_finalize
        with patch("roadmap.views._SYNC_GEN_TIMEOUT_SECONDS", 0.2):
            resp = self._post()
        self.assertEqual(resp.status_code, 202)
        self.assertEqual(resp.data["state"], "preparing")
        self.assertEqual(self._get_today().data["state"], "preparing")

        unblock.set()
        self.assertTrue(finished.wait(timeout=10))
        self.assertEqual(self._post().status_code, 200)
        self.assertEqual(self.mock_pipeline.call_count, 1)

    def test_generation_failure_is_500_and_frees_the_slot(self):
        self._entitle()
        self.mock_pipeline.side_effect = RuntimeError("LLM down")

        self.assertEqual(self._post().status_code, 500)
        self.assertEqual(self._open_sessions().count(), 0)


class TodayGenerationTest(RealGuardTestCase):
    """GET /api/sessions/today with nothing open, against the real guard."""

    def test_new_enrollment_generates_and_serves_a_session(self):
        first, second = self._get_today(), self._get_today()

        self.assertEqual((first.status_code, second.status_code), (200, 200))
        self.assertEqual(first.data["state"], "start")
        self.assertEqual(first.data["sessionId"], second.data["sessionId"])
        self.assertEqual(self._open_sessions().get().available_on, self.today)
        self.mock_pipeline.assert_called_once()

    def test_concurrent_polls_generate_one_session(self):
        codes = self._concurrently(self._get_today)

        self.assertIn(200, codes)
        self.assertLessEqual(set(codes), {200, 202})
        self.assertEqual(self.mock_pipeline.call_count, 1)
        self.assertEqual(self._open_sessions().count(), 1)

    def test_generation_in_flight_returns_202(self):
        self._session(DailySession.Status.GENERATING)

        self.assertEqual(self._get_today().status_code, 202)
        self.mock_pipeline.assert_not_called()

    def test_abandoned_generation_is_replaced(self):
        dead = self._session(DailySession.Status.GENERATING)
        DailySession.objects.filter(pk=dead.pk).update(
            generated_at=timezone.now() - timedelta(minutes=10),
        )

        self.assertEqual(self._get_today().status_code, 200)

        dead.refresh_from_db()
        self.assertEqual(dead.status, DailySession.Status.SUPERSEDED)

    def test_abandoned_extra_generation_falls_back_to_review(self):
        self._complete_today()
        row = self._session(DailySession.Status.GENERATING, available_on=self.today)
        self.assertEqual(self._get_today().data["state"], "preparing")

        DailySession.objects.filter(pk=row.pk).update(
            generated_at=timezone.now() - timedelta(minutes=10),
        )

        self.assertEqual(self._get_today().data["state"], "review")


class TodayReviewTest(RealGuardTestCase):
    """The review branch of GET /api/sessions/today."""

    def test_reviews_the_latest_completed_session(self):
        now = timezone.now()
        sessions = [
            self._session(
                DailySession.Status.COMPLETED, session_date=self.today,
                completed_at=now - timedelta(minutes=minutes),
            )
            for minutes in (30, 5, 60)
        ]

        resp = self._get_today()

        self.assertEqual(resp.data["session"]["sessionId"], str(sessions[1].session_id))

    def test_entitled_is_reported(self):
        self._complete_today()
        self.assertIs(self._get_today().data["entitled"], False)
        self._entitle()
        self.assertIs(self._get_today().data["entitled"], True)

    def test_upsell_only_when_upgrade_is_available(self):
        self._complete_today()

        hidden = self._get_today().data
        with override_settings(PAYMENTS_MODE="on"):
            shown = self._get_today().data
            self._entitle()
            entitled = self._get_today().data

        self.assertTrue(shown["premiumUpsell"])
        self.assertIn("go Premium", shown["message"])
        for data in (hidden, entitled):
            self.assertNotIn("premiumUpsell", data)
            self.assertNotIn("Premium", data["message"])
