"""The CDF validator.

Validation dispatches on each block's `t` field rather than running one
whole-document `oneOf` schema: jsonschema's `oneOf` only ever says "not
valid under any of the given schemas," which can't report something as
specific as "unknown block type" or name the exact missing field. So the
structural checks below are hand-written, one small function per block
type, and every error they raise carries a precise ErrorCode and path.

`schema.json` is still built and compiled once at import (see
`_SCHEMA_VALIDATOR` below) because it remains the published contract the
Android and Angular renderers read, and a test checks that it agrees with
this module on every fixture. It is not used on the validate()/iter_errors()
hot path.
"""

import json
import re
from pathlib import Path

from jsonschema import Draft202012Validator

from .errors import CDFValidationError, ErrorCode
from .limits import MAX_BLOCKS, MAX_DEPTH
from .tables import check_table_grid

_SCHEMA_PATH = Path(__file__).parent / "schema.json"
with open(_SCHEMA_PATH) as _f:
    SCHEMA = json.load(_f)

# Compiled once at import, not per call, to meet the performance budget.
_SCHEMA_VALIDATOR = Draft202012Validator(SCHEMA)

_ASSET_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_LATEX_UNESCAPED_DOLLAR_RE = re.compile(r"(?<!\\)\$")


def _err(path, code, message):
    return CDFValidationError(path=path, code=code, message=message)


def _type_ok(value, typ):
    if typ is int:
        return isinstance(value, int) and not isinstance(value, bool)
    if typ is bool:
        return isinstance(value, bool)
    return isinstance(value, typ)


def _check_fields(obj, path, required, optional, allow_t=True):
    """Generic MISSING_FIELD / UNEXPECTED_FIELD / WRONG_TYPE checks for one
    object's own (non-recursive) fields."""
    if not isinstance(obj, dict):
        return [_err(path, ErrorCode.WRONG_TYPE, "expected an object")]

    errs = []
    allowed = set(required) | set(optional)
    if allow_t:
        allowed.add("t")

    for name in obj:
        if name not in allowed:
            errs.append(_err(f"{path}.{name}", ErrorCode.UNEXPECTED_FIELD, f"unexpected field: {name!r}"))

    for name, typ in required.items():
        if name not in obj:
            errs.append(_err(f"{path}.{name}", ErrorCode.MISSING_FIELD, f"missing required field: {name!r}"))
        elif not _type_ok(obj[name], typ):
            errs.append(_err(f"{path}.{name}", ErrorCode.WRONG_TYPE, f"field {name!r} must be a {typ.__name__}"))

    for name, typ in optional.items():
        if name in obj and not _type_ok(obj[name], typ):
            errs.append(_err(f"{path}.{name}", ErrorCode.WRONG_TYPE, f"field {name!r} must be a {typ.__name__}"))

    return errs


class _State:
    __slots__ = ("count",)

    def __init__(self):
        self.count = 0


def _iter_block_errors(block, path, depth, state, in_table_cell):
    state.count += 1
    if state.count > MAX_BLOCKS:
        yield _err(path, ErrorCode.MAX_BLOCKS, f"document exceeds {MAX_BLOCKS} blocks")
        return
    if depth > MAX_DEPTH:
        yield _err(path, ErrorCode.MAX_DEPTH, f"nesting exceeds {MAX_DEPTH} levels")
        return
    if not isinstance(block, dict):
        yield _err(path, ErrorCode.WRONG_TYPE, "block must be an object")
        return

    t = block.get("t")
    if not isinstance(t, str) or t not in _BLOCK_HANDLERS:
        yield _err(path, ErrorCode.UNKNOWN_BLOCK_TYPE, f"unknown block type: {t!r}")
        return

    if in_table_cell and t == "table":
        yield _err(path, ErrorCode.NESTED_TABLE, "a table block cannot appear inside a table cell")
        return

    yield from _BLOCK_HANDLERS[t](block, path, depth, state, in_table_cell)


def _handle_text(block, path, depth, state, in_table_cell):
    errs = _check_fields(block, path, required={"value": str}, optional={})
    if errs:
        yield from errs
        return
    value = block["value"]
    if value.strip() == "":
        yield _err(f"{path}.value", ErrorCode.EMPTY_VALUE, "value must not be empty")


def _handle_latex(block, path, depth, state, in_table_cell):
    errs = _check_fields(block, path, required={"value": str}, optional={})
    if errs:
        yield from errs
        return
    value = block["value"]
    if value.strip() == "":
        yield _err(f"{path}.value", ErrorCode.EMPTY_VALUE, "value must not be empty")
        return
    if _LATEX_UNESCAPED_DOLLAR_RE.search(value) or value.startswith("\\(") or value.startswith("\\["):
        yield _err(f"{path}.value", ErrorCode.LATEX_DELIMITER, "latex value contains a forbidden delimiter")


def _handle_image(block, path, depth, state, in_table_cell):
    errs = _check_fields(block, path, required={"asset": str, "alt": str, "fallback": str}, optional={})
    if errs:
        yield from errs
        return
    asset, alt, fallback = block["asset"], block["alt"], block["fallback"]
    if not _ASSET_ID_RE.match(asset):
        yield _err(f"{path}.asset", ErrorCode.BAD_ASSET_ID, f"malformed asset id: {asset!r}")
    if alt.strip() == "":
        yield _err(f"{path}.alt", ErrorCode.EMPTY_VALUE, "alt must not be empty")
    if fallback.strip() == "":
        yield _err(f"{path}.fallback", ErrorCode.EMPTY_VALUE, "fallback must not be empty")


def _handle_code(block, path, depth, state, in_table_cell):
    errs = _check_fields(block, path, required={"value": str}, optional={"language": str})
    yield from errs


def _handle_list_like(block, path, depth, state, in_table_cell, optional):
    errs = _check_fields(block, path, required={"items": list}, optional=optional)
    if errs:
        yield from errs
        return
    for i, item in enumerate(block["items"]):
        item_path = f"{path}.items[{i}]"
        if not isinstance(item, list):
            yield _err(item_path, ErrorCode.WRONG_TYPE, "item body must be a list of blocks")
            continue
        for j, child in enumerate(item):
            yield from _iter_block_errors(child, f"{item_path}[{j}]", depth + 1, state, in_table_cell)


def _handle_list(block, path, depth, state, in_table_cell):
    yield from _handle_list_like(block, path, depth, state, in_table_cell, optional={"ordered": bool})


def _handle_sequence(block, path, depth, state, in_table_cell):
    yield from _handle_list_like(block, path, depth, state, in_table_cell, optional={})


def _handle_statements(block, path, depth, state, in_table_cell):
    errs = _check_fields(block, path, required={"items": list}, optional={})
    if errs:
        yield from errs
        return
    for i, stmt in enumerate(block["items"]):
        stmt_path = f"{path}.items[{i}]"
        stmt_errs = _check_fields(stmt, stmt_path, required={"label": str, "body": list}, optional={}, allow_t=False)
        if stmt_errs:
            yield from stmt_errs
            continue
        label = stmt["label"]
        if label.strip() == "":
            yield _err(f"{stmt_path}.label", ErrorCode.EMPTY_VALUE, "label must not be empty")
        for j, child in enumerate(stmt["body"]):
            yield from _iter_block_errors(child, f"{stmt_path}.body[{j}]", depth + 1, state, in_table_cell)


def _handle_table(block, path, depth, state, in_table_cell):
    errs = _check_fields(
        block,
        path,
        required={"rows": int, "cols": int, "cells": list},
        optional={"header_rows": int, "header_cols": int, "caption": str},
    )
    if errs:
        yield from errs
        return

    rows, cols = block["rows"], block["cols"]
    header_rows = block.get("header_rows", 0)
    header_cols = block.get("header_cols", 0)
    cells = block["cells"]

    cell_errors = []
    valid_cells = []
    for i, cell in enumerate(cells):
        cell_path = f"{path}.cells[{i}]"
        c_errs = _check_fields(
            cell, cell_path, required={"r": int, "c": int, "body": list},
            optional={"rowspan": int, "colspan": int}, allow_t=False,
        )
        if c_errs:
            cell_errors.extend(c_errs)
        else:
            valid_cells.append((i, cell, cell_path))

    if cell_errors:
        yield from cell_errors
        return

    yield from check_table_grid(rows, cols, header_rows, header_cols, cells, path)

    for i, cell, cell_path in valid_cells:
        for j, child in enumerate(cell["body"]):
            yield from _iter_block_errors(child, f"{cell_path}.body[{j}]", depth + 1, state, True)


_BLOCK_HANDLERS = {
    "text": _handle_text,
    "latex": _handle_latex,
    "image": _handle_image,
    "code": _handle_code,
    "list": _handle_list,
    "sequence": _handle_sequence,
    "statements": _handle_statements,
    "table": _handle_table,
}


def iter_errors(doc):
    """Yield every CDFValidationError in `doc`. Ingestion use: report a
    whole bad document at once."""
    if not isinstance(doc, dict):
        yield _err("$", ErrorCode.WRONG_TYPE, "document must be an object")
        return

    v = doc.get("v")
    if v != 1:
        yield _err("v", ErrorCode.UNSUPPORTED_VERSION, f"unsupported version: {v!r}")
        return

    blocks = doc.get("blocks")
    if not isinstance(blocks, list):
        yield _err("blocks", ErrorCode.WRONG_TYPE, "blocks must be a list")
        return

    state = _State()
    for i, block in enumerate(blocks):
        yield from _iter_block_errors(block, f"blocks[{i}]", 1, state, False)


def validate(doc):
    """Raise the FIRST CDFValidationError in `doc`, if any. Hot-path use
    (serializer)."""
    for err in iter_errors(doc):
        raise err
