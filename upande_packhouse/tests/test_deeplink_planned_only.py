"""A Sales Order opened from a link (Sales Order, Order Pick List, Orders & Workflow, Stock Visibility) is allocated
only once Allocation Planning has confirmed it for a team; until then Sales Allocation sends it to planning."""

from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from upande_packhouse.upande_packhouse.page.sales_allocation_v2 import sales_allocation_v2 as sa


class UnitTestDeeplinkPlannedOnly(UnitTestCase):
	def _planned(self, confirmed, location="Kapkolia", unplanned=()):
		with (
			patch.object(
				sa.frappe.db, "get_value", return_value=frappe._dict(delivery_date="2026-12-04", docstatus=1)
			),
			patch.object(sa.frappe.db, "sql", return_value=[(1,)] if confirmed else []),
			patch.object(sa, "_planning_switches", return_value={"unplanned": set(unplanned)}),
		):
			return sa.order_is_planned("SO-T", location)

	def test_an_order_confirmed_for_a_team_opens(self):
		self.assertTrue(self._planned(True)["planned"])

	def test_an_order_not_planned_goes_to_planning_on_its_day(self):
		out = self._planned(False)
		self.assertFalse(out["planned"])
		self.assertEqual(out["delivery_date"], "2026-12-04")

	def test_a_location_listing_unplanned_orders_opens_it(self):
		self.assertTrue(self._planned(False, "Chepsito", unplanned=["Chepsito"])["planned"])

	def test_the_link_no_longer_lists_an_unplanned_order(self):
		import inspect

		self.assertNotIn('OR so.name = %(sales_order)s"', inspect.getsource(sa.get_pending_sales_orders))
