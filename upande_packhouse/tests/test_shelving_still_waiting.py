from datetime import datetime
from unittest.mock import patch

from frappe.tests import UnitTestCase

from upande_packhouse.api.v2 import shelving_performance as sp

# Shelving Performance's waiting list = the Quality app's Received Not Shelved: an unshelved receipt stops waiting
# once its bucket is on a shelf (anywhere) or moved on (trucked, quarantined, issued...), its own legs aside.
AT = datetime(2026, 12, 9, 10, 0)


def _waiting(on_shelf=(), moves=()):
	rows = [{"bucket": b, "at": AT} for b in ("A1", "B2", "C3", "D4")]

	def sql(query, *a, **k):
		return [(b,) for b in on_shelf] if "Shelf Item" in query else list(moves)

	with patch.object(sp.frappe.db, "sql", side_effect=sql):
		return [r["bucket"] for r in sp._still_waiting(rows)]


class UnitTestShelvingStillWaiting(UnitTestCase):
	def test_nothing_happened_waits(self):
		self.assertEqual(_waiting(), ["A1", "B2", "C3", "D4"])

	def test_on_a_shelf_anywhere_is_not_waiting(self):
		self.assertEqual(_waiting(on_shelf=["b2"]), ["A1", "C3", "D4"])

	def test_moved_on_is_not_waiting(self):
		self.assertEqual(_waiting(moves=[("C3", datetime(2026, 12, 9, 15, 0))]), ["A1", "B2", "D4"])

	def test_its_own_arrival_legs_do_not_count(self):
		self.assertEqual(_waiting(moves=[("D4", datetime(2026, 12, 9, 10, 0, 30))]), ["A1", "B2", "C3", "D4"])
