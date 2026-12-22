from enum import Enum


class ErrorCode(str, Enum):
    # Document-level codes. Every one of these has a fixture in
    # fixtures/invalid/ that fails with exactly that code and path.
    UNSUPPORTED_VERSION = "UNSUPPORTED_VERSION"
    UNKNOWN_BLOCK_TYPE = "UNKNOWN_BLOCK_TYPE"
    MISSING_FIELD = "MISSING_FIELD"
    UNEXPECTED_FIELD = "UNEXPECTED_FIELD"
    WRONG_TYPE = "WRONG_TYPE"
    EMPTY_VALUE = "EMPTY_VALUE"
    BAD_ASSET_ID = "BAD_ASSET_ID"
    LATEX_DELIMITER = "LATEX_DELIMITER"
    TABLE_GAP = "TABLE_GAP"
    TABLE_OVERLAP = "TABLE_OVERLAP"
    TABLE_SPAN_OUT_OF_BOUNDS = "TABLE_SPAN_OUT_OF_BOUNDS"
    TABLE_HEADER_BOUNDARY = "TABLE_HEADER_BOUNDARY"
    NESTED_TABLE = "NESTED_TABLE"
    MAX_DEPTH = "MAX_DEPTH"
    MAX_BLOCKS = "MAX_BLOCKS"

    # Question-level codes, raised only by question.validate_question().
    # No document fixture covers these: they describe the object that
    # holds CDF documents, not a CDF document itself.
    UNKNOWN_QUESTION_TYPE = "UNKNOWN_QUESTION_TYPE"
    INVALID_OPTION_ID = "INVALID_OPTION_ID"
    DUPLICATE_OPTION_ID = "DUPLICATE_OPTION_ID"
    UNKNOWN_CORRECT_OPTION = "UNKNOWN_CORRECT_OPTION"
    WRONG_CORRECT_COUNT = "WRONG_CORRECT_COUNT"
    INVALID_NUMERICAL_SHAPE = "INVALID_NUMERICAL_SHAPE"
    CORRECT_OPTION_HAS_DISTRACTOR = "CORRECT_OPTION_HAS_DISTRACTOR"


class CDFValidationError(Exception):
    def __init__(self, path: str, code: ErrorCode, message: str):
        self.path = path
        self.code = code
        self.message = message
        super().__init__(f"[{code.value}] {path}: {message}")

    def __repr__(self):
        return f"CDFValidationError(path={self.path!r}, code={self.code!r}, message={self.message!r})"

    def __eq__(self, other):
        if not isinstance(other, CDFValidationError):
            return NotImplemented
        return self.path == other.path and self.code == other.code

    def __hash__(self):
        return hash((self.path, self.code))
