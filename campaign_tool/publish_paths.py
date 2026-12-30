"""PUBLISH_PATHS: one entry for every code path that emits an artefact a member of the public could read, or that feeds one.

Declarative data; the only behaviour is pure marker admission (check_marker refuses a blank or empty marker). tests/test_publish_path_coverage.py drives each entry with a synthetic email, phone and plate and
proves it refuses; fails on an emitting module or function that is not named here; and fails on a second copy of the patterns.
Add the entry for a new output path in the same change that adds the path.

What this does NOT prove: the patterns have deliberate blind spots (bare 10-digit runs and plain-word emails are not matched),
so a registered path that passes the lint can still carry personal data. The registry covers paths, not detection. It sits under
the human publish gate and BF-df-redaction's sign-off, never in place of them.

Fields: id; module (repo path); entry_point; artefact_kind (page|feed|card|report|brief|draft|export); audience (public|pre-public);
lint (privacy|privacy+legal: privacy refuses, the legal-claim guard only flags and never refuses); redaction_required; marker
(nonblank text, or a nonempty tuple of nonblank texts, the module source must keep: each lint call); driver (how the test feeds
it); note.

EMISSION_SITES binds every Python function that writes a file inside a registered module to a registry id. A new writer fails the
test until it is added here.
"""


MARKER_ERROR = "publish path marker must be nonblank text or a nonempty tuple of nonblank texts"


def check_marker(marker):
    """Refuse a marker that names no source text to look for. Pure: no coercion, no normalisation, nothing echoed."""
    texts = marker if isinstance(marker, tuple) else (marker,)
    if not texts or not all(isinstance(text, str) and text.strip() for text in texts):
        raise ValueError(MARKER_ERROR)
    return marker


def _entry(id, module, entry_point, kind, audience, lint, marker, driver, note):
    check_marker(marker)
    return {"id": id, "module": module, "entry_point": entry_point, "artefact_kind": kind, "audience": audience, "lint": lint,
            "redaction_required": True, "marker": marker, "driver": driver, "note": note}


PUBLISH_PATHS = (
    _entry("instagram-drafts", "campaign_tool/social_instagram.py", "build_instagram", "draft", "pre-public", "privacy", "refusal(",
           "instagram", "kit/instagram/: images and captions linted before writing; nothing under public/"),
    _entry("instagram-publisher", "campaign_tool/social_publish.py", "run", "card", "public", "privacy", "refusal(",
           "instagram_publisher", "approved JPEGs staged by digest; public copy re-linted, publication gated off by default"),
    _entry("flock-report", "tools/flock_report.py", "lint", "report", "pre-public", "privacy+legal", "privacy.", "report",
           "private report lint"),
    _entry("flock-page", "tools/flock_page.py", "lint", "page", "pre-public", "privacy+legal", "privacy.", "page", "story page lint"),
    _entry("flock-publish", "tools/flock_publish.py", "finding_errors", "page", "pre-public", "privacy+legal", "text_rules", "publish",
           "PUBLISH.json finding text rules"),
    _entry("flock-publish-stage", "tools/flock_publish_stage.py", "stage", "page", "pre-public", "privacy+legal", "text_rules", "stage",
           "staged site text"),
    _entry("flock-email", "tools/flock_email.py", "lint", "draft", "pre-public", "privacy", "privacy.categories", "email",
           "outbound-email draft rules; never sent by this repo"),
)

# (registry id, module, function): every function that writes a file inside a registered Python module.
EMISSION_SITES = (
    ("instagram-drafts", "campaign_tool/social_instagram.py", "build_instagram"),
    ("instagram-drafts", "campaign_tool/social_instagram.py", "_png"),
    ("instagram-drafts", "campaign_tool/social_instagram.py", "_write_text"),
    ("instagram-publisher", "campaign_tool/social_publish.py", "_enqueue"),
    ("instagram-publisher", "campaign_tool/social_publish.py", "_publish"),
    ("instagram-publisher", "campaign_tool/social_publish.py", "_render_jpeg"),
    ("instagram-publisher", "campaign_tool/social_publish.py", "_write_bytes"),
    ("flock-email", "tools/flock_email.py", "draft"),
    ("flock-page", "tools/flock_page.py", "build"),
    ("flock-publish", "tools/flock_publish.py", "export"), ("flock-publish", "tools/flock_publish.py", "recheck"),
    ("flock-publish", "tools/flock_publish.py", "change"),
    ("flock-publish-stage", "tools/flock_publish_stage.py", "link"), ("flock-publish-stage", "tools/flock_publish_stage.py", "stage"),
    ("flock-report", "tools/flock_report.py", "write_report"), ("flock-report", "tools/flock_report.py", "region"),
    ("flock-report", "tools/flock_report.py", "write"),
)
