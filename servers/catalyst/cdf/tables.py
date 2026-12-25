"""Grid-occupancy checks for table blocks.

These are the rules schema.json cannot express (see the package README /
ticket spec): span bounds, overlaps, gaps, and the header/body boundary.
Callers are expected to have already confirmed that `rows`, `cols`,
`header_rows`, `header_cols` and each cell's `r`/`c`/`rowspan`/`colspan`
are ints (structural validation happens before this runs).
"""

from .errors import CDFValidationError, ErrorCode


def _err(path, code, message):
    return CDFValidationError(path=path, code=code, message=message)


def check_table_grid(rows, cols, header_rows, header_cols, cells, table_path):
    """Yield every semantic table error for one table block.

    `table_path` is the path of the table block itself, e.g. "blocks[2]".
    """
    if not (0 <= header_rows <= rows):
        yield _err(
            f"{table_path}.header_rows",
            ErrorCode.TABLE_HEADER_BOUNDARY,
            f"header_rows must be between 0 and {rows}, got {header_rows}",
        )
    if not (0 <= header_cols <= cols):
        yield _err(
            f"{table_path}.header_cols",
            ErrorCode.TABLE_HEADER_BOUNDARY,
            f"header_cols must be between 0 and {cols}, got {header_cols}",
        )

    grid = {}
    any_out_of_bounds = False

    for i, cell in enumerate(cells):
        cell_path = f"{table_path}.cells[{i}]"
        r, c = cell["r"], cell["c"]
        rowspan = cell.get("rowspan", 1)
        colspan = cell.get("colspan", 1)

        out_of_bounds = (
            rowspan < 1
            or colspan < 1
            or r < 0
            or c < 0
            or r >= rows
            or c >= cols
            or r + rowspan > rows
            or c + colspan > cols
        )
        if out_of_bounds:
            yield _err(
                cell_path,
                ErrorCode.TABLE_SPAN_OUT_OF_BOUNDS,
                f"cell at (r={r}, c={c}) with span (rowspan={rowspan}, colspan={colspan}) "
                f"does not fit inside the {rows}x{cols} grid",
            )
            any_out_of_bounds = True
            continue

        if r < header_rows and r + rowspan > header_rows:
            yield _err(
                cell_path,
                ErrorCode.TABLE_HEADER_BOUNDARY,
                f"cell at (r={r}, c={c}) spans across the header/body row boundary at row {header_rows}",
            )
        if c < header_cols and c + colspan > header_cols:
            yield _err(
                cell_path,
                ErrorCode.TABLE_HEADER_BOUNDARY,
                f"cell at (r={r}, c={c}) spans across the header/body column boundary at column {header_cols}",
            )

        for rr in range(r, r + rowspan):
            for cc in range(c, c + colspan):
                if (rr, cc) in grid:
                    other_path = f"{table_path}.cells[{grid[(rr, cc)]}]"
                    yield _err(
                        cell_path,
                        ErrorCode.TABLE_OVERLAP,
                        f"cell at (r={rr}, c={cc}) overlaps {other_path}",
                    )
                grid[(rr, cc)] = i

    if any_out_of_bounds:
        # The grid is unreliable once a cell doesn't fit; skip the gap
        # check rather than report spurious gaps.
        return

    for r in range(rows):
        for c in range(cols):
            if (r, c) not in grid:
                yield _err(
                    f"{table_path}.grid[{r}][{c}]",
                    ErrorCode.TABLE_GAP,
                    f"no cell covers row {r}, column {c}",
                )
