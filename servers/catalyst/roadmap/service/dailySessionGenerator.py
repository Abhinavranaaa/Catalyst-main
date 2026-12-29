import json
import logging
import uuid
from datetime import timedelta
from typing import Optional

from django.db import IntegrityError, transaction
from django.db.models import Min, Max
from django.utils import timezone
from langchain.schema import HumanMessage
from langchain_openai import ChatOpenAI
from qdrant_client import QdrantClient
import os
from dotenv import load_dotenv

from catalyst.ai_resources import generate_embedding_from_text
from catalyst.constants import (
    COLLECTION_NAME_CONSTANT, GROK_API_KEY, LLM_PROVIDER, GROK, OPENAI,
    OPENAI_API_KEY, SESSION_PLAN_PROMPT, LLM_MODEL_ROADMAP,
)
from catalyst.utils import remove_think_blocks, india_today
from payments.policy import can_release_extra, course_access_allowed
from practice.models import SessionAttempt
from practice.service.sessionTopicAccuracy import get_session_topic_accuracy
from question.models import Question
from roadmap.models import DailySession
from roadmap.service.generate import parse_llm_response_to_json

# SESS-01 revision: why a GENERATING claim is reclaimed rather than trusted
# forever — a worker can die mid-generation (OOM, deploy restart) and leave
# a GENERATING row nobody will ever finalize. 120s is comfortably above the
# normal LLM+embedding generation time but still short enough that a student
# isn't stuck behind a dead claim for long.
_STALE_GENERATION_SECONDS = 120

# generate_daily_session's `purpose` values — informational (logging/future
# analytics) only; the generation logic itself is identical across all three.
PURPOSE_NEXT_DAY = "NEXT_DAY"
PURPOSE_FALLBACK = "FALLBACK"
PURPOSE_EXTRA = "EXTRA"

logger = logging.getLogger(__name__)

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
BASE_DIR = os.path.abspath(os.path.join(CURRENT_DIR, '..', '..'))

if os.getenv("RENDER") != "true":
    load_dotenv(os.path.join(BASE_DIR, '.env'), override=True)

_VECTOR_DB_URL = os.getenv("VECTOR_DB_URL")
_VECTOR_DB_KEY = os.getenv("VECTOR_DB_KEY")
_COLLECTION_NAME = os.getenv(COLLECTION_NAME_CONSTANT)
_GROK_KEY = os.getenv(GROK_API_KEY)
_OPENAI_KEY = os.getenv(OPENAI_API_KEY)
_ROADMAP_MODEL = os.getenv(LLM_MODEL_ROADMAP) or "llama-3.3-70b-versatile"
_LLM_PROVIDER = os.getenv(LLM_PROVIDER, GROK)

qdrant = QdrantClient(url=_VECTOR_DB_URL, api_key=_VECTOR_DB_KEY)

if _LLM_PROVIDER == GROK:
    _llm = ChatOpenAI(
        model=_ROADMAP_MODEL,
        api_key=_GROK_KEY,
        base_url="https://api.groq.com/openai/v1",
        temperature=0.2,
        max_tokens=600,
    )
else:
    _llm = ChatOpenAI(
        model=_ROADMAP_MODEL,
        api_key=_OPENAI_KEY,
        temperature=0.2,
        max_tokens=600,
    )

# Difficulty integer ranges per session area type
_DIFFICULTY_RANGES = {
    "new":      {1, 2},
    "weakness": {1, 2, 3, 4, 5},
    "review":   {2, 3, 4, 5},
    "advance":  {4, 5},          # hard questions only — Bloom's progression
}

_BLOOM_RANGES = {
    "new":      {1, 2, 3},           # Remember, Understand, Apply — build foundations
    "weakness": {1, 2, 3},           # same — shore up basics before higher-order thinking
    "review":   {2, 3, 4},           # Understand, Apply, Analyze — consolidate
    "advance":  {4, 5, 6},           # Analyze, Evaluate, Create — push mastered topics
}

_DEFAULT_COUNTS = {"weakness": 8, "new": 6, "review": 5, "advance": 4}
_DIFFICULTY_LABEL = {"new": "easy", "weakness": "mixed", "review": "medium", "advance": "hard"}


# ── Public entry point ────────────────────────────────────────────────────────

def reclaim_stale_generation(enrollment) -> None:
    """
    Supersede a GENERATING row that's been open for longer than
    _STALE_GENERATION_SECONDS, so a dead worker's abandoned claim doesn't
    block this enrollment forever. Safe to call unconditionally before every
    claim attempt — a no-op when there's no stale row.
    """
    cutoff = timezone.now() - timedelta(seconds=_STALE_GENERATION_SECONDS)
    DailySession.objects.filter(
        enrollment=enrollment, status=DailySession.Status.GENERATING, generated_at__lt=cutoff,
    ).update(status=DailySession.Status.SUPERSEDED)


def claim_generation_slot(enrollment, date) -> Optional[DailySession]:
    """
    Atomically claim the right to generate a session for this enrollment.

    Backed by the one_open_session_per_enrollment partial unique constraint:
    only one caller can win the INSERT while this enrollment has an open
    row (GENERATING/READY/IN_PROGRESS), so concurrent requests (e.g. rapid
    polling from the frontend while generation is slow) can detect an
    in-flight generation instead of each kicking off their own redundant
    LLM + embedding pipeline.

    Returns the claimed GENERATING row, or None if an open row for this
    enrollment already exists (another request is already generating it,
    or one is already READY/IN_PROGRESS) — the loser path, no LLM call made.
    """
    try:
        with transaction.atomic():
            return DailySession.objects.create(
                enrollment=enrollment,
                user_id=enrollment.user_id,
                subject=enrollment.course,
                date=date,
                payload_json={},
                session_id=uuid.uuid4(),
                status=DailySession.Status.GENERATING,
                is_completed=False,
                available_on=date,
            )
    except IntegrityError:
        return None


def generate_daily_session(enrollment, available_on=None, purpose=PURPOSE_FALLBACK) -> tuple:
    """
    Single entry point for generating a session. `purpose` is one of
    PURPOSE_NEXT_DAY / PURPOSE_FALLBACK / PURPOSE_EXTRA (informational).

    `available_on` defaults to today (the normal lazy-generation call from
    get_today_session). Callers pre-generating a future/past-due date
    (e.g. the eager next-session task fired right after a submit, or an
    EXTRA session released by a premium student) pass it explicitly.

    Refuses to spend an LLM call — and claims no row at all — when the
    enrollment's course access has lapsed (PAY-05). Returns (None, None) in
    that case, same shape as the "someone else already claimed it" loser
    path below, so callers only need one branch for "no session, try later
    or tell the user why".

    Always leaves the claimed row in a terminal state before returning:
    READY on success, or deleted on failure — but only if it's still the row
    THIS call claimed (see the conditional finalize/delete below). This
    matters even when the caller (the sync-generation-with-timeout view) has
    already given up and moved on — without this cleanup, a failure here
    would otherwise be silently swallowed (nothing re-collects this thread's
    exception once the request that spawned it has already returned) and a
    stuck GENERATING row would block every future generation attempt for
    this enrollment.
    """
    user_id = enrollment.user_id
    subject = enrollment.course
    available_on = available_on or india_today()

    if not course_access_allowed(user_id, subject):
        logger.info(
            "Session generation refused — course access lapsed enrollment=%s purpose=%s",
            enrollment.id, purpose,
        )
        return None, None

    reclaim_stale_generation(enrollment)

    existing_open = DailySession.objects.filter(
        enrollment=enrollment, status__in=DailySession.OPEN_STATUSES,
    ).first()
    if existing_open is not None:
        if existing_open.status == DailySession.Status.READY:
            return existing_open.payload_json, existing_open
        # GENERATING (another caller just claimed it) or IN_PROGRESS (student
        # is mid-attempt) — loser path, no LLM call.
        return None, None

    session_row = claim_generation_slot(enrollment, available_on)
    if session_row is None:
        # Lost the race between the check above and the claim INSERT.
        existing_open = DailySession.objects.filter(
            enrollment=enrollment, status__in=DailySession.OPEN_STATUSES,
        ).first()
        if existing_open is not None and existing_open.status == DailySession.Status.READY:
            return existing_open.payload_json, existing_open
        return None, None

    try:
        return _build_and_finalize_session(
            enrollment, session_row, user_id, subject, available_on,
        )
    except Exception:
        logger.exception(
            "Daily session generation failed enrollment=%s session_id=%s purpose=%s — releasing claimed slot",
            enrollment.id, session_row.session_id, purpose,
        )
        # Only delete if it's still the GENERATING row we claimed — a
        # reclaimed-as-stale claim must not be resurrected or double-deleted.
        DailySession.objects.filter(
            pk=session_row.pk, status=DailySession.Status.GENERATING,
        ).delete()
        raise


def release_extra_session(user, enrollment) -> tuple:
    """
    SESS-01 revision: the only way an EXTRA (premium, beyond-the-regular-one)
    session gets served. Never creates a READY row directly — either
    releases a pre-generated next-day row early, reports an in-flight
    generation, or hands off to generate_daily_session(purpose=EXTRA).

    Returns (status, session_or_none):
      ("locked", None)        — policy check failed (see reason via
                                 can_release_extra if the caller needs it)
      ("preparing", None)     — a GENERATING row is already in flight, now
                                 dated today
      ("ready", DailySession) — a session is available now (released or
                                 freshly generated)
    """
    today = india_today()

    ok, _reason = can_release_extra(user.id, enrollment)
    if not ok:
        return "locked", None

    # A claim abandoned by a dead worker must not answer "preparing" forever.
    reclaim_stale_generation(enrollment)

    # An in-flight generation is pulled forward to today, so it can be started
    # as soon as it finishes. Checked before READY: one that finishes between
    # the two queries is released below instead.
    if DailySession.objects.filter(
        enrollment=enrollment, status=DailySession.Status.GENERATING,
    ).update(available_on=today):
        return "preparing", None

    # Double-tap safe: a second call matches no future-dated row and returns
    # the same, already released session.
    ready = DailySession.objects.filter(enrollment=enrollment, status=DailySession.Status.READY)
    ready.filter(available_on__gt=today).update(available_on=today)
    session = ready.first()
    if session is not None:
        return "ready", session

    _payload, session = generate_daily_session(enrollment, available_on=today, purpose=PURPOSE_EXTRA)
    if session is None:
        return "preparing", None
    return "ready", session


def _build_and_finalize_session(enrollment, session_row, user_id, subject, today) -> tuple:
    # ── Step 1: load topic accuracy ───────────────────────────────────────────
    topic_accuracy = get_session_topic_accuracy(user_id, subject)

    recently_answered_ids: set[str] = set(
        SessionAttempt.objects
        .filter(
            user_id=user_id,
            session__subject=subject,
            created_at__gte=timezone.now() - timedelta(days=14),
            skipped=False,
        )
        .values_list("question_id", flat=True)
    )
    recently_answered_ids = {str(i) for i in recently_answered_ids}

    # ── Step 2: LLM session plan ──────────────────────────────────────────────
    overall_accuracy = _compute_overall_accuracy(topic_accuracy)
    focus_areas = _plan_session(subject, topic_accuracy, overall_accuracy)

    if not focus_areas:
        logger.warning("LLM returned no focus areas — using deterministic fallback")
        focus_areas = _fallback_focus_areas(topic_accuracy)

    # ── Step 2b: embed per-topic accuracy into focus areas (weakness only) ───
    accuracy_map = {t["topic"]: t["accuracy"] for t in topic_accuracy}
    for area in focus_areas:
        area["accuracy"] = accuracy_map.get(area["topic"]) if area["type"] == "weakness" else None

    # ── Step 3: fetch questions per focus area ────────────────────────────────
    used_ids: set[str] = set(recently_answered_ids)
    all_question_ids: list[str] = []
    for area in focus_areas:
        questions = _fetch_questions_for_area(
            subject=subject,
            topic=area["topic"],
            area_type=area["type"],
            count=area["questionCount"],
            exclude_ids=used_ids,
        )
        area["questions"] = questions
        area["questionCount"] = len(questions)
        fetched_ids = [q["id"] for q in questions]
        all_question_ids.extend(fetched_ids)
        used_ids.update(fetched_ids)

    # ── Step 4: derived fields ────────────────────────────────────────────────
    total_questions = sum(a["questionCount"] for a in focus_areas)
    estimated_minutes = round(total_questions * 1.2)

    bloom_stats = (
        Question.objects
        .filter(id__in=all_question_ids, bloom_level__isnull=False)
        .aggregate(min_bloom=Min("bloom_level"), max_bloom=Max("bloom_level"))
    )
    blooms_range = {
        "min": bloom_stats["min_bloom"] or 1,
        "max": bloom_stats["max_bloom"] or 3,
    }

    monday = today - timedelta(days=today.weekday())
    weekly_completed = DailySession.objects.filter(
        enrollment=enrollment,
        date__gte=monday,
        status=DailySession.Status.COMPLETED,
    ).count()

    # ── Step 5: assemble and finalize the claimed slot ───────────────────────
    payload = {
        "sessionId": str(session_row.session_id),
        "date": today.isoformat(),
        "subject": subject,
        "questionCount": total_questions,
        "estimatedMinutes": estimated_minutes,
        "weeklyProgress": weekly_completed,
        "bloomsRange": blooms_range,
        "overallAccuracy": overall_accuracy,
        "focusAreas": focus_areas,
    }

    # Conditional on status=GENERATING: if this row was reclaimed as stale
    # while the LLM call above was still running, a plain save() here would
    # resurrect it as READY after another caller has already moved past it.
    # The conditional update makes that a silent no-op instead — the LLM
    # work is wasted but no incorrect state is written.
    session_row.payload_json = payload
    session_row.status = DailySession.Status.READY
    updated = DailySession.objects.filter(
        pk=session_row.pk, status=DailySession.Status.GENERATING,
    ).update(payload_json=payload, status=DailySession.Status.READY)
    if not updated:
        logger.warning(
            "Generation finished after slot was reclaimed as stale — discarding enrollment=%s session_id=%s",
            enrollment.id, session_row.session_id,
        )
        return None, None
    return payload, session_row


# ── Helpers ───────────────────────────────────────────────────────────────────

def _compute_overall_accuracy(topic_accuracy: list[dict]) -> int:
    total_attempts = sum(t["attempts"] for t in topic_accuracy)
    if not total_attempts:
        return 0
    total_correct = sum(round(t["accuracy"] * t["attempts"] / 100) for t in topic_accuracy)
    return round(total_correct / total_attempts * 100)


def _plan_session(subject: str, topic_accuracy: list[dict], overall_accuracy: int) -> list[dict]:
    if not topic_accuracy:
        return []

    topics_json = json.dumps(
        [
            {
                "topic": t["topic"],
                "type": t["type"],
                "accuracy": t["accuracy"],
                "attempts": t["attempts"],
            }
            for t in topic_accuracy
        ],
        indent=2,
    )

    prompt = SESSION_PLAN_PROMPT.format(
        subject=subject,
        overall_accuracy=overall_accuracy,
        topics_json=topics_json,
    )

    try:
        response = _llm.invoke([HumanMessage(content=prompt)])
        text = remove_think_blocks(response.content)
        parsed = parse_llm_response_to_json(text, debug_log=logger.debug)
        if parsed and "focusAreas" in parsed:
            areas = parsed["focusAreas"][:4]
            for area in areas:
                area_type = area.get("type", "new")
                area.setdefault("questionCount", _DEFAULT_COUNTS.get(area_type, 6))
                area.setdefault("difficulty", _DIFFICULTY_LABEL.get(area_type, "mixed"))
                area.setdefault("topicHeadline", area.get("topic", "")[:60])
                area.setdefault("reason", "")
            return areas
    except Exception:
        logger.exception("Session plan LLM call failed")

    return []


def _fallback_focus_areas(topic_accuracy: list[dict]) -> list[dict]:
    """
    Deterministic fallback — no LLM.
    Mastered topics become "advance"; everything else sorted by priority.
    """
    priority = {"weakness": 0, "new": 1, "review": 2, "mastered": 3}
    sorted_topics = sorted(topic_accuracy, key=lambda t: priority.get(t["type"], 9))

    result = []
    for t in sorted_topics[:4]:
        t_type = t["type"]
        # Promote mastered → advance
        if t_type == "mastered":
            t_type = "advance"
        accuracy_str = f"{t['accuracy']}% on {t['attempts']} attempt(s)."
        result.append({
            "topic": t["topic"],
            "type": t_type,
            "questionCount": _DEFAULT_COUNTS.get(t_type, 6),
            "difficulty": _DIFFICULTY_LABEL.get(t_type, "mixed"),
            "topicHeadline": f"Focus: {t['topic']}"[:60],
            "reason": accuracy_str[:150],
        })
    return result


def _fetch_questions_for_area(
    subject: str,
    topic: str,
    area_type: str,
    count: int,
    exclude_ids: set[str],
) -> list[dict]:
    """
    Fetches `count` questions for a focus area.
    `exclude_ids` contains both recently-answered IDs (cross-session dedup)
    and questions already selected for earlier areas in this session (cross-area dedup).
    """
    difficulty_hint = _DIFFICULTY_LABEL.get(area_type, "mixed")
    query_text = f"Subject: {subject}. Topic: {topic}. Difficulty: {difficulty_hint}"

    questions = []
    try:
        query_vector = generate_embedding_from_text(query_text)

        fetch_limit = count + len(exclude_ids) + 10

        hits = qdrant.search(
            collection_name=_COLLECTION_NAME,
            query_vector=query_vector,
            limit=fetch_limit,
            score_threshold=0.45,
            with_payload=False,
        )

        candidate_ids = [
            str(hit.id) for hit in hits
            if str(hit.id) not in exclude_ids
        ]

        questions = _fetch_from_postgres(candidate_ids, subject, topic, area_type, count, exclude_ids)
    except Exception:
        logger.warning(
            "Embedding/vector search failed for subject=%s topic=%s area_type=%s — "
            "falling back to Postgres-only question selection (no semantic ranking)",
            subject, topic, area_type, exc_info=True,
        )
        questions = []

    if len(questions) < count:
        questions = _fill_from_fallback(
            questions, subject, topic, area_type, exclude_ids, count
        )

    return [_format_question(q) for q in questions]


def _fetch_from_postgres(
    ids: list[str], subject: str, topic: str, area_type: str, target_count: int,
    exclude_ids: set[str] = frozenset(),
) -> list:
    if not ids:
        return []

    allowed_difficulties = _DIFFICULTY_RANGES.get(area_type, {1, 2, 3, 4, 5})
    allowed_blooms = _BLOOM_RANGES.get(area_type, {1, 2, 3, 4, 5, 6})

    # Qdrant search has no subject/topic payload filter — it's pure semantic
    # nearest-neighbor across the whole collection (all courses). Re-scope
    # here so a stray high-similarity hit from another subject/topic can
    # never leak into this focus area.
    qs = list(
        Question.objects
        .filter(id__in=ids, subject=subject, topic=topic)
        .select_related("set")
        .only(
            "id", "text", "options", "response_type", "tolerance", "difficulty",
            "bloom_level", "topic", "set", "position_in_set", "image_url",
            "snippet_language", "snippet_body", "snippet_line_range", "snippet_output",
        )
    )

    id_order = {qid: idx for idx, qid in enumerate(ids)}
    qs.sort(key=lambda q: id_order.get(str(q.id), 9999))

    qs = [
        q for q in qs
        if q.difficulty in allowed_difficulties
        and (q.bloom_level is None or q.bloom_level in allowed_blooms)
    ]

    return resolve_set_membership(qs, exclude_ids, target_count=target_count)


def resolve_set_membership(
    candidate_questions: list, recently_answered_ids: set[str], target_count: Optional[int] = None,
) -> list:
    """
    Expands any set-member question into its full set, in position_in_set
    order. If any member of that set is unavailable (already answered
    recently, filtered out upstream, etc.), the whole set is dropped —
    a session must never show a partial set.

    Standalone questions (set_id is None) pass through unchanged.

    `target_count`, when given, is a floor, not a ceiling: once it's met we
    stop pulling in new candidates, but a set already in progress is always
    resolved in full — sets are the only thing allowed to push the result
    past target_count, standalone questions never do.
    """
    resolved = []
    seen_sets = set()

    for q in candidate_questions:
        if target_count is not None and len(resolved) >= target_count:
            break

        if q.set_id is None:
            resolved.append(q)
            continue

        if q.set_id in seen_sets:
            continue

        seen_sets.add(q.set_id)

        full_set = list(q.set.questions.order_by("position_in_set"))
        if all(str(member.id) not in recently_answered_ids for member in full_set):
            resolved.extend(full_set)
        # else: drop the whole set silently, do not partially include it

    return resolved


def _fill_from_fallback(
    existing: list,
    subject: str,
    topic: str,
    area_type: str,
    exclude_ids: set[str],
    target_count: int,
) -> list:
    needed = target_count - len(existing)
    if needed <= 0:
        return existing

    allowed_difficulties = _DIFFICULTY_RANGES.get(area_type, {1, 2, 3, 4, 5})
    allowed_blooms = _BLOOM_RANGES.get(area_type, {1, 2, 3, 4, 5, 6})
    all_exclude = exclude_ids | {str(q.id) for q in existing}

    from django.db.models import Q

    # Fetch more candidate rows than strictly `needed` — a set member found
    # near the end of this slice still needs its siblings pulled in by
    # resolve_set_membership below, which can only expand candidates it can
    # see. Slack is intentionally generous since this is the fallback path
    # (no relevance ranking to lean on).
    candidates = list(
        Question.objects
        .filter(
            Q(bloom_level__isnull=True) | Q(bloom_level__in=allowed_blooms),
            subject=subject,
            topic=topic,
            difficulty__in=allowed_difficulties,
        )
        .exclude(id__in=all_exclude)
        .select_related("set")
        .order_by("difficulty", "bloom_level")
        .only(
            "id", "text", "options", "response_type", "tolerance", "difficulty",
            "bloom_level", "topic", "set", "position_in_set", "image_url",
            "snippet_language", "snippet_body", "snippet_line_range", "snippet_output",
        )[:needed + 20]
    )

    extra = resolve_set_membership(candidates, all_exclude, target_count=needed)

    logger.info(
        "Fallback filled %d/%d questions for subject=%s topic=%s area_type=%s",
        len(extra), needed, subject, topic, area_type,
    )

    if len(extra) < needed:
        extra = _relax_fill(
            extra, subject, topic, all_exclude, needed,
            allowed_difficulties, allowed_blooms, area_type,
        )

    return existing + extra


def _band_distance(value, allowed: set) -> int:
    if value is None or value in allowed:
        return 0
    return min(abs(value - a) for a in allowed)


def _relax_fill(
    picked: list,
    subject: str,
    topic: str,
    all_exclude: set[str],
    needed: int,
    allowed_difficulties: set,
    allowed_blooms: set,
    area_type: str,
) -> list:
    """
    Strict difficulty/Bloom bands can leave a topic with zero servable
    questions purely because of how it was tagged (e.g. no difficulty 1-2
    questions for a "new" area). Rank the remaining questions by distance
    from the target bands instead of excluding them.
    """
    taken = all_exclude | {str(q.id) for q in picked}
    pool = list(
        Question.objects
        .filter(subject=subject, topic=topic)
        .exclude(id__in=taken)
        .select_related("set")
        .only(
            "id", "text", "options", "response_type", "tolerance", "difficulty",
            "bloom_level", "topic", "set", "position_in_set", "image_url",
            "snippet_language", "snippet_body", "snippet_line_range", "snippet_output",
        )
    )
    pool.sort(key=lambda q: (
        _band_distance(q.difficulty, allowed_difficulties),
        _band_distance(q.bloom_level, allowed_blooms),
    ))

    more = resolve_set_membership(pool, taken, target_count=needed - len(picked))

    logger.info(
        "Relaxed-band fill added %d questions for subject=%s topic=%s area_type=%s "
        "(strict bands yielded %d/%d)",
        len(more), subject, topic, area_type, len(picked), needed,
    )
    return picked + more


def _format_question(q) -> dict:
    # Set-member questions show the set's shared stimulus (image, table, or
    # plain text), not their own — a set has one stimulus, embedded into
    # every member (QT-02/QT-05/QT-06). Standalone questions use their own
    # image_url.
    image_url = q.set.image_url if q.set_id else q.image_url
    table_data = q.set.table_data if q.set_id else None
    table_name = q.set.table_name if q.set_id else None
    table_unit = q.set.table_unit if q.set_id else None
    stimulus_text = q.set.stimulus_text if q.set_id else None

    formatted = {
        "id": str(q.id),
        "text": q.text,
        "response_type": q.response_type,
        "difficulty": q.difficulty_label,
        "bloom_level": q.bloom_level,
        "snippet_body": q.snippet_body,
        "snippet_line_range": q.snippet_line_range,
        "snippet_output": q.snippet_output,
        "image_url": image_url,
        "table_data": table_data,
        "table_name": table_name,
        "table_unit": table_unit,
        "stimulus_text": stimulus_text,
        "isBookmarked": False,
        "status": "unanswered",
    }
    if q.response_type == "numerical":
        # payload_json is a Postgres JSONField written via psycopg2's plain
        # json.dumps — Decimal isn't serializable there, so cast to float.
        formatted["tolerance"] = float(q.tolerance) if q.tolerance is not None else 0.0
    else:
        formatted["options"] = q.options
        formatted["snippet_language"] = q.snippet_language
    return formatted
