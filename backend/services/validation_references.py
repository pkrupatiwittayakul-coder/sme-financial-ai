"""Trace explicit, approved cross-file references back to their original source cells."""
from collections import Counter, defaultdict
from decimal import Decimal, InvalidOperation
import hashlib
import json


def _mapping(value):
    return isinstance(value, dict) and all(isinstance(k, str) and k and isinstance(v, str) and v for k, v in value.items())


def _value(value):
    return "" if value is None else str(value).strip()


def _equal_value(left, right):
    # Document references stay textual (leading zeros matter). Compared measures
    # also accept an Excel numeric value on one side and its CSV spelling on the other.
    try:
        lval, rval = Decimal(left), Decimal(right)
        if lval.is_finite() and rval.is_finite():
            return lval == rval
    except InvalidOperation:
        pass
    return left == right


def _sample(raw, columns, attributes):
    return {**{k: v for k, v in raw.items() if k != "data"},
            "cells": {a: {"source_column": columns.get(a), "value": raw["data"].get(columns.get(a))}
                      for a in attributes}}


_OUTCOMES = {
    "MATCH": ("pass", "The reference and every declared comparison agree."),
    "REFERENCE": ("pass", "The document reference exists. No comparison fields were declared."),
    "DIFFERENT": ("warning", "A unique reference was found and at least one compared value differs."),
    "UNOBSERVED": ("not_checked", "No matching reference was observed in the supplied target rows."),
    "AMBIGUOUS": ("not_checked", "The join identifies multiple lines. Review the line identifier or partial deliveries."),
    "MISSING": ("not_checked", "One or more source or comparison values are missing."),
    "SCOPE": ("not_checked", "The approved graph, field bindings or source rows are insufficient for this comparison."),
}


def _finding(source, target, spec, outcome, count, rows, reason="", digest=None):
    status, message = _OUTCOMES[outcome]
    return {
        "standard": "Company ontology", "section_ref": "Approved cross-file reference",
        "rule_code": "PROCESS_" + outcome, "rule_name": f"{source} to {target or 'supporting document'}",
        "category": "process", "source": "rule", "status": status,
        "severity": "warning" if status == "warning" else "info",
        "finding": reason or f"{count} source row(s). {message}",
        "recommendation": "Review the linked source cells and the approved comparison fields." if status != "pass" else "",
        "affected_entities": [source, target] if target else [source],
        "evidence": {"scope": json.dumps([source, spec], sort_keys=True), "count": count,
                     "reference": spec, "rows": rows, "source_digest": digest},
        "confidence": 1.0,
    }


def _rows_with_key(bindings, raw_by_file, join_fields):
    result = []
    for fid, columns in bindings:
        for raw in raw_by_file[fid]:
            key = tuple(_value(raw["data"].get(columns.get(attr))) for attr in join_fields)
            result.append((key if all(key) else None, raw, columns))
    return result


def evaluate_references(ctx):
    """Return grouped process findings and uniquely resolved record pairs for the instance graph."""
    bindings = defaultdict(list)
    for fid, meaning in ctx["meanings"].items():
        columns = {f["attribute"]: f["source_column"] for f in meaning["fields"]}
        bindings[meaning["entity_key"]].append((fid, columns))
    findings, links = [], []
    configured = set()
    for design in ctx["designs"]:
        source = design.entity_key
        constraints = design.constraints or {}
        specs = constraints.get("references", []) if isinstance(constraints, dict) else []
        specs = specs if isinstance(specs, list) else [specs]
        seen = set()
        for spec in specs:
            signature = json.dumps(spec, sort_keys=True)
            if signature in seen:
                continue
            seen.add(signature)
            if not isinstance(spec, dict):
                findings.append(_finding(source, None, spec, "SCOPE", 0, [],
                                         "A reference must identify its target entity and join fields."))
                continue
            target = spec.get("entity")
            keys, compared = spec.get("on"), spec.get("compare", {})
            if (not isinstance(target, str) or not target or target == source or
                    not _mapping(keys) or not keys or not _mapping(compared) or
                    len(set(keys.values())) != len(keys)):
                findings.append(_finding(source, None, spec, "SCOPE", 0, [],
                                         "Specify another row entity, distinct join fields, and optional comparison fields."))
                continue
            configured.update((source, target))
            edges = [r for r in ctx["relations"] if {source, target} == {r.from_key, r.to_key}
                     and (not spec.get("relation") or r.label == spec["relation"])]
            if len(edges) != 1 or not bindings[source] or not bindings[target]:
                findings.append(_finding(source, target, spec, "SCOPE", 0, [],
                                "This reference needs two approved row sources and one identifiable graph relationship."))
                continue
            if any(not set(keys.values()).issubset(mapping) for _, mapping in bindings[target]):
                findings.append(_finding(source, target, spec, "SCOPE", 0, [],
                                "A target source lacks an approved binding for one or more join fields."))
                continue
            grouped, found_links = _evaluate_spec(source, target, edges[0], spec, bindings, ctx["raw_by_file"])
            findings.extend(grouped)
            links.extend(found_links)

    # State what the uploaded evidence can establish even when supporting data is absent.
    for concept, kind in sorted({(m["entity_key"], m["record_kind"]) for m in ctx["meanings"].values()}):
        if kind in {"purchase", "sales"} and concept not in configured:
            topic = ("purchase orders or goods receipts" if kind == "purchase" else "settlement or bank deposits")
            findings.append(_finding(concept, None, {}, "SCOPE", 0, [],
                                    f"No approved cross-file comparison links {concept} to supporting records. "
                                    f"Reconciliation to {topic} was not assessed."))
    return findings, links


def _evaluate_spec(source, target, edge, spec, bindings, raw_by_file):
    keys, compared = spec["on"], spec.get("compare", {})
    source_rows = _rows_with_key(bindings[source], raw_by_file, keys)
    targets = defaultdict(list)
    for key, raw, columns in _rows_with_key(bindings[target], raw_by_file, keys.values()):
        if key is not None:
            targets[key].append((raw, columns))
    occurrences = Counter(k for k, _, _ in source_rows)
    counts, samples = Counter(), defaultdict(list)
    digests, links = defaultdict(hashlib.sha256), []
    for key, raw, columns in source_rows:
        matches = targets.get(key, [])
        left = _sample(raw, columns, set(keys) | set(compared))
        right = None
        outcome = "MISSING" if key is None else "UNOBSERVED"
        if matches:
            if len(matches) != 1 or occurrences[key] != 1:
                outcome = "AMBIGUOUS"
            else:
                other, target_cols = matches[0]
                right = _sample(other, target_cols, set(keys.values()) | set(compared.values()))
                pairs = [(_value(left["cells"][a]["value"]), _value(right["cells"][b]["value"]))
                         for a, b in compared.items()]
                if not compared:
                    outcome = "REFERENCE"
                elif any(not a or not b for a, b in pairs):
                    outcome = "MISSING"
                elif all(_equal_value(a, b) for a, b in pairs):
                    outcome = "MATCH"
                else:
                    outcome = "DIFFERENT"
                if left["record_id"] is not None and right["record_id"] is not None:
                    first, last = (left, right) if edge.from_key == source else (right, left)
                    links.append({"source_record_id": first["record_id"], "target_record_id": last["record_id"],
                                  "label": edge.label, "evidence": {"source": left, "target": right,
                                  "matched_attributes": keys, "compared_attributes": compared,
                                  "comparison": {"REFERENCE": "reference_only", "MATCH": "matched",
                                                 "DIFFERENT": "different", "MISSING": "not_checked"}[outcome]}})
        counts[outcome] += 1
        # Use stable imported row identities, not regenerated record IDs.
        for sample in (left, right):
            if sample:
                digests[outcome].update(json.dumps([sample["raw_record_id"], sample["cells"]],
                                                   sort_keys=True, default=str).encode())
                if len(samples[outcome]) < 24:
                    samples[outcome].append(sample)
    if not counts:
        return [_finding(source, target, spec, "SCOPE", 0, [], "No source rows were available to evaluate.")], []
    return [_finding(source, target, spec, outcome, count, samples[outcome], digest=digests[outcome].hexdigest())
            for outcome, count in counts.items()], links
