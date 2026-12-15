from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from upande_packhouse import allocation_plan as ap


def _c(name, stems, fulfilled=0.0, source="Virtual", status="Planned", creation="2026-12-14 10:00"):
	return frappe._dict(
		name=name, stems=stems, fulfilled_stems=fulfilled, source=source, status=status, creation=creation
	)


class TestLineRoom(UnitTestCase):
	"""A new confirmation is never past what its line orders."""

	def _room(self, ordered, allocated, confs=(), replacing=None):
		with (
			patch.object(ap, "resync_fulfilment"),
			patch.object(ap.frappe.db, "get_value", return_value=ordered),
			patch.object(ap.frappe.db, "sql", return_value=[[allocated]]),
			patch.object(ap.frappe, "get_all", return_value=list(confs)),
		):
			frappe.flags.ac_replacing = replacing
			try:
				return ap.line_room("SOI")
			finally:
				frappe.flags.ac_replacing = None

	def test_room_is_what_the_order_still_needs(self):
		self.assertEqual(self._room(300, 200), 100)
		self.assertEqual(self._room(300, 0, [_c("A", 120)]), 180)

	def test_a_line_planned_in_full_has_no_room(self):
		# Eyeliner: 200 allocated and 100 still held of a 300-stem line: no second confirmation
		self.assertEqual(self._room(300, 200, [_c("A", 300, 200, source="Real")]), 0)
		self.assertEqual(self._room(952, 1428), 0)

	def test_the_confirmation_being_replaced_does_not_block_its_own_conversion(self):
		# expected harvest reaching the shelf: the Virtual one it replaces is not counted beside the hold
		self.assertEqual(self._room(200, 0, [_c("V", 200)], replacing={"V"}), 200)
		self.assertEqual(self._room(200, 0, [_c("V", 200)]), 0)

	def test_a_confirmation_is_cut_to_the_room(self):
		made = {}

		class Doc(dict):
			def insert(self, **kw):
				made.update(self)
				return self

		with (
			patch.object(ap, "line_room", return_value=100.0),
			patch.object(ap.frappe, "get_doc", side_effect=lambda d: Doc(d)),
		):
			plan = frappe._dict(name="AP-1", delivery_date="2026-12-16")
			ap._confirmation(
				plan, {"sales_order": "SO", "sales_order_item": "SOI"}, "Virtual", 400, "F", "V", "52cm"
			)
		self.assertEqual(made["stems"], 100.0)

	def test_no_room_makes_nothing(self):
		with patch.object(ap, "line_room", return_value=0.0), patch.object(ap.frappe, "get_doc") as gd:
			got = ap._confirmation(
				frappe._dict(name="AP-1", delivery_date="2026-12-16"),
				{"sales_order": "SO", "sales_order_item": "SOI"},
				"Virtual",
				100,
				"F",
				"V",
				"52cm",
			)
		self.assertIsNone(got)
		gd.assert_not_called()


class TestTrimToOrder(UnitTestCase):
	"""An order cut after its lines were confirmed keeps no confirmation past it, fulfilled ones included."""

	def _trim(self, ordered, confs):
		sets, released = {}, []
		with (
			patch.object(ap.frappe.db, "get_value", return_value=ordered),
			patch.object(ap.frappe, "get_all", return_value=confs),
			patch.object(
				ap.frappe.db, "set_value", side_effect=lambda dt, n, v, *a, **k: sets.update({n: v})
			),
			patch.object(ap, "release_confirmation", side_effect=lambda n, *a, **k: released.append(n)),
		):
			ap.trim_to_order("SOI")
		return sets, released

	def test_a_fulfilled_line_is_cut_to_the_order(self):
		sets, released = self._trim(952, [_c("AQUA", 1428, 1428, status="Fulfilled")])
		self.assertEqual(sets["AQUA"]["stems"], 952)
		self.assertEqual(sets["AQUA"]["fulfilled_stems"], 952)
		self.assertEqual(sets["AQUA"]["status"], "Fulfilled")
		self.assertEqual(released, [])

	def test_the_newest_expected_harvest_goes_first(self):
		sets, released = self._trim(
			300,
			[
				_c("OLD", 300, 200, status="Partly Fulfilled", creation="2026-12-14 19:15"),
				_c("NEW", 100, 0, creation="2026-12-15 12:27"),
			],
		)
		self.assertEqual(released, ["NEW"])
		self.assertNotIn("OLD", sets)

	def test_a_line_within_its_order_is_left_alone(self):
		sets, released = self._trim(300, [_c("A", 300, 300, status="Fulfilled")])
		self.assertEqual((sets, released), ({}, []))
