from unittest import TestCase

from upande_packhouse.api.v2.allocation_teams import _farm_list


class TestSummaryFarms(TestCase):
	def test_one_several_or_json_farms(self):
		self.assertEqual(_farm_list("Kapkolia"), ["Kapkolia"])
		self.assertEqual(_farm_list("Kapkolia, Chepsito,Kapkolia"), ["Kapkolia", "Chepsito"])
		self.assertEqual(_farm_list('["Karen", "Kapkolia"]'), ["Karen", "Kapkolia"])
		self.assertEqual(_farm_list(""), [])
		self.assertEqual(_farm_list(None), [])
