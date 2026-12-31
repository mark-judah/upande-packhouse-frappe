app_name = "upande_packhouse"
app_title = "Upande Packhouse"
app_publisher = "Upande"
app_description = "Upande Packhouse Customizations"
app_email = "dev@upande.com"
app_license = "mit"

# Apps
# ------------------

# Hard dependencies. Every Link below resolves to a doctype these apps own, and
# frappe validates Link options when it syncs this app's doctypes/customizations
# — so a site without them cannot install upande_packhouse at all:
#   upande_core -> Farm (24 fields), Business Unit (5)
# Cut Stage (2 fields) is deliberately NOT listed: upande_agriculture owns it,
# but agriculture Links Stock Entry.custom_bucket_id at Bucket QR Code, which
# THIS app owns — so agriculture must install after packhouse and cannot be a
# required_app. The before_install hook plants the doctype instead; see
# install.ensure_cut_stage_doctype.
required_apps = ["upande_core"]

# Each item in the list will be shown as an app in the apps page
# add_to_apps_screen = [
# 	{
# 		"name": "upande_packhouse",
# 		"logo": "/assets/upande_packhouse/logo.png",
# 		"title": "Upande Packhouse",
# 		"route": "/upande_packhouse",
# 		"has_permission": "upande_packhouse.api.permission.has_app_permission"
# 	}
# ]

# Includes in <head>
# ------------------

# include js, css files in header of desk.html
# app_include_css = "/assets/upande_packhouse/css/upande_packhouse.css"
# app_include_js = "/assets/upande_packhouse/js/upande_packhouse.js"

# include js, css files in header of web template
# web_include_css = "/assets/upande_packhouse/css/upande_packhouse.css"
# web_include_js = "/assets/upande_packhouse/js/upande_packhouse.js"

# include custom scss in every website theme (without file extension ".scss")
# website_theme_scss = "upande_packhouse/public/scss/website"

# include js, css files in header of web form
# webform_include_js = {"doctype": "public/js/doctype.js"}
# webform_include_css = {"doctype": "public/css/doctype.css"}

# include js in page
# page_js = {"page" : "public/js/file.js"}

# include js in doctype views
doctype_js = {
	# Roses Packhouse tab (Sales Order repeats only): the full schedule against the
	# delivery date, and the reminder email preview / test.
	"Auto Repeat": "public/js/auto_repeat.js",
	# Sales Order client-side automation — the manual-entry business_unit/farm
	# -> accounting-dimension sync, box math (packrate x boxes -> qty/UOM), the
	# Total Boxes/Total Stems order summary, the mixed-box wizard, spec
	# autofill, the Consignee/Shipping Agent/Delivery Point pickers, and Roses
	# warehouse routing. Kept as separate files by concern rather than one
	# bundle; all load together for every Sales Order form. Was previously a
	# set of DB-only Client Script records (not in git) — ported here so it
	# ships with the app instead of living only on one site's database.
	"Sales Order": [
		"public/js/sales_order/accounting_dimension_sync.js",
		# Update Items on a submitted order: its Specifications and every item field
		"public/js/sales_order/update_items.js",
		"public/js/sales_order/box_math.js",
		"public/js/sales_order/mixed_box_wizard.js",
		# mixed_box_uom_fix.js removed 2026-09-22: a superseded 2026-09-04
		# workaround ("force every mixed-box row's uom to Stems") that
		# mixed_box_wizard.js's own 2026-09-19 fix (commit e56c93b) made
		# obsolete -- the wizard now validates each item's real Sales UOM
		# up front instead of overriding it downstream. This file kept
		# running anyway (its DB-only Client Script twin was disabled, but
		# nobody removed this git-tracked copy), silently reverting the
		# wizard's correct "Bunch (N)" UOM back to "Stems" on every save --
		# confirmed live via Playwright against kaitet.local: the wizard
		# produced the right UOM, this file then flipped it back, and
		# sales_order_engine.py's "Wrong Bunch Size" gate (added the same
		# day) correctly rejected the corrupted save. Root cause of the
		# recurring "Size (Bunch (N)) invalid for <variety>" packing error.
		# Loaded before spec_autofill.js: defines window.upande_open_spec_fill_dialog,
		# the shared "Fill Order from Spec" dialog also used, unmodified, by the
		# Sales Order dashboard (www/sales-order.html, via a plain <script src>) --
		# one implementation, so Desk and the dashboard can't drift apart again.
		"public/js/sales_order/spec_fill_dialog.js",
		"public/js/sales_order/spec_autofill.js",
		"public/js/sales_order/pickers.js",
		"public/js/sales_order/warehouse_routing.js",
		"public/js/sales_order/misc_autopopulate.js",
		"public/js/sales_order/quick_links.js",
	],
}
# doctype_list_js = {"doctype" : "public/js/doctype_list.js"}
# doctype_tree_js = {"doctype" : "public/js/doctype_tree.js"}
# doctype_calendar_js = {"doctype" : "public/js/doctype_calendar.js"}

# Svg Icons
# ------------------
# include app icons in desk
# app_include_icons = "upande_packhouse/public/icons.svg"

# Home Pages
# ----------

website_route_rules = [
	# Remote Transfers is one page (www/remote-transfer.html); each tab has its own address.
	{"from_route": "/remote-transfer", "to_route": "remote-transfer"},
	{"from_route": "/remote-transfer/truck-routes", "to_route": "remote-transfer"},
	{"from_route": "/remote-transfer/scheduler", "to_route": "remote-transfer"},
	{"from_route": "/remote-transfer/transfer-scheduling", "to_route": "remote-transfer"},
	{"from_route": "/remote-transfer/bucket-logistics", "to_route": "remote-transfer"},
	{"from_route": "/remote-transfer/bucket-analytics", "to_route": "remote-transfer"},
	{"from_route": "/remote-transfer/bucket-journey", "to_route": "remote-transfer"},
	# Its old addresses: the page redirects them to /remote-transfer/<tab>.
	{"from_route": "/remote-transfers", "to_route": "remote-transfer"},
	{"from_route": "/remote-transfers/truck-routes", "to_route": "remote-transfer"},
	{"from_route": "/remote-transfers/scheduler", "to_route": "remote-transfer"},
	{"from_route": "/remote-transfers/transfer-scheduling", "to_route": "remote-transfer"},
	{"from_route": "/remote-transfers/bucket-logistics", "to_route": "remote-transfer"},
	{"from_route": "/remote-transfers/bucket-journey", "to_route": "remote-transfer"},
	# The packhouse v2 pages live under Orders & Workflow: /packhouse-dashboard-v2/<page>.
	{"from_route": "/packhouse-dashboard-v2/packing-insights-v2", "to_route": "packing-insights-v2"},
	{"from_route": "/packhouse-dashboard-v2/order-analysis-v2", "to_route": "order-analysis-v2"},
	{
		"from_route": "/packhouse-dashboard-v2/sales-allocation-planning-v2",
		"to_route": "sales-allocation-planning-v2",
	},
	{"from_route": "/packhouse-dashboard-v2/sales-allocation-v2", "to_route": "sales-allocation-v2"},
	{"from_route": "/packhouse-dashboard-v2/packhouse-production-v2", "to_route": "packhouse-production-v2"},
	{"from_route": "/packhouse-dashboard-v2/remote-transfer-v2", "to_route": "remote-transfer-v2"},
	{"from_route": "/packhouse-dashboard-v2/scheduler-v2", "to_route": "scheduler-v2"},
	{"from_route": "/packhouse-dashboard-v2/cold-room-v2", "to_route": "cold-room-v2"},
	{"from_route": "/packhouse-dashboard-v2/packhouse-discards-v2", "to_route": "packhouse-discards-v2"},
	{"from_route": "/packhouse-dashboard-v2/packhouse-downgrades-v2", "to_route": "packhouse-downgrades-v2"},
	{"from_route": "/packhouse-dashboard-v2/stock-take-v2", "to_route": "stock-take-v2"},
	{"from_route": "/packhouse-dashboard-v2/bucket-count-v2", "to_route": "bucket-count-v2"},
	{"from_route": "/packhouse-dashboard-v2/production-vs-sales-v2", "to_route": "production-vs-sales-v2"},
	{"from_route": "/packhouse-dashboard-v2/shelving-performance-v2", "to_route": "shelving-performance-v2"},
	{"from_route": "/packhouse-dashboard-v2/bucket-journey-v2", "to_route": "bucket-journey-v2"},
	{"from_route": "/packhouse-dashboard-v2/stock-visibility-v2", "to_route": "stock-visibility-v2"},
	{"from_route": "/packhouse-dashboard-v2/avails-v2", "to_route": "avails-v2"},
	{"from_route": "/packhouse-dashboard-v2/stem-movement-v2", "to_route": "stem-movement-v2"},
	{"from_route": "/packhouse-dashboard-v2/order-fulfilment-v2", "to_route": "order-fulfilment-v2"},
	{"from_route": "/packhouse-dashboard-v2/biflorica-orders-v2", "to_route": "biflorica-orders-v2"},
	{"from_route": "/packhouse-dashboard-v2/floriday-orders-v2", "to_route": "floriday-orders-v2"},
	{"from_route": "/packhouse-dashboard-v2/sales-order-v2", "to_route": "sales-order-v2"},
	{"from_route": "/packhouse-dashboard-v2/sales-settings-v2", "to_route": "sales-settings-v2"},
	{"from_route": "/packhouse-dashboard-v2/label-print-manager-v2", "to_route": "label-print-manager-v2"},
	{"from_route": "/packhouse-dashboard-v2/loop-tags-v2", "to_route": "loop-tags-v2"},
	{"from_route": "/packhouse-dashboard-v2/variety-tree-v2", "to_route": "variety-tree-v2"},
	{"from_route": "/packhouse-dashboard-v2/price-lists-v2", "to_route": "price-lists-v2"},
	{
		"from_route": "/packhouse-dashboard-v2/new-customer-price-list-v2",
		"to_route": "new-customer-price-list-v2",
	},
	{"from_route": "/packhouse-dashboard-v2/specifications-v2", "to_route": "specifications-v2"},
]

# application home page (will override Website Settings)
# home_page = "login"

# website user home page (by Role)
# role_home_page = {
# 	"Role": "home_page"
# }

# Generators
# ----------

# automatically create page for each record of this doctype
# website_generators = ["Web Page"]

# Jinja
# ----------

# add methods and filters to jinja environment
# standing_summary(doc): the figures and dates the standing-order email prints.
jinja = {
	"methods": "upande_packhouse.jinja_methods",
}

# Installation
# ------------

# Runs BEFORE doctypes/customizations sync -- it plants the `Cut Stage` master
# that Sales Order Item.custom_cut_stage and Specifications.cut_stage Link at.
# upande_agriculture owns that doctype but installs after this app (it Links at
# our Bucket QR Code), so without this the sync dies on
# WrongOptionsDoctypeLinkError. See install.ensure_cut_stage_doctype.
# upande_webstore sells each variety in whole bunches of this many stems (the bunch a Quality B pick list uses)
webstore_stems_per_bunch = "upande_packhouse.quality_b.stems_per_bunch"
# ...and only the Quality B stems on the shelves, not the Grade B warehouses' balance
webstore_stock_qty = "upande_packhouse.quality_b.webstore_stock_qty"
webstore_stock_on_date = "upande_packhouse.quality_b.webstore_stock_on_date"
# ...and checks a basket is still fresh on its delivery date (every checkout is its own order)
webstore_merge_order = "upande_packhouse.quality_b.merge_into_open_order"
# ...every customer buys on the Quality B price list, every stem at the Quality B price
webstore_price_list = "upande_packhouse.quality_b.webstore_price_list"
webstore_item_price = "upande_packhouse.quality_b.webstore_item_price"
# ...and the portal shows how far each delivery day's orders are packed
webstore_packing_progress = "upande_packhouse.api.webstore_portal.packing_progress"
# the portal's Packing page: each order's varieties and boxes as the packhouse packs them (read only)
webstore_packing_board = "upande_packhouse.api.webstore_portal.packing_board"
# Quality B stock is on the shelf only until its discard age + Grade B Discard Age: no delivery after that
webstore_last_delivery_date = "upande_packhouse.quality_b.webstore_last_delivery_date"
# orders placed on the webstore are submitted (Production Settings): no quotations from the basket
webstore_submits_orders = "upande_packhouse.quality_b.webstore_submits_orders"
# ... in the checkout request, so the buyer sees why when one cannot be submitted
webstore_submit_order = "upande_packhouse.quality_b.webstore_submit_order"

before_install = "upande_packhouse.install.before_install"
before_migrate = "upande_packhouse.install.before_migrate"

after_install = "upande_packhouse.install.after_install"

# Re-applied on every deploy; see install.py. Both hooks run after doctypes,
# customizations and fixtures are in place, which is the earliest point the
# app's own custom fields are guaranteed to exist.
after_migrate = "upande_packhouse.install.after_migrate"

# Uninstallation
# ------------

# before_uninstall = "upande_packhouse.uninstall.before_uninstall"
# after_uninstall = "upande_packhouse.uninstall.after_uninstall"

# Integration Setup
# ------------------
# To set up dependencies/integrations with other apps
# Name of the app being installed is passed as an argument

# before_app_install = "upande_packhouse.utils.before_app_install"
# after_app_install = "upande_packhouse.utils.after_app_install"

# Integration Cleanup
# -------------------
# To clean up dependencies/integrations with other apps
# Name of the app being uninstalled is passed as an argument

# before_app_uninstall = "upande_packhouse.utils.before_app_uninstall"
# after_app_uninstall = "upande_packhouse.utils.after_app_uninstall"

# Desk Notifications
# ------------------
# See frappe.core.notifications.get_notification_config

# notification_config = "upande_packhouse.notifications.get_notification_config"

# Permissions
# -----------
# Permissions evaluated in scripted ways

# permission_query_conditions = {
# 	"Event": "frappe.desk.doctype.event.event.get_permission_query_conditions",
# }
#
# has_permission = {
# 	"Event": "frappe.desk.doctype.event.event.has_permission",
# }

# DocType Class
# ---------------
# Override standard doctype classes

# override_doctype_class = {
# 	"ToDo": "custom_app.overrides.CustomToDo"
# }
# Deliberate: the override is scoped to Item Price duplicate validation and
# is documented below. No other app in this bench overrides Item Price.
override_doctype_class = {  # nosemgrep: override-doctype-class
	# custom_length (stem length) legitimately differentiates two Item Price
	# rows for the same item/price list/UOM/dates -- core's own duplicate
	# check has no idea it exists. See overrides/item_price.py.
	"Item Price": "upande_packhouse.overrides.item_price.CustomItemPrice",
	# Standing orders: a Sales Order repeat appears in advance of its delivery
	# instead of on it, and sends a reminder email. Auto Repeat is a global
	# doctype, so every other document type repeats exactly as in core. See
	# overrides/auto_repeat.py and standing_orders.py.
	"Auto Repeat": "upande_packhouse.overrides.auto_repeat.PackhouseAutoRepeat",
}

# Document Events
# ---------------
# Hook on document methods and events

# doc_events = {
# 	"*": {
# 		"on_update": "method",
# 		"on_cancel": "method",
# 		"on_trash": "method"
# 	}
# }
doc_events = {
	# an approved Discard Request moves stems to Grade B: their varieties show on the webstore
	"Discard Request": {
		"on_submit": [
			"upande_packhouse.quality_b.ensure_webstore_products_after_discard",
			# the webstore's stock is read afresh
			"upande_packhouse.quality_b.forget_shelf_stock",
		]
	},
	# a hold made, released or issued, or a shelf changed: the webstore's Quality B stock is read afresh
	"Bucket Allocation Status": {
		"after_insert": "upande_packhouse.quality_b.forget_shelf_stock",
		"on_update": "upande_packhouse.quality_b.forget_shelf_stock",
		"on_trash": "upande_packhouse.quality_b.forget_shelf_stock",
	},
	"Shelf": {"on_update": "upande_packhouse.quality_b.forget_shelf_stock"},
	"Stock Entry": {
		"validate": [
			# No legacy custom_farm / custom_business_unit mirror here — Stock
			# Entry uses only the real accounting-dimension fields (farm,
			# business_unit), no legacy fields left to keep in sync.
			"upande_packhouse.stock_entry_cost_center.apply_greenhouse_cost_center",
			# Post-harvest stage (issuing from the cold store) has no greenhouse
			# to derive a cost centre from -- uses the source warehouse's own
			# custom_cost_center instead, same field the greenhouse flow above
			# already relies on. See stock_entry_cost_center.py.
			"upande_packhouse.stock_entry_cost_center.apply_post_harvest_cost_center",
		],
		# Stock Visibility keeps the quarantine totals (a long read) until a quarantine entry changes them.
		# Allocation Planning keeps each past day's harvest until a Harvesting entry of that day changes it.
		"on_submit": [
			"upande_packhouse.api.v2.stock_truth.forget_quarantine_cache",
			"upande_packhouse.api.v2.core.received.forget_harvest",
		],
		"on_cancel": [
			"upande_packhouse.api.v2.stock_truth.forget_quarantine_cache",
			"upande_packhouse.api.v2.core.received.forget_harvest",
		],
	},
	"Allocation Confirmation": {
		# a Quality B line planned for a team: its pick list goes to that team
		"after_insert": [
			"upande_packhouse.quality_b.confirmation_after_insert",
			# a sea freight line planned: its greenhouses, for the production app
			"upande_packhouse.api.v2.sea_freight_plan.confirmation_after_insert",
		],
	},
	"Sales Order": {
		# A Quality B (webstore, Shopping Cart) order gets its pick lists from Grade B buckets.
		"on_submit": "upande_packhouse.quality_b.on_submit",
		# ...and, placed on the webstore, is submitted (Production Settings > Submit Webstore Orders When Placed).
		"after_insert": "upande_packhouse.quality_b.after_insert",
		# A cancelled or changed line gives back what the allocation plan held for it.
		"on_cancel": [
			"upande_packhouse.allocation_plan.release_changed_lines",
			# what the order held is free again: the webstore's stock is read afresh
			"upande_packhouse.quality_b.forget_shelf_stock",
		],
		# a Quality B line's pack rate changed on the submitted order: boxed for what it needs
		"before_update_after_submit": "upande_packhouse.quality_b.before_update_after_submit",
		"on_update_after_submit": [
			"upande_packhouse.allocation_plan.release_changed_lines",
			"upande_packhouse.quality_b.forget_shelf_stock",
			"upande_packhouse.upande_packhouse.doctype.order_pick_list.order_pick_list.sync_delivery_date",
		],
		"on_update": "upande_packhouse.upande_packhouse.doctype.order_pick_list.order_pick_list.sync_delivery_date",
		"before_validate": [
			"upande_packhouse.sales_order_engine.sales_order_before_validate",
			# a Quality B (Shopping Cart) order: its own delivery point, named for its customer
			"upande_packhouse.quality_b.before_validate",
		],
		"validate": [
			# ecommerce_integration (Floriday/Biflorica) still owns custom_farm /
			# custom_business_unit here — bridge into the real farm /
			# business_unit dimension fields this app actually reads. See
			# sync_sales_order_accounting_dimensions's own docstring.
			"upande_packhouse.roses_invoice.sync_sales_order_accounting_dimensions",
			# Shipment Date (flight) defaults to the Delivery Date (to the airport).
			"upande_packhouse.roses_invoice.default_shipment_date",
			# Fill each line's source warehouse (Roses-MAP, the warehouse the
			# Sold leg issues FROM) and truck. Must run AFTER the sync above,
			# which is what puts `farm` / `business_unit` on a Floriday-origin
			# order this keys off. See sales_order_apply_routing's docstring.
			"upande_packhouse.roses_warehouse_map.sales_order_apply_routing",
			"upande_packhouse.sales_order_engine.sales_order_price",
			"upande_packhouse.sales_order_engine.sales_order_validate",
		],
	},
	# Scheduling an order puts it on a trip straight away (auto_transfer.replan_soon).
	"Packhouse Schedule": {
		"on_update": "upande_packhouse.api.auto_transfer.replan_soon",
		"on_trash": "upande_packhouse.api.auto_transfer.replan_soon",
	},
	# Bucket Watchlist: a bucket marked not found while issuing (reason Missing) is watched from then on.
	"Bucket Replacement": {"after_insert": "upande_packhouse.api.v2.rt_watchlist.on_replacement_insert"},
	"Order Pick List": {
		"after_insert": "upande_packhouse.api.auto_transfer.replan_soon",
		"on_update": "upande_packhouse.api.auto_transfer.order_pick_list_changed",
	},
	"Specifications": {"before_validate": "upande_packhouse.spec.ensure_spec_uoms_and_packrates"},
	"Delivery Note": {
		"on_submit": "upande_packhouse.roses_invoice.delivery_note_on_submit",
	},
	"Farm Pack List": {
		# Runs on EVERY submit -- the mobile pack-scan auto-submit path in
		# sync_and_maybe_submit_fpl, or a plain Desk Submit -- generating the
		# Graded Sold stock move + Box Label(s) from whatever was actually
		# packed, complete or not. See farm_pack_list.py's own docstring.
		"on_submit": "upande_packhouse.farm_pack_list.farm_pack_list_on_submit",
	},
}

# Scheduled Tasks
# ---------------

scheduler_events = {
	"daily": [
		"upande_packhouse.api.v2.production_vs_sales.warm_received",
		# The harvests behind Allocation Planning's rolling forecast, read before anyone opens the page.
		"upande_packhouse.api.v2.core.received.warm_past_harvests",
		"upande_packhouse.spec.expire_temporary_specs",
		# A plan for a delivery date that has passed holds nothing.
		"upande_packhouse.allocation_plan.release_passed_days",
		# Shelf photos of a bucket report that was cancelled, attached to nothing.
		"upande_packhouse.api.not_found_report.clear_loose_photos",
	],
	# Safety net for not-found marks written by a path with no hook (Bucket Watchlist).
	"hourly": [
		"upande_packhouse.api.v2.production_vs_sales.warm_current_month",
		"upande_packhouse.api.v2.rt_watchlist.hourly_sync",
		# every variety with Quality B stock is listed on the webstore
		"upande_packhouse.quality_b.ensure_webstore_products",
		# Stock Visibility and Avails read the bucket cycle index; a migrate empties it, and building it takes
		# 10-20 seconds that a person would otherwise wait out on the page.
		"upande_packhouse.api.v2.core.bucket_cycle.warm",
	],
	"cron": {
		# No-op unless Production Settings > Enable Automatic Remote Transfers Scheduling.
		# Fires every 5 minutes; auto_transfer.run() re-plans at the frequency set on
		# Production Settings > Remote Transfers (5-60 minutes).
		# The Rosenta comparison reads snapshots; this is the only thing that calls Rosenta (temporary).
		"*/10 * * * *": ["upande_packhouse.api.v2.rosenta_sync.sync_recent"],
		"15 2 * * *": ["upande_packhouse.api.v2.rosenta_sync.sync_nightly"],
		# A new day starts clean: every trip of an earlier day is closed at midnight (dispatched ones received,
		# ones that never left closed, buckets left on a truck kept as anomalies). New day, new trucks, new requests.
		"0 0 * * *": ["upande_packhouse.api.remote_transfer.transfer_scheduling.close_previous_day_trips"],
		# Export buckets still held on their order's delivery day are released back to their shelves (not Quality B).
		"30 23 * * *": ["upande_packhouse.nightly_release.run"],
		"*/5 * * * *": [
			# Automatic Allocation's Run Times (Production Settings > Allocation Planning): no-op unless enabled.
			"upande_packhouse.api.auto_allocation.tick",
			"upande_packhouse.api.auto_transfer.run",
			# A trip ends once what it carried is shelved at the hub — no End trip button.
			"upande_packhouse.api.remote_transfer.transfer_scheduling.end_shelved_trips",
			# A truck load whose trip write failed is put on the trip, or the trip never leaves Draft.
			"upande_packhouse.api.remote_transfer.transfer_scheduling.record_missed_loads",
			# Each team's schedule: fully issued, then at the hub, then waiting on a transfer.
			"upande_packhouse.api.remote_transfer.scheduler.rank_schedules",
			# Each transfer step's time and user on the pick rows, for steps set without an event.
			"upande_packhouse.api.remote_transfer.transfer_steps.run",
			# Expected stock that has reached the shelf is held for the customers it was confirmed for.
			"upande_packhouse.allocation_plan.convert_virtual_job",
			# Holds whose stems were already issued stop counting, or allocating refuses the bucket.
			"upande_packhouse.api.v2.core.issued_holds.settle",
			# A draft pick list issued in full is submitted: packing takes it, the app drops its waiting banner.
			"upande_packhouse.mobile.api.submit_issued_drafts",
		],
	},
}

# scheduler_events = {
# 	"all": [
# 		"upande_packhouse.tasks.all"
# 	],
# 	"daily": [
# 		"upande_packhouse.tasks.daily"
# 	],
# 	"hourly": [
# 		"upande_packhouse.tasks.hourly"
# 	],
# 	"weekly": [
# 		"upande_packhouse.tasks.weekly"
# 	],
# 	"monthly": [
# 		"upande_packhouse.tasks.monthly"
# 	],
# }

# Testing
# -------

before_tests = "upande_packhouse.install.before_tests"

# Overriding Methods
# ------------------------------
#
# override_whitelisted_methods = {
# 	"frappe.desk.doctype.event.event.get_events": "upande_packhouse.event.get_events"
# }
#
# each overriding function accepts a `data` argument;
# generated from the base implementation of the doctype dashboard,
# along with any modifications made in other Frappe apps
# override_doctype_dashboards = {
# 	"Task": "upande_packhouse.task.get_dashboard_data"
# }
# Stock Entry's Connections override moved to upande_agriculture -- that app
# owns the Harvesting/Grading side of the relationship this surfaces
# (see upande_agriculture.stock_entry_connections).

# exempt linked doctypes from being automatically cancelled
#
# auto_cancel_exempted_doctypes = ["Auto Repeat"]

# Ignore links to specified DocTypes when deleting documents
# -----------------------------------------------------------

# a deleted pick list's history (transfer events, the trips that carried it, its allocation log) keeps its name
ignore_links_on_delete = [
	"Bucket Transfer Event",
	"Bucket Request Trip Bucket",
	"Bucket Request Trip Order",
	"Allocation Log",
]

# Request Events
# ----------------
# before_request = ["upande_packhouse.utils.before_request"]
# after_request = ["upande_packhouse.utils.after_request"]

# Job Events
# ----------
# before_job = ["upande_packhouse.utils.before_job"]
# after_job = ["upande_packhouse.utils.after_job"]

# User Data Protection
# --------------------

# user_data_fields = [
# 	{
# 		"doctype": "{doctype_1}",
# 		"filter_by": "{filter_by}",
# 		"redact_fields": ["{field_1}", "{field_2}"],
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_2}",
# 		"filter_by": "{filter_by}",
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_3}",
# 		"strict": False,
# 	},
# 	{
# 		"doctype": "{doctype_4}"
# 	}
# ]

# Authentication and authorization
# --------------------------------

# auth_hooks = [
# 	"upande_packhouse.auth.validate"
# ]

# Fixtures
# --------
fixtures = [
	{"dt": "Workspace", "filters": [["name", "=", "Packhouse"]]},
	{"dt": "Custom HTML Block", "filters": [["name", "=", "Packhouse Navigation"]]},
	# Master data for the post-harvest warehouse chain (stock_movement.py /
	# stock_entry_cost_center.py) -- these were previously created directly on
	# the DB with no fixture at all, which would silently break these Stock
	# Entries on a fresh deploy (stock_entry_type just wouldn't exist).
	# "Remote Transfers"/"Move To Graded Sold"/"Issuing From Cold
	# Store"/"Packing"/"Dispatch" are stock_movement.py's five current
	# pipeline legs (see its STAGES/TYPE_* constants) -- "Move To Graded Sold"
	# is this set's own original name, revived as the live Sold-leg type, not
	# just historical. "Farm Transfer" is the one older, fully-retired name
	# still kept because historical Stock Entries link to it.
	{
		"dt": "Stock Entry Type",
		"filters": [
			[
				"name",
				"in",
				[
					"Remote Transfers",
					"Move To Graded Sold",
					"Issuing From Cold Store",
					"Packing",
					"Dispatch",
					"Farm Transfer",
					"Offline Issuing",
				],
			]
		],
	},
	# Common underpack reasons, selected on a Farm Packlist Item's
	# under_pack_reason field -- exported so a fresh deploy has them too.
	{"dt": "Under Pack Reason"},
	{"dt": "Downgrade Reason"},
	# Common packing-bypass reasons, selected when an operator can't scan a
	# bunch (damaged/missing QR, or ungraded) and needs to log it instead --
	# exported so a fresh deploy has them too.
	{"dt": "Packing Bypass Reason"},
	# The standing-order reminder email (Auto Repeat > Roses Packhouse > Email template).
	{"dt": "Email Template", "filters": [["name", "=", "Standing Order Reminder"]]},
]

# Automatically update python controller files with type annotations for this app.
# export_python_type_annotations = True

# default_log_clearing_doctypes = {
# 	"Logging DocType Name": 30  # days to retain logs
# }

# Translation
# ------------
# List of apps whose translatable strings should be excluded from this app's translations.
# ignore_translatable_strings_from = []
