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
	"""A customer's second Quality B order for a delivery date is added to the first; every Quality B order is
	booked to Roses at its sales farm with a cost center on each line."""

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

	def test_same_line_is_the_variety_at_its_length(self):
		line = frappe._dict(item_code="Moonwalk", custom_length="50")
		self.assertTrue(qb._same_line(line, {"item_code": "Moonwalk"}))
		self.assertTrue(qb._same_line(line, {"item_code": "Moonwalk", "custom_length": "50"}))
		self.assertFalse(qb._same_line(line, {"item_code": "Moonwalk", "custom_length": "60"}))
		self.assertFalse(qb._same_line(line, {"item_code": "Athena"}))

	def test_draft_adds_stems_to_its_variety_and_new_varieties_as_lines(self):
		doc = _order([{"item_code": "Moonwalk", "qty": 10, "conversion_factor": 10, "stock_qty": 100}])
		with patch.object(type(doc), "save") as save:
			qb._merge_draft(doc, [{"item_code": "Moonwalk", "qty": 55}, {"item_code": "Athena", "qty": 30}])
		save.assert_called_once()
		moon = doc.items[0]
		# 55 stems are 6 bunches of 10: whole bunches, rounded up
		self.assertEqual(moon.qty, 16)
		self.assertEqual(moon.stock_qty, 160)
		self.assertEqual(moon.custom_ordered_quantity, 160)
		self.assertEqual([x.item_code for x in doc.items], ["Moonwalk", "Athena"])

	def test_merge_only_into_this_customers_order_for_the_day(self):
		fields = {"order_type": qb.ORDER_TYPE, "customer": "C1", "delivery_date": "2026-12-22", "items": []}
		with patch.object(qb, "open_order_for", return_value=None) as find:
			self.assertIsNone(qb.merge_into_open_order(fields))
		find.assert_called_once_with("C1", "2026-12-22", None)
		self.assertIsNone(qb.merge_into_open_order(dict(fields, order_type="Sales")))
