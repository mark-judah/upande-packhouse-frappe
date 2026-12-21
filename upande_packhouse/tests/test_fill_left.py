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


class UnitTestGradeBReplacementOptions(UnitTestCase):
	"""A Quality B replacement is a Grade B bucket whose stems are in a Grade B warehouse now, at the line's length or
	longer: the same length first, then the nearest longer."""

	def _options(self, buckets, in_grade_b, match_length=0):
		from upande_packhouse import quality_b

		anchor = frappe._dict(item_code="Moonwalk", stem_length="52cm", parent="OPL-1")
		balances = [
			frappe._dict(
				bucket_id=b, item_code="Moonwalk", warehouse="Kapkolia Grade B - KR", qty=q, last_in=None
			)
			for b, q in in_grade_b.items()
		]
		with (
			patch.object(
				quality_b.frappe,
				"get_cached_doc",
				return_value=frappe._dict(quality_b_match_stem_length=match_length),
			),
			patch.object(quality_b.frappe, "get_all", return_value=[]),
			patch.object(quality_b, "grade_b_buckets", return_value=[dict(b) for b in buckets]),
			patch("upande_quality.grade_b._grade_b_balances", return_value=balances),
			patch("upande_quality.grade_b._new_cycle_since", return_value=False),
		):
			return [b["bucket_id"] for b in quality_b._grade_b_options(anchor, "Kapkolia", 100)]

	def _b(self, bucket, length):
		return {"bucket_id": bucket, "stem_length": length, "free": 200, "shelf": "S", "warehouse": "W"}

	def test_shorter_never_longer_nearest_after_same(self):
		buckets = [
			self._b("L72", "72cm"),
			self._b("S42", "42cm"),
			self._b("L62", "62cm"),
			self._b("E52", "52cm"),
		]
		got = self._options(buckets, {"L72": 200, "S42": 200, "L62": 200, "E52": 200})
		self.assertEqual(got, ["E52", "L62", "L72"])

	def test_only_stock_in_grade_b(self):
		buckets = [self._b("MOVED", "52cm"), self._b("COLD", "52cm")]
		self.assertEqual(self._options(buckets, {"MOVED": 200}), ["MOVED"])

	def test_same_length_only_when_set(self):
		buckets = [self._b("L62", "62cm"), self._b("E52", "52cm")]
		self.assertEqual(self._options(buckets, {"L62": 200, "E52": 200}, match_length=1), ["E52"])


class UnitTestGradeBFreeHoldsWhatIsLeft(UnitTestCase):
	"""A Grade B row whose stems were issued before the midnight move (OFVGWM, 21 Dec) offers nothing."""

	def test_issued_bucket_offers_nothing(self):
		from upande_packhouse import quality_b

		row = frappe._dict(
			bucket_id="OFVGWM",
			variety="Ariya",
			warehouse="Kapkolia Grade B - KR",
			grade_b_qty=100,
			moved_on="2026-12-18",
			shelf="KPK-A1T",
			farm="Kapkolia",
			stem_length="52cm",
			stem_qty=100,
			harvest_date="2026-12-08",
		)
		calls = iter([[row], []])
		with (
			patch.object(quality_b.frappe.db, "sql", side_effect=lambda *a, **k: next(calls)),
			patch("upande_packhouse.availability.missing_bucket_ids", return_value=[]),
			patch("upande_packhouse.shelving_fill.fill_left", return_value={("OFVGWM", "Ariya"): 0.0}),
		):
			self.assertEqual(quality_b._grade_b_free(["Kapkolia"], "Ariya"), [])
