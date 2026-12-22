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


GATE = "_privacy_gate(model, cfg)"
PUBLISH_PATHS = (
    _entry("site-pages", "campaign_tool/site.py", "_plan_site", "page", "public", "privacy+legal", GATE, "site",
           "every HTML page; gate runs on the content model, site.json, sources and agencies before anything renders"),
    _entry("atom-feed", "campaign_tool/site.py", "Site.feed_xml", "feed", "public", "privacy+legal", GATE, "site", "feed.xml"),
    _entry("agency-feeds", "campaign_tool/site.py", "Site.agency_feeds", "feed", "public", "privacy+legal", GATE, "site",
           "findings/agency/<slug>.xml"),
    _entry("agency-meetings-calendars", "campaign_tool/site.py", "Site.meetings_ics", "feed", "public", "privacy", GATE, "site",
           "agencies/<slug>.ics"),
    _entry("corrections-feed", "campaign_tool/site.py", "Site.corrections_feed_xml", "feed", "public", "privacy+legal", GATE, "site",
           "corrections.xml"),
    _entry("events-calendar", "campaign_tool/site.py", "Site.events_ics", "feed", "public", "privacy", GATE, "site", "events.ics"),
    _entry("open-graph-meta", "campaign_tool/site.py", "Site.finding_html", "page", "public", "privacy+legal", GATE, "site",
           "og:/twitter: meta tags on each finding page"),
    _entry("agency-cards", "campaign_tool/agency_cards.py", "render", "card", "public", "privacy+legal", GATE, "site",
           "agency-cards.js, built inside the site plan"),
    _entry("data-exports", "campaign_tool/site.py", "Site.findings_json", "export", "public", "privacy+legal", GATE, "site",
           "data/findings.json, .csv, sources, meetings, agencies, data/cameras.csv"),
    _entry("map-geojson", "campaign_tool/site.py", "_plan_site", "export", "public", "privacy", GATE, "site",
           "camera, city and county GeoJSON copies; all decoded JSON text is linted before any write"),
    _entry("newsletter-draft", "campaign_tool/newsletter/draft.py", "build_draft", "draft", "pre-public", "privacy+legal",
           ("_EMAIL.search(blob)", "_PHONE.search(blob)", '"plate" in categories(blob)'), "newsletter",
           "pre-public: the draft is linted as the last step before it is returned"),
    _entry("social-drafts", "campaign_tool/social.py", "_write_drafts", "draft", "pre-public", "privacy+legal", "refusal(", "social",
           "kit/social/: finding, meeting, outcome and campaign-event drafts; nothing under public/"),
    _entry("instagram-drafts", "campaign_tool/social_instagram.py", "build_instagram", "draft", "pre-public", "privacy", "refusal(",
           "instagram", "kit/instagram/: images and captions linted before writing; nothing under public/"),
    _entry("flock-report", "tools/flock_report.py", "lint", "report", "pre-public", "privacy+legal", "privacy.", "report",
           "private report lint"),
    _entry("flock-page", "tools/flock_page.py", "lint", "page", "pre-public", "privacy+legal", "privacy.", "page", "story page lint"),
    _entry("flock-publish", "tools/flock_publish.py", "finding_errors", "page", "pre-public", "privacy+legal", "text_rules", "publish",
           "PUBLISH.json finding text rules"),
    _entry("flock-publish-brief", "tools/flock_publish_brief.py", "brief", "brief", "pre-public", "privacy",
           ("publish.privacy.EMAIL.search(body)", "publish.privacy.PHONE.search(body)", "publish.privacy.PLATE.search(body)"), "brief",
           "agency brief; email, phone and plate"),
    _entry("flock-publish-stage", "tools/flock_publish_stage.py", "stage", "page", "pre-public", "privacy+legal", "text_rules", "stage",
           "staged site text"),
    _entry("flock-email", "tools/flock_email.py", "lint", "draft", "pre-public", "privacy", "privacy.categories", "email",
           "outbound-email draft rules; never sent by this repo"),
    _entry("agency-brief", "campaign_tool/agency_brief.py", "build_brief", "brief", "pre-public", "privacy+legal",
           ("refusal(", "legal_notes("), "agency_brief",
           "kit/briefs/: private printable meeting brief from published content; linted per row and on both outputs before any write"),
    _entry("meeting-comment-publish", "campaign_tool/meeting_comment_publish.py", "publish", "page", "pre-public", "privacy+legal",
           "comment_text_problems(", "meeting_comment",
           "content/meetings/<id>.json submitted_comment: the exact recorded text, linted per line before the one atomic write; "
           "the site-pages gate covers the final page"),
    _entry("readiness-snapshot", "campaign_tool/cli.py", "readiness", "report", "pre-public", "privacy", "categories(sentence)",
           "readiness", "readiness JSON: next-action sentences are linted"),
)

# (registry id, module, function): every function that writes a file inside a registered Python module.
EMISSION_SITES = (
    ("site-pages", "campaign_tool/site.py", "build_site"), ("site-pages", "campaign_tool/site.py", "_write"),
    ("site-pages", "campaign_tool/site.py", "_copy"),
    ("newsletter-draft", "campaign_tool/newsletter/draft.py", "write_draft"),
    ("social-drafts", "campaign_tool/social.py", "_write_drafts"),
    ("instagram-drafts", "campaign_tool/social_instagram.py", "build_instagram"),
    ("instagram-drafts", "campaign_tool/social_instagram.py", "_png"),
    ("agency-brief", "campaign_tool/agency_brief.py", "_write_file"),
    ("meeting-comment-publish", "campaign_tool/meeting_comment_publish.py", "publish"),
    ("readiness-snapshot", "campaign_tool/cli.py", "readiness"),
    ("flock-email", "tools/flock_email.py", "draft"),
    ("flock-page", "tools/flock_page.py", "build"),
    ("flock-publish", "tools/flock_publish.py", "export"), ("flock-publish", "tools/flock_publish.py", "recheck"),
    ("flock-publish", "tools/flock_publish.py", "change"),
    ("flock-publish-brief", "tools/flock_publish_brief.py", "link"),
    ("flock-publish-stage", "tools/flock_publish_stage.py", "link"), ("flock-publish-stage", "tools/flock_publish_stage.py", "stage"),
    ("flock-report", "tools/flock_report.py", "build"), ("flock-report", "tools/flock_report.py", "region"),
    ("flock-report", "tools/flock_report.py", "write"),
)
