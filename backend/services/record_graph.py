"""Materialize evidence-backed instances of the approved graph for one issued period."""
from collections import Counter, defaultdict

from sqlalchemy import insert, select

from backend.database import BusinessRecord, Entity, File, JournalEntry, JournalLine, Relationship

from backend.services.ontology_review import active_design


# These identities come from approved field roles. An arbitrary number in a source
# row can never become a branch or supplier merely because another file contains it.
MASTER_KEYS = {"Branch": "branch_id", "SKU": "sku_id", "Product": "sku_id",
               "Customer": "customer_id", "Supplier": "supplier_id"}


def rebuild_record_graph(db, period_id, records):
    old_ids = select(Entity.id).where(Entity.period_id == period_id)
    db.query(Relationship).filter((Relationship.source_entity_id.in_(old_ids)) |
                                  (Relationship.target_entity_id.in_(old_ids))).delete(synchronize_session=False)
    db.query(Entity).filter_by(period_id=period_id).delete()
    active_entities, active_relations = active_design(db, period_id)
    by_type = defaultdict(list)
    seen_relations = set()
    for edge in active_relations:
        spec = (edge.from_key, edge.to_key, edge.label)
        if spec not in seen_relations:
            by_type[edge.from_key].append(spec)
            if edge.to_key != edge.from_key:
                by_type[edge.to_key].append(spec)
            seen_relations.add(spec)

    nodes, row_nodes, links = {}, {}, []
    def node(identity, key, label, attrs):
        if identity not in nodes:
            nodes[identity] = Entity(period_id=period_id, entity_type=key, entity_name=str(label), attributes=attrs)
        return nodes[identity]

    raw_ids = dict(db.query(BusinessRecord.id, BusinessRecord.raw_record_id).join(File, File.id == BusinessRecord.file_id)
                   .filter(File.period_id == period_id).all())
    chart_rows = {}
    for record in records:
        rid = record["id"]
        data = record["normalized_data"]
        meaning = data.get("ontology") or {}
        key = meaning.get("entity_key") or record["record_type"]
        raw_id = raw_ids.get(rid)
        row = node(("row", rid), key, f"Source row {raw_id}" if raw_id is not None else f"Record {rid}",
                   {"record_id": rid, "file_id": record["file_id"], "raw_record_id": raw_id})
        row_nodes[rid] = row
        if record["record_type"] == "ChartOfAccount" and data.get("account_code") and raw_id is not None:
            code = data["account_code"]
            row.attributes = {**row.attributes, "account_code": code, "account_name": data.get("account_name")}
            # A repeated code may represent two incompatible master records.
            # Preserve the ledger account as the target unless one source row identifies it.
            chart_rows[code] = None if code in chart_rows else row
        for left, right, label in by_type[key]:
            other = right if left == key else left
            field = MASTER_KEYS.get(other)
            value = data.get(field)
            if value is None or not str(value).strip() or other == key:
                continue
            master = node(("master", other, str(value)), other, value, {"field": field})
            source, target = (row, master) if left == key else (master, row)
            links.append((source, target, label, rid, f"Approved {field} = {value}"))

    if any(isinstance(d.constraints, dict) and d.constraints.get("references") for d in active_entities):
        from backend.services.validation_agent import period_reference_links
        for reference in period_reference_links(db, period_id):
            rid, tid = reference["source_record_id"], reference["target_record_id"]
            if rid in row_nodes and tid in row_nodes:
                evidence = reference["evidence"]
                links.append((row_nodes[rid], row_nodes[tid], reference["label"], rid,
                              f"Source row {raw_ids[tid]}; comparison: {evidence['comparison']}"))

    posted = (db.query(JournalEntry.id, JournalEntry.source_record_id, JournalLine.account_code)
              .join(JournalLine, JournalLine.entry_id == JournalEntry.id)
              .filter(JournalEntry.period_id == period_id, JournalEntry.status == "posted")
              .distinct().order_by(JournalEntry.id, JournalLine.account_code))
    for entry_id, rid, code in posted:
        if rid not in row_nodes:
            continue
        identity = ("journal", entry_id)
        first = identity not in nodes
        entry = node(identity, "Journal", f"Journal {entry_id}", {"journal_entry_id": entry_id})
        if first:
            links.append((row_nodes[rid], entry, "generates", rid, f"Posted journal {entry_id}"))
        account = chart_rows.get(code)
        evidence = f"Journal {entry_id}, account {code}"
        if account is None:
            account = node(("account", code), "Account", code, {"account_code": code})
        else:
            evidence += f", chart source row {account.attributes['raw_record_id']}"
        links.append((entry, account, "posts_to", rid, evidence))

    db.add_all(nodes.values())
    db.flush()
    if links:
        db.execute(insert(Relationship), [
            {"source_entity_id": left.id, "target_entity_id": right.id, "relationship_type": label,
             "business_record_id": rid, "evidence": evidence}
            for left, right, label, rid, evidence in links
        ])
    return dict(Counter(entity.entity_type for entity in nodes.values()))
