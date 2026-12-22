"""Installed WP1 validators for the detect, review, compare and privacy stages.

Each stage's *content* is a JSON document registered through
``stages.set_content``; the validator installed here checks that the content
is the right schema for the stage, is bound to the subject, and that its
inner evidence (locators, rule ids, hashes) is consistent.
"""
import hashlib
import json

from campaign_tool.digest.schema import validate_digest
from .challenge import CLASSIFICATIONS
from .ledger import stages

SCHEMAS = {
    "detect": "records-detect-manifest-v1",
    "review": "records-review-digest-v1",
    "compare": "records-comparisons-v1",
    "privacy": "records-public-proposal-v1",
}
ADAPTER_PREFIX = {stage: "records-" + stage + "-content-v1" for stage in SCHEMAS}
STRUCTURED_DETECTORS = (
    "search-before-training", "purpose-quality", "external-sharing",
    "retention-over-policy", "audit-gap", "cpra-deadline", "volume-anomaly")


class StageContentError(ValueError):
    pass


def require(condition, reason):
    if not condition:
        raise StageContentError(reason)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def decode(raw):
    try:
        value = json.loads(raw)
    except (ValueError, UnicodeError) as error:
        raise StageContentError("content_not_json") from error
    require(isinstance(value, dict), "content_object_required")
    return value


def _validate_detect(content, subject):
    require(set(content) >= {"schema", "subject_sha256", "detector_version", "unit_count",
                             "text_leads", "structured"}, "detect_fields")
    require(type(content["unit_count"]) is int and content["unit_count"] >= 0, "detect_unit_count")
    require(isinstance(content["text_leads"], list), "detect_text_leads")
    for hit in content["text_leads"]:
        require(isinstance(hit, dict) and isinstance(hit.get("detector"), str) and
                isinstance(hit.get("locator"), dict), "detect_hit_shape")
    structured = content["structured"]
    require(isinstance(structured, dict) and set(structured) == set(STRUCTURED_DETECTORS), "detect_structured_set")
    for name, entry in structured.items():
        require(isinstance(entry, dict) and entry.get("status") in ("evaluated", "skipped", "blocked") and
                isinstance(entry.get("reason"), str), "detect_structured_entry:" + name)


def _validate_review(content, subject):
    digest = content.get("digest")
    require(isinstance(digest, dict), "review_digest_required")
    try:
        validate_digest(digest)
    except ValueError as error:
        raise StageContentError("review_digest_invalid: " + str(error)) from error
    require(digest["sha256"] == subject, "review_digest_subject")
    challenge = content.get("challenge")
    require(isinstance(challenge, dict) and challenge.get("kind") == "review" and
            challenge.get("verdict") in ("pass", "challenge"), "review_challenge_record")


def _validate_compare(content, subject):
    rows = content.get("comparisons")
    require(isinstance(rows, list), "comparisons_list")
    require(isinstance(content.get("event_date"), str) or
            (content.get("event_date") is None and content.get("classification") == "VERSION_OR_APPLICABILITY_UNRESOLVED"),
            "compare_event_date")
    for row in rows:
        require(isinstance(row, dict) and isinstance(row.get("rule_id"), str) and
                row.get("classification") in CLASSIFICATIONS and
                row.get("confidence") in ("verified", "likely", "needs_attorney_review") and
                isinstance(row.get("primary_source"), dict) and
                isinstance(row.get("evidence"), list), "comparison_row")


def _validate_privacy(content, subject):
    require(isinstance(content.get("public_markdown"), str) and content["public_markdown"].strip(),
            "public_markdown_required")
    require(content.get("public_content_sha256") == sha(content["public_markdown"].encode()),
            "public_content_hash")
    manifest = content.get("manifest")
    require(isinstance(manifest, dict) and manifest.get("original_sha256") == subject, "manifest_binding")
    require(content.get("manifest_sha256") == sha(encoded(manifest)), "manifest_hash")


VALIDATORS = {"detect": _validate_detect, "review": _validate_review,
              "compare": _validate_compare, "privacy": _validate_privacy}


class _InstalledContentValidator:
    """Fixed per-stage checker. Identity is (stage, database) so bindings cannot drift."""

    def __init__(self, stage, database):
        self.stage, self.database = stage, str(database)

    @property
    def adapter_id(self):
        return ADAPTER_PREFIX[self.stage] + ":" + sha(self.database.encode())[:24]

    def __eq__(self, other):
        return type(other) is _InstalledContentValidator and (other.stage, other.database) == (self.stage, self.database)

    def __hash__(self):
        return hash((self.stage, self.database))

    def __call__(self, context):
        if context.get("stage") != self.stage:
            return False
        subject = context.get("subject_sha256")
        content = decode(context["content"])
        require(content.get("schema") == SCHEMAS[self.stage], "content_schema:" + self.stage)
        require(content.get("subject_sha256") == subject, "content_subject:" + self.stage)
        from .context_runtime import ledger_binding
        binding = ledger_binding(self.database, subject, self.stage)
        if binding:
            require(content.get("context_stage_sha256") == binding["context_stage_sha256"], "context_stage_binding")
        if content.get("classification") == "VERSION_OR_APPLICABILITY_UNRESOLVED":
            require(context["receipt"]["verdict"] == "challenge", "unresolved_context_cannot_pass")
        VALIDATORS[self.stage](content, subject)
        return True


def install_validators(database):
    """Trusted startup: register the four content validators; return stage -> adapter id."""
    registry = stages._INSTALLED_VALIDATORS
    result = {}
    for stage in SCHEMAS:
        binding = _InstalledContentValidator(stage, database)
        prior = registry.get(binding.adapter_id)
        require(prior is None or prior == binding, "installed_content_binding_conflict:" + stage)
        registry[binding.adapter_id] = binding
        result[stage] = binding.adapter_id
    return result


def current_states(database, subject):
    from .ledger import store
    with store.ledger(database, readonly=True) as con:
        return {row["stage"]: dict(row) for row in
                con.execute("SELECT * FROM stage_state WHERE original_sha256=?", (subject,))}
