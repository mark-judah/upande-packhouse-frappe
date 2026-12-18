from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from upande_packhouse import quality_b as qb


def _order(lines, **header):
	doc = frappe.new_doc("Sales Order")
	doc.update({"order_type": qb.ORDER_TYPE, "customer": "C1", "delivery_date": "2026-12-22", **header})
	for line in lines:
		doc.append("items", line)
	return doc


class UnitTestQualityBMerge(UnitTestCase):
	"""Every webstore checkout is its own Quality B order; every Quality B order is booked to Roses at its sales
	farm with a cost center on each line."""

	def setUp(self):
		if "upande_quality" not in frappe.get_installed_apps():
			self.skipTest("needs upande_quality (Production Settings, Grade B, receiving points)")
		ps = frappe._dict(quality_b_sales_farm="Kapkolia")
		self.ps = patch.object(qb.frappe, "get_cached_doc", return_value=ps)
		self.ps.start()

	def tearDown(self):
		self.ps.stop()

	def test_accounting_roses_farm_and_cost_center(self):
		doc = _order(
			[
				{"item_code": "Moonwalk", "cost_center": "Post Harvest - KR"},
				{"item_code": "Athena", "cost_center": "Post Harvest - KR"},
				{"item_code": "Green Dragon", "cost_center": ""},
			],
			business_unit="Flowers",
		)
		qb._set_accounting(doc)
		self.assertEqual(doc.business_unit, "Roses")
		self.assertEqual(doc.get("farm"), "Kapkolia")
		self.assertEqual(doc.get("custom_farm"), "Kapkolia")
		for line in doc.items:
			self.assertEqual(line.cost_center, "Post Harvest - KR")
			self.assertEqual(line.get("business_unit"), "Roses")
			self.assertEqual(line.get("farm"), "Kapkolia")

	def test_every_checkout_is_its_own_order(self):
		fields = {"order_type": qb.ORDER_TYPE, "customer": "C1", "delivery_date": "2026-12-22", "items": []}
		with patch.object(qb, "assert_fresh_for") as fresh:
			self.assertIsNone(qb.merge_into_open_order(fields))
		fresh.assert_called_once_with([], "2026-12-22")
		with patch.object(qb, "assert_fresh_for") as fresh:
			self.assertIsNone(qb.merge_into_open_order(dict(fields, order_type="Sales")))
		fresh.assert_not_called()
