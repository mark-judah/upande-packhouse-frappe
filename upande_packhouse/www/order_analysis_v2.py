# Copyright (c) 2026, Upande and contributors
# For license information, please see license.txt
#
# Order Analysis v2 (www/order-analysis-v2.html): demand per variety and stem length against the shelves, the plan
# and the pick lists, served by api/v2/order_analysis.py (get_order_analysis).

from upande_packhouse.packhouse_v2 import page_context

no_cache = 1


def get_context(context):
	page_context(context, "order-analysis", "Order Analysis")
	# the full width of the screen: the stage tiles and the variety pivot use it
	context.ph_wide = 1
	return context
