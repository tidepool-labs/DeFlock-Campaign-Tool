"""Stage 9: rehearse the agency fact sheets on two fictional agencies, in a sandbox.

One real ``e2e_proof.replay`` saves and extracts two one-page policies from a synthetic message; the seed binds each
attachment digest to its own agency and request. The native outputs stage writes ``agency-factsheets.json``; the driver
checks that each stated fact is the exact source sentence, cited to its own agency's document and page, and that every
field the documents do not state stays NOT FOUND (nothing invented, nothing borrowed from the other agency).
Nothing is sent or published. Output is review-required evidence, not a finding about any agency.
"""
import argparse
import hashlib
import json
import os
import sqlite3
import stat
from email.message import EmailMessage
from email.policy import SMTP
from pathlib import Path

from . import e2e_proof, run_stages
from .outcomes import factsheets
from .rehearse_comparison import _Refused, _need, _pdf, _strict

STAGES = ("9",)
TITLE = "Agency fact sheets: exact cited source statements, NOT FOUND where a document is silent"

STATED = "SOURCE STATEMENT \u2014 REVIEW REQUIRED"
# id, name, policy lines, {field: the one line that must be quoted for it}. Every other field must stay NOT FOUND.
_AGENCIES = (
    ("ca-ridge-pd", "Fictional Ridge Police Department",
     ("Fictional Ridge ALPR Policy.", "Retention: plate reads are deleted after 30 days.",
      "Sharing: plate reads are shared only with named county agencies."),
     {"retention": 1, "outside_sharing": 2}),
    ("ca-creek-pd", "Fictional Creek Police Department",
     ("Fictional Creek ALPR Notice.", "The department operates 4 ALPR cameras."),
     {"camera_count": 1}),
)


def _inputs(base):
    """Write the synthetic message, seed and campaign content; return {agency_id: document sha256}."""
    documents = {a[0]: _pdf(a[2]) for a in _AGENCIES}
    message = EmailMessage()
    message["From"], message["To"] = "records@fictional-ridge.example.invalid", "requests@campaign.example.invalid"
    message["Subject"], message["Date"] = "Policies for the fictional agencies", "Tue, 15 Sep 2026 10:00:00 -0700"
    message["Message-ID"] = "<synthetic-facts@fictional-ridge.example.invalid>"
    message.set_content("The responsive documents are attached.\n")
    for agency_id, raw in documents.items():
        message.add_attachment(raw, maintype="application", subtype="pdf", filename=agency_id + ".pdf")
    digests = {agency_id: hashlib.sha256(raw).hexdigest() for agency_id, raw in documents.items()}
    seed = {"schema": e2e_proof.SEED_SCHEMA,
            "agencies": [{"id": i, "name": name, "jurisdiction": "us-ca"} for i, name, *_ in _AGENCIES],
            "requests": [{"id": i + "-req", "agency_id": i, "external_ref": i + "-1", "submitted_at": "2026-09-01",
                          "status": "open"} for i, *_ in _AGENCIES],
            "document_joins": [{"document_sha256": digest, "agency_id": agency, "request_id": agency + "-req"}
                               for agency, digest in digests.items()]}
    content = base / "campaign" / "content"
    content.mkdir(parents=True)
    (content / "agencies.json").write_text(json.dumps([
        {"agency_id": i, "name": name, "profile": {"status": "Records requested", "summary": "Fictional agency."}}
        for i, name, *_ in _AGENCIES]), encoding="utf-8")
    (base / "message.eml").write_bytes(message.as_bytes(policy=SMTP))
    (base / "seed.json").write_text(json.dumps(seed), encoding="utf-8")
    return digests


def _stage(report, name):
    return next((s for s in report["stages"] if s["stage"] == name), {})


def _query(project, sql, args=()):
    db = sqlite3.connect("file:%s?mode=ro" % (project / "processing-v1" / "ledger.sqlite"), uri=True)
    try:
        return db.execute(sql, args).fetchall()
    finally:
        db.close()


def _sheets(ctx):
    path = ctx["directory"] / "agency-factsheets.json"
    sheets = _strict(path, "FACTSHEETS_INVALID")
    _need(sheets.get("schema") == factsheets.SCHEMA and sheets.get("run_id") == ctx["report"]["run_id"]
          and sheets.get("review_required") is True and sheets.get("semantic_acceptance") is False
          and sheets.get("publication_ready") is False and type(sheets.get("agencies")) is list
          and all(type(a) is dict for a in sheets["agencies"]), "FACTSHEETS_INVALID")
    ids = [a.get("agency_id") for a in sheets["agencies"]]
    _need(len(ids) == len(set(ids)), "FACTSHEET_DUPLICATE_AGENCY")  # exactly one sheet per agency, never last-wins
    _need(set(ids) == {a[0] for a in _AGENCIES}, "FACTSHEET_AGENCY_MISSING")
    return path, dict(zip(ids, sheets["agencies"]))


def _fields(sheet):
    fields = sheet.get("fields")
    _need(type(fields) is dict and set(fields) == set(factsheets.FIELDS)
          and all(type(v) is dict and type(v.get("statements")) is list for v in fields.values()), "FACTSHEETS_INVALID")
    return fields


def _context(sandbox, report):
    """The paths one replay wrote under ``sandbox``, plus the fixture's document digests."""
    root = sandbox / "proof" / "facts"
    project = root / "project"
    return {"sandbox": sandbox, "report": report, "root": root, "project": project,
            "directory": project / "run-outputs" / report["run_id"],
            "documents": {a[0]: hashlib.sha256(_pdf(a[2])).hexdigest() for a in _AGENCIES}}


def _save_mail(ctx):
    base = ctx["sandbox"] / "inputs" / "facts"
    documents = _inputs(base)
    umask = os.umask(0o077)  # replay sets a process-wide umask and does not restore it
    try:
        report = e2e_proof.replay(base / "message.eml", ctx["sandbox"] / "proof", base / "campaign",
                                  label="facts", seed=base / "seed.json")
    finally:
        os.umask(umask)
    ctx.update(_context(ctx["sandbox"], report))
    _need(ctx["documents"] == documents, "FIXTURE_SEED_REFUSED")
    project = ctx["project"]
    _need(_stage(report, "save_mail").get("status") == "ok", "SAVE_MAIL_NOT_OK")
    held = _query(project, "SELECT COUNT(*) FROM mail_messages")[0][0], _query(project, "SELECT COUNT(*) FROM originals")[0][0]
    _need(held == (1, 1 + len(_AGENCIES)), "SAVE_MAIL_NOT_OK")
    _need(_stage(report, "seed").get("status") == "ok", "FIXTURE_SEED_REFUSED")
    return [ctx["root"] / "inbox" / "00.eml"]


def _extract_text(ctx):
    stage = _stage(ctx["report"], "extract")
    outcomes = {o.get("code"): o.get("count") for o in (stage.get("detail") or {}).get("outcomes") or []}
    _need(stage.get("status") == "ok" and outcomes == {"EXTRACTED": 1 + len(_AGENCIES)}, "EXTRACT_TEXT_INCOMPLETE")
    return [ctx["root"] / "proof-report.json"]


def _write_factsheets(ctx):
    _need(_stage(ctx["report"], "outputs").get("status") == "ok", "OUTPUTS_NOT_OK")
    path, by_id = _sheets(ctx)
    joins = _query(ctx["project"], "SELECT original_sha256, agency_id, request_id FROM joins WHERE status='typed'")
    expected = {(digest, agency, agency + "-req") for agency, digest in ctx["documents"].items()}
    _need(len(joins) == len(expected) and set(joins) == expected, "FIXTURE_JOIN_MISMATCH")
    for agency, digest in ctx["documents"].items():
        _need(by_id[agency].get("document_sha256s") == [digest], "FACTSHEET_NOT_FROM_DOCUMENT")
    markdown = ctx["directory"] / "agency-factsheets.md"
    _need(markdown.is_file(), "FACTSHEETS_INVALID")
    return [path, markdown]


def _statements_quote_source(ctx):
    _, by_id = _sheets(ctx)
    for agency, _, lines, stated in _AGENCIES:
        fields, digest = _fields(by_id[agency]), ctx["documents"][agency]
        for field, line in stated.items():
            values = fields[field]
            _need(values.get("status") == STATED and len(values["statements"]) == 1, "FACT_STATEMENT_MISSING")
            item = values["statements"][0]
            item = item if type(item) is dict else {}
            _need(item.get("quote") == lines[line], "FACT_QUOTE_NOT_SOURCE")
            cite = item.get("citation")
            cite = cite if type(cite) is dict else {}
            _need(cite.get("document_sha256") == digest, "FACT_CITES_OTHER_DOCUMENT")
            start, end = cite.get("line_start"), cite.get("line_end")
            _need(cite.get("page") == 1 and type(start) is int and type(end) is int and 1 <= start <= end,
                  "FACT_PAGE_MISMATCH")
            _need(_cited_text(ctx, cite, digest, start, end) == lines[line], "FACT_LINES_NOT_SOURCE")
    return [ctx["directory"] / "agency-factsheets.json"]


def _cited_text(ctx, cite, digest, start, end):
    """The cited lines of the cited extracted unit, read from this project's evidence store, joined like the writer.

    The unit must belong to ``digest`` and sit on the cited page; its payload file must hash to the cited digest and its
    text to the unit's text hash. None when anything does not bind or the range runs past the unit's last line.
    """
    unit_id, payload = cite.get("unit_id"), cite.get("payload_sha256")
    if type(unit_id) is not str or type(payload) is not str or len(payload) != 64 \
            or any(c not in "0123456789abcdef" for c in payload):
        return None
    rows = _query(ctx["project"], "SELECT original_sha256, derived_path, text_sha256 FROM units WHERE id=?", (unit_id,))
    if len(rows) != 1 or rows[0][0] != digest or Path(rows[0][1]).name != payload or rows[0][2] != cite.get("text_sha256"):
        return None
    raw = (ctx["project"] / "processing-v1" / "artifacts" / "evidence" / payload).read_bytes()
    unit = json.loads(raw) if hashlib.sha256(raw).hexdigest() == payload else None
    if type(unit) is not dict or type(unit.get("text")) is not str or type(unit.get("locator")) is not dict \
            or hashlib.sha256(unit["text"].encode()).hexdigest() != rows[0][2] \
            or {unit["locator"].get(k) for k in ("page", "page_no") if k in unit["locator"]} != {cite.get("page")}:
        return None
    text = unit["text"].splitlines()
    return " ".join(line.strip() for line in text[start - 1:end]) if end <= len(text) else None


def _silent_fields_not_found(ctx):
    _, by_id = _sheets(ctx)
    for agency, _, _, stated in _AGENCIES:
        for field, values in _fields(by_id[agency]).items():
            if field not in stated:
                _need(values.get("status") == "NOT FOUND" and values["statements"] == [], "FACT_INVENTED")
    return [ctx["directory"] / "agency-factsheets.json"]


def _no_sends(ctx):
    report, project = ctx["report"], ctx["project"]
    details = [(s.get("detail") or {}).get("sent") for s in report["stages"]]
    queued = [p for p in project.rglob("*") if "outbox" in p.name and (p.is_file() or any(p.iterdir()))]
    _need(report["sent"] is False and report["published"] is False
          and all(sent in (None, False) for sent in details) and not queued, "SEND_OR_PUBLISH_DETECTED")
    return [ctx["root"] / "telegram-summary.txt"]


_STEPS = (("save_mail", _save_mail), ("extract_text", _extract_text), ("write_factsheets", _write_factsheets),
          ("statements_quote_source", _statements_quote_source), ("silent_fields_not_found", _silent_fields_not_found),
          ("no_sends", _no_sends))
STEP_NAMES = tuple(name for name, _ in _STEPS)


def run(sandbox):
    """Run the steps in an existing empty 0700 directory, stopping at the first failed step."""
    info = sandbox.lstat()
    if not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o700 or any(sandbox.iterdir()):
        raise ValueError("sandbox must be an empty mode-0700 directory")
    sandbox = sandbox.resolve()
    (sandbox / run_stages.SANDBOX_MARKER).touch(mode=0o600, exist_ok=False)
    ctx = {"sandbox": sandbox}
    result = {"stages": list(STAGES), "steps": [], "manual_steps": [], "codes": []}
    for name, step in _STEPS:
        try:
            paths = step(ctx)
            code = "OK"
            outputs = [{"path": p.relative_to(sandbox).as_posix(), "sha256": hashlib.sha256(p.read_bytes()).hexdigest()}
                       for p in paths]
        except _Refused as refusal:
            code, outputs = refusal.args[0], []
        except (OSError, ValueError, KeyError, TypeError, AttributeError, sqlite3.Error, e2e_proof.ProofError):
            code, outputs = name.upper() + "_FAILED", []
        result["steps"].append({"name": name, "code": code, "outputs": outputs})
        if code != "OK":
            result["codes"].append(code)
            break
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=TITLE)
    parser.add_argument("--sandbox", required=True, type=Path)
    sandbox = parser.parse_args(argv).sandbox
    try:
        if sandbox.is_symlink():
            raise ValueError
        sandbox.mkdir(mode=0o700, exist_ok=True)
        if any(sandbox.iterdir()):
            raise ValueError
        sandbox.chmod(0o700)
    except (OSError, ValueError):
        parser.error("--sandbox requires a new or empty directory")
    result = run(sandbox)
    print(json.dumps(result, sort_keys=True))
    return int(any(step["code"] != "OK" for step in result["steps"]) or bool(result["manual_steps"]))


if __name__ == "__main__":
    raise SystemExit(main())
