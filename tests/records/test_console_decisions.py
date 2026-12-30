"""The read-only decisions list joins synthetic journal entries to one admitted export."""
import ast
import inspect
import io
import json
import re
from contextlib import redirect_stderr
from datetime import datetime, timezone
from unittest import mock

from campaign_tool.records import console_journal as journal, console_page_decisions as decisions_page, console_pages, console_snapshot
from campaign_tool.records import approval_queue as aq, console_apply, console_export, console_layout as layout
from tests.records.test_console_copy import banned_words, visible_text
from tests.records.test_console_export import tree_state
from tests.records.test_console_journal import Journal, set_manifest
from tests.records.test_console_model import RUN
from tests.records.test_console_snapshot import RUN2, OpenSpy, Panel

WAITING = "Waiting for the next records update"
CUTOFF = "2026-07-14T06:06:00Z"
APPLIED = {"outcome": "APPLIED"}


def refusal(code):
    return {"outcome": code, "refusal": code}


def rows(page):
    return re.findall(r'<li class="decision">(.*?)</li>', page)


def line(what, item, outcome, css="outcome"):
    """The plain part of one decision: what, which item, and whether it took effect."""
    return f'<span class="what">{what}</span><span>{item}</span><span class="{css}">{outcome}</span>'


def task(html):
    return re.findall(r'<section class="task"><h2>([^<]*)</h2><p>([^<]*)</p>(.*?)</section>', html)


class DecisionHistory(Journal):
    def record(self, action, minute, target=None, *, pid=None, **fields):
        pin = console_snapshot.Pin("", RUN, pid or self.pid, "fixture-export", CUTOFF)
        at = f"2026-07-14T06:{minute:02d}:00Z"
        with mock.patch.object(journal, "datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime.fromisoformat(at)
            return journal.append(str(self.j), pin, fields.pop("actor", "actor-sentinel"), "/route-sentinel", action,
                                  target if target is not None else self.pending_id, fields.pop("revision", 7),
                                  fields.pop("value", "body-signature-sentinel"), **fields)

    def test_decisions_keeps_recorded_and_applied_separate(self):
        approve = self.record("approve", 0)
        future = self.record("message_link_relink", 7, "d" * 64)
        reject = self.record("reject", 1)
        edit = self.record("edit", 2)
        self.record("packet_approve", 3)
        self.record("finding_reject", 4, "sample-pd:finding", kind=journal.FINDING_KIND, revision="a" * 64,
                    value='{"analysis_root_sha256":"' + "b" * 64 + '","reason":"finding-sentinel"}')
        self.record("off", 5, "switch", pid="0" * 16)
        switch = self.record("off", 6, "switch")  # exactly at the cutoff is not newer
        self.make_export(mutate=set_manifest(exported_at=CUTOFF, applied_journal_ids=[approve, future],
                         apply_outcomes={approve: APPLIED, future: APPLIED, reject: refusal("STALE_REVISION"),
                                         edit: refusal("DEFERRED"), switch: refusal("REFUSED switch_invalid")}))
        self.up()
        before = tree_state(self.tmp)
        spy = OpenSpy(self.tmp)
        with mock.patch.object(journal.os, "open", spy):
            page = self.get("/decisions")
        self.assertEqual(tree_state(self.tmp), before)
        self.assertEqual(spy.writes, [])
        self.assertIn('href="/decisions" aria-current="page"', page)
        self.assertNotIn("<form", page)
        for secret in ("sentinel", "d" * 64, "a" * 64, "b" * 64, *(e["entry_id"] for e in self.lines())):
            self.assertNotIn(secret, page)
        review = "/review?id=" + self.pending_id
        expected = [
            (7, "Move an email to another request", "/board", "Email", WAITING),
            (6, "Turn off public updates", "/public-updates", "Public-update switch",
             "Not used. The records update did not apply it."),
            (4, "Reject finding", "/findings/review", "Finding review", WAITING),
            (3, "Approve packet", "/packets", "Packet", WAITING),
            (2, "Edit draft", review, "Draft", "Not done yet. The records update left it for later."),
            (1, "Reject draft", review, "Draft", "Not used. It changed after you decided."),
            (0, "Approve draft", review, "Draft", "Done"),
        ]
        self.assertEqual(len(rows(page)), len(expected))
        for row, (minute, action, href, kind, outcome) in zip(rows(page), expected):
            with self.subTest(action=action):
                self.assertIn(f'<span class="when">Jul 13, 2026 at 11:{minute:02d} PM</span>', row)
                css = "refused" if outcome.startswith("Not used.") else "outcome"
                self.assertIn(line(action, f'<a href="{href}">{kind}</a>', outcome, css), row)
        # The one task: two refused decisions need G; the button opens the newest refused one that has a page.
        self.assertEqual(task(page), [(
            "Needs you", "2 decisions were not applied. The newest: Turn off public updates. The records update did not "
                         "apply it. Decide again if you still want it.",
            '<a class="task-primary" href="/public-updates">Open the public-update switch</a>')])
        self.assertEqual(banned_words(page), [])
        self.assertIn(layout.TASK_STYLE, page)  # the redesigned page keeps the task shell

    def test_task_box_counts_waiting_and_unknown_and_says_all_done_only_when_every_decision_took_effect(self):
        # A deferred or unknown result must never read as "All done"; a refusal always comes first.
        done, other = self.record("approve", 0), self.record("reject", 1)
        name = self.make_export(mutate=set_manifest(exported_at=CUTOFF))
        self.up()
        path = self.root / "exports" / name / "EXPORT.json"
        manifest = json.loads(path.read_text())
        path.chmod(0o600)  # synthetic owner rewrite of the outcome claims, as in the invalid-outcome test below
        for outcome, expected in (
                ("DEFERRED", [("Waiting", "1 decision is waiting for the next records update.", "")]),
                ("WAITING", [("Waiting", "1 decision is waiting for the next records update.", "")]),
                ("UNKNOWN", [("Waiting", "We cannot tell yet what happened to 1 decision.", "")]),
                ("APPLIED", [("All done", "Every decision you made here has taken effect.", "")]),
                ("STALE_REVISION", [("Needs you", "Reject draft: not applied. It changed after you decided. "
                                                  "Decide again if you still want it.",
                                     '<a class="task-primary" href="/review?id=%s">Open the draft</a>'
                                     % self.pending_id)])):
            with self.subTest(outcome=outcome):
                applied = [done, other] if outcome == "APPLIED" else [done]
                receipt = APPLIED if outcome == "APPLIED" else refusal(outcome)
                outcomes = {done: APPLIED} if outcome == "WAITING" else {done: APPLIED, other: receipt}  # no receipt yet
                path.write_text(json.dumps({**manifest, "applied_journal_ids": applied, "apply_outcomes": outcomes}))
                page = self.get("/decisions")
                self.assertEqual(task(page), expected)
                # RETURN #2287: a waiting or deferred decision can still be refused, so nothing promises it takes effect
                self.assertNotIn("take effect at", page)
                self.assertNotIn("takes effect", page)
        self.assertIn("Not known yet", decisions_page._task([("Approve draft", None, decisions_page.UNAVAILABLE)], None))

    def test_invalid_outcome_does_not_claim_applied_or_echo_values(self):
        ident = self.record("reject", 0, 'https://example.invalid/unsafe-target')
        future = self.record("unknown-sentinel", 7)
        name = self.make_export(mutate=set_manifest(exported_at=CUTOFF))
        self.up()
        path = self.root / "exports" / name / "EXPORT.json"
        manifest = json.loads(path.read_text())
        del manifest["applied_journal_ids"], manifest["apply_outcomes"]
        path.chmod(0o600)  # synthetic owner rewrite of manifest metadata, not a change to export admission
        cases = [("legacy export", None, None), ("listed but no receipt", [ident], {}),
                 ("receipt but not listed", [], {ident: APPLIED}),
                 ("duplicate applied ID", [ident, ident], {ident: APPLIED}),
                 ("mis-shaped list", ident, {ident: APPLIED}),
                 ("extra field", [ident], {ident: {**APPLIED, "refusal": "raw-sentinel"}}),
                 ("unknown status", [], {ident: refusal("UNKNOWN")}),
                 ("unsafe refusal", [], {ident: refusal("REFUSED <raw-sentinel>")}),
                 ("null receipt", [], {ident: None})]
        for case, applied, outcomes in cases:
            with self.subTest(case=case):
                claims = {} if outcomes is None else {
                    "applied_journal_ids": applied, "apply_outcomes": {**outcomes, future: APPLIED}}
                path.write_text(json.dumps({**manifest, **claims}))
                page = self.get("/decisions")
                newer, older = rows(page)
                self.assertIn(line("A decision this page cannot name yet", "No page to open", WAITING), newer)
                self.assertIn(line("Reject draft", "Draft", "Not known yet"), older)  # an unsafe target gets no link
                self.assertNotIn("sentinel", page)
                self.assertNotIn("unsafe-target", page)

    def test_a_refusal_made_again_later_no_longer_needs_g(self):
        # AGE-3184 live census 12-15 01:50 (GET only): "Needs you: 9 decisions were not applied" while a later edit and
        # approval of the same draft was already Done. Only a newer decision that does the same thing (an edit and
        # approve counts as an edit or approval) to the same item, and took effect, settles a refusal. Fails if a
        # different later decision, an older one, or one on another item settles it.
        a, b, c, d, e, f = ("%02x" % n * 32 for n in (161, 178, 195, 212, 229, 246))
        stale = refusal("STALE_REVISION")
        ids = {"a_edit": self.record("edit", 1, a), "a_done": self.record("edit_click_approve", 2, a),
               "b_reject": self.record("reject", 3, b), "b_done": self.record("edit_click_approve", 4, b),
               "c_done": self.record("edit_click_approve", 5, c), "c_edit": self.record("edit", 6, c),
               "d_edit": self.record("edit", 7, d), "e_done": self.record("edit_click_approve", 8, e),
               "f_edit": self.record("edit", 9, f)}
        self.record("edit", 31, f)  # made again after the records copy: still waiting, so it settles nothing yet
        done = [ids[k] for k in ids if k.endswith("_done")]
        self.make_export(mutate=set_manifest(exported_at="2026-07-14T06:30:00Z", applied_journal_ids=done, apply_outcomes={
            **{i: APPLIED for i in done},
            **{ids[k]: stale for k in ("a_edit", "b_reject", "c_edit", "d_edit", "f_edit")}}))
        self.up()
        page = self.get("/decisions")
        self.assertEqual(task(page), [(
            "Needs you", "4 decisions were not applied. The newest: Edit draft. It changed after you decided. "
                         "Decide again if you still want it.",
            '<a class="task-primary" href="/review?id=%s">Open the draft</a>' % f)])
        self.assertEqual(sum("Not used." in r for r in rows(page)), 5)  # the history still shows every refusal
        # AGE-3184 live census 12-15: "Refused. The item changed after you decided." Fails if "Refused" or "The item"
        # comes back in what G reads. Nearest allowed: "Not done yet." stays the waiting state.
        self.assertNotIn("Refused", visible_text(page))
        self.assertNotIn("The item", visible_text(page))
        self.assertEqual(banned_words(page), [])

    def test_a_decision_in_the_same_second_never_settles_a_refusal(self):
        # AGE-3184 #2400 RETURN: times are kept to the second and an entry's id is a content hash, so a tie said
        # nothing about which decision came later, yet the id decided it. Contract: only a decision recorded at a later
        # second settles a refusal; a tie leaves it with G. Fails if an applied decision in the same second (older in
        # the journal) hides the refusal, in either id order.
        pairs, orders = [], set()
        for n in range(1, 40):
            target = "%064x" % n
            done = self.record("edit_click_approve", 2, target)  # appended first: the older decision
            refused = self.record("edit", 2, target)  # same second, appended after it
            pairs.append((done, refused))
            orders.add(done > refused)
            if len(orders) == 2 and len(pairs) >= 2:
                break
        self.assertEqual(orders, {True, False})  # both id orders are covered
        self.make_export(mutate=set_manifest(exported_at=CUTOFF, applied_journal_ids=[d for d, _ in pairs],
                                             apply_outcomes={**{d: APPLIED for d, _ in pairs},
                                                             **{r: refusal("STALE_REVISION") for _, r in pairs}}))
        self.up()
        page = self.get("/decisions")
        (heading, text, _), = task(page)
        self.assertEqual(heading, "Needs you")
        self.assertTrue(text.startswith("%d decisions were not applied." % len(pairs)), text)
        self.assertEqual(banned_words(page), [])

    def test_all_done_says_a_refusal_was_made_again(self):
        first, again = self.record("approve", 1), self.record("edit_click_approve", 2)
        self.make_export(mutate=set_manifest(exported_at=CUTOFF, applied_journal_ids=[again], apply_outcomes={
            first: refusal("STALE_REVISION"), again: APPLIED}))
        self.up()
        self.assertEqual(task(self.get("/decisions")), [(
            "All done", "Nothing needs you. 1 decision was not applied, but you made it again later and that took effect.",
            "")])

    def test_a_refusal_on_a_draft_since_turned_down_or_replaced_no_longer_needs_g(self):
        # AGE-3184 live census 12-18 00:40 (GET only): "Needs you: 2 decisions were not applied ... Decide again if you
        # still want it. Open the draft" led to two Pismo Beach drafts the Draft history lists as "Turned down": there
        # was nothing left to decide. A refused decision on a draft that the records copy now has turned down or
        # replaced settles; on a draft still waiting, or one approved (an edit may have been lost), it stays with G.
        # Fails if the journal's own pending overlay (not the records copy) decides it, or if a missing queue hides
        # the refusal.
        a, b = ("%064x" % n for n in (31, 32))
        stale = refusal("STALE_REVISION")
        ids = {"a": self.record("edit_click_approve", 1, a), "b": self.record("edit", 2, b),
               "c": self.record("approve", 3, self.pending_id)}

        def queue(status_by_id):
            def mutate(dest):
                set_manifest(exported_at=CUTOFF, applied_journal_ids=[],
                             apply_outcomes={ident: stale for ident in ids.values()})(dest)
                path = dest / "console-model" / "queue.json"
                doc = json.loads(path.read_text())
                template = next(r for r in doc["rows"] if r["id"] == self.pending_id)
                doc["rows"] = [r for r in doc["rows"] if r["id"] != self.pending_id] + [
                    {**template, "id": ident, "status": status} for ident, status in status_by_id.items()]
                path.write_text(json.dumps(doc))
            installed.append(len(installed))  # one records copy per second of a fixed clock: names never collide
            with mock.patch.object(console_export, "datetime", wraps=datetime) as clock:
                clock.now.return_value = datetime(2026, 12, 18, 9, 0, len(installed), tzinfo=timezone.utc)
                self.make_export(mutate=mutate)

        installed = []
        queue({a: "rejected", b: "superseded", self.pending_id: "pending"})
        self.up()
        page = self.get("/decisions")
        self.assertEqual(task(page), [(
            "Needs you", "Approve draft: not applied. It changed after you decided. Decide again if you still want it.",
            '<a class="task-primary" href="/review?id=%s">Open the draft</a>' % self.pending_id)])
        self.assertEqual(sum("Not used." in r for r in rows(page)), 3)  # the history still shows every refusal
        queue({a: "rejected", b: "rejected", self.pending_id: "superseded"})
        self.assertEqual(task(self.get("/decisions")), [(
            "All done", "Nothing needs you. 3 decisions were not applied, but those drafts were later turned down or "
                        "replaced by a newer draft.", "")])
        queue({a: "rejected", b: "rejected", self.pending_id: "rejected"})
        self.assertEqual(task(self.get("/decisions")), [(
            "All done", "Nothing needs you. 3 decisions were not applied, but those drafts were later turned down.", "")])
        queue({a: "approved", b: "rejected", self.pending_id: "rejected"})
        (heading, text, button), = task(self.get("/decisions"))  # approved, maybe without the lost edit: still G's
        self.assertEqual((heading, text), ("Needs you", "Edit and approve draft: not applied. It changed after you "
                                                        "decided. Decide again if you still want it."))
        self.assertIn('href="/review?id=%s"' % a, button)  # the other order: the one left is the oldest refusal
        queue({b: "rejected", self.pending_id: "rejected"})  # a's draft is not in the copy
        self.assertEqual(task(self.get("/decisions"))[0][0], "Needs you")
        queue({a: "rejected", b: "rejected", self.pending_id: "pending"})
        self.record("reject", 59)  # a reject of the waiting draft, after the copy: the overlay says turned down
        (heading, text, _), = task(self.get("/decisions"))
        self.assertEqual(heading, "Needs you")
        self.assertTrue(text.startswith("Approve draft: not applied."), text)
        self.assertEqual(banned_words(self.get("/decisions")), [])

    def test_a_refusal_stays_with_g_when_the_drafts_cannot_be_read(self):
        # The records copy's draft list is unreadable: no draft counts as settled by it; the page still loads.
        ident = self.record("approve", 1)
        self.make_export(mutate=set_manifest(exported_at=CUTOFF, applied_journal_ids=[], apply_outcomes={
            ident: refusal("STALE_REVISION")}))
        self.up()
        with mock.patch.object(console_snapshot.SnapshotSource, "queue_rows", side_effect=aq.ApprovalQueueError("x")):
            page = self.get("/decisions")
        self.assertEqual(task(page)[0][0], "Needs you")

    def test_only_the_newest_decisions_are_open_and_older_ones_fold(self):
        # AGE-3184 live census 12-15: 158 decisions listed open. Fails if more than OPEN show before the fold, any is
        # lost or the order changes.
        for minute in range(decisions_page.OPEN + 3):
            self.record("ocr_confirm", minute, "%064x" % minute)
        self.make_export(mutate=set_manifest(exported_at=CUTOFF))
        self.up()
        page = self.get("/decisions")
        self.assertEqual(len(rows(page)), decisions_page.OPEN + 3)
        before, fold, after = page.partition('<details class="decisions-more"><summary>Show 3 older decisions</summary>')
        self.assertTrue(fold)
        self.assertEqual(len(rows(before)), decisions_page.OPEN)
        self.assertIn("11:%02d PM" % (decisions_page.OPEN + 2), rows(before)[0])  # newest first
        self.assertEqual(len(rows(after)), 3)
        self.assertIn("11:00 PM", rows(after)[-1])
        self.assertEqual(banned_words(page), [])

    def test_decisions_made_together_read_as_one_row_and_dates_are_not_zero_padded(self):
        # AGE-3184 live census 12-15 (GET only): 191 rows, 43 of them "Reject draft · Draft · Done" in one minute and
        # 74 "The computer confirmed a scanned page"; 51 dates read "Dec 09, 2026". Contract: decisions that took
        # effect, made in the same minute, doing the same thing to the same kind of item, read as one row with a count
        # of the items, each item's own link kept. Believable bugs: a refused or waiting decision hidden inside a
        # count, one draft decided twice counted as two drafts, a draft's own link lost, the fold counting rows not
        # decisions.
        a, b, c, d, e = ("%064x" % n for n in (10, 11, 12, 13, 14))
        rejected = [self.record("reject", 5, t) for t in (a, b, c)]
        stale = self.record("reject", 5, d)  # same minute, refused: keeps its own row
        pages = [self.record("ocr_confirm", 4, "%064x" % n, actor="model:checker-sentinel/pages") for n in (20, 21, 22)]
        twice = [self.record("edit", 3, e), self.record("edit", 3, e, revision=8)]
        alone = self.record("approve", 2, a)
        for t in (b, c):
            self.record("approve", 31, t)  # after the records copy: waiting, never grouped
        done = rejected + pages + twice + [alone]
        self.make_export(mutate=set_manifest(exported_at=CUTOFF, applied_journal_ids=done, apply_outcomes={
            **{i: APPLIED for i in done}, stale: refusal("STALE_REVISION")}))
        self.up()
        page = self.get("/decisions")
        review = "/review?id="
        expected = [
            ("11:31 PM", line("Approve draft", '<a href="%s%s">Draft</a>' % (review, c), WAITING)),
            ("11:31 PM", line("Approve draft", '<a href="%s%s">Draft</a>' % (review, b), WAITING)),
            ("11:05 PM", line("Reject draft", '<a href="%s%s">Draft</a>' % (review, d),
                              "Not used. It changed after you decided.", "refused")),
            ("11:05 PM", line("Reject draft", '<details class="each"><summary>3 drafts</summary><p>%s</p></details>' %
                              " · ".join('<a href="%s%s">Draft %d</a>' % (review, t, n)
                                         for n, t in enumerate((c, b, a), 1)), "Done")),
            ("11:04 PM", line("The computer confirmed scanned pages", '<a href="/ocr-review">3 scanned pages</a>', "Done")),
            ("11:03 PM", line("Edit draft", '<a href="%s%s">1 draft, 2 times</a>' % (review, e), "Done")),
            ("11:02 PM", line("Approve draft", '<a href="%s%s">Draft</a>' % (review, a), "Done")),
        ]
        self.assertEqual(len(rows(page)), len(expected))
        for row, (when, plain) in zip(rows(page), expected):
            with self.subTest(row=plain[:60]):
                self.assertIn('<span class="when">Jul 13, 2026 at %s</span>' % when, row)
                self.assertIn(plain, row)
        self.assertEqual(task(page)[0][0], "Needs you")  # the refusal still needs G
        self.assertEqual(banned_words(page), [])
        with mock.patch.object(decisions_page, "OPEN", 4):
            folded = self.get("/decisions")
        self.assertIn('<summary>Show 6 older decisions</summary>', folded)  # 3 pages + 2 edits + 1 approval, 3 rows
        local = datetime(2026, 12, 9, 8, 44, tzinfo=decisions_page.PACIFIC)
        self.assertEqual(decisions_page._when(local), "Dec 9, 2026 at 8:44 AM")
        self.assertEqual(decisions_page._when(local.replace(day=19, hour=15, minute=5)), "Dec 19, 2026 at 3:05 PM")

    def test_a_refused_decision_between_done_ones_splits_the_row(self):
        # The other order of the case above: in one minute, Done, refused, Done, Done. The refusal keeps its own row
        # and the Done decisions on either side of it are never joined across it.
        a, b, c, d = ("%064x" % n for n in (30, 31, 32, 33))
        first = self.record("reject", 5, a)
        stale = self.record("reject", 5, d)
        after = [self.record("reject", 5, t) for t in (b, c)]
        done = [first] + after
        self.make_export(mutate=set_manifest(exported_at=CUTOFF, applied_journal_ids=done, apply_outcomes={
            **{i: APPLIED for i in done}, stale: refusal("STALE_REVISION")}))
        self.up()
        page = self.get("/decisions")
        expected = [line("Reject draft", '<details class="each"><summary>2 drafts</summary><p><a href="/review?id=%s">'
                         'Draft 1</a> · <a href="/review?id=%s">Draft 2</a></p></details>' % (c, b), "Done"),
                    line("Reject draft", '<a href="/review?id=%s">Draft</a>' % d,
                         "Not used. It changed after you decided.", "refused"),
                    line("Reject draft", '<a href="/review?id=%s">Draft</a>' % a, "Done")]
        self.assertEqual(len(rows(page)), len(expected))
        for row, plain in zip(rows(page), expected):
            self.assertIn(plain, row)

    def test_every_action_the_records_update_applies_has_plain_words(self):
        # Live 12-14: 20 of the journal's decisions read "Unknown action / Unknown item". In the code, the only applied
        # actions without words were an edited-then-approved draft and the computer's scanned-page fix. Every action
        # console_apply._apply dispatches, plus the two
        # applied elsewhere (finding review, hidden-text sign-off), must have words here.
        tree = ast.parse(inspect.getsource(console_apply._apply))
        names = {"PHONE_APPROVE": console_apply.PHONE_APPROVE, "OCR_CORRECT": console_apply.OCR_CORRECT,
                 "TIE_BATCH": aq.TIE_BATCH, "LINE_APPROVAL_ACTION": journal.LINE_APPROVAL_ACTION,
                 "DRAFTS_EDIT": journal.DRAFTS_EDIT}
        dispatched = set(console_apply.OCR_ACTIONS)
        for node in ast.walk(tree):
            if isinstance(node, ast.Compare) and isinstance(node.left, ast.Name) and node.left.id == "action":
                for side in node.comparators:
                    for value in (side.elts if isinstance(side, ast.Tuple) else [side]):
                        if isinstance(value, ast.Constant):
                            dispatched.add(value.value)
                        elif isinstance(value, (ast.Name, ast.Attribute)):
                            name = value.id if isinstance(value, ast.Name) else value.attr
                            if name != "OCR_ACTIONS":
                                dispatched.add(names[name])
        self.assertGreaterEqual(len(dispatched), 16)
        actions = dispatched | set(journal.FINDING_ACTIONS) | {journal.REDACTION_ACTION}
        self.assertEqual(sorted(actions - set(decisions_page.ACTIONS)), [])
        for action in sorted(actions):
            with self.subTest(action=action):
                self.assertEqual(banned_words(decisions_page.ACTIONS[action][0]), [])

    def test_edited_approval_and_the_computers_page_fixes_are_named(self):
        edited = self.record("edit_click_approve", 0)
        self.record("ocr_correct", 1, actor="model:corrector-sentinel/pages")
        self.record("ocr_confirm", 2, actor="model:checker-sentinel/pages")
        self.record("ocr_confirm", 3)  # G's own confirm keeps G's words
        self.make_export(mutate=set_manifest(exported_at=CUTOFF, apply_outcomes={edited: refusal("STALE_REVISION")}))
        self.up()
        page = self.get("/decisions")
        expected = [("Confirm a scanned page", '<a href="/ocr-review">Scanned page</a>', WAITING),
                    ("The computer confirmed a scanned page", '<a href="/ocr-review">Scanned page</a>', WAITING),
                    ("The computer corrected a scanned page", '<a href="/ocr-review">Scanned page</a>', WAITING),
                    ("Edit and approve draft", '<a href="/review?id=%s">Draft</a>' % self.pending_id,
                     "Not used. It changed after you decided.")]
        self.assertEqual(len(rows(page)), len(expected))
        for row, (what, item, outcome) in zip(rows(page), expected):
            with self.subTest(what=what):
                self.assertIn(line(what, item, outcome, "refused" if outcome.startswith("Not used.") else "outcome"), row)
        self.assertEqual(task(page), [(
            "Needs you", "Edit and approve draft: not applied. It changed after you decided. Decide again if you "
                         "still want it.", '<a class="task-primary" href="/review?id=%s">Open the draft</a>' % self.pending_id)])
        self.assertNotIn("Unknown", page)
        self.assertNotIn("sentinel", page)
        self.assertEqual(banned_words(page), [])

    def test_save_and_approve_for_drafts_has_plain_history_words(self):
        self.record(journal.DRAFTS_EDIT, 0)
        self.make_export(mutate=set_manifest(exported_at=CUTOFF))
        self.up()
        page = self.get("/decisions")
        draft = '<a href="/review?id=%s">Draft</a>' % self.pending_id
        self.assertEqual(len(rows(page)), 1)
        self.assertIn(line("Save and approve for Drafts", draft, WAITING), rows(page)[0])
        self.assertNotIn(journal.DRAFTS_EDIT, page)

    def test_request_keeps_its_pin_when_current_swaps(self):
        ident = self.record("edit", 0)
        older = self.make_export(mutate=set_manifest(exported_at=CUTOFF))
        newer = self.make_export(RUN2, set_manifest(exported_at=CUTOFF, applied_journal_ids=[ident],
                                                  apply_outcomes={ident: APPLIED}))
        current = self.root / "current"

        def swap(name):
            scratch = self.root / ".next"
            scratch.symlink_to("exports/" + name)
            scratch.replace(current)

        swap(older)
        self.up()
        find = console_pages.find

        def after_pin(target):
            swap(newer)
            return find(target)

        with mock.patch.object(console_pages, "find", after_pin):
            self.assertIn(WAITING, rows(self.get("/decisions"))[0])
        self.assertIn('<span class="outcome">Done</span>', rows(self.get("/decisions"))[0])

    def test_unreadable_journal_is_not_empty_history(self):
        self.make_export()
        self.up()
        path = self.j / journal.FILE
        raw = b"broken entry sentinel\n"
        path.write_bytes(raw)
        with redirect_stderr(io.StringIO()):
            page = self.get("/decisions", 503)
        self.assertIn("journal_unavailable", page)
        self.assertNotIn("sentinel", page)
        self.assertEqual(path.read_bytes(), raw)


class UnconfiguredDecisions(Panel):
    def test_without_decisions_dir_the_page_names_the_missing_configuration(self):
        self.make_export()
        self.up()
        page = self.get("/decisions")
        self.assertIn("<h2>Not turned on</h2><p>This console does not record decisions, so there are none to show.</p>", page)
        self.assertIn("Decisions: not configured on this console", page)  # Technical details
        self.assertEqual(banned_words(page), [])
        self.assertNotIn("<form", page)
