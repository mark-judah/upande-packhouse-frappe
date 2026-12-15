"""Add variety on a mixed box or bunch: the line's own variety keeps all it holds and has free, the added variety
(the same slot's, packed in the same bunches stem for stem) takes the exact rest -- all of its free stock when that
is less, the rest staying short -- and both are held at once. The mix is never split.

XPOL 54826 (26-11): adding Madam Red for Furiosa split mix 1 into 13 + 8 boxes and mixed bunch ::7 into
20 + 1 (::8), and the new boxes were never filled.
"""

from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from upande_packhouse.upande_packhouse.page.sales_allocation_v2 import day_allocation as da


def _sub(splittable, needed=400, held=380, own_free=7, free=100):
	return {
		"variety": "Furiosa",
		"splittable": splittable,
		"needed": needed,
		"held": held,
		"own_free": own_free,
		"add_stems": 20,
		"per_box": 20,
		"options": [{"variety": "Madam Red", "adds": 20, "free": free, "mode": "boxes"}],
		"color_options": [],
	}


class UnitTestAddVarietyMix(UnitTestCase):
	def _add(self, sub):
		with (
			patch.object(da, "get_shortage_substitutes", return_value=sub),
			patch.object(da.frappe.db, "get_value", return_value="SO-T"),
			patch.object(da.frappe.db, "commit"),
			patch.object(
				da,
				"_share_split",
				return_value={"parts": [{"sales_order_item": "NEW", "variety": "Madam Red", "stems": 13}]},
			) as share,
			patch.object(da, "_hold_lines", return_value=20) as hold,
			patch.object(da, "_split_commit"),
			patch.object(
				da.sa, "substitute_variety", return_value={"success": True, "sales_order_item": "SOI"}
			) as substitute,
			patch.object(da, "split_substitute") as split,
			patch.object(da, "_split_mix") as mix,
		):
			out = da.add_variety("SOI", "Kapkolia", "Madam Red")
		return out, share, hold, substitute, split, mix

	def test_the_new_variety_takes_the_remainder_in_the_same_boxes(self):
		out, share, hold, substitute, split, mix = self._add(_sub(False))
		# 380 held + 7 free stay Furiosa; Madam Red takes the exact 13, not a whole bunch
		share.assert_called_once_with("SOI", "Madam Red", 13, message=out["summary"])
		hold.assert_called_once_with("Kapkolia", "SO-T", ["SOI", "NEW"], 0)
		self.assertEqual(
			out["summary"],
			"Added Madam Red 13 stems to Furiosa, which required 400: Furiosa fills 387, Madam Red fills the remaining 13.",
		)
		substitute.assert_not_called()
		split.assert_not_called()
		mix.assert_not_called()

	def test_all_of_the_new_varietys_stock_goes_in_the_rest_stays_short(self):
		# Furiosa 40 of 3,690, Madam Red 1,750 free: Madam Red adds all 1,750, 1,900 stay short on Furiosa
		out, share, hold, *_ = self._add(_sub(False, needed=3690, held=0, own_free=40, free=1750))
		share.assert_called_once_with("SOI", "Madam Red", 1750, message=out["summary"])
		hold.assert_called_once_with("Kapkolia", "SO-T", ["SOI", "NEW"], 0)
		self.assertIn("1900 stems are still short", out["summary"])

	def test_nothing_of_its_own_the_variety_takes_the_whole_line(self):
		out, share, hold, substitute, split, mix = self._add(
			_sub(False, needed=420, held=0, own_free=0, free=500)
		)
		substitute.assert_called_once_with("SO-T", "SOI", "Madam Red")
		share.assert_not_called()
		hold.assert_called_once_with("Kapkolia", "SO-T", ["SOI"], 0)
		self.assertEqual(out["kept"], 0)

	def test_a_variety_with_nothing_free_is_refused(self):
		with self.assertRaises(frappe.ValidationError):
			self._add(_sub(False, free=0))

	def test_a_line_that_fills_itself_is_refused(self):
		with self.assertRaises(frappe.ValidationError):
			self._add(_sub(False, held=390, own_free=20))

	def test_a_straight_line_still_splits(self):
		with (
			patch.object(da, "get_shortage_substitutes", return_value=_sub(True)),
			patch.object(da, "_share_split") as share,
			patch.object(da, "split_substitute", return_value={}) as split,
		):
			da.add_variety("SOI", "Kapkolia", "Madam Red")
		split.assert_called_once_with("SOI", "Kapkolia", [{"variety": "Madam Red", "stems": 20}])
		share.assert_not_called()

	def test_picks_can_end_off_a_whole_bunch(self):
		item = {
			"sales_order_item": "NEW",
			"sales_order": "SO-T",
			"item_code": "Madam Red",
			"conversion_factor": 5,
			"batches": [
				{"bucket_id": "B1", "available_qty": 9, "stem_length": "42cm", "is_sales_shelf": 1},
				{"bucket_id": "B2", "available_qty": 9, "stem_length": "42cm", "is_sales_shelf": 1},
			],
		}
		with patch.object(da, "_downgrade_reason", return_value=""):
			picks, left = da._fifo_pick(item, 13, {}, whole_bunches=False)
		self.assertEqual([p["qty"] for p in picks], [9, 4])
		self.assertEqual(left, 0)


class UnitTestMixLineCapacity(UnitTestCase):
	"""Furiosa 40 + Red Calypso 380 over 21 boxes: pack rates 2 and 18 (whole stems), the boxes hold every stem."""

	def _line(self, stems, rate, boxes=21):
		return frappe._dict(
			stock_qty=stems, custom_packrate_mixed_box=rate, custom_number_of_boxes=boxes, custom_mixed_box=1
		)

	def test_the_boxes_hold_the_lines_stems(self):
		self.assertEqual(da.sa._line_capacity(self._line(380, 18)), 380)
		self.assertEqual(da.sa._line_capacity(self._line(40, 2)), 40)
		self.assertEqual(da.sa._line_capacity(self._line(420, 20)), 420)

	def test_the_pick_list_fits_every_stem(self):
		from upande_packhouse.server_scripts.create_mixed_box_picklist import mix_stems_per_box

		self.assertEqual(mix_stems_per_box(self._line(380, 18)), 19)
		self.assertEqual(mix_stems_per_box(self._line(40, 2)), 2)
		self.assertEqual(mix_stems_per_box(self._line(420, 20)), 20)


def _member(soi, item, stems, rate, free, idx, slot="7:Furiosa"):
	return {
		"sales_order_item": soi,
		"sales_order": "SO-T",
		"item_code": item,
		"idx": idx,
		"box_key": "box|M1",
		"spec_slot": slot,
		"custom_mixed_box": 1,
		"custom_mixed_bunch": 1,
		"custom_number_of_boxes": 21,
		"custom_packrate_mixed_box": rate,
		"original_stock_qty": stems,
		"pending_stock_qty": stems,
		"total_allocated_qty": 0,
		"conversion_factor": 5,
		"batches": [
			{"bucket_id": f"B-{item}", "available_qty": free, "stem_length": "42cm", "is_sales_shelf": 1}
		]
		if free
		else [],
	}


class UnitTestSlotAllocation(UnitTestCase):
	"""Furiosa 40 + Red Calypso 380 (added beside it) over 21 boxes of 20 a slot: allocated as one slot."""

	def _plan(self, rc_free, other_free=9000):
		members = [
			_member("F", "Furiosa", 40, 2, 40, 1),
			_member("RC", "Red Calypso", 380, 18, rc_free, 2),
			_member("TA", "Tropical Amazon", 420, 20, other_free, 3, slot="7:Tropical Amazon"),
		]
		with patch.object(da, "_downgrade_reason", return_value=""):
			adds = da._box_adds(members, {}, lambda it: da._left(it) > 0)
		return adds, da._new_boxes(members, adds)

	def test_the_slot_fills_complete_boxes_together(self):
		adds, boxes = self._plan(rc_free=150)
		# 40 + 150 = 190 stems: 9 boxes of 20, Furiosa first
		self.assertEqual(boxes, 9)
		self.assertEqual(adds, {"F": 40, "RC": 140, "TA": 180})

	def test_the_whole_slot_in_stock_fills_every_box(self):
		adds, boxes = self._plan(rc_free=400)
		self.assertEqual(boxes, 21)
		self.assertEqual(adds, {"F": 40, "RC": 380, "TA": 420})

	def test_a_slot_ends_on_whole_bunches_together(self):
		rows = [
			{"sales_order_item": "F", "bucket_id": "B1", "qty": 37, "conversion_factor": 5},
			{"sales_order_item": "RC", "bucket_id": "B2", "qty": 383, "conversion_factor": 5},
		]
		kept, off = da._trim_to_bunches(rows, {"F": "slot", "RC": "slot"})
		# 420 stems together are whole bunches: nothing comes off
		self.assertEqual([r["qty"] for r in kept], [37, 383])
		self.assertEqual(off, [])
		kept, off = da._trim_to_bunches(rows, {})
		self.assertEqual([r["qty"] for r in kept], [35, 380])


class UnitTestSlotsWithoutSpec(UnitTestCase):
	"""A spray mix with no spec: two varieties of one colour are two orders of them, not one slot -- unless a
	variety was added beside the other (its stems not whole bunches a box)."""

	def _line(self, name, item, stems, idx):
		return frappe._dict(
			name=name,
			parent="SO-T",
			idx=idx,
			item_code=item,
			stock_qty=stems,
			conversion_factor=10,
			custom_number_of_boxes=1 if stems in (100, 200) else 21,
			custom_mixed_box=1,
			custom_mixed_bunch=0,
			custom_mix_group="1",
		)

	def _slots(self, lines):
		def get_all(doctype, filters=None, fields=None, **kw):
			if doctype == "Item":
				return [frappe._dict(name=ln.item_code, custom_color="Pink") for ln in lines]
			return []

		with (
			patch.object(da.sa.frappe, "get_all", side_effect=get_all),
			patch("upande_packhouse.spec_autofill._crop_of", return_value="spray"),
		):
			return da.sa._slot_keys(lines)

	def test_two_ordered_varieties_of_one_colour_stay_apart(self):
		keys = self._slots([self._line("A", "Madam Bombastic", 100, 1), self._line("B", "Bombastic", 100, 2)])
		self.assertNotEqual(keys["A"], keys["B"])

	def test_a_variety_added_beside_another_shares_its_slot(self):
		keys = self._slots([self._line("A", "Bombastic", 40, 1), self._line("B", "Madam Bombastic", 380, 2)])
		self.assertEqual(keys["A"], keys["B"])


class UnitTestSlotPackingGuide(UnitTestCase):
	"""Furiosa 40 + Red Calypso 380 (added beside it) in a mixed bunch of 21 boxes, 5 stems a bunch: the guide
	spreads them together, 20 stems in each box, Furiosa first."""

	def _rows(self, a, b):
		from upande_packhouse import packing_guide as pg

		items = [
			frappe._dict(
				name=n,
				idx=i,
				item_code=v,
				uom="Bunch (5)",
				stock_qty=s,
				custom_number_of_boxes=21,
				custom_mixed_bunch=1,
				custom_mixed_box=1,
				custom_length="42cm",
				custom_box_type="XPOL BOX",
			)
			for i, (n, v, s) in enumerate([("F", "Furiosa", a), ("RC", "Red Calypso", b)], 1)
		]
		with (
			patch.object(pg, "_uom_factor", return_value=5),
			patch.object(pg.frappe.db, "get_value", return_value="Red"),
		):
			return pg._slot_rows(items, 21)

	def test_every_box_gets_the_slots_stems(self):
		rows = self._rows(40, 380)
		self.assertEqual(sorted(rows), list(range(1, 22)))
		self.assertTrue(all(sum(r["stems"] for r in box) == 20 for box in rows.values()))
		self.assertEqual(
			sum(r["stems"] for box in rows.values() for r in box if r["variety"] == "Furiosa"), 40
		)
		self.assertEqual([r["variety"] for r in rows[1]], ["Furiosa"])

	def test_a_part_bunch_goes_to_the_added_variety(self):
		rows = self._rows(37, 383)
		self.assertTrue(all(sum(r["stems"] for r in box) == 20 for box in rows.values()))
		self.assertEqual(
			sum(r["stems"] for box in rows.values() for r in box if r["variety"] == "Furiosa"), 35
		)
		self.assertEqual({r["variety"]: r["stems"] for r in rows[2]}, {"Furiosa": 15, "Red Calypso": 5})


class TestStraightLineSharesItsBox(UnitTestCase):
	def test_the_line_becomes_the_orders_next_mixed_box(self):
		from unittest.mock import patch

		import frappe

		from upande_packhouse.upande_packhouse.page.sales_allocation_v2 import day_allocation as da

		row = frappe._dict(
			parent="SO-1",
			stock_qty=200,
			custom_number_of_boxes=1,
			custom_mix_name=None,
			custom_line=None,
			item_name="Bellalinda Cerise",
		)
		with (
			patch.object(da.frappe.db, "get_value", return_value=row),
			patch.object(da.frappe.db, "sql_list", return_value=["1", "3", "x"]),
			patch.object(da.frappe.db, "set_value") as setv,
		):
			da._make_shared_box("SOI-1")
		vals = setv.call_args[0][2]
		self.assertEqual(vals["custom_mixed_box"], 1)
		self.assertEqual(vals["custom_mix_group"], "4")
		self.assertEqual(vals["custom_mix_name"], "Bellalinda Cerise")
		self.assertEqual(vals["custom_packrate_mixed_box"], 200)


class TestStandardBoxesStayStraight(UnitTestCase):
	"""Add variety on a straight line: a standard rose's box is never mixed -- the added variety takes the remaining
	whole boxes. Sprays and fillers may share their box with the added variety."""

	def _standard(self, group, root):
		with (
			patch.object(da.frappe, "get_cached_value", return_value=group),
			patch("upande_packhouse.item_groups.resolve_rose_item_groups", return_value={group: root}),
		):
			return da._is_standard_rose("X")

	def test_standard_rose(self):
		self.assertTrue(self._standard("Standard Roses - Intermediate", "Standard Roses"))

	def test_spray_rose(self):
		self.assertFalse(self._standard("Spray Roses - The Classics", "Spray Roses"))

	def test_filler(self):
		self.assertFalse(self._standard("Gypsophila", "Gypsophila"))
