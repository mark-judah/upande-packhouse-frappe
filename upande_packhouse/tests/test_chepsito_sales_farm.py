from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from upande_packhouse import stock_movement as sm

# 21 Dec: Chepsito packs its own team's orders, but its issues were booked out of Kapkolia Graded Sold into Kapkolia
# Packhouse Store (its mapping row sent everything to Kapkolia). With Chepsito's own row (like Karen's), a pick list
# is sold into and issued from the stores of the farm that packs it, whatever farm its buckets came from.


def _row(farm, transfer_to=None, sales=None):
	sales = sales or farm
	return {
		"source_warehouse": f"{farm} Receiving Cold Store - KR",
		"transfer_to": transfer_to,
		"delivery_warehouse": f"{sales} Graded Sold - KR",
		"packhouse": f"{sales} Packhouse Store - KR",
		"dispatch_cold_store": f"{sales} Dispatch Cold Room - KR",
		"delivery_truck": "Delivery Truck - KR",
	}


KAP = "Kapkolia Receiving Cold Store - KR"
MAPPING = {
	r["source_warehouse"]: r
	for r in [
		_row("Kapkolia"),
		_row("Chepsito"),
		_row("Simotwo", transfer_to=KAP, sales="Kapkolia"),
	]
}


def _route(farm, to_farm):
	with (
		patch.object(sm, "load_mapping", return_value=MAPPING),
		patch.object(sm, "_warehouse_farms", side_effect=lambda whs: {w: w.split(" ")[0] for w in whs}),
	):
		return [
			(h["stage"], h["to"])
			for h in sm.resolve_route(f"{farm} Receiving Cold Store - KR", "Roses", to_farm=to_farm)
		]


class UnitTestChepsitoSalesFarm(UnitTestCase):
	def test_chepsito_bucket_packed_at_chepsito_stays_in_chepsito_stores(self):
		self.assertEqual(_route("Chepsito", "Chepsito"), [("Sold", "Chepsito Graded Sold - KR")])

	def test_chepsito_bucket_packed_at_kapkolia_is_trucked_there(self):
		self.assertEqual(
			_route("Chepsito", "Kapkolia"),
			[("Arrival", KAP), ("Sold", "Kapkolia Graded Sold - KR")],
		)

	def test_kapkolia_bucket_packed_at_chepsito_is_trucked_to_chepsito(self):
		self.assertEqual(
			_route("Kapkolia", "Chepsito"),
			[("Arrival", "Chepsito Receiving Cold Store - KR"), ("Sold", "Chepsito Graded Sold - KR")],
		)

	def test_remote_farm_bucket_goes_to_the_farm_that_packs_it(self):
		self.assertEqual(
			_route("Simotwo", "Chepsito"),
			[("Arrival", "Chepsito Receiving Cold Store - KR"), ("Sold", "Chepsito Graded Sold - KR")],
		)
		self.assertEqual(
			_route("Simotwo", "Kapkolia"), [("Arrival", KAP), ("Sold", "Kapkolia Graded Sold - KR")]
		)

	def test_the_sale_move_carries_the_packing_farm(self):
		captured = {}

		def plan(rows, bu, **k):
			captured["rows"] = rows
			return [], []

		with (
			patch(
				"upande_packhouse.api.remote_transfer.transfer_scheduling.opl_hub", return_value="Chepsito"
			),
			patch.object(sm, "holding_warehouse", return_value="Chepsito Receiving Cold Store - KR"),
			patch.object(sm, "needs_transfer", return_value=False),
			patch.object(sm, "plan_moves", side_effect=plan),
			patch.object(sm, "post_plans", return_value=[]),
		):
			sm.move_allocation_to_sold(
				[{"bucket_id": "B1", "item_code": "Moonwalk", "qty": 200, "sales_order_item": "soi"}],
				"Roses",
				opl="OPL-1",
			)
		self.assertEqual(captured["rows"][0]["to_farm"], "Chepsito")

	def test_packing_farm_is_the_pick_lists_hub(self):
		with patch(
			"upande_packhouse.api.remote_transfer.transfer_scheduling.opl_hubs",
			return_value={"OPL-1": "Chepsito"},
		):
			self.assertEqual(sm.packing_farm("OPL-1"), "Chepsito")
		self.assertIsNone(sm.packing_farm(None))
