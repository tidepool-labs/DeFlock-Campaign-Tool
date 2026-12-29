"""Render a private Instagram review batch from organizer-reviewed, public inputs."""
import base64
import json
import os
import re
import shutil
import stat
import struct
import subprocess
import tempfile
from datetime import date, datetime, timezone
from html import escape
from pathlib import Path
from urllib.parse import unquote, urlsplit
from zoneinfo import ZoneInfo

from .content import MAX_JSON_BYTES, SLUG, _https
from .legal_claims import legal_claims
from .privacy_patterns import refusal


def _kit_folder(path):
    if os.path.islink(path):
        raise ValueError(f"{path.name}/ must not be a symlink")
    if path.exists() and not path.is_dir():
        raise ValueError(f"{path.name}/ is not a folder")
    path.mkdir(mode=0o700, exist_ok=True)


def _write_text(path, text):
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix="." + path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(temp, path)
    except BaseException:
        os.unlink(temp)
        raise


MAX_OFFSET_HOURS = 14
TIMESTAMP = re.compile(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(Z|[+-]\d{2}:\d{2})", re.ASCII)


def parse_moment(value):
    """The aware ``datetime`` of a strict ``YYYY-MM-DDTHH:MM:SS(Z|±HH:MM)`` string, or None when it is anything else."""
    match = TIMESTAMP.fullmatch(value) if isinstance(value, str) else None
    if not match:
        return None
    zone = match.group(2)
    if zone != "Z":
        hours, minutes = int(zone[1:3]), int(zone[4:6])
        if minutes > 59 or hours > MAX_OFFSET_HOURS or (hours == MAX_OFFSET_HOURS and minutes):
            return None
    try:
        moment = datetime.fromisoformat(match.group(1) + ("+00:00" if zone == "Z" else zone))
        moment.astimezone(timezone.utc)  # refuse instants outside the UTC range: _moment converts to Pacific time
    except (ValueError, OverflowError):
        return None
    return moment


def _no_repeated_keys(pairs):
    found = dict(pairs)
    if len(found) != len(pairs):
        raise ValueError("repeated key")
    return found


def _read_bounded_json(path):
    """The JSON of one regular file of at most ``MAX_JSON_BYTES``; build_instagram words every refusal the same way."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("not a regular file")
        with open(fd, "rb", closefd=False) as stream:
            data = stream.read(MAX_JSON_BYTES + 1)
    finally:
        os.close(fd)
    if len(data) > MAX_JSON_BYTES:
        raise ValueError("file too large")
    return json.loads(data.decode("utf-8"), object_pairs_hook=_no_repeated_keys)


SOURCE = ("source", "source_date", "url")
FORMATS = {"feed": 1350, "story": 1920}
ASSETS = Path(__file__).with_name("assets")
# The one look, from the campaign website's style sheet: ink, cream, orange for the big number only, mint for line and address.
LOGO = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><rect width="64" height="64" rx="8" fill="#081313"/>'
        '<path d="M5 36c9-12 18-18 27-18s18 6 27 18c-9 12-18 18-27 18S14 48 5 36Z" fill="none" stroke="#f2eee4" '
        'stroke-width="4"/><circle cx="32" cy="36" r="8" fill="#ff5a36"/>'
        '<path d="M10 56 54 8" stroke="#ff5a36" stroke-width="6"/></svg>')
STYLE = (
    "div.card{margin:0;box-sizing:border-box;width:1080px;background:#092b2d;color:#fff8ec;position:relative;"
    "font-family:'Campaign Plex',sans-serif;font-weight:500;overflow:hidden;overflow-wrap:anywhere}"
    "h2{display:inline-block;margin:0 0 36px;padding:10px 22px;border-radius:9px;background:#fff8ec;color:#092b2d;"
    "font-size:44px;line-height:1.3;font-weight:700;letter-spacing:-.02em}"
    "p{margin:0;font-size:62px;line-height:1.2;letter-spacing:-.025em;text-wrap:balance}b{font-weight:700}"
    "h1{margin:96px 0 38px;line-height:1;letter-spacing:-.05em;color:#ff5a36;font-weight:700;white-space:nowrap}"
    "p.head{font-weight:700;margin-bottom:40px}p.item{font-size:38px;margin-top:28px}"
    "small{display:block;margin-top:8px;font-size:30px;color:#9edfd3}"
    "footer{position:absolute;left:84px;right:84px;border-top:3px solid #9edfd3;padding-top:30px;display:flex;"
    "align-items:center;flex-wrap:wrap;gap:20px;font-size:38px;line-height:1.2;font-weight:700;letter-spacing:-.03em}"
    "footer svg{width:64px;height:64px}footer span{min-width:0;margin-left:auto;font-weight:500;color:#9edfd3}")
SITE = re.compile(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+(?:/[a-z0-9-]+)*", re.ASCII)
BOLD = re.compile(r"\*\*([^*]+)\*\*")
# Advance widths in em of the card font (the wider of its two weights, rounded up). Other characters are refused.
ADVANCE = {char: width for width, chars in (
    (.3, " 'ij\u00ec\u00ed\u00ee\u00ef\u2018\u2019"),
    (.4, "!(),.:;[]flt{}\u00a1\u00b2\u00b3\u00b7\u00b9"),
    (.5, '"-/?I\\r|\u00a6\u00aa\u00ae\u00b0\u00ba\u00bf\u00cc\u00cd\u00ce\u00cf\u2022'),
    (.58, "JL_acegkosvxyz\u00a2\u00a7\u00ab\u00bb\u00e0\u00e1\u00e2\u00e3\u00e4\u00e5\u00e7\u00e8\u00e9\u00ea\u00eb"
          "\u00f2\u00f3\u00f4\u00f5\u00f6\u00f8\u00fd\u00ff\u201c\u201d"),
    (.65, "0123456789$*+<=>EFSTVYZ^`bdhnpqu~\u00a3\u00a4\u00a5\u00a8\u00ac\u00af\u00b1\u00b4\u00b5\u00b8\u00c8\u00c9"
          "\u00ca\u00cb\u00d7\u00dd\u00f0\u00f1\u00f7\u00f9\u00fa\u00fb\u00fc\u00fe\u2013"),
    (.72, "#ABCDGKOPQRUX\u00b6\u00c0\u00c1\u00c2\u00c3\u00c4\u00c5\u00c7\u00d0\u00d2\u00d3\u00d4\u00d5\u00d6\u00d8"
          "\u00d9\u00da\u00db\u00dc\u00de\u00df"),
    (.8, "&HN\u00a9\u00d1\u2014"),
    (.9, "Mmw\u00bc\u00bd\u00be\u00e6\u2026"),
    (1, "%@W\u00c6")) for char in chars}
# The browser does not start a line with these, so they stay with the word before.
BREAK = re.compile(r" (?![!%),./:;?\]}\u00bb\u2019\u201d\u2026])")
# One aggregate: a number with an optional unit, or "N of M" / "N in M" / "N of them".
AGGREGATE = re.compile(r"[0-9][0-9,.]*(?:%| million| billion| (?:day|month|year)s?| (?:of|in) (?:[0-9][0-9,]*|them))?")
BROWSERS = ("google-chrome", "chromium", "chromium-browser")
PACIFIC = ZoneInfo("America/Los_Angeles")
# Civic agenda pages use a public document locator, not an expiring signed query.
AGENDA_QUERY = re.compile(r"(?:documentid|itemid)=[0-9]{1,9}", re.I)
ESCRIBE_QUERY = re.compile(r"Id=[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}(?:&Agenda=[A-Za-z]{1,20})?(?:&lang=English)?", re.I)


def _fields(row, names, label):
    if not isinstance(row, dict) or set(row) != set(names):
        raise ValueError(f"{label}: expected exactly {', '.join(names)}")


def _plain(text):
    return BOLD.sub(r"\1", text)


def _copy(row, key, label, limit, *, bold=False):
    value = row[key]
    if bold and isinstance(value, str):  # **word** prints in bold; every check below reads the words as printed
        value = _plain(value)
    if (not isinstance(value, str) or not 1 <= len(value) <= limit or value != value.strip()
            or "<" in value or ">" in value or not value.isprintable()):
        raise ValueError(f"{label}.{key}: expected a nonempty single line of text (max {limit})")
    if problem := refusal(f"{label}.{key}", value):
        raise ValueError(problem)
    if bold and "*" in value:
        raise ValueError(f"{label}.{key}: mark bold words as **words**")
    return row[key]


def _source(row, label, today):
    name = _copy(row, "source", label, 56)
    stamp = row["source_date"]
    try:
        day = date.fromisoformat(stamp)
        if day.isoformat() != stamp or day > today:
            raise ValueError
    except (TypeError, ValueError):
        raise ValueError(f"{label}.source_date: expected a non-future YYYY-MM-DD") from None
    url = row["url"]
    if not isinstance(url, str) or len(url) > 400:
        raise ValueError(f"{label}.url: expected a public HTTPS link")
    _https(url, f"{label}.url")
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    locator = AGENDA_QUERY.fullmatch(parsed.query) or (
        host.endswith(".escribemeetings.com") and ESCRIBE_QUERY.fullmatch(parsed.query))
    if ((parsed.query and not locator)
            or parsed.netloc.lower() != host or host.endswith((".local", ".internal", ".localhost"))
            or host.rsplit(".", 1)[-1].isdigit()):
        raise ValueError(f"{label}.url: use a stable public HTTPS link, not a signed or private URL")
    if problem := refusal(f"{label}.url", unquote(parsed.path + " " + parsed.fragment)):
        raise ValueError(problem)
    return f"{name} · {stamp}", url


def _moment(row, key, label, now):
    when = parse_moment(row[key])
    if when is None or when <= now:
        raise ValueError(f"{label}.{key}: expected a future time with an explicit UTC offset")
    local = when.astimezone(PACIFIC)
    return f"{local:%a, %b} {local.day}, {local.year}, {local.hour % 12 or 12}:{local:%M %p %Z}"


def _draft(row, index, now, today, tags=""):
    label = f"drafts[{index}]"
    kind = row.get("kind") if isinstance(row, dict) else None
    base = ("id", "kind", "public_reviewed")
    if kind == "stat":
        optional = tuple(key for key in ("note", "credit") if key in row)  # caption only
        _fields(row, (*base, "label", "lead", "value", "context", *optional, *SOURCE), label)
        value = _copy(row, "value", label, 20)
        if not AGGREGATE.fullmatch(value):
            raise ValueError(f"{label}.value: expected one aggregate number")
        category = _copy(row, "label", label, 30)
        lead = _copy(row, "lead", label, 80, bold=True)
        context = _copy(row, "context", label, 90, bold=True)
        extra = {key: _copy(row, key, label, 200) for key in optional}
        source, url = _source(row, label, today)
        headline = value
        blocks = [(lead, ""), (context, "")]  # the card carries no source line; the caption and the site do
        captions = ['\n'.join(filter(None, [_plain(lead), f"{value} {_plain(context)}", extra.get("note"),
                                             f"Source: {source}", url, extra.get("credit")]))]
    elif kind == "news":
        _fields(row, (*base, "items"), label)
        if not isinstance(row["items"], list) or not 1 <= len(row["items"]) <= 3:
            raise ValueError(f"{label}.items: expected 1–3 news items")
        category, headline = "In the news", "ALPR news roundup"
        blocks, captions, links = [], [], set()
        for n, item in enumerate(row["items"]):
            item_label = f"{label}.items[{n}]"
            _fields(item, ("summary", *SOURCE), item_label)
            summary = _copy(item, "summary", item_label, 126)
            source, url = _source(item, item_label, today)
            if url in links:
                raise ValueError(f"{item_label}.url: duplicate news link")
            links.add(url)
            blocks.append((summary, source))
            captions.append(f"{summary}\nSource: {source}\n{url}")
    elif kind == "council":
        _fields(row, (*base, "meeting", "status", "item", "starts_at", "how_to_comment", "comment_deadline", *SOURCE), label)
        if row["status"] != "scheduled":
            raise ValueError(f"{label}.status: agenda must be scheduled")
        headline = _copy(row, "meeting", label, 60)
        item = _copy(row, "item", label, 112)
        how = _copy(row, "how_to_comment", label, 125)
        when = _moment(row, "starts_at", label, now)
        deadline = _moment(row, "comment_deadline", label, now)
        source, url = _source(row, label, today)
        category = "Council watch"
        blocks = [(f"{when} · {item}", source), (f"How to comment: {how}", f"Deadline: {deadline}")]
        captions = [f"{headline}\nMeeting: {when}\nAgenda item: {item}\nHow to comment: {how}\n"
                    f"Deadline: {deadline}\nOfficial agenda: {source}\n{url}"]
    else:
        raise ValueError(f"{label}.kind: expected stat, news or council")
    if row["public_reviewed"] is not True:
        raise ValueError(f"{label}: public_reviewed must be true")
    ident = row["id"]
    if not isinstance(ident, str) or not SLUG.fullmatch(ident) or refusal(label, ident.upper()):
        raise ValueError(f"{label}.id: expected a non-personal lowercase slug")
    caption = "\n\n".join(captions) + "\n" + (f"\n{tags}\n" if tags else "")
    visible = _plain(" ".join([category, headline, *(part for block in blocks for part in block)]))
    printed = re.sub(r"https://\S+", " ", caption)  # the words of the caption, not its links
    both = f"{visible}\n{printed}"
    if re.search(r"\bmorro\s*bay", both, re.I) and re.search(r"\bflock(?:\s*safety)?\b", both, re.I):
        raise ValueError(f"{label}: check Morro Bay vendor wording (Motorola/Vigilant)")
    if legal_claims(visible) or legal_claims(printed):
        raise ValueError(f"{label}: use neutral wording describing what the source shows")
    return ident, category, headline, blocks, caption


def _hashtags(tags):
    if (not isinstance(tags, list) or len(tags) > 10
            or not all(isinstance(tag, str) and re.fullmatch(r"#[A-Za-z][A-Za-z0-9]{1,29}", tag) for tag in tags)):
        raise ValueError("Instagram input.hashtags: expected at most 10 tags such as #ALPR")
    if problem := next(filter(None, (refusal("Instagram input.hashtags", tag[1:]) for tag in tags)), None):
        raise ValueError(problem)
    return " ".join(tags)


def _alt(draft):
    _, category, headline, blocks, _ = draft
    if not blocks[0][1]:  # a number card reads as one sentence after the other
        return f"{category}\n{_plain(blocks[0][0])}\n{headline} {_plain(blocks[1][0])}\n"
    return "\n".join([f"{category}: {headline}", *(f"{main} ({note})" for main, note in blocks)]) + "\n"


def _fonts():
    return "".join(
        f"@font-face{{font-family:'Campaign Plex';font-weight:{weight};src:url(data:font/woff2;base64,"
        f"{base64.b64encode((ASSETS / f'ibm-plex-sans-latin-{weight}-normal.woff2').read_bytes()).decode()})}}"
        for weight in (500, 700))


def _rich(text):
    return BOLD.sub(r"<b>\1</b>", escape(text))


def _lines(text, size, width=912):
    """At most how many lines ``text`` takes at ``size`` px, wrapping at spaces and inside a word only when it must."""
    if any(char not in ADVANCE for char in text):
        raise ValueError("characters the card font cannot draw")
    lines, used, room = 1, 0, width / size
    for word in BREAK.split(text):
        widths = [ADVANCE[char] for char in word]
        if used and used + ADVANCE[" "] + sum(widths) > room:
            lines, used = lines + 1, 0
        elif used:
            used += ADVANCE[" "]
        for advance in widths:
            if used + advance > room:
                lines, used = lines + 1, 0
            used += advance
    return lines


def _text_height(category, headline, blocks, size):
    """Upper bound in px of everything above the footer; the sizes are those of ``STYLE``."""
    total = 57.2 * _lines(category, 44, 868) + 56
    if not blocks[0][1]:
        return total + sum(74.4 * _lines(_plain(text), 62) for text, _ in blocks) + size + 134
    total += 74.4 * _lines(headline, 62) + 40
    return total + sum(45.6 * _lines(main, 38) + 36 * _lines(note, 30) + 36 for main, note in blocks)


def _formats(row, site):
    """The images of one validated draft. A Story has no caption and a number card carries no source line, so a number
    Story is drawn only when the address printed on it is the page the draft cites. A query, or a route after #, names
    another page that the card does not print."""
    if row["kind"] == "stat":
        cited = urlsplit(row["url"])
        if (cited.netloc.lower() + cited.path.rstrip("/") != site or cited.query
                or not re.fullmatch(r"[\w-]*", cited.fragment)):
            return {"feed": FORMATS["feed"]}
    return FORMATS


def _svg(brand, site, draft, height):
    """One self-contained card. The browser wraps the text; text that would reach the footer is refused."""
    ident, category, headline, blocks, _ = draft
    top, bottom = (84, 64) if height == 1350 else (270, 270)  # keep Story text out of the app's overlays
    size = 262 if len(headline) < 7 else 226 if len(headline) < 9 else min(172, int(912 / (0.61 * len(headline))))
    # The footer is one row (logo, brand, address) or, when the address does not fit beside them, rows below.
    address, name = _lines(site, 38), _lines(brand, 38, 828)  # either refuses what the font cannot draw
    one_row = 104 + 38 * sum(ADVANCE[char] for char in site + brand) <= 912
    footer = 97 if one_row else 53 + 64 * name + 46 * address
    if _text_height(category, headline, blocks, size) > height - top - bottom - footer - 16:
        raise ValueError(f"{ident}: too much text for the card; shorten it")
    if not blocks[0][1]:
        body = (f'<p>{_rich(blocks[0][0])}</p><h1 style="font-size:{size}px">{escape(headline)}</h1>'
                f'<p>{_rich(blocks[1][0])}</p>')
    else:  # news and council cards: the address cannot carry their sources, so each item names its own
        body = f'<p class="head">{escape(headline)}</p>' + "".join(
            f'<p class="item">{escape(main)}<small>{escape(note)}</small></p>' for main, note in blocks)
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="1080" height="{height}" viewBox="0 0 1080 {height}" '
            f'role="img" aria-label="{escape(category + ": " + headline)}">\n'
            f'<style>{_fonts()}{STYLE}</style>\n'
            f'<foreignObject width="1080" height="{height}">'
            f'<div xmlns="http://www.w3.org/1999/xhtml" class="card" style="height:{height}px;padding:{top}px 84px">\n'
            f'<h2>{escape(category)}</h2>{body}\n'
            f'<footer style="bottom:{bottom}px">{LOGO}{escape(brand)}<span>{escape(site)}</span></footer>\n'
            '</div></foreignObject>\n</svg>\n')


def _browser():
    found = next(filter(None, map(shutil.which, BROWSERS)), None)
    if found is None:
        raise ValueError(f"PNG export needs an installed browser ({', '.join(BROWSERS)}); nothing was written")
    return found


def _png(browser, svg, height):
    """The card as PNG bytes, drawn by a local headless browser with a throwaway profile and no name lookups."""
    with tempfile.TemporaryDirectory(prefix="instagram-") as temp:
        card, shot = Path(temp) / "card.svg", Path(temp) / "card.png"
        _write_text(card, svg)
        try:
            subprocess.run([browser, "--headless=new", "--disable-gpu", "--no-first-run", "--hide-scrollbars",
                            "--disable-background-networking", "--host-resolver-rules=MAP * ~NOTFOUND",
                            "--force-device-scale-factor=1", f"--user-data-dir={temp}/profile",
                            f"--window-size=1080,{height}", f"--screenshot={shot}", card.as_uri()],
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=60, check=True)
            data = shot.read_bytes()
        except (OSError, subprocess.SubprocessError):
            raise ValueError("PNG export: the browser did not draw a card; no batch was written") from None
    if data[:8] != b"\x89PNG\r\n\x1a\n" or data[16:24] != struct.pack(">II", 1080, height):
        raise ValueError(f"PNG export: expected a 1080x{height} PNG; no batch was written")
    return data


def _preview(drafts, shapes, suffix):
    sections = []
    for draft, formats in zip(drafts, shapes):
        ident, category, headline, _, caption = draft
        images = "".join(f'<figure><figcaption>{fmt.title()}</figcaption>'
                         f'<img src="{ident}-{fmt}.{suffix}" alt="{escape(_alt(draft))}"></figure>' for fmt in formats)
        if "story" not in formats:
            images += '<p>No Story image: a Story has no caption, so the draft’s url must be the address on the card.</p>'
        sections.append(f'<section><h2>{escape(category)}: {escape(headline)}</h2>{images}'
                        f'<pre>{escape(caption)}</pre></section>')
    return ('<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">'
            '<title>Instagram draft review</title><style>body{font:1rem system-ui;margin:1rem auto;padding:0 1rem;max-width:60rem}'
            'figure{display:inline-block;vertical-align:top;margin:0 1rem 1rem 0}img{width:14rem;max-width:100%}'
            'pre{white-space:pre-wrap;overflow-wrap:anywhere}section{border-top:1px solid #777}</style>'
            '<h1>Instagram drafts — not posted</h1><p>Review wording and sources before any use.</p>' + "\n".join(sections))


def build_instagram(root, input_path, batch, *, png=False, now=None):
    if not SLUG.fullmatch(batch) or refusal("batch", batch.upper()):
        raise ValueError("batch: use a lowercase slug")
    try:
        document = _read_bounded_json(Path(input_path))
    except (OSError, ValueError, RecursionError):
        raise ValueError("Instagram input: could not read a bounded, unambiguous JSON file") from None
    if isinstance(document, dict):
        document = {"hashtags": [], **document}
    _fields(document, ("brand", "site", "drafts", "hashtags"), "Instagram input")
    tags = _hashtags(document["hashtags"])
    brand = _copy(document, "brand", "Instagram input", 20)
    site = _copy(document, "site", "Instagram input", 30)
    if not SITE.fullmatch(site):
        raise ValueError("Instagram input.site: expected a web address such as example.org/proof")
    if not isinstance(document["drafts"], list) or not 1 <= len(document["drafts"]) <= 20:
        raise ValueError("Instagram input: expected 1–20 drafts")
    now = now or datetime.now(timezone.utc)
    drafts = [_draft(row, i, now, now.date(), tags) for i, row in enumerate(document["drafts"])]
    if len({draft[0] for draft in drafts}) != len(drafts):
        raise ValueError("Instagram input: duplicate draft id")

    # Fully validate and render before writing. An existing batch (even a partial one) is never overwritten.
    shapes = [_formats(row, site) for row in document["drafts"]]
    cards = [(f"{draft[0]}-{fmt}", draft, height) for draft, formats in zip(drafts, shapes) for fmt, height in formats.items()]
    files = {f"{name}.svg": _svg(brand, site, draft, height) for name, draft, height in cards}
    files.update({f"{draft[0]}.txt": draft[-1] for draft in drafts})
    files.update({f"{draft[0]}-alt.txt": _alt(draft) for draft in drafts})
    if len(files) != len(cards) + 2 * len(drafts):
        raise ValueError("Instagram input: two draft ids would share a file name")
    images = {}
    if png:
        browser = _browser()
        images = {f"{name}.png": _png(browser, files[f"{name}.svg"], height) for name, _, height in cards}
    parent = Path(root) / "kit" / "instagram"
    _kit_folder(parent.parent)
    _kit_folder(parent)
    output = parent / batch
    try:
        output.mkdir(mode=0o700)
    except FileExistsError:
        raise ValueError("Instagram batch already exists; choose a new name to preserve edits") from None
    for name, text in files.items():
        _write_text(output / name, text)
    for name, data in images.items():
        (output / name).write_bytes(data)
    _write_text(output / "index.html", _preview(drafts, shapes, "png" if png else "svg"))  # complete batch marker; written last
    return len(drafts)
