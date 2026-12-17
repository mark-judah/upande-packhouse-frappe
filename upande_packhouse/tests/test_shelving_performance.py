"""A receipt is matched to its bucket's first shelving in the same cold room, within its own cycle."""

from datetime import datetime, timedelta
from unittest import TestCase

from frappe import _dict

from upande_packhouse.api.v2 import shelving_performance as sp

T0 = datetime(2026, 11, 3, 8, 0)


def receipt(bucket, farm, at):
	return {"bucket": bucket, "farm": farm, "at": at, "source": "Receiving", "stems": 100}


def shelving(bucket, farm, at, by="a@x.com"):
	return _dict(bucket_id=bucket, farm=farm, shelved_on=at, shelved_by=by, stem_qty=100)


class TestShelvingMatch(TestCase):
	def test_first_shelving_in_the_same_cold_room(self):
		r = receipt("B1", "Kapkolia", T0)
		sp._match(
			[r],
			[
				shelving("b1", "Simotwo", T0 + timedelta(minutes=5)),
				shelving("B1", "Kapkolia", T0 + timedelta(minutes=40)),
				shelving("B1", "Kapkolia", T0 + timedelta(hours=5)),
			],
		)
		self.assertEqual(r["minutes"], 40)

	def test_shelved_before_its_truck_arrival_was_posted(self):
		# Q5ZWOC: received at Torongo, shelved at Kapkolia 09:59, its arrival leg posted only at the issue, 11:31
		origin = receipt("Q5ZWOC", "Torongo", T0)
		arrival = dict(
			receipt("Q5ZWOC", "Kapkolia", T0 + timedelta(hours=3, minutes=31)), source="Remote Transfers"
		)
		sp._match([origin, arrival], [shelving("Q5ZWOC", "Kapkolia", T0 + timedelta(hours=1, minutes=59))])
		self.assertIsNotNone(arrival["shelving"])
		self.assertEqual(arrival["minutes"], 0)

	def test_a_truck_arrival_whose_origin_receipt_is_out_of_range(self):
		arrival = dict(receipt("Q5ZWOC", "Kapkolia", T0 + timedelta(hours=3)), source="Remote Transfers")
		sp._match([arrival], [shelving("Q5ZWOC", "Kapkolia", T0 + timedelta(hours=1))])
		self.assertEqual(arrival["minutes"], 0)

	def test_never_a_shelving_from_before_its_previous_receipt(self):
		first = receipt("B1", "Kapkolia", T0)
		second = receipt("B1", "Kapkolia", T0 + timedelta(days=1))
		sp._match([first, second], [shelving("B1", "Kapkolia", T0 - timedelta(hours=2))])
		self.assertIsNone(second["shelving"])

	def test_scan_just_before_the_receipt_counts_as_on_time(self):
		r = receipt("B1", "Kapkolia", T0)
		sp._match([r], [shelving("B1", "Kapkolia", T0 - timedelta(minutes=10))])
		self.assertEqual(r["minutes"], 0)

	def test_a_reused_bucket_is_not_shelved_by_its_next_harvest(self):
		first, second = receipt("B1", "Chepsito", T0), receipt("B1", "Chepsito", T0 + timedelta(days=1))
		sp._match([first, second], [shelving("B1", "Chepsito", T0 + timedelta(days=1, minutes=20))])
		self.assertIsNone(first["shelving"])
		self.assertEqual(second["minutes"], 20)

	def test_nothing_after_three_days(self):
		r = receipt("B1", "Karen", T0)
		sp._match([r], [shelving("B1", "Karen", T0 + timedelta(days=4))])
		self.assertIsNone(r["minutes"])

	def test_summary(self):
		rs = [{"minutes": 30}, {"minutes": 200}, {"minutes": None}, {"minutes": 90}]
		s = sp._summary(rs, 120)
		self.assertEqual((s["received"], s["shelved"], s["on_time"]), (4, 3, 2))
		self.assertEqual((s["shelved_pct"], s["on_time_pct"], s["median_minutes"]), (75.0, 50.0, 90))


class TestShelvedAtAnotherFarm(TestCase):
	"""Received at one farm, carried to another and shelved there: shelved, not waiting, and where it went."""

	def test_shelved_at_another_farm_counts_as_shelved(self):
		r = receipt("B1", "Kapkolia", T0)
		sp._match([r], [], [shelving("B1", "Chepsito", T0 + timedelta(hours=3))])
		self.assertIsNotNone(r["shelving"])
		self.assertEqual(r["shelved_at"], "Chepsito")
		# the time it took includes the trip: not timed against the farm that received it
		self.assertIsNone(r["minutes"])

	def test_its_own_shelf_wins(self):
		r = receipt("B1", "Kapkolia", T0)
		sp._match(
			[r],
			[shelving("B1", "Kapkolia", T0 + timedelta(hours=2))],
			[
				shelving("B1", "Chepsito", T0 + timedelta(hours=1)),
				shelving("B1", "Kapkolia", T0 + timedelta(hours=2)),
			],
		)
		self.assertIsNone(r["shelved_at"])
		self.assertEqual(r["minutes"], 120)

	def test_not_by_the_buckets_next_harvest(self):
		first, second = receipt("B1", "Kapkolia", T0), receipt("B1", "Chepsito", T0 + timedelta(days=1))
		sp._match([first, second], [], [shelving("B1", "Chepsito", T0 + timedelta(days=1, minutes=20))])
		self.assertIsNone(first["shelving"])

	def test_summary_counts_it_shelved_and_leaves_it_out_of_on_time(self):
		rs = [{"minutes": 30}, {"minutes": None, "shelved_at": "Chepsito"}, {"minutes": None}]
		s = sp._summary(rs, 120)
		self.assertEqual((s["shelved"], s["shelved_elsewhere"], s["on_time"]), (2, 1, 1))
		self.assertEqual(s["on_time_pct"], 50.0)
		self.assertEqual(sp._shelved_at([{"shelved_at": "Chepsito"}, {"shelved_at": None}]), {"Chepsito": 1})
