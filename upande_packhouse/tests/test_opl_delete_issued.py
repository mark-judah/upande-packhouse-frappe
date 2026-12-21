from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from upande_packhouse.upande_packhouse.doctype.order_pick_list.order_pick_list import OrderPickList


def _opl(*rows):
	doc = frappe.get_doc({"doctype": "Order Pick List", "name": "OPL-TEST-1"})
	doc.name = "OPL-TEST-1"
	for bucket, issued in rows:
		doc.append("table_ytkc", {"bucket": bucket, "item_code": "Onfire", "issued": issued})
	return doc


class UnitTestDeleteIssuedPickList(UnitTestCase):
	"""19 Dec, OPL-2026-12650: a mixed box was deleted with three buckets issued and never made again."""

	def test_issued_buckets_refuse_the_delete(self):
		with self.assertRaises(frappe.ValidationError) as e:
			OrderPickList.on_trash(_opl(("LL1IFB", 1), ("MLIEOR", 0)))
		self.assertIn("LL1IFB", str(e.exception))

	def test_nothing_issued_is_released_as_before(self):
		with (
			patch(
				"upande_packhouse.api.remote_transfer.transfer_scheduling.opl_delete_blockers",
				return_value=[],
			),
			patch("upande_packhouse.api.remote_transfer.opl_release.release_on_delete") as release,
			patch("upande_packhouse.api.auto_transfer.replan_soon"),
		):
			OrderPickList.on_trash(_opl(("MLIEOR", 0)))
		release.assert_called_once()

	def test_a_release_on_purpose_is_not_refused(self):
		doc = _opl(("LL1IFB", 1))
		doc.flags.ignore_transfer_check = True
		OrderPickList.on_trash(doc)
