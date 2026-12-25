import unittest

from cdf import CDFValidationError, iter_errors, validate
from cdf.errors import ErrorCode


class EnvelopeTest(unittest.TestCase):
    def test_wrong_version(self):
        with self.assertRaises(CDFValidationError) as ctx:
            validate({"v": 2, "blocks": []})
        self.assertEqual(ctx.exception.code, ErrorCode.UNSUPPORTED_VERSION)
        self.assertEqual(ctx.exception.path, "v")

    def test_blocks_not_a_list(self):
        with self.assertRaises(CDFValidationError) as ctx:
            validate({"v": 1, "blocks": "nope"})
        self.assertEqual(ctx.exception.code, ErrorCode.WRONG_TYPE)
        self.assertEqual(ctx.exception.path, "blocks")

    def test_doc_not_an_object(self):
        with self.assertRaises(CDFValidationError) as ctx:
            validate(["not", "a", "dict"])
        self.assertEqual(ctx.exception.code, ErrorCode.WRONG_TYPE)

    def test_empty_doc_is_valid(self):
        validate({"v": 1, "blocks": []})


class IterErrorsTest(unittest.TestCase):
    def test_returns_every_error_not_just_the_first(self):
        doc = {
            "v": 1,
            "blocks": [
                {"t": "text", "value": ""},
                {"t": "bogus"},
                {"t": "latex", "value": "$x$"},
            ],
        }
        errors = list(iter_errors(doc))
        codes = [e.code for e in errors]
        self.assertEqual(
            codes,
            [ErrorCode.EMPTY_VALUE, ErrorCode.UNKNOWN_BLOCK_TYPE, ErrorCode.LATEX_DELIMITER],
        )

    def test_unknown_block_type_stops_descent(self):
        doc = {"v": 1, "blocks": [{"t": "bogus", "items": [[{"t": "text", "value": ""}]]}]}
        errors = list(iter_errors(doc))
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0].code, ErrorCode.UNKNOWN_BLOCK_TYPE)

    def test_malformed_block_stops_descent_without_semantic_checks(self):
        # value is the wrong type, so we shouldn't also get an EMPTY_VALUE
        # or LATEX_DELIMITER error about the same field.
        doc = {"v": 1, "blocks": [{"t": "latex", "value": 5}]}
        errors = list(iter_errors(doc))
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0].code, ErrorCode.WRONG_TYPE)


class ValidateFirstErrorTest(unittest.TestCase):
    def test_raises_on_first_error_only(self):
        doc = {"v": 1, "blocks": [{"t": "bogus"}, {"t": "bogus2"}]}
        with self.assertRaises(CDFValidationError) as ctx:
            validate(doc)
        self.assertEqual(ctx.exception.path, "blocks[0]")

    def test_valid_doc_does_not_raise(self):
        doc = {"v": 1, "blocks": [{"t": "text", "value": "hi"}]}
        validate(doc)  # should not raise


class CurrencyLatexTest(unittest.TestCase):
    def test_escaped_dollar_passes(self):
        validate({"v": 1, "blocks": [{"t": "latex", "value": "\\$5"}]})

    def test_unescaped_dollar_fails(self):
        with self.assertRaises(CDFValidationError) as ctx:
            validate({"v": 1, "blocks": [{"t": "latex", "value": "$x$"}]})
        self.assertEqual(ctx.exception.code, ErrorCode.LATEX_DELIMITER)

    def test_leading_paren_delimiter_fails(self):
        with self.assertRaises(CDFValidationError) as ctx:
            validate({"v": 1, "blocks": [{"t": "latex", "value": "\\(x\\)"}]})
        self.assertEqual(ctx.exception.code, ErrorCode.LATEX_DELIMITER)

    def test_mixed_escaped_and_unescaped_dollar_fails(self):
        # \$5 is fine, but a second, unescaped $ in the same value is not.
        with self.assertRaises(CDFValidationError) as ctx:
            validate({"v": 1, "blocks": [{"t": "latex", "value": "\\$5 = $x$"}]})
        self.assertEqual(ctx.exception.code, ErrorCode.LATEX_DELIMITER)
