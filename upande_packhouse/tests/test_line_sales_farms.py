from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from upande_packhouse.api.v2.core import region


def _ln(name, parent, team="", so_farm="", opl_farm=""):
	return frappe._dict(name=name, parent=parent, team=team, so_farm=so_farm, opl_farm=opl_farm)


class TestLineSalesFarms(UnitTestCase):
	"""Every page puts an order line on the farm that packs it, as Orders & Workflow does."""

	def _farms(self, lines, plan=None, psf=None):
		with (
			patch(
				"upande_packhouse.api.v2.allocation_teams.team_sales_farms",
				return_value={"Eldama A": "Chepsito", "Team A": "Kapkolia"},
			),
			patch("upande_packhouse.allocation_plan.planned_teams", return_value=plan or {}),
			patch.object(region.frappe.db, "has_column", return_value=bool(psf)),
			patch.object(
				region.frappe,
				"get_all",
				return_value=[
					frappe._dict(name=k, custom_processing_sales_farm=v) for k, v in (psf or {}).items()
				],
			),
		):
			return region.line_sales_farms(lines)

	def test_the_pick_list_team_packs_it(self):
		# a Kapkolia order packed by a Chepsito team is Chepsito's
		self.assertEqual(
			self._farms([_ln("L1", "S1", team="Eldama A", so_farm="Kapkolia")]), {"L1": "Chepsito"}
		)

	def test_then_the_planned_team_then_the_order(self):
		got = self._farms(
			[
				_ln("L1", "S1", so_farm="Chepsito"),
				_ln("L2", "S2", so_farm="Chepsito"),
				_ln("L3", "S3", opl_farm="Torongo"),
			],
			plan={"L1": "Team A"},
		)
		self.assertEqual(got, {"L1": "Kapkolia", "L2": "Chepsito", "L3": "Torongo"})
