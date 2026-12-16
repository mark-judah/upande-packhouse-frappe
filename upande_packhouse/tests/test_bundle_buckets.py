from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from upande_packhouse import bundles
from upande_packhouse.upande_packhouse.page.sales_allocation_v2 import day_allocation as da

KEY = ("B1", "Athena", "42cm")


def _bucket(bucket_id, free, age=3, sales=1):
	return {
		"bucket_id": bucket_id,
		"available_qty": free,
		"stem_length": "42cm",
		"length_status": "exact",
		"is_sales_shelf": sales,
		"age_days": age,
	}


def _item(buckets, line="L1", team="Team A", order="SO-1"):
	return {
		"sales_order": order,
		"sales_order_item": line,
		"item_code": "Athena",
		"conversion_factor": 10,
		"planning_team": team,
		"batches": buckets,
	}


class UnitTestBundleBuckets(UnitTestCase):
	"""A sales-shelf bucket is shared out in whole bundles: a team's last part bucket holds up to its next bundle
	(140 needed of 200 holds 150), another team takes only whole bundles of what is left, a remote bucket goes as
	before."""

	def setUp(self):
		p = patch.object(da.bundles, "bundle_stems", return_value=50)
		p.start()
		self.addCleanup(p.stop)

	def test_rounding(self):
		self.assertEqual(bundles.rounded(140, 50), 150)
		self.assertEqual(bundles.rounded(150, 50), 150)
		self.assertEqual(bundles.over(140, 50), 10)
		self.assertEqual(bundles.over(30, 20), 10)
		self.assertEqual(bundles.rounded(140, 0), 140)

	def test_the_line_keeps_its_stems_the_bucket_holds_the_bundle(self):
		taken = {}
		picks, left = da._fifo_pick(_item([_bucket("B1", 200)]), 140, taken)
		self.assertEqual([(p["bucket_id"], p["qty"]) for p in picks], [("B1", 140)])
		self.assertEqual(left, 0)
		self.assertEqual(taken[KEY], 150)

	def test_full_buckets_first_then_the_last_one_rounded(self):
		taken = {}
		picks, _left = da._fifo_pick(_item([_bucket("B0", 200, age=5), _bucket("B1", 200)]), 340, taken)
		self.assertEqual([(p["bucket_id"], p["qty"]) for p in picks], [("B0", 200), ("B1", 140)])
		self.assertEqual(taken[("B0", "Athena", "42cm")], 200)
		self.assertEqual(taken[KEY], 150)

	def test_another_team_takes_whole_bundles_only(self):
		taken = {}
		da._fifo_pick(_item([_bucket("B1", 190)]), 140, taken)
		# 40 left: less than a bundle, so team B is not offered it
		picks, left = da._fifo_pick(
			_item([_bucket("B1", 190)], line="L2", team="Team B", order="SO-2"), 30, taken
		)
		self.assertEqual(picks, [])
		self.assertEqual(left, 30)

	def test_another_team_gets_a_whole_bundle(self):
		taken = {}
		da._fifo_pick(_item([_bucket("B1", 200)]), 140, taken)
		picks, _left = da._fifo_pick(
			_item([_bucket("B1", 200)], line="L2", team="Team B", order="SO-2"), 30, taken
		)
		self.assertEqual([(p["bucket_id"], p["qty"]) for p in picks], [("B1", 30)])
		self.assertEqual(taken[KEY], 200)

	def test_the_same_team_uses_its_own_part_bundle(self):
		taken = {}
		da._fifo_pick(_item([_bucket("B1", 190)]), 140, taken)
		picks, _left = da._fifo_pick(_item([_bucket("B1", 190)], line="L2"), 30, taken)
		# its 10 held stems plus the 40 left
		self.assertEqual([(p["bucket_id"], p["qty"]) for p in picks], [("B1", 30)])
		self.assertEqual(taken[KEY], 190)

	def test_a_remote_bucket_is_not_rounded(self):
		taken = {}
		da._fifo_pick(_item([_bucket("B1", 200, sales=0)]), 140, taken)
		self.assertEqual(taken[KEY], 140)

	def test_no_bundle_setting_takes_the_stems(self):
		with patch.object(da.bundles, "bundle_stems", return_value=0):
			taken = {}
			da._fifo_pick(_item([_bucket("B1", 200)]), 140, taken)
		self.assertEqual(taken[KEY], 140)

	def test_a_trimmed_pick_gives_back_its_bundle(self):
		taken = {}
		picks, _left = da._fifo_pick(_item([_bucket("B1", 200)]), 140, taken)
		da._bundle_back(taken, picks[0], 100)
		# 40 left on the line: still one bundle held
		self.assertEqual(taken[KEY], 50)


class UnitTestBundleSettings(UnitTestCase):
	def test_the_group_or_the_nearest_above_it(self):
		ps = frappe._dict(
			harvest_item_group_config=[
				frappe._dict(item_group="Standard Roses", stems_per_bundle=50),
				frappe._dict(item_group="Spray Roses", stems_per_bundle=20),
				frappe._dict(item_group="Gypsophilla", stems_per_bundle=0),
			]
		)
		items = {"STD": "Standard Roses - Premium", "SPR": "Spray Roses", "GYP": "Gypsophilla - Regular"}
		parents = {
			"Standard Roses - Premium": "Standard Roses",
			"Standard Roses": "Roses",
			"Gypsophilla - Regular": "Gypsophilla",
			"Gypsophilla": "All Item Groups",
		}

		def cached(doctype, name, field):
			return items.get(name) if doctype == "Item" else parents.get(name)

		frappe.local.ph_bundle_stems = {}
		with (
			patch.object(bundles.frappe, "get_cached_doc", return_value=ps),
			patch.object(bundles.frappe, "get_cached_value", side_effect=cached),
		):
			self.assertEqual(bundles.bundle_stems("STD"), 50)
			self.assertEqual(bundles.bundle_stems("SPR"), 20)
			self.assertEqual(bundles.bundle_stems("GYP"), 0)
		frappe.local.ph_bundle_stems = {}


class UnitTestIssueBundle(UnitTestCase):
	"""The issuer takes the bundle: 140 on the pick list comes off the bucket as 150, never stems another line
	holds."""

	def _round(self, issued, shelf, others=()):
		from upande_packhouse.mobile import api

		with (
			patch.object(bundles, "bundle_stems", return_value=50),
			patch.object(api.frappe.db, "sql", return_value=list(others)),
		):
			api._round_issue_to_bundles("B1", "L1", issued, shelf)
		return issued

	def test_rounded_up_to_the_bundle(self):
		out = self._round(
			{("Athena", "42cm"): 140}, [{"variety": "Athena", "stem_length": "42cm", "stem_qty": 200}]
		)
		self.assertEqual(out[("Athena", "42cm")], 150)

	def test_never_into_another_lines_stems(self):
		out = self._round(
			{("Athena", "42cm"): 140},
			[{"variety": "Athena", "stem_length": "42cm", "stem_qty": 200}],
			others=[("Athena", "42cm", 55)],
		)
		self.assertEqual(out[("Athena", "42cm")], 145)

	def test_the_bucket_end_is_the_cap(self):
		out = self._round(
			{("Athena", "42cm"): 140}, [{"variety": "Athena", "stem_length": "42cm", "stem_qty": 140}]
		)
		self.assertEqual(out[("Athena", "42cm")], 140)
