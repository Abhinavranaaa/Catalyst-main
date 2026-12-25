from .profileSynthesis import fetchUsrProfile
from typing import Dict, Any, List, Optional
from langchain.prompts import PromptTemplate
from langchain.chains import LLMChain
from langchain.schema import HumanMessage
import json
import logging
from langchain_cerebras import ChatCerebras
from langchain_openai import ChatOpenAI
import os
from dotenv import load_dotenv
from catalyst.constants import MAX_QUESTIONS_PER_ROADMAP, SIMILARITY_THRESHOLD, MAX_QUESTIONS_FETCH_CAP, COLLECTION_NAME_CONSTANT, LLM_MODEL_ROADMAP, MAX_TOKENS, MAX_TOKENS_ROADMAP, LLM_TEMP2, ROADMAP_ID, PROMPT_TEMPLATE_V2, GROK_API_KEY, LLM_PROVIDER, GROK, OPENAI, OPENAI_API_KEY, PROMPT_TEMPLATE_V3, PROMPT_TEMPLATE_V4, MAX_ROADMAPS_PER_WINDOW, WINDOW, LLM_MODEL_ROADMAP
from notifications.services import normalize_interest
from qdrant_client import QdrantClient
import torch
from catalyst.ai_resources import generate_embedding_from_text
from question.models import Question
import ast
from typing import Optional, Union
import re
from typing import Dict
from django.db import transaction
from roadmap.models import Roadmap, RoadmapQuestion, Question, RoadmapJob
from catalyst.utils import remove_think_blocks 
import uuid
import time
from practice.helper import fetchRoadmap,fetchJob
from django.core.exceptions import ValidationError
from catalyst.rate_limit.services import SlidingWindowRateLimitter



logger = logging.getLogger(__name__)
CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
BASE_DIR = os.path.abspath(os.path.join(CURRENT_DIR, '..','..'))

if os.getenv("RENDER") != "true":
    load_dotenv(os.path.join(BASE_DIR, '.env'), override=True)

VECTOR_DB_URL = os.getenv("VECTOR_DB_URL")
VECTOR_DB_KEY = os.getenv("VECTOR_DB_KEY")
CEREBRAS_API_KEY = os.getenv("CEREBRAS_API_KEY")
GROK_API_KEY = os.getenv(GROK_API_KEY)
OPENAI_KEY = os.getenv(OPENAI_API_KEY)
# Roadmap: structured curriculum JSON — default gpt-5.4 (override via LLM_MODEL_ROADMAP).
ROADMAP_MODEL = os.getenv(LLM_MODEL_ROADMAP) or "gpt-5.4"
COLLECTION_NAME = os.getenv(COLLECTION_NAME_CONSTANT)
client = QdrantClient(url=VECTOR_DB_URL, api_key=VECTOR_DB_KEY)

LLM_PROVIDER = os.getenv(LLM_PROVIDER, GROK)

if LLM_PROVIDER == GROK:
    llm = ChatOpenAI(
        model=ROADMAP_MODEL,
        api_key=GROK_API_KEY,
        base_url="https://api.groq.com/openai/v1",
        temperature=LLM_TEMP2,
        max_tokens=MAX_TOKENS_ROADMAP
    )
elif LLM_PROVIDER == OPENAI:
    logger.info(f"Using OpenAI model: {ROADMAP_MODEL}")
    llm = ChatOpenAI(
        model=ROADMAP_MODEL,
        api_key=OPENAI_KEY,
        temperature=LLM_TEMP2,
        max_tokens=MAX_TOKENS_ROADMAP,
    )
else:
    llm = ChatCerebras(
        model_name=ROADMAP_MODEL,
        api_key=CEREBRAS_API_KEY,
        temperature=LLM_TEMP2,
        max_tokens=MAX_TOKENS_ROADMAP
    )

if not VECTOR_DB_URL or not VECTOR_DB_KEY:
    raise Exception("One or more critical environment variables (VECTOR_DB_URL, VECTOR_DB_KEY) are missing.")
if LLM_PROVIDER == GROK and not GROK_API_KEY:
    raise Exception("GROK_API_KEY is missing for LLM_PROVIDER=grok.")
if LLM_PROVIDER == OPENAI and not OPENAI_KEY:
    raise Exception("OPENAI_API_KEY is missing for LLM_PROVIDER=openai.")
if LLM_PROVIDER not in (GROK, OPENAI) and not CEREBRAS_API_KEY:
    raise Exception("CEREBRAS_API_KEY is missing for the configured non-Grok, non-OpenAI LLM provider.")

device = torch.device("cuda" if torch.cuda.is_available() else "cpu")



def generate_roadmap_json(user_id: str, subject: str, topic: str, additional_comments: str = None)->dict:
    # limiter = SlidingWindowRateLimitter(MAX_ROADMAPS_PER_WINDOW,WINDOW)
    # limiter.check(user_id)
    response = generate_roadmap(user_id,subject,topic,additional_comments)
    roadmap_formatted = response["formatted"]
    roadmap = response["raw"]
    roadmap_instance = save_roadmap_response(user_id, raw_roadmap_data=roadmap_formatted, raw_roadmap=roadmap,subject=subject,topic=topic)
    roadmap_formatted[ROADMAP_ID] = roadmap_instance.id
    return roadmap_instance


        

def generate_roadmap(user_id: str, subject: str, topic: str, additional_comments: str = None) -> dict:
    """
    Full pipeline: builds user profile, fetches questions, and composes roadmap via LLM or fallback.
    """
    try:
        start=time.time()
        summary = fetchUsrProfile(user_id)
        end=time.time()
        logger.info(f"profile summary latency: {end - start:.3f} seconds")
        qdrant_hits = fetch_relevant_questions(subject, topic, additional_comments)
        question_data = _fetch_question_metadata(qdrant_hits)
        question_set = _format_results(qdrant_hits, question_data)

        if not question_set:
            logger.warning("No relevant questions found. Falling back to generic roadmap.")
            fallback = create_fallback_roadmap([])
            return {"formatted": reshape_roadmap_for_response(fallback, {}), "raw": fallback}

        roadmap = generate_roadmap_blocks(
            llm=llm,
            user_profile=summary,
            subject=subject,
            topic=topic,
            additional_comments=additional_comments,
            questions=question_set
        )

        roadmap_formatted = reshape_roadmap_for_response(roadmap,question_data)


        return {
            "formatted": roadmap_formatted,
            "raw": roadmap
        }

    except Exception as e:
        logger.error(f"Critical failure in roadmap pipeline: {e}", exc_info=True)
        fallback = create_fallback_roadmap([])
        return {"formatted": reshape_roadmap_for_response(fallback, {}), "raw": fallback}


def fetch_relevant_questions(
    subject: str,
    topic: str,
    additional_comments: Optional[str] = "",
    score_threshold: float = SIMILARITY_THRESHOLD,
):
    """
    Retrieves questions from Qdrant whose cosine similarity exceeds score_threshold.
    The count is dynamic — the LLM decides which to keep when building blocks.
    """
    try:
        query_text = f"Subject: {subject}. Topic: {topic}. {additional_comments}".strip()
        query_vector = generate_embedding_from_text(query_text)
        qdrant_hits = _query_qdrant(query_vector, score_threshold)
        return qdrant_hits

    except Exception as e:
        logger.error(f"🔥 Failed to fetch relevant questions: {e}", exc_info=True)
        return []


def _query_qdrant(query_vector: List[float], score_threshold: float):
    """
    Queries Qdrant for all items above score_threshold, capped at MAX_QUESTIONS_FETCH_CAP.
    """
    logger.info("🔍 Querying Qdrant...")
    start = time.time()
    results = client.search(
        collection_name=COLLECTION_NAME,
        query_vector=query_vector,
        limit=MAX_QUESTIONS_FETCH_CAP,
        score_threshold=score_threshold,
        with_payload=False,
    )
    end = time.time()
    logger.info(f"Qdrant latency: {end - start:.3f}s | threshold={score_threshold} | hits={len(results)}")

    if not results:
        logger.warning("⚠️ No matching results found in Qdrant.")
        return []

    return results


def _fetch_question_metadata(results) -> Dict[str, Question]:
    """
    Fetches full question data from the SQL database using IDs from Qdrant.
    """
    ids = [str(hit.id) for hit in results]
    if not ids:
        return {}

    logger.info(f"📦 Fetching metadata for IDs: {ids}")
    start=time.time()
    questions = Question.objects.filter(id__in=ids)
    metadata = {str(q.id): q for q in questions}
    end = time.time()
    logger.info(f"Supabase latency question set: {end - start:.3f} seconds")
    missing_ids = set(ids) - set(metadata.keys())
    if missing_ids:
        logger.warning(f"🚫 Missing questions in DB for IDs: {missing_ids}")

    return metadata


def _format_results(results, question_metadata: Dict[str, Question]) -> List[Dict]:
    """
    Combines Qdrant similarity scores with full SQL metadata.
    """
    formatted = []

    for hit in results:
        q_id = str(hit.id)
        question = question_metadata.get(q_id)
        if not question:
            continue 

        formatted.append({
            "id": q_id,
            "text": question.text,
            "topic": question.topic or "unknown",
            "subject": question.subject or "unknown",
            "difficulty": question.difficulty_label or "medium",
            "source": question.source or "unknown",
            "options": question.options,
            "correct_index": question.correct_index,
            "similarity_score": round(hit.score, 4)
        })

    logger.info(f"✅ Formatted {len(formatted)} questions from {len(results)} hits.")
    return formatted




RETENTION_HARD_FLOOR = 0.70  # below this, retry — likely over-curation
RETENTION_SOFT_TARGET = 0.85  # aspirational; sub-target is fine if drops are reasoned


def _count_retained_ids(roadmap: Dict[str, Any]) -> set:
    retained = set()
    for block in roadmap.get("blocks", []) or []:
        for q in block.get("questions", []) or []:
            qid = q.get("question_id")
            if qid:
                retained.add(str(qid))
    return retained


def _explained_drop_ids(roadmap: Dict[str, Any]) -> set:
    """IDs the LLM justified dropping in `dropped_questions`."""
    explained = set()
    for entry in roadmap.get("dropped_questions", []) or []:
        qid = entry.get("question_id")
        reason = (entry.get("reason") or "").strip()
        code = (entry.get("criterion_code") or "").strip().upper()
        if qid and reason and code in {"C1", "C2", "C3", "C4", "C5"}:
            explained.add(str(qid))
    return explained


def _invoke_llm(llm, prompt_text: str) -> tuple[str, dict]:
    start = time.time()
    response = llm.invoke([HumanMessage(content=prompt_text)])
    latency = time.time() - start
    usage = response.response_metadata.get("token_usage", {}) or {}
    logger.info(
        f"LLM | model={ROADMAP_MODEL} | "
        f"prompt={usage.get('prompt_tokens', 0)} | "
        f"completion={usage.get('completion_tokens', 0)} | "
        f"total={usage.get('total_tokens', 0)} | "
        f"latency={latency:.3f}s"
    )
    return remove_think_blocks(response.content), usage


def generate_roadmap_blocks(
    llm,
    user_profile: str,
    subject: str,
    topic: str,
    additional_comments: str,
    questions: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """
    Uses LLM to dynamically group, filter, and order questions into a personalized learning roadmap.
    The LLM judges each question on subject/topic/text and emits reasoned drops; this function
    accepts those reasoned drops and only retries when drops are silent or retention is below 70%.
    """
    questions_summary = [
        {
            "id": q["id"],
            "text": (q["text"][:200] + "...") if len(q["text"]) > 200 else q["text"],
            "difficulty": q.get("difficulty") or "medium",
            "topic": q.get("topic") or "general",
            "options": q.get("options") or [],
            "similarity_score": round(q.get("similarity_score", 0.0), 3),
            "correct_index": q.get("correct_index", -1)
        }
        for q in questions
    ]
    input_ids = {str(q["id"]) for q in questions_summary}
    n_input = len(input_ids)
    hard_floor = max(1, -(-n_input * 7 // 10))   # ceil(N * 0.70)
    soft_target = max(1, -(-n_input * 17 // 20))  # ceil(N * 0.85)
    logger.info(
        f"Sending {n_input} questions to LLM | hard_floor={hard_floor} ({RETENTION_HARD_FLOOR:.0%}) "
        f"| soft_target={soft_target} ({RETENTION_SOFT_TARGET:.0%})"
    )

    prompt = PromptTemplate.from_template(PROMPT_TEMPLATE_V4)

    try:
        formatted_prompt = prompt.format(
            user_profile=user_profile,
            subject=subject,
            topic=topic,
            additional_comments=additional_comments or "None",
            questions_data=json.dumps(questions_summary, indent=2)
        )

        response_text, _ = _invoke_llm(llm, formatted_prompt)
        roadmap = parse_llm_response_to_json(response_text, debug_log=logger.debug)

        if not roadmap:
            logger.error("Roadmap output could not be parsed even after fallback.")
            return create_fallback_roadmap(questions)

        retained = _count_retained_ids(roadmap)
        unknown = retained - input_ids
        if unknown:
            logger.warning(f"LLM emitted {len(unknown)} ids not in input bank: {sorted(unknown)[:5]}...")

        valid_retained = retained & input_ids
        explained_drops = _explained_drop_ids(roadmap) & input_ids
        silent_drops = input_ids - valid_retained - explained_drops
        retention_rate = len(valid_retained) / n_input if n_input else 1.0

        logger.info(
            f"Retention: kept={len(valid_retained)} explained_drops={len(explained_drops)} "
            f"silent_drops={len(silent_drops)} rate={retention_rate:.0%} "
            f"blocks={len(roadmap.get('blocks', []))}"
        )

        needs_retry = bool(silent_drops) or len(valid_retained) < hard_floor
        if needs_retry:
            ids_to_recover = sorted(silent_drops)
            reason = []
            if silent_drops:
                reason.append(
                    f"{len(silent_drops)} input IDs are missing from BOTH blocks and "
                    f"dropped_questions (silent drops are forbidden)"
                )
            if len(valid_retained) < hard_floor:
                reason.append(
                    f"retention {retention_rate:.0%} is below the {RETENTION_HARD_FLOOR:.0%} hard floor"
                )
                # When below hard floor, also pull in IDs the LLM dropped with C2/C3
                # (the judgment-call criteria) for reconsideration.
                weak_drops = {
                    str(e.get("question_id"))
                    for e in roadmap.get("dropped_questions", []) or []
                    if (e.get("criterion_code") or "").upper() in {"C2", "C3"}
                }
                ids_to_recover = sorted(set(ids_to_recover) | (weak_drops & input_ids))
            logger.warning(f"Retrying once: {'; '.join(reason)}")

            retry_prompt = (
                formatted_prompt
                + "\n\n═══════════════════════════════════════════════\n"
                + "CORRECTIVE RETRY — PRIOR ATTEMPT FAILED ACCOUNTABILITY\n"
                + "═══════════════════════════════════════════════\n"
                + f"Issue(s): {'; '.join(reason)}.\n\n"
                + "The following input IDs were dropped without sufficient justification. "
                + "Re-read each question's text against subject and topic, then either:\n"
                + "  (a) place it in the most appropriate block, OR\n"
                + "  (b) include it in `dropped_questions` with criterion_code C1/C2/C4/C5 "
                + "and a one-sentence reason that cites the question text.\n"
                + "Do NOT use C3 unless you can point to a near-verbatim retained twin.\n\n"
                + "IDs to reconsider:\n"
                + json.dumps(ids_to_recover, indent=2)
                + "\n\nRe-emit the COMPLETE roadmap JSON. Every input ID must appear in "
                + "exactly one of `blocks` or `dropped_questions`. Output ONLY the JSON object."
            )
            retry_text, _ = _invoke_llm(llm, retry_prompt)
            retry_roadmap = parse_llm_response_to_json(retry_text, debug_log=logger.debug)
            if retry_roadmap:
                retry_retained = _count_retained_ids(retry_roadmap) & input_ids
                retry_explained = _explained_drop_ids(retry_roadmap) & input_ids
                retry_silent = input_ids - retry_retained - retry_explained
                logger.info(
                    f"Retry: kept={len(retry_retained)} explained={len(retry_explained)} "
                    f"silent={len(retry_silent)} rate={len(retry_retained) / n_input:.0%}"
                )
                # Accept retry if it improves either retention or accountability
                if (len(retry_retained) > len(valid_retained)
                        or len(retry_silent) < len(silent_drops)):
                    roadmap = retry_roadmap
            else:
                logger.warning("Corrective retry failed to parse; using original roadmap.")

        return roadmap

    except Exception as e:
        logger.error(f"LLM request failed: {e}", exc_info=True)
        return create_fallback_roadmap(questions)


def create_fallback_roadmap(
    questions: list,
    default_blocks: int = 5,
    questions_per_block: int = 4
) -> dict:
    """
    Deterministically partitions questions if LLM generation fails.
    """
    difficulty_order = {'easy': 1, 'medium': 2, 'hard': 3}
    sorted_questions = sorted(questions, key=lambda q: difficulty_order.get(q.get('difficulty', 'medium'), 2))
    blocks, idx = [], 0

    for block_num in range(1, default_blocks + 1):
        block_questions = []
        for _ in range(questions_per_block):
            if idx < len(sorted_questions):
                q = sorted_questions[idx]
                block_questions.append({
                    "question_id": q['id'],
                    "question_text": q['text'],
                    "options": q.get('options', []),
                    "correct_index": q.get('correct_index', 0),
                    "difficulty": q['difficulty'],
                    "topic": q['topic'],
                    "learning_objective": f"Understand key concept in {q['topic']}"
                })
                idx += 1
        blocks.append({
            "block_number": block_num,
            "block_title": f"Block {block_num}",
            "block_description": f"Step {block_num} topics.",
            "estimated_time": f"{15 + block_num * 5} minutes",
            "questions": block_questions
        })

    return {
        "roadmap_title": "Auto-Generated Learning Roadmap",
        "total_blocks": default_blocks,
        "estimated_duration": f"{default_blocks * 20} minutes",
        "difficulty_level": "mixed",
        "blocks": blocks,
        "learning_tips": "Begin with easier blocks, increase challenge as you gain confidence."
    }

def parse_llm_response_to_json(response: Union[str, dict], debug_log: Optional[callable] = None) -> Optional[dict]:
    """
    Gracefully parses LLM response into a valid JSON dict.
    Strips markdown fences, preamble, and attempts JSON parsing with fallback to ast.literal_eval.
    """
    if isinstance(response, dict):
        return response

    if not isinstance(response, str):
        response = str(response or "")

    cleaned = response.strip()

    cleaned = re.sub(r"^.*?\{", "{", cleaned, flags=re.DOTALL)


    cleaned = re.sub(r"```(?:json)?", "", cleaned).strip()
    
    first_json_brace = cleaned.find("{")
    if first_json_brace > 0:
        cleaned = cleaned[first_json_brace:]

    try:
        return json.loads(cleaned)
    except json.JSONDecodeError as e1:
        if debug_log:
            debug_log(f"json.loads failed: {e1}")

        try:
            result = ast.literal_eval(cleaned)
            if isinstance(result, dict):
                return result
        except Exception as e2:
            if debug_log:
                debug_log(f"Fallback ast.literal_eval failed: {e2}")

    return None


def _attachments_for_question(question: Question) -> list:
    return [att.to_display_dict() for att in question.attachments.all()]


def reshape_roadmap_for_response(raw_roadmap: dict,questions: Dict[str, Question]) -> dict:
    """
    Convert internal roadmap representation to the expected JSON response format,
    preserving your keys and setting isSaved and isExpanded to False.
    Pagination and metadata are omitted as requested.
    """
    roadmap_items = []
    difficulty_map={
        "easy":1,
        "medium":2,
        "hard":3
    }
    score_difficulty_map = {
        1: "Easy",
        2: "Medium",
        3: "Hard"
    }

    roadmap_difficulty = 0
    roadmap_question = 0
    for idx, block in enumerate(raw_roadmap.get("blocks", []), start=1):
        item = {
            "id": f"block-{idx:03d}", 
            "title": block.get("block_title", f"Block {idx}"),
            "summary": block.get("block_description", ""),
            "progressPercentage": 0,
            "isSaved": False,
            "isExpanded": False,
            "questions": []
        }
        score_diff = 0
        ct = 0
        for q in block.get("questions", []):
            qid = q.get("question_id")
            ques = questions.get(qid)

            if not ques:
                logger.warning(f"Question id {qid} not found in question lookup. Skipping.")
                continue
            score_diff+=difficulty_map[normalize_difficulty(ques.difficulty_label)]
            roadmap_difficulty+=score_diff
            ct+=1
            roadmap_question+=1
            if ques:
                question = {
                "id": q.get("question_id", ""),
                "question_text": q.get("question_text", ""),
                "options": ques.options,
                "topic": q.get("topic",""),
                "correct_index": ques.correct_index,
                "isBookmarked": False,
                "status": "unanswered",
                "difficulty": ques.difficulty_label,
                "explanation": ques.explanation or "",
                "distractor_explanations": ques.distractor_explanations or "",
                "bloom_level": ques.bloom_level,
                "snippet_language": ques.snippet_language,
                "snippet_body": ques.snippet_body,
                "snippet_line_range": ques.snippet_line_range,
                "snippet_output": ques.snippet_output,
                "attachments": _attachments_for_question(ques),
                }
            else: 
                logger.warning("No relevant questions found. skipping the q_id due to invalid q_id")
            
            item["questions"].append(question)

        avg_difficulty_score = round(score_diff / ct) if ct else 2
        item["difficulty"] = score_difficulty_map.get(
                avg_difficulty_score, "Medium"
            )

        roadmap_items.append(item)

    roadmap_difficulty = round(roadmap_difficulty/roadmap_question) if roadmap_question else 2
    avg_roadmap_difficulty = score_difficulty_map.get(avg_difficulty_score, "Medium")
    return {
        "roadmapItems": roadmap_items,
        "avg_difficulty": avg_roadmap_difficulty
    }

def save_roadmap_response(user_id: int, raw_roadmap_data: Dict,raw_roadmap: dict, subject:str, topic:str):
    """
    Saves the processed roadmap JSON into Roadmap model's `generated_json`,
    populates other roadmap fields (title, description if any),
    and creates/updates corresponding RoadmapQuestion links.
    
    Args:
        user_id: ID of the User to whom the roadmap belongs.
        raw_roadmap_data: Reformatted roadmap dictionary with 'roadmapItems' key.
    
    Returns:
        Roadmap instance updated or created.
    """
    unique_topics = extract_unique_topics(raw_roadmap,topic)

    title = raw_roadmap.get(
        "roadmap_title",
        raw_roadmap_data.get("roadmapItems", [{}])[0].get("title", "User Roadmap")
    )
    description = raw_roadmap.get("roadmap_description")

    with transaction.atomic():

        roadmap = Roadmap.objects.create(
            user_id=user_id,
            title=title,
            description=description,
            avg_difficulty = raw_roadmap_data.get("avg_difficulty","Medium"),
            generated_json=raw_roadmap_data,
            subject=subject,
            topics=unique_topics
        )
        question_id = set()
        for block in raw_roadmap_data.get("roadmapItems", []):
            for q in block.get("questions", []):
                qid = q.get("id")
                if not qid:
                    continue
                try:
                    question_uuid = uuid.UUID(qid)
                    question_id.add(question_uuid)
                except (ValueError, TypeError, AttributeError):
                    continue
        
        questions = Question.objects.in_bulk(question_id)
        roadmap_questions = [
            RoadmapQuestion(roadmap=roadmap,question=quest,status='unanswered')
            for quest in questions.values()
        ]
        RoadmapQuestion.objects.bulk_create(roadmap_questions,ignore_conflicts=True)

    return roadmap


def sync_roadmap_json_with_question_status(
    roadmap
) -> Dict:
    """
    Sync roadmap.generated_json with latest RoadmapQuestion.status and
    Question.difficulty / Question.explanation so enrichments from external
    services are always reflected when the JSON is read or saved.
    """

    if not roadmap.generated_json:
        return {}

    roadmap_json = roadmap.generated_json

    roadmap_questions = (
        RoadmapQuestion.objects
        .filter(roadmap=roadmap)
        .select_related("question")
        .only(
            "question_id", "status",
            "question__difficulty",
            "question__explanation",
            "question__distractor_explanations",
            "question__bloom_level",
        )
    )

    question_map = {
        str(rq.question_id): {
            "status": rq.status,
            "difficulty": rq.question.difficulty_label,
            "explanation": rq.question.explanation or "",
            "distractor_explanations": rq.question.distractor_explanations or "",
            "bloom_level": rq.question.bloom_level,
        }
        for rq in roadmap_questions
    }

    for block in roadmap_json.get("roadmapItems", []):
        for q in block.get("questions", []):
            qid = q.get("id")
            if not qid:
                continue
            data = question_map.get(qid)
            q["status"] = data["status"] if data else "unanswered"
            if data:
                q["difficulty"] = data["difficulty"]
                q["explanation"] = data["explanation"]
                q["distractor_explanations"] = data["distractor_explanations"]
                q["bloom_level"] = data["bloom_level"]

    return roadmap_json


def fetchRoadmapJson(user_id, roadmap_id: str) -> Dict:
    try:
        roadmap_uuid = uuid.UUID(roadmap_id)
    except (ValueError, TypeError):
        raise ValidationError(f"Invalid roadmap_id: {roadmap_id}")

    roadmap = fetchRoadmap(roadmap_id=roadmap_uuid, user_id=user_id)
    result = roadmap.generated_json
    result[ROADMAP_ID] = str(roadmap_uuid)
    return result

def fetchRoadmapJob(user_id:str,job_id:str)->dict:
    try:
        job_uuid = uuid.UUID(job_id)
    except (ValueError, TypeError):
        raise ValidationError(f"Invalid roadmap_id: {job_id}")
    
    job = fetchJob(job_uuid,user_id)
    if not job.roadmap:
        return {"status":job.status,"error_msg":job.error_message}
    else:
        result = dict(job.roadmap.generated_json)
        result[ROADMAP_ID] = str(job.roadmap.id)
        return {"status":job.status,"result":result,"error_msg":job.error_message}
        
    
    

    
    
    
    
def extract_unique_topics(raw_roadmap: dict, topic: str) -> list[str]:
    seen: set[str] = set()
    seen.add(topic)
    unique_topics: list[str] = []

    main_topic = normalize_interest(topic)
    if main_topic:
        seen.add(main_topic)
        unique_topics.append(main_topic)

    for block in raw_roadmap.get("blocks", []):
        for q in block.get("questions", []):
            raw_topic = q.get("topic", "")
            norm_topic = normalize_interest(raw_topic)

            if not norm_topic:
                continue

            if norm_topic in seen:
                continue

            seen.add(norm_topic)
            unique_topics.append(norm_topic)

    return unique_topics

def normalize_difficulty(difficulty: str) -> str:
    if not difficulty:
        return "medium"
    return difficulty.strip().lower()



# fox that error
# count only successful attempts
# 


