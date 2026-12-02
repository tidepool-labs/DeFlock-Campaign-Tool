"""Fixed UI strings of the content-model site, replaceable by an organizer-reviewed ``content/labels.json``.

``DEFAULTS`` is the exact English the pages always used, so a site without labels.json is byte-identical. The tool
translates nothing: an organizer supplies reviewed wording key by key; see docs/SITE-CONTENT.md ("Labels")."""
import re
from html import escape

from .content import ContentError

MAX_LABELS_BYTES, MAX_LABEL_CHARS = 64 * 1024, 300
CLASSIFICATION_LABELS = {"documented_fact": "Documented fact", "apparent_conflict": "Apparent conflict",
                         "confirmed_conflict": "Confirmed conflict", "information_gap": "Information gap",
                         "redaction": "Redaction", "agency_assertion": "Agency assertion", "no_conflict": "No conflict found"}
CONFIDENCE_LABELS = {"verified": "Verified against the record", "likely": "Likely; awaiting further records"}
KIND_LABELS = {"sheriff": "County sheriff", "police": "City police", "chp": "State highway patrol",
               "campus_police": "Campus police", "district_attorney":
               "District attorney", "county_board": "County board", "city_council": "City council", "other": "Other public body"}
DEFAULTS = {
    "nav.label": "Site", "nav.home": "Home", "nav.agencies": "Agencies", "nav.findings": "Findings",
    "corrections_policy.request_heading": "Ask for a correction",
    "corrections_policy.request_include": ("Include the link to the page, what is wrong, and a source if you have one. "
                                           "Do not send personal information about anyone else."),
    "corrections_policy.request_privacy": ("If a page shows personal information about a private person, say so in the first line; "
                                           "that page is reviewed first."),
    "corrections_policy.request_review": ("An organizer reviews every request against the cited records. A change is listed below "
                                          "with its date. A request that is not accepted gets a reply saying why."),
    "corrections_policy.email": "Send your request by email to {email}.",
    "corrections_policy.no_address": ("This campaign has not published a contact address, so correction requests "
                                      "cannot be made through this site yet."),
    "corrections_policy.request_subject": "Correction request",
    "corrections_policy.copyright_heading": "Copyright concerns",
    "corrections_policy.copyright_include": ("Identify the copyrighted work, the link to the page containing the material, "
                                            "your contact details, and a good-faith statement that the use is not authorized "
                                            "by the copyright owner, its agent, or the law."),
    "corrections_policy.copyright_review": "An organizer reviews copyright concerns. This guidance is not legal advice.",
    "corrections_policy.copyright_subject": "Copyright notice",
    "corrections_policy.osm": "Community-mapped camera points are corrected in {osm}.",
    "corrections_policy.osm_link": "OpenStreetMap",
    "nav.sources": "Sources", "nav.meetings": "Meetings", "nav.about": "About", "nav.corrections": "Corrections",
    "nav.home_page": "Home page", "nav.topics": "Topics", "header.skip": "Skip to content", "header.attend": "Attend a meeting",
    "footer.credit": "{name} is an independent local initiative. Built with DeFlock Campaign Tool.",
    "footer.contact": "Contact:", "footer.feed": "Findings feed", "footer.sitemap": "Sitemap", "footer.search": "Search",
    "footer.license": "Data and text:", "license.csv_note": "(license: {name})",
    "license.about": "Text and data on this site are published under {license}.",
    "license.about_camera": "Camera points: \u00a9 {osm}, {odbl}.",
    "search.title": "Search", "search.description": "Search the published findings and the source library",
    "search.label": "Search findings and sources",
    "search.intro": ("Looks through the titles, summaries and agency names of published findings and the titles of the "
                     "sources they cite. Everything is matched in your browser; what you type is not sent anywhere."),
    "search.fallback": "Search needs JavaScript. Without it, browse the {findings} or the {sources}.",
    # DF1109-09: used instead of search.label/intro/description, plus the fallback's extra links, only when the site
    # has an agency page or a staged meeting (search.js then also finds agencies and meetings).
    "search.label_all": "Search findings, sources, agencies and meetings",
    "search.intro_all": ("Looks through the titles, summaries and agency names of published findings, the titles of the "
                         "sources they cite, the names and kinds of agencies, and the body, agenda item and date of "
                         "meetings. Everything is matched in your browser; what you type is not sent anywhere."),
    "search.description_all": "Search the published findings, the source library, agencies and meetings",
    "search.fallback_more": "Also browse: {links}.",
    "footer.privacy": "Privacy", "footer.glossary": "Glossary", "privacy.title": "Privacy",
    "privacy.signup_policy": "Read the provider's privacy policy",
    "privacy.lead": "What this site loads, whether it stores anything on your device, and where a signup goes.",
    "privacy.scripts": "Scripts, stylesheets and fonts are served from this site only. This site loads no third-party scripts.",
    "privacy.cookies": "This site sets no cookies and runs no analytics or tracking scripts.",
    "privacy.map": "The interactive map loads its style and map tiles from these hosts, which your browser contacts when it opens: {hosts}.",
    "privacy.signup": "Your email address goes to {host} when you submit the signup form; this site never receives it.",
    "privacy.contact": "Privacy contact:", "privacy.no_contact": "This campaign has not published a privacy contact.",
    "privacy.notice": "This page is generated from the site's build settings. It is not legal advice and not a reviewed privacy policy.",
    "title.feed": "Findings", "title.home": "Home", "title.agencies": "Agencies",
    "title.agencies_description": "Public bodies covered by the campaign", "title.findings": "Findings",
    "title.findings_description": "Published, source-linked findings", "title.corrections": "Corrections",
    "title.corrections_description": "Every correction issued on a published finding",
    "title.not_found": "Page not found", "title.not_found_description": "This page does not exist on this site.",
    "title.sources": "Sources", "title.sources_description": "Hashed source records behind published findings",
    "title.meetings": "Meetings", "title.meetings_description": "Public meetings and comment kits",
    "title.meeting_description": "Public meeting and comment kit", "title.about": "About",
    "title.about_description": "About the campaign", "title.topics": "Topics",
    "title.topics_description": "Published findings grouped into topics, each with its classification, date and corrections",
    "eyebrow.agencies": "Agencies", "eyebrow.contracts": "Contracts", "eyebrow.meetings": "Meetings",
    "eyebrow.mission": "Evidence before conclusions", "eyebrow.latest_findings": "Latest findings",
    "eyebrow.findings": "Findings", "eyebrow.sources": "Source library", "eyebrow.meeting": "Meeting",
    "eyebrow.about": "About", "eyebrow.agency_profile": "Agency profile", "eyebrow.open_questions": "Open questions",
    "heading.contracts": "Contracts ending soon", "heading.agencies_home": "What the records show so far.",
    "heading.meetings_home": "Show up informed.", "heading.findings_home": "Published with sources.",
    "heading.participate": "Participate with evidence.", "heading.agencies": "Public bodies in {county}.",
    "heading.findings": "Everything we publish cites a record.", "heading.corrections": "Corrections",
    "heading.topics": "Findings grouped by topic",
    "heading.not_found": "Page not found", "heading.sources": "Every document we cite, and where it came from.",
    "heading.meetings": "Official channels for informed questions.", "heading.past_meetings": "Past meetings",
    "intro.step1_title": "Request", "intro.step2_title": "Understand", "intro.step3_title": "Participate",
    "intro.step1": "Ask for policies, agreements, sharing settings and audit records.",
    "intro.step2": "Preserve originals, compare applicable rules and independently challenge every material finding.",
    "intro.step3": "Use reviewed evidence and official meeting channels to ask informed questions.",
    "intro.agencies_home": "Choose an area to see its status, published facts and the source notes behind them.",
    "intro.full_agency_list": "Full agency list", "intro.all_meetings": "All meetings and comment kits",
    "intro.all_findings": "All findings", "intro.atom_feed": "Atom feed", "intro.open_data": "Open data (JSON)",
    "intro.open_data_csv": "Spreadsheet (CSV)",
    "intro.agencies": "Listing an agency here says only that we asked or intend to ask it for records. No agency is "
                      "asserted to operate license plate readers unless a published finding says so with sources.",
    "intro.findings": "Each finding names its classification, confidence, event date and the hashed source records behind it.",
    "intro.corrections": "Every correction issued on a published finding, newest first.",
    "intro.not_found": "This page does not exist on this site. Findings are never silently removed: corrections and "
                       "withdrawals are listed on",
    "intro.sources": "Originals stay in the private archive unless a public copy is linked. Each entry names the "
                     "published findings that cite it.",
    "intro.meetings": "Comment kits summarize reviewed findings; they are not legal advice and do not ask anyone to flood a meeting.",
    "intro.open_data_about": "Published findings are also available as open data:",
    "intro.meetings_open_data": "Meetings and outcomes as open data (JSON)",
    "intro.meetings_calendar": "Subscribe to the meetings calendar (.ics)",
    "intro.meetings_open_data_about": "Meetings with their recorded outcomes, votes and official sources:",
    "intro.agencies_open_data": "Agencies as open data (JSON)",
    "intro.officials_open_data": "Officials as open data (JSON)",
    "intro.agencies_open_data_about": "Agencies with their asked items, posted policy, contract end and portal numbers, as each source reported them:",
    "notice.no_findings": "No findings have been published yet.", "notice.no_upcoming": "No upcoming meetings are listed.",
    "notice.past_meetings_link": "Past meetings and their comment kits", "notice.no_meetings": "No meetings are listed yet.",
    "notice.no_agencies": "No agencies are configured yet.", "notice.no_filter_match": "No published finding matches these filters.",
    "notice.no_corrections": "No corrections have been issued.", "notice.no_sources": "No source records have been catalogued yet.",
    "notice.meeting_cancelled": "This meeting was cancelled. The comment kit is kept for the record.",
    "notice.no_kit": "No comment kit has been staged for this meeting.",
    "finding.corrected": "Corrected {date}", "finding.event_date": "Event date {date}", "finding.agency": "Agency:",
    "finding.confidence": "Confidence:", "finding.published": "Published {date}", "finding.updated": "Updated {date}",
    "finding.sources": "Sources", "finding.limitations": "Limitations", "finding.none_stated": "None stated.",
    "finding.counterevidence": "Counterevidence considered", "finding.filter_count": "Showing {count} of {count}",
    "finding.none_identified": "None identified at publication.", "finding.corrections": "Corrections",
    "finding.all_corrections": "All corrections", "finding.ask_correction": "Ask for a correction",
    "finding.cite": "Cite this finding", "finding.cite_copy": "Copy", "finding.cite_copied": "Copied",
    "finding.cite_select": "Select and copy",
    "finding.quote_transcribed": "Transcribed by the campaign; not checked against the record text.",
    "finding.quote_page": "Page {page}",
    "finding.updates": "Updates", "finding.update": "Update",
    "finding.agency_response": "Agency response", "finding.reply_received": "The agency replied on {on}. We asked on {asked_on}.",
    "finding.reply_declined": "The agency declined to comment on {on}. We asked on {asked_on}.",
    "finding.reply_no_response": "asked on {asked_on}; no response by {reply_by}",
    "finding.part_of": "Part of: {topic}", "finding.related": "Related findings", "finding.same_agency": "Same agency",
    "finding.terms": "Terms used on this page",
    "glossary.also": "Also called: {aliases}", "glossary.citation": "Law package citation: {citation}",
    "glossary.source": "Source", "glossary.status": "Status of this law package: {status}",
    "title.glossary": "Glossary", "title.glossary_description": "Definitions of terms used on this site",
    "heading.glossary": "Glossary",
    "faq.title": "Frequently asked questions", "footer.faq": "FAQ", "faq.findings": "Related findings",
    "faq.terms": "Terms used in this answer", "faq.rule": "Law reference",
    "faq.law_status": "Law package status: {status}",
    "events.title": "Campaign events", "footer.events": "Campaign events",
    "events.lead": "Forums, teach-ins and other public gatherings organized by this campaign. These are not governing-body meetings.",
    "events.as_of": "Lists are current as of {date}, the day this site was built.",
    "events.upcoming": "Upcoming events", "events.past": "Past events",
    "events.none_upcoming": "No upcoming events are listed.", "events.none_past": "No past events are listed.",
    "events.when": "{start} to {end}", "events.online": "Online", "events.where": "Where",
    "events.link": "Details and registration", "events.accessibility": "Accessibility",
    "events.subscribe": "Subscribe to the campaign events calendar (.ics)", "footer.events_calendar": "Campaign events calendar (.ics)",
    "events.next": "Next campaign event", "events.all": "All campaign events",
    "finding.shares_one": "Shares {count} source record", "finding.shares_many": "Shares {count} source records",
    "finding.filter_label": "Filter findings", "finding.filter_agency": "Agency",
    "finding.filter_all_agency": "All agencies", "finding.filter_no_agency": "No agency named",
    "finding.filter_classification": "Classification", "finding.filter_all_classification": "All classifications",
    "finding.filter_year": "Event year", "finding.filter_all_year": "All years",
    "meeting.agenda": "Agenda", "meeting.page": "Meeting page", "meeting.agenda_item": "Agenda item:",
    "meeting.cancelled": "Cancelled:", "meeting.kit": "Public comment kit", "meeting.all": "All meetings",
    "corrections.feed": "Corrections feed", "meeting.feed": "Meetings feed", "title.meetings_feed": "Meetings Atom feed",
    "meeting.votes": "Recorded votes", "meeting.votes_member": "Member", "meeting.votes_vote": "Vote",
    "meeting.votes_source": "From the official record:", "meeting.recording": "Watch the discussion",
    "meeting.recording_from": "(from {start})", "vote.yes": "Yes", "vote.no": "No", "vote.abstain": "Abstained",
    "meeting.minutes_confirmed": "Confirmed in the minutes approved on {date}",
    "meeting.minutes_pending": "Recorded by the campaign; minutes not yet approved", "agency.past_meetings": "Past meetings",
    "meeting.continued_to": "Continued to {date}", "meeting.continued_from": "Continued from {date}",
    "meeting.cosigned_one": "Co-signed by {count} organization", "meeting.cosigned_many": "Co-signed by {count} organizations",
    "meeting.submitted_comment": "Our submitted comment ({channel}, {date})", "meeting.submitted_comment_link": "Our submitted comment",
    "meeting.staff_direction": "Staff were directed to: {direction} (by {date}, as stated in {source})",

    "schedule.usually": "Usually meets: {rule} ({source}, checked {date})",
    "schedule.stale": "Stale schedule: re-check the source",
    "schedule.ordinal_1": "first", "schedule.ordinal_2": "second", "schedule.ordinal_3": "third",
    "schedule.ordinal_4": "fourth", "schedule.ordinal_last": "last",
    "schedule.weekday_monday": "Monday", "schedule.weekday_tuesday": "Tuesday", "schedule.weekday_wednesday": "Wednesday",
    "schedule.weekday_thursday": "Thursday", "schedule.weekday_friday": "Friday", "schedule.weekday_saturday": "Saturday",
    "schedule.weekday_sunday": "Sunday",
    "schedule.rule": "{ordinals} {weekday} at {time} ({zone})",
    "schedule.join_two": "{first} and {last}", "schedule.join_many": "{prefix}, and {last}",

    "meeting.comments_both": "{spoke} people spoke and {written} written comments were received, as stated in {source}",
    "meeting.comments_spoke": "{spoke} people spoke, as stated in {source}",
    "meeting.comments_written": "{written} written comments were received, as stated in {source}",

    "vote.absent": "Absent", "vote.recused": "Recused",
    "agency.votes_heading": "How members voted", "agency.votes_none": "No recorded vote",
    "agency.votes_source": "Official record", "agency.votes_more": "\u2026 and {count} earlier votes on the meeting pages",
    "sources.record_no": "Record no.", "sources.public_copy": "Public copy", "agency.official_source": "the official source",
    "sources.private": "Original held in the private archive; not downloadable here", "sources.pages": "{count} page(s)",
    "sources.cited_by": "Cited by:", "sources.not_cited": "Not cited by a published finding",
    "sources.record_description": "Source record {record}", "sources.record_page": "Record details",
    "sources.filter_label": "Filter source records", "sources.filter_agency": "Agency", "sources.filter_year": "Received year",
    "sources.filter_all_agency": "All agencies", "sources.filter_all_year": "All years",
    "sources.filter_cited": "Cited by a finding", "sources.filter_empty": "No source record matches these filters.",
    "agency.records": "Records request page", "agency.portal": "Portal ({name})",
    "agency.flock_portal": "Flock transparency portal", "agency.sources": "{count} source record(s)",
    "agency.feed": "Findings feed", "agency.findings": "{count} published finding(s):",
    "agency.no_findings": "No published findings.", "agency.contact_checked": "Contact checked {date} on",
    "agency.unverified": "Contact details unverified: confirm on the agency's official site.",
    "agency.contract": "Contract with {name}", "agency.contract_ended": "ended", "agency.checked": "checked {date} on",
    "agency.the_source": "the source", "agency.contract_ends": "contract with {name} ends {date}",
    "agency.contract_cost": "Contract cost as stated: {amount} {period} ({document}; {source}, checked {date}).",
    "agency.cost_annual": "per year", "agency.cost_total": "total", "agency.cost_one_time": "one time",
    "agency.cost_source": "source",
    "agency.funding_provenance": "How it is paid for, as stated in {document} ({source}, checked {date})",
    "agency.funding_fiscal_year": "Fiscal year {year}", "agency.funding_kind_grant": "Grant",
    "agency.funding_kind_general_fund": "General fund", "agency.funding_kind_asset_forfeiture": "Asset forfeiture",
    "agency.funding_kind_donation": "Donation", "agency.funding_kind_other": "Other",
    "agency.actions_heading": "Changes on record",
    "agency.action_line": "{on}: {kind}: {statement} ({source}, checked {checked})",
    "agency.action_kind_policy_adopted": "Policy adopted", "agency.action_kind_policy_amended": "Policy amended",
    "agency.action_kind_policy_posted": "Policy posted", "agency.action_kind_sharing_started": "Sharing started",
    "agency.action_kind_sharing_ended": "Sharing ended", "agency.action_kind_retention_changed": "Retention changed",
    "agency.action_kind_contract_signed": "Contract signed", "agency.action_kind_contract_renewed": "Contract renewed",
    "agency.action_kind_contract_ended": "Contract ended", "agency.action_kind_contract_paused": "Contract paused",
    "agency.action_kind_cameras_added": "Cameras added", "agency.action_kind_cameras_removed": "Cameras removed",
    "agency.action_kind_other": "Other",
    "agency.reports_heading": "Reports this agency has published about its ALPR use",
    "agency.report_period": "Reporting period {start} \u2013 {end}", "agency.report_published": "Published {date}",
    "agency.archived_copy": "archived copy ({date})",
    "agency.report_checked": "checked {date}", "agency.report_kind_annual_report": "Annual report",
    "agency.report_kind_audit_summary": "Audit summary", "agency.report_kind_usage_statistics": "Usage statistics",
    "agency.report_kind_surveillance_report": "Surveillance report", "agency.report_kind_other": "Other",
    # DF1125-09: the organizer's policy- and contract-check readings (exact English the pages always showed).
    "agency.policy_check_heading": "What the posted policy covers (organizer reading, not a legal review)",
    "agency.policy_check_addressed": "addressed", "agency.policy_check_unclear": "unclear",
    "agency.policy_check_not_found": "not found in the posted policy",
    "agency.policy_check_checked": "Checked {date} against {policy}.", "agency.policy_check_link": "the posted policy",
    # DF1125-02: the organizer looked for a posted policy and did not find one (an observation, never a conclusion).
    "agency.policy_not_found": "We did not find a posted ALPR usage policy on {site} (checked {date}).",
    "agency.policy_not_found_site": "the agency's site",
    "agency.contract_check_heading": "What the contract says (organizer reading, not a legal review)",
    "agency.contract_check_addressed": "addressed", "agency.contract_check_unclear": "unclear",
    "agency.contract_check_not_found": "not found in the linked contract",
    "agency.contract_check_scope": "Not found describes this reading, not whether a term exists elsewhere.",
    "agency.contract_check_checked": "Checked {date} against {contract}.",
    "agency.contract_check_link": "the linked contract", "agency.contract_check_checklist": "Checklist: draft.",
    "agency.check_page": "(page {page})", "agency.law_package": "Law package: {status}.",
    "agency.law_package_unavailable": "status unavailable",
    "agency.law_status_draft": "draft, not legally reviewed", "agency.law_status_reviewed": "reviewed on {date}",
    # DF1125-09 slice 2: the pre-meeting and vendor-portal sharing sections (exact English the pages always showed).
    "agency.pre_meeting_heading": "Public meeting before the camera program",
    "agency.pre_meeting_found": "{body} discussed it on {date} ({record}). Checked {checked}.",
    "agency.pre_meeting_record_link": "official record",
    "agency.pre_meeting_not_found": "We have not found a record of one yet (checked {checked}).",
    "agency.pre_meeting_rule": "Rule: {citation}.",
    "agency.sharing_heading": "Who the vendor portal lists as receiving data",
    "agency.sharing_intro": "As listed on {portal}, transcribed by the organizer (checked {date}): {count}.",
    "agency.sharing_portal_link": "the vendor transparency portal",
    "agency.sharing_count_one": "{n} agency", "agency.sharing_count_many": "{n} agencies",
    "agency.sharing_col_state": "State", "agency.sharing_col_kind": "Kind", "agency.sharing_col_agencies": "Agencies",
    "agency.sharing_kind_local": "local", "agency.sharing_kind_state": "state", "agency.sharing_kind_federal": "federal",
    "agency.sharing_kind_private": "private", "agency.sharing_kind_unknown": "unknown",
    "agency.sharing_outside": "Out of state and federal:", "agency.sharing_more": "and {n} more",
    "agency.sharing_rule": "Sharing rule: {citation}.", "agency.sharing_bulletin": "Attorney General bulletin: {citation}.",
    # DF1125-09 slice 3: the local-rules block (exact English the pages always showed).
    "agency.local_rules_heading": "Local rules on record",
    "agency.local_rules_notice": ("These are organizer transcriptions of local ordinances, not a determination about the "
                                  "agency's conduct."),
    "agency.local_rule_in_force": "In force on build date", "agency.local_rule_future": "Not yet in force on build date",
    "agency.local_rule_past": "Past — not in force on build date",
    "agency.local_rule_label": "local rule, organizer-transcribed, not legally reviewed",
    "agency.local_rule_id": "Rule: {rule_id}", "agency.local_rule_duty": "Duty as written: {duty}",
    "agency.local_rule_effective": "Effective from {start} to {end}", "agency.local_rule_open": "open",
    "agency.local_rule_source": "Official source (organizer-recorded)", "agency.local_rule_checked": "checked {date}",
    "agency.page": "Agency page", "agency.page_description": "Records and findings for {name}",
    "agency.published_findings": "Published findings", "agency.source_records": "Source records",
    "agency.received": "received {date}", "agency.in_library": "In the source library",
    "agency.upcoming": "Upcoming meetings", "agency.no_upcoming": "No upcoming meetings are listed for this body.",
    "agency.meetings_calendar": "Subscribe to this agency's meetings (.ics)",
    "agency.transparency_heading": "Reported on the Flock transparency portal",
    "agency.transparency_checked": "as reported by the vendor, checked {date}",
    "agency.transparency_cameras": "Cameras: {count}", "agency.transparency_retention_days": "Retention days: {count}",
    "agency.transparency_searches_last_30_days": "Searches in the last 30 days: {count}",
    "agency.transparency_hotlist_alerts": "Hotlist alerts: {count}",
    "agency.transparency_shared_with_agencies": "Shared with agencies: {count}",
    "agency.transparency_up": "up {count} since {date}", "agency.transparency_down": "down {count} since {date}",
    "agency.transparency_same": "no change since {date}",
    "agency.mapped_reported_counts": (
        "The agency's transparency portal reported {reported} cameras (checked {checked}). "
        "Community mappers have mapped {mapped} points inside the city limits (map data as of {map_date})."),
    "agency.mapped_reported_caveat": (
        "These are counted differently: the portal counts the agency's own cameras, "
        "the map counts points inside a boundary whoever owns them."),
    "agency.mapped_reported_unknown": "unknown",
    "agencies.glance_heading": "At a glance",
    "agencies.glance_note": "Numbers are as each source reported them on the date shown. This table does not rank agencies.",
    "agencies.glance_caption": "Each tracked agency side by side, in the order of the list below",
    "agencies.glance_agency": "Agency", "agencies.glance_cameras": "Cameras (portal)",
    "agencies.glance_searches_last_30_days": "Searches last 30 days (portal)",
    "agencies.glance_retention_days": "Retention days (portal)", "agencies.glance_policy": "ALPR policy",
    "agencies.glance_contract": "Contract ends", "agencies.glance_cost": "Contract cost as stated",
    "agencies.glance_asked": "Records items asked", "agencies.glance_report": "Latest report",
    "agencies.glance_no_report": "none on record",
    "agencies.glance_not_checked": "not checked", "agencies.glance_posted": "posted", "agencies.glance_checked": "checked {date}",
    "agencies.glance_not_found": "not found",  # DF1125-02
    "agencies.glance_asked_counted": "Records items asked is our own count on {date}.",  # DF1125-07
    "footer.requests": "What we have asked for",  # DF1103-13
    "standings.heading": "Where things stand",  # DF1952-10
    "standings.agencies": "Agencies we have asked for records",
    "standings.answered": "Asked items answered or partly answered",
    "standings.records": "Records in the public library",
    "standings.findings": "Published findings",
    "standings.cameras": "Community-mapped camera points; ownership unconfirmed",
    "standings.none_yet": "none yet",
    "standings.deadline": "Next verified written-comment deadline",
    "standings.as_of": "Counts as of {date}.",  # DF1125-07: the build date
    "standings.map_as_of": "(map data as of {date})", "standings.map_date_unknown": "(map date unknown)",
    "cameras.empty": "No community-mapped points are listed yet.",
    "requests.title": "What we have asked for",
    "requests.description": ("Every records request this campaign has publicly listed for an agency, newest first, "
                             "with the state we last recorded."),
    "requests.lead": "{total} requests listed. By state:",
    "requests.count": "{state} ({count})",
    "requests.state_awaiting_response": "Awaiting response", "requests.state_acknowledged": "Acknowledged",
    "requests.state_partly_answered": "Partly answered", "requests.state_answered": "Answered",
    "requests.state_declined_in_writing": "Declined in writing", "requests.state_withdrawn": "Withdrawn",
    # DF2007-13: only with an asked item that records the state or the field; the sentences are fixed, never the agency's words
    "requests.state_no_records_stated": "No responsive records stated",
    "requests.no_records_sentence": "The agency stated that it had no responsive records.",
    "requests.no_records_sentence_dated": "The agency stated that it had no responsive records on {date}.",
    "requests.fee_quoted": "The agency quoted USD {amount_usd}; recorded fee status: {status}.",
    "requests.fee_status_unpaid": "unpaid", "requests.fee_status_paid": "paid", "requests.fee_status_waived": "waived",
    "requests.extension": "On {noticed_on} the agency said it would respond by {until}.",
    "requests.withheld_sections": "The agency cited Government Code sections {sections} when withholding records.",
    "requests.note": ("Each row is a request we have listed on an agency's page, in the state we last recorded. "
                      "This page does not say any response is late."),
    # DF1125-08: "What the states mean". An organizer-entered row can pair any state with any detail (extension, fee,
    # sections), so each state's sentence only says what the state does NOT tell a reader ("This state does not say ..."),
    # never what happened or what was recorded; the intro is the one fact true on every path.
    "requests.meaning_heading": "What the states mean",
    "requests.meaning_intro": ("A state is the category our records give a request. "
                               "Each note below says what that state does not tell you."),
    "requests.meaning_awaiting_response": ("This state does not say a reply is late, "
                                           "or that the agency has not been in touch."),
    "requests.meaning_acknowledged": "This state does not say whether the agency will provide any records.",
    "requests.meaning_partly_answered": "This state does not say what was provided, or whether the rest will follow.",
    "requests.meaning_answered": ("This state does not say that every record asked for was provided, "
                                  "or that we have checked what was provided."),
    "requests.meaning_declined_in_writing": "This state does not say whether the refusal was lawful.",
    "requests.meaning_withdrawn": ("This state does not say why the request was withdrawn, "
                                   "or what, if anything, the agency sent before then."),
    "requests.meaning_no_records_stated": "This state does not say that no such records exist.",
    "requests.empty": "No public requests are listed yet.",
    "requests.caption": "Every public request across agencies, newest first",
    "requests.col_agency": "Agency", "requests.col_topic": "Topic", "requests.col_asked_on": "Asked on",
    "requests.col_state": "State", "requests.col_updated_on": "Updated on", "requests.not_recorded": "Not recorded",
    "correction_counts.heading": "Correction requests we received",  # DF1103-14, only with corrections.show_request_counts
    "correction_counts.lead": "Grouped by quarter received; decisions and still-open counts reflect the current log, not quarter-end totals.",
    "correction_counts.caption": "Correction requests received, by quarter",
    "correction_counts.col_quarter": "Quarter", "correction_counts.col_received": "Received",
    "correction_counts.col_accepted": "Accepted", "correction_counts.col_declined": "Declined",
    "correction_counts.col_open": "Still open",
    "correction_counts.empty": "No correction requests have been logged yet.",
    "officials.heading": "Who decides", "officials.source": "source",
    "statements.heading": "What decision makers have said",
    "statements.line": "{official}, {date} ({context})",
    "statements.quote": "\u201c{quote}\u201d",
    "statements.context_meeting": "meeting", "statements.context_press_release": "press release",
    "statements.context_newsletter": "newsletter", "statements.context_interview": "interview",
    "statements.context_other": "other",
    "statements.source": "Official source", "statements.recording": "(recording at {time})",
    "statements.checked": "checked {date}", "statements.campaign_context": "Campaign context: {note}",
    "officials.listed": ("Listed from the body's official site ({source}), checked {date}. "
                         "Contact officials only through the channels on that site."),
    "map.picker_label": "Choose an area", "map.region_label": "Community-mapped ALPR points",
    "map.unavailable": "Interactive map unavailable: the campaign has not self-hosted the MapLibre library yet.",
    "map.loading": "Loading the interactive map.", "map.still_choose": "You can still choose an area below or",
    "map.source_map": "open the DeFlock source map", "map.region": "Community-mapped points",
    "map.count": "{count} mapped points", "map.hint": "Points are community reports, not confirmed agency ownership.",
    "map.date": "Map data as of {date} (OpenStreetMap)", "map.date_unknown": "Map data date unknown (OpenStreetMap)",
    "map.history_title": "Mapped points over time", "map.history_date": "Date", "map.history_total": "Mapped points",
    "map.history_added": "Added", "map.history_removed": "Removed",
    "map.history_note": "One row per map refresh. A mapped point is not evidence of agency ownership.",
    "map.check_heading": "Organizer check", "map.check_seen_in_person": "Seen in person",
    "map.check_in_agency_record": "Listed in an agency record", "map.check_not_found_on_site": "Not found on site",
    "map.check_duplicate": "Duplicate of another point", "map.check_earlier": "and {count} earlier",
    "map.direction_line": "Faces: {direction} (OpenStreetMap tag)",
    "signup.email": "Email address", "signup.placeholder": "you@example.org",
    "signup.provider_note": "Submitting opens the provider's hosted confirmation page.",
    "signup.none": "No email addresses are collected by this site. Follow meetings and findings here or by feed.",
    "sharing.title": "Who receives data from our agencies",
    "sharing.lead": ("These are receiving agencies named in organizer-transcribed vendor transparency lists. "
                     "A listing does not establish that a transfer occurred."),
    "sharing.out_of_state": "Out of state", "sharing.federal": "Federal", "sharing.in_state": "In state",
    "sharing.receiver": "Receiving agency", "sharing.state": "State", "sharing.kind": "Kind",
    "sharing.count": "Campaign agencies listing it", "sharing.sources": "Source lists", "sharing.source_list": "source list",
    "sharing.checked": "checked {date}", "sharing.aliases": "Also transcribed as: {names}",
    "sharing.law_status": "Law package: {status}.",
    "sharing.kind_local": "Local", "sharing.kind_state": "State", "sharing.kind_federal": "Federal",
    "sharing.kind_private": "Private", "sharing.kind_unknown": "Unknown",
    "footer.sharing": "Data-sharing lists",
    "supporters.title": "Supporting organizations",
    "supporters.description": ("Organizations that have confirmed they support this campaign. A listing is not a legal "
                               "endorsement and does not let anyone speak for the organization."),
    "supporters.joined": "Joined {date}",
    "supporters.kind.civil_liberties": "Civil liberties", "supporters.kind.community": "Community",
    "supporters.kind.faith": "Faith", "supporters.kind.labor": "Labor", "supporters.kind.neighborhood": "Neighborhood",
    "supporters.kind.business": "Business", "supporters.kind.other": "Other",
    "footer.press": "Press", "press.title": "Press",
    "press.description": "Campaign background, press contact, recent findings with citation text, logo and open data for reporters.",
    "press.contact": "Press contact", "press.findings": "Recent findings", "press.logo": "Logo",
    "press.data": "Open data", "press.download_logo": "Download the logo", "press.license_unspecified": "License not specified",
    # DF0022-03: /news.html, the finding "Reported in" line and the press-page link (optional content/coverage.json)
    "news.title": "In the news",
    "news.description": "Press coverage of this campaign's findings, recorded by the organizers. A story listed here is not "
                        "verified by us and does not mean the outlet endorses the campaign.",
    "news.empty": "No press coverage has been recorded yet.", "news.findings": "Related findings",
    "news.kind.news": "News", "news.kind.opinion": "Opinion", "news.kind.broadcast": "Broadcast", "news.kind.other": "Other",
    "finding.reported_in": "Reported in: {outlet} ({date})", "footer.news": "In the news",
    "press.news": "Press coverage of the campaign",
    # DF1107-04: /elsewhere.html (optional content/elsewhere.json): organizer-verified decisions by other governments
    "elsewhere.title": "Decisions elsewhere", "footer.elsewhere": "Decisions elsewhere",
    "elsewhere.description": "Decisions by other governments, as their own official records state them, recorded by the organizers.",
    "elsewhere.note": "Decisions elsewhere are not decisions by this campaign's agencies.",
    "elsewhere.verified": "Each entry was read from the deciding body's own record by an organizer, who attests the date it was last "
                          "checked. The wording is as that source states it; this site does not interpret it, and the record "
                          "may have changed since.",
    "elsewhere.decided": "Decided {date}", "elsewhere.source": "Official source", "elsewhere.news": "News coverage",
    "elsewhere.checked": "Checked {date}",
    "elsewhere.kind.ended_contract": "Ended a contract", "elsewhere.kind.paused": "Paused", "elsewhere.kind.declined": "Declined",
    "elsewhere.kind.adopted_ordinance": "Adopted an ordinance", "elsewhere.kind.restricted_sharing": "Restricted data sharing",
    "elsewhere.kind.audit_ordered": "Ordered an audit", "elsewhere.kind.other": "Other",
}
# DF0137-14: fixed strings the generated scripts write into the page. Defaults are today's exact English; site.py
# switches the scripts to LABELS lookups (site-data.js) only when a js.* key differs from its default.
JS_DEFAULTS = {
    "js.filter_count": "Showing {shown} of {total}",
    "js.mapped_point": "{count} mapped point", "js.mapped_points": "{count} mapped points",
    "js.map_failed": "The interactive map could not load in this browser. You can still select a city below, {evidence}, or {source}.",
    "js.map_evidence": "review the evidence notes", "js.map_source": "open the DeFlock source map",
    "js.data_failed": "Camera data could not load. {source}", "js.data_source": "Open the DeFlock source map",
    "js.popup_title": "Community-mapped ALPR point", "js.popup_no_manufacturer": "Manufacturer not specified",
    "js.popup_no_operator": "Operator not specified", "js.popup_source": "View source record",
    "js.county_findings": "{count} published finding(s) with hashed sources.",
    "js.county_no_findings": "No findings have been published yet; records requests are in progress.",
    "js.city_points_one": "{count} community-mapped point inside city limits; ownership unconfirmed",
    "js.city_points_many": "{count} community-mapped points inside city limits; ownership unconfirmed",
    "js.city_no_findings": "No published findings for this agency yet.",
    "js.agency_findings_zero": "no published findings yet",
    "js.agency_findings_one": "{count} published finding",
    "js.agency_findings_many": "{count} published findings",
    "js.search_hint": "Type 2 to 100 characters to search.", "js.search_none": "No published finding or source matches.",
    "js.search_count_one": "{count} result", "js.search_count_many": "{count} results",
    "js.search_unavailable": "Search is unavailable.", "js.search_finding": "Finding", "js.search_source": "Source",
    # DF1109-09: only the agencies-and-meetings search.js carries these three as defaults.
    "js.search_agency": "Agency", "js.search_meeting": "Meeting",
    "js.search_none_all": "No published finding, source, agency or meeting matches.",
    "js.group_vendor": "Not applicable", "js.group_status": "Ownership unconfirmed",
    "js.group_summary": "{name}. Points outside city boundaries without an operator tag are research leads, not evidence of agency ownership.",
    "js.group_fact": "Community-mapped points; verify with records requests.",
    "js.group_open": "Which agency, if any, operates these points is unconfirmed.", "js.group_flag": "Unconfirmed",
}
# DF0137-17: the fixed text of the private meeting-pack handout (meeting_pack.py), today's exact English.
HANDOUT_DEFAULTS = {
    "handout.title": "Meeting handout", "handout.what_we_found": "What we found", "handout.agenda": "Agenda",
    "handout.nothing_published": "Records are requested; nothing is published yet.",
    "handout.source_line": "Source: {title}, received {date}, record {record}",
    "handout.not_recorded": "not recorded", "handout.corrected": "corrected {date}",
    "handout.more_on_site": "{count} more on the site",
    "handout.statements_heading": "What members have said",
    "handout.statements_note": "Quoted from the linked sources; these selections do not summarize a member's views.",
    "handout.record_explainer": "What the record number means: the first 12 characters of a SHA-256 fingerprint of the "
                                "file exactly as received. It shows the file has not changed since; it does not by "
                                "itself prove who wrote it.",
}
# DF1622-09: page-local labels for the meetings.html body filter; deliberately not in JS_DEFAULTS, so no site-data.js transport.
MEETINGS_JS_DEFAULTS = {
    "js.meetings_label": "Filter meetings", "js.meetings_body": "Governing body",
    "js.meetings_all_bodies": "All governing bodies", "js.meetings_count": "Showing {shown} of {total}",
    "js.meetings_empty": "No meetings match this body.",
}

# DF1622-08: the requests-table filter labels. Page-local (requests.html only): deliberately outside JS_DEFAULTS so no
# other script, page or site-data.js changes when one is relabelled.
REQUESTS_JS_DEFAULTS = {
    "js.requests_label": "Filter public requests", "js.requests_agency": "Agency", "js.requests_state": "State",
    "js.requests_all_agencies": "All agencies", "js.requests_all_states": "All states",
    "js.requests_count": "Showing {shown} of {total}", "js.requests_empty": "No public request matches these filters.",
}
# DF2207-12: data.html, the open-data catalogue.
DATA_DEFAULTS = {
    "data.title": "Open data",
    "data.intro": ("Every open-data file this site publishes, with its size and SHA-256 checksum so you can confirm a "
                   "download is complete and unchanged. The same list is available as a machine-readable Data Package."),
    "data.csv_note": ("CSV files are flat copies of the JSON files: every cell is text, and lists or nested values are "
                      "joined or written as compact JSON. The Data Package lists each CSV's columns; the schema linked "
                      "from a CSV row describes the source JSON records, not the CSV."),
    "data.download": "Download", "data.description": "Description", "data.bytes": "Bytes", "data.sha256": "SHA-256",
    "data.schema": "Schema", "data.schema_csv": "Source-record schema (JSON)", "data.license": "Licence",
    "data.license_unstated": "licence not stated", "data.package": "Data Package (datapackage.json)",
    "footer.data": "Open data",
    "sources.bundle": "Download all public source copies (ZIP)",
    "sources.bundle_details": "{bytes} bytes, SHA-256 {sha256}",
    "sources.bundle_scope": "Only public copies hosted by this build are included; external links and private originals are excluded.",
}
# methods.html (DF2037-14) definitions; site.py re-exports these as CLASSIFICATION_DEFINITIONS/CONFIDENCE_DEFINITIONS.
CLASSIFICATION_DEFINITIONS = {
    "documented_fact": "A record states this directly. We report what the record says, not our interpretation of it.",
    "apparent_conflict": "A record appears to differ from a stated rule or policy; not a finding that anyone broke a "
                         "law. The agency may have an explanation the records we hold do not show.",
    "confirmed_conflict": "The conflict was checked against the rule in force on the event date and passed legal-role "
                          "review. It describes a difference between records and a rule, not a court's judgment.",
    "information_gap": "Records we expected were not provided, not found, or do not answer the question asked. A gap is "
                       "not evidence that something did or did not happen.",
    "redaction": "Part of a record was withheld or blacked out by the agency. We note what was withheld and the reason "
                 "given, if any.",
    "agency_assertion": "The agency says this in a record or a reply. We report the statement; we have not "
                        "independently confirmed it.",
    "no_conflict": "We compared the records with the applicable rule or policy and found no difference. This covers "
                   "only the records we hold.",
}
CONFIDENCE_DEFINITIONS = {
    "verified": "Each statement was checked against the cited source records by a reviewer other than the author.",
    "likely": "The cited records support this reading, but records we have asked for or expect could change it.",
}
MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
          "November", "December")
# DF1109-16: the page strings site.py and timeline.py still wrote in English, each its exact old text.
PAGE_DEFAULTS = {
    "nav.timeline": "Timeline", "title.timeline": "Timeline", "title.timeline_description": "Public campaign dates",
    "timeline.heading": "Campaign timeline",
    "timeline.lead": "Dates from published sources, findings, corrections, records requests, meetings and recorded decisions.",
    "timeline.actions_note": "Agency actions are transcribed from their cited official sources.",
    "timeline.also_shown": "Also shown: {kinds}.", "timeline.kind_finding_update": "finding updates",
    "timeline.kind_statement": "public statements", "timeline.kind_coverage": "press coverage",
    "timeline.join_two": "{first} and {second}", "timeline.join_three": "{first}, {second} and {third}",
    "timeline.empty": "Nothing dated has been published yet.", "timeline.source_link": "official record",
    "timeline.month_year": "{month} {year}", "timeline.unknown_agency": "an agency",
    "timeline.event_agency_action": "{agency}: {kind}: {statement}",
    "timeline.event_records_requested": "Records requested from {agency}: {topic}",
    "timeline.event_request_update": "{agency}: {topic} — {state}",
    "timeline.event_records_received": "Records received from {agency}: {title}",
    "timeline.event_finding_published": "Finding published: {title}", "timeline.event_correction": "Correction to {title}",
    "timeline.event_finding_update": "Update to {title}", "timeline.event_meeting_scheduled": "Scheduled meeting: {body}",
    "timeline.event_meeting": "Meeting: {body}", "timeline.event_decision": "Decision at {body}: {outcome}",
    "timeline.event_statement": "{official}, {agency}: public statement", "timeline.event_coverage": "In the news: {outlet}",
    **{f"month.{n:02}": name for n, name in enumerate(MONTHS, start=1)},
    "footer.cameras": "Mapped points", "footer.newsletters": "Newsletter archive", "footer.methods": "How to read our findings",
    "cameras.page_title": "Mapped points", "cameras.page_eyebrow": "Mapped points",
    "cameras.page_heading": "Community-mapped points; ownership unconfirmed.",
    "cameras.page_lead": "Points are community reports from OpenStreetMap, not confirmed agency ownership.",
    "cameras.page_description": "List of community-mapped points by city; ownership unconfirmed",
    # DF1125-09 slice 3: the cameras-list counters and the empty suspected-locations line.
    "cameras.group_count_one": "{n} mapped point", "cameras.group_count_many": "{n} mapped points",
    "cameras.group_more": "and {n} more on the map", "suspected.none": "No suspected locations are listed.",
    "packet.link": "Printable packet", "packet.heading": "Findings packet", "packet.title": "Findings packet",
    "packet.description": "Every published finding on one printable page",
    "packet.intro": "As of {date} · {count} published findings · print or save as PDF",
    "packet.source_rule": "rule {rule}", "packet.finding_id": "Finding {id}",
    "finding.share": "Share this finding", "outcome.official_record": "Official record",
    "legal.heading": "Legal basis", "legal.rule_version": "Rule version: {version}", "legal.duty": "Duty: {duty}",
    "legal.exceptions": "Exceptions:", "legal.exceptions_text": "Exceptions: {exceptions}",
    "newsletters.heading": "Newsletter archive", "newsletters.title": "Newsletter archive",
    "newsletters.description": "Past issues of our email newsletter",
    "newsletters.lead": "Past issues of our email newsletter, as sent.", "newsletters.sent": "Sent {date}",
    "newsletters.all_issues": "All newsletter issues", "newsletters.issue_description": "Newsletter issue sent {date}",
    "methods.index_link": "How to read our findings",
    "methods.index_sentence": "{methods} defines each classification and confidence label.",
    "methods.heading": "How to read our findings", "methods.title": "How to read our findings",
    "methods.description": "What each finding label means, what record numbers show and how findings are reviewed",
    "methods.classifications": "Classifications", "methods.confidence": "Confidence",
    "methods.record_numbers": "Record numbers", "methods.review": "Review before publication",
    "methods.gate": ("Before a finding is published it needs {roles} and {last} review by at least two people other than "
                     "the author. Until then the build refuses to publish it."),
    "methods.interests": ("Reviewers declare agency interests privately. A declared interest excludes their review from "
                          "findings about that agency."),
    **{f"methods.classification_{code}": text for code, text in CLASSIFICATION_DEFINITIONS.items()},
    **{f"methods.confidence_{code}": text for code, text in CONFIDENCE_DEFINITIONS.items()},
}
DEFAULTS.update(PAGE_DEFAULTS)
DEFAULTS.update(DATA_DEFAULTS)
DEFAULTS.update(JS_DEFAULTS)
DEFAULTS.update(MEETINGS_JS_DEFAULTS)
DEFAULTS.update(REQUESTS_JS_DEFAULTS)
DEFAULTS.update(HANDOUT_DEFAULTS)
for _family, _labels in (("classification", CLASSIFICATION_LABELS), ("confidence", CONFIDENCE_LABELS), ("kind", KIND_LABELS)):
    DEFAULTS.update({f"{_family}.{code}": text for code, text in _labels.items()})
PLACEHOLDER = re.compile(r"\{([^{}]*)\}")
CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
SURROGATE = re.compile("[\ud800-\udfff]")
ALLOWED = {key: set(PLACEHOLDER.findall(text)) for key, text in DEFAULTS.items()}  # each key: its default's set


def html_text(text):
    """Escape label text once for a text node or a double-quoted attribute; a ``'`` stays literal as in DEFAULTS."""
    return escape(text, quote=False).replace('"', "&quot;")


def load_labels(document):
    """Validate a parsed ``labels.json`` and return DEFAULTS merged with its labels; ``ContentError`` names the key."""
    if not isinstance(document, dict):
        raise ContentError("labels.json: expected an object")
    unknown = sorted(set(document) - {"schema_version", "labels"})
    if unknown:
        raise ContentError(f"labels.json: unknown field(s) {unknown}")
    version = document.get("schema_version")
    if type(version) is not int or version != 1:
        raise ContentError("labels.json.schema_version: must be 1")
    if not isinstance(document.get("labels"), dict):
        raise ContentError("labels.json.labels: expected an object")
    merged = dict(DEFAULTS)
    for key, text in document["labels"].items():
        where = f"labels.json.labels.{key}"
        if key not in DEFAULTS:
            raise ContentError(f"{where}: unknown label")
        if not isinstance(text, str) or not 1 <= len(text.strip()) <= MAX_LABEL_CHARS:
            raise ContentError(f"{where}: must be text of 1-{MAX_LABEL_CHARS} characters")
        if SURROGATE.search(text):  # a decoded lone surrogate cannot be written as UTF-8
            raise ContentError(f"{where}: must contain only Unicode scalar values")
        if "<" in text or ">" in text or CONTROL.search(text):
            raise ContentError(f"{where}: must not contain <, > or control characters")
        for name in PLACEHOLDER.findall(text):
            if name not in ALLOWED[key]:
                allowed = ", ".join("{" + n + "}" for n in sorted(ALLOWED[key])) or "none"
                raise ContentError(f"{where}: placeholder {{{name}}} is not allowed here (allowed: {allowed})")
        rest = PLACEHOLDER.sub("", text)
        if "{" in rest or "}" in rest:
            raise ContentError(f"{where}: unpaired brace {'{' if '{' in rest else '}'}")
        merged[key] = text
    return merged
