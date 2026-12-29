from django.shortcuts import render

# Create your views here.
from rest_framework.decorators import api_view
from rest_framework.response import Response
from rest_framework import status
from roadmap.service.generate import generate_roadmap_json,fetchRoadmapJson,fetchRoadmapJob
from roadmap.service.dailySessionGenerator import (
    generate_daily_session, reclaim_stale_generation, release_extra_session,
    PURPOSE_FALLBACK, PURPOSE_NEXT_DAY,
)
from catalyst.utils import india_today
from payments.kill_switch import payments_enabled_for_user
from payments.policy import (
    MAX_SESSIONS_PER_DAY, can_release_extra, course_access_allowed, sessions_completed_today,
)
from roadmap.models import Roadmap, DailySession
from practice.service.processSessionAttempts import (
    process_session_attempts,
    SessionNotFound,
    SessionForbidden,
    SessionAlreadySubmitted,
    UnknownQuestionId,
)
from practice.serializers import SessionSubmitSerializer
from roadmap.serializers import GenerateRoadmapRequestSerializer, GetRoadmapRequestSerializer, GetJobRequestSerializer
import logging
from notifications.tasks import process_user_interests_async
from catalyst.constants import ADDITIONAL_COMMENTS, ROADMAP_ID
import jwt
from rest_framework.exceptions import AuthenticationFailed
import time
import concurrent.futures
from datetime import timedelta
from .search.validator import QueryValidator
from .search.parser import QueryParser
from .search.query_builder import QueryBuilder
from .search.sort import DynamicSortApplier
from .search.filter import DynamicFilterApplier
from .search.search import SearchDynamicQueries
from .serializers import RequestAnotherSessionSerializer, RoadmapSerializer
from .service.jobService import RoadmapJobService
import json
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.db import connection, transaction
from roadmap.models import RoadmapJob
from catalyst.rate_limit.RateLimitExceeded import RateLimitExceeded
from rest_framework.decorators import permission_classes, authentication_classes
from rest_framework.permissions import IsAuthenticated
from catalyst.task_auth import cloud_tasks_only
from rest_framework.permissions import AllowAny



logger = logging.getLogger(__name__)

# Sync generation timeout — tune once p95 LLM latency is observable in logs.
_SYNC_GEN_TIMEOUT_SECONDS = 9

service = RoadmapJobService()
query_builder = QueryBuilder(dynamic_filter=DynamicFilterApplier(),sort=DynamicSortApplier(),search=SearchDynamicQueries())
validator = QueryValidator()
parser = QueryParser()

@api_view(['GET'])
def getRoadmapJson(request):
    serializer = GetRoadmapRequestSerializer(data=request.query_params)
    if not serializer.is_valid():
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
    try:
        roadmapJson =fetchRoadmapJson(request.user.id, **serializer.validated_data)
        logger.info("successfully fetched the roadmap json and processing the response")
        return Response(
            {
                "message": "Roadmap generated successfully",
                "data": roadmapJson
            },
            status=status.HTTP_200_OK
        )
    except Roadmap.DoesNotExist:
        return Response({"error": "Roadmap not found"}, status=status.HTTP_404_NOT_FOUND)
    except Exception:
        logger.exception("Internal server error during roadmap fetch")
        return Response(
            {
                "error": "An unexpected error occurred while fetching the roadmap. Please try again later."
            },
            status=status.HTTP_500_INTERNAL_SERVER_ERROR
        )
    
@api_view(['POST'])
def getListRoadmap(request):
    payload = request.data or {}
    try:
        validated_request = validator.validate(payload)
        parsed_request = parser.parse(validated_request)
        logger.info(f'request parsed into valid search sort filter limit and offset:{parsed_request.get("sort")},{parsed_request.get("filters")},{parsed_request.get("search")}')
    except ValueError as e:
        logger.warning("Query validation failed: %s", str(e))
        return Response(
            {"error": str(e)},
            status=status.HTTP_400_BAD_REQUEST
        )
    try:
        qs = query_builder.build(request.user.id,parsed_request)
        serializer = RoadmapSerializer(qs, many=True)
        return Response({"response":serializer.data},status=status.HTTP_200_OK)
    except Exception:
        logger.exception("Internal server error during roadmap fetch")
        return Response(
            {
                "error": "An unexpected error occurred while fetching the roadmap. Please try again later."
            },
            status=status.HTTP_500_INTERNAL_SERVER_ERROR
        )   


@api_view(['POST'])
def generate_roadmap_view(request):
    serializer = GenerateRoadmapRequestSerializer(data=request.data)
    if not serializer.is_valid():
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
    
    try:
        job = service.create(
            user_id=request.user.id,
            input_data=serializer.validated_data,
        )
        if job:
            return Response({
                "job_id": str(job.id),
                "status": job.status
            })
        else:
            return Response({
                "error_msg":"individual rate limit breached comeback next day"
            }, status = status.HTTP_403_FORBIDDEN)
        

        
    except Exception as e:
        return Response(
            {
                "error": f"An unexpected error occurred while fetching the roadmap. Please try again later.{e}"
            },
            status=status.HTTP_500_INTERNAL_SERVER_ERROR
        )
    

@csrf_exempt
@api_view(['POST'])
@authentication_classes([])
@permission_classes([AllowAny])
@cloud_tasks_only("ROADMAP_PROCESS_URL")
def process_roadmap_task(request):
    data = json.loads(request.body)
    job_id = data["job_id"]
    try:
        with transaction.atomic():

            job = RoadmapJob.objects.select_for_update().get(id=job_id)
            if job.status == RoadmapJob.Status.COMPLETED:
                return JsonResponse({"status": "already_completed"})

            job.status = RoadmapJob.Status.PROCESSING
            job.save(update_fields=["status"])
    
        roadmap = generate_roadmap_json(job.user_id,**job.input_data)
        job.roadmap = roadmap
        job.status = RoadmapJob.Status.COMPLETED
        job.save(update_fields=["status","roadmap"])
        return JsonResponse({"status": "success"})
    
    except KeyError as e:
        logger.error("Roadmap response missing key: %s", e)
        raise e
    
    except RateLimitExceeded as e:
        job.status = RoadmapJob.Status.FAILED
        job.error_message = str(e)
        job.save(update_fields=["status", "error_message"])
        return JsonResponse({"status": "success"})

    except Exception as e:
        job.status = RoadmapJob.Status.FAILED
        job.error_message = str(e)
        job.save(update_fields=["status", "error_message"])
        raise e  


def _session_state_fields(user, enrollment, state: str) -> dict:
    """
    SESS-03: additive response fields so the client never infers state from
    dates. `state` is one of start | resume | review | preparing.

    sessions_today counts sessions with session_date == today (India) — that
    column is only written on submit, so it's exactly the completed-today
    count. entitled is whether the user holds multi_session_per_day;
    daily_limit is 5 for them, else 1.

    can_request_another / upgrade_available are only ever true on the review
    branch; one is for entitled users (mode-independent), the other gates the
    Go-premium button behind the PAY-16 kill switch for non-entitled users.
    """
    from payments.policy import MULTI_SESSION_ENTITLEMENT_KEY
    from payments.entitlements import has_entitlement

    entitled = has_entitlement(user.id, MULTI_SESSION_ENTITLEMENT_KEY)
    sessions_today = sessions_completed_today(enrollment)

    return {
        "state": state,
        "entitled": entitled,
        "sessions_today": sessions_today,
        "daily_limit": MAX_SESSIONS_PER_DAY if entitled else 1,
        "can_request_another": (
            state == "review" and entitled and sessions_today < MAX_SESSIONS_PER_DAY
        ),
        "upgrade_available": (
            state == "review" and not entitled and payments_enabled_for_user(user.id)
        ),
    }


def _run_with_sync_timeout(fn, *args, **kwargs):
    """
    Run a session-guard call in a worker thread and return its result, raising
    concurrent.futures.TimeoutError after _SYNC_GEN_TIMEOUT_SECONDS.

    A thread because gthread Gunicorn workers can't use signal.SIGALRM. Not a
    `with` block because ThreadPoolExecutor.__exit__ waits for the thread,
    defeating the timeout: on timeout it keeps running in the background, and
    the guard finalizes or frees its own claim and logs any failure.
    """
    def run():
        try:
            return fn(*args, **kwargs)
        finally:
            # Django only closes connections on request threads.
            connection.close()

    executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    try:
        return executor.submit(run).result(timeout=_SYNC_GEN_TIMEOUT_SECONDS)
    finally:
        executor.shutdown(wait=False)


@api_view(['GET'])
def get_today_session(request):
    from enrollments.models import CourseEnrollment

    enrollment_id = request.query_params.get('enrollment_id')
    if not enrollment_id:
        return Response({'error': 'enrollment_id is required'}, status=status.HTTP_400_BAD_REQUEST)

    try:
        enrollment = CourseEnrollment.objects.get(id=enrollment_id, user=request.user)
    except CourseEnrollment.DoesNotExist:
        return Response({'error': 'Enrollment not found'}, status=status.HTTP_404_NOT_FOUND)

    if enrollment.status != CourseEnrollment.Status.ACTIVE:
        return Response({'error': 'Enrollment is paused'}, status=status.HTTP_403_FORBIDDEN)

    # Course access gate first — checked here AND at generation time
    # (generate_daily_session), because a lapse must block even an
    # already-READY row from being served, not just new generation.
    if not course_access_allowed(request.user.id, enrollment.course):
        return Response(
            {"status": "locked", "message": "Course access required to continue this subject."},
            status=status.HTTP_403_FORBIDDEN,
        )

    # "Today" is always India time (india_today()), never the server clock —
    # Cloud Run runs on UTC, so a bare timezone.now().date() would roll the
    # day over hours early/late for users in India.
    today = india_today()

    # Gate order matters: IN_PROGRESS (student already started — resume)
    # must be checked before READY/completed-today, otherwise a student
    # mid-attempt could be shown a stale "already_completed" or a newly
    # generated session instead of the one they're partway through.
    in_progress = DailySession.objects.filter(
        enrollment=enrollment, status=DailySession.Status.IN_PROGRESS,
    ).first()
    if in_progress:
        return Response(
            {
                "status": "resume",
                "session": _build_session_response(in_progress.payload_json, in_progress, request.user),
                **_session_state_fields(request.user, enrollment, "resume"),
            },
            status=status.HTTP_200_OK,
        )

    # A claim abandoned by a dead worker must not answer "preparing" forever.
    reclaim_stale_generation(enrollment)

    # A session for today is being generated (first of the day, or an extra
    # one the student asked for) — wait for it rather than showing the review
    # screen. One for tomorrow is ignored here, so the review below still
    # shows. Checked before READY so a generation finishing between the two
    # queries is served, not missed.
    if DailySession.objects.filter(
        enrollment=enrollment, status=DailySession.Status.GENERATING, available_on__lte=today,
    ).exists():
        return Response(
            {"status": "preparing", **_session_state_fields(request.user, enrollment, "preparing")},
            status=status.HTTP_202_ACCEPTED,
        )

    # READY session available now — no generation needed.
    # available_on__lte=today (not ==) on purpose: a session eagerly generated
    # after a submit is available from the day after that submission, which
    # may be in the past by the time the user actually returns if they skip
    # a day. It's still the right next session to serve. The upper bound
    # still matters — it stops a session generated ahead of time for
    # tomorrow from being served today, before the review screen below has
    # had a chance to show the user their just-completed session. A premium
    # student who released that next-day session early (SESS-04) has its
    # available_on pulled to today, so this branch picks it up immediately —
    # checked here, before completed-today, so a released session is never
    # hidden behind a review screen.
    ready = DailySession.objects.filter(
        enrollment=enrollment, status=DailySession.Status.READY, available_on__lte=today,
    ).order_by("available_on").first()
    if ready:
        return Response(
            {
                **_build_session_response(ready.payload_json, ready, request.user),
                **_session_state_fields(request.user, enrollment, "start"),
            },
            status=status.HTTP_200_OK,
        )

    # Already done today (India date) — don't regenerate; show the latest
    # completed session for review, and upsell Premium only to students who
    # can actually buy it.
    completed_today = DailySession.objects.filter(
        enrollment=enrollment, session_date=today, status=DailySession.Status.COMPLETED,
    ).order_by("-completed_at").first()
    if completed_today:
        state_fields = _session_state_fields(request.user, enrollment, "review")
        body = {
            "status": "already_completed",
            "message": "You've already completed today's session. Review it below.",
            "session": _build_session_response(completed_today.payload_json, completed_today, request.user),
            "canReview": True,
            **state_fields,
        }
        if state_fields["upgrade_available"]:
            body["message"] = (
                "You've already completed today's session. Review it below, "
                "or go Premium to unlock multiple sessions a day."
            )
            body["premiumUpsell"] = True
        return Response(body, status=status.HTTP_200_OK)

    # Nothing open: generate synchronously, bounded by the timeout. The claim
    # belongs to generate_daily_session — claiming here as well would make it
    # see an open row and refuse. Concurrent polls are safe: only one wins the
    # claim, the rest get no session back and answer "preparing".
    t_start = time.perf_counter()
    try:
        raw_payload, session = _run_with_sync_timeout(
            generate_daily_session, enrollment=enrollment, available_on=today, purpose=PURPOSE_FALLBACK,
        )
        elapsed_ms = int((time.perf_counter() - t_start) * 1000)
        if session is None:
            # Course access lapsed between the gate check above and now, or
            # the claim was lost to a concurrent caller — either way, no
            # session to serve from this thread.
            return Response(
                {"status": "preparing", **_session_state_fields(request.user, enrollment, "preparing")},
                status=status.HTTP_202_ACCEPTED,
            )
        logger.info(
            "sync_generation_success enrollment=%s duration_ms=%d",
            enrollment.id, elapsed_ms,
        )
        return Response(
            {
                **_build_session_response(raw_payload, session, request.user),
                **_session_state_fields(request.user, enrollment, "start"),
            },
            status=status.HTTP_200_OK,
        )

    except concurrent.futures.TimeoutError:
        elapsed_ms = int((time.perf_counter() - t_start) * 1000)
        logger.warning(
            "sync_generation_timeout enrollment=%s duration_ms=%d",
            enrollment.id, elapsed_ms,
        )
        return Response(
            {"status": "preparing", **_session_state_fields(request.user, enrollment, "preparing")},
            status=status.HTTP_202_ACCEPTED,
        )

    except Exception:
        logger.exception("Failed to generate daily session enrollment=%s", enrollment.id)
        return Response(
            {"error": "Failed to generate session. Please try again later."},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )


def _extra_session_refusal(user, enrollment):
    """The error response for a refused extra session, or None if it's allowed."""
    allowed, reason = can_release_extra(user.id, enrollment)
    if allowed:
        return None

    if reason == "no_entitlement":
        return Response(
            {
                "code": "upgrade_required",
                "error": "Multiple sessions a day is a Premium feature.",
                # Only decides whether the client shows "Go premium"; the
                # refusal itself never depends on PAYMENTS_MODE.
                "upgrade_available": payments_enabled_for_user(user.id),
            },
            status=status.HTTP_402_PAYMENT_REQUIRED,
        )
    if reason == "open_in_progress":
        return Response(
            {
                "code": "session_in_progress",
                "error": "Finish your current session before starting another.",
            },
            status=status.HTTP_409_CONFLICT,
        )
    return Response(
        {
            "code": "daily_limit_reached",
            "error": f"You've completed all {MAX_SESSIONS_PER_DAY} sessions for today. Come back tomorrow!",
        },
        status=status.HTTP_429_TOO_MANY_REQUESTS,
    )


@api_view(['POST'])
def request_another_session(request):
    """
    SESS-04: "attempt another session" — release (or generate) one extra
    session for today. Body: { enrollment_id }. The HTTP layer over
    release_extra_session, which owns every write.

    200 with the session (same shape as /sessions/today), or 202 with
    state=preparing while it generates; poll /sessions/today for it. Safe to
    repeat: a double tap returns the same session.

    Refusals, first match wins: 400 bad enrollment_id, 404 not the caller's
    enrollment, 403 paused or course_locked, 402 upgrade_required,
    409 session_in_progress, 429 daily_limit_reached.

    The entitlement is checked at release time only, so a session already
    released stays attemptable after the subscription lapses.
    """
    from enrollments.models import CourseEnrollment

    serializer = RequestAnotherSessionSerializer(data=request.data)
    if not serializer.is_valid():
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    user = request.user
    try:
        enrollment = CourseEnrollment.objects.get(
            id=serializer.validated_data["enrollment_id"], user=user,
        )
    except CourseEnrollment.DoesNotExist:
        return Response({"error": "Enrollment not found"}, status=status.HTTP_404_NOT_FOUND)

    # /sessions/today refuses paused enrollments, so a session released here
    # would be unreachable.
    if enrollment.status != CourseEnrollment.Status.ACTIVE:
        return Response(
            {"code": "enrollment_paused", "error": "Enrollment is paused"},
            status=status.HTTP_403_FORBIDDEN,
        )

    if not course_access_allowed(user.id, enrollment.course):
        return Response(
            {"code": "course_locked", "error": "Course access required to continue this subject."},
            status=status.HTTP_403_FORBIDDEN,
        )

    # Logged before the policy checks so refused demand is counted too.
    logger.info(
        "extra_session_requested enrollment=%s sessions_today=%d",
        enrollment.id, sessions_completed_today(enrollment),
    )

    refusal = _extra_session_refusal(user, enrollment)
    if refusal is not None:
        return refusal

    try:
        outcome, session = _run_with_sync_timeout(release_extra_session, user, enrollment)
    except concurrent.futures.TimeoutError:
        logger.warning("extra_session_timeout enrollment=%s", enrollment.id)
        outcome, session = "preparing", None
    except Exception:
        logger.exception("Failed to release extra session enrollment=%s", enrollment.id)
        return Response(
            {"error": "Failed to generate session. Please try again later."},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )

    if outcome == "locked":
        # State changed between the check above and the guard's own.
        refusal = _extra_session_refusal(user, enrollment)
        if refusal is not None:
            return refusal

    if session is None:
        return Response(
            {"status": "preparing", **_session_state_fields(user, enrollment, "preparing")},
            status=status.HTTP_202_ACCEPTED,
        )
    return Response(
        {
            **_build_session_response(session.payload_json, session, user),
            **_session_state_fields(user, enrollment, "start"),
        },
        status=status.HTTP_200_OK,
    )


@api_view(['GET'])
def get_session_questions(request, session_id):
    """
    Returns the full question list for a session, grouped by focus area.
    Called when the student taps "Begin session".

    Response: { "focusAreas": [{ "topicName", "type", "questions": [...] }] }
    """
    try:
        session = DailySession.objects.get(
            session_id=session_id, user_id=request.user.id
        )
    except DailySession.DoesNotExist:
        return Response({"error": "Session not found"}, status=status.HTTP_404_NOT_FOUND)

    # SESS-01 revision: this is the "student started" marker — IN_PROGRESS
    # means an attempt is underway, so get_today_session can serve a resume
    # instead of a stale READY/generate branch. Conditional on status=READY
    # so re-fetching questions on an already-IN_PROGRESS session is a no-op,
    # not an error.
    DailySession.objects.filter(
        pk=session.pk, status=DailySession.Status.READY,
    ).update(status=DailySession.Status.IN_PROGRESS)

    focus_areas = session.payload_json.get("focusAreas", [])
    return Response({
        "sessionId": str(session_id),
        "focusAreas": [
            {
                "topicName": area["topic"],
                "type": area["type"],
                "questions": area.get("questions", []),
            }
            for area in focus_areas
        ],
    }, status=status.HTTP_200_OK)


@api_view(['POST'])
def submit_session(request, session_id):
    """
    Submit all answers for a daily session (DS-009).

    Body: SessionSubmitSerializer shape — focus_area_attempts grouped by topic.
    """
    serializer = SessionSubmitSerializer(data=request.data)
    if not serializer.is_valid():
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    data = serializer.validated_data
    try:
        result = process_session_attempts(
            user_id=request.user.id,
            session_id=str(session_id),
            session_started_at=data["session_started_at"],
            focus_area_attempts=data["focus_area_attempts"],
        )
        return Response(result, status=status.HTTP_200_OK)
    except SessionNotFound:
        return Response({"error": "Session not found"}, status=status.HTTP_404_NOT_FOUND)
    except SessionForbidden:
        return Response({"error": "Forbidden"}, status=status.HTTP_403_FORBIDDEN)
    except SessionAlreadySubmitted:
        return Response(
            {"status": "already_submitted", "session_id": str(session_id)},
            status=status.HTTP_409_CONFLICT,
        )
    except UnknownQuestionId as e:
        return Response(
            {"error": f"Unknown question_id: {e.question_id}"},
            status=status.HTTP_422_UNPROCESSABLE_ENTITY,
        )
    except Exception:
        logger.exception("Failed to submit session attempts")
        return Response(
            {"error": "Failed to submit session. Please try again later."},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )


@api_view(['POST'])
def prepare_next_session(request, session_id):
    """
    SESS-02: generate the NEXT day's session synchronously, right after a
    submit. The frontend fires this fire-and-forget after a successful submit
    and ignores the result — nothing in the UI blocks on it.

    The session must belong to the caller and be COMPLETED. We generate for
    available_on = session_date + 1 (the India date of submission plus a day,
    so it stays correct even when the student skips days) via the SESS-01
    guard, synchronously with the same ~9s timeout as the lazy path.

    Idempotent by construction: the guard's one-open-slot-per-enrollment
    invariant means two calls — or two concurrent calls — generate at most
    one session. Returns {status: ready | already_ready | in_progress |
    failed | locked} (always HTTP 200; ownership/state errors are 403/404/409).

    If this never fires (student closed the app), nothing breaks: the on-login
    fallback in get_today_session generates a session lazily instead.
    """
    try:
        session = DailySession.objects.get(session_id=session_id, user_id=request.user.id)
    except DailySession.DoesNotExist:
        return Response({"error": "Session not found"}, status=status.HTTP_404_NOT_FOUND)

    if session.status != DailySession.Status.COMPLETED:
        return Response(
            {"error": "Session is not completed"}, status=status.HTTP_409_CONFLICT,
        )

    enrollment = session.enrollment
    if enrollment is None:
        # No enrollment to generate against — nothing to prepare. The lazy
        # fallback can't key off this either, so just report no-op.
        return Response({"status": "failed"}, status=status.HTTP_200_OK)

    # Course-access lock (PAY-05) — the guard also refuses, but surface it
    # distinctly so the frontend can tell "locked" apart from "failed".
    if not course_access_allowed(request.user.id, enrollment.course):
        return Response({"status": "locked"}, status=status.HTTP_200_OK)

    target_date = (session.session_date or india_today()) + timedelta(days=1)

    # Fast path: an open slot already exists for this enrollment, so the guard
    # would not generate anyway. Report it without spending a thread.
    existing_open = DailySession.objects.filter(
        enrollment=enrollment, status__in=DailySession.OPEN_STATUSES,
    ).first()
    if existing_open is not None:
        if existing_open.status == DailySession.Status.READY:
            return Response({"status": "already_ready"}, status=status.HTTP_200_OK)
        return Response({"status": "in_progress"}, status=status.HTTP_200_OK)

    # Generate synchronously in a thread so we can time it out (same reasoning
    # as get_today_session: SIGALRM is main-thread-only under gthread workers).
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    future = executor.submit(
        generate_daily_session, enrollment=enrollment,
        available_on=target_date, purpose=PURPOSE_NEXT_DAY,
    )
    try:
        _payload, generated = future.result(timeout=_SYNC_GEN_TIMEOUT_SECONDS)
        if generated is not None:
            logger.info(
                "session_generated source=prepare_next enrollment=%s available_on=%s",
                enrollment.id, target_date.isoformat(),
            )
            return Response({"status": "ready"}, status=status.HTTP_200_OK)
        # (None, None) with no row we claimed — a concurrent call won the race.
        if DailySession.objects.filter(
            enrollment=enrollment, status=DailySession.Status.READY,
        ).exists():
            return Response({"status": "already_ready"}, status=status.HTTP_200_OK)
        return Response({"status": "in_progress"}, status=status.HTTP_200_OK)

    except concurrent.futures.TimeoutError:
        # Still generating in the background; the guard finalizes/cleans up the
        # claimed row on its own. The next login picks it up.
        return Response({"status": "in_progress"}, status=status.HTTP_200_OK)

    except Exception:
        logger.exception("prepare_next generation failed enrollment=%s", enrollment.id)
        return Response({"status": "failed"}, status=status.HTTP_200_OK)

    finally:
        executor.shutdown(wait=False)


@api_view(['GET'])
def get_session_review(request, session_id):
    """
    Re-fetches a previously submitted session's results (DS-010).

    Returns the exact payload the /submit call returned at submission time —
    lets the frontend show a "review" screen later without re-submitting.
    """
    try:
        session = DailySession.objects.get(
            session_id=session_id, user_id=request.user.id
        )
    except DailySession.DoesNotExist:
        return Response({"error": "Session not found"}, status=status.HTTP_404_NOT_FOUND)

    if session.completed_at is None or session.results_json is None:
        return Response(
            {"error": "Session has not been submitted yet"},
            status=status.HTTP_409_CONFLICT,
        )

    return Response(session.results_json, status=status.HTTP_200_OK)


@api_view(['GET'])
def list_solved_sessions(request):
    """
    Lists all of the user's completed sessions as lightweight summaries, so
    the frontend can fetch any particular one by uuid via /sessions/{id}/review.
    """
    sessions = DailySession.objects.filter(
        user=request.user, status=DailySession.Status.COMPLETED,
    ).order_by('-completed_at')

    return Response({
        "sessions": [
            {
                "sessionId": str(session.session_id),
                "subject": session.subject,
                "date": session.completed_at.date().isoformat() if session.completed_at else None,
                "topicHeadline": (session.payload_json.get("focusAreas") or [{}])[0].get("topicHeadline"),
            }
            for session in sessions
        ],
    }, status=status.HTTP_200_OK)


def _build_session_response(raw: dict, session: DailySession, user) -> dict:
    """
    Transforms the generator's raw payload into the API response shape.

    Focus area questions are stripped — they live in DailySession.payload_json
    and are fetched separately when the student actually begins the session.
    The response shape matches the docx spec (Section 3.1) plus isCompleted
    and completion fields so the frontend can render the right state.
    """
    focus_areas = raw.get("focusAreas", [])
    top = focus_areas[0] if focus_areas else {}

    transformed_areas = [
        {
            "topicName": area["topic"],
            "questionCount": area["questionCount"],
            "type": area["type"],
            # accuracy only meaningful for weakness; null for new/review/advance
            "accuracy": area.get("accuracy") if area["type"] == "weakness" else None,
        }
        for area in focus_areas
    ]

    response = {
        "sessionId": raw["sessionId"],
        "subject": raw["subject"],
        "topicHeadline": top.get("topicHeadline", ""),
        "reason": top.get("reason", ""),
        "questionCount": raw["questionCount"],
        "estimatedMinutes": raw["estimatedMinutes"],
        "bloomsRange": raw["bloomsRange"],
        "weeklyProgress": {
            "completed": raw["weeklyProgress"],
            "target": 5,
        },
        "focusAreas": transformed_areas,
        "sessionStatus": session.status,
        "isCompleted": session.is_completed,
        "completionAccuracy": None,
        "completionQuestions": None,
        "completionStreak": None,
    }

    if session.is_completed:
        streak = 0
        try:
            from users.models import UserStats
            stats = UserStats.objects.get(user_id=user.id)
            streak = stats.current_streak
        except Exception:
            pass
        response["completionAccuracy"] = session.completion_accuracy
        response["completionQuestions"] = session.completion_questions
        response["completionStreak"] = streak

    return response


@api_view(['GET'])
def pollRoadmap(request):
    serializer = GetJobRequestSerializer(data=request.query_params)
    if not serializer.is_valid():
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
    try:
        roadmapJob =fetchRoadmapJob(request.user.id,**serializer.validated_data)
        logger.info("successfully fetched the roadmap job and processing the response")
        return Response(
            roadmapJob,
            status=status.HTTP_200_OK
        )
    except RoadmapJob.DoesNotExist:
        return Response(
            {"error": "Job not found"},
            status=status.HTTP_404_NOT_FOUND,
        )

    
    

    

    


    
    

    




    


