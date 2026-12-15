# Copyright (c) 2026, Upande and contributors
# For license information, please see license.txt
"""Releasing a straight line: ready stems go in whole boxes now, the rest waits with the remote stems -- and
a bucket is never cut between the two pick lists (_split_ready)."""

import unittest
from unittest.mock import patch

import frappe

from upande_packhouse.upande_packhouse.page.sales_allocation_v2 import sales_allocation_v2 as sa


def _line(boxes=3):
	return frappe._dict(name="soi-1", custom_number_of_boxes=boxes)


def _split(allocs, per_box=200, boxes=3, placed=0):
	with (
		patch.object(sa, "_line_capacity", return_value=per_box * boxes),
		patch.object(sa.frappe.db, "sql", return_value=[[placed]]),
	):
		return sa._split_ready(_line(boxes), allocs)


def _a(bucket, qty, ready=1):
	return {"bucket_id": bucket, "qty": qty, "_is_sales_shelf": ready}


class TestSplitReadyKeepsBucketsWhole(unittest.TestCase):
	def test_the_bucket_the_whole_boxes_draw_on_goes_with_them_whole(self):
		# 1 box of 200 from ready stems 170 + 200: the second bucket completes it and goes whole
		ready, waiting = _split([_a("A", 170), _a("B", 200), _a("R", 100, ready=0)])
		self.assertEqual([(a["bucket_id"], a["qty"]) for a in ready], [("A", 170), ("B", 200)])
		self.assertEqual([(a["bucket_id"], a["qty"]) for a in waiting], [("R", 100)])

	def test_a_bucket_past_the_whole_boxes_waits_whole(self):
		ready, waiting = _split([_a("A", 200), _a("B", 150), _a("R", 100, ready=0)])
		self.assertEqual([a["bucket_id"] for a in ready], ["A"])
		self.assertEqual([(a["bucket_id"], a["qty"]) for a in waiting], [("B", 150), ("R", 100)])

	def test_no_bucket_is_ever_split(self):
		allocs = [_a("A", 130), _a("B", 130), _a("C", 130), _a("R", 50, ready=0)]
		ready, waiting = _split(allocs)
		self.assertEqual(
			sorted((a["bucket_id"], a["qty"]) for a in ready + waiting),
			sorted((a["bucket_id"], a["qty"]) for a in allocs),
		)

	def test_nothing_waiting_keeps_every_ready_bucket(self):
		allocs = [_a("A", 170), _a("B", 30)]
		self.assertEqual(_split(allocs), (allocs, []))
