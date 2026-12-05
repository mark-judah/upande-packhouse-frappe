"""An export order never takes a bucket that reaches its variety's discard age by the delivery day
(SAL-ORD-2026-05816: Fuchsiana 5 days old, delivering the next day, 6-day discard age)."""

from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from upande_packhouse.upande_packhouse.page.sales_allocation_v2 import sales_allocation_v2 as sa2


class TestDiscardByDelivery(UnitTestCase):
	def setUp(self):
		frappe.local.sa2_days_to_delivery = {}
		frappe.local.sa2_variety_discard_age = {}

	def _order(self, days, order_type="Sales"):
		return patch.object(
			sa2.frappe.db,
			"get_value",
			return_value=frappe._dict(
				delivery_date=frappe.utils.add_days(frappe.utils.nowdate(), days), order_type=order_type
			),
		)

	def _ages(self, age=6):
		return patch.object(sa2, "variety_discard_ages", return_value={"Fuchsiana": age})

	def test_five_day_bucket_for_tomorrow_is_skipped(self):
		with self._order(1), self._ages():
			self.assertTrue(sa2.reaches_discard_by_delivery(5, "Fuchsiana", "SO-1", 6))

	def test_four_day_bucket_for_tomorrow_is_kept(self):
		with self._order(1), self._ages():
			self.assertFalse(sa2.reaches_discard_by_delivery(4, "Fuchsiana", "SO-1", 6))

	def test_two_days_ahead(self):
		with self._order(2), self._ages():
			self.assertTrue(sa2.reaches_discard_by_delivery(4, "Fuchsiana", "SO-1", 6))
			self.assertFalse(sa2.reaches_discard_by_delivery(3, "Fuchsiana", "SO-1", 6))

	def test_delivering_today_adds_nothing(self):
		with self._order(0), self._ages():
			self.assertFalse(sa2.reaches_discard_by_delivery(5, "Fuchsiana", "SO-1", 6))

	def test_quality_b_is_left_alone(self):
		with self._order(3, "Shopping Cart"), self._ages():
			self.assertFalse(sa2.reaches_discard_by_delivery(5, "Fuchsiana", "SO-1", 6))
