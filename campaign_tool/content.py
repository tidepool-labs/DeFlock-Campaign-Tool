"""The shape of one finding before it is staged, and of a campaign's agency list.

``load_finding`` and ``load_agencies`` refuse malformed input with a ``ContentError``; they write nothing.
This is no approval and no legal review: tools/flock_publish_stage.py asks publication_gate for a named approval.
"""
import json
import re
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit


def visible(char):  # refuse controls (except newline/tab), invisible format/bidi chars and line/paragraph separators
    return char in "\n\t" or (unicodedata.category(char) not in ("Cc", "Cf") and char not in "\u2028\u2029")


def plain_text(value):
    return (isinstance(value, str) and len(value) <= 20000 and "<" not in value and ">" not in value
            and all(map(visible, value)))


SLUG = re.compile(r"[a-z][a-z0-9-]{0,63}")
AGENCY_ID = re.compile(r"[a-z]{2}-[a-z0-9-]{1,80}")
SHA256 = re.compile(r"[0-9a-f]{64}")
HOST = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,62}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,62}[A-Za-z0-9])?)+")
MAX_JSON_BYTES = 2 * 1024 * 1024
STARTER_SLUGS = {"index", "agencies", "findings", "sources", "meetings", "about", "glossary", "supporters", "newsletters", "faq", "sharing", "elsewhere", "events"}  # the site's own pages


class ContentError(ValueError):
    """A content file is missing, malformed or not publishable."""


def _read_json(path):
    if path.is_symlink():
        raise ContentError(f"{path.name}: symlinks are not read")
    data = path.read_bytes()
    if len(data) > MAX_JSON_BYTES:
        raise ContentError(f"{path.name}: file too large")
    try:
        return json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ContentError(f"{path.name}: not valid UTF-8 JSON ({exc})") from None


def _require_keys(document, allowed, required, label):
    if not isinstance(document, dict):
        raise ContentError(f"{label}: expected an object")
    unknown = sorted(set(document) - set(allowed))
    if unknown:
        raise ContentError(f"{label}: unknown field(s) {unknown}")
    missing = sorted(set(required) - set(document))
    if missing:
        raise ContentError(f"{label}: missing field(s) {missing}")


def _text(document, key, label):
    if not plain_text(document[key]):
        raise ContentError(f"{label}.{key}: must be plain text without angle brackets")
    if not document[key].strip():
        raise ContentError(f"{label}.{key}: must not be empty")
    return document[key]


def _https(value, label):
    if not isinstance(value, str) or not re.fullmatch(r"https://[A-Za-z0-9./:?&=%_+#~-]+", value):
        raise ContentError(f"{label}: must be an https:// URL")
    host = urlsplit(value).hostname
    if not host or not HOST.fullmatch(host):
        raise ContentError(f"{label}: invalid URL host")
    return value


def utc_moment(value):
    """An ISO timestamp as an aware datetime; a zone-less value is read as UTC."""
    moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _slug(value, label):
    if not isinstance(value, str) or not SLUG.fullmatch(value):
        raise ContentError(f"{label}: must be a lowercase slug (a-z, 0-9, hyphen)")
    return value


# --- findings --------------------------------------------------------------

FINDING_KEYS = {"id", "title", "slug", "summary", "classification", "confidence", "event_date", "sources", "published_at",
                "updated_at", "corrections", "state", "author", "limitations", "counterevidence"}
SOURCE_KEYS = {"sha256", "locator", "title", "rule_id"}
EDIT_MARKER = re.compile(r"\[\s*EDIT\s+ME\s*:", re.IGNORECASE)  # "[EDIT ME: ...]" placeholders, any case/spacing
LEGAL_TERMS = re.compile(r"\b(violat\w*|illegal\w*|unlawful\w*|broke\s+the\s+law|criminal\w*)\b", re.IGNORECASE)


def _marked(value):
    if isinstance(value, str):
        return bool(EDIT_MARKER.search(value))
    return any(map(_marked, value.values() if isinstance(value, dict) else value if isinstance(value, list) else ()))


def load_finding(document, label):
    """Refuse a finding the site should not show. tools/flock_publish_stage.py, the one caller, always sends these keys."""
    _require_keys(document, FINDING_KEYS | {"agency_id"}, FINDING_KEYS, label)
    if (document["state"], document["confidence"], document["corrections"], document["updated_at"]) != ("published", "verified", [], None):
        raise ContentError(f"{label}: expected a first publication, state published and confidence verified")
    if document["classification"] not in ("documented_fact", "information_gap"):
        raise ContentError(f"{label}.classification: choose documented_fact or information_gap")
    if _slug(document["slug"], f"{label}.slug") in STARTER_SLUGS:
        raise ContentError(f"{label}.slug: {document['slug']!r} is reserved")
    for key in ("title", "summary", "author"):
        _text(document, key, label)
    for key in ("limitations", "counterevidence"):
        if not isinstance(document[key], list) or len(document[key]) > 100 or not all(map(plain_text, document[key])):
            raise ContentError(f"{label}.{key}: must be a list of at most 100 plain-text strings")
    if not isinstance(document["sources"], list) or not document["sources"]:
        raise ContentError(f"{label}.sources: a finding needs at least one source")
    for index, source in enumerate(document["sources"]):
        item = f"{label}.sources[{index}]"
        _require_keys(source, SOURCE_KEYS, SOURCE_KEYS, item)
        if not SHA256.fullmatch(str(source["sha256"])):
            raise ContentError(f"{item}.sha256: must be 64 lowercase hex characters")
        _text(source, "locator", item)
    for key, read in (("published_at", utc_moment), ("event_date", lambda day: datetime.strptime(day, "%Y-%m-%d"))):
        try:
            read(document[key])
        except (AttributeError, TypeError, ValueError):
            raise ContentError(f"{label}.{key}: invalid ISO-8601 value {document[key]!r}") from None
    agency_id = document.get("agency_id")
    if agency_id is not None and not AGENCY_ID.fullmatch(str(agency_id)):
        raise ContentError(f"{label}.agency_id: invalid agency identifier")
    # both name the field only, never the matched words
    if marked := sorted(key for key, value in document.items() if _marked(value)):
        raise ContentError(f"{label}: edit marker left in {marked}")
    if claims := [key for key in ("summary", "title") if LEGAL_TERMS.search(unicodedata.normalize("NFKC", document[key]))]:
        raise ContentError(f"{label}: legal conclusion wording in {claims}")


# --- agencies --------------------------------------------------------------

AGENCY_KEYS = {"agency_id", "name", "kind", "jurisdiction_name", "records_url", "records_email",
               "portal", "selected", "verified", "sources", "slug", "profile", "place_fips",
               "flock_transparency_slug", "muckrock_agency_id", "notes", "verification", "asked"}
PROFILE_KEYS = {"vendor", "status", "summary", "cameraCount", "facts", "open", "flags", "contract", "contract_check", "alpr_policy", "policy_check",
                "policy_search", "transparency", "funding", "reports", "pre_implementation_meeting", "sharing"}


def _agency_slug(agency):
    if "slug" in agency:
        return _slug(agency["slug"], f"agencies[{agency.get('agency_id')}].slug")
    prefix, _, rest = agency["agency_id"].partition("-")
    return _slug(rest[:64], f"agencies[{agency['agency_id']}] derived slug")


def load_agencies(document, label):
    if not isinstance(document, list) or len(document) > 500:
        raise ContentError(f"{label}: must be a list of agencies")
    agencies, ids, slugs = [], set(), set()
    for index, entry in enumerate(document):
        item = f"{label}[{index}]"
        _require_keys(entry, AGENCY_KEYS, {"agency_id", "name"}, item)
        if not isinstance(entry["agency_id"], str) or not AGENCY_ID.fullmatch(entry["agency_id"]):
            raise ContentError(f"{item}.agency_id: invalid agency identifier")
        if entry.get("selected", True) is not True:
            continue
        _require_keys(entry.get("portal") or {}, {"vendor", "url"}, (), f"{item}.portal")
        _require_keys(entry.get("profile", {}), PROFILE_KEYS, (), f"{item}.profile")
        slug = _agency_slug(entry)
        if entry["agency_id"] in ids or slug in slugs:
            raise ContentError(f"{item}: duplicate agency_id or slug")
        ids.add(entry["agency_id"])
        slugs.add(slug)
        agencies.append({"agency_id": entry["agency_id"], "slug": slug, "name": _text(entry, "name", item)})
    return agencies


def load_campaign_agencies(root):
    """The campaign's loaded agencies: content/agencies.json, or [] when there is none."""
    path = Path(root) / "content" / "agencies.json"
    if path.is_file():
        return load_agencies(_read_json(path), "content/agencies.json")
    return []
