# Copyright (c) 2026, Upande and contributors
# For license information, please see license.txt
#
# Loop Tags v2 (www/loop-tags-v2.html): the Karen Roses loop tag (label_samples.LOOP_TAG_TEMPLATE) printed per
# variety for a farm, through the Label Print Manager's bunch batches (api/v2/label_manager.py).

from upande_packhouse.packhouse_v2 import page_context

no_cache = 1


def get_context(context):
	return page_context(context, "loop-tags", "Loop Tags")
