# Copyright (c) 2026, Upande and contributors
# For license information, please see license.txt
#
# Production vs Sales v2 (www/production-vs-sales-v2.html): per variety, stems received against stems sold,
# revenue and both per square metre; data from api/v2/production_vs_sales.py.

from upande_packhouse.packhouse_v2 import page_context

no_cache = 1


def get_context(context):
	page_context(context, "production-vs-sales", "Production vs Sales")
	# a wide table: the page takes the whole width
	context.ph_wide = 1
	return context
