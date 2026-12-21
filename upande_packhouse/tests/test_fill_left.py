from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from upande_packhouse import shelving_fill


class UnitTestStaleShelfRows(UnitTestCase):
	"""0909AD, 21 Dec: 100 Dinara issued at 15:51 stayed on shelf KPK-J4T; 20 of them were allocated again at 16:49
	and issuing refused them ("holds 0 stems")."""

	def setUp(self):
		frappe.local.request_cache.pop("shelving_fill_left", None)

	def tearDown(self):
		frappe.local.request_cache.pop("shelving_fill_left", None)

	def _left(self, ledger, buckets):
		with patch.object(frappe.db, "sql", return_value=ledger):
			return shelving_fill.fill_left(buckets)

	def test_an_issued_bucket_holds_nothing(self):
		self.assertEqual(
			self._left([("0909AD", "Dinara", 100, 100)], ["0909AD"]), {("0909AD", "Dinara"): 0.0}
		)

	def test_a_partly_issued_bucket_holds_the_rest(self):
		self.assertEqual(
			self._left([("1N59JK", "Ever Red", 160, 90)], ["1N59JK"]), {("1N59JK", "Ever Red"): 70.0}
		)

	def test_nothing_left_or_never_received_is_not_judged(self):
		self.assertEqual(self._left([("A", "Aqua", 100, 0), ("B", "Aqua", 0, 50)], ["A", "B"]), {})

	def test_read_once_per_request(self):
		self._left([("0909AD", "Dinara", 100, 100)], ["0909AD"])
		with patch.object(frappe.db, "sql", side_effect=AssertionError("read twice")):
			self.assertEqual(shelving_fill.fill_left(["0909AD"]), {("0909AD", "Dinara"): 0.0})

	def test_cap_takes_the_spent_stems_off_the_rows(self):
		rows = [
			{"bucket_id": "SPRAY", "variety": "Fireworks", "stems": 60},
			{"bucket_id": "SPRAY", "variety": "Fireworks", "stems": 40},
			{"bucket_id": "FRESH", "variety": "Aqua", "stems": 200},
		]
		with patch.object(shelving_fill, "fill_left", return_value={("SPRAY", "Fireworks"): 70.0}):
			off = shelving_fill.cap_to_fill(rows)
		# the fullest row keeps its 60, the other 10 of its 40; an unjudged bucket is untouched
		self.assertEqual([off.get(id(r), 0) for r in rows], [0, 30, 0])


class UnitTestGradeBReplacementAge(UnitTestCase):
	"""21 Dec: Quality B replacements showed the day the bucket moved to Grade B as its harvest date, so a bucket cut
	on 12 Dec read as fresh."""

	def test_the_harvest_date_is_when_it_was_cut(self):
		from upande_packhouse import quality_b

		option = {
			"bucket_id": "SXD25Q",
			"shelf": "KPK-A1T",
			"stem_length": "52cm",
			"free": 200,
			"warehouse": "Kapkolia Grade B - KR",
			"moved_on": "2026-12-21",
			"harvest_date": "2026-12-12",
		}
		anchor = frappe._dict(item_code="Moonwalk")
		with patch.object(quality_b, "_grade_b_options", return_value=[option]):
			got = quality_b.replacement_candidates(anchor, "Kapkolia", 200)
		self.assertEqual(str(got[0].harvest_date), "2026-12-12")
