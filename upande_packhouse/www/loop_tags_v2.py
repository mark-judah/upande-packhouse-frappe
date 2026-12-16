# Copyright (c) 2026, Upande and contributors
# For license information, please see license.txt
#
# Loop Tags moved into Label Print Manager as its Loop tag tab; the old address opens that tab.

import frappe

no_cache = 1


def get_context(context):
	frappe.local.flags.redirect_location = "/packhouse-dashboard-v2/label-print-manager-v2?t=loop"
	raise frappe.Redirect(302)
