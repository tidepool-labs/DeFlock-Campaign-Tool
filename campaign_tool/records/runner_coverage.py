"""Current extraction inventory of one original."""
import hashlib
import json

from . import extraction_ledger as _extraction_ledger


def _hash(raw):
    return hashlib.sha256(raw).hexdigest()


def unit_view(pipeline, subject, limit):
    """Current extraction IDs; capped or unsafe/unreadable derivatives stay gaps."""
    content = pipeline._content(subject, "extract")
    if content.get("schema") != "canonical-extraction-content-v1" or content.get("original_sha256") != subject:
        raise ValueError("coverage_extraction_content_unbound")
    imports = pipeline._query(
        "SELECT i.* FROM extraction_adapter_current c JOIN extraction_adapter_imports i "
        "ON i.id=c.import_id WHERE c.original_sha256=?", (subject,))
    if len(imports) != 1:
        raise ValueError("coverage_current_extraction_missing")
    current = imports[0]
    raw = current["manifest_json"].encode()
    if (current["id"] != content["import_id"] or
            current["manifest_sha256"] != content["manifest_sha256"] or
            _hash(raw) != content["manifest_sha256"]):
        raise ValueError("coverage_extraction_snapshot_changed")
    manifest = json.loads(raw)
    identities = manifest["unit_ids"]
    if len(identities) != len(set(identities)) or len(identities) != content["unit_count"]:
        raise ValueError("coverage_extraction_inventory_invalid")
    rows = {r["id"]: r for r in pipeline._query(
        "SELECT * FROM units WHERE original_sha256=?", (subject,))}
    inventory, units = [], []
    for index, identity in enumerate(identities):
        row = rows.get(identity)
        item = {"unit_id": identity, "locator": None, "blocked_reason": "canonical_unit_missing"}
        if row:
            try:
                provenance = json.loads(row["provenance_json"])
                locator = json.loads(row["locator"])
                if provenance["extraction_import_id"] != current["id"] or not isinstance(locator, dict) or not locator:
                    raise ValueError("unit binding")
                item = {"unit_id": identity, "locator": locator, "unit_type": row["unit_type"],
                        "hidden": locator.get("state") in ("hidden", "veryHidden")}
                if index < limit:
                    raw = _extraction_ledger.read_file(row["derived_path"], _extraction_ledger.MAX_UNIT)
                    payload = json.loads(raw)
                    text = payload.get("text") if isinstance(payload, dict) else None
                    if (not isinstance(text, str) or _hash(raw) != provenance["payload_sha256"] or
                            _hash(text.encode()) != row["text_sha256"]):
                        raise ValueError("unit bytes")
                    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
                    units.append({"unit_id": identity, "locator": locator, "locator_text": row["locator"],
                                  "text": text, "artifact_sha256": _hash(raw), "status": row["status"],
                                  "unit_type": row["unit_type"], "ocr": "ocr_receipt_id" in data})
            except (OSError, ValueError, KeyError, TypeError):
                item = {"unit_id": identity, "locator": None, "blocked_reason": "canonical_unit_unreadable_or_unbound"}
        inventory.append(item)
    return units, inventory, content
