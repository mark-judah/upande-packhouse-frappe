import json, frappe
SRC = "/tmp/claude-1000/s/447534970560/scratchpad/pull17b/data.json"
BAK = "/tmp/claude-1000/s/447534970560/scratchpad/pull17b/local_backup.json"
CHILD = {"Sales Order Item", "Payment Schedule", "Pricing Rule Detail", "Confirmed Stems", "Pick List Item", "Packing Guide",
         "Farm Packlist Item", "Box Label Item", "Packhouse Schedule Order"}
def _put(table, rows):
    cols = set(frappe.db.get_table_columns(table))
    for r in rows:
        keep = {k: v for k, v in r.items() if k in cols}; ks = list(keep)
        frappe.db.sql(f"REPLACE INTO `tab{table}` ({', '.join('`'+k+'`' for k in ks)}) VALUES ({', '.join(['%s']*len(ks))})", [keep[k] for k in ks])
def run():
    data = {k[3:]: v for k, v in json.load(open(SRC)).items()}
    bak = {}
    def keep(table, where, params):
        bak.setdefault(table, []).extend(frappe.db.sql(f"select * from `tab{table}` where {where}", params, as_dict=True))
    # child rows of the copied documents mirror live: what live dropped since the last copy goes
    for t in CHILD:
        parents = tuple({r["parent"] for r in data.get(t, [])}) or None
        if t in ("Sales Order Item", "Payment Schedule", "Pricing Rule Detail", "Confirmed Stems"):
            parents = tuple(r["name"] for r in data["Sales Order"])
        elif t in ("Pick List Item", "Packing Guide"):
            parents = tuple(r["name"] for r in data["Order Pick List"])
        if not parents: continue
        keep(t, "parent in %s", (parents,)); frappe.db.sql(f"delete from `tab{t}` where parent in %s", (parents,))
    soi = tuple(r["name"] for r in data["Sales Order Item"]); so = tuple(r["name"] for r in data["Sales Order"])
    keep("Allocation Confirmation", "sales_order_item in %s", (soi,)); frappe.db.sql("delete from `tabAllocation Confirmation` where sales_order_item in %s", (soi,))
    keep("Bucket Allocations", "sales_order in %s", (so,)); frappe.db.sql("delete from `tabBucket Allocations` where sales_order in %s", (so,))
    # the shelves hold live's stock only
    keep("Shelf Item", "stem_qty > 0", ()); frappe.db.sql("update `tabShelf Item` set stem_qty = 0 where stem_qty > 0")
    keep("Bucket Allocation Status", "allocated_quantity > 0", ()); frappe.db.sql("update `tabBucket Allocation Status` set allocated_quantity = 0 where allocated_quantity > 0")
    keep("Discard Request Bucket", "coalesce(discarded,0) = 0", ()); frappe.db.sql("update `tabDiscard Request Bucket` set discarded = 1 where coalesce(discarded,0) = 0")
    for t, rows in data.items():
        _put(t, rows); print(t, len(rows))
    json.dump(bak, open(BAK, "w"), default=str)
    frappe.db.commit()
    print("backup rows:", {k: len(v) for k, v in bak.items()})
    print("17 Dec orders:", frappe.db.count("Sales Order", {"delivery_date": "2026-12-17", "docstatus": 1}),
          "| shelf stems:", frappe.db.sql("select sum(stem_qty) from `tabShelf Item` where stem_qty>0 and ifnull(bucket_id,'')!='' and ifnull(variety,'')!=''")[0][0])
