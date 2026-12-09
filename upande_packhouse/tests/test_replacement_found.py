from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from upande_packhouse.api import bucket_replacement as br

# A bucket reported missing that turns up (shelved, issued, discarded) closes its open replacement records: only the
# reports on the flowers in hand (made after their receiving), as Found or Discarded. The database is mocked.


class UnitTestReplacementFound(UnitTestCase):
	def _close(self, **kw):
		seen, written = {}, {}

		def get_all(doctype, filters=None, pluck=None, **k):
			seen.update(filters)
			return ["BRPL-1"]

		def set_value(doctype, name, values, *a, **k):
			written[name] = values

		with (
			patch.object(br.frappe, "get_all", side_effect=get_all),
			patch.object(br.frappe.db, "set_value", side_effect=set_value),
		):
			out = br.mark_found("97DFD3", **kw)
		return out, seen, written

	def test_shelved_again_is_found(self):
		out, seen, written = self._close(shelf="KPK-Q5M", farm="Kapkolia")
		self.assertEqual(out, ["BRPL-1"])
		self.assertEqual(written["BRPL-1"]["status"], "Found")
		self.assertNotIn("creation", seen)

	def test_only_reports_on_these_flowers(self):
		_out, seen, _w = self._close(since="2026-12-02 16:54:38")
		self.assertEqual(seen["creation"], (">=", "2026-12-02 16:54:38"))

	def test_discarded_closes_as_discarded(self):
		_out, _s, written = self._close(status="Discarded", resolution="Discarded (MAT-STE-1)")
		self.assertEqual(
			(written["BRPL-1"]["status"], written["BRPL-1"]["resolution"]),
			("Discarded", "Discarded (MAT-STE-1)"),
		)

	def test_an_unknown_status_is_found(self):
		_out, _s, written = self._close(status="Gone")
		self.assertEqual(written["BRPL-1"]["status"], "Found")
