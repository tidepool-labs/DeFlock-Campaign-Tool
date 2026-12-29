import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import textwrap
import tracemalloc
import unittest
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from campaign_tool import social_instagram


class InstagramDraftTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        now = datetime.now(timezone(timedelta(hours=-8))).replace(microsecond=0)
        source = {"source": "Cedar Agency", "source_date": (now.date() - timedelta(days=1)).isoformat()}
        self.manifest = {"brand": "Cedar Campaign", "site": "cedar.example/proof", "drafts": [
            {"id": "traffic", "kind": "stat", "public_reviewed": True, "value": "42%", "label": "Cedar County",
             "lead": "The policy says police must record **why** they search.",
             "context": "Share of searches logged with reason 'traffic' in the sample audit period.",
             **source, "url": "https://cedar.example/proof#traffic"},
            {"id": "images", "kind": "stat", "public_reviewed": True, "value": "2 million", "label": "Cedar County",
             "lead": "The policy limits how long images are kept.",
             "context": "Images stored by the agency at the time of the audit.", **source, "url": "https://audit.example/images"},
            {"id": "roundup", "kind": "news", "public_reviewed": True, "items": [
                {"summary": "Cedar City requested a review of its ALPR policy & contract.", **source, "url": "https://news.example/cedar"},
                {"summary": "Oak County received an audit of its camera program.", **source, "url": "https://news.example/oak"}]},
            {"id": "council", "kind": "council", "public_reviewed": True, "meeting": "Cedar City Council",
             "status": "scheduled", "item": "Item 4: Report on ALPR retention", "starts_at": (now + timedelta(days=2)).isoformat(),
             "how_to_comment": "Use the comment form linked from the agenda.", "comment_deadline": (now + timedelta(days=1)).isoformat(),
             **source, "url": "https://council.example/agenda?DocumentId=4#item4"},
        ]}

    def run_cli(self, batch="test-batch"):
        input_path = self.root / "drafts.json"
        input_path.write_text(json.dumps(self.manifest), encoding="utf-8")
        return subprocess.run([sys.executable, "-B", "-m", "campaign_tool", "social-instagram", "--directory", str(self.root),
                               "--input", str(input_path), "--batch", batch], capture_output=True, text=True, timeout=20)

    def test_review_pack_images_captions_and_preview(self):
        run = self.run_cli()
        self.assertEqual(run.returncode, 0, run.stderr)
        output = self.root / "kit/instagram/test-batch"
        preview = (output / "index.html").read_text(encoding="utf-8")
        self.assertIn("not posted", run.stdout)
        self.assertEqual(len(list(output.iterdir())), 16)
        # A Story has no caption, so a number Story is drawn only when the card's address is the cited page.
        self.assertFalse((output / "images-story.svg").exists())
        self.assertNotIn("images-story.svg", preview)
        self.assertEqual(preview.count("No Story image"), 1)
        for row in self.manifest["drafts"]:
            formats = (("feed", "1350"),) if row["id"] == "images" else (("feed", "1350"), ("story", "1920"))
            for name, size in formats:
                filename = f"{row['id']}-{name}.svg"
                image = ET.parse(output / filename).getroot()
                self.assertEqual((image.get("width"), image.get("height")), ("1080", size))
                self.assertIn("cedar.example/proof", " ".join(image.itertext()))
                self.assertIn(filename, preview)
            caption = (output / f"{row['id']}.txt").read_text(encoding="utf-8")
            for source in row.get("items", [row]):
                self.assertIn(source["url"], caption)
                self.assertIn(source["source_date"], caption)
        self.assertIn("policy &amp; contract", preview)
        for part in ("Cedar City Council", "Item 4", "How to comment:", "Deadline:"):
            self.assertIn(part, preview)
        self.assertFalse((self.root / "public").exists())

    def test_input_file_and_times_are_read_strictly(self):
        good = self.root / "good.json"
        data = json.dumps(self.manifest).encode()
        good.write_bytes(data.ljust(social_instagram.MAX_JSON_BYTES))  # exactly the limit
        link, twice, big, pipe = (self.root / f"{name}.json" for name in ("link", "twice", "big", "pipe"))
        link.symlink_to(good)
        twice.write_bytes(b'{"brand": "Hidden", ' + data[1:])
        big.write_bytes(data.ljust(social_instagram.MAX_JSON_BYTES + 1))
        os.mkfifo(pipe)
        idle = subprocess.run([sys.executable, "-B", "-m", "campaign_tool", "social-instagram", "--directory", str(self.root),
                               "--input", str(pipe), "--batch", "strict"], capture_output=True, text=True, timeout=20)
        self.assertIn("bounded, unambiguous JSON file", idle.stderr)  # a pipe nobody writes to is refused, not waited for
        writer = os.open(pipe, os.O_RDWR)
        self.addCleanup(os.close, writer)
        os.write(writer, data)  # and one that holds a good document is no regular file
        for path in (link, twice, big, pipe, self.root):
            with self.subTest(path=path.name), self.assertRaisesRegex(ValueError, "bounded, unambiguous JSON file"):
                social_instagram.build_instagram(self.root, path, "strict")
        for batch in ("strict", "second"):  # the folder kit/instagram of an earlier batch is used again
            self.assertEqual(social_instagram.build_instagram(self.root, good, batch), 4)
        for value in ("2027-01-05T18:00:00", "2027-01-05 18:00:00Z", "2027-01-05T18:00Z", "2027-01-05T18:00:00+15:00",
                      "2027-01-05T18:00:00+14:30", "2027-01-05T18:00:00+05:60", "2027-01-05T18:00:00+0530",
                      "2027-01-05T18:00:00Z.", "2027-02-30T18:00:00Z", "0001-01-01T00:00:00+14:00", "9999-12-31T23:59:59-14:00", None):
            with self.subTest(value=value):
                self.assertIsNone(social_instagram.parse_moment(value))
        for value in ("2027-01-05T18:00:00+14:00", "2027-01-05T18:00:00+05:30", "2027-01-05T18:00:00-08:00"):
            self.assertEqual(social_instagram.parse_moment(value), datetime.fromisoformat(value))

    def test_a_huge_input_is_refused_without_loading_it(self):
        huge = self.root / "huge.json"
        with huge.open("wb") as stream:
            stream.truncate(16 * social_instagram.MAX_JSON_BYTES)  # takes no room on the disk
        tracemalloc.start()
        self.addCleanup(tracemalloc.stop)
        with self.assertRaisesRegex(ValueError, "bounded, unambiguous JSON file"):
            social_instagram.build_instagram(self.root, huge, "strict")
        self.assertLess(tracemalloc.get_traced_memory()[1], 4 * social_instagram.MAX_JSON_BYTES)

    def test_moved_helpers_keep_their_refusals(self):
        self.assertEqual(social_instagram._copy({"k": "Cedar"}, "k", "x", 5), "Cedar")
        for bad in ("", " Ceda", "Ceda ", "C\ndar", "a<b", "a>b", "a\u200bb", "Cedar!", None):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                social_instagram._copy({"k": bad}, "k", "x", 5)
        outside = self.root / "outside"
        outside.mkdir()
        (self.root / "link").symlink_to(outside)
        (self.root / "file").write_text("x", encoding="utf-8")
        for name in ("link", "file"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                social_instagram._kit_folder(self.root / name)
        target = self.root / "outside" / "card.txt"
        target.write_text("old", encoding="utf-8")
        with mock.patch.object(social_instagram.os, "replace", side_effect=OSError), self.assertRaises(OSError):
            social_instagram._write_text(target, "new")
        self.assertEqual(([p.name for p in outside.iterdir()], target.read_text(encoding="utf-8")), (["card.txt"], "old"))

    def test_a_headline_number_keeps_its_time_unit(self):
        stat, now = self.manifest["drafts"][0], datetime.now(timezone.utc)
        for value in ("5 years", "30 days", "1 year", "18 months", "2 million", "99.9%", "472", "82 of 94", "1 in 3",
                      "44 of them"):
            stat["value"] = value
            draft = social_instagram._draft(stat, 0, now, now.date())
            self.assertIn(f"\n{value} {stat['context']}\n", draft[-1])
            for height in social_instagram.FORMATS.values():
                self.assertIn(f">{value}</h1>", social_instagram._svg("Cedar Campaign", "cedar.example", draft, height))
        for value in ("5 officers", "5 years illegally", "5years", "years"):
            stat["value"] = value
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "one aggregate number"):
                social_instagram._draft(stat, 0, now, now.date())

    def test_a_number_card_has_the_one_look_and_credit_stays_in_the_caption(self):
        stat, now = self.manifest["drafts"][0], datetime.now(timezone.utc)
        stat.update(note="These are statewide numbers.", credit="Logs by Cedar Watch, CC BY-SA 4.0.")
        draft = social_instagram._draft(stat, 0, now, now.date())
        card = social_instagram._svg("Cedar Campaign", "cedar.example/proof", draft, 1350)
        words = " ".join(ET.fromstring(card).itertext())
        self.assertIn("<b>why</b>", card)
        self.assertIsNotNone(ET.fromstring(card).find(".//{http://www.w3.org/1999/xhtml}footer/{http://www.w3.org/2000/svg}svg"))
        self.assertNotIn("**", card + draft[-1])
        for absent in ("Cedar Agency", "CC BY-SA", "statewide"):  # no source line on the picture
            self.assertNotIn(absent, words)
        for present in ("These are statewide numbers.", "Source: Cedar Agency", "CC BY-SA 4.0", stat["url"]):
            self.assertIn(present, draft[-1])
        self.assertNotIn("**", social_instagram._alt(draft))
        for part, drawn in (("", True), ("#traffic-2", True), ("?documentid=123", False), ("?itemid=7", False),
                            ("#/documents/123", False), ("/more", False)):  # a Story only for the printed page
            with self.subTest(part=part):
                formats = social_instagram._formats({**stat, "url": "https://cedar.example/proof" + part},
                                                    "cedar.example/proof")
                self.assertEqual("story" in formats, drawn)
        for key, bad, message in (("lead", "Personal plate 7AB**C123**.", "privacy lint"), ("lead", "Half **bold", "bold words"),
                                  ("context", "Morro **Bay** Flock searches.", "Motorola/Vigilant")):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, message):
                social_instagram._draft({**stat, key: bad}, 0, now, now.date())
        self.manifest["site"] = "cedar.example/?x=1"
        with self.assertRaisesRegex(ValueError, "web address"):
            self.build("next")

    def test_the_whole_printed_caption_passes_the_wording_checks(self):
        stat, now = self.manifest["drafts"][0], datetime.now(timezone.utc)
        for key in ("note", "credit"):
            for bad, message in (("Morro Bay Flock camera searches.", "Motorola/Vigilant"),
                                 ("The city violated state law.", "neutral wording")):
                with self.subTest(key=key, bad=bad), self.assertRaisesRegex(ValueError, message):
                    social_instagram._draft({**stat, key: bad}, 0, now, now.date())
        with self.assertRaisesRegex(ValueError, "Motorola/Vigilant"):  # the card names one half, the caption the other
            social_instagram._draft({**stat, "label": "Morro Bay", "note": "Flock logs."}, 0, now, now.date())
        with self.assertRaisesRegex(ValueError, "Motorola/Vigilant"):
            social_instagram._draft(stat, 0, now, now.date(), "#MorroBay #FlockSafety")

    def longest_drafts(self, word):
        """Every drawn field at its accepted length, filled with ``word``."""
        def fill(length):
            return (word * length)[:length].strip()

        stat, _, roundup, council = json.loads(json.dumps(self.manifest["drafts"]))
        stat.update(label=fill(30), lead=fill(80), context=fill(90), value="1,000,000 of 2000000")
        roundup["items"] = [{**roundup["items"][0], "summary": fill(126), "source": fill(56), "url": f"https://news.example/{n}"}
                            for n in range(3)]
        council.update(meeting=fill(60), item=fill(112), how_to_comment=fill(125), source=fill(56))
        now = datetime.now(timezone.utc)
        return [social_instagram._draft(row, 0, now, now.date()) for row in (stat, roundup, council)]

    def test_text_that_cannot_fit_is_refused_in_both_formats(self):
        for draft in self.longest_drafts("WWWWWWWWW "):
            for height in social_instagram.FORMATS.values():
                if height == 1350:
                    with self.subTest(card=draft[1]), self.assertRaisesRegex(ValueError, "too much text"):
                        social_instagram._svg("Cedar Campaign", "cedar.example", draft, height)
        number = self.longest_drafts("a ")[0]
        for site in ("cedar.example", "cedar.example/" + "p" * 16):  # brand beside the address, and above it
            with self.subTest(site=site), self.assertRaisesRegex(ValueError, "cannot draw"):
                social_instagram._svg("Cedar \u4e00", site, number, 1920)
        stat = self.manifest["drafts"][0]
        stat["context"] = "Cedar \u4e00"
        with self.assertRaisesRegex(ValueError, "cannot draw"):
            self.build("next")
        self.assertFalse((self.root / "kit").exists())

    @unittest.skipUnless(any(map(shutil.which, social_instagram.BROWSERS)), "needs a browser to lay the cards out")
    def test_accepted_text_stays_on_the_card_in_a_real_browser(self):
        cards = []
        for word in ("search ", "x", "W", "m. ", "Records ! "):
            for draft in self.longest_drafts(word):
                for height in social_instagram.FORMATS.values():
                    for brand, site in (("Cedar Campaign", "cedar.example/proof"), ("W" * 20, "m" * 26 + ".org")):
                        try:
                            cards.append(social_instagram._svg(brand, site, draft, height))
                        except ValueError as error:
                            self.assertIn("too much text", str(error))
        self.assertTrue(any("search search" in card for card in cards))  # ordinary text at the limits is drawn
        script = """<script>document.fonts.load("500 40px 'Campaign Plex'").then(()=>
            document.fonts.load("700 40px 'Campaign Plex'")).then(()=>{const bad=[];
            document.querySelectorAll('div.card').forEach((card,i)=>{const box=card.getBoundingClientRect();
            const foot=card.querySelector('footer').getBoundingClientRect();
            card.querySelectorAll('h2,h1,p,small,footer,footer span').forEach(el=>{const r=el.getBoundingClientRect();
            if(el.scrollWidth>el.clientWidth+1&&el.clientWidth||r.right>box.right-83||
               !el.closest('footer')&&r.bottom>foot.top)bad.push(i+' '+el.tagName)})});
            document.title='checked '+document.querySelectorAll('div.card').length+' bad: '+bad.join()})</script>"""
        page = self.root / "cards.html"
        page.write_text('<!doctype html><meta charset="utf-8"><body>' + "".join(cards) + script, encoding="utf-8")
        browser = next(filter(None, map(shutil.which, social_instagram.BROWSERS)))
        out = subprocess.run([browser, "--headless=new", "--disable-gpu", "--no-first-run",
                              f"--user-data-dir={self.root}/profile", "--virtual-time-budget=10000", "--dump-dom",
                              page.as_uri()], capture_output=True, text=True, timeout=60, check=True).stdout
        self.assertIn(f"<title>checked {len(cards)} bad: </title>", out)

    def test_council_times_read_as_pacific_time_in_either_season(self):
        council = self.manifest["drafts"][-1]
        now = datetime(2027, 1, 4, tzinfo=timezone.utc)
        for starts, deadline, shown in (
                # 01:30 UTC is still the evening before in California, and the same evening may be typed either way.
                ("2027-01-13T01:30:00Z", "2027-01-12T12:00:00-08:00", ("Tue, Jan 12, 2027, 5:30 PM PST", "Tue, Jan 12, 2027, 12:00 PM PST")),
                ("2027-07-13T17:30:00-07:00", "2027-07-13T00:05:00-07:00", ("Tue, Jul 13, 2027, 5:30 PM PDT", "Tue, Jul 13, 2027, 12:05 AM PDT"))):
            council.update(starts_at=starts, comment_deadline=deadline)
            caption = social_instagram._draft(council, 0, now, now.date())[-1]
            self.assertIn(f"Meeting: {shown[0]}\n", caption)
            self.assertIn(f"Deadline: {shown[1]}\n", caption)
            self.assertNotIn("UTC", caption)

    def test_escribe_agenda_links_are_accepted_and_signed_ones_are_not(self):
        page = "https://pub-cedar.escribemeetings.com/Meeting.aspx?Id=45d77448-5972-4db5-873c-f8e45cddf464"
        row, today = {"source": "Cedar City agenda", "source_date": "2026-12-01"}, date(2026, 12, 21)
        base = page.split("?")[0]
        for url in (page, page + "&Agenda=Agenda&lang=English", page + "&Agenda=PostMinutes&lang=English",
                    base + "?DocumentId=123", base + "?ItemId=123"):
            self.assertEqual(social_instagram._source({**row, "url": url}, "drafts[0]", today)[1], url)
        for url in (page + "&token=abc", page + "&Agenda=Agenda&sig=abc", page.replace("Id=", "token="),
                    page.replace("pub-cedar.escribemeetings.com", "files.example"),
                    page.replace("escribemeetings.com", "escribemeetings.com.example")):
            with self.assertRaisesRegex(ValueError, "stable public HTTPS link"):
                social_instagram._source({**row, "url": url}, "drafts[0]", today)

    def test_missing_deadline_leaves_edited_and_new_batches_untouched(self):
        self.assertEqual(self.run_cli().returncode, 0)
        parent = self.root / "kit/instagram"
        caption = parent / "test-batch/council.txt"
        caption.write_text("Editor's revision\n", encoding="utf-8")
        self.assertNotEqual(self.run_cli().returncode, 0)
        del self.manifest["drafts"][-1]["comment_deadline"]
        run = self.run_cli("next-batch")
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("comment_deadline", run.stderr)
        self.assertFalse((parent / "next-batch").exists())
        self.assertEqual(caption.read_text(encoding="utf-8"), "Editor's revision\n")

    def test_unreviewed_and_unsafe_content_never_creates_a_batch(self):
        for i, key, bad, message in (
            (0, "public_reviewed", 1, "public_reviewed"),
            (0, "source_date", "", "source_date"),
            (0, "context", "Personal plate 7ABC123.", "privacy lint"),
            (0, "context", "Morro Bay Flock camera searches.", "Motorola/Vigilant"),
            (0, "url", "https://audit.example/file?download=signed", "stable public HTTPS"),
            (-1, "status", "cancelled", "scheduled"),
            (-1, "comment_deadline", "2001-01-01T17:00:00-08:00", "future time"),
        ):
            with self.subTest(key=key, bad=bad):
                row = self.manifest["drafts"][i]
                old, row[key] = row[key], bad
                run = self.run_cli()
                self.assertNotEqual(run.returncode, 0)
                self.assertIn(message, run.stderr)
                if key in ("context", "url"):
                    self.assertNotIn(str(bad), run.stderr)
                self.assertFalse((self.root / "kit").exists())
                row[key] = old

    def fake_browser(self, body):
        path = self.root / "browser"
        path.write_text(f"#!{sys.executable}\n" + textwrap.dedent(body), encoding="utf-8")
        path.chmod(0o700)
        return mock.patch.object(social_instagram, "BROWSERS", (str(path),))

    def build(self, batch, **options):
        source = self.root / "drafts.json"
        source.write_text(json.dumps(self.manifest), encoding="utf-8")
        return social_instagram.build_instagram(self.root, source, batch, **options)

    #: Writes a PNG header of the requested size followed by the card it was given, so a test can read what was drawn.
    DRAW = """
        import struct, sys
        from pathlib import Path
        from urllib.parse import unquote, urlsplit
        flags = dict(arg.split("=", 1) for arg in sys.argv[1:-1] if "=" in arg)
        width, height = map(int, flags["--window-size"].split(","))
        card = Path(unquote(urlsplit(sys.argv[-1]).path)).read_bytes()
        Path(flags["--screenshot"]).write_bytes(b"\\x89PNG\\r\\n\\x1a\\n\\0\\0\\0\\rIHDR" + struct.pack(">II", width, height) + card)
        """

    def test_png_package_is_sized_and_has_alt_text_and_hashtags(self):
        self.manifest["hashtags"] = ["#ALPR", "#CedarCity"]
        with self.fake_browser(self.DRAW):
            self.assertEqual(self.build("ready", png=True), 4)
        output = self.root / "kit/instagram/ready"
        self.assertEqual(len(list(output.iterdir())), 23)
        self.assertFalse((output / "images-story.png").exists())
        for row in self.manifest["drafts"]:
            formats = (("feed", 1350),) if row["id"] == "images" else (("feed", 1350), ("story", 1920))
            for name, size in formats:
                data = (output / f"{row['id']}-{name}.png").read_bytes()
                self.assertEqual(struct.unpack(">II", data[16:24]), (1080, size))
                self.assertIn((output / f"{row['id']}-{name}.svg").read_bytes(), data)  # one look: the same card is drawn
            self.assertTrue((output / f"{row['id']}.txt").read_text(encoding="utf-8").endswith("\n\n#ALPR #CedarCity\n"))
        self.assertIn("\n42% Share of searches", (output / "traffic-alt.txt").read_text(encoding="utf-8"))
        self.assertIn("traffic-feed.png", (output / "index.html").read_text(encoding="utf-8"))

    def test_png_failure_leaves_no_batch_and_keeps_the_earlier_one(self):
        self.build("earlier")
        kept = {path.name: path.read_bytes() for path in (self.root / "kit/instagram/earlier").iterdir()}
        wrong_size = self.DRAW.replace("width, height)", "width, height - 1)")
        self.assertNotEqual(wrong_size, self.DRAW)
        for body, message in (("raise SystemExit(1)", "did not draw"), ("", "did not draw"), (wrong_size, "expected a 1080x1350")):
            with self.subTest(message=message, body=body[:20]), self.fake_browser(body):
                with self.assertRaisesRegex(ValueError, message):
                    self.build("next", png=True)
        with mock.patch.object(social_instagram, "BROWSERS", (str(self.root / "absent"),)):
            with self.assertRaisesRegex(ValueError, "needs an installed browser"):
                self.build("next", png=True)
        self.assertEqual([path.name for path in (self.root / "kit/instagram").iterdir()], ["earlier"])
        self.assertEqual({path.name: path.read_bytes() for path in (self.root / "kit/instagram/earlier").iterdir()}, kept)

    def test_bad_hashtags_and_colliding_file_names_are_refused(self):
        for tags in ("#ALPR", ["ALPR"], ["#two words"], ["#ALPR"] * 11, ["#ok", 5]):
            with self.subTest(tags=tags), self.assertRaisesRegex(ValueError, "hashtags"):
                self.manifest["hashtags"] = tags
                self.build("next")
        del self.manifest["hashtags"]
        self.manifest["drafts"][1]["id"] = "traffic-alt"
        with self.assertRaisesRegex(ValueError, "share a file name"):
            self.build("next")
        self.assertFalse((self.root / "kit").exists())
