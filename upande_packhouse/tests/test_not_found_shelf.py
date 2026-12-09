from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from upande_packhouse.api import not_found_report as nf

# The shelf scanned for a bucket report: the shelf the system has the bucket on. A bucket trucked to another farm
# is looked for, at this pick list's farm, on the shelf it was allocated from. The database is mocked.

ROW = frappe._dict(bucket="FJMEGP", shelf="CHP-G27M", item_code="Athena", parent="OPL-1")


def _check(scan, list_farm, shelf_now=("KPK-O12M", "Kapkolia")):
	def sql(query, *a, **k):
		return [shelf_now] if shelf_now else []

	def get_value(doctype, name, fields, *a, **k):
		if doctype == "Order Pick List":
			return list_farm
		return ROW if isinstance(fields, list) else ROW.get(fields)

	with (
		patch.object(nf.frappe.db, "get_value", side_effect=get_value),
		patch.object(nf.frappe.db, "sql", side_effect=sql),
		patch.object(nf.frappe.db, "exists", return_value=True),
	):
		return nf.shelf_check("row-1", scan)


class UnitTestNotFoundShelf(UnitTestCase):
	def test_the_shelf_the_bucket_is_on_at_this_farm_is_wanted(self):
		ok, expected, _s, message = _check("KPK-A1M", "Kapkolia")
		self.assertFalse(ok)
		self.assertEqual(expected, "KPK-O12M")
		self.assertIn("was put on KPK-O12M", message)

	def test_trucked_to_another_farm_wants_the_shelf_it_was_allocated_from(self):
		ok, expected, scanned, message = _check("CHP-G27M", "Chepsito")
		self.assertTrue(ok)
		self.assertEqual((expected, scanned, message), ("CHP-G27M", "CHP-G27M", ""))

	def test_trucked_away_another_shelf_here_is_refused(self):
		ok, expected, _s, _m = _check("CHP-A1M", "Chepsito")
		self.assertFalse(ok)
		self.assertEqual(expected, "CHP-G27M")
