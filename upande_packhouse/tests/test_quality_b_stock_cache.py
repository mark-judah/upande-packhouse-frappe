from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from upande_packhouse import quality_b


class TestQualityBStockCache(IntegrationTestCase):
	def test_stock_is_read_afresh_after_the_change_commits(self):
		reads = []

		def read():
			reads.append(1)
			return {"Rose": [[0, 100.0 * len(reads)]]}

		frappe.cache.delete_value(quality_b.SHELF_STOCK_KEY)
		frappe.local.quality_b_shelf_stock = None
		with patch.object(quality_b, "_read_shelf_stock", read):
			self.assertEqual(quality_b.shelf_stock()["Rose"], 100.0)
			# kept: a second page in the same minute reads the cache
			frappe.local.quality_b_shelf_stock = None
			self.assertEqual(quality_b.shelf_stock()["Rose"], 100.0)

			quality_b.forget_shelf_stock()
			# a page read before the change commits caches the old figure again...
			frappe.local.quality_b_shelf_stock = None
			frappe.cache.set_value(quality_b.SHELF_STOCK_KEY, {"Rose": [[0, 100.0]]}, expires_in_sec=60)
			# ...and the commit drops it
			frappe.db.after_commit.run()
			self.assertIsNone(frappe.cache.get_value(quality_b.SHELF_STOCK_KEY))
			self.assertEqual(quality_b.shelf_stock()["Rose"], 200.0)

	def test_stock_changing_documents_clear_it(self):
		events = frappe.get_hooks("doc_events")
		hook = "upande_packhouse.quality_b.forget_shelf_stock"

		def has(doctype, event):
			value = events.get(doctype, {}).get(event)
			return hook in (value if isinstance(value, list) else [value])

		self.assertTrue(has("Bucket Allocation Status", "after_insert"))
		self.assertTrue(has("Bucket Allocation Status", "on_update"))
		self.assertTrue(has("Shelf", "on_update"))
		self.assertTrue(has("Sales Order", "on_cancel"))
		self.assertTrue(has("Sales Order", "on_update_after_submit"))
		self.assertTrue(has("Discard Request", "on_submit"))
