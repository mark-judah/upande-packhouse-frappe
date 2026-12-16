from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from upande_packhouse.api import bucket_replacement as br


def _report(at="2026-11-18 14:00:00", variety="Moonwalk"):
	return frappe._dict(name="BR-1", old_bucket="b1", item_code=variety, reported_at=at)


class UnitTestMissingButDiscarded(UnitTestCase):
	"""A bucket reported missing that went to discard (same variety, same journey) was not missing."""

	def _check(self, discards, harvests=(), report=None):
		def sql(q, *a, **k):
			if "Discard Request Bucket" in q:
				return [frappe._dict(x) for x in discards]
			if "Harvesting" in q:
				return [frappe._dict(bucket="B1", at=h) for h in harvests]
			return []

		with patch.object(br.frappe.db, "sql", side_effect=sql):
			return br.already_discarded([report or _report()])

	def _dr(self, at, variety="Moonwalk", how="Discarded"):
		return {"bucket": "B1", "variety": variety, "ref": "DR-1", "at": at, "how": how}

	def test_discarded_before_it_was_called(self):
		self.assertIn("BR-1", self._check([self._dr("2026-11-16 00:00:00")]))

	def test_found_in_discard_soon_after(self):
		self.assertIn("BR-1", self._check([self._dr("2026-11-20 00:00:00")]))

	def test_another_variety_in_a_reused_bucket_is_not_it(self):
		self.assertEqual(self._check([self._dr("2026-11-16 00:00:00", variety="Aqua")]), {})

	def test_too_long_after_is_not_it(self):
		self.assertEqual(self._check([self._dr("2026-11-28 00:00:00")]), {})

	def test_harvested_again_in_between_is_another_journey(self):
		self.assertEqual(self._check([self._dr("2026-11-10 00:00:00")], harvests=["2026-11-12 08:00:00"]), {})
