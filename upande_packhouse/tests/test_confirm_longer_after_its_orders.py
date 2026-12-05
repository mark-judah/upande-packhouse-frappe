"""A shorter line borrows a longer length's forecast only once every line ordered at that length is fully confirmed."""

from unittest.mock import patch

import frappe
from frappe import _dict
from frappe.tests import UnitTestCase

from upande_packhouse.api.v2 import allocation_playground as pg

LINE = _dict(name="soi-47", item_code="Athena", custom_length="47cm")


def _row(soi, left, so="SO-1", customer="Flamingo"):
	return {"soi": soi, "left": left, "sales_order": so, "customer": customer}


class UnitTestLongerAfterItsOrders(UnitTestCase):
	def check(self, rows, want=200, length="52cm", confirmed=()):
		with (
			patch.object(pg, "_pool_rows", return_value=(rows, [])) as pool,
			patch.object(pg, "_lines_for", return_value=[]),
			patch.object(pg, "_planned_by_line", return_value={}),
			patch.object(pg.plans, "live_confirmations", return_value=list(confirmed)),
		):
			pg._longer_only_when_its_orders_are_confirmed("2026-12-06", "Kapkolia", LINE, length, want)
		return pool

	def test_refused_while_a_52cm_order_still_needs_stems(self):
		with self.assertRaises(frappe.ValidationError) as e:
			self.check([_row("soi-52a", 0), _row("soi-52b", 300, so="SO-9", customer="Kenya Rose")])
		self.assertIn("SO-9 Kenya Rose (300 stems)", str(e.exception))

	def test_allowed_once_every_52cm_order_is_fully_confirmed(self):
		self.check([_row("soi-52a", 0), _row("soi-52b", 0)])

	def test_allowed_when_no_one_ordered_52cm(self):
		self.check([])

	def test_taking_stems_off_is_never_refused(self):
		pool = self.check(
			[_row("soi-52b", 300)],
			want=100,
			confirmed=[_dict(variety="Athena", length="52cm", stems=200)],
		)
		pool.assert_not_called()

	def test_its_own_length_is_not_checked(self):
		pool = self.check([_row("soi-47b", 300)], length="47cm")
		pool.assert_not_called()

	def test_the_52cm_pool_is_the_one_checked(self):
		pool = self.check([_row("soi-52a", 0)])
		self.assertEqual(pool.call_args.args[2:], ("Athena", "52cm"))
