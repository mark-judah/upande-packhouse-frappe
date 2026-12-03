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
