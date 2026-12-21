import frappe
from frappe.tests import UnitTestCase

from upande_packhouse.mobile import api

# The Scheduler's readiness: each order's buckets by place and its stage, on Issuing's own rules
# (_not_here_yet, Progressive Issuing's box readiness). Pure: no database.

HUB = "Kapkolia"


def _row(bucket, box=1, farm=HUB, **flags):
	return frappe._dict(
		name=f"{bucket}-{box}", bucket=bucket, custom_box_id=box, farm=farm, **{"issued": 0, **flags}
	)


class UnitTestSchedulerReadiness(UnitTestCase):
	def test_each_place_counts_a_bucket_once(self):
		rows = [
			_row("A", 1, shelved=1),
			_row("A", 2, shelved=1),  # one bucket across two boxes
			_row("B", farm="Chepsito", awaiting_transfer=1),
			_row("C", farm="Chepsito", loaded_in_trolley=1),
			_row("D", farm="Chepsito", in_transit=1, awaiting_transfer=1),
			_row("E", farm="Chepsito", in_transit=1, arrived_at="2026-12-16 08:00:00"),
			_row("F", issued=1),
			_row("G", farm="Chepsito", not_found=1),
		]
		r = api._scheduler_readiness(rows, HUB, submitted=False)
		self.assertEqual(
			r["buckets"],
			{"farm": 1, "trolley": 1, "transit": 1, "arrived": 1, "here": 1, "issued": 1, "not_found": 1},
		)
		self.assertEqual((r["total"], r["at_sales_farm"]), (7, 2))

	def test_a_bucket_picked_at_a_remote_farm_is_not_at_the_sales_farm(self):
		# no transfer flag, but its store is Chepsito's and it is not shelved here: Issuing waits for it
		r = api._scheduler_readiness([_row("A", farm="Chepsito")], HUB, submitted=True)
		self.assertEqual(r["buckets"]["farm"], 1)
		self.assertEqual((r["stage"], r["ready"]), ("farm", False))

	def test_a_draft_is_ready_only_when_progressive_issuing_has_it_open(self):
		rows = [_row("A", 1, shelved=1), _row("B", 2, farm="Chepsito", in_transit=1)]
		closed = {"ready": 1, "total": 2, "open": False, "start_from": 2}
		r = api._scheduler_readiness(rows, HUB, submitted=False, progress=closed)
		self.assertEqual((r["stage"], r["ready"]), ("transit", False))
		self.assertEqual(r["boxes"], {"ready": 1, "total": 2, "open": False})

		r = api._scheduler_readiness(rows, HUB, submitted=False, progress={**closed, "open": True})
		self.assertEqual((r["stage"], r["ready"]), ("sales_farm", True))

	def test_a_draft_without_progressive_issuing_waits(self):
		r = api._scheduler_readiness([_row("A", shelved=1)], HUB, submitted=False)
		self.assertEqual((r["stage"], r["ready"], r["boxes"]), ("sales_farm", False, None))

	def test_submitted_order_on_the_shelf_is_ready(self):
		r = api._scheduler_readiness([_row("A", shelved=1), _row("B", issued=1)], HUB, submitted=True)
		self.assertEqual((r["stage"], r["ready"], r["at_sales_farm"]), ("sales_farm", True, 2))

	def test_stage_is_issued_once_every_found_bucket_is(self):
		rows = [_row("A", issued=1), _row("B", farm="Chepsito", not_found=1)]
		r = api._scheduler_readiness(rows, HUB, submitted=True)
		self.assertEqual((r["stage"], r["ready"]), ("issued", False))

	def test_waiting_at_a_farm_outranks_on_the_road(self):
		rows = [_row("A", farm="Chepsito", awaiting_transfer=1), _row("B", farm="Chepsito", in_transit=1)]
		self.assertEqual(api._scheduler_readiness(rows, HUB, submitted=False)["stage"], "farm")
		self.assertEqual(api._scheduler_readiness([], HUB, submitted=False)["stage"], "")


class UnitTestFlaggedAwaitingAtItsOwnHub(UnitTestCase):
	"""20 Dec, Chepsito: a Chepsito team's pick list (allocated at Kapkolia) had Chepsito's own buckets flagged
	awaiting_transfer, so Issuing at Chepsito said "waiting for transfer from Chepsito" and refused them."""

	def test_flagged_at_the_farm_that_packs_it_is_here(self):
		self.assertFalse(api._not_here_yet(_row("A", farm="Chepsito", awaiting_transfer=1), "Chepsito"))

	def test_flagged_at_another_farm_still_waits(self):
		self.assertTrue(api._not_here_yet(_row("A", farm="Chepsito", awaiting_transfer=1), HUB))

	def test_no_farm_on_the_row_goes_by_its_flag(self):
		self.assertTrue(api._not_here_yet(_row("A", farm="", awaiting_transfer=1), HUB))
		self.assertFalse(api._not_here_yet(_row("A", farm=""), HUB))

	def test_no_sales_farm_known_goes_by_its_flag(self):
		self.assertTrue(api._not_here_yet(_row("A", farm="Chepsito", awaiting_transfer=1), None))
