from unittest.mock import patch

from frappe.tests import UnitTestCase

from upande_packhouse.api import packing_quality as pq

# Several issued buckets of one order with the same quality issue: each whole bucket is
# reported in turn with its own best replacement. The single-bucket report is mocked.


def _options(best):
	def fn(opl_name, bucket, sale_order_item, stems=None, limit=20, farm=None):
		cand = best.get(bucket)
		return {"success": True, "sales_farm_candidates": [{"new_bucket": cand}] if cand else []}

	return fn


class TestBulkQualityIssues(UnitTestCase):
	def test_each_bucket_gets_its_own_best_replacement_in_turn(self):
		calls = []

		def report(
			opl, bucket, soi, defect, scope="bucket", stems=None, new_bucket_id=None, notes=None, farm=None
		):
			calls.append((bucket, soi, scope, new_bucket_id, farm))
			return {"success": True, "new_bucket": new_bucket_id, "message": "ok " + bucket}

		with (
			patch.object(pq, "quality_replacement_options", side_effect=_options({"B1": "R1", "B2": "R2"})),
			patch.object(pq, "report_packing_quality_issue", side_effect=report),
		):
			res = pq.report_packing_quality_issues(
				"OPL-1",
				'[{"bucket": "B1", "sale_order_item": "L1"}, {"bucket": "B2", "sale_order_item": "L2"},'
				' {"bucket": "B1", "sale_order_item": "L1"}]',
				"Botrytis",
				farm="Kapkolia",
			)
		self.assertEqual(
			calls, [("B1", "L1", "bucket", "R1", "Kapkolia"), ("B2", "L2", "bucket", "R2", "Kapkolia")]
		)
		self.assertTrue(res["success"])
		self.assertEqual((res["reported"], res["replaced"], res["failed"]), (2, 2, 0))

	def test_bucket_with_no_replacement_is_still_rejected(self):
		with (
			patch.object(pq, "quality_replacement_options", side_effect=_options({})),
			patch.object(
				pq,
				"report_packing_quality_issue",
				return_value={"success": True, "new_bucket": None, "message": "rejected"},
			) as report,
		):
			res = pq.report_packing_quality_issues(
				"OPL-1", [{"bucket": "B1", "sale_order_item": "L1"}], "Thrips"
			)
		self.assertIsNone(report.call_args.kwargs["new_bucket_id"])
		self.assertEqual((res["reported"], res["replaced"]), (1, 0))

	def test_one_failure_does_not_stop_the_rest(self):
		results = iter([{"success": False, "message": "gone"}, {"success": True, "new_bucket": "R2"}])
		with (
			patch.object(pq, "quality_replacement_options", side_effect=_options({"B1": "R1", "B2": "R2"})),
			patch.object(pq, "report_packing_quality_issue", side_effect=lambda *a, **k: next(results)),
		):
			res = pq.report_packing_quality_issues(
				"OPL-1",
				[{"bucket": "B1", "sale_order_item": "L1"}, {"bucket": "B2", "sale_order_item": "L2"}],
				"Mildew",
			)
		self.assertTrue(res["success"])
		self.assertEqual((res["reported"], res["failed"]), (1, 1))

	def test_needs_buckets_and_defect(self):
		self.assertFalse(pq.report_packing_quality_issues("OPL-1", [], "Thrips")["success"])
		self.assertFalse(
			pq.report_packing_quality_issues("OPL-1", [{"bucket": "B1", "sale_order_item": "L1"}], " ")[
				"success"
			]
		)
