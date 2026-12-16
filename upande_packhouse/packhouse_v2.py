# Copyright (c) 2026, Upande and contributors
# For license information, please see license.txt
"""Shared page context for the packhouse v2 www pages (www/*-v2.html).

Every v2 page controller calls `page_context(context, ...)` so the shell
(templates/includes/packhouse_v2/shell_start.html) gets the same data on
every page: CSRF token, company name, the signed-in user and which optional
sidebar entries apply on this site.

CSRF: minting the token at render time makes Frappe inject a valid
`frappe.csrf_token`. Without it a session with no token yet gets
`frappe.csrf_token = "None"` and every POST from the page fails with
"CSRFTokenError: Invalid Request" (see www/variety_tree.py).
"""

import os
from urllib.parse import urlencode

import frappe
from frappe.sessions import get_csrf_token

_PUBLIC = os.path.join(os.path.dirname(__file__), "public")

#: Sidebar, in order: (group, [(page key, label, href, icon), ...]).
#: Page key == the www page name without "-v2"; it marks the active entry. Every page sits under
#: /packhouse-dashboard-v2/ (hooks.website_route_rules map those addresses to the pages).
NAV = [
	(
		"Workflow",
		[
			("packhouse-dashboard", "Orders & Workflow", "/packhouse-dashboard-v2", "layout"),
			("packhouse-production", "Production", "/packhouse-dashboard-v2/packhouse-production-v2", "home"),
			(
				"sales-allocation-planning",
				"Allocation Planning",
				"/packhouse-dashboard-v2/sales-allocation-planning-v2",
				"grid",
			),
			("sales-allocation", "Sales Allocation", "/packhouse-dashboard-v2/sales-allocation-v2", "split"),
			("scheduler", "Scheduler", "/packhouse-dashboard-v2/scheduler-v2", "calendar"),
			(
				"remote-transfer",
				"Remote Transfers",
				"/packhouse-dashboard-v2/remote-transfer-v2?tab=logistics",
				"truck",
			),
			("packing-insights", "Packing Insights", "/packhouse-dashboard-v2/packing-insights-v2", "eye"),
		],
	),
	(
		"Tracking",
		[
			("cold-room", "Cold Room", "/packhouse-dashboard-v2/cold-room-v2", "snow"),
			("packhouse-discards", "Discards", "/packhouse-dashboard-v2/packhouse-discards-v2", "trash"),
			("packhouse-downgrades", "Downgrades", "/packhouse-dashboard-v2/packhouse-downgrades-v2", "down"),
			("stock-take", "Stock Take", "/packhouse-dashboard-v2/stock-take-v2", "clipboard"),
			("bucket-count", "Bucket Count", "/packhouse-dashboard-v2/bucket-count-v2", "cube"),
			(
				"shelving-performance",
				"Shelving Performance",
				"/packhouse-dashboard-v2/shelving-performance-v2",
				"snow",
			),
			("bucket-journey", "Bucket Journey", "/packhouse-dashboard-v2/bucket-journey-v2", "route"),
		],
	),
	(
		"Stock & Orders",
		[
			("order-analysis", "Order Analysis", "/packhouse-dashboard-v2/order-analysis-v2", "chart"),
			(
				"production-vs-sales",
				"Production vs Sales",
				"/packhouse-dashboard-v2/production-vs-sales-v2",
				"chart",
			),
			("stock-visibility", "Stock Visibility", "/packhouse-dashboard-v2/stock-visibility-v2", "cube"),
			("avails", "Avails", "/packhouse-dashboard-v2/avails-v2", "layers"),
			("stem-movement", "Stem Movement", "/packhouse-dashboard-v2/stem-movement-v2", "chart"),
			("order-fulfilment", "Order Fulfilment", "/packhouse-dashboard-v2/order-fulfilment-v2", "check"),
			("biflorica-orders", "Biflorica Orders", "/packhouse-dashboard-v2/biflorica-orders-v2", "bag"),
			("floriday-orders", "Floriday Orders", "/packhouse-dashboard-v2/floriday-orders-v2", "flower"),
			("sales-order", "Sales Order", "/packhouse-dashboard-v2/sales-order-v2", "clipboard"),
			("sales-settings", "Sales Settings", "/packhouse-dashboard-v2/sales-settings-v2", "gear"),
		],
	),
	(
		"Tools",
		[
			(
				"label-print-manager",
				"Label Print Manager",
				"/packhouse-dashboard-v2/label-print-manager-v2",
				"doc",
			),
		],
	),
	(
		"Reference",
		[
			("variety-tree", "Variety Tree", "/packhouse-dashboard-v2/variety-tree-v2", "tree"),
			("price-lists", "Price Lists", "/packhouse-dashboard-v2/price-lists-v2", "dollar"),
			("specifications", "Specifications", "/packhouse-dashboard-v2/specifications-v2", "doc"),
		],
	),
]

#: Entries that only apply when another app is installed.
REQUIRES_APP = {
	"biflorica-orders": "ecommerce_integration",
	"floriday-orders": "ecommerce_integration",
}


def page_context(context, active_page, title, section=None):
	"""Fill the context every v2 page's shell needs. Returns context.

	Signed-out visitors are sent to the login page and brought back here
	afterwards: every page reads whitelisted methods a Guest can't call.
	"""
	if frappe.session.user == "Guest":
		path = frappe.request.full_path if frappe.request else "/" + active_page + "-v2"
		frappe.local.flags.redirect_location = "/login?" + urlencode({"redirect-to": path.rstrip("?")})
		raise frappe.Redirect(302)
	context.no_cache = 1
	context.csrf_token = get_csrf_token()
	context.ph_active = active_page
	context.ph_title = title
	context.ph_section = section or _section_of(active_page)
	user = frappe.session.user if frappe.session else "Guest"
	full = frappe.utils.get_fullname(user) if user and user != "Guest" else ""
	context.ph_user = user
	context.ph_user_name = full or (user or "").split("@")[0]
	context.ph_company = frappe.db.get_single_value("Global Defaults", "default_company") or "Upande"
	installed = set(frappe.get_installed_apps())
	context.ph_nav = [
		(group, [i for i in items if REQUIRES_APP.get(i[0]) in (None, *installed)]) for group, items in NAV
	]
	context.ph_v = _asset_version()
	# the site filter's sites: the sales farms of Production Settings and their farms (PH.REGIONS)
	from upande_packhouse.api.v2.core import region

	context.ph_regions = region.sites()
	return context


def _asset_version():
	"""Cache-buster for the shared css/js: changes whenever either file changes."""
	try:
		return str(
			int(
				max(
					os.path.getmtime(os.path.join(_PUBLIC, "css", "packhouse-v2.css")),
					os.path.getmtime(os.path.join(_PUBLIC, "js", "packhouse-v2.js")),
				)
			)
		)
	except OSError:
		return "1"


def _section_of(active_page):
	for group, items in NAV:
		if any(i[0] == active_page for i in items):
			return group
	return "Packhouse"
