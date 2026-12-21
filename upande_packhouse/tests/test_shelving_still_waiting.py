from datetime import datetime
from unittest.mock import patch

from frappe.tests import UnitTestCase

from upande_packhouse.api.v2 import shelving_performance as sp

# Shelving Performance's waiting list = the Quality app's Received Not Shelved: an unshelved receipt stops waiting
# once its bucket is on a shelf (anywhere) or moved on (trucked, quarantined, issued...), its own legs aside.
AT = datetime(2026, 12, 9, 10, 0)


def _run(on_shelf=(), moves=()):
	rows = [{"bucket": b, "at": AT} for b in ("A1", "B2", "C3", "D4")]
	moved = []

	def sql(query, *a, **k):
		return [(b,) for b in on_shelf] if "Shelf Item" in query else list(moves)

	with patch.object(sp.frappe.db, "sql", side_effect=sql):
		waiting = [r["bucket"] for r in sp._still_waiting(rows, moved)]
	return waiting, {r["bucket"]: r["moved_as"] for r in moved}


def _waiting(on_shelf=(), moves=()):
	return _run(on_shelf, moves)[0]


class UnitTestShelvingStillWaiting(UnitTestCase):
	def test_nothing_happened_waits(self):
		self.assertEqual(_waiting(), ["A1", "B2", "C3", "D4"])

	def test_on_a_shelf_anywhere_is_not_waiting(self):
		self.assertEqual(_waiting(on_shelf=["b2"]), ["A1", "C3", "D4"])

	def test_moved_on_is_not_waiting(self):
		self.assertEqual(
			_waiting(moves=[("C3", datetime(2026, 12, 9, 15, 0), "Remote Transfers")]), ["A1", "B2", "D4"]
		)

	def test_its_own_arrival_legs_do_not_count(self):
		self.assertEqual(
			_waiting(moves=[("D4", datetime(2026, 12, 9, 10, 0, 30), "Move To Graded Sold")]),
			["A1", "B2", "C3", "D4"],
		)

	def test_received_adds_up_to_waiting_and_moved_on(self):
		waiting, moved = _run(
			on_shelf=["a1"],
			moves=[
				("B2", datetime(2026, 12, 9, 11, 0), "Receiving Quarantined"),
				("C3", datetime(2026, 12, 9, 12, 0), "Discard"),
				("C3", datetime(2026, 12, 9, 13, 0), "Remote Transfers"),
			],
		)
		self.assertEqual(waiting, ["D4"])
		# where each went: on a shelf, or its first stock entry after the receipt
		self.assertEqual(moved, {"A1": "On a shelf", "B2": "Quarantined", "C3": "Discarded"})


class UnitTestShelvingQuarantine(UnitTestCase):
	"""20 Dec: buckets accepted back from quarantine showed as "Moved on: Quarantined" while waiting for a shelf,
	and Kaptumbo's shelved % counted its 2 rejected buckets."""

	def test_accepted_back_from_quarantine_waits_for_a_shelf(self):
		waiting, moved = _run(
			moves=[
				("B2", datetime(2026, 12, 9, 11, 0), "Receiving Quarantined"),
				("B2", datetime(2026, 12, 9, 12, 0), "Quarantine Accept"),
			]
		)
		self.assertIn("B2", waiting)
		self.assertNotIn("B2", moved)

	def test_accepted_back_and_on_a_shelf_is_on_a_shelf(self):
		_waiting, moved = _run(
			on_shelf=["b2"],
			moves=[
				("B2", datetime(2026, 12, 9, 11, 0), "Receiving Quarantined"),
				("B2", datetime(2026, 12, 9, 12, 0), "Quarantine Accept"),
			],
		)
		self.assertEqual(moved["B2"], "On a shelf")

	def test_still_in_quarantine_is_quarantined(self):
		_waiting, moved = _run(moves=[("B2", datetime(2026, 12, 9, 11, 0), "Receiving Quarantined")])
		self.assertEqual(moved["B2"], "Quarantined")

	def test_rejected_is_left_out_of_the_shelved_pct(self):
		rows = [{"bucket": b, "at": AT} for b in ("A1", "B2", "C3")]
		moves = [
			("B2", datetime(2026, 12, 9, 11, 0), "Receiving Quarantined"),
			("B2", datetime(2026, 12, 9, 12, 0), "Quarantine Rejects"),
		]
		moved = []
		with patch.object(
			sp.frappe.db, "sql", side_effect=lambda q, *a, **k: [] if "Shelf Item" in q else list(moves)
		):
			sp._still_waiting(rows, moved)
		self.assertEqual({r["bucket"]: r["moved_as"] for r in moved}, {"B2": "Rejected"})
		rows[0]["minutes"], rows[2]["minutes"] = 5, None
		rows[1]["minutes"] = None
		s = sp._summary(rows, target=30)
		self.assertEqual((s["received"], s["rejected"], s["shelved"], s["shelved_pct"]), (3, 1, 1, 50.0))
