"""Every address a GET of the console can ask, and the function that answers it. A new page is one row here.

The handler asks `find` after the checks of Host and sign-in, with the export of this request pinned. A `serve` gets
the handler as it is: it reads the query from handler.path and answers with _send or _fail. No row writes anything.
"""
from collections import namedtuple
from urllib.parse import urlsplit

from . import (console_automation, console_board, console_calendar, console_documents, console_findings, console_holds,
               console_home, console_jobs, console_layout, console_manual_events, console_ocr, console_oversight,
               console_packets, console_page_approve, console_page_asks, console_page_changes, console_page_comparison,
               console_page_coverage, console_page_decisions, console_page_document, console_page_drafts,
               console_page_facts, console_page_findings, console_page_golive, console_page_health, console_page_motion,
               console_page_next_steps, console_page_page, console_page_run, console_page_runs, console_page_stages,
               console_page_timeline, console_phone, console_redactions, console_review, console_settings, site_prs)

# What may stand around the address in a request; with anything else it is an unknown page (404).
ALONE = "alone"              # nothing, not even "?"
QUERY = "query"              # "?" and any query; the page itself refuses a wrong one
URL = "url"                  # also what urlsplit takes off: "#part", "http://host" in front
URL_NO_QUERY = "url_no_query"

Page = namedtuple("Page", "path serve takes menu", defaults=(None,))  # menu: its words in the menu, after console_layout.MORE


def _home_instead(handler):
    """The address of a page that left: a saved link or an open form of it."""
    handler._send(303, "", location=console_layout.OVERVIEW)


PAGES = (
    Page("/", console_home.serve, URL),
    Page("/board", console_board.serve, URL),
    Page("/agency", console_board.serve, URL),
    Page("/approve", console_page_approve.serve, QUERY),
    Page("/review", console_review.serve, QUERY),
    Page("/phone-approve.js", console_phone.serve, ALONE),
    Page("/next-steps", console_page_next_steps.serve, QUERY),
    Page("/timeline", console_page_timeline.serve, QUERY),
    Page("/calendar", console_calendar.serve, URL),
    Page("/calendar.ics", console_calendar.serve, URL),
    Page("/manual-event", console_manual_events.serve, URL),
    Page("/documents", console_documents.serve, URL),
    Page("/document", console_page_document.serve, QUERY),
    Page("/page", console_page_page.serve, QUERY),
    Page("/ocr-review", console_ocr.serve, URL),
    Page("/findings/review", console_findings.serve, URL),
    Page("/packets", console_packets.serve, URL_NO_QUERY),
    Page("/public-updates", console_oversight.serve, URL_NO_QUERY),
    Page("/oversight", console_oversight.serve, URL_NO_QUERY),
    Page("/site-prs", site_prs.serve, URL),
    Page("/redactions", console_redactions.serve, URL),
    Page("/holds", console_holds.serve, URL),
    Page("/settings", console_settings.serve, ALONE),
    Page("/automation", console_automation.serve, ALONE),
    Page("/jobs", console_jobs.serve, ALONE),
    Page("/health", console_page_health.serve, ALONE),
    Page("/run", console_page_run.serve, QUERY),
    Page("/golive", console_page_golive.serve, QUERY),
    Page("/stages", console_page_stages.serve, QUERY),
    Page("/dashboard", _home_instead, QUERY),
    # These have words in the menu. console_layout._task_menu groups them; the rest stand under System in this order.
    Page("/motion", console_page_motion.serve, ALONE, "Oversight"),
    Page("/runs", console_page_runs.serve, ALONE, "Run history"),
    Page("/coverage", console_page_coverage.serve, ALONE, "Coverage"),
    Page("/comparison", console_page_comparison.serve, QUERY, "Policy comparison"),
    Page("/facts", console_page_facts.serve, QUERY, "Agency fact sheets"),
    Page("/drafts", console_page_drafts.serve, QUERY, "Draft history"),
    Page("/asks", console_page_asks.serve, QUERY, "Past requests"),
    Page("/changes", console_page_changes.serve, ALONE, "Changes"),
    Page("/decisions", console_page_decisions.serve, QUERY, "Decisions"),
    Page("/findings", console_page_findings.serve, QUERY, "Findings"),
)


def find(target):
    """The row that answers this request, or None. Nothing is decoded or completed: /runs/ and /%72uns are not /runs."""
    url = urlsplit(target)
    asked = {ALONE: target, QUERY: target.partition("?")[0], URL: url.path, URL_NO_QUERY: None if url.query else url.path}
    return next((page for page in PAGES if page.path == asked[page.takes]), None)


def nav_links():
    """(words, path) of the pages with words for the menu, in its order."""
    return tuple((page.menu, page.path) for page in PAGES if page.menu)
