"""A cut stage inside the order's range fits; a line ends on whole bunches counting what it already holds; a
bucket on another sales farm than the line's team travels."""

from unittest.mock import patch

from frappe.tests import UnitTestCase

from upande_packhouse.upande_packhouse.page.sales_allocation_v2 import day_allocation as da
from upande_packhouse.upande_packhouse.page.sales_allocation_v2 import sales_allocation_v2 as sa


class UnitTestCutStageRange(UnitTestCase):
	def test_inside_the_range_fits(self):
		self.assertTrue(sa._cut_stage_fits("2-2.5", "2.0-3.0"))
		self.assertTrue(sa._cut_stage_fits("2.5", "2.0-3.0"))
		self.assertTrue(sa._cut_stage_fits("2.0-3.0", "2-3"))

	def test_outside_the_range_does_not(self):
		self.assertFalse(sa._cut_stage_fits("1.5-2.0", "2.0-3.0"))
		self.assertFalse(sa._cut_stage_fits("2.0-3.0", "2-2.5"))
		self.assertFalse(sa._cut_stage_fits("", "2.0-3.0"))

	def test_words_compare_as_text(self):
		self.assertTrue(sa._cut_stage_fits("Tight", "tight"))
		self.assertFalse(sa._cut_stage_fits("Open", "Tight"))


class UnitTestBunchesCountHeld(UnitTestCase):
	def _rows(self, *qtys):
		return [
			{"sales_order_item": "A", "qty": q, "conversion_factor": 10, "bucket_id": f"B{i}"}
			for i, q in enumerate(qtys)
		]

	def test_stems_completing_a_placed_part_bunch_stay(self):
		kept, off = da._trim_to_bunches(self._rows(4), {}, held={"A": 196})
		self.assertEqual([r["qty"] for r in kept], [4])
		self.assertEqual(off, [])

	def test_without_held_the_part_bunch_comes_off(self):
		kept, _off = da._trim_to_bunches(self._rows(4), {})
		self.assertEqual(kept, [])

	def test_never_takes_off_more_than_the_rows(self):
		kept, off = da._trim_to_bunches(self._rows(3), {}, held={"A": 5})
		self.assertEqual(kept, [])
		self.assertEqual(sum(c for _r, c in off), 3)


class UnitTestMoves(UnitTestCase):
	def test_remote_farm_moves(self):
		self.assertTrue(da._moves({}, {"is_sales_shelf": 0}))

	def test_other_sales_farm_than_the_team_moves(self):
		with patch(
			"upande_packhouse.api.v2.allocation_teams.team_sales_farms", return_value={"Kap B": "Kapkolia"}
		):
			self.assertTrue(
				da._moves({"planning_team": "Kap B"}, {"is_sales_shelf": 1, "shelf_farm": "Chepsito"})
			)
			self.assertFalse(
				da._moves({"planning_team": "Kap B"}, {"is_sales_shelf": 1, "shelf_farm": "Kapkolia"})
			)

	def test_no_team_keeps_the_sales_shelf_local(self):
		self.assertFalse(da._moves({}, {"is_sales_shelf": 1, "shelf_farm": "Chepsito"}))


class UnitTestVarietyDiscardAge(UnitTestCase):
	def _rows(self):
		return [
			{"bucket_id": "T9", "item_code": "Tessa", "age_days": 9},
			{"bucket_id": "O9", "item_code": "Other", "age_days": 9},
			{"bucket_id": "O5", "item_code": "Other", "age_days": 5},
		]

	def test_a_varietys_own_age_keeps_older_buckets(self):
		real, asked = sa.frappe.db.sql, []

		def sql(query, *args, **kwargs):
			if "hours_since_shelved" in str(query):
				asked.append(args[0])
				return self._rows()
			return real(query, *args, **kwargs)

		with (
			patch.object(sa, "variety_discard_ages", return_value={"Tessa": 10.0, "Other": 6.0}),
			patch.object(sa.frappe.db, "sql", side_effect=sql),
			patch.object(sa, "_take_off_gone_stems"),
			patch.object(sa, "_hold_orphan_picks"),
		):
			rows = sa._query_shelf_buckets(["Tessa", "Other"], ["Karen"], 6)
		self.assertEqual([r["bucket_id"] for r in rows], ["T9", "O5"])
		self.assertEqual(asked[0][-1], 10.0)
