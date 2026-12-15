from unittest.mock import patch

from frappe.tests import UnitTestCase

from upande_packhouse import stock_movement as sm


class TestShelvedAtAnotherFarmMovesItsStock(UnitTestCase):
	"""A bucket shelved at another farm than the one holding its stems: its stems move to that farm."""

	def _follow(self, held, farm, grade_b_wh=None):
		result = {"warehouse": held, "posted": [], "skipped": [], "moved": False, "at_arrival": False}
		farms = {
			"Kapkolia Receiving Cold Store - KR": "Kapkolia",
			"Kapkolia Grade B - KR": "Kapkolia",
			"Chepsito Receiving Cold Store - KR": "Chepsito",
		}
		with (
			patch.object(sm, "_warehouse_farms", side_effect=lambda ws: {w: farms.get(w) for w in ws}),
			patch.object(sm, "farm_cold_store", return_value="Chepsito Receiving Cold Store - KR"),
			patch.object(sm, "_farm_grade_b", return_value=grade_b_wh),
			patch.object(sm, "post_single_hop", return_value={"entry": "SE-1", "qty": 100}) as hop,
			patch.object(sm.frappe.db, "sql") as sql,
			patch.object(sm, "_ledger_balance", return_value=0),
		):
			out = sm._follow_to_shelf_farm(result, "B1", "Aqua", 100, "Roses", farm, "60cm")
		return out, hop, sql

	def test_stock_follows_to_the_shelf_farm(self):
		out, hop, _ = self._follow("Kapkolia Receiving Cold Store - KR", "Chepsito")
		self.assertEqual(out["warehouse"], "Chepsito Receiving Cold Store - KR")
		self.assertEqual(hop.call_args.kwargs["source"], "Kapkolia Receiving Cold Store - KR")
		self.assertEqual(out["posted"][0]["entry"], "SE-1")

	def test_shelved_at_its_own_farm_nothing_moves(self):
		out, hop, _ = self._follow("Kapkolia Receiving Cold Store - KR", "Kapkolia")
		hop.assert_not_called()
		self.assertEqual(out["warehouse"], "Kapkolia Receiving Cold Store - KR")

	def test_grade_b_stems_stay_grade_b_and_their_record_follows(self):
		out, hop, sql = self._follow("Kapkolia Grade B - KR", "Chepsito", grade_b_wh="Chepsito Grade B - KR")
		self.assertEqual(hop.call_args.kwargs["target"], "Chepsito Grade B - KR")
		self.assertIn("Discard Request Bucket", sql.call_args[0][0])
		self.assertEqual(out["warehouse"], "Chepsito Grade B - KR")
