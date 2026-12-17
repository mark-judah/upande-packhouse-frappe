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

	def test_only_export_orders_past_delivery(self):
		self.assertEqual([g["bucket_id"] for g in nr.groups_to_release()], ["B1"])
		self.assertEqual([g["bucket_id"] for g in nr.groups_to_release("transfers")], ["B5"])

	def test_releases_allocations_and_transfers(self):
		with patch("upande_packhouse.stale_release.release_detached", return_value={"success": True}) as rel:
			out = nr.release_past_delivery()
		self.assertEqual([c.args[1] for c in rel.call_args_list], ["B1", "B5"])
		self.assertEqual([c.kwargs["transfer"] for c in rel.call_args_list], [False, True])
		self.assertEqual(out, {"released": 2, "stems": 80.0, "failed": 0})

	def test_a_failure_rolls_back_and_goes_on(self):
		with patch(
			"upande_packhouse.stale_release.release_detached",
			side_effect=[RuntimeError("locked"), {"success": True}],
		):
			out = nr.release_past_delivery()
		self.assertEqual(out["released"], 1)
		self.assertEqual(out["failed"], 1)
		nr.frappe.db.rollback.assert_called()
