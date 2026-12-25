import unittest

from cdf import collect_asset_ids, collect_text, walk

from ._fixtures import load_valid_fixture


class WalkTest(unittest.TestCase):
    def test_visits_top_level_block(self):
        doc = load_valid_fixture("nested_3_levels.json")
        paths = [p for p, _ in walk(doc)]
        self.assertIn("blocks[0]", paths)

    def test_descends_into_table_cell_then_list_item_then_latex(self):
        doc = load_valid_fixture("nested_3_levels.json")
        results = dict(walk(doc))
        self.assertEqual(results["blocks[0]"]["t"], "table")
        self.assertEqual(results["blocks[0].cells[0].body[0]"]["t"], "list")
        self.assertEqual(results["blocks[0].cells[0].body[0].items[0][0]"]["t"], "latex")

    def test_visits_both_tables_in_the_di_fixture(self):
        doc = load_valid_fixture("di_two_tables.json")
        table_paths = [p for p, b in walk(doc) if b.get("t") == "table"]
        self.assertEqual(table_paths, ["blocks[1]", "blocks[2]"])

    def test_skips_malformed_blocks_instead_of_raising(self):
        doc = {"v": 1, "blocks": [{"t": "text", "value": "ok"}, "not a block", {"t": "unknown"}]}
        paths = [p for p, _ in walk(doc)]
        self.assertEqual(paths, ["blocks[0]", "blocks[2]"])


class CollectTextTest(unittest.TestCase):
    def test_collects_nested_latex(self):
        doc = load_valid_fixture("nested_3_levels.json")
        self.assertIn("a^2 + b^2 = c^2", collect_text(doc))

    def test_includes_table_cell_and_caption_text(self):
        doc = load_valid_fixture("di_two_tables.json")
        text = collect_text(doc)
        self.assertIn("Delhi", text)
        self.assertIn("Sales 2019 (in lakhs)", text)

    def test_includes_statement_labels_and_body_text(self):
        doc = load_valid_fixture("assertion_reason_jee_q1.json")
        text = collect_text(doc)
        self.assertIn("Assertion", text)
        self.assertIn("Diamond is harder than graphite.", text)
        self.assertIn("Reason", text)

    def test_excludes_alt_and_fallback(self):
        doc = load_valid_fixture("four_image_mcq_option_content.json")
        text = collect_text(doc)
        self.assertNotIn("White precipitate forms immediately", text)
        self.assertNotIn("Option A:", text)


class CollectAssetIdsTest(unittest.TestCase):
    def test_collects_every_image_asset_id(self):
        doc = load_valid_fixture("four_image_mcq_option_content.json")
        ids = collect_asset_ids(doc)
        self.assertEqual(
            ids,
            {"jee_q155_opt_a", "jee_q155_opt_b", "jee_q155_opt_c", "jee_q155_opt_d"},
        )

    def test_empty_for_a_document_with_no_images(self):
        doc = load_valid_fixture("di_two_tables.json")
        self.assertEqual(collect_asset_ids(doc), set())
