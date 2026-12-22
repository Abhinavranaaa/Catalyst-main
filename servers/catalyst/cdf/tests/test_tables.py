import unittest

from cdf.errors import ErrorCode
from cdf.tables import check_table_grid


class TableGridTest(unittest.TestCase):
    def test_full_coverage_has_no_errors(self):
        cells = [
            {"r": 0, "c": 0, "body": []},
            {"r": 0, "c": 1, "body": []},
            {"r": 1, "c": 0, "body": []},
            {"r": 1, "c": 1, "body": []},
        ]
        errors = list(check_table_grid(2, 2, 0, 0, cells, "blocks[0]"))
        self.assertEqual(errors, [])

    def test_gap_is_reported_with_coordinates(self):
        cells = [
            {"r": 0, "c": 0, "body": []},
            {"r": 1, "c": 0, "body": []},
            {"r": 1, "c": 1, "body": []},
        ]
        errors = list(check_table_grid(2, 2, 0, 0, cells, "blocks[0]"))
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0].code, ErrorCode.TABLE_GAP)
        self.assertEqual(errors[0].path, "blocks[0].grid[0][1]")

    def test_overlap_names_both_cells(self):
        cells = [
            {"r": 0, "c": 0, "body": []},
            {"r": 0, "c": 0, "body": []},
        ]
        errors = list(check_table_grid(1, 1, 0, 0, cells, "blocks[0]"))
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0].code, ErrorCode.TABLE_OVERLAP)
        self.assertEqual(errors[0].path, "blocks[0].cells[1]")
        self.assertIn("blocks[0].cells[0]", errors[0].message)

    def test_rowspan_crossing_grid_bound_is_out_of_bounds(self):
        cells = [{"r": 0, "c": 0, "rowspan": 5, "body": []}]
        errors = list(check_table_grid(1, 1, 0, 0, cells, "blocks[0]"))
        self.assertEqual(errors[0].code, ErrorCode.TABLE_SPAN_OUT_OF_BOUNDS)

    def test_rowspan_or_colspan_below_one_is_out_of_bounds(self):
        cells = [{"r": 0, "c": 0, "rowspan": 0, "body": []}]
        errors = list(check_table_grid(1, 1, 0, 0, cells, "blocks[0]"))
        self.assertEqual(errors[0].code, ErrorCode.TABLE_SPAN_OUT_OF_BOUNDS)

    def test_negative_coordinate_is_out_of_bounds(self):
        cells = [{"r": -1, "c": 0, "body": []}]
        errors = list(check_table_grid(1, 1, 0, 0, cells, "blocks[0]"))
        self.assertEqual(errors[0].code, ErrorCode.TABLE_SPAN_OUT_OF_BOUNDS)

    def test_header_row_boundary_violation(self):
        cells = [{"r": 0, "c": 0, "rowspan": 2, "body": []}]
        errors = list(check_table_grid(2, 1, 1, 0, cells, "blocks[0]"))
        self.assertEqual(errors[0].code, ErrorCode.TABLE_HEADER_BOUNDARY)
        self.assertEqual(errors[0].path, "blocks[0].cells[0]")

    def test_header_col_boundary_violation(self):
        cells = [{"r": 0, "c": 0, "colspan": 2, "body": []}]
        errors = list(check_table_grid(1, 2, 0, 1, cells, "blocks[0]"))
        self.assertEqual(errors[0].code, ErrorCode.TABLE_HEADER_BOUNDARY)

    def test_header_rows_out_of_bounds(self):
        errors = list(check_table_grid(2, 1, 5, 0, [], "blocks[0]"))
        self.assertTrue(any(e.code == ErrorCode.TABLE_HEADER_BOUNDARY for e in errors))

    def test_hierarchical_header_with_rowspan_and_colspan_is_valid(self):
        # One cell spans all 3 columns; the first column merges two
        # header rows via rowspan. Mirrors fixtures/valid/hierarchical_header_table.json.
        cells = [
            {"r": 0, "c": 0, "colspan": 3, "body": []},
            {"r": 1, "c": 0, "rowspan": 2, "body": []},
            {"r": 1, "c": 1, "body": []},
            {"r": 1, "c": 2, "body": []},
            {"r": 2, "c": 1, "body": []},
            {"r": 2, "c": 2, "body": []},
            {"r": 3, "c": 0, "body": []},
            {"r": 3, "c": 1, "body": []},
            {"r": 3, "c": 2, "body": []},
        ]
        errors = list(check_table_grid(4, 3, 3, 0, cells, "blocks[0]"))
        self.assertEqual(errors, [])

    def test_removing_one_cell_from_that_table_produces_a_single_gap(self):
        cells = [
            {"r": 0, "c": 0, "colspan": 3, "body": []},
            {"r": 1, "c": 0, "rowspan": 2, "body": []},
            {"r": 1, "c": 1, "body": []},
            {"r": 1, "c": 2, "body": []},
            {"r": 2, "c": 1, "body": []},
            {"r": 2, "c": 2, "body": []},
            {"r": 3, "c": 0, "body": []},
            {"r": 3, "c": 1, "body": []},
            # (3, 2) deliberately missing
        ]
        errors = list(check_table_grid(4, 3, 3, 0, cells, "blocks[0]"))
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0].code, ErrorCode.TABLE_GAP)
        self.assertEqual(errors[0].path, "blocks[0].grid[3][2]")
