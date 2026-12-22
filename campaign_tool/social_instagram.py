"""Render a private Instagram review batch from organizer-reviewed, public inputs."""
import json
import os
import re
import shutil
import stat
import struct
import subprocess
import tempfile
import unicodedata
from datetime import date, datetime, timezone
from html import escape
from pathlib import Path
from textwrap import wrap
from urllib.parse import unquote, urlsplit
from zoneinfo import ZoneInfo

from .content import MAX_JSON_BYTES, SLUG, _https
from .legal_claims import legal_claims
from .privacy_patterns import refusal


def _kit_folder(path, mode=0o777):
    if os.path.islink(path):
        raise ValueError(f"{path.name}/ must not be a symlink")
    if path.exists() and not path.is_dir():
        raise ValueError(f"{path.name}/ is not a folder")
    path.mkdir(mode=mode, exist_ok=True)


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
        moment.astimezone(timezone.utc)  # refuse instants outside the UTC range: partition converts every start
    except (ValueError, OverflowError):
        return None
    return moment


def _line(value, limit):
    """Trimmed single-line plain text of 1..limit characters: no angle brackets, no Unicode control or format characters."""
    return (isinstance(value, str) and 1 <= len(value) <= limit and value == value.strip()
            and "<" not in value and ">" not in value
            and all(unicodedata.category(char) not in ("Cc", "Cf") and char not in "\u2028\u2029" for char in value))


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
FOOTERS = {"feed": "Source links in caption", "story": "Sources named above"}  # a Story has no caption
BROWSERS = ("google-chrome", "chromium", "chromium-browser")
PACIFIC = ZoneInfo("America/Los_Angeles")
# Civic agenda pages use a public document locator, not an expiring signed query.
AGENDA_QUERY = re.compile(r"(?:documentid|itemid)=[0-9]{1,9}", re.I)
ESCRIBE_QUERY = re.compile(r"Id=[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}(?:&Agenda=[A-Za-z]{1,20})?(?:&lang=English)?", re.I)


def _fields(row, names, label):
    if not isinstance(row, dict) or set(row) != set(names):
        raise ValueError(f"{label}: expected exactly {', '.join(names)}")


def _copy(row, key, label, limit):
    value = row[key]
    if not _line(value, limit) or not value.isprintable():
        raise ValueError(f"{label}.{key}: expected a nonempty single line of text (max {limit})")
    if problem := refusal(f"{label}.{key}", value):
        raise ValueError(problem)
    return value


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


def _draft(row, index, now, today):
    label = f"drafts[{index}]"
    kind = row.get("kind") if isinstance(row, dict) else None
    base = ("id", "kind", "public_reviewed")
    if kind == "stat":
        _fields(row, (*base, "value", "context", *SOURCE), label)
        value = _copy(row, "value", label, 20)
        if not re.fullmatch(r"[0-9][0-9,.]*(?:%| million| billion| (?:day|month|year)s?)?", value):
            raise ValueError(f"{label}.value: expected one aggregate number")
        context = _copy(row, "context", label, 200)
        source, url = _source(row, label, today)
        category, headline = "BY THE NUMBERS", value
        blocks = [(context, source)]
        captions = [f"{value} — {context}\nSource: {source}\n{url}"]
    elif kind == "news":
        _fields(row, (*base, "items"), label)
        if not isinstance(row["items"], list) or not 1 <= len(row["items"]) <= 3:
            raise ValueError(f"{label}.items: expected 1–3 news items")
        category, headline = "IN THE NEWS", "ALPR news roundup"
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
        category = "COUNCIL WATCH"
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
    visible = " ".join([headline, *(part for block in blocks for part in block)])
    if (re.search(r"\bmorro\s+bay\b", visible, re.I) and re.search(r"\bflock(?:\s+safety)?\b", visible, re.I)):
        raise ValueError(f"{label}: check Morro Bay vendor wording (Motorola/Vigilant)")
    if legal_claims(visible):
        raise ValueError(f"{label}: use neutral wording describing what the source shows")
    return ident, category, headline, blocks, "\n\n".join(captions) + "\n"


def _hashtags(tags):
    if (not isinstance(tags, list) or len(tags) > 10
            or not all(isinstance(tag, str) and re.fullmatch(r"#[A-Za-z][A-Za-z0-9]{1,29}", tag) for tag in tags)):
        raise ValueError("Instagram input.hashtags: expected at most 10 tags such as #ALPR")
    if problem := next(filter(None, (refusal("Instagram input.hashtags", tag[1:]) for tag in tags)), None):
        raise ValueError(problem)
    return " ".join(tags)


def _alt(draft):
    _, category, headline, blocks, _ = draft
    return "\n".join([f"{category}: {headline}", *(f"{main} ({note})" for main, note in blocks)]) + "\n"


def _svg(brand, draft, height, footer="DRAFT FOR REVIEW"):
    _, category, headline, blocks, _ = draft
    # Monospace width is predictable across offline viewers; keep Story text out of the UI overlays.
    top = 88 if height == 1350 else 312
    bottom = height - (88 if height == 1350 else 312)
    title_parts = wrap(headline, 23, break_on_hyphens=False)
    body = [(brand, 34, "#092b2d", top + 45), (category, 34, "#005c55", top + 107)]
    fixed = len(body)
    # One aggregate number fills the card width; every other headline keeps the wrapped size.
    title = min(170, int(880 / (0.61 * len(headline)))) if category == "BY THE NUMBERS" else 62
    y = top + 142 + title
    for line in title_parts:
        body.append((line, title, "#092b2d", y))
        y += title + 8
    y += 16
    for main, note in blocks:
        for part, size, columns, line_height, color in (
            (main, 38, 37, 46, "#092b2d"), (note, 32, 44, 40, "#005c55")
        ):
            for line in wrap(part, columns, break_on_hyphens=False):
                body.append((line, size, color, y))
                y += line_height
        y += 28
    if y > bottom - 52:
        raise ValueError("card copy does not fit both formats; shorten wording without dropping source details")
    drop = (bottom - 52 - y) // 3  # share spare height instead of leaving it all under the text
    body[fixed:] = [(text, size, color, at + drop) for text, size, color, at in body[fixed:]]
    body.append((footer, 30, "#005c55", bottom))
    texts = "\n".join(f'<text x="100" y="{y}" font-size="{size}" fill="{color}">{escape(text)}</text>'
                      for text, size, color, y in body)
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="1080" height="{height}" viewBox="0 0 1080 {height}" '
            f'role="img" aria-label="{escape(category + ": " + headline)}">\n'
            '<rect width="100%" height="100%" fill="#fff8ec"/>\n'
            f'<path d="M100 {top}h880" stroke="#00786f" stroke-width="10"/>\n'
            f'<g font-family="monospace" font-weight="bold">\n{texts}\n</g>\n</svg>\n')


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


def _preview(drafts, suffix):
    sections = []
    for draft in drafts:
        ident, category, headline, _, caption = draft
        images = "".join(f'<figure><figcaption>{fmt.title()}</figcaption>'
                         f'<img src="{ident}-{fmt}.{suffix}" alt="{escape(_alt(draft))}"></figure>' for fmt in FORMATS)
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
    _fields(document, ("brand", "drafts", "hashtags"), "Instagram input")
    tags = _hashtags(document["hashtags"])
    brand = _copy(document, "brand", "Instagram input", 34)
    if not isinstance(document["drafts"], list) or not 1 <= len(document["drafts"]) <= 20:
        raise ValueError("Instagram input: expected 1–20 drafts")
    now = now or datetime.now(timezone.utc)
    drafts = [_draft(row, i, now, now.date()) for i, row in enumerate(document["drafts"])]
    if len({draft[0] for draft in drafts}) != len(drafts):
        raise ValueError("Instagram input: duplicate draft id")
    if tags:
        drafts = [(*draft[:-1], f"{draft[-1]}\n{tags}\n") for draft in drafts]

    # Fully validate and render before writing. An existing batch (even a partial one) is never overwritten.
    files = {f"{draft[0]}-{fmt}.svg": _svg(brand, draft, height) for draft in drafts for fmt, height in FORMATS.items()}
    files.update({f"{draft[0]}.txt": draft[-1] for draft in drafts})
    files.update({f"{draft[0]}-alt.txt": _alt(draft) for draft in drafts})
    if len(files) != len(drafts) * (len(FORMATS) + 2):
        raise ValueError("Instagram input: two draft ids would share a file name")
    images = {}
    if png:
        browser = _browser()
        images = {f"{draft[0]}-{fmt}.png": _png(browser, _svg(brand, draft, height, FOOTERS[fmt]), height)
                  for draft in drafts for fmt, height in FORMATS.items()}
    parent = Path(root) / "kit" / "instagram"
    _kit_folder(parent.parent, mode=0o700)
    _kit_folder(parent, mode=0o700)
    output = parent / batch
    try:
        output.mkdir(mode=0o700)
    except FileExistsError:
        raise ValueError("Instagram batch already exists; choose a new name to preserve edits") from None
    for name, text in files.items():
        _write_text(output / name, text)
    for name, data in images.items():
        (output / name).write_bytes(data)
    _write_text(output / "index.html", _preview(drafts, "png" if png else "svg"))  # complete batch marker; written last
    return len(drafts)
