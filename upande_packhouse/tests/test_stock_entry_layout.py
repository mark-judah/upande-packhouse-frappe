"""Stock Entry's form showed the Roses Production fields under Connections: the saved field order left them out,
and Frappe placed them by Insert After behind Connections. layout() writes the full order."""

from frappe.tests import UnitTestCase

from upande_packhouse.stock_entry_layout import layout

STANDARD = [
	"details_tab",
	"posting_date",
	"accounting_dimensions_section",
	"project",
	"other_info_tab",
	"remarks",
	"tab_connections",
]
FIELDS = {
	"farm": ("accounting_dimensions_section", "Link", 1),
	"custom_roses_production": ("farm", "Tab Break", 2),
	"custom_harvest_details": ("custom_roses_production", "Section Break", 3),
	"custom_greenhouse": ("custom_harvest_details", "Link", 4),
	"custom_bucket_id": ("custom_greenhouse", "Link", 5),
	"custom_stem_length": ("custom_bucket_id", "Link", 6),
	"business_unit": ("dimension_col_break", "Link", 7),  # its field is gone
	"custom_milking_session": ("custom_farm", "Select", 8),  # gone too, but listed in the saved order
}


class UnitTestStockEntryLayout(UnitTestCase):
	def test_unlisted_roses_fields_get_their_own_tab_before_connections(self):
		saved = [
			"details_tab",
			"posting_date",
			"custom_milking_session",
			"accounting_dimensions_section",
			"project",
			"other_info_tab",
			"remarks",
			"tab_connections",
		]
		out = layout(saved, FIELDS, STANDARD)
		self.assertEqual(out[-1], "tab_connections")
		at = out.index("custom_roses_production")
		self.assertEqual(
			out[at : at + 5],
			[
				"custom_roses_production",
				"custom_harvest_details",
				"custom_greenhouse",
				"custom_bucket_id",
				"custom_stem_length",
			],
		)
		self.assertEqual(out.index("custom_stem_length") + 1, out.index("tab_connections"))
		# Farm in Accounting Dimensions, Business Unit with it; Milking Session keeps its own place
		self.assertEqual(
			out[
				out.index("accounting_dimensions_section") + 1 : out.index("accounting_dimensions_section")
				+ 3
			],
			["farm", "business_unit"],
		)
		self.assertEqual(out.index("custom_milking_session"), 2)

	def test_fields_listed_after_connections_are_moved_back(self):
		saved = STANDARD + [
			"custom_stem_length",
			"custom_bucket_id",
			"custom_greenhouse",
			"custom_harvest_details",
			"custom_roses_production",
			"farm",
		]
		out = layout(saved, FIELDS, STANDARD)
		self.assertEqual(out[-1], "tab_connections")
		self.assertLess(out.index("custom_roses_production"), out.index("custom_stem_length"))

	def test_a_right_order_is_left_as_it_is(self):
		saved = layout(list(STANDARD), FIELDS, STANDARD)
		self.assertEqual(layout(saved, FIELDS, STANDARD), saved)
