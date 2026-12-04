"""Validate the file-level link between an ontology row entity and actual source columns."""
from backend.services.schema_mapper import STANDARD_FIELD_ALIASES, map_columns_rule_based


ROW_ENTITIES = {
    "sales": ("SalesTxn", "Each row records a sale."),
    "purchase": ("Purchase", "Each row records a supplier invoice or invoice line."),
    "inventory": ("Inventory", "Each row records a stock movement or stock balance."),
    "coa": ("Account", "Each row identifies a ledger account."),
}
ROLE_OPTIONS = {kind: tuple(STANDARD_FIELD_ALIASES[kind]) for kind in ROW_ENTITIES}
# The existing extractors can materialize a row only when one of these roles is present.
REQUIRED_ROLES = {
    "sales": {"sales_amount"},
    "purchase": {"total_amount"},
    "inventory": {"quantity_in", "quantity_out", "quantity_waste", "beginning_stock", "ending_stock",
                  "transfer_in", "transfer_out"},
    "coa": {"account_code", "account_name"},
}


def _key(value, label):
    if not isinstance(value, str) or not value.isidentifier() or value.startswith("__") or value in {"constructor", "prototype"}:
        raise ValueError(f"{label} must be a plain identifier, such as delivery_note or DispatchEvent.")
    return value


def _description(value):
    if not isinstance(value, str):
        raise ValueError("Descriptions must be text.")
    return value.strip()


def validate_interpretation(payload, columns, *, for_approval=False):
    """Return validated data bindings. Validation never interprets formulas or free text as code."""
    if not isinstance(payload, dict):
        raise ValueError("An interpretation must describe a row entity and its fields.")
    kind = payload.get("record_kind")
    if not isinstance(kind, str) or kind not in (*ROW_ENTITIES, "unknown", "custom"):
        raise ValueError("Choose a supported record kind, custom, or unknown.")
    entity_key = _key(payload.get("entity_key"), "The row entity key")
    description = _description(payload.get("description", ""))
    fields = payload.get("fields")
    if not isinstance(fields, list):
        raise ValueError("Fields must be a list of source-column bindings.")

    headers = set(columns)
    source_columns, attributes, roles = set(), set(), set()
    bindings = []
    for field in fields:
        if not isinstance(field, dict):
            raise ValueError("Each field must give a source column and semantic attribute.")
        column = field.get("source_column")
        if not isinstance(column, str) or column not in headers:
            raise ValueError(f"Unknown source column: {column!r}. Choose a header from this file.")
        if column in source_columns:
            raise ValueError(f"Source column {column!r} is bound more than once.")
        attribute = _key(field.get("attribute"), f"Attribute for {column!r}")
        if attribute in attributes:
            raise ValueError(f"Attribute {attribute!r} is bound more than once.")
        role = field.get("role")
        if role == "":
            role = None
        if role is not None:
            if not isinstance(role, str) or role not in ROLE_OPTIONS.get(kind, ()):
                raise ValueError(f"Unsupported accounting role {role!r} for {kind}.")
            if role in roles:
                raise ValueError(f"Accounting role {role!r} is bound more than once.")
            roles.add(role)
        source_columns.add(column)
        attributes.add(attribute)
        bindings.append({"source_column": column, "attribute": attribute, "role": role,
                         "description": _description(field.get("description", ""))})

    if for_approval:
        if kind == "unknown":
            raise ValueError("Identify what one row represents before approving this file.")
        if not fields:
            raise ValueError("Bind at least one source column before approval.")
        required = REQUIRED_ROLES.get(kind)
        if required and not roles.intersection(required):
            raise ValueError(f"A {kind} record needs one of these roles: {', '.join(sorted(required))}.")
    return {"entity_key": entity_key, "record_kind": kind, "description": description, "fields": bindings}


def fallback_interpretation(file_type, columns):
    """Explain exact rule matches; leave unidentified files and other columns for review."""
    mappings = map_columns_rule_based(file_type, columns) if file_type in ROW_ENTITIES else []
    recognized = {m["raw_column"]: m["standard_field"] for m in mappings if m["standard_field"] != "unknown"}
    kind = file_type if _has_identity_fields(file_type, {role: col for col, role in recognized.items()}) else "unknown"
    entity_key, description = ROW_ENTITIES.get(kind, (
        "UnresolvedRow", "The source columns do not establish what one row represents. Review the sample values.",
    ))
    bank_fields = {column.strip().casefold().replace(" ", "_") for column in columns}
    bank_statement = (file_type == "bank" and {"transaction_date", "bank_ref"} <= bank_fields
                      and bool(bank_fields & {"running_balance", "account_no"})
                      and bool(bank_fields & {"debit_amount", "credit_amount"}))
    if bank_statement:
        entity_key, kind = "BankStatementLine", "custom"
        description = ("A bank-reported movement identified by its transaction date and bank reference. "
                       "Use the recorded debit, credit and balance as reconciliation evidence.")
    used = set(recognized.values()) if kind != "unknown" else set()
    fields = []
    for index, column in enumerate(columns, start=1):
        role = recognized.get(column) if kind != "unknown" else None
        attribute = role
        if not role:
            # Keep recognizable header text (including Thai). Opaque and duplicate keys
            # receive an ordinal name without claiming to know their business meaning.
            name = "_".join(column.strip().split())
            attribute = name if name.isidentifier() and not name.startswith("__") and name not in {"constructor", "prototype"} else f"column_{index}"
            while attribute in used:
                attribute += "_"
            used.add(attribute)
        description_hint = f"Recognized {role.replace('_', ' ')} column." if role else "Source field; meaning unconfirmed."
        if bank_statement:
            description_hint = f"Bank statement field supplied as {column}."
        fields.append({"source_column": column, "attribute": attribute, "role": role, "description": description_hint})
    return {"entity_key": entity_key, "record_kind": kind, "description": description, "fields": fields}


def is_familiar_template(file_type, columns):
    """Identify layouts where precise, independent headers establish the type of business event."""
    if file_type not in ROW_ENTITIES:
        return False
    matches = {m["standard_field"]: m["raw_column"] for m in map_columns_rule_based(file_type, columns)
               if m["standard_field"] != "unknown"}
    return _has_identity_fields(file_type, matches)


def _has_identity_fields(file_type, matches):
    roles = set(matches)
    if file_type == "sales":
        # "amount" alone could equally describe a quote, bank movement or return.
        value_header = matches.get("sales_amount", "").casefold()
        value_names = ("sales", "sale ", "revenue", "ยอดขาย")
        return any(name in value_header for name in value_names) and bool(roles & {"cost_amount", "quantity_sold"})
    if file_type == "purchase":
        return {"invoice_number", "total_amount"} <= roles and bool(roles & {"supplier_id", "supplier_name"})
    if file_type == "inventory":
        return "sku_id" in roles and bool(roles & REQUIRED_ROLES["inventory"])
    return file_type == "coa" and {"account_code", "account_name", "account_type"} <= roles
