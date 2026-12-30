"""Operator-controlled Instagram publishing. No schedule or switch is installed here."""

import base64
import fcntl
import getpass
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
import warnings
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from datetime import date, datetime, time as wall_time, timedelta
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zoneinfo import ZoneInfo

from .privacy_patterns import refusal
from .social_instagram import AGGREGATE, FORMATS, LOGO, SLUG, STYLE, _browser, _fonts, _no_repeated_keys, parse_moment

GRAPH = "https://graph.facebook.com/v27.0"
PUBLIC = "https://deflockslo.com/campaign/ig/"
ACCOUNT = "deflockslo"
MARKER = "publisher-state"
MARK = b"deflockslo social-publish state\n"
PACIFIC = ZoneInfo("America/Los_Angeles")
MAX_JPEG = 8_000_000
MAX_JSON = 1_000_000
DIGEST = re.compile(r"[a-f0-9]{64}")
META_ID = re.compile(r"[0-9]{1,32}")
SVG = "{http://www.w3.org/2000/svg}"
XHTML = "{http://www.w3.org/1999/xhtml}"
PICTURE_ATTRS = {
    SVG + "svg": {"width": r"1080", "height": r"1350|1920", "viewBox": r"0 0 1080 (1350|1920)",
                  "role": "img", "aria-label": r".*"},
    SVG + "foreignObject": {"width": r"1080", "height": r"1350|1920"},
    XHTML + "div": {"class": "card", "style": r"height:(1350|1920)px;padding:(84|270)px 84px"},
    XHTML + "h1": {"style": r"font-size:[0-9]{1,3}px"},
    XHTML + "p": {"class": "head|item"},
    XHTML + "footer": {"style": r"bottom:(64|270)px"},
    **{XHTML + tag: {} for tag in ("b", "h2", "small", "span")},
}


class Stop(ValueError):
    """Fixed operator-facing diagnostics; never includes credentials or remote payloads."""


class KeyRefused(Stop):
    def __init__(self):
        super().__init__("key refused; connect again")


def _sync(directory):
    with _directory_fd(directory) as fd:
        os.fsync(fd)


@contextmanager
def _directory_fd(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _lease(root, *, create=False):
    if create:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with _directory_fd(root) as fd:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise Stop("state directory must be owned by this user with mode 0700")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Stop("another social-publish command is running") from None
        # connect removes and replaces files here, so only an empty folder, or one holding our own mark, is used.
        if os.listdir(fd):
            try:
                marked = _read(root / MARKER, len(MARK), mode=0o600) == MARK
            except (OSError, ValueError):
                marked = False
            if not marked:
                raise Stop("this folder holds other files; use a new or empty folder for --state-dir")
        yield


def _read(path, limit, *, mode=None):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or (mode is not None and (
                info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != mode or info.st_nlink != 1)):
            raise Stop("invalid input file type, owner, or mode")
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise Stop("input file exceeds size limit")
    return data


def _json(path, *, missing=None):
    try:
        return json.loads(_read(path, MAX_JSON), object_pairs_hook=_no_repeated_keys)
    except FileNotFoundError:
        return missing


def _write_bytes(path, data, *, replace=False, mode=0o600):
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".social-publish-")
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if replace:
            os.replace(name, path)
        else:
            os.link(name, path, follow_symlinks=False)
        _sync(path.parent)
    finally:
        Path(name).unlink(missing_ok=True)


def _write_json(path, data, *, replace=False):
    payload = json.dumps(data, ensure_ascii=True, sort_keys=True).encode() + b"\n"
    if len(payload) > MAX_JSON:
        raise Stop("state exceeds size limit")
    _write_bytes(path, payload, replace=replace)


def _folder(parent, name, *, private=True):
    path = parent / name
    path.mkdir(mode=0o700 if private else 0o755, exist_ok=True)
    with _directory_fd(path) as fd:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or (private and stat.S_IMODE(info.st_mode) != 0o700):
            raise Stop("invalid output folder ownership or mode")
    _sync(parent)
    return path


def _on(root):
    try:
        info = (root / "ON").lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
        raise Stop("ON must be an owned regular file")
    return True


def _key(root):
    try:
        key = _read(root / "key", 4096, mode=0o600).decode("ascii")
    except FileNotFoundError:
        raise Stop("not connected; connect again") from None
    return _valid_key(key)


def _valid_key(key):
    if not re.fullmatch(r"[!-~]{1,4096}", key):
        raise Stop("invalid key; connect again")
    return key


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _fetch(request, limit):
    with build_opener(_NoRedirect).open(request, timeout=15) as response:
        if response.status != 200:
            raise Stop("unexpected HTTP response")
        data = response.read(limit + 1)
        if len(data) > limit:
            raise Stop("oversize HTTP response")
        return data


def _public_bytes(url):
    return _fetch(Request(url), MAX_JPEG)


class Instagram:
    def __init__(self, key):
        self._key = key

    def _request(self, path, *, query=None, form=None):
        url = GRAPH + path + ("?" + urlencode(query) if query else "")
        request = Request(url, data=urlencode(form).encode() if form else None,
                          headers={"Authorization": "Bearer " + self._key})
        try:
            result = json.loads(_fetch(request, MAX_JSON), object_pairs_hook=_no_repeated_keys)
        except HTTPError as exc:
            with exc:
                try:
                    body = json.loads(exc.read(MAX_JSON))
                    revoked = isinstance(body, dict) and isinstance(body.get("error"), dict) and body["error"].get("code") == 190
                except (OSError, ValueError, RecursionError, HTTPException):
                    revoked = False
            if exc.code in (401, 403) or revoked:
                raise KeyRefused() from None
            raise Stop("Meta rejected the request") from None
        except (OSError, ValueError, RecursionError, HTTPException):
            raise Stop("Meta response missing or invalid") from None
        if not isinstance(result, dict) or "error" in result:
            raise Stop("Meta response missing or invalid")
        return result

    def account(self, username):
        rows = self._request("/me/assigned_instagram_accounts", query={"fields": "id,username"}).get("data")
        matches = [row.get("id") for row in rows if isinstance(row, dict) and row.get("username") == username] if isinstance(rows, list) else []
        if len(matches) != 1:
            raise Stop("expected Instagram account is not assigned to this key")
        return _meta_id(matches[0])

    def container(self, account, url, fmt, caption, alt):
        form = {"image_url": url}
        if fmt == "story":
            form["media_type"] = "STORIES"
        else:
            form.update(caption=caption, alt_text=alt)
        return _meta_id(self._request(f"/{account}/media", form=form).get("id"))

    def ready(self, container):
        deadline = time.monotonic() + 300
        # Leave room for the per-request timeout as the deadline approaches.
        while time.monotonic() + 15 <= deadline:
            status = self._request(f"/{container}", query={"fields": "status_code"}).get("status_code")
            if status == "FINISHED" and time.monotonic() <= deadline:
                return
            if status != "IN_PROGRESS":
                break
            time.sleep(5)
        raise Stop("Meta container did not finish")

    def publish(self, account, container):
        return _meta_id(self._request(f"/{account}/media_publish", form={"creation_id": container}).get("id"))

    def readback(self, media_id):
        return self._request(f"/{media_id}", query={"fields": "permalink,timestamp"})


def _meta_id(value):
    if not isinstance(value, str) or not META_ID.fullmatch(value):
        raise Stop("Meta did not return a valid id")
    return value


def _receipt(row):
    if not isinstance(row, dict):
        raise Stop("invalid receipt")
    _meta_id(row.get("media_id"))
    permalink = row.get("permalink")
    if not isinstance(permalink, str) or not re.fullmatch(
            r"https://(?:www\.)?instagram\.com/[A-Za-z0-9_/-]+", permalink):
        raise Stop("missing or invalid Instagram permalink")
    # Graph may use an offset without a colon (e.g. +0000).
    try:
        if datetime.fromisoformat(row.get("timestamp", "")).utcoffset() is None:
            raise ValueError
    except (ValueError, TypeError):
        raise Stop("missing or invalid Instagram timestamp") from None
    return row


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _checked_asset(root, digest, limit):
    data = _read(root / "assets" / digest, limit)
    if _digest(data) != digest:
        raise Stop("approved asset bytes changed")
    return data


def _jpeg(data, height):
    # Validate a JPEG start, end and a supported SOF with exact dimensions.
    if len(data) > MAX_JPEG or not data.startswith(b"\xff\xd8") or not data.endswith(b"\xff\xd9"):
        raise Stop("expected a JPEG no larger than 8 MB")
    at = 2
    while at + 4 <= len(data) and data[at] == 255:
        marker = data[at + 1]
        if marker == 255:
            at += 1
            continue
        size = int.from_bytes(data[at + 2:at + 4], "big")
        if size < 2 or at + 2 + size > len(data) or marker in (0, 0xDA, 0xD9):
            break
        if marker in (0xC0, 0xC1, 0xC2) and size >= 8:
            h = int.from_bytes(data[at + 5:at + 7], "big")
            w = int.from_bytes(data[at + 7:at + 9], "big")
            if (w, h) == (1080, height):
                return data
            break
        at += 2 + size
    raise Stop("unexpected JPEG dimensions")


def _render_jpeg(browser, svg, height):
    # An SVG loaded as an image cannot run script or fetch external resources.
    source = base64.b64encode(svg).decode("ascii")
    html = f'''<!doctype html><meta charset="utf-8"><canvas width="1080" height="{height}"></canvas>
<img src="data:image/svg+xml;base64,{source}" onload="const c=document.querySelector('canvas');
const g=c.getContext('2d'); g.fillStyle='white'; g.fillRect(0,0,c.width,c.height);
g.drawImage(this,0,0,c.width,c.height); document.body.setAttribute('data-jpeg',c.toDataURL('image/jpeg',0.94));">'''
    with tempfile.TemporaryDirectory(prefix="social-jpeg-") as directory:
        page = Path(directory) / "card.html"
        page.write_text(html, encoding="ascii")
        result = subprocess.run([browser, "--headless=new", "--disable-gpu", "--no-first-run",
                                 "--disable-background-networking", "--host-resolver-rules=MAP * ~NOTFOUND",
                                 f"--user-data-dir={directory}/profile", "--dump-dom", page.as_uri()],
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=60, check=True)
    match = re.search(rb'data-jpeg="data:image/jpeg;base64,([A-Za-z0-9+/=]+)"', result.stdout)
    if not match:
        raise Stop("browser did not render a JPEG")
    return _jpeg(base64.b64decode(match[1], validate=True), height)


def _queue(root):
    rows = _json(root / "queue.json", missing=[])
    if not isinstance(rows, list):
        raise Stop("invalid queue")
    seen, previous = set(), None
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"id", "due", "value", "feed", "story", "caption", "alt"}:
            raise Stop("invalid queue row")
        ident = row["id"]
        due = parse_moment(row["due"])
        if (not isinstance(ident, str) or not SLUG.fullmatch(ident) or ident in seen
                or not _count_text(row["value"]) or due is None
                or (previous is not None and due <= previous)
                or any(not isinstance(row[k], str) or not DIGEST.fullmatch(row[k])
                       for k in ("feed", "story", "caption", "alt"))):
            raise Stop("invalid or duplicate queue row")
        seen.add(ident)
        previous = due
    return rows


def _count_text(value):
    if type(value) is int:
        value = str(value)
    return value if isinstance(value, str) and len(value) <= 20 and AGGREGATE.fullmatch(value) else None


def _public_copy(role, text):
    if problem := refusal("Instagram " + role, text):
        raise Stop(problem)


def _require_picture_count(svg, value):
    try:
        source = svg.decode("utf-8")
        if "<!" in source or "<?" in source:
            raise ValueError
        card = ET.fromstring(source)
    except (ET.ParseError, ValueError):
        raise Stop("invalid reviewed SVG") from None
    if card.tag != SVG + "svg":
        raise Stop("invalid reviewed SVG")
    headlines = card.findall(".//" + XHTML + "h1")
    if len(headlines) != 1 or "".join(headlines[0].itertext()) != value:
        raise Stop("reviewed picture count does not match the queue value")

    # Admit only the offline renderer's markup. Arbitrary CSS, images,
    # attributes or paths could draw content absent from the XML text nodes.
    stylesheet = _fonts() + STYLE
    logo = ET.tostring(ET.fromstring(LOGO))

    def picture_text(element, parent=None):
        if element.tag == SVG + "style" and parent is card:
            if element.attrib or len(element) or element.text != stylesheet:
                raise Stop("unrecognized reviewed SVG style")
            return
        if element.tag == SVG + "svg" and parent is not None:
            element.tail, tail = None, element.tail
            try:
                if parent.tag != XHTML + "footer" or ET.tostring(element) != logo:
                    raise Stop("unrecognized reviewed SVG logo")
            finally:
                element.tail = tail
            return
        attrs = PICTURE_ATTRS.get(element.tag)
        if attrs is None or any(name not in attrs or not re.fullmatch(attrs[name], text)
                                for name, text in element.attrib.items()):
            raise Stop("unrecognized reviewed SVG markup")
        if "aria-label" in element.attrib:
            _public_copy("picture", element.attrib["aria-label"])
        if element.text:
            yield element.text
        for child in element:
            yield from picture_text(child, element)
            if child.tail:
                yield child.tail

    chunks = list(picture_text(card))
    for text in (*chunks, "".join(chunks), " ".join(chunks)):
        _public_copy("picture", text)


def _keep(path, data, *, mode=0o600):
    try:
        _write_bytes(path, data, mode=mode)
    except FileExistsError:
        if _read(path, len(data)) != data:
            raise Stop("existing asset has different bytes") from None


def _enqueue(root, batch, first_due, cards):
    rows = _queue(root)
    known = {row["id"] for row in rows}
    first = parse_moment(first_due)
    if first is None:
        raise Stop("first due time must include an offset")
    first = first.astimezone(PACIFIC)
    if first.time() != wall_time(12) or (rows and first <= parse_moment(rows[-1]["due"])):
        raise Stop("start at noon Pacific after existing entries")
    proposed = []
    for entry in cards:
        ident, _, value = entry.partition("=")
        if not SLUG.fullmatch(ident) or ident in known or not _count_text(value):
            raise Stop("cards must have unique IDs and use ID=COUNT as shown on the card")
        known.add(ident)
        proposed.append((ident, value))
    if not batch.is_dir() or not (batch / "index.html").is_file():
        raise Stop("expected a complete Instagram review batch")
    browser = _browser()
    assets = _folder(root, "assets")
    for i, (ident, value) in enumerate(proposed):
        due = datetime.combine(first.date() + timedelta(days=i * 2), wall_time(12), PACIFIC)
        row = {"id": ident, "value": value, "due": due.isoformat()}
        copy = {}
        for role, suffix in (("caption", ".txt"), ("alt", "-alt.txt")):
            data = _read(batch / (ident + suffix), 16_384)
            text = data.decode("utf-8")
            if not text.strip():
                raise Stop("caption and alt text must not be empty")
            _public_copy(role, text)
            if role == "caption" and not any(line.startswith(value + " ") for line in text.splitlines()):
                raise Stop("reviewed caption count does not match the queue value")
            copy[role] = data
        pictures = {fmt: _read(batch / f"{ident}-{fmt}.svg", MAX_JSON) for fmt in FORMATS}
        for svg in pictures.values():
            _require_picture_count(svg, value)
        for role, data in copy.items():
            row[role] = _digest(data)
            _keep(assets / row[role], data)
        for fmt, height in FORMATS.items():
            data = _render_jpeg(browser, pictures[fmt], height)
            row[fmt] = _digest(data)
            _keep(assets / row[fmt], data)
        rows.append(row)
    _write_json(root / "queue.json", rows, replace=True)
    return f"queued {len(proposed)} approved card(s)"


def _alert(root, ident, reason):
    path = root / "alerts.log"
    try:
        prior = _read(path, MAX_JSON).decode("ascii")
    except FileNotFoundError:
        prior = ""
    line = f"{ident}: {reason}"
    if line not in prior.splitlines():
        _write_bytes(path, (prior + line + "\n").encode("ascii"), replace=True)


def _next(root):
    rows = _queue(root)
    receipts = root / "receipts"
    by_id = {row["id"]: row for row in rows}
    sent = {}
    if receipts.exists() or receipts.is_symlink():
        with _directory_fd(receipts):
            for intent in sorted(receipts.glob("*.intent")):
                ident, sep, fmt = intent.stem.rpartition(".")
                if not sep or not SLUG.fullmatch(ident) or fmt not in FORMATS:
                    raise Stop("invalid publication journal; inspect it manually")
                try:
                    pending = _json(intent)
                    done = _receipt(_json(intent.with_suffix(".json")))
                    if not isinstance(pending, dict) or ident not in by_id:
                        raise Stop("invalid intent")
                    account = _meta_id(pending.get("account"))
                    if done.get("intent") != pending or pending != _intent(by_id[ident], fmt, account):
                        raise Stop("receipt does not match intent")
                    sent[ident, fmt] = account
                except (OSError, ValueError, RecursionError):
                    return None, sent, ident
            if any(not (r.with_suffix(".intent")).is_file() for r in receipts.glob("*.json")):
                raise Stop("receipt without an intent; inspect the journal manually")
    return next((row for row in rows if any((row["id"], fmt) not in sent for fmt in FORMATS)), None), sent, None


def _due(row, root, now):
    if now < parse_moment(row["due"]):
        return "not due"
    try:
        counts = _json(root / "counts.json", missing={})
        count = counts.get(row["id"]) if isinstance(counts, dict) else None
        if isinstance(count, dict) and _count_text(count.get("value")) == _count_text(row["value"]):
            checked = date.fromisoformat(count.get("checked_on", ""))
            if checked.isoformat() == count["checked_on"] and 0 <= (now.astimezone(PACIFIC).date() - checked).days <= 3:
                return None
    except (OSError, TypeError, ValueError, RecursionError):
        pass
    return "recount missing, stale, or different"


def _images(root, row, sent):
    return {fmt: _jpeg(_checked_asset(root, row[fmt], MAX_JPEG), height)
            for fmt, height in FORMATS.items() if (row["id"], fmt) not in sent}


def _stage(root, site, row, sent):
    images = _images(root, row, sent)
    directory = _folder(_folder(site, "campaign", private=False), "ig", private=False)
    for fmt, data in images.items():
        _keep(directory / (row[fmt] + ".jpg"), data, mode=0o644)
    return f"staged {len(images)} JPEG(s); not released"


def _intent(row, fmt, account):
    return {"id": row["id"], "format": fmt, "account": account, "image": row[fmt],
            "copy": {role: row[role] for role in ("caption", "alt")} if fmt == "feed" else {}}


def _public_matches(public_bytes, url, data):
    try:
        return public_bytes(url) == data
    except (OSError, ValueError, HTTPException):
        return False


def _publish(root, client, username, row, images, sent, public_bytes, clock):
    caption = _checked_asset(root, row["caption"], 16_384).decode("utf-8")
    alt = _checked_asset(root, row["alt"], 16_384).decode("utf-8")
    _public_copy("caption", caption)
    _public_copy("alt", alt)
    urls = {fmt: PUBLIC + row[fmt] + ".jpg" for fmt in images}
    for fmt, url in urls.items():
        if not _public_matches(public_bytes, url, images[fmt]):
            _alert(root, row["id"], "public JPEG missing or different")
            return "waiting: public JPEG missing or different"
    try:
        account = client.account(username)
    except KeyRefused:
        _alert(root, row["id"], "key refused; connect again")
        raise
    if any(ident == row["id"] and confirmed != account for (ident, _), confirmed in sent.items()):
        raise Stop("account changed since this card was started")
    receipts = _folder(root, "receipts")
    for fmt, url in urls.items():
        if not _on(root):
            return "off"
        ident = row["id"]
        intent = _intent(row, fmt, account)
        prefix = f"{ident}.{fmt}"
        # Persist before the first Meta mutation. An unmatched intent is unclear
        # even if the process died before sending media_publish, never retried.
        _write_json(receipts / (prefix + ".intent"), intent)
        try:
            container = client.container(account, url, fmt, caption, alt)
            client.ready(container)
            if _due(row, root, clock()) or not _public_matches(public_bytes, url, images[fmt]):
                raise Stop("publication gate changed with an outstanding intent")
            if not _on(root):
                raise Stop("switch turned off with an outstanding intent")
            media_id = client.publish(account, container)
            remote = client.readback(media_id)
            if remote.get("id", media_id) != media_id:
                raise Stop("Meta readback returned a different id")
            receipt = _receipt({"media_id": media_id, "permalink": remote.get("permalink"),
                                "timestamp": remote.get("timestamp"), "intent": intent})
            _write_json(receipts / (prefix + ".json"), receipt)
        except Exception as exc:
            _alert(root, ident, "unclear; reconcile before continuing")
            if isinstance(exc, KeyRefused):
                raise Stop("unclear; key refused; connect again after reconciliation") from None
            raise Stop("unclear; reconcile before continuing") from None
    return "published and read back"


def add_parser(commands):
    parser = commands.add_parser("social-publish", help="Stage or publish approved Instagram cards (off by default)")
    parser.add_argument("--state-dir", type=Path, default=Path.home() / ".local/share/deflock-instagram")
    actions = parser.add_subparsers(dest="action", required=True)
    for action in ("connect", "check", "disconnect", "publish", "status"):
        actions.add_parser(action)
    queue = actions.add_parser("queue")
    queue.add_argument("--batch", type=Path, required=True)
    queue.add_argument("--first-due", required=True)
    queue.add_argument("cards", nargs="+", metavar="ID=COUNT")
    stage = actions.add_parser("stage")
    stage.add_argument("--site", type=Path, required=True)


def run(args, *, now=None, api=Instagram, public_bytes=_public_bytes, username=ACCOUNT):
    from .cli import refuse_engine_directory

    root = args.state_dir.expanduser().absolute()
    refuse_engine_directory(root)
    action = args.action
    if action in ("status", "publish", "disconnect") and not root.exists() and not root.is_symlink():
        return "off" if action != "disconnect" else "disconnected"
    with _lease(root, create=action in ("connect", "queue")):
        if action in ("connect", "queue"):
            _keep(root / MARKER, MARK)
        if action == "connect":
            if _on(root):
                raise Stop("switch off before connecting")
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                try:
                    key = _valid_key(getpass.getpass("Instagram key: "))
                except (getpass.GetPassWarning, EOFError):
                    raise Stop("connect needs a terminal with a hidden prompt") from None
            api(key).account(username)
            _write_bytes(root / "key", key.encode("ascii"), replace=True)
            return "connected; switch is off"
        if action == "disconnect":
            (root / "key").unlink(missing_ok=True)
            _sync(root)
            return "disconnected"
        if action == "check":
            api(_key(root)).account(username)
            return "connected"
        if action == "queue":
            return _enqueue(root, args.batch.expanduser(), args.first_due, args.cards)
        if action == "publish":
            if not _on(root):
                return "off"
            key = _key(root)
        row, sent, unclear = _next(root)
        if unclear:
            if action != "status":
                _alert(root, unclear, "unclear; reconcile before continuing")
                raise Stop("unclear; reconcile before continuing")
            return "unclear"
        if action == "status":
            return ("on" if _on(root) else "off") + ("; queued" if row else "; no pending cards")
        if row is None:
            return "no pending cards"
        def clock():
            return now if now is not None else datetime.now(PACIFIC)

        reason = _due(row, root, clock()) if action == "publish" else (
            "not due" if clock() < parse_moment(row["due"]) else None)
        if reason:
            _alert(root, row["id"], reason)
            return "waiting: " + reason
        if action == "stage":
            site = args.site.expanduser().resolve(strict=True)
            refuse_engine_directory(site)
            return _stage(root, site, row, sent)
        return _publish(root, api(key), username, row, _images(root, row, sent), sent, public_bytes, clock)


def command(args):
    try:
        print(run(args))
    except Stop as exc:
        print(f"Stopped: {exc}", file=sys.stderr)
        return 1
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError):
        print("Stopped: invalid or inaccessible local input, or browser rendering failed", file=sys.stderr)
        return 1
    return 0
