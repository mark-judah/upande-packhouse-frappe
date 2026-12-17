import json

import frappe
from frappe.tests import IntegrationTestCase

from upande_packhouse.label_samples import (
	LOOP_TAG_LOGO_FILE,
	LOOP_TAG_LOGO_W,
	LOOP_TAG_TEMPLATE,
	loop_tag_design,
	loop_tag_logo,
)
from upande_packhouse.patches import loop_tag_readable_logo


class TestLoopTagLogo(IntegrationTestCase):
	def _template(self, image):
		design = loop_tag_design("/files/old.png")
		design["images"] = [image] if image else []
		if frappe.db.exists("Label Template", LOOP_TAG_TEMPLATE):
			doc = frappe.get_doc("Label Template", LOOP_TAG_TEMPLATE)
			doc.db_set("design", json.dumps(design))
			return doc.name
		return (
			frappe.get_doc(
				{
					"doctype": "Label Template",
					"template_name": LOOP_TAG_TEMPLATE,
					"label_type": "bunch",
					"design": json.dumps(design),
				}
			)
			.insert(ignore_permissions=True)
			.name
		)

	def _images(self):
		return json.loads(frappe.db.get_value("Label Template", LOOP_TAG_TEMPLATE, "design"))["images"]

	def test_logo_file_is_made_once_from_the_app_copy(self):
		url = loop_tag_logo()
		self.assertEqual(url, "/files/" + LOOP_TAG_LOGO_FILE)
		self.assertEqual(loop_tag_logo(), url)
		self.assertEqual(frappe.db.count("File", {"file_url": url}), 1)

	def test_design_places_the_logo_at_its_width(self):
		image = loop_tag_design("/files/x.png")["images"][0]
		self.assertEqual((image["x"], image["y"], image["w"], image["h"]), (26, 15.1, LOOP_TAG_LOGO_W, 8.2))

	def test_patch_moves_the_shipped_logo(self):
		self._template(
			{"file": "/files/Karen Roses Logo with Slogan.png", "x": 26, "y": 15.1, "w": 29, "h": 8.2}
		)
		loop_tag_readable_logo.execute()
		image = self._images()[0]
		self.assertEqual(image["file"], "/files/" + LOOP_TAG_LOGO_FILE)
		self.assertEqual(image["w"], LOOP_TAG_LOGO_W)

	def test_patch_keeps_a_site_own_image(self):
		own = {"file": "/files/our-own-mark.png", "x": 30, "y": 14, "w": 40, "h": 9}
		self._template(own)
		loop_tag_readable_logo.execute()
		self.assertEqual(self._images()[0]["file"], own["file"])
