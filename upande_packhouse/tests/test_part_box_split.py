"""A straight line released short ends on a part box: its guide asks only for the stems on the pick list, and
the stems that complete that box later go on the same pick list, not a new one."""

from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from upande_packhouse import packing_guide
from upande_packhouse.upande_packhouse.page.sales_allocation_v2 import sales_allocation_v2 as sa


def _line(boxes=6, rate=840):
	return frappe._dict(
		name="L1",
		item_code="Athena",
		parent="SO-TEST",
		uom="Bunch (10)",
		stock_qty=boxes * rate,
		custom_mixed_box=0,
		custom_mixed_bunch=0,
		custom_number_of_boxes=boxes,
		custom_packrate=rate,
		custom_length="42cm",
	)


def _opl(rows):
	return frappe._dict(
		table_ytkc=[
			frappe._dict(sales_order_item="L1", custom_box_id=box, stock_qty=stems) for box, stems in rows
		],
		table_nade=[],
	)


class _Opl(frappe._dict):
	def set(self, key, value):
		self[key] = list(value)

	def append(self, key, value):
		self.setdefault(key, []).append(frappe._dict(value))


def _guide(rows, line=None):
	opl = _Opl(_opl(rows))
	line = line or _line()
	with (
		patch.object(packing_guide, "_line_packrate", return_value=line.custom_packrate),
		patch.object(packing_guide, "_uom_factor", return_value=10),
		patch("upande_packhouse.box_groups.box_keys", return_value={}),
		patch.object(
			packing_guide,
			"_carried_boxes",
			side_effect=lambda o, items, n: {int(r.custom_box_id) for r in o.table_ytkc},
		),
		patch.object(frappe.db, "get_value", return_value=None),
	):
		packing_guide.sync_packing_guide(opl, [line])
	return {int(r.box_number): int(r.stems) for r in opl.table_nade}


class UnitTestPartBoxGuide(UnitTestCase):
	def test_short_release_guides_only_its_stems(self):
		# OPL-2026-10542: 4,640 of a 6 x 840 line, spread over boxes 1-6
		rows = [(1, 690), (2, 790), (3, 840), (4, 640), (5, 840), (6, 840)]
		self.assertEqual(_guide(rows), {1: 840, 2: 840, 3: 840, 4: 840, 5: 840, 6: 440})

	def test_full_release_is_unchanged(self):
		rows = [(b, 840) for b in range(1, 7)]
		self.assertEqual(_guide(rows), {b: 840 for b in range(1, 7)})

	def test_remainder_list_is_one_box_of_its_own_stems(self):
		# OPL-2026-10634: 400 stems carried on boxes 1, 2 and 4
		self.assertEqual(_guide([(1, 150), (2, 50), (4, 200)]), {1: 400})


class UnitTestPartBoxRouting(UnitTestCase):
	def _pick(self, lists):
		with (
			patch.object(sa, "_line_capacity", return_value=5040),
			patch.object(frappe.db, "sql", return_value=[frappe._dict(name=n, stems=s) for n, s in lists]),
		):
			return sa._part_box_opl(_line())

	def test_part_box_list_takes_the_rest(self):
		self.assertEqual(self._pick([("OPL-B", 4640)]), "OPL-B")

	def test_whole_boxes_list_is_left_alone(self):
		self.assertIsNone(self._pick([("OPL-B", 4200)]))
