#!/usr/bin/env python3
"""Flock publish: a verified run's confirmed strong findings -> PUBLISH.json for human review (every entry pending).
Exit 1 = errors/empty, 2 = usage, 3 = family refusal. Only a human approves (skills/flock-publish).
recheck: 3 = entries moved to needs-review. export and recheck RUNDIR must lie outside the repository."""
import argparse, collections, contextlib, csv, datetime, importlib.util, io, json, operator, os, re, sys
from pathlib import Path
from urllib.parse import urlsplit
_spec = importlib.util.spec_from_file_location("_flock_verify", Path(__file__).resolve().parent / "flock_verify.py")
verify_tool = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(verify_tool)
compare = verify_tool.compare
_spec = importlib.util.spec_from_file_location("_flock_privacy", Path(__file__).resolve().parent / "flock_privacy.py")
privacy = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(privacy)
_spec = importlib.util.spec_from_file_location("_flock_redaction_record", Path(__file__).resolve().with_name("flock_redaction_record.py"))
redaction = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(redaction)
HEADLINE = "Research draft - not legal advice"
HOSTS = ("leginfo.legislature.ca.gov", "oag.ca.gov")
SLUG = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")
PRIVACY = (("email", privacy.EMAIL), ("phone", privacy.PHONE), ("url", re.compile(r"https?://|www\.", re.I)),
           ("plate", privacy.PLATE), ("hex", re.compile(r"[0-9a-f]{32,}", re.I)))
FINDING_KEYS = {"finding_id", "topic", "claim_class", "rating", "text", "cites", "review"}
# review: these four, plus content_hash (DF-APPROVAL-TIME-BIND): "" or the sha256 of the entry minus `review` that the
# person recorded when approving; publication_gate.entry_refusals refuses an approval without one (approval_unbound).
REVIEW_KEYS = {"status", "approved_by", "approved_on", "approval_ref"}
TOP_KEYS = {"schema_version", "slug", "agency", "run_date", "header", "author_family", "verifier_family", "findings"}
def text_rules(text, vigilant_only):  # categories that refuse publication; quote-gated wording is a note, not a refusal (DF-4 ruling 1)
    cats = [name for name, rx in (("always", compare.ALWAYS),) + PRIVACY if rx.search(text)]
    return cats + (["vendor"] if vigilant_only and compare.FLOCK.search(text) else [])
def matches(pattern, value):
    return isinstance(value, str) and bool(re.fullmatch(pattern, value))
def iso_day(value):
    return matches(r"\d{4}-\d{2}-\d{2}", value) and compare.law_policy.day(value)
def law_url_ok(url):
    try:
        parts = urlsplit(url) if isinstance(url, str) else None
        return bool(parts) and parts.scheme == "https" and parts.hostname in HOSTS
    except ValueError:
        return False
def eligible(run, findings, verify, package):  # re-derive PUBLIC-OK.csv: confirmed + strong + no attorney-review rule
    table = compare.read_csv(run / "PUBLIC-OK.csv") if (run / "PUBLIC-OK.csv").is_file() else []
    if not table or table[0] != verify_tool.PUBLIC:
        return [], ["PUBLIC-OK.csv: missing or header is not F4's"]
    by_id, ok, errs = {f["finding_id"]: f for f in findings}, [], []
    for rec in (r for r in table[1:] if any(c.strip() for c in r)):
        fid = rec[0].strip()
        f, v = by_id.get(fid), verify.get(fid, {})
        if not f or fid in ok or f["rating"] != "strong" or v.get("verdict") != "confirm" or \
                v.get("new_rating") != "strong" or any(package[r]["review"] == "needs_attorney_review" for r in compare.ids(f["rule_ids"])):
            errs.append("PUBLIC-OK.csv %s: not a confirmed strong finding" % fid[:40])
        ok.append(fid)
    return ok, errs
def cites_for(f, law_rows, policy_rows, package, facts):
    out = [{"kind": "law", "label": law_rows[r]["section"], "url": law_rows[r]["official_url"], "review": package[r]["review"]}
           for r in compare.ids(f["rule_ids"])]
    for ref in compare.ids(f["policy_refs"]):
        m = compare.POLICY_REF.fullmatch(ref)
        p = policy_rows[m.group(1)]
        out.append({"kind": "policy", "label": "Policy %s (%s), %s" % (p["policy_id"], p["version_label"], m.group(2).strip())})
    pages = {("Request %s, page %s" % (facts[i]["request"].strip(), facts[i]["page"].strip())) if facts[i]["request"].strip()
             else "Source page %s" % facts[i]["page"].strip() for i in compare.ids(f["fact_ids"]) if i in facts}
    lost = [{"kind": "record", "label": None}] * sum(i not in facts for i in compare.ids(f["fact_ids"]))  # recheck only
    return out + [{"kind": "record", "label": label} for label in sorted(pages)] + lost
FACT_EDIT = "findings: inputs: FACTS.csv changed since scaffold (compare again in a new run folder)"
def fact_edit(run, errs, findings, facts):  # DF1537-10 recheck: drop only the errors a FACTS.csv edit, removed or disputed cited fact causes
    def numbered(path, header):  # row number -> row, numbered exactly as compare.check and verify_tool.load number them
        table = compare.read_csv(path) if path.is_file() else []
        return {n: dict(zip(header, (c.strip() for c in rec))) for n, rec in enumerate(table[1:], 2) if len(rec) == len(header)}
    rows, checks = numbered(run / "FINDINGS.csv", compare.HEADER), numbered(run / "VERIFY.csv", verify_tool.HEADER)
    by_id = {f["finding_id"]: f for f in findings}
    def caused(e):  # each such row's entry is moved as `missing`; every other check_row or VERIFY error still refuses
        m = re.fullmatch(r"(findings: )?row (\d+): (.*)", e)
        if e == FACT_EDIT or not m:
            return e == FACT_EDIT
        v = None if m[1] else checks.get(int(m[2]))
        f = rows.get(int(m[2])) if m[1] else by_id.get(v["finding_id"]) if v else None
        gone = {i for i in compare.ids(f["fact_ids"]) if i not in facts} if f else set()
        disputed = {i for i in compare.ids(f["fact_ids"]) if facts.get(i, {}).get("status") == "disputed"} if f else set()
        if m[1]:  # DFMAINRED-5: compare's DF1537-02 disputed-fact errors are a FACTS.csv review's; recheck moves them as `disputed`
            return bool(gone) and (m[3] == "fact_ids cites a fact not in FACTS.csv" or
                                   m[3] == "quote is not in the verbatim_quote of quote_fact_id" and f["quote_fact_id"] in gone) or \
                bool(disputed) and (m[3] == "fact_ids cites a disputed fact (review it again or drop it)" or
                                    m[3] == "quote_fact_id is a disputed fact" and f["quote_fact_id"] in disputed)
        return m[3] == "reread_fact_id is not a fact cited by the finding" and bool(v) and v["reread_fact_id"] in gone
    return [e for e in errs if not caused(e)]
def derive(run, site_slug, new=False, recheck=False):  # export's checks and doc, no write -> (code, lines, doc); new: refuse an existing file
    if not (len(run.parents) >= 4 and run.parent.name == "runs" and run.parents[2].name == "agencies"):
        return 1, ["export refused: RUNDIR must be <store>/agencies/<slug>/runs/<date>"], None
    refusal = verify_tool.family(run)
    if refusal:
        return 3, [refusal], None
    target = run / "PUBLISH.json"
    if new and (target.is_symlink() or target.exists()):  # a dangling link is refused too, never replaced
        return 1, ["export refused: PUBLISH.json already exists"], None
    errs, findings, facts, verify = verify_tool.load(run)
    errs = fact_edit(run, errs, findings, facts) if recheck else errs
    package = {r["rule_id"]: r for r in compare.law.load_package("us-ca")["rules"]}
    ok, more = eligible(run, findings, verify, package) if not errs else ([], [])
    if errs or more:
        return 1, errs + more + ["export refused: errors=%d" % len(errs + more)], None
    agency, store = run.parents[1], run.parents[3]
    law_rows = {r["rule_id"]: r for _, r in compare.law_policy.load_law(store / "LAW.csv")[0]}
    policy_rows = {r["policy_row_id"]: r for _, r in compare.law_policy.load_policy(agency / "POLICY.csv", agency.name)[0]}
    vendors = [(r["value"] + " " + r["verbatim_quote"]).lower() for r in facts.values() if r["fact_type"] == "vendor"]
    vigilant = any("vigilant" in v or "motorola" in v for v in vendors) and not any("flock" in v for v in vendors)
    out, lines, redaction_notes = [], [], []
    for f in (f for f in findings if f["finding_id"] in ok):
        text, cites = compare.squash(f["claim"]), cites_for(f, law_rows, policy_rows, package, facts)
        cats = text_rules(text, vigilant) + (["law-host"] if any(c["kind"] == "law" and not law_url_ok(c["url"]) for c in cites) else [])
        if cats:
            lines.append("finding %s: refused %s" % (f["finding_id"], ",".join(cats)))
            continue
        cited = [facts[i] for i in compare.ids(f["fact_ids"]) if i in facts]
        reason = None
        for sha in sorted({r["source_sha256"].strip() for r in cited}):
            current = redaction.original_hash(store, [r.get("source_path", "") for r in cited if r["source_sha256"].strip() == sha])
            state, why = redaction.eligibility(store, agency.name, sha, current)
            if current is None or state == "ineligible":
                reason = "source_mismatch" if current is None else why
                break
            if state == "no_record":
                redaction_notes.append("review-required: source %s: redaction:no_record" % sha[:12])
        if reason:
            lines.append("finding %s: refused redaction:%s" % (f["finding_id"], reason))
            continue
        out.append({"finding_id": f["finding_id"], "topic": f["topic"], "claim_class": f["claim_class"], "rating": "strong",
                    "text": text, "cites": cites,
                    "review": {"status": "pending", "approved_by": "", "approved_on": "", "approval_ref": "", "content_hash": ""}})
    # DF-4 alert-only: the entry is still exported, pending; its human approval is the gate. Redaction notes do not increment refused.
    flags = list(dict.fromkeys(redaction_notes)) + claim_notes(out)
    if not out:
        return 1, lines + ["exported=0 refused=%d" % len(lines)], None
    meta = json.loads((run / "RUN.json").read_text(encoding="utf-8"))
    signed = json.loads((run / "VERIFY.json").read_text(encoding="utf-8"))
    doc = {"schema_version": 1, "slug": site_slug, "agency": agency.name, "run_date": run.name, "header": HEADLINE,
           "author_family": meta["author_provider"].strip().lower(), "verifier_family": signed["verifier_provider"].strip().lower(),
           "findings": out}
    return 0, lines + flags + ["exported=%d refused=%d" % (len(out), len(lines))], doc
def claim_notes(findings):  # DF-4: review-required notes naming the finding id and rules, never the text; not errors
    return privacy.review_notes([("finding %s" % (f["finding_id"] if isinstance(f, dict) and re.fullmatch(r"[A-Za-z0-9_-]{1,32}", str(f.get("finding_id"))) else "#%d" % n), f.get("text") if isinstance(f, dict) else None)
                                 for n, f in enumerate(findings, 1)], compare.GATED)
def export(run, site_slug):
    code, lines, doc = derive(run, site_slug, new=True)
    print("".join(line + "\n" for line in lines[:-1]), end="")
    if doc: verify_tool.write(run / "PUBLISH.json", json.dumps(doc, indent=2, ensure_ascii=False) + "\n")  # noqa: E701
    return print(lines[-1]) or code
def same_cites(have, want):  # None labels (recheck: removed cited facts) still require every derivable cite, and no more
    known = [c for c in want if c["label"] is not None]
    return have == want if known == want else all(c in have for c in known) and len(have) <= len(want) and \
        [c for c in have if c["kind"] != "record"] == [c for c in known if c["kind"] != "record"]
def drift(doc, run, recheck=False):  # RF1130-2: every entry but its `review` must equal the run's re-derived export -> (notes, errors)
    code, lines, fresh = derive(run, doc["slug"], recheck=recheck)  # never echoes text, cite labels or urls
    if not fresh:
        return lines, ["run: cannot re-derive (exit %d)" % code]
    errs = ["file: %s differs from the run" % k for k in sorted(TOP_KEYS - {"findings"}) if doc[k] != fresh[k]]
    want, ids = {f["finding_id"]: f for f in fresh["findings"]}, [f["finding_id"] for f in doc["findings"]]
    for n, f in enumerate(doc["findings"], 1):
        fid, name = f["finding_id"], f["finding_id"] if re.fullmatch(r"[A-Za-z0-9_-]{1,32}", f["finding_id"]) else "#%d" % n
        why = ["appears more than once in the file"] if fid in ids[:n - 1] else ["not in the run's eligible findings"] \
            if fid not in want else ["%s differs from the run" % k for k in ("text", "cites", "topic", "claim_class")
                                     if not (same_cites if k == "cites" else operator.eq)(f[k], want[fid][k])]
        errs += ["finding %s: %s" % (name, w) for w in why]
    missing = [fid for fid in want if fid not in ids]
    if any(f["review"]["status"] == "approved" for f in doc["findings"]):
        return [], errs + ["run: finding %s eligible but missing from the file" % fid[:40] for fid in missing]
    return ["note: run has %d eligible findings not in the file" % len(missing)] if missing else [], errs
ACTIONS, CHANGES, CHANGE_HEADER = {"withdrawn": "withdraw", "superseded": "correct"}, "PUBLISH-CHANGES.csv", \
    ["finding_id", "action", "on", "by", "approval_ref", "replaced_by"]  # DF1537-11: terminal status -> change-log action
def short(fid): return fid if isinstance(fid, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,32}", fid) else "?"  # noqa: E704 - plain ids only
def change_log(run):  # PUBLISH-CHANGES.csv data rows ([] when absent); None when it is a link or its header or widths differ
    log = run / CHANGES
    table = None if log.is_symlink() else compare.read_csv(log) if log.is_file() else [CHANGE_HEADER]
    return table[1:] if table and table[0] == CHANGE_HEADER and all(len(r) == len(CHANGE_HEADER) for r in table[1:]) else None
def history(doc, run):  # DF1537-11: change log matches the terminal entries; no approved text was withdrawn/superseded earlier
    if (rows := change_log(run)) is None: return ["PUBLISH-CHANGES.csv: a link, or its header or row widths differ"]  # noqa: E701
    want = collections.Counter((f["finding_id"], ACTIONS[f["review"]["status"]]) for f in doc["findings"] if f["review"]["status"] in ACTIONS)
    have = collections.Counter((r[0], r[1]) for r in rows)
    errs = ["finding %s: change log does not match" % short(k) for k in dict.fromkeys(k[0] for k in [*want, *have] if want[k] != have[k])]
    gone, docs = {}, []
    for other in sorted(run.parent.iterdir()):  # the agency's runs; links are never followed, unreadable files are skipped
        path = other / "PUBLISH.json"
        with contextlib.suppress(OSError, ValueError):
            docs += [] if other.is_symlink() or path.is_symlink() or not path.is_file() else [(other.name, json.loads(path.read_text(encoding="utf-8")))]
    for date, d in docs + [(run.name, doc)]:
        for f in d["findings"] if isinstance(d, dict) and isinstance(d.get("findings"), list) else []:
            r = f.get("review") if isinstance(f, dict) else None
            if isinstance(r, dict) and r.get("status") in ACTIONS and isinstance(f.get("text"), str):
                gone.setdefault(compare.squash(f["text"]), (r["status"], date if re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", date) else "?"))
    return errs + ["finding %s: text was %s in run %s" % ((short(f["finding_id"]),) + gone[compare.squash(f["text"])])
                   for f in doc["findings"] if f["review"]["status"] == "approved" and compare.squash(f["text"]) in gone]
def finding_errors(f, logged=None):  # logged (recheck): [finding_id, action] rows a terminal status needs; None = any
    if not isinstance(f, dict) or set(f) != FINDING_KEYS:
        return ["keys differ from the schema"]
    errs = [] if f["rating"] == "strong" else ["rating is not strong"]
    if not isinstance(f["finding_id"], str) or not f["finding_id"].strip() or \
            not matches(r"[a-z0-9-]+", f["topic"]) or f["claim_class"] not in compare.CLASSES:
        errs.append("finding_id, topic or claim_class is invalid")
    errs += ["text refused " + c for c in text_rules(f["text"], False)] if isinstance(f["text"], str) and f["text"].strip() \
        else ["text is empty"]
    cites = f["cites"] if isinstance(f["cites"], list) else []
    if any(not isinstance(c, dict) or not isinstance(c.get("kind"), str) or
           set(c) != ({"kind", "label", "url", "review"} if c.get("kind") == "law" else {"kind", "label"}) or
           (c.get("kind") == "law" and c.get("review") not in ("verified", "likely", "needs_attorney_review")) for c in cites):
        return errs + ["cite keys or review differ from the schema"]
    kinds = [c["kind"] for c in cites]
    if any(k not in ("law", "policy", "record") or not isinstance(c["label"], str) or not c["label"].strip()
           for k, c in zip(kinds, cites)) or "record" not in kinds or not {"law", "policy"} & set(kinds):
        errs.append("cites need kind law/policy/record with labels, a law or policy cite and a record cite")
    if any(k == "law" and not law_url_ok(c["url"]) for k, c in zip(kinds, cites)):
        errs.append("law cite url is not https on " + " or ".join(HOSTS))
    r = f["review"] if isinstance(f["review"], dict) else {}
    if set(r) - {"content_hash"} != REVIEW_KEYS or not all(isinstance(v, str) for v in r.values()) or \
            not re.fullmatch(r"(?:[0-9a-f]{64})?", r.get("content_hash", "")):  # DF-APPROVAL-TIME-BIND: absent = legacy
        return errs + ["review keys or values differ from the schema"]
    if r["status"] not in ("pending", "approved", "needs-review") + tuple(s for s in ACTIONS if logged is None or [f["finding_id"], ACTIONS[s]] in logged):
        errs.append("review status is not pending, approved or needs-review")
    elif r["status"] in ("approved",) + tuple(ACTIONS) and not (r["approved_by"].strip() and r["approval_ref"].strip() and iso_day(r["approved_on"])):
        errs.append("approved needs approved_by, an ISO approved_on and approval_ref")
    return errs
def check(path, run=None, logged=None):
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        doc = None
    if not isinstance(doc, dict) or set(doc) != TOP_KEYS or type(doc["schema_version"]) is not int or doc["schema_version"] != 1 or \
            doc["header"] != HEADLINE or not all(matches(SLUG.pattern, doc[k]) for k in ("slug", "agency")) or \
            not iso_day(doc["run_date"]) or any(doc[k] not in compare.PROVIDERS for k in ("author_family", "verifier_family")) or \
            not isinstance(doc["findings"], list):
        return print("file: schema or header is invalid\nfindings=0 approved=0 errors=1" + (" drift=0" if run else "")) or 1
    errs, approved = [], 0
    for n, f in enumerate(doc["findings"], 1):
        fid = f.get("finding_id") if isinstance(f, dict) else None
        name = fid if isinstance(fid, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,32}", fid) else "#%d" % n
        errs += ["finding %s: %s" % (name, e) for e in finding_errors(f, logged)]
        approved += isinstance(f, dict) and isinstance(f.get("review"), dict) and f["review"].get("status") == "approved"
    notes, moved = drift(doc, run) if run and not errs else ([], [])
    errs += history(doc, run) if run and not errs and not moved else []
    last = "findings=%d approved=%d errors=%d" % (len(doc["findings"]), approved, len(errs + moved))
    print("\n".join(notes + claim_notes(doc["findings"]) + errs + moved + [last + (" drift=%d" % len(moved) if run else "")]))
    return 1 if errs or moved else 0
def stage(run):  # RF1130-3 -> (stage, counts); check's per-entry lines are captured, never printed
    if not (run / "PUBLISH.json").exists():
        return "no-export", None
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            check(run / "PUBLISH.json", run)
    except Exception:  # noqa: BLE001 - fail closed: a run that cannot be re-derived is drifted, counts unknown
        return "drifted", None
    n = {k: int(v) for k, v in re.findall(r"(\w+)=(\d+)", buf.getvalue().splitlines()[-1])}
    counts = (n["findings"], n["findings"] - n["approved"], n["approved"], n["errors"])
    return ("invalid" if n["errors"] > n["drift"] else "drifted" if n["drift"] else "pending" if not n["approved"]
            else "approved" if n["approved"] == n["findings"] else "partly-approved"), counts
def status(store, as_json=False):  # RF1130-3: one publication-stage line per verified run (agencies/*/runs/*), read-only
    schema, note = "flock-publish-status-v1", "review-required; G decides any site use"  # RF0910-11: --json, same rows and exit
    if (store / "agencies").is_symlink() or not (store / "agencies").is_dir():
        if as_json:
            return print(json.dumps({"error": "no agencies folder", "schema": schema}, sort_keys=True)) or 2
        return print("status: no agencies folder", file=sys.stderr) or 2
    name, rows = lambda p: p.name if re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", p.name) else "?", []  # noqa: E731
    for agency in sorted(store.joinpath("agencies").iterdir()):
        runs = agency / "runs"
        if agency.is_symlink() or runs.is_symlink():  # links are never followed
            rows.append((name(agency), "-", "link-refused", None))
            continue
        for run in sorted(runs.iterdir()) if runs.is_dir() else []:
            if run.is_symlink() or (run / "PUBLISH.json").is_symlink():
                rows.append((name(agency), name(run), "link-refused", None))
            elif run.is_dir() and (run / "VERIFY.json").exists():  # an unverified run has no publication stage
                rows.append((name(agency), name(run)) + stage(run))
    tally, line = collections.Counter(row[2] for row in rows), "publish | %s | %s | %s | findings=%s pending=%s approved=%s errors=%s"
    stages, code = ("no-export", "invalid", "drifted", "pending", "partly-approved", "approved"), 1 if tally["invalid"] or tally["drifted"] or tally["link-refused"] else 0
    if as_json:  # counts are integers, or null where the text shows "-"; link_refused is a JSON-only total
        keys = ("agency", "run", "stage", "findings", "pending", "approved", "errors")
        totals = {"runs": len(rows), **{k.replace("-", "_"): tally[k] for k in stages + ("link-refused",)}}
        doc = {"schema": schema, "runs": [dict(zip(keys, row[:3] + (row[3] or (None,) * 4))) for row in rows], "totals": totals, "note": note}
        return print(json.dumps(doc, sort_keys=True, ensure_ascii=False)) or code
    print("".join(line % (row[:3] + (row[3] or ("-",) * 4)) + "\n" for row in rows), end="")
    print("publish | runs=%d %s | %s" % (len(rows), " ".join("%s=%d" % (k.replace("-", "_"), tally[k]) for k in stages), note))
    return code
def recheck(run, today, dry):  # DF1537-10: approved entries citing a disputed, missing or expired fact -> needs-review (exit 3)
    target, buf = run / "PUBLISH.json", io.StringIO()
    if target.is_symlink() or not target.is_file():
        return print("PUBLISH.json: missing\nrecheck refused | nothing written") or 1
    with contextlib.redirect_stdout(buf):
        bad = check(target, logged=[r[:2] for r in change_log(run) or []])  # schema gate; a terminal status needs its change row
    doc = None if bad else json.loads(target.read_text(encoding="utf-8"))
    notes, moved = drift(doc, run, recheck=True) if doc else ([], [])  # drift gate: a FACTS.csv edit is the one allowance
    if bad or moved:
        return print("\n".join(buf.getvalue().splitlines() + notes + moved + ["recheck refused | nothing written"])) or 1
    _, findings, facts, _ = verify_tool.load(run)
    cited, lines, approved = {f["finding_id"]: list(dict.fromkeys(compare.ids(f["fact_ids"]))) for f in findings}, [], 0
    for n, e in ((n, e) for n, e in enumerate(doc["findings"], 1) if e["review"]["status"] == "approved"):
        approved, found = approved + 1, [facts[i] for i in cited[e["finding_id"]] if i in facts]
        why = {"disputed": sum(r["status"] == "disputed" for r in found), "missing": len(cited[e["finding_id"]]) - len(found),
               "expired": sum("" < r["effective_to"] < today for r in found)}  # dates are checked YYYY-MM-DD
        if any(why.values()):
            e["review"]["status"] = "needs-review"  # approved_by/on/ref stay as the audit trail
            name = e["finding_id"] if re.fullmatch(r"[A-Za-z0-9_-]{1,32}", e["finding_id"]) else "#%d" % n
            lines.append("recheck | %s | needs-review | %s" % (name, ",".join("%s=%d" % kv for kv in why.items() if kv[1])))
    if lines and not dry:
        verify_tool.write(target, json.dumps(doc, indent=2, ensure_ascii=False) + "\n")
    print("\n".join(lines + ["recheck | approved=%d moved=%d | review-required; G decides any site use" % (approved, len(lines))]))
    return 3 if lines else 0
def gate(run):  # check's lines are captured (ids and rules only) -> (failed, lines, doc)
    buf, target = io.StringIO(), run / "PUBLISH.json"
    if target.is_symlink() or not target.is_file(): return True, ["PUBLISH.json: missing or a link"], None  # noqa: E701
    with contextlib.redirect_stdout(buf):
        failed = check(target, run)
    return failed, buf.getvalue().splitlines(), None if failed else json.loads(target.read_text(encoding="utf-8"))
def change(run, a, dry=False):  # DF1537-11 withdraw/correct: approved or needs-review -> withdrawn/superseded; change-log row first
    log, status, replaced = run / CHANGES, "withdrawn" if a.command == "withdraw" else "superseded", ""
    failed, lines, doc = gate(run)
    errs = lines if failed else []
    entry = next((f for f in doc["findings"] if f["finding_id"] == a.finding), None) if doc else None
    if doc and (not entry or entry["review"]["status"] not in ("approved", "needs-review") or
                finding_errors({**entry, "review": {**entry["review"], "status": status}})):  # needs-review keeps its approval fields
        errs.append("--finding: not an approved or needs-review entry")
    elif entry and not (iso_day(a.on) and entry["review"]["approved_on"] <= a.on <= datetime.date.today().isoformat()):
        errs.append("--on: not a YYYY-MM-DD from approved_on to today")
    errs += ["--%s: empty, over 80 characters or has a newline" % k for k, v in (("by", a.by), ("approval-ref", a.approval_ref))
             if not (v.strip() and re.fullmatch(r"[^\r\n]{1,80}", v))]
    errs += ["PUBLISH-CHANGES.csv: is a symlink"] if log.is_symlink() else []
    if a.command == "correct" and not errs:
        path, _, new_id = a.replaced_by.rpartition(":")
        new = Path(path).resolve()
        failed, lines, fresh = (True, ["--replaced-by: not a run of the same agency"], None) if not path or new.parent != run.parent or \
            new == verify_tool.REPO or verify_tool.REPO in new.parents else gate(new)
        other = next((f for f in fresh["findings"] if f["finding_id"] == new_id), None) if fresh else None
        errs += ["--replaced-by: " + line for line in lines] if failed else ["--replaced-by: not an approved entry"] if \
            not other or other["review"]["status"] != "approved" else ["--replaced-by: is the same entry"] if (new, new_id) == (run, a.finding) \
            else ["--replaced-by: text equals the old text"] if compare.squash(other["text"]) == compare.squash(entry["text"]) else []
        replaced = "%s:%s" % (new.name, new_id)
    if errs:
        return print("\n".join(errs + ["%s refused | nothing written%s" % (a.command, " (dry run)" if dry else "")])) or 1
    if dry:  # RF0910-10: every check above ran; no open, truncate, unlink or write is reached
        return print("would %s | %s | %s%s\ndry run | nothing written" % (status, short(a.finding), "by %s | " % replaced if replaced else "", a.on)) or 0
    row, before = io.StringIO(), log.read_bytes() if log.exists() else None
    csv.writer(row, lineterminator="\n").writerows(([] if before else [CHANGE_HEADER]) + [[a.finding, a.command, a.on, a.by, a.approval_ref, replaced]])
    with os.fdopen(os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600), "ab") as out: out.write(row.getvalue().encode())  # noqa: E701
    entry["review"]["status"] = status  # approved_by/on/ref stay as the audit trail
    try:
        verify_tool.write(run / "PUBLISH.json", json.dumps(doc, indent=2, ensure_ascii=False) + "\n")
    except BaseException:  # the log row is taken back: the file is byte-identical to before (or absent again)
        log.unlink() if before is None else os.truncate(log, len(before))
        raise
    return print("%s | %s | %s%s" % (status, short(a.finding), "by %s | " % replaced if replaced else "", a.on)) or 0
def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", nargs="?", choices=["export", "status", "stage", "recheck", "withdraw", "correct"],
                        metavar="{export,status,stage,recheck}|{withdraw,correct}")
    parser.add_argument("rundir", nargs="?")
    parser.add_argument("--site-slug"); parser.add_argument("--check"); parser.add_argument("--run")
    parser.add_argument("--copy"); parser.add_argument("--out")  # stage only (NB-DF-17, tools/flock_publish_stage.py)
    parser.add_argument("--today"); parser.add_argument("--dry-run", action="store_true")  # recheck (DF1537-10) or stage without --out (RF0310-7)
    parser.add_argument("--json", action="store_true")  # status only (RF0910-11)
    for flag in ("--finding", "--on", "--by", "--approval-ref", "--replaced-by"): parser.add_argument(flag)  # noqa: E701 - DF1537-11
    args = parser.parse_args(argv)
    usage = ("usage: export RUNDIR --site-slug S | --check FILE [--run RUNDIR] | status STORE [--json] | stage RUNDIR --copy FILE --out DIR"
             " | stage RUNDIR --copy FILE --dry-run | recheck RUNDIR [--today YYYY-MM-DD] [--dry-run]"
             " | withdraw RUNDIR --finding ID --on D --by NAME --approval-ref REF [--dry-run] | correct RUNDIR --finding ID --replaced-by NEWRUNDIR:NEWID"
             " --on D --by NAME --approval-ref REF [--dry-run]")
    changing = args.command in ("withdraw", "correct") and args.rundir and None not in (args.finding, args.on, args.by, args.approval_ref) and \
        (args.replaced_by is None) == (args.command == "withdraw") and (args.check, args.run, args.site_slug, args.copy, args.out) == (None,) * 5
    if (args.finding, args.on, args.by, args.approval_ref, args.replaced_by) != (None,) * 5 and not changing: parser.error(usage)  # noqa: E701
    rechecking = args.command == "recheck" and args.rundir and (args.check, args.run, args.site_slug, args.copy, args.out) == (None,) * 5
    staging = args.command == "stage" and args.rundir and args.copy and (args.out is None) == args.dry_run and (args.check, args.run, args.site_slug) == (None,) * 3
    if args.today is not None and not rechecking or args.dry_run and not (rechecking or staging or changing) or rechecking and args.today is not None and not iso_day(args.today):
        parser.error(usage)
    checking = args.check and args.run != "" and not (args.command or args.rundir or args.site_slug)
    listing = args.command == "status" and args.rundir and (args.check, args.run, args.site_slug) == (None,) * 3
    if args.json and not listing: parser.error(usage)  # noqa: E701
    if (args.copy is not None or args.out is not None) and not staging: parser.error(usage)  # noqa: E701
    if checking and args.run is None:
        return check(args.check)
    if not (checking or listing or staging or rechecking or changing) and (args.command != "export" or not args.rundir or args.check or args.run is not None or
                                                 not SLUG.fullmatch(args.site_slug or "")):
        parser.error(usage)
    run = Path(args.run if checking else args.rundir).resolve()
    if run == verify_tool.REPO or verify_tool.REPO in run.parents:
        return print("flock-publish: %s is inside the repository" % ("STORE" if listing else "RUNDIR")) or 1
    try:
        if rechecking:
            return recheck(run, args.today or datetime.date.today().isoformat(), args.dry_run)
        if changing:
            return change(run, args, args.dry_run)
        if staging:  # loaded only for its verb; --out/--copy are refused inside the same repository root
            spec = importlib.util.spec_from_file_location("_flock_publish_stage", Path(__file__).resolve().with_name("flock_publish_stage.py"))
            spec.loader.exec_module(verb := importlib.util.module_from_spec(spec))
            return verb.stage(run, args.copy, args.out, verify_tool.REPO, args.dry_run)
        return status(run, args.json) if listing else check(args.check, run) if checking else export(run, args.site_slug)
    except (OSError, ValueError) as exc:  # the class only, never a path or record text
        return print("io: %s" % type(exc).__name__) or 1
if __name__ == "__main__":
    sys.exit(main())
