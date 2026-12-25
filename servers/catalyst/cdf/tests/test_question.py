import unittest

from cdf.errors import ErrorCode
from cdf.question import iter_question_errors, validate_question


def _doc(text="x"):
    return {"v": 1, "blocks": [{"t": "text", "value": text}]}


class ValidQuestionTest(unittest.TestCase):
    def test_valid_mcq(self):
        q = {
            "type": "mcq",
            "stem": _doc("stem"),
            "options": [
                {"id": "o_a", "content": _doc("a")},
                {"id": "o_b", "content": _doc("b")},
            ],
            "correct_option_ids": ["o_a"],
        }
        validate_question(q)

    def test_valid_msq(self):
        q = {
            "type": "msq",
            "stem": _doc(),
            "options": [
                {"id": "o_a", "content": _doc()},
                {"id": "o_b", "content": _doc()},
            ],
            "correct_option_ids": ["o_a", "o_b"],
        }
        validate_question(q)

    def test_valid_numerical(self):
        q = {"type": "numerical", "stem": _doc(), "numerical": {"value": 42}}
        validate_question(q)

    def test_valid_with_distractor_explanation_on_wrong_option(self):
        q = {
            "type": "mcq",
            "stem": _doc(),
            "options": [{"id": "o_a", "content": _doc()}, {"id": "o_b", "content": _doc()}],
            "correct_option_ids": ["o_a"],
            "distractor_explanations": {"o_b": _doc("why it's wrong")},
        }
        validate_question(q)

    def test_embedded_cdf_errors_in_stem_are_prefixed_and_surfaced(self):
        q = {
            "type": "mcq",
            "stem": {"v": 1, "blocks": [{"t": "text", "value": ""}]},
            "options": [{"id": "o_a", "content": _doc()}],
            "correct_option_ids": ["o_a"],
        }
        errors = list(iter_question_errors(q))
        self.assertTrue(any(e.code == ErrorCode.EMPTY_VALUE and e.path == "stem.blocks[0].value" for e in errors))


class InvalidQuestionTest(unittest.TestCase):
    def test_rejects_correct_id_not_in_options(self):
        q = {
            "type": "mcq",
            "stem": _doc(),
            "options": [{"id": "o_a", "content": _doc()}],
            "correct_option_ids": ["o_z"],
        }
        errors = list(iter_question_errors(q))
        self.assertTrue(any(e.code == ErrorCode.UNKNOWN_CORRECT_OPTION for e in errors))

    def test_rejects_duplicate_option_ids(self):
        q = {
            "type": "mcq",
            "stem": _doc(),
            "options": [{"id": "o_a", "content": _doc()}, {"id": "o_a", "content": _doc()}],
            "correct_option_ids": ["o_a"],
        }
        errors = list(iter_question_errors(q))
        self.assertTrue(any(e.code == ErrorCode.DUPLICATE_OPTION_ID for e in errors))

    def test_rejects_malformed_option_id(self):
        q = {
            "type": "mcq",
            "stem": _doc(),
            "options": [{"id": "not-valid", "content": _doc()}],
            "correct_option_ids": [],
        }
        errors = list(iter_question_errors(q))
        self.assertTrue(any(e.code == ErrorCode.INVALID_OPTION_ID for e in errors))

    def test_rejects_mcq_with_zero_correct(self):
        q = {
            "type": "mcq",
            "stem": _doc(),
            "options": [{"id": "o_a", "content": _doc()}],
            "correct_option_ids": [],
        }
        errors = list(iter_question_errors(q))
        self.assertTrue(any(e.code == ErrorCode.WRONG_CORRECT_COUNT for e in errors))

    def test_rejects_mcq_with_two_correct(self):
        q = {
            "type": "mcq",
            "stem": _doc(),
            "options": [{"id": "o_a", "content": _doc()}, {"id": "o_b", "content": _doc()}],
            "correct_option_ids": ["o_a", "o_b"],
        }
        errors = list(iter_question_errors(q))
        self.assertTrue(any(e.code == ErrorCode.WRONG_CORRECT_COUNT for e in errors))

    def test_rejects_msq_with_zero_correct(self):
        q = {
            "type": "msq",
            "stem": _doc(),
            "options": [{"id": "o_a", "content": _doc()}],
            "correct_option_ids": [],
        }
        errors = list(iter_question_errors(q))
        self.assertTrue(any(e.code == ErrorCode.WRONG_CORRECT_COUNT for e in errors))

    def test_rejects_numerical_with_options(self):
        q = {
            "type": "numerical",
            "stem": _doc(),
            "options": [{"id": "o_a", "content": _doc()}],
            "numerical": {"value": 1},
        }
        errors = list(iter_question_errors(q))
        self.assertTrue(any(e.code == ErrorCode.INVALID_NUMERICAL_SHAPE for e in errors))

    def test_rejects_numerical_missing_numerical_object(self):
        q = {"type": "numerical", "stem": _doc()}
        errors = list(iter_question_errors(q))
        self.assertTrue(any(e.code == ErrorCode.INVALID_NUMERICAL_SHAPE for e in errors))

    def test_rejects_distractor_explanation_on_correct_option(self):
        q = {
            "type": "mcq",
            "stem": _doc(),
            "options": [{"id": "o_a", "content": _doc()}, {"id": "o_b", "content": _doc()}],
            "correct_option_ids": ["o_a"],
            "distractor_explanations": {"o_a": _doc("should not be here")},
        }
        errors = list(iter_question_errors(q))
        self.assertTrue(any(e.code == ErrorCode.CORRECT_OPTION_HAS_DISTRACTOR for e in errors))

    def test_rejects_unknown_question_type(self):
        q = {"type": "essay", "stem": _doc()}
        errors = list(iter_question_errors(q))
        self.assertEqual(errors[0].code, ErrorCode.UNKNOWN_QUESTION_TYPE)
