#!/usr/bin/env python3
"""Offline console tour for stages 10-14: for each stage, which supporting exhibit can a person reach by links?

usage: stage_console_tour.py FIVE_DRIVER_OUT --out DIR [--expect-engine SHA]
       stage_console_tour.py --dump DIR

FIVE_DRIVER_OUT is the output directory of the five-driver rehearsal runner (one copied sandbox project per
driver). For each of stages 10 to 14 the tour serves THAT stage's own project through the real console export and
admin panel on loopback, walks by links only from Home, and looks for the stage's own identifiers and quotes (read
from the stage's output files, never typed here) on the pages a person can reach. Each exhibit ends as

  NAVIGABLE         shown on a page reached by links from Home,
  PRESENT_UNLINKED  a page answers with it but no link from Home leads there,
  MISSING_VIEW      no page in the tour shows it (a stage 11 proposal is looked for on Documents; the tour never
                    invents a view for an absent ID),
  INCONCLUSIVE      the export identity could not be verified or the crawl ended before absence could be established.

Controls: each console must serve its own verified project/run, another stage's unique identifiers must be absent,
and an unknown draft id must return the known draft-free rejection page. A missing view is a finding, not a failure. Exit
0 = controls pass, 1 = a failed or inconclusive control, 2 = usage, unreadable input or refused engine/output.

Display aid only: loopback, read-only, nothing sent, no sign-in probe, no console or evaluator edit, no index write.
It never fills a human finding and never says a stage is accepted. The receipt holds statuses, page names, source
file digests and hashes of the searched tokens, never page text.

--dump saves what the console answers on made-up data, one file per answer, to show that a change of the code changes
nothing a person sees: dump both versions, each with its own copy of this script, then ``diff -r A/answers B/answers``.
"""
import argparse
import hashlib
import html
import http.client
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque, namedtuple
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

SCHEMA = "stage-console-tour-v1"
STAGES = ("10", "11", "12", "13", "14")
DRIVERS = STAGES[:-1]  # stages 13 and 14 share a driver and export
PROJECT = {"10": "rehearse_comparison-*/proof/pair/project", "11": "rehearse_gap_proposals-*/replay/project",
           "12": "rehearse_received-*/replay/project", "13": "rehearse_drafts-*/replay/project"}
NAVIGABLE, UNLINKED, MISSING = "NAVIGABLE", "PRESENT_UNLINKED", "MISSING_VIEW"
INCONCLUSIVE = "INCONCLUSIVE"
HREF = re.compile(r'href="([^"#]+)"')
SKIP = ("/calendar.ics", "/phone-approve.js", "/send", "/approvals", "/healthz")
PAGE_LABELS = frozenset(("/", "/comparison", "/documents", "/drafts", "/facts", "/findings", "/golive", "/review",
                         "/run", "/timeline"))
PAGE_LIMIT = 256
MAX_INPUT = 16 * 1024 * 1024
UNKNOWN_DRAFT = "9" * 64
NOTE = ("Review aid on sandbox data; loopback, read-only, nothing sent. The stage tour excludes Calendar month browsing "
        "and non-review endpoints. A missing view is a finding within this scope, not a stage failure. Human findings "
        "stay blank; this is not acceptance.")
Crawl = namedtuple("Crawl", "pages complete")
Console = namedtuple("Console", "fetch identity safe_404", defaults=(None,))


class Refused(Exception):
    """Fixed reason for which no tour was produced."""


def _read(path):
    info = os.lstat(path)
    if not path.is_file() or path.is_symlink() or info.st_size > MAX_INPUT:
        raise Refused("INPUT_UNREADABLE")
    return path.read_bytes()


def _walk(obj, key, out):
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == key and isinstance(v, str) and v.strip():
                out.append(v)
            _walk(v, key, out)
    elif isinstance(obj, list):
        for v in obj:
            _walk(v, key, out)
    return out


def _uniq(values):
    return list(dict.fromkeys(values))


def _phrase(text):
    return re.sub(r"\s+", " ", text).strip()[:40]


def select_run(project):
    from campaign_tool.records import console_export
    try:
        return console_export.latest_run(str(project))
    except console_export.ExportError:
        raise Refused("NO_RUN_OUTPUTS") from None


def exhibits(stage, project, run_id):
    """(exhibit list, source file digests) read from the stage's selected run and copied project.

    Each exhibit: label, tokens, expected pages (where a person would look first), unique (an identifier of this
    run that no other stage's console may show)."""
    run = project / "run-outputs" / run_id
    sources = []

    def load(*parts):
        raw = _read(run.joinpath(*parts))
        sources.append({"file": "/".join(parts), "sha256": hashlib.sha256(raw).hexdigest()})
        return json.loads(raw.decode("utf-8"))

    if stage == "10":
        comparison, facts = load("comparison.json"), load("agency-factsheets.json")
        rows = [("compared agencies (comparison rows)", _uniq(_walk(comparison, "agency_id", []))[:6], ("/comparison",), False),
                ("cited agency statements (source quotes)", [_phrase(q) for q in _uniq(_walk(facts, "quote", []))[:4]],
                 ("/facts",), False)]
    elif stage == "11":
        props = load("outcomes", "gap-proposals.json")
        documents = ("/documents",)
        # Documents renders full proposal IDs. A shared prefix is not evidence of the same proposal.
        rows = [("gap proposal: the denial passage it cites", [_phrase(q) for q in _uniq(_walk(props, "quote", []))[:3]], documents, False),
                ("gap proposal: its review question", [_phrase(q) for q in _uniq(_walk(props, "question", []))[:3]], documents, False),
                ("gap proposal: its own proposal id", _uniq(_walk(props, "proposal_id", []))[:3], documents, True)]
    elif stage == "12":
        items, timeline = load("outcomes", "received-items.json"), load("outcomes", "timeline.json")
        rows = [("received item: its own item id", [i[:12] for i in _uniq(_walk(items, "item_id", []))[:3]], (), True),
                ("timeline: the request it belongs to", _uniq(_walk(timeline, "request_id", []))[:3], ("/timeline",), False)]
    elif stage == "13":
        ids = []
        queue = _read(project / "approvals" / "queue.jsonl")
        sources.append({"file": "approvals/queue.jsonl", "sha256": hashlib.sha256(queue).hexdigest()})
        for line in queue.decode("utf-8").splitlines():
            row = json.loads(line)
            if row.get("event") == "draft" and isinstance(row.get("id"), str):
                ids.append(row["id"])
        rows = [("queued draft: its own draft id", [i[:12] for i in _uniq(ids)[:3]], ("/drafts",), True)]
    else:
        raise Refused("UNKNOWN_STAGE")
    if not all(tokens for _, tokens, _, _ in rows):
        raise Refused("STAGE_OUTPUT_EMPTY")  # an exhibit with nothing to look for would read as "found everywhere"
    return ([{"label": l, "tokens": t, "expect": e, "unique": u} for l, t, e, u in rows], sources)


def serve(project, run_id):
    """Serve one project's console export on loopback; returns (server, temp dir handle)."""
    from campaign_tool.records import admin_panel as ap, console_export
    tmp = tempfile.TemporaryDirectory(prefix="stage-tour-")
    base = Path(tmp.name).resolve()

    dest, root = base / "dest", base / "root"
    dest.mkdir(mode=0o700)
    root.mkdir(mode=0o700)
    try:
        console_export.build(str(project), run_id, str(dest))
    except console_export.ExportError:
        tmp.cleanup()
        raise Refused("EXPORT_BUILD_REFUSED") from None
    buf = io.BytesIO()
    console_export.write_tar(str(dest), buf)
    buf.seek(0)
    console_export.install(str(root), buf)
    server = ap.build_server(export_root=str(root), run_id="auto", actor="operator", system=False,
                             run_report_path=str(base / "run-report.json"))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, tmp


def make_fetch(port):
    def fetch(path):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            conn.request("GET", path)
            resp = conn.getresponse()
            return resp.status, resp.read().decode("utf-8", "replace")
        finally:
            conn.close()
    return fetch


def _safe_404(pin):
    """Expected whole response from fixed copy and verified export metadata, never from a fetched page or queue."""
    from campaign_tool.records import admin_panel as ap, console_data_age, console_layout

    page = console_layout.shell("Not found", '<h1>Not found</h1><p>%s</p><p><a href="/">Back to Home</a></p>' % (
        ap.esc(ap.DETAIL[404])))
    footer = '<footer class="muted"><p>Run %s, export %s, exported %s.</p></footer></main>' % (
        ap.esc(pin.run_id), ap.esc(pin.name), ap.esc(pin.exported_at))
    # The tour serves a single export with no run report. Age or layout drift may prevent a match, never prove one.
    return console_data_age.insert(page.replace("</main>", footer, 1), pin=pin, now=ap.parse_as_of(None)[0])


def console_view(server):
    """Pair the loopback reader with the verified pin from that same server's private, single-export root."""
    from campaign_tool.records import console_snapshot
    try:
        pin = server.pinner.pin() if server.pinner is not None else None
    except console_snapshot.SnapshotError:
        pin = None
    identity = (pin.source_project_id, pin.run_id) if pin is not None else None
    return Console(make_fetch(server.server_port), identity, _safe_404(pin) if pin is not None else None)


def _markup(body):
    """The page without script and style bodies: text inside them is neither shown nor a link."""
    return re.sub(r"<(script|style)\b[^>]*>.*?</\1\s*>", " ", body, flags=re.S | re.I)


def _links(body):
    return [html.unescape(h) for h in HREF.findall(_markup(body))]


def _norm(body):
    text = _markup(body)
    links = " ".join(_links(body))  # an id shown only as a link target counts as shown
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", text))) + " " + links


def _fetch_response(fetch, path):
    try:
        return fetch(path)
    except (OSError, http.client.HTTPException):
        return None, ""


def crawl(fetch, wanted=(), limit=PAGE_LIMIT):
    """Complete only if every linked and wanted page was inspected; direct probes get no link depth."""
    pages, queue = {}, deque([("/", 0)])
    enqueued = {"/"}

    def inspect(path, depth):
        status, body = _fetch_response(fetch, path)
        pages[path] = (status, _norm(body) if status == 200 else "", depth)
        return body if status == 200 else ""

    while queue and len(pages) < limit:
        path, depth = queue.popleft()
        body = inspect(path, depth)
        for link in _links(body):
            # Calendar only renders an agenda and an effectively open-ended prev/next month graph, not exhibit links.
            if (link.startswith("/") and not link.startswith("//") and not link.startswith(SKIP)
                    and link.partition("?")[0] != "/calendar" and link not in enqueued):
                enqueued.add(link)
                queue.append((link, depth + 1))
    for path in wanted:
        if path not in pages:
            inspect(path, None)
    return Crawl(pages, not queue and all(status == 200 for status, _, _ in pages.values()))


def where(tokens, pages):
    return [(path, depth) for path, (status, text, depth) in sorted(pages.items())
            if status == 200 and tokens and all(t in text for t in tokens)]


def shown_any(tokens, pages):
    """True when ANY one token is shown on ANY reachable page (a leak does not need the whole set on one page)."""
    return any(status == 200 and t in text for status, text, _ in pages.values() for t in tokens)


def page_label(path):
    route = path.partition("?")[0]
    return route if route in PAGE_LABELS else "other console page"


def classify(exhibit, walked):
    hits = where(exhibit["tokens"], walked.pages)
    if any(d is not None for _, d in hits):
        status = NAVIGABLE
    elif not walked.complete:
        status = INCONCLUSIVE
    else:
        status = UNLINKED if hits else MISSING
    shown = _uniq((page_label(p), d) for p, d in hits)
    expected_shows = any(p in exhibit["expect"] for p, _ in hits)
    return {"exhibit": exhibit["label"], "status": status, "token_count": len(exhibit["tokens"]),
            "token_sha256": hashlib.sha256("\n".join(exhibit["tokens"]).encode()).hexdigest()[:12],
            "expected_pages": [page_label(p) for p in exhibit["expect"]],
            "shown_on": [{"page": p, "link_depth": d} for p, d in shown],
            "expected_page_shows_it": expected_shows if expected_shows or walked.complete else None}


def tour(stage_projects, consoles, runs, *, crawl_limit=PAGE_LIMIT):
    """Use the same run selections that built the consoles; verify each view before classifying its pages."""
    from campaign_tool.records import approval_queue

    receipt = {"schema": SCHEMA, "stages": {}, "controls": {}, "failed": [], "inconclusive": [], "note": NOTE}
    own = {s: exhibits(s, stage_projects[s], runs[s]) for s in DRIVERS}
    wanted = sorted({p for rows, _ in own.values() for e in rows for p in e["expect"]})
    identities, walks = {}, {}
    for stage in DRIVERS:
        actual = consoles[stage].identity
        expected = (approval_queue._project_id(stage_projects[stage]), runs[stage])
        identities[stage] = "UNAVAILABLE" if actual is None else ("MATCH" if actual == expected else "MISMATCH")
        walks[stage] = (crawl(consoles[stage].fetch, wanted, limit=crawl_limit) if identities[stage] == "MATCH"
                        else Crawl({}, False))
    for stage in STAGES:
        key = "13" if stage == "14" else stage
        found, sources = own[key]
        walked = walks[key]
        receipt["stages"][stage] = {"run": runs[key], "pages_walked": sum(d is not None for _, _, d in walked.pages.values()),
                                    "crawl_complete": walked.complete, "sources": sources,
                                    "exhibits": [classify(e, walked) for e in found], "human_finding": None}

    def control(name, result, **evidence):
        receipt["controls"][name] = {"result": result, **evidence}
        if result == "FAIL":
            receipt["failed"].append(name)
        elif result == INCONCLUSIVE:
            receipt["inconclusive"].append(name)

    for stage in DRIVERS:
        walked = walks[stage]
        leaks = [[other, e["label"]] for other in DRIVERS if other != stage
                 for e in own[other][0] if e["unique"] and shown_any(e["tokens"], walked.pages)]
        result = "FAIL" if leaks or identities[stage] == "MISMATCH" else ("PASS" if walked.complete else INCONCLUSIVE)
        control("swap_into_stage_" + stage, result, export_identity=identities[stage], foreign_unique_ids_shown=leaks)
    absent = {}
    for stage in DRIVERS:  # display diagnostic, not the source of positive run identity
        for e in own[stage][0]:
            if e["unique"] and not shown_any(e["tokens"], walks[stage].pages):
                absent["%s: %s" % (stage, e["label"])] = "ABSENT" if walks[stage].complete else INCONCLUSIVE
    receipt["controls"]["own_id_present"] = absent
    if identities["13"] != "MATCH":
        control("unknown_draft_review", INCONCLUSIVE)
    else:
        status, body = _fetch_response(consoles["13"].fetch, "/review?id=" + UNKNOWN_DRAFT)
        if status is None:
            control("unknown_draft_review", INCONCLUSIVE)
        else:
            # An exhibit sample can prove presence, never absence. Compare the entire unnormalized response;
            # attributes, comments and scripts are just as much a part of the returned page as its visible text.
            safe = status == 404 and consoles["13"].safe_404 is not None and body == consoles["13"].safe_404
            text = _norm(body)
            seen = any(t in text for e in own["13"][0] for t in e["tokens"])
            if seen or status not in (400, 404, 409):
                result = "FAIL"
            else:
                result = "PASS" if safe else INCONCLUSIVE
            control("unknown_draft_review", result, http=status, shows_any_draft=True if seen else False if safe else None)
    receipt["result"] = "FAIL" if receipt["failed"] else (INCONCLUSIVE if receipt["inconclusive"] else "PASS")
    return receipt


def render(receipt):
    out = ["# Stage console tour (review aid)", "", receipt["note"], "",
           "Engine: %s%s   Result: %s" % (receipt.get("engine"), " (dirty checkout)" if receipt.get("dirty") else "",
                                           receipt["result"])]
    for stage in STAGES:
        info = receipt["stages"][stage]
        coverage = "complete" if info["crawl_complete"] else "incomplete"
        out += ["", "## Stage %s (run %s, %d pages walked, %s crawl)" % (stage, info["run"], info["pages_walked"], coverage)]
        for e in info["exhibits"]:
            shown = ", ".join(h["page"] + ("" if h["link_depth"] is not None else " (probed directly)")
                              for h in e["shown_on"][:5]) or "no match observed"
            out.append("- %s: %s (%s)" % (e["exhibit"], e["status"], shown))
        out.append("- Human finding: ______ (blank on purpose)")
    out += ["", "## Controls"]
    out += ["- %s: %s" % (k, v["result"] if "result" in v else (sorted(v.items()) or "all own ids shown")) for k, v in receipt["controls"].items()]
    return "\n".join(out) + "\n"


DUMP_NOW = 1794945600  # 2026-11-17 20:00 UTC: after the runs of the made-up project, with a date due in the week


def _fix_inputs(base):
    """The clock, the tokens and the temporary names of this process become fixed values, so no answer needs a mask.
    Only for a process of its own, before the engine is imported: its modules keep the clock they find."""
    import datetime
    import itertools
    import secrets
    if "campaign_tool" in sys.modules:
        raise Refused("DUMP_NEEDS_ITS_OWN_PROCESS")

    class Clock(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(DUMP_NOW, tz)
    gmtime = time.gmtime
    datetime.datetime = Clock
    time.time = lambda: float(DUMP_NOW)
    time.gmtime = lambda seconds=None: gmtime(DUMP_NOW if seconds is None else seconds)
    secrets.token_bytes = lambda size=32: b"\1" * size  # the module makes all its tokens from this
    tempfile.tempdir, tempfile._name_sequence = base, ("%08d" % number for number in itertools.count())
    os.environ["TZ"] = "America/Los_Angeles"
    time.tzset()
    os.umask(0o077)


def _told(answer):
    status, headers, page = answer
    return "%d\n%s\n\n%s\n" % (status, "\n".join("%s: %s" % header for header in headers), page)


def _answers(base):
    """({(state of the copy, request): text}, [milliseconds and opens of each page]) of the console of test_console_routes."""
    from unittest import mock
    from campaign_tool import approval
    from campaign_tool.records import (approval_queue, console_redactions, finding_review_apply, public_packets,
                                       public_updates, site_prs)
    from tests.approval_signing import Signer
    from tests.records import test_console_export_reads as reads, test_console_routes as routes

    # Ids that are made from the full path of a folder: the same without the temporary folder, which has a new name each time.
    for owner, name, size in ((approval_queue, "_project_id", 16), (public_packets, "project_id", 16),
                              (public_updates, "project_id", 16), (finding_review_apply, "root_binding", 64)):
        mock.patch.object(owner, name, lambda folder, size=size: hashlib.sha256(
            os.path.relpath(os.path.realpath(folder), base).encode()).hexdigest()[:size]).start()
    for tool in (routes.redactions.redact, console_redactions.tool()):
        mock.patch.object(tool, "digest", lambda raw: hashlib.sha256(raw.replace(os.fsencode(base), b"")).hexdigest()).start()
    # The test's throwaway key signs differently every time; what a signature is worth is not the console's to say.
    mock.patch.object(Signer, "sign", lambda *_: routes.redactions.SIGNATURE).start()
    mock.patch.object(approval, "verify", return_value="owner@example.invalid").start()
    case, saved, measured, held, lines = routes.Console(), {}, [], None, ""
    try:
        case.setUp()  # makes the earlier copy that What changed compares with
        case.pages = (*sorted({*case.targets().values(), *case.pages} - {*routes.GET_PATHS}),
                      *(path for method, path, _ in routes.REFUSED if method == "GET"))
        for state, run, harm in (("healthy", reads.RUN2, None), ("waiting", None, None), ("absent", reads.RUN3, Path.unlink),
                                 ("invalid", reads.RUN4, lambda path: path.write_text("{not json"))):
            if run is None:  # the same copy, now with every choice saved and not used yet
                case.journal.write_text(lines)
            else:
                copy = case.root / "exports" / case.make_export(run, reads.every(harm) if harm else case.fill)
                (harm or bool)(case.root / site_prs.NAME)
            if held is None:
                held = case.held(copy)
                case.up()
            found, ask = {}, case.ask

            def kept(method, target, fields=None):
                answer = ask(method, target, fields)
                found[target] = _told(answer)
                return answer
            with reads.Watch(case.tmp) as watch:
                case.ask = kept
                case.walk(watch)
                case.ask, pages = ask, list(found)
                for path, fields, older, _, _ in case.buttons() if run else ():
                    good = {"csrf_token": case.server.csrf_token, **fields}
                    posts = {"good": good, "token": {**good, "csrf_token": "x" * 43}, **({"older": {**good, **older}} if older else {})}
                    for kind, sent in posts.items():
                        watch.page = "%s%s.%s" % (path, "?choice" if "choice" in fields else "", kind)
                        answer = ask("POST", path, sent)
                        line = case.journal.read_text() if case.journal.exists() else ""
                        lines += line if state == "healthy" else ""
                        text = "%s--- saved\n%s" % (_told(answer), line)
                        address = dict(answer[1]).get("Location")
                        if address:
                            text += "--- then %s\n%s" % (address, _told(ask("GET", address)))
                        found[watch.page] = text
                        case.journal.unlink(missing_ok=True)
                watch.page = None
                case.journal.unlink(missing_ok=True)
            looked = {(request, case.looked_for(name)) for (name, _), requests in watch.seen.items() for request in requests}
            for request, name in sorted(pair for pair in looked if pair[1] is not None and pair[1] not in held):
                found[request] += "--- looked for, in no copy: %s\n" % name
            saved.update({(state, ("GET" if name in pages else "POST") + name): text for name, text in found.items()})
            for target in pages if state == "healthy" else ():
                spy, took = routes.OpenSpy(case.root), []
                with mock.patch.object(os, "open", spy):
                    for _ in range(3):
                        start = time.perf_counter()
                        ask("GET", target)
                        took.append(time.perf_counter() - start)
                measured.append("%6.1f ms %4d opens  %s" % (min(took) * 1000, spy.opened // 3, target))
    finally:
        case.doCleanups()
        mock.patch.stopall()
    return saved, measured


def dump(out):
    """answers/STATE/: every page, and per button a good post, one with a wrong token and one from an older page, each with
    the line it saved and the page it leads to; in "waiting" every page with all these choices saved. A name that was
    looked for and that no copy holds stands below the answer.
    measured.txt, beside them: milliseconds, and opens of files and folders. They differ from run to run."""
    with tempfile.TemporaryDirectory(prefix="console-dump-") as base:
        _fix_inputs(base)
        saved, measured = _answers(Path(base).resolve())
    out.mkdir(mode=0o700)
    (out / "answers").mkdir()
    for (state, name), text in saved.items():
        (out / "answers" / state).mkdir(exist_ok=True)
        _write_new(out / "answers" / state / name.replace("/", "_"), text)
    _write_new(out / "measured.txt", "\n".join(measured) + "\n")
    print(json.dumps({"dump": str(out), "answers": len(saved)}))
    return 0


def _git(*args):
    return subprocess.run(["git", "-C", str(REPO)] + list(args), capture_output=True, text=True).stdout.strip()


def _write_new(path, text):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)


def _new_dir(name):
    out = Path(name).resolve()
    if out == REPO or REPO in out.parents or out.exists():
        raise Refused("OUTPUT_DIR_NOT_NEW_OR_INSIDE_CHECKOUT")
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(description="Tour the sandbox console for stages 10-14 (review aid).")
    parser.add_argument("five_driver_out", nargs="?")
    parser.add_argument("--out")
    parser.add_argument("--expect-engine")
    parser.add_argument("--dump", metavar="DIR", help="save every answer of a console on made-up data, and nothing else")
    args = parser.parse_args(argv)
    if not args.dump and not (args.five_driver_out and args.out):
        parser.error("FIVE_DRIVER_OUT and --out are required")
    servers = []
    try:
        if args.dump:
            return dump(_new_dir(args.dump))
        base, out = Path(args.five_driver_out).resolve(), _new_dir(args.out)
        engine = _git("rev-parse", "HEAD")
        if args.expect_engine and engine != args.expect_engine:
            raise Refused("ENGINE_MISMATCH")
        projects = {}
        for stage in DRIVERS:
            found = sorted(base.glob(PROJECT[stage]))
            if len(found) != 1:
                raise Refused("STAGE_PROJECT_NOT_UNIQUE_%s" % stage)
            projects[stage] = found[0]
        runs = {s: select_run(projects[s]) for s in DRIVERS}
        consoles = {}
        for key in DRIVERS:
            server, tmp = serve(projects[key], runs[key])
            servers.append((server, tmp))
            consoles[key] = console_view(server)
        receipt = tour(projects, consoles, runs)
    except Refused as exc:
        print("REFUSED " + str(exc), file=sys.stderr)
        return 2
    except (OSError, ValueError):
        if args.dump:
            raise  # a dump has no input that could be unreadable
        print("REFUSED INPUT_UNREADABLE", file=sys.stderr)
        return 2
    finally:
        for server, tmp in servers:
            server.shutdown()
            server.server_close()
            tmp.cleanup()
    receipt["engine"] = engine
    receipt["dirty"] = bool(_git("status", "--porcelain"))
    out.mkdir(mode=0o700)
    _write_new(out / "tour-receipt.json", json.dumps(receipt, indent=2, sort_keys=True) + "\n")
    _write_new(out / "TOUR.md", render(receipt))
    print(json.dumps({"result": receipt["result"], "engine": engine, "failed": receipt["failed"],
                      "inconclusive": receipt["inconclusive"]}))
    return 0 if receipt["result"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
