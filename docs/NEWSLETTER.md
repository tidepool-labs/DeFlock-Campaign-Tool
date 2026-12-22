# Newsletter

Newsletter drafts for an organizer to review and send by hand; the tool never sends and never reads, imports
or edits a subscriber list. Code: `campaign_tool/newsletter/`.

The signup form on the public site is set in `content/site.json` ([SITE-CONTENT.md](SITE-CONTENT.md)); the CSP, CAPTCHA
and test-signup checks are steps 8 and 9 of [CLOUDFLARE.md](CLOUDFLARE.md).

## Drafts

A draft is built from a manifest:

```json
{"schema_version": 1,
 "campaign": {"name": "...", "base_url": "https://..." | null, "county_name": "..."},
 "since": "<ISO start of the window>" | null,
 "findings": [{"title", "summary", "classification", "confidence", "path", "published_at", "corrected",
               "corrections"?: [{"date": "YYYY-MM-DD", "note"}]}],
 "meetings": [{"body", "starts_at", "agenda_item", "agenda_url", "relevance"}]}
```

`corrections` is optional; `--from-content` sets it. When present
it is a list of at most 50 objects with a `YYYY-MM-DD` `date` and a string `note`; anything else
is refused naming `findings[i].corrections[j]`.

Only published or corrected findings since the last send and upcoming meetings appear. No
subscriber, correspondence, original or credential data is in the manifest.
`build_draft` applies that window itself (findings with `published_at >= since`, meetings with
`starts_at >= now`, soonest first) and reports what it left out in `excluded`.

`campaign_tool.newsletter.build_draft(manifest)` turns it into a draft and
returns `{"subject", "html", "text", "counts"}`. The body is rendered from a Markdown subset
through `markdown_lite`, so raw HTML never reaches the draft; the only post-render addition is
Brevo's `{{ unsubscribe }}` placeholder, inserted exactly once outside any manifest text. The
builder refuses manifests with angle brackets, email addresses or phone-like numbers, script
content, non-https links or over-long fields (`DraftError`).

Offline: `python3 -m campaign_tool.newsletter --directory D [--manifest FILE | --from-content
[--since YYYY-MM-DD]]` writes `kit/newsletter-draft.html`, `.txt` and `.json`. `--from-content`
builds the manifest from `content/`: published findings (`/findings/<slug>.html`, corrected
when they carry corrections) and meetings not `cancelled`; `--since` (UTC midnight) needs it.
The window above still applies, with one addition: a finding published before `--since` whose
latest correction is dated on or after that day is listed under "Corrections" as
`TITLE: corrected DATE — NOTE (link)` (note capped at 200 characters), is not counted as a new
finding or in the subject, and is counted in the JSON's `corrections_listed` (present only when
non-zero). A finding published and corrected after `--since` stays a new finding marked
"(corrected)". Without either flag it renders the empty template from `campaign.json`. The JSON
names its `source` (`content`, `manifest` or `template`). Nothing is sent.
`--site PUBLIC` (an existing folder, not a symlink, else `Stopped:` exit 1 and no draft) then checks
every campaign-site link of the written draft against that built `public/`: HTML links under `base_url`
(finding pages, `#ids`, the home link) or, without `base_url`, the plain-text `/findings/...` paths,
using the `build --check` resolver. The JSON gains `site_links` (`public`, `checked`, `external_skipped`,
`missing` as `{link, reason}` with `no_page` or `no_fragment`); each missing link is also printed to
stderr as `newsletter: link LINK not in PUBLIC (REASON)` and the exit is 3. Other hosts are only counted.

`--from-content` also lists, under **Decisions** (after New findings and Corrections, before Upcoming meetings),
each meeting outcome an organizer recorded with `meetings-outcome` (see MEETINGS.md) on or after
the `--since` day (all of them without `--since`), oldest first: body, date, result label, vote
when given and an "Official record" link to the https source. Only recorded outcomes appear; a
meeting without one is never described as decided. At most 8 lines, then "and N more on the
site."; `counts.decisions` is present only when the section is. A manifest without the
`decisions` key renders without it.

`--from-content` also lists, under **Records requests** (after New findings and Corrections, before
Decisions), each public `asked` item from `content/agencies.json` whose `asked_on` or `updated_on` is on
or after the `--since` day (all of them without `--since`) and not after the day the draft is built;
an item dated after the build day is left out. Each line is `AGENCY: TOPIC — SENTENCE`, where SENTENCE
is the agency page's own state sentence (`site.asked_sentence`, so the newsletter and the site never
disagree), followed by an "Agency page" link only when `campaign.base_url` is set (the agency's
`/agencies/<slug>.html` page, else its `/agencies.html#<slug>` anchor; never a relative link). The
organizer `note` and everything under `kit/` are never read. Newest activity first; at most 8 lines,
then "and N more on the site."; the heading is omitted when no item is kept and `counts.requests` is
present only when the section is. A manifest without the `requests` key renders without it;
a `requests` that is not a list is refused (`DraftError`).

`--from-content` also lists, under **New in the records library** (after Records requests, before
Decisions), each `content/sources.json` entry whose `received_at` day is on or after the `--since` day (all
of them without `--since`) and not after the day the draft is built. Each line is `**TITLE** (AGENCY), received
YYYY-MM-DD, record PREFIX`, with a "Public copy" link when the entry has a `public_url` and a "Sources page"
link (`/sources.html#<fragment>`) only when `campaign.base_url` is set. AGENCY is the agency name, else the
agency id the sources page shows. Only the 12-character record number is shown, never the full hash, `note`,
`pages` or the public-copy check. Newest first; at most 12 lines, then "and N more on the sources page.";
the heading is omitted when no entry is kept and `counts.records` is present only when the section is.
A manifest without the `records` key renders without it; a `records` that is not a list, or a
prefix that is not 12 lowercase hex characters, is refused (`DraftError`).

`--from-content` also adds a **Camera map** section (after New in the records library, before Decisions) when
`content/map/history.json` (DF0137-13) has a record whose `recorded_on` day is on or after the `--since` day
(any day without `--since`) and not after the day the draft is built. Lines: `N community-mapped points
(ownership unconfirmed), OpenStreetMap data of DAY.` (DAY is the `osm_base` day, else `recorded_on`) with a
"Cameras page" link only when `campaign.base_url` is set; `Since PREVIOUS: A added, R removed.` (omitted for the
first record ever; PREVIOUS is the record just before it on any date); and, when both records have `by_city`,
`CITY: OLD → NEW` for each city whose count changed, sorted by city, at most 8 lines then "and N more on the
cameras page.". The section is omitted when no record is in the window, and when the in-window record has `added`
and `removed` both 0 and the same `by_city` as the previous one; `counts.map` is 1 only when it is shown. The
manifest's `map` key (`records`, `label`, `path`) exists only when the history has a record. A `map` that is not an object, `map.records` that is not a list or a
malformed record is refused (`DraftError`). The wording never says cameras were installed and names no owner.

Under each upcoming meeting `--from-content` adds one indented line. With participation facts an
organizer verified (see MEETINGS.md) it reads `How to take part: In person: yes|no; Remote: HOW;
Written comments: HOW, by DEADLINE; Speaker limit: N minutes (checked DAY) [Official details](URL)`,
each part only when the source states it, the deadline in the meeting's own UTC offset. A deadline
already passed when the draft is built is left out (`excluded.comment_deadlines_passed`); a `how`
holding an email address or phone number is never copied ("see official details",
`excluded.contact_text_withheld`). Without verified facts: "Check the posted agenda for how to comment."

### Offline sends

The tool never sends. After sending `kit/newsletter-draft.html` (or `.txt`) by hand, record it
with `python3 -m campaign_tool.newsletter --directory D --record-sent YYYY-MM-DD` (a flag form of
`newsletter sent --date D`; it cannot be combined with `--manifest`, `--from-content` or `--since`).
It appends `{"sent_on", "draft_sha256", "subject", "recorded_at"}` to the private
`kit/newsletter-sent.json` (mode 0600, at most 1000 issues), where `draft_sha256` is the sha256 of
`kit/newsletter-draft.json`, which holds the draft's subject, HTML and text. It refuses a date that
is not a real day, after today or before 2000-01-01; a missing, linked or over-4 MiB draft; a
draft already recorded (naming its date); and a date earlier than the last record, so records stay
in date order. A linked, non-regular or malformed `kit/newsletter-sent.json` is refused
(`kit/newsletter-sent.json unreadable: ...`) and never reset or rewritten. Afterwards
`--from-content` without `--since` starts the day after the last recorded send (UTC midnight); an
explicit `--since` wins. The draft JSON output names where the window came from in `since_from`:
`"record"`, `"flag"` or `null`.

### Draft provenance and `--check` (DF1622-13)

`--from-content` (only it) also saves a private `provenance` object in `kit/newsletter-draft.json`. It is never in
`public_archive`, the `.html`, the `.txt`, the subject or any public file (a kept issue copy in `kit/newsletter-issues/` keeps it
privately; the archive projection does not). Shape: `{schema_version: 1, built_at, since, findings: [...], meetings: [...]}`.
`built_at` is the build's UTC instant and `since` the saved window start or `null`. Each `findings` entry has `id`, `slug`,
`published_at`, `section` (`new` for every finding counted under New findings, including those folded into "and N more", or
`correction` for each older finding listed under Corrections) and `corrections`, the finding's `[{date, note}]` exactly as loaded.
Each `meetings` entry has the content meeting `id`, `starts_at` and `agenda_url` for every upcoming meeting the draft counts.
`--manifest` drafts and the template draft carry no provenance: `build_draft(...,
provenance=True)` is an explicit opt-in and the default output is byte-identical to before.

`python3 -m campaign_tool.newsletter --directory D --check [--json]` reads that draft (a symlink or non-regular file is refused)
and the current `content/`, and takes no action and no other flag. It names a listed finding now withdrawn or unpublished, whose
corrections differ (dates added or removed shown, never the notes), or whose slug or published time changed; a listed meeting now
cancelled, rescheduled (old and new start), removed, with a changed agenda link or already started; and a published finding
inside the draft's `since` window (or corrected in it) and an upcoming non-cancelled meeting that the draft does not list. Each
line ends with the rebuild command (`... --from-content`, plus the saved `--since`). With no difference it prints
`draft matches current content (findings, corrections and meetings; requests, records, map and decisions not checked)` and exits 0.
A draft without provenance, or with a `schema_version` other than 1, prints
`not checked: this draft has no content provenance; rebuild it with newsletter --from-content` and exits 3, never the match line.
Exit 3 is any difference; 1 is no draft, an unreadable or malformed draft, or unreadable content; 2 is a usage error. `--json`
prints `{status: match|different|not_checked, message, differences: [{kind, id, reasons, rebuild_command}]}`. This compares
content only: it does not prove the rendered text is unedited and checks nothing about requests, records, the map or decisions.

### Campaign events (DF1107-09)

With `--from-content`, events from `content/events.json` (DF1107-08) get a `## Campaign events` section after the upcoming meetings. An event is listed when its start instant is at or after both the draft time and `--since` (or the day after the last recorded send), and at most 30 days after the draft time; both ends are inclusive. Events already started, past or later than 30 days are left out; end times play no part. Entries are soonest first (then by id), at most 50, each with title, date and time in the event's own UTC offset (`Wed Mar 10, 2027 19:00 UTC-08:00`), its venue or `Online`, and a link to its `events.html#event-<id>` anchor (absolute with `base_url`, otherwise the plain path). Descriptions, accessibility notes and registration links are never copied. HTML, text and the public archive carry the same entries.

With no events file, an empty file or no event starting at or after the draft time, the draft is byte-identical to one without this feature. When events start later than the window allows, the draft is still unchanged but the JSON `excluded.events_outside_window` names how many were left out; when the section appears the count also includes past events and `counts.events` holds the listed total. `newsletter --site PUBLIC` checks that `events.html` and each listed anchor exist.

### Finding updates and agency actions (DF1109-06)

With `--from-content` the manifest gains `updates` and `actions` only when an entry falls in the draft window: the `--since` day as written (or the day after the last recorded send) through the build day, both inclusive; without a start every entry not dated after the build day. `updates` rows are exactly `{title, path, date, note}`: one per dated Update (DF0022-06) of a published finding, including an older finding, a finding also listed as new or corrected, and several Updates on one day; the note is copied in full (at most 400 characters), never truncated or replaced by a correction note. `actions` rows are exactly `{agency, kind, as_stated, date, source_url}` from `content/agency-actions.json` (DF0237-01) as loaded for the public site: the agency name, the English kind label (`Policy adopted`, ...), the official source's own words, the action's `on` day and its official https link. No `agency_id`, `checked_on`, other agency field or anything under `kit/` is copied. Both lists are newest first; updates then by title and path, actions then by agency, kind and link; equal rows keep their stored order.

`build_draft` validates every supplied row before applying the same window (so a malformed old row is refused too): wrong type, a missing or extra key, a day that is not a real `YYYY-MM-DD`, a bad path or link, a kind that is not an action label, a note failing the Update note rules, or an email, phone or plate pattern is refused (`DraftError`) naming `updates[i].FIELD` or `actions[i].FIELD`, never the value. After Corrections (or after New findings when there are none), before Records requests, it renders `## Updates to earlier findings` with `- **TITLE**, updated DATE — NOTE` and a "Read the finding" link (the plain path without `base_url`), then `## What agencies did` with `- **AGENCY**, DATE: KIND — AS_STATED [Official source](URL)`. Supplied text stays literal (`*`, `[`, `]` and `\` are escaped, never links or emphasis). Every kept entry is shown; `counts.updates` and `counts.actions` are present only with their section. Nothing is inferred from an action: no success, legal conclusion or campaign credit. HTML, text and `public_archive` carry the same lines; a manifest or template draft without these keys, or with `null`, `[]` or only entries outside the window, is byte-identical to before.

Provenance and `--check` do not cover these sections: an Update-only or action-only change adds nothing to `provenance` and does not make `--check` report a difference, and its match line still names only findings, corrections and meetings.

### Kept issues and the local public archive (DF1952-09)

`newsletter sent --date D` and `--record-sent D` are one writer. Besides the record it keeps the draft's exact bytes as
the private `kit/newsletter-issues/D.json` (folder mode 0700, file 0600, created exclusively, never overwritten), and the
record's `draft_sha256` is the sha256 of those bytes. One issue per day: a second record for a recorded day is refused,
even for a different draft (older histories with two issues on one day stay readable but cannot be archived). A symlinked
folder or target, a non-regular file or a copy with no matching record (a crash between the two writes) is refused and
never overwritten or adopted. If recording fails after the copy was created, that copy is removed again. There is no
lock and no cross-file transaction: run one recording at a time. Nothing deletes or changes the current draft.

`--from-content` (and only it) also stores `public_archive` `{schema_version, title, body_md}` inside the draft JSON: the
Markdown exactly as assembled before the consent footer (intro, findings, corrections, requests, library, map with its
"ownership unconfirmed" wording, decisions, meetings, site link and the not-legal-advice sentence). The footer, sender and
unsubscribe wording, review flags, counts and excluded notes are never in it, and the HTML and text are unchanged. Default
and `--manifest` drafts have no such key, so their bytes are unchanged and they can be kept but not archived.

`newsletter archive --date D` checks one issue (exactly one record for D, a regular kept copy of the recorded hash, a valid
projection) and prints it, writing nothing. `newsletter archive --date D --publish` then writes only
`{schema_version, sent_on, title, body_md}` to `content/newsletters/D.json`. `--publish` means a local, reviewable content
file, not hosting or sending: read that file, commit it and run `build` yourself. It never replaces a file, never falls
back to the current draft or current content, and refuses an issue without a projection (draft again with
`--from-content` and record that one; old copies are never reconstructed). Hash equality shows the bytes are the recorded
ones, not that anyone reviewed them. Usage errors (an action mixed with drafting flags, `--publish` without `archive`)
exit 2; refusals print `Stopped:` and exit 1. Output is one JSON document with `"sent": false`.

## Not done

Sending, A/B or segment sends, any transactional mail, and subscriber lists, exports or preference pages: those stay with
the newsletter provider.

## Consent footer

The draft's closing lines are the campaign's own reviewed wording, `campaign.consent_footer` in the manifest
(why the reader receives this, who sends it and from where; it must keep the sentence "Unsubscribe at any time."
so the provider link lands there). Without it the engine appends a clearly marked template footer and the draft's
JSON says `"consent_footer": "template"`: do not send the engine's wording as a campaign's consent statement.
