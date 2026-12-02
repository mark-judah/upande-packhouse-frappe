"""The Downgrade step of Allocate all gives longer stems only to mixed boxes they complete.

The window's step shared the longer stems over every short line, longest length first: B - JRD 06207 got
Leila and Sancerre downgraded while Classic sensation's and Dinara's went to other orders, so its box never
closed and the stems sat on it. Auto-allocate order (one order) gave the box all it needed and closed it.
"""

from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from upande_packhouse.upande_packhouse.page.sales_allocation_v2 import day_allocation as da


def _line(so, soi, variety, group, per_box, batches):
	return {
		"sales_order": so,
		"sales_order_item": soi,
		"item_code": variety,
		"required_length": "62cm",
		"custom_number_of_boxes": 1,
		"custom_mixed_box": 1 if group else 0,
		"custom_mix_group": group,
		"custom_mixed_bunch": 0,
		"custom_packrate_mixed_box": per_box if group else 0,
		"custom_packrate": 0 if group else per_box,
		"pending_stock_qty": per_box,
		"original_stock_qty": per_box,
		"total_allocated_qty": 0,
		"conversion_factor": 10,
		"batches": batches,
	}


def _b(bucket, length, qty):
	return {
		"bucket_id": bucket,
		"stem_length": length,
		"available_qty": qty,
		"length_status": "exact" if length == "62cm" else "downgrade",
		"is_sales_shelf": 1,
	}


def _order(name):
	return frappe._dict(name=name, customer="C", custom_order_name=name)


class UnitTestDowngradeBoxesClose(UnitTestCase):
	def setUp(self):
		p = patch.object(da, "_own_pending_by_bucket", return_value={})
		p.start()
		self.addCleanup(p.stop)

	def test_a_box_the_downgrade_closes_keeps_it(self):
		lines = {
			"SO1": (
				_order("SO1"),
				[
					_line("SO1", "A", "Leila", "1", 50, [_b("E1", "62cm", 50)]),
					_line("SO1", "B", "Dinara", "1", 50, [_b("L1", "72cm", 50)]),
				],
			)
		}
		got = {o["sales_order_item"]: o["stems"] for o in da._downgrade_options(lines, {}, {})}
		self.assertEqual(got, {"B": 50})

	def test_a_box_that_cannot_close_gives_its_longer_stems_to_the_next_order(self):
		lines = {
			"SO1": (
				_order("SO1"),
				[
					# Leila has a longer bucket, Bombastic nothing: the box never closes
					_line("SO1", "A", "Leila", "1", 50, [_b("L1", "72cm", 50)]),
					_line("SO1", "B", "Bombastic", "1", 50, []),
				],
			),
			"SO2": (
				_order("SO2"),
				[_line("SO2", "C", "Leila", "", 50, [_b("L1", "72cm", 50)])],
			),
		}
		got = {o["sales_order_item"]: o["stems"] for o in da._downgrade_options(lines, {}, {})}
		self.assertEqual(got, {"C": 50})

	def test_straight_lines_are_offered_as_before(self):
		lines = {"SO1": (_order("SO1"), [_line("SO1", "A", "Leila", "", 50, [_b("L1", "72cm", 30)])])}
		got = {o["sales_order_item"]: o["stems"] for o in da._downgrade_options(lines, {}, {})}
		self.assertEqual(got, {"A": 30})
