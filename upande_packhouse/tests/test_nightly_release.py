from unittest import TestCase
from unittest.mock import MagicMock, patch

from upande_packhouse import nightly_release as nr


def _g(so, soi, bucket, reason="delivery_passed", qty=50.0):
	return {
		"sales_order": so,
		"sales_order_item": soi,
		"bucket_id": bucket,
		"stem_length": "50cm",
		"variety": "Ariya",
		"qty": qty,
		"reason": reason,
	}


GROUPS = {
	None: [
		_g("SO-EXP", "soi1", "B1"),
		_g("SO-QB", "soi2", "B2"),
		_g("SO-CAN", "soi3", "B3", reason="order_cancelled"),
		_g("SO-EXP", "", "B4"),
	],
	"transfers": [_g("SO-EXP2", "soi5", "B5", qty=30.0), _g("SO-QB", "soi6", "B6")],
}


class TestNightlyRelease(TestCase):
	def setUp(self):
		self.p = [
			patch(
				"upande_packhouse.api.v2.stock_truth._release_groups",
				side_effect=lambda a, kind=None: ([dict(g) for g in GROUPS[kind]], {}),
			),
			patch("upande_packhouse.api.v2.stock_truth._args", return_value=MagicMock()),
			patch.object(nr, "_quality_b", side_effect=lambda sos: {s for s in sos if s == "SO-QB"}),
			patch.object(nr.frappe, "db", MagicMock()),
			patch.object(nr.frappe, "get_doc", MagicMock()),
			patch.object(nr.frappe, "log_error", MagicMock()),
			patch.object(nr.frappe, "cache", MagicMock()),
		]
		for x in self.p:
			x.start()

	def tearDown(self):
		for x in self.p:
			x.stop()

	def test_every_releasable_export_order_but_quality_b(self):
		# cancelled orders and buckets marked in transit with no order too, not only a reached delivery date
		self.assertEqual([g["bucket_id"] for g in nr.groups_to_release()], ["B1", "B3", "B4"])
		self.assertEqual([g["bucket_id"] for g in nr.groups_to_release("transfers")], ["B5"])

	def test_releases_allocations_and_transfers(self):
		with (
			patch("upande_packhouse.stale_release.release_detached", return_value={"success": True}) as rel,
			patch("upande_packhouse.api.v2.stock_truth._clear_in_transit") as clear,
		):
			out = nr.release_past_delivery()
		self.assertEqual([c.args[1] for c in rel.call_args_list], ["B1", "B3", "B5"])
		self.assertEqual([c.kwargs["transfer"] for c in rel.call_args_list], [False, False, True])
		self.assertEqual(clear.call_args.args[0]["bucket_id"], "B4")
		self.assertEqual(out, {"released": 4, "stems": 180.0, "failed": 0})

	def test_a_failure_rolls_back_and_goes_on(self):
		with (
			patch(
				"upande_packhouse.stale_release.release_detached",
				side_effect=[RuntimeError("locked"), {"success": True}, {"success": True}],
			),
			patch("upande_packhouse.api.v2.stock_truth._clear_in_transit"),
		):
			out = nr.release_past_delivery()
		self.assertEqual(out["released"], 3)
		self.assertEqual(out["failed"], 1)
		nr.frappe.db.rollback.assert_called()


class TestTransferOnItsWay(TestCase):
	"""A stale transfer on a trolley, truck or the road is not released: it arrives, is shelved at the sales farm
	and is released there as a stale allocation."""

	def _row(self, bucket, state):
		import frappe

		return frappe._dict(
			bucket_id=bucket,
			variety="Ariya",
			length="50cm",
			qty=50.0,
			farm="Chepsito",
			sales_order="SO-1",
			sales_order_item="soi-" + bucket,
			customer_name="",
			customer="",
			reason="delivery_passed",
			issued=0,
			state=state,
		)

	def test_on_its_way_is_skipped_waiting_is_released(self):
		from upande_packhouse.api.v2 import stock_truth as st

		rows = [
			self._row("WAIT", "Waiting at the farm"),
			self._row("ROAD", "On the road"),
			self._row("TRUCK", "On a trolley or truck"),
		]
		a = MagicMock(q="", lengths=None)
		with (
			patch.object(st, "_transfer_rows", return_value=rows),
			patch.object(st, "_farm_ok", return_value=True),
			patch.object(st.sv, "_qmatch", return_value=True),
		):
			groups, skipped = st._release_groups(a, kind="transfers")
		self.assertEqual([g["bucket_id"] for g in groups], ["WAIT"])
		self.assertEqual(skipped[st.ON_ITS_WAY_SKIP]["stems"], 100.0)
