"""The host half of the sender: who decides, when, and what is written. The container half is the real one, as its own process."""
import contextlib
import importlib.util
import io
import json
import os
import random
import time
import unittest
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from campaign_tool.records import approval_queue as aq, console_journal as cj, letter_send as ls, mail_drafts as md
from tests.records.letter_world import NEW_CLAIMS, ACTOR, OFFICE, TEST, World, clock, later

CHOICES = {"reject": "APPLIED", "edit": "APPLIED", "edit_click_approve": "APPLIED", "approve": "SIGNATURE_REFUSED",
           "phone_approve": "SIGNATURE_REFUSED"}  # and how the hourly run ends each of them


def race(seed, how="ok", *, dies=None, cancel=True, minute=31, aimed=False):
    """Two timers at once and G's Cancel at a random moment, or one aimed between READY and the line; then two more minutes.
    -> (cancelled, letters handed over, state). Asserts what must never be, whatever the timing."""
    rng, world = random.Random(seed), World()
    try:
        assert world.tap()
        if seed % 2:
            world.tick(1)
        ready, cancelled = Path(world.root, "ready"), Path(world.root, "cancelled")

        def timer(wait, dies=None):
            time.sleep(wait)
            world.tick(minute, how, dies=dies, before_line=lambda: (ready.touch(), time.sleep(random.random() * 0.02)) if aimed else None)

        def tap_cancel():
            while aimed and not ready.exists():
                time.sleep(0.0005)
            time.sleep(rng.random() * (0.012 if aimed else 0.8))
            if world.cancel(minute):
                cancelled.touch()
        jobs = [world.aside(timer, 0, dies)] + ([world.aside(timer, rng.random() * 0.05)] if dies is None else [])
        jobs += [world.aside(tap_cancel)] if cancel else []
        for job in jobs:
            job.join()
        world.settle()
        for extra in (1, 2):
            world.tick(minute + extra)
        mails, lines, state = len(world.mails()), Counter(world.lines()), world.state(minute + 10)
        assert mails <= 1, "TWICE"
        assert not (cancelled.exists() and (mails or lines[ls.SENDING])), "CANCELLED AND SENT"
        assert lines[ls.SENDING] <= 1 and mails <= lines[ls.SENDING], "LINES"
        assert not mails or state in ("sent", "unknown"), "UNTRUE: " + state
        return cancelled.exists(), mails, state
    finally:
        world.close()


def two_runs(seed):
    """Two runs at once over five letters. -> how the letters read, and how often the second run heard "already"."""
    rng, world = random.Random(seed), World(5)
    try:
        assert all(world.tap(ident=ident) for ident in world.ids)
        if seed % 2:
            world.tick(1)
        jobs = [world.aside(world.tick, 31), world.aside(lambda: (time.sleep(0.1 + rng.random() * 0.9), world.tick(31)))]
        for job in jobs:
            job.join()
        for minute in (32, 33):
            world.tick(minute)
        assert len(world.mails()) == 5 and all(world.results(ident) == ["sent"] for ident in world.ids), len(world.mails())
        return [world.state(34, ident) for ident in world.ids], world.file("answers").count("NO already")
    finally:
        world.close()


class Case(unittest.TestCase):
    def world(self, *args, **kw):
        world = World(*args, **kw)
        self.addCleanup(world.close)
        return world

    def went(self, world, minute, count=1, state="sent"):
        self.assertEqual((len(world.mails()), world.state(minute)), (count, state), world.log.getvalue())


class OlderChoice(Case):
    def test_a_choice_the_hourly_run_has_not_used_refuses_the_tap_and_then_counts_as_today(self):
        for action, end in CHOICES.items():
            for mode in ("live", "test") if action == "reject" else ("live",):
                with self.subTest(action=action, mode=mode):
                    world = self.world(word=mode)
                    self.assertTrue(world.choose(action, 0))
                    before = world.files()
                    self.assertFalse(world.tap(5, mode))
                    if action == "reject":
                        world.tick(36)
                    self.assertEqual((world.files(), world.file("answers")), (before, []))
                    self.assertEqual(world.hourly(), [action + " " + end])

    def test_a_turn_down_that_the_run_put_off_counts_also_under_a_newer_refused_line(self):
        world = self.world()
        world.choose("reject", 0)
        world.choose("approve", 1)
        with mock.patch.object(aq, "reject", side_effect=aq.ApprovalQueueError("queue_busy")):
            self.assertEqual(world.hourly(), ["reject DEFERRED", "approve SIGNATURE_REFUSED"])
        self.assertTrue(cj.overlay(world.j, world.pin)[world.ident].startswith("not applied"))  # all that was asked before
        self.assertFalse(world.tap(5))
        self.assertEqual(world.hourly(), ["reject APPLIED", "approve ALREADY"])
        self.assertEqual(world.row()["status"], "rejected")

    def test_a_revise_of_a_letter_with_the_mark(self):
        world = self.world()
        world.tap()
        world.tick(1)
        world.cancel(2)
        world.export()
        world.choose("edit", 3)
        self.assertFalse(world.tap(4))
        self.assertEqual([line.partition(" ")[2] for line in world.hourly()], ["LETTER_SENDER_ONLY"] * 2 + ["APPLIED"])
        self.assertEqual((world.row()["status"], world.row()["body"]), ("pending", "Other words, please."))


class LaterLine(Case):
    def test_a_line_of_any_other_kind_ends_the_wait_up_to_the_last_look(self):
        for number, action in enumerate(CHOICES):
            with self.subTest(action=action):
                world = self.world()
                world.tap()
                if number % 2:
                    world.tick(1)
                    world.choose(action, 2)
                    world.tick(31)
                else:  # between READY and the lock
                    world.tick(31, before_line=lambda: world.choose(action, 31))
                self.assertEqual((world.mails(), world.lines(), world.state(32)), ([], [ls.SEND, action], "ready"))

    def test_the_lane_edits_or_turns_down_by_command(self):
        for call, mark in ((aq.edit, False), (aq.reject, False), (aq.edit, True)):
            world = self.world()
            world.tap()
            if mark:
                world.tick(1)
                with self.assertRaisesRegex(aq.ApprovalQueueError, "invalid_transition"):
                    aq.reject(world.project, world.ident, "lane", "stop")
            call(world.project, world.ident, "lane", world.rows[0]["body"])
            world.tick(31)
            self.went(world, 32, 0, "not_sent changed")


class TwoRuns(Case):
    def test_two_runs_at_once_hand_over_each_letter_once_and_the_second_answer_is_not_written(self):
        self.assertEqual(two_runs(1)[0], ["sent"] * 5)

    def test_a_journal_put_back_never_sends_again_and_never_says_not_sent(self):
        for how, mails, rows in (("ok", 1, ["sent"]), ("after_send", 1, ["attempt"]), ("after_attempt_row", 0, ["attempt"]),
                                 ("took_cut", 1, ["unknown"])):
            with self.subTest(how=how):
                world = self.world()
                world.tap()
                kept = Path(world.j, cj.FILE).read_bytes()
                world.tick(31, how)
                Path(world.j, cj.FILE).write_bytes(kept)
                for minute in (33, 34):
                    world.tick(minute)
                self.assertEqual(world.results(), rows)
                self.went(world, 35, mails, "unknown already")

    def test_a_journal_put_back_while_the_first_sender_has_its_go_still_sends_once(self):
        world = self.world()
        world.tap()
        kept = Path(world.j, cj.FILE).read_bytes()
        world.aside(world.tick, 31, "slow_attempt", dies="after_go").join()
        Path(world.j, cj.FILE).write_bytes(kept)
        world.tick(32, "slow_attempt")  # finds no row yet, and has its own GO
        world.settle()
        self.went(world, 33, 1, "unknown already")

    def test_an_old_no_does_not_land_on_a_new_tap(self):
        world = self.world()
        world.tap()
        world.tick(1)
        Path(world.root, "inbox.json").write_text(json.dumps([["clerk@agency.example", later(10).isoformat()]]))
        hold = Path(world.root, "hold")
        hold.touch()
        job = world.aside(world.tick, 31)
        while "NO new_mail" not in world.file("answers"):
            time.sleep(0.01)
        self.assertTrue(world.cancel(31) and world.tap(32, claims=NEW_CLAIMS))
        hold.unlink()
        job.join()
        self.assertEqual(world.state(33), "waiting")
        for minute in (33, 63, 64):
            world.tick(minute)
        self.went(world, 65)


class Switch(Case):
    def test_the_word_of_the_tap_must_be_the_word_of_the_switch_until_the_lock(self):
        for tapped, changed in (("test", "live"), ("live", "test"), ("live", None)):
            with self.subTest(tapped=tapped, changed=changed):
                world = self.world(word=tapped)
                world.tap(mode=tapped)
                world.tick(31, before_line=lambda: world.switch(changed))
                world.tick(32)
                self.assertEqual((world.mails(), world.lines(), world.state(62)), ([], [ls.SEND], "not_sent late"))
                world.switch(tapped)
                world.tick(40)
                self.went(world, 41, 1, {"test": "tested", "live": "sent"}[tapped])

    def test_anything_but_one_of_the_two_words_is_off(self):
        world = self.world()
        for word in (None, "", "on", "LIVE", "live test", "live\ntest", "live" + " " * 12 + "other", "live\n" + "\n" * 11 + "test"):
            world.switch(word)
            self.assertFalse(world.tap() or world.tap(mode="test"), word)
        Path(world.j, "SEND-ON").unlink()
        os.mkfifo(Path(world.j, "SEND-ON"))
        self.assertIsNone(ls.mode(world.j))
        world.tick(31)
        self.assertEqual((world.log.getvalue(), world.file("answers")), ("", []))

    def test_a_test_goes_to_the_test_address_alone_and_leaves_no_trace_in_the_project(self):
        world = self.world(word="test")
        before = Path(world.project, "approvals/queue.jsonl").read_bytes()
        world.tap(mode="test")
        for minute in (1, 31, 32):
            world.tick(minute)
        self.went(world, 33, 1, "tested")
        self.assertEqual((world.results(), world.file("copies")), ([], []))
        self.assertEqual(Path(world.project, "approvals/queue.jsonl").read_bytes(), before)
        self.assertFalse(world.tap(33))  # the switch still says test
        world.switch("live")
        self.assertFalse(world.tap(33, "test"))
        self.assertTrue(world.tap(33))
        for minute in (64, 65):
            world.tick(minute)
        self.assertEqual([to for to, _ in world.mails()], [[TEST], [OFFICE]])
        self.assertNotIn(OFFICE, world.mails()[0][1])
        self.assertEqual(world.state(66), "sent")

    def test_a_test_with_no_known_end_never_reads_unknown(self):
        world = self.world(word="test")
        world.tap(mode="test")
        world.tick(31, "after_send")
        self.went(world, 32, 1, "tested unclear")

    def test_ten_real_letters_in_24_hours(self):
        world = self.world(12, word="test")
        self.assertTrue(all(world.tap(mode="test", ident=ident) for ident in world.ids))
        for ident in world.ids:
            with clock(1):
                ls.cancel(world.j, world.pin, ACTOR, ident, ls.last_line(cj.read(world.j), ident))
        world.switch("live")
        self.assertEqual([world.tap(2, ident=ident) for ident in world.ids], [True] * 10 + [False] * 2)
        world.cancel(3)  # the first one: it does not count any more
        self.assertEqual([world.tap(4, ident=ident) for ident in world.ids[10:]], [True, False])
        self.assertTrue(world.tap(24 * 60 + 5, ident=world.ids[11]))


class Cancel(Case):
    def test_cancel_against_two_timers(self):
        for seed in range(2):
            race(seed)
            race(seed, aimed=True)

    def test_a_dead_process_at_each_step(self):
        for how, dies, mails, state in (
                ("before_ready", None, 1, "sent"), ("at_ready", None, 1, "sent"), ("after_go", None, 0, "unknown"),
                ("after_attempt_row", None, 0, "unknown"), ("after_send", None, 1, "unknown"), ("after_sent_row", None, 1, "unknown"),
                ("ok", "after_line", 0, "unknown"), ("ok", "after_go", 1, "unknown")):
            with self.subTest(how=how, dies=dies):
                world = self.world()
                world.tap()
                world.aside(world.tick, 31, how, dies=dies).join()
                world.settle()
                for minute in (32, 33):
                    world.tick(minute)
                self.went(world, 41, mails, state)

    def test_double_tap_second_tab_old_request_and_too_late(self):
        world = self.world()
        self.assertFalse(world.cancel(0))
        self.assertTrue(world.tap())
        self.assertFalse(world.tap() or world.tap(seen=""))
        self.assertTrue(world.cancel(1))
        self.assertFalse(world.cancel(1) or world.tap(1, seen=""))
        world.tick(31)
        self.went(world, 32, 0, "cancelled")
        self.assertTrue(world.tap(32))
        for minute in (33, 61, 62, 63):
            world.tick(minute)
        self.went(world, 64)
        self.assertFalse(world.cancel(65) or world.tap(65))

    def test_an_old_tab_after_approve_only(self):
        world = self.world()
        world.choose("edit_click_approve", 0)
        world.hourly()
        self.assertFalse(world.tap(5, seen=""))
        self.assertTrue(world.tap(5))
        world.tick(6)
        self.assertEqual(world.state(7), "not_sent changed")  # approved for Drafts, without the mark

    def test_not_a_minute_early_and_not_after_60_minutes(self):
        world = self.world()
        world.tap()
        for minute in (0, 29, 62, 63):
            world.tick(minute)
        self.assertEqual((world.file("answers"), world.state(59), world.state(60)), (["READY"] * 2, "waiting", "not_sent late"))
        self.assertEqual(world.mails(), [])

    def test_the_60_minutes_run_from_the_second_of_the_tap(self):
        world = self.world()
        world.tap()
        tap = {**cj.read(world.j)[0], "at": "2026-12-23T12:00:01Z"}
        for clock, state in (("13:00:00", "waiting"), ("13:00:01", "not_sent"), ("13:00:30", "not_sent")):
            now = ls._at({"at": "2026-12-23T%sZ" % clock})
            self.assertEqual(ls.letters([tap], world.pin.source_project_id, now)[world.ident]["state"], state, clock)
        world.tick(59, before_line=lambda: setattr(ls, "_now", lambda: later(60)))  # over between READY and the lock
        self.assertEqual((world.file("answers"), world.mails(), world.lines()), (["READY"], [], [ls.SEND]))

    def test_a_clock_set_back(self):
        world = self.world()
        world.tap()
        world.tick(31, before_line=lambda: setattr(ls, "_now", lambda: later(-60)))
        self.assertEqual((world.mails(), world.lines()), ([], [ls.SEND]))
        world.tick(31)
        for minute in (-60, 5, 31):  # the wait begins again by the clock, the lines do not
            world.tick(minute)
            self.assertFalse(world.cancel(minute) or world.tap(minute))
        self.went(world, -60)


class Install(Case):
    @staticmethod
    def locks(world):
        spec = importlib.util.spec_from_file_location("release_tool", Path(ls.__file__).parents[2] / "deploy/records-runtime/release.py")
        assert spec is not None and spec.loader is not None
        tool = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(tool)
        tool.quiet, tool.wake, tool.POLL, tool.say = lambda *a, **kw: None, lambda h: None, 0.05, lambda **kw: None
        return tool.quiet_locks(SimpleNamespace(locks={"writer lease": Path(world.lease), "decisions lock": Path(world.j, cj.LOCK)}))

    def test_an_installer_that_is_first_keeps_the_letter_here_for_a_minute(self):
        world = self.world()
        world.tap()
        with self.locks(world):
            world.tick(31)
            self.assertEqual((world.file("answers"), world.lines()), ([], [ls.SEND]))
        world.tick(32)
        self.went(world, 33)

    def test_an_installer_that_comes_after_ready_waits_for_the_letter(self):
        world = self.world()
        world.tap()

        def install():
            with self.locks(world):
                Path(world.root, "installed").write_text(str(len(world.mails())))
        jobs = []
        world.tick(31, before_line=lambda: (jobs.append(world.aside(install)), time.sleep(0.3)))
        jobs[0].join()
        self.went(world, 32)
        self.assertEqual(world.file("installed"), ["1"])

    def test_a_ready_that_waited_too_long_at_the_lock_is_not_used(self):
        world = self.world()
        world.tap()
        with mock.patch.object(ls, "FRESH", 0.2):
            world.tick(31, "orphan", before_line=lambda: time.sleep(0.3))
        self.assertEqual((world.mails(), world.lines()), ([], [ls.SEND]))
        world.tick(32)
        self.went(world, 33)


class Answers(Case):
    def test_a_stray_line_after_go_leaves_no_text_and_is_never_a_no(self):
        for how in ("stray", "stray_no"):
            world = self.world()
            world.tap()
            world.tick(31, how)
            self.went(world, 32, 1, "unknown")

    def test_a_refused_sign_in_ends_the_tap_and_another_tap_goes(self):
        for mode in ("live", "test"):
            world = self.world(word=mode)
            world.tap(mode=mode)
            for minute in (31, 32):
                world.tick(minute, "auth")
            self.assertEqual((world.lines(), world.state(33), len(world.file("mailbox"))), ([ls.SEND, ls.END], "not_sent sign_in", 1))
            world.tap(40, mode)
            world.tick(71)
            self.went(world, 72, 1, {"live": "sent", "test": "tested"}[mode])

    def test_what_the_server_does_and_what_is_written(self):
        for how, mails, state, rows in (("idle", 0, "not_sent refused", []), ("bye", 0, "not_sent refused", []),
                                        ("rcpt", 0, "not_sent refused", ["failed"]), ("no_row", 0, "not_sent record", []),
                                        ("cut", 0, "unknown", ["unknown"]), ("took_cut", 1, "unknown", ["unknown"]),
                                        ("no_copy", 1, "sent nocopy", ["sent"])):
            with self.subTest(how=how):
                world = self.world()
                world.tap()
                for minute in (31, 32):
                    world.tick(minute, how)
                self.went(world, 33, mails, state)
                self.assertEqual(world.results(), rows)

    def test_a_letter_held_by_the_draft_check_waits_byte_for_byte(self):
        world = self.world()
        world.case.own_letter_unfiled()
        world.tap()
        before = world.files()
        for minute in (1, 31, 44):
            world.tick(minute)
            self.assertEqual(world.files(), before)
        self.assertEqual(world.file("answers"), ["LATER"] * 3)
        world.case.filed("park")
        world.tick(45)
        self.went(world, 46)

    def test_an_unusable_journal_or_command_ends_the_run_with_a_word_and_exit_0(self):
        world = self.world()
        world.tap()
        with contextlib.redirect_stdout(io.StringIO()) as out, clock(31):
            self.assertEqual(ls.main(["--decisions-dir", world.j, "--", "/nowhere/docker"]), 0)
            kept = Path(world.j, cj.FILE).read_bytes()
            Path(world.j, cj.FILE).write_bytes(kept + b"{}\n")
            self.assertEqual(ls.main(["--decisions-dir", world.j, "--", "/nowhere/docker"]), 0)
            Path(world.j, cj.FILE).write_bytes(kept)
        self.assertEqual(out.getvalue(), "letter-send: FileNotFoundError\nletter-send: JournalError\n")


class Around(Case):
    def test_the_hourly_run_and_drafts_leave_a_letter_of_the_button_alone(self):
        world = self.world()
        world.tap()
        world.tick(31, "after_attempt_row")
        self.assertEqual(world.hourly(), [action + " LETTER_SENDER_ONLY" for action in (ls.SEND, ls.SENDING, ls.END)])
        self.assertEqual(cj.overlay(world.j, world.pin), {})
        self.assertFalse(Path(world.project, "approvals/decisions-applied.jsonl").exists())
        config = {"from_addr": "me@example.invalid", "folder": "Drafts"}
        self.assertEqual(md.place(world.project, config, factory=None)["placed"], 0)
        self.went(world, 40, 0, "unknown")


if __name__ == "__main__":
    unittest.main()
