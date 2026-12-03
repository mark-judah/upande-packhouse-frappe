from unittest import TestCase

import frappe

from upande_packhouse.upande_packhouse.page.sales_allocation_v2.sales_allocation_v2 import _age_gap


def _row(bucket, farm, age, qty=200, length="52cm"):
	return frappe._dict(bucket_id=bucket, farm=farm, age=age, qty=qty, stem_length=length)


class TestAgeGap(TestCase):
	def test_lists_buckets_between_max_age_and_discard_age(self):
		rows = [
			_row("A4", "Kapkolia", 4),
			_row("A5", "Kapkolia", 5),
			_row("B5", "Simotwo", 5, qty=150),
			_row("A6", "Kapkolia", 6),
		]
		gap = _age_gap(rows, set(), {"Kapkolia": 4.0, "Simotwo": 4.0}, 6)
		self.assertEqual([b["bucket"] for b in gap["buckets"]], ["A5", "B5"])
		self.assertEqual(gap["stems"], 350)
		self.assertEqual({f["farm"] for f in gap["farms"]}, {"Kapkolia", "Simotwo"})

	def test_nothing_when_max_age_reaches_discard_age(self):
		gap = _age_gap([_row("A5", "Kapkolia", 5)], set(), {"Kapkolia": 6.0}, 6)
		self.assertEqual(gap["buckets"], [])
		self.assertEqual(gap["farms"], [])

	def test_skips_held_buckets_and_other_farms(self):
		rows = [_row("A5", "Kapkolia", 5), _row("C5", "Elsewhere", 5)]
		gap = _age_gap(rows, {"A5"}, {"Kapkolia": 4.0}, 6)
		self.assertEqual(gap["buckets"], [])


class TestHoldingOrders(TestCase):
	def test_rows_get_the_orders_holding_their_bucket_and_length(self):
		from unittest.mock import patch

		from upande_packhouse.upande_packhouse.page.sales_allocation_v2 import sales_allocation_v2 as sa

		held = [
			frappe._dict(
				bucket_id="B1",
				length="62cm",
				sales_order="SO-1",
				this_line=0,
				customer="C",
				delivery_date=None,
				stems=100,
			),
			frappe._dict(
				bucket_id="B1",
				length="72cm",
				sales_order="SO-2",
				this_line=1,
				customer="C",
				delivery_date=None,
				stems=50,
			),
		]
		rows = [{"bucket": "B1", "length": "62cm", "stems": 100}]
		with patch.object(sa.frappe.db, "sql", return_value=held):
			sa._add_holding_orders(rows, "LINE", "Summer Rose")
		self.assertEqual([o["sales_order"] for o in rows[0]["orders"]], ["SO-1"])
		self.assertEqual(rows[0]["orders"][0]["this_line"], 0)


class TestOnlyLocationFarms(TestCase):
	def test_explain_reads_only_the_location_farms(self):
		import inspect

		from upande_packhouse.upande_packhouse.page.sales_allocation_v2 import sales_allocation_v2 as sa

		src = inspect.getsource(sa.explain_available)
		self.assertIn("everything = [r for r in everything if r.farm in location_farms]", src)
		self.assertNotIn("not a farm of", src)
