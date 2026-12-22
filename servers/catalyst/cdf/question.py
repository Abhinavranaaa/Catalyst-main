"""Question-level integrity checks.

A database CheckConstraint can enforce "exactly one correct id," but it
can't enforce that a member of a JSON array exists inside a JSON options
list. Without this, "correct_option_ids references stable ids" is only a
convention.
"""

import re

from . import validate as _validate
from .errors import CDFValidationError, ErrorCode

_OPTION_ID_RE = re.compile(r"^o_[a-z0-9]+$")
_QUESTION_TYPES = ("mcq", "msq", "numerical")


def _err(path, code, message):
    return CDFValidationError(path=path, code=code, message=message)


def _prefixed(errors, prefix):
    for err in errors:
        yield _err(f"{prefix}.{err.path}" if err.path else prefix, err.code, err.message)


def iter_question_errors(q):
    if not isinstance(q, dict):
        yield _err("$", ErrorCode.WRONG_TYPE, "question must be an object")
        return

    qtype = q.get("type")
    if qtype not in _QUESTION_TYPES:
        yield _err("type", ErrorCode.UNKNOWN_QUESTION_TYPE, f"unknown question type: {qtype!r}")
        return

    stem = q.get("stem")
    if stem is None:
        yield _err("stem", ErrorCode.MISSING_FIELD, "stem is required")
    else:
        yield from _prefixed(_validate.iter_errors(stem), "stem")

    options = q.get("options", [])
    if not isinstance(options, list):
        yield _err("options", ErrorCode.WRONG_TYPE, "options must be a list")
        options = []

    seen_ids = set()
    option_ids = []
    for i, opt in enumerate(options):
        opt_path = f"options[{i}]"
        if not isinstance(opt, dict):
            yield _err(opt_path, ErrorCode.WRONG_TYPE, "option must be an object")
            continue

        opt_id = opt.get("id")
        if not isinstance(opt_id, str) or not _OPTION_ID_RE.match(opt_id):
            yield _err(f"{opt_path}.id", ErrorCode.INVALID_OPTION_ID, f"invalid option id: {opt_id!r}")
        elif opt_id in seen_ids:
            yield _err(f"{opt_path}.id", ErrorCode.DUPLICATE_OPTION_ID, f"duplicate option id: {opt_id!r}")
        else:
            seen_ids.add(opt_id)
            option_ids.append(opt_id)

        content = opt.get("content")
        if content is None:
            yield _err(f"{opt_path}.content", ErrorCode.MISSING_FIELD, "content is required")
        else:
            yield from _prefixed(_validate.iter_errors(content), f"{opt_path}.content")

    explanation = q.get("explanation")
    if explanation is not None:
        yield from _prefixed(_validate.iter_errors(explanation), "explanation")

    correct_ids = q.get("correct_option_ids") or []
    distractor_explanations = q.get("distractor_explanations") or {}

    if qtype == "numerical":
        if options:
            yield _err("options", ErrorCode.INVALID_NUMERICAL_SHAPE, "numerical question must not have options")
        if correct_ids:
            yield _err(
                "correct_option_ids",
                ErrorCode.INVALID_NUMERICAL_SHAPE,
                "numerical question must not have correct_option_ids",
            )
        numerical = q.get("numerical")
        if not isinstance(numerical, dict) or "value" not in numerical:
            yield _err(
                "numerical",
                ErrorCode.INVALID_NUMERICAL_SHAPE,
                "numerical question requires a numerical object with a value",
            )
    else:
        for i, cid in enumerate(correct_ids):
            if cid not in option_ids:
                yield _err(
                    f"correct_option_ids[{i}]",
                    ErrorCode.UNKNOWN_CORRECT_OPTION,
                    f"correct_option_ids references unknown option: {cid!r}",
                )
        if qtype == "mcq" and len(correct_ids) != 1:
            yield _err(
                "correct_option_ids", ErrorCode.WRONG_CORRECT_COUNT, "mcq must have exactly 1 correct option"
            )
        elif qtype == "msq" and len(correct_ids) < 1:
            yield _err(
                "correct_option_ids", ErrorCode.WRONG_CORRECT_COUNT, "msq must have at least 1 correct option"
            )

    correct_id_set = set(correct_ids)
    for key, value in distractor_explanations.items():
        path = f"distractor_explanations[{key!r}]"
        if key not in option_ids:
            yield _err(
                path, ErrorCode.UNKNOWN_CORRECT_OPTION, f"distractor explanation references unknown option: {key!r}"
            )
            continue
        if key in correct_id_set:
            yield _err(
                path,
                ErrorCode.CORRECT_OPTION_HAS_DISTRACTOR,
                f"distractor explanation attached to correct option: {key!r}",
            )
            continue
        yield from _prefixed(_validate.iter_errors(value), path)


def validate_question(q):
    for err in iter_question_errors(q):
        raise err
