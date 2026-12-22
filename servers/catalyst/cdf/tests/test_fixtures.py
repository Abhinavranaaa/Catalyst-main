import unittest

from cdf import CDFValidationError, iter_errors, validate
from cdf.errors import ErrorCode
from cdf.validate import _SCHEMA_VALIDATOR

from ._fixtures import load_invalid_fixtures, load_valid_fixtures

_STRUCTURAL_CODES = {
    ErrorCode.UNSUPPORTED_VERSION,
    ErrorCode.UNKNOWN_BLOCK_TYPE,
    ErrorCode.MISSING_FIELD,
    ErrorCode.UNEXPECTED_FIELD,
    ErrorCode.WRONG_TYPE,
}

_DOCUMENT_CODES = {
    ErrorCode.UNSUPPORTED_VERSION.value,
    ErrorCode.UNKNOWN_BLOCK_TYPE.value,
    ErrorCode.MISSING_FIELD.value,
    ErrorCode.UNEXPECTED_FIELD.value,
    ErrorCode.WRONG_TYPE.value,
    ErrorCode.EMPTY_VALUE.value,
    ErrorCode.BAD_ASSET_ID.value,
    ErrorCode.LATEX_DELIMITER.value,
    ErrorCode.TABLE_GAP.value,
    ErrorCode.TABLE_OVERLAP.value,
    ErrorCode.TABLE_SPAN_OUT_OF_BOUNDS.value,
    ErrorCode.TABLE_HEADER_BOUNDARY.value,
    ErrorCode.NESTED_TABLE.value,
    ErrorCode.MAX_DEPTH.value,
    ErrorCode.MAX_BLOCKS.value,
}

_EXPECTED_BLOCK_TYPES = {"text", "latex", "image", "code", "list", "sequence", "statements", "table"}


class ValidFixturesTest(unittest.TestCase):
    def test_every_valid_fixture_passes_the_validator(self):
        for name, doc in load_valid_fixtures():
            with self.subTest(fixture=name):
                errors = list(iter_errors(doc))
                self.assertEqual(errors, [], f"{name} should be valid, got {errors}")

    def test_every_valid_fixture_satisfies_the_schema(self):
        for name, doc in load_valid_fixtures():
            with self.subTest(fixture=name):
                schema_errors = list(_SCHEMA_VALIDATOR.iter_errors(doc))
                self.assertEqual(schema_errors, [], f"{name} should satisfy schema.json")

    def test_every_block_type_has_a_valid_fixture(self):
        seen_types = set()
        for _, doc in load_valid_fixtures():
            for block in doc.get("blocks", []):
                seen_types.add(block.get("t"))
        self.assertTrue(_EXPECTED_BLOCK_TYPES.issubset(seen_types), seen_types)


class InvalidFixturesTest(unittest.TestCase):
    def test_every_invalid_fixture_fails_with_its_expected_code_and_path(self):
        for name, doc, expect in load_invalid_fixtures():
            with self.subTest(fixture=name):
                with self.assertRaises(CDFValidationError) as ctx:
                    validate(doc)
                err = ctx.exception
                self.assertEqual(err.code.value, expect["code"], name)
                self.assertEqual(err.path, expect["path"], name)

    def test_every_document_error_code_has_an_invalid_fixture(self):
        codes_covered = {expect["code"] for _, _, expect in load_invalid_fixtures()}
        self.assertEqual(_DOCUMENT_CODES, codes_covered)

    def test_schema_and_validator_agree_on_what_the_schema_can_express(self):
        # schema.json can catch structural problems (missing/unexpected
        # fields, wrong types, unknown block type, bad version) but by
        # design cannot express table geometry, LaTeX delimiters, string
        # emptiness, or the nesting/block-count limits (see tables.py and
        # the "Rules the schema cannot express" section of the ticket).
        # So for structural-code fixtures, schema.json must also reject
        # the document; for everything else, schema.json must accept the
        # document's *shape* even though the validator correctly rejects
        # it for a reason schema.json cannot see.
        for name, doc, expect in load_invalid_fixtures():
            with self.subTest(fixture=name):
                schema_errors = list(_SCHEMA_VALIDATOR.iter_errors(doc))
                if expect["code"] in {c.value for c in _STRUCTURAL_CODES}:
                    self.assertTrue(schema_errors, f"{name}: schema.json should also reject this")
                else:
                    self.assertEqual(
                        schema_errors, [], f"{name}: schema.json cannot express this rule and should accept the shape"
                    )
