#!/usr/bin/env python3
"""Read-only evidence intake. Inventory requires only Python's standard library."""
import argparse, collections, csv, datetime, email.policy, hashlib, io, json, os
import pathlib, re, sqlite3, stat, subprocess, sys, time, uuid, zipfile
from email.parser import BytesParser

# Direct script execution, including worker subprocesses, has no package context.
if __package__ in {None, ""}:
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3]))
from campaign_tool.records.config import load_config, validate_config
from campaign_tool.records import workbook_rows

VERSION = "flock-intake-3.2"
ENGINE_REVISION = "portable-intake-3"
LIMITS = dict(
    source_bytes=512 * 1024**2,
    member_bytes=128 * 1024**2,
    expanded_bytes=1024**3,
    members=10000,
    depth=5,
    ratio=1000,
    seconds=180,
    memory_bytes=3 * 1024**3,
)
# One member's worth of derived data per document across all three response files.
MAX_OUTPUT_BYTES = 128 * 1024**2
# Linux counts tasks for the real UID. A fixed zero lets an unprivileged
# one-shot decoder keep running but create no new processes or threads.
PARSER_NPROC = 0
OUTPUT_LIMIT = "worker_output_limit"
OUTPUT_MISMATCH = "worker_output_mismatch"
OUTPUT_LIMIT_EXIT = 73
PARSER_LIBRARIES = {"pdf": "pypdf", "xlsx": "openpyxl"}
SKIP_DIRS = {
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".cache",
    "deployment",
    "deployments",
    "site-packages",
    "dist-packages",
}
CODE_EXT = {
    ".py",
    ".pyc",
    ".js",
    ".ts",
    ".tsx",
    ".jsx",
    ".sh",
    ".bash",
    ".go",
    ".rb",
    ".exe",
    ".so",
    ".dylib",
    ".cjs",
    ".mjs",
    ".h",
    ".hpp",
    ".hxx",
    ".c",
    ".cc",
    ".cpp",
    ".cxx",
    ".a",
    ".o",
    ".lib",
    ".dll",
    ".typed",
    ".pyi",
    ".whl",
    ".egg",
}
SCHEMA = """\nPRAGMA foreign_keys=ON;\nCREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY,started TEXT,finished TEXT,kind TEXT,status TEXT,detail TEXT);\nCREATE TABLE IF NOT EXISTS docs(sha TEXT PRIMARY KEY,bytes INTEGER,format TEXT,stage TEXT DEFAULT 'pending',\n first_seen TEXT,review_status TEXT DEFAULT 'not_reviewed',version TEXT,digest TEXT);\nCREATE TABLE IF NOT EXISTS occurrences(oid TEXT,sha TEXT REFERENCES docs(sha),path TEXT,root TEXT,parent TEXT,\n locator TEXT,class TEXT,receipt TEXT,first_seen TEXT,last_seen TEXT,PRIMARY KEY(oid,sha));\nCREATE TABLE IF NOT EXISTS seen(run TEXT,oid TEXT,sha TEXT,PRIMARY KEY(run,oid));\nCREATE TABLE IF NOT EXISTS edges(parent TEXT,locator TEXT,child TEXT,name TEXT,PRIMARY KEY(parent,locator));\nCREATE TABLE IF NOT EXISTS units(sha TEXT,ordinal INTEGER,kind TEXT,locator TEXT,text TEXT,data TEXT,\n PRIMARY KEY(sha,ordinal));\nCREATE TABLE IF NOT EXISTS events(run TEXT,stage TEXT,code TEXT,path TEXT,sha TEXT,locator TEXT,detail TEXT);\nCREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT);\nCREATE TABLE IF NOT EXISTS preservations(sha TEXT PRIMARY KEY REFERENCES docs(sha),path TEXT,verified_at TEXT,bytes INTEGER);\nCREATE TABLE IF NOT EXISTS scope_exclusions(path TEXT,sha TEXT,reason TEXT,at TEXT,PRIMARY KEY(path,sha));\nCREATE TABLE IF NOT EXISTS extraction_attempts(id TEXT PRIMARY KEY,sha TEXT,started TEXT,finished TEXT,version TEXT,limits TEXT,stage TEXT,digest TEXT,artifact_dir TEXT);\nCREATE TABLE IF NOT EXISTS document_history(sha TEXT,changed_at TEXT,reason TEXT,record TEXT);\nCREATE TABLE IF NOT EXISTS edge_history(parent TEXT,locator TEXT,child TEXT,name TEXT,invalidated_at TEXT,reason TEXT,source_version TEXT);\nCREATE INDEX IF NOT EXISTS occurrence_sha ON occurrences(sha);\nCREATE INDEX IF NOT EXISTS unit_sha ON units(sha);\n"""


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def js(x):
    return json.dumps(x, ensure_ascii=True, sort_keys=True, default=str)


def hid(x):
    return hashlib.sha256(x.encode()).hexdigest()


def private_file(path, mode="w", *, exclusive=False, **kwargs):
    """Open a private (0600) file for writing: new, or truncated with ``exclusive=False``.

    Explicit mode, never the umask: a default ACL on the directory (the rootless Flock
    host-work has one) makes the kernel ignore the umask, so a plain ``open(..., "w")``
    would leave the group bits that the owner-only artifact checks refuse.
    """
    flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | (os.O_EXCL if exclusive else os.O_TRUNC)
    fd = os.open(path, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        return os.fdopen(fd, mode, **kwargs)
    except BaseException:
        os.close(fd)
        raise


def atomic(path, value):
    p = pathlib.Path(path)
    p.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    t = p.with_name(p.name + ".tmp")
    with private_file(t) as f:
        f.write(js(value) + "\n")
    os.replace(t, p)


def event(db, run, stage, code, path="", sha="", locator=None, detail=""):
    db.execute("INSERT INTO events VALUES(?,?,?,?,?,?,?)", (run, stage, code, path, sha, js(locator), str(detail)))


def excluded(path, out=None, excluded_path_fragments=()):
    p = pathlib.PurePosixPath(str(path).replace("\\", "/"))
    n = p.name.lower()
    if out and (str(path) == str(out) or str(path).startswith(str(out) + "/")):
        return "own_output"
    if any(x.lower() in SKIP_DIRS for x in p.parts):
        return "software_or_cache_directory"
    if any(x.lower().endswith((".dist-info", ".egg-info")) for x in p.parts):
        return "python_package_metadata"
    if any(fragment in str(p) for fragment in excluded_path_fragments):
        return "configured_path_fragment"
    if any(x.lower().startswith("analysis-pipeline-") for x in p.parts):
        return "pipeline_output"
    if n.startswith((".env", "credentials", "service-account", "secrets", "id_rsa", "id_ed25519")) or p.suffix.lower() in {
        ".pem",
        ".key",
        ".p12",
        ".pfx",
    }:
        return "credential_or_secret_name"
    if n in {"dockerfile", "package-lock.json", "package.json", "yarn.lock", "pnpm-lock.yaml"} or n.startswith(
        "docker-compose"
    ):
        return "software_configuration"
    if p.suffix.lower() in CODE_EXT:
        return "executable_or_software_source"
    if n == ".ds_store" or n.startswith("._") or "__MACOSX" in p.parts:
        return "filesystem_metadata"
    return None


def provenance(path):
    s = str(path).lower()
    if "/originals/" in s or "/productions/" in s or "/received/" in s or "/mail-history/" in s:
        return "original"
    if re.search(
        r"analysis|deep.dive|crosscheck|inventory|catalog|tracker|draft|handoff|research|audit-|follow.up|review|campaign|launch|cutover|website|outreach|tracking|status|register",
        pathlib.Path(s).name,
    ):
        return "generated_analysis"
    return "unknown"


def fmt(name, head=b"", container=None):
    ext = pathlib.Path(name).suffix.lower().lstrip(".")
    if b"%PDF-" in head[:1024]:
        return "pdf"
    if ext in {"xlsx", "xlsm", "xltx", "xltm"}:
        return "xlsx"
    if ext == "docx":
        return "docx"
    if head.startswith(b"PK\x03\x04"):
        if container is not None:
            try:
                with (io.BytesIO(container) if isinstance(container, bytes) else secure_open(container)) as f:
                    size = f.seek(0, 2)
                    f.seek(max(0, size - 65557))
                    tail = f.read(65557)
                    i = tail.rfind(b"PK\x05\x06")
                    end = tail[i : i + 22]
                    if (
                        i >= 0
                        and len(end) == 22
                        and int.from_bytes(end[10:12], "little") <= LIMITS["members"]
                        and int.from_bytes(end[12:16], "little") <= 8 * 1024**2
                    ):
                        f.seek(0)
                        with zipfile.ZipFile(f) as z:
                            names = z.namelist()
                            if all(safe_member(n) for n in names) and "xl/workbook.xml" in names:
                                return "xlsx"
                            if all(safe_member(n) for n in names) and {"[Content_Types].xml", "word/document.xml"} <= set(
                                names
                            ):
                                return "docx"
            except (OSError, ValueError, zipfile.BadZipFile):
                pass
        return "zip"
    if not ext or ext in {"bin", "unknown"}:
        header = re.split(rb"\r?\n\r?\n", head[:16384], maxsplit=1)[0]
        keys = set(k.lower() for k in re.findall(rb"(?m)^([A-Za-z][A-Za-z0-9-]{0,40}):", header))
        if (
            len(keys & {b"from", b"to", b"subject", b"date", b"message-id", b"mime-version", b"received"}) >= 3
            and keys & {b"from", b"received"}
        ):
            return "eml"
    return ext or "unknown"


def secure_open(path):
    parts = pathlib.Path(os.path.abspath(path)).parts
    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in parts[1:-1]:
            nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = nxt
        f = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd)
        if not stat.S_ISREG(os.fstat(f).st_mode):
            os.close(f)
            raise ValueError("not a regular file")
        return os.fdopen(f, "rb")
    finally:
        os.close(fd)


def check_space(out, size):
    s = os.statvfs(out)
    if s.f_bavail * s.f_frsize < size + 64 * 1024**2:
        raise OSError("insufficient_disk_for_preservation")


def verify_blob(sha, out, make_readonly=False):
    if not re.fullmatch(r"[a-f0-9]{64}", sha):
        raise ValueError("invalid_blob_hash")
    with secure_open(out / "blobs" / sha) as f:
        before = os.fstat(f.fileno())
        h = hashlib.sha256()
        for block in iter(lambda: f.read(1024**2), b""):
            h.update(block)
        if h.hexdigest() != sha:
            raise ValueError("existing_blob_hash_mismatch; not modified")
        if make_readonly and stat.S_IMODE(before.st_mode) != 0o400:
            if before.st_nlink != 1:
                raise ValueError("refusing_shared_inode_permission_change")
            os.fchmod(f.fileno(), 0o400)
            os.fsync(f.fileno())
        after = os.fstat(f.fileno())
    return dict(
        sha256=sha,
        bytes=after.st_size,
        before_mode=stat.S_IMODE(before.st_mode),
        after_mode=stat.S_IMODE(after.st_mode),
    )


def seal_blob(tmp, sha, out):
    dest = out / "blobs" / sha
    try:
        if dest.exists():
            verify_blob(sha, out, make_readonly=True)
        else:
            os.chmod(tmp, 0o400)
            os.link(tmp, dest)
            fd = os.open(dest.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        return str(dest)
    finally:
        pathlib.Path(tmp).unlink(missing_ok=True)


def upgrade_format(db, sha, form):
    old = db.execute("SELECT * FROM docs WHERE sha=?", (sha,)).fetchone()
    priority = lambda f: 0 if f == "unknown" else 1 if f == "zip" else 3 if f in {"pdf", "xlsx", "eml", "docx"} else 2
    if not old or priority(form) <= priority(old["format"]):
        return False
    stamp = now()
    reason = "format_upgrade:" + old["format"] + "->" + form
    db.execute("INSERT INTO document_history VALUES(?,?,?,?)", (sha, stamp, reason, js(dict(old))))
    db.execute(
        "INSERT INTO edge_history SELECT parent,locator,child,name,?,?,? FROM edges WHERE parent=?",
        (stamp, reason, old["version"], sha),
    )
    db.execute("DELETE FROM edges WHERE parent=?", (sha,))
    db.execute("UPDATE docs SET format=?,stage='pending',version=NULL WHERE sha=?", (form, sha))
    return True


def register(db, sha, size, form, path, root, parent=None, locator=None, receipt=None):
    stamp = now()
    oid = hid(js([root, path, parent, locator]))
    cl = provenance(path) if not parent else "unknown"
    db.execute("INSERT OR IGNORE INTO docs(sha,bytes,format,first_seen) VALUES(?,?,?,?)", (sha, size, form, stamp))
    upgrade_format(db, sha, form)
    db.execute(
        "INSERT INTO occurrences VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(oid,sha) DO UPDATE SET last_seen=excluded.last_seen,class=excluded.class",
        (oid, sha, path, root, parent, js(locator), cl, js(receipt or {}), stamp, stamp),
    )
    return oid


def inventory(db, out, roots, config=None):
    config = config if config is not None else load_config()
    run = uuid.uuid4().hex
    started = time.monotonic()
    counts = collections.Counter()
    root_stats = []
    db.execute("INSERT INTO runs VALUES(?,?,?,?,?,?)", (run, now(), None, "inventory", "running", js(roots)))
    db.commit()
    # Publish a conservative snapshot before any incremental commits. An interrupted
    # scan must retain the previous denominator, including roots not yet visited.
    previous = db.execute("SELECT value FROM meta WHERE key='inventory_run'").fetchone()
    if previous:
        for root in roots:
            db.execute(
                "INSERT OR IGNORE INTO seen SELECT ?,s.oid,s.sha FROM seen s JOIN occurrences o ON o.oid=s.oid AND o.sha=s.sha WHERE s.run=? AND o.root=?",
                (run, previous[0], root),
            )
    db.execute("INSERT OR REPLACE INTO meta VALUES('inventory_run',?)", (run,))
    db.commit()
    manifest = out / "manifests" / (run + ".jsonl")
    manifest.parent.mkdir(mode=0o700, exist_ok=True)
    (out / "blobs").mkdir(mode=0o700, exist_ok=True)
    blocked_paths = {r[0] for r in db.execute("SELECT path FROM scope_exclusions")}
    blocked_hashes = {r[0] for r in db.execute("SELECT sha FROM scope_exclusions WHERE sha!=''")}
    with private_file(manifest) as log:

        def record(row):
            log.write(js(row) + "\n")
            log.flush()
            counts[row["status"]] += 1

        for root in roots:
            rs = dict(root=root, hashed=0, errors=0, excluded=0)
            root_stats.append(rs)
            prior = {
                r[0]
                for r in db.execute(
                    "SELECT s.oid FROM seen s JOIN occurrences o ON o.oid=s.oid AND o.sha=s.sha WHERE s.run=? AND o.root=?",
                    (run, root),
                )
            }
            observed = set()

            def onerror(e):
                rs["errors"] += 1
                record(dict(status="error", root=root, path=e.filename, error=str(e)))
                event(db, run, "inventory", "scan_error", e.filename or root, detail=e)

            try:
                if pathlib.Path(root).resolve() != pathlib.Path(root) or not os.path.isdir(root):
                    raise ValueError("missing root or symlink in root path")
                for base, dirs, files in os.walk(root, topdown=True, followlinks=False, onerror=onerror):
                    for name in sorted(dirs + files):
                        path = os.path.join(base, name)
                        try:
                            st = os.lstat(path)
                            relative = os.path.relpath(path, root)
                            why = (
                                "out_of_scope_personal"
                                if path in blocked_paths
                                else "symlink"
                                if stat.S_ISLNK(st.st_mode)
                                else (
                                    "own_output"
                                    if path == str(out) or path.startswith(str(out) + "/")
                                    else excluded(relative, excluded_path_fragments=config["excluded_path_fragments"])
                                )
                            )
                            if why:
                                if name in dirs:
                                    dirs.remove(name)
                                rs["excluded"] += 1
                                record(
                                    dict(
                                        status="excluded",
                                        root=root,
                                        path=path,
                                        reason=why,
                                        directory=stat.S_ISDIR(st.st_mode),
                                    )
                                )
                                event(db, run, "inventory", why, path)
                                continue
                            if stat.S_ISDIR(st.st_mode):
                                continue
                            if not stat.S_ISREG(st.st_mode):
                                raise ValueError("non-regular filesystem object")
                            h = hashlib.sha256()
                            head = b""
                            size = 0
                            check_space(out, st.st_size)
                            tmp = out / "blobs" / (".pending-" + uuid.uuid4().hex)
                            try:
                                with secure_open(path) as f, tmp.open("xb") as saved:
                                    before = os.fstat(f.fileno())
                                    while True:
                                        b = f.read(1024**2)
                                        if not b:
                                            break
                                        if not head:
                                            head = b[:16384]
                                        h.update(b)
                                        size += len(b)
                                        saved.write(b)
                                    after = os.fstat(f.fileno())
                                    saved.flush()
                                    os.fsync(saved.fileno())
                                if (
                                    (before.st_size, before.st_mtime_ns, before.st_ctime_ns)
                                    != (after.st_size, after.st_mtime_ns, after.st_ctime_ns)
                                    or size != after.st_size
                                ):
                                    raise ValueError("source changed while hashing")
                                if h.hexdigest() in blocked_hashes:
                                    rs["excluded"] += 1
                                    record(dict(status="excluded", path=path, reason="out_of_scope_hash_alias"))
                                    event(db, run, "inventory", "out_of_scope_hash_alias", path)
                                    continue
                                stored = seal_blob(tmp, h.hexdigest(), out)
                            finally:
                                tmp.unlink(missing_ok=True)
                            if (
                                (before.st_size, before.st_mtime_ns, before.st_ctime_ns)
                                != (after.st_size, after.st_mtime_ns, after.st_ctime_ns)
                                or size != after.st_size
                            ):
                                raise ValueError("source changed while hashing")
                            sha = h.hexdigest()
                            receipt = dict(
                                mtime_ns=before.st_mtime_ns,
                                ctime_ns=before.st_ctime_ns,
                                device=before.st_dev,
                                inode=before.st_ino,
                                observed_at=now(),
                                received_at=None,
                            )
                            oid = register(db, sha, size, fmt(path, head, stored), path, root, receipt=receipt)
                            db.execute(
                                "INSERT OR IGNORE INTO preservations VALUES(?,?,?,?)", (sha, stored, now(), size)
                            )
                            db.execute("INSERT OR REPLACE INTO seen VALUES(?,?,?)", (run, oid, sha))
                            observed.add(oid)
                            rs["hashed"] += 1
                            record(
                                dict(
                                    status="included",
                                    oid=oid,
                                    sha256=sha,
                                    bytes=size,
                                    path=path,
                                    root=root,
                                    classification=provenance(path),
                                    classification_basis="trusted directory first; otherwise provisional filename heuristic, never excluded from review",
                                    receipt=receipt,
                                    storage="preserved",
                                    blob_path=stored,
                                    name_review_required=not pathlib.Path(path).suffix,
                                )
                            )
                            if rs["hashed"] % 100 == 0:
                                db.commit()
                        except Exception as e:
                            onerror(OSError(None, str(e), path))
            except Exception as e:
                rs["errors"] += 1
                record(dict(status="error", root=root, path=root, error=str(e)))
                event(db, run, "inventory", "root_error", root, detail=e)
            # Only a complete root scan proves that old occurrences disappeared.
            # Failed roots retain unseen sources; explicit scope exclusions still
            # apply in active(). Historical occurrences and bytes are immutable.
            if not rs["errors"]:
                db.executemany("DELETE FROM seen WHERE run=? AND oid=?", ((run, oid) for oid in prior - observed))
            rs["retained_unverified_occurrences"] = len(prior - observed) if rs["errors"] else 0
    stats = dict(
        run_id=run,
        version=VERSION,
        roots=root_stats,
        counts=dict(counts),
        seconds=round(time.monotonic() - started, 3),
        manifest=str(manifest),
        complete=not counts["error"],
    )
    stats["unique_hashes"] = db.execute("SELECT count(DISTINCT sha) FROM seen WHERE run=?", (run,)).fetchone()[0]
    stats["duplicate_occurrences"] = (
        db.execute("SELECT count(*) FROM seen WHERE run=?", (run,)).fetchone()[0] - stats["unique_hashes"]
    )
    stats["occurrence_bytes"] = db.execute(
        "SELECT coalesce(sum(d.bytes),0) FROM seen s JOIN docs d ON d.sha=s.sha WHERE s.run=?", (run,)
    ).fetchone()[0]
    stats["unique_bytes"] = db.execute(
        "SELECT coalesce(sum(bytes),0) FROM docs WHERE sha IN (SELECT sha FROM seen WHERE run=?)", (run,)
    ).fetchone()[0]
    db.execute(
        "UPDATE runs SET finished=?,status=?,detail=? WHERE id=?",
        (now(), "complete" if stats["complete"] else "partial", js(stats), run),
    )
    db.commit()
    atomic(out / "inventory-summary.json", stats)
    atomic(out / "manifests" / (run + "-summary.json"), stats)
    report(db, out, config)
    print(js(stats), flush=True)
    return run


def presence(v):
    if v is None:
        return "missing_field"
    if v == "":
        return "empty"
    s = str(v)
    if not s.strip():
        return "whitespace"
    if re.fullmatch(r"(?i)\s*(?:\[?redacted\]?|\[?withheld\]?|x{3,}|\u2588+)\s*", s):
        return "redacted_marker"
    return "present"


def safe_member(name):
    p = pathlib.PurePosixPath(name.replace("\\", "/"))
    return (
        bool(name)
        and not p.is_absolute()
        and ".." not in p.parts
        and not re.match(r"^[A-Za-z]:", name)
        and "\x00" not in name
    )


def inherited_limit(kind, requested):
    """Keep a stricter launch budget; a child must never raise its ceiling."""
    import resource

    current = resource.getrlimit(kind)
    return min([requested, *(value for value in current if value != resource.RLIM_INFINITY)])


def apply_resource_limit(kind, requested):
    import resource

    effective = inherited_limit(kind, requested)
    resource.setrlimit(kind, (effective, effective))
    return effective


def parser_ceilings(form, limits):
    """Allow an existing output, archive member or native mail stream to fit in one file."""
    import math

    file_bytes = MAX_OUTPUT_BYTES
    if form in {"zip", "eml", "msg"}:
        file_bytes = max(file_bytes, min(limits["member_bytes"], limits["expanded_bytes"]))
    if form in {"eml", "msg"}:
        file_bytes = max(file_bytes, min(limits["expanded_bytes"], 512 * 1024**2))
    # Match the standard systemd soft limit, including on hosts with a higher hard limit.
    return dict(cpu_seconds=max(1, math.ceil(limits["seconds"])), file_bytes=file_bytes, open_files=1024)


def parser_process_limits(form, limits, *, apply=False):
    """Predict the inherited budget in the parent. Lower ceilings only in the one-shot worker."""
    import resource

    caps = parser_ceilings(form, limits)
    limit = apply_resource_limit if apply else inherited_limit
    return dict(
        limits,
        cpu_seconds=limit(resource.RLIMIT_CPU, caps["cpu_seconds"]),
        file_bytes=limit(resource.RLIMIT_FSIZE, caps["file_bytes"]),
        open_files=limit(resource.RLIMIT_NOFILE, caps["open_files"]),
        nproc=limit(resource.RLIMIT_NPROC, PARSER_NPROC),
    )


class OutputLimitError(Exception):
    """Stop parsing, including inside a recoverable page or archive member."""


class WorkbookBound(ValueError):
    """The native workbook exceeded a whole-document bound."""


def output_limit(limits):
    value = limits.get("output_bytes", MAX_OUTPUT_BYTES)
    if type(value) is not int or not 0 < value <= MAX_OUTPUT_BYTES:
        raise ValueError(f"output_bytes must be an integer from 1 through {MAX_OUTPUT_BYTES}")
    return value


def response_bytes(dest):
    files = (dest / name for name in ("units.jsonl", "text.txt", "digest.json"))
    return sum(path.stat().st_size for path in files if path.exists())


def parser_receipt(form, version):
    """Bound the worker's optional library metadata at both ends of the handoff."""
    name = PARSER_LIBRARIES.get(form)
    if name and isinstance(version, str) and re.fullmatch(r"[0-9]{1,6}(?:\.[0-9]{1,6}){1,3}", version):
        return {"name": name, "version": version}
    return None


def worker(src, sha, form, dest, out, limits, depth, config=None, *, native_xlsx=False, compact_xlsx=False):
    config = config if config is not None else load_config()
    import resource

    limits = dict(
        limits,
        memory_bytes=apply_resource_limit(resource.RLIMIT_AS, limits["memory_bytes"]),
        nproc=resource.getrlimit(resource.RLIMIT_NPROC)[0],
    )
    dest.mkdir(mode=0o700, parents=True, exist_ok=True)
    stats = collections.Counter()
    issues = []
    children = []
    parser = None
    stage = "complete"
    blocked = (
        json.loads((out / "scope-excluded-hashes.json").read_text())
        if (out / "scope-excluded-hashes.json").exists()
        else []
    )
    remaining = output_limit(limits)
    uf = private_file(dest / "units.jsonl", "w", buffering=1)
    tf = private_file(dest / "text.txt")
    started = time.monotonic()

    def charge(size):
        nonlocal remaining
        if size > remaining:
            raise OutputLimitError
        remaining -= size

    def issue(code, loc=None, detail=""):
        item = dict(code=code, locator=loc, detail=str(detail))
        charge(len(js(item)))
        issues.append(item)

    def emit(kind, loc, text="", data=None):
        if native_xlsx and stats["units"] >= workbook_rows.MAX_UNITS:
            raise OutputLimitError
        unit = js(dict(kind=kind, locator=loc, text=text, data=data or {})) + "\n"
        plain = js(loc) + "\n" + text + "\n"
        # js is ASCII. Charge both projections before writing either one.
        charge(len(unit) + len(plain.encode("utf-8")))
        uf.write(unit)
        tf.write(plain)
        stats["units"] += 1
        stats[kind] += 1

    def emit_workbook_rows(sheet, compact):
        sheet.reset_dimensions()
        lines, size, start = [], 0, 1
        for n, row in enumerate(sheet.iter_rows(), 1):
            values = [c for c in row if c.value is not None]
            stats["formulas"] += sum(c.data_type == "f" for c in values)
            if not compact:
                cells = [dict(cell=c.coordinate, value=c.value, type=c.data_type) for c in values]
                emit("workbook_row", dict(sheet=sheet.title, row=n), js(cells), dict(cells=cells))
                continue
            stats["workbook_rows"] += 1
            if stats["workbook_rows"] > workbook_rows.MAX_ROWS:
                raise WorkbookBound(workbook_rows.ROW_BOUND)
            line = workbook_rows.encode_row(values)
            if len(line) > workbook_rows.MAX_BLOCK_TEXT:
                raise WorkbookBound(workbook_rows.OUTPUT_BOUND)
            if lines and (len(lines) == workbook_rows.MAX_BLOCK_ROWS or size + 1 + len(line) > workbook_rows.MAX_BLOCK_TEXT):
                emit(workbook_rows.BLOCK, dict(sheet=sheet.title, row_start=start, row_end=n - 1), "\n".join(lines))
                lines, size, start = [], 0, n
            size += bool(lines) + len(line)
            lines.append(line)
        if lines:
            emit(workbook_rows.BLOCK, dict(sheet=sheet.title, row_start=start, row_end=start + len(lines) - 1), "\n".join(lines))

    def child(name, data, loc, relation):
        if depth >= limits["depth"]:
            issue("nesting_limit", loc, name)
            return
        why = excluded(name, excluded_path_fragments=config["excluded_path_fragments"])
        if why:
            issue("excluded_" + why, loc, name)
            return
        if (
            len(data) > limits["member_bytes"]
            or stats["expanded_bytes"] + len(data) > limits["expanded_bytes"]
            or len(children) >= limits["members"]
        ):
            issue("expansion_limit", loc, name)
            return
        h = hashlib.sha256(data).hexdigest()
        if h in blocked:
            issue("out_of_scope_child", loc)
            return
        entry = dict(
            sha=h,
            bytes=len(data),
            name=name,
            locator=loc,
            relation=relation,
            format=fmt(name, data[:16384], data),
        )
        charge(len(js(entry)))
        p = out / "blobs" / h
        p.parent.mkdir(mode=0o700, exist_ok=True)
        check_space(out, len(data))
        tmp = p.parent / (".pending-" + uuid.uuid4().hex)
        with tmp.open("xb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        seal_blob(tmp, h, out)
        stats["expanded_bytes"] += len(data)
        children.append(entry)

    try:
        with secure_open(src) as f:
            if os.fstat(f.fileno()).st_size > limits["source_bytes"]:
                raise ValueError("source_size_limit; hashed but extraction queued")
            raw = f.read(limits["source_bytes"] + 1)
        if hashlib.sha256(raw).hexdigest() != sha:
            raise ValueError("source_hash_mismatch; re-inventory required")
        if form == "pdf":
            import pypdf

            parser = parser_receipt(form, getattr(pypdf, "__version__", None))
            pdf = pypdf.PdfReader(io.BytesIO(raw), strict=False)
            if pdf.is_encrypted:
                if not pdf.decrypt(""):
                    raise ValueError("encrypted_pdf_requires_user_password; no credentials attempted")
                stats["standard_passwordless_open"] = 1
            stats["pages_expected"] = len(pdf.pages)
            for n, page in enumerate(pdf.pages, 1):
                loc = dict(page=n)
                try:
                    from campaign_tool.records.pdf_eligibility import probe

                    text = page.extract_text() or ""
                    eligibility = probe(page, sha, n, text)
                    needed = eligibility["decision"] != "native_sufficient"
                    if needed:
                        issue("ocr_needed_or_blank_page", loc)
                        stats["ocr_needed"] += 1
                    if eligibility["decision"] == "unresolved":
                        issue("page_eligibility_unresolved", loc)
                    emit(
                        "pdf_page",
                        loc,
                        text,
                        dict(ocr_needed=needed, visual_review="not_done", eligibility=eligibility),
                    )
                except OutputLimitError:
                    raise
                except Exception as e:
                    issue("page_error", loc, e)
                    emit("pdf_page", loc, "", dict(error=str(e), ocr_needed=True))
        elif form == "eml":
            from campaign_tool.records.intake import mail_wire

            plan = mail_wire.prepare(
                raw,
                "eml",
                max_total_bytes=min(limits["expanded_bytes"], 512 * 1024**2),
                max_parts=min(1000, limits["members"]),
                max_captures=min(100, limits["members"]),
                max_depth=min(32, limits["depth"] - depth + 1),
            )
            mail_wire.store_native(plan, out)
            msg = BytesParser(policy=email.policy.default).parsebytes(raw)
            emit(
                "email_headers",
                {"mime": "0"},
                data=dict(headers=list(msg.raw_items()), defects=[str(x) for x in msg.defects]),
            )
            for unit in mail_wire.project_units(plan):
                emit(unit["kind"], unit["locator"], unit["text"], unit["data"])
            for capture in plan.captures:
                child(
                    capture.metadata.get("original_filename") or "attachment.bin",
                    capture.payload,
                    {"part": capture.part, "wire_schema": mail_wire.SCHEMA},
                    capture.metadata["relation"],
                )
                if children and children[-1]["sha"] == mail_wire.digest(capture.payload):
                    children[-1].update(
                        parent_sha=capture.parent_sha256,
                        format=capture.metadata.get("format") or children[-1]["format"],
                    )
        elif form in {"csv", "tsv"}:
            try:
                text = raw.decode("utf-8-sig")
                encoding = "utf-8-sig"
            except UnicodeError:
                text = (
                    raw.decode("utf-16") if raw[:2] in {b"\xff\xfe", b"\xfe\xff"} else raw.decode("cp1252")
                )
                encoding = "utf-16" if raw[:2] in {b"\xff\xfe", b"\xfe\xff"} else "cp1252"
                issue("encoding_fallback", detail=encoding)
            csv.field_size_limit(min(sys.maxsize, limits["source_bytes"]))
            reader = csv.reader(io.StringIO(text, newline=""), delimiter="\t" if form == "tsv" else ",", strict=True)
            rowno = 1
            end = 0
            headers = []
            fields = []
            duplicates = {}
            try:
                headers = next(reader, [])
                emit("csv_header", dict(record=1, line_start=1, line_end=reader.line_num), js(headers))
                fields = [collections.Counter() for _ in headers]
                end = reader.line_num
                for rowno, row in enumerate(reader, 2):
                    loc = dict(record=rowno, line_start=end + 1, line_end=reader.line_num)
                    end = reader.line_num
                    ragged = len(row) != len(headers)
                    # Keep positional source values, but do not infer header alignment.
                    states = None if ragged else [presence(value) for value in row]
                    if ragged:
                        stats["ragged_rows"] += 1
                        issue(
                            "csv_ragged_row_ambiguous",
                            loc,
                            dict(expected_fields=len(headers), actual_fields=len(row)),
                        )
                    else:
                        for i, state in enumerate(states):
                            fields[i][state] += 1
                    key = hid(js(row))
                    duplicate = duplicates.get(key)
                    duplicates.setdefault(key, rowno)
                    if duplicate is not None:
                        stats["duplicate_rows"] += 1
                    emit(
                        "csv_row",
                        loc,
                        js(row),
                        dict(
                            values=row,
                            presence=states,
                            duplicate_of_record=duplicate,
                            row_sha256=key,
                            column_mapping="ambiguous" if ragged else "positional",
                        ),
                    )
            except csv.Error:
                # Failed next() does not update enumerate's record counter.
                record = 1 if end == 0 else stats["csv_row"] + 2
                issue(
                    "csv_malformed_quoting_or_record",
                    dict(record=record, line_start=end + 1, line_end=reader.line_num),
                )
            stats["fields"] = [dict(index=i, header=h, counts=dict(fields[i])) for i, h in enumerate(headers)]
            stats["encoding"] = encoding
        elif form == "docx":
            import xml.etree.ElementTree as ET

            ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
            with zipfile.ZipFile(io.BytesIO(raw)) as z:
                infos = z.infolist()
                if (
                    len(infos) > limits["members"]
                    or sum(x.file_size for x in infos) > limits["expanded_bytes"]
                    or any(
                        not safe_member(x.filename)
                        or x.file_size > limits["member_bytes"]
                        or x.file_size / max(x.compress_size, 1) > limits["ratio"]
                        for x in infos
                    )
                ):
                    raise ValueError("unsafe_or_oversized_docx_zip")
                names = [x.filename for x in infos]
                parts = [
                    n
                    for n in names
                    if n == "word/document.xml"
                    or (n.startswith(("word/header", "word/footer")) and n.endswith(".xml"))
                    or n in ("word/footnotes.xml", "word/endnotes.xml", "word/comments.xml")
                ]
                if "word/document.xml" not in parts:
                    raise ValueError("docx_missing_document_xml")
                for name in parts:
                    root = ET.fromstring(z.read(name))
                    # Alternative-format imports are document content, even when
                    # their relationship is missing or external. Do not resolve
                    # or fetch targets; retain an explicit part-local gap.
                    for count, _ in enumerate(root.iter(ns + "altChunk"), 1):
                        issue("docx_altchunk_content_not_extracted", dict(part=name, altchunk=count))
                    for count, para in enumerate(root.iter(ns + "p"), 1):
                        tokens = []
                        for node in para.iter():
                            if node.tag == ns + "t" and node.text:
                                tokens.append(node.text)
                            elif node.tag == ns + "tab":
                                tokens.append("\t")
                            elif node.tag in (ns + "br", ns + "cr"):
                                tokens.append("\n")
                        value = "".join(tokens)
                        if value:
                            emit("docx_paragraph", dict(part=name, paragraph=count), value)
                    stats["docx_parts"] += 1
                if any(n.startswith("word/media/") or n.startswith("word/embeddings/") for n in names):
                    issue("docx_media_or_embeddings_not_visually_reviewed")
        elif form == "xlsx":
            import openpyxl

            parser = parser_receipt(form, getattr(openpyxl, "__version__", None))
            with zipfile.ZipFile(io.BytesIO(raw)) as z:
                infos = z.infolist()
                if native_xlsx:
                    expanded = sum(x.file_size for x in infos)
                    if (len(infos) > workbook_rows.MAX_SHEETS + 32 or expanded > workbook_rows.MAX_PACKAGE
                            or any(x.file_size > workbook_rows.part_limit(x.filename) for x in infos)):
                        raise WorkbookBound(workbook_rows.PACKAGE_BOUND)
                    compact_xlsx = compact_xlsx or expanded > 64 * 1024**2 or any(
                        x.file_size > workbook_rows.MAX_PART for x in infos)
                if (
                    len(infos) > limits["members"]
                    or sum(x.file_size for x in infos) > limits["expanded_bytes"]
                    or any(
                        not safe_member(x.filename)
                        or x.file_size > limits["member_bytes"]
                        or x.file_size / max(x.compress_size, 1) > limits["ratio"]
                        for x in infos
                    )
                ):
                    raise ValueError("unsafe_or_oversized_workbook_zip")
                if any("vbaProject" in x.filename or "/embeddings/" in x.filename for x in infos):
                    issue("workbook_embedded_content_not_extracted")
            from openpyxl.chartsheet import Chartsheet
            import xml.etree.ElementTree as ET

            declared_states = {}
            try:
                # openpyxl does not carry a chartsheet's declared state onto the
                # loaded object (always "visible"); read only the sheet list.
                with zipfile.ZipFile(io.BytesIO(raw)) as z:
                    for node in ET.fromstring(z.read("xl/workbook.xml")).iter():
                        if node.tag.endswith("}sheet") and node.get("name") is not None:
                            declared_states[node.get("name")] = node.get("state", "visible")
            except Exception:
                declared_states = {}
            wb = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=False, keep_links=False)
            try:
                # Account for every loaded sheet identity in workbook order,
                # including chartsheets that wb.worksheets omits.
                stats["sheets_expected"] = len(wb.sheetnames)
                for name in wb.sheetnames:
                    sheet = wb[name]
                    if isinstance(sheet, Chartsheet):
                        loc = dict(sheet=sheet.title)
                        emit(
                            "workbook_sheet",
                            loc,
                            data=dict(
                                state=declared_states.get(sheet.title, sheet.sheet_state),
                                declared_rows=None,
                                declared_columns=None,
                                sheet_type="chartsheet",
                                extraction_status="unsupported",
                            ),
                        )
                        stats["chartsheets_unsupported"] += 1
                        issue(
                            "workbook_chartsheet_not_extracted",
                            loc,
                            "Chartsheet content is not extracted; visual review required.",
                        )
                        continue
                    emit(
                        "workbook_sheet",
                        dict(sheet=sheet.title),
                        data=dict(
                            state=sheet.sheet_state,
                            declared_rows=sheet.max_row,
                            declared_columns=sheet.max_column,
                        ),
                    )
                    emit_workbook_rows(sheet, compact_xlsx)
            finally:
                wb.close()
            issue(
                "workbook_cached_values_and_objects_not_reviewed",
                detail="Formula text retained; no recalculation, macro execution, object rendering or cached-value comparison.",
            )
        elif form == "zip":
            with zipfile.ZipFile(io.BytesIO(raw)) as z:
                for n, info in enumerate(z.infolist(), 1):
                    loc = dict(member_index=n, member=info.filename)
                    emit(
                        "zip_member",
                        loc,
                        data=dict(bytes=info.file_size, compressed_bytes=info.compress_size, crc=info.CRC),
                    )
                    if info.is_dir():
                        continue
                    if n > limits["members"]:
                        issue("zip_member_count_limit", loc)
                        continue
                    if not safe_member(info.filename) or stat.S_ISLNK(info.external_attr >> 16):
                        issue("unsafe_zip_member", loc)
                        continue
                    why = excluded(info.filename, excluded_path_fragments=config["excluded_path_fragments"])
                    if why:
                        issue("excluded_" + why, loc)
                        continue
                    if info.flag_bits & 1:
                        issue("encrypted_zip_member", loc)
                        continue
                    if (
                        info.file_size > limits["member_bytes"]
                        or stats["expanded_bytes"] + info.file_size > limits["expanded_bytes"]
                        or info.file_size / max(info.compress_size, 1) > limits["ratio"]
                    ):
                        issue("zip_expansion_limit", loc)
                        continue
                    try:
                        with z.open(info) as f:
                            data = f.read(limits["member_bytes"] + 1)
                        child(info.filename, data, loc, "zip_member")
                    except OutputLimitError:
                        raise
                    except Exception as e:
                        issue("zip_member_error", loc, e)
        elif form in {"txt", "md", "json", "jsonl", "xml", "html", "htm", "log", "rst", "yaml", "yml"}:
            text = raw.decode("utf-8", errors="replace")
            if "\ufffd" in text:
                issue("text_decode_replacement")
            for n, line in enumerate(text.splitlines(), 1):
                emit("text_line", dict(line=n), line)
        else:
            stage = "unsupported"
            issue("unsupported_format", detail=form)
    except (WorkbookBound, OutputLimitError) as e:
        if not isinstance(e, WorkbookBound) and not (native_xlsx and compact_xlsx):
            raise
        # These are scratch derivatives only. A held workbook exposes no row prefix.
        for stream in (uf, tf):
            stream.seek(0)
            stream.truncate()
        stats.clear()
        issues.clear()
        remaining = output_limit(limits)
        stage = "failed"
        issue(str(e) if isinstance(e, WorkbookBound) else workbook_rows.OUTPUT_BOUND)
    except Exception as e:
        stage = "failed"
        issue("extraction_error", detail=repr(e))
    finally:
        uf.close()
        tf.close()
    if issues and stage == "complete":
        stage = "partial"
    result = dict(
        sha256=sha,
        version=VERSION,
        stage=stage,
        review_status="not_reviewed",
        effective_limits=limits,
        counts=dict(stats),
        issues=issues,
        children=children,
        seconds=round(time.monotonic() - started, 3),
    )
    if parser and stage in {"complete", "partial"}:
        result["parser"] = parser
    result["engine_revision"] = ENGINE_REVISION
    result["extraction_policy_sha256"] = extraction_policy(form, config)
    result["children_inventory_complete"] = stage in {"complete", "partial"} and all(
        e["code"].startswith("excluded_") or e["code"] == "out_of_scope_child" for e in issues
    )
    result["artifacts"] = {}
    for name in ("units.jsonl", "text.txt"):
        with secure_open(dest / name) as artifact:
            result["artifacts"][name] = hashlib.file_digest(artifact, "sha256").hexdigest()
    # Include the exact serialized metadata, framing and final newline once.
    if response_bytes(dest) + len(js(result)) + 1 > output_limit(limits):
        raise OutputLimitError
    atomic(dest / "digest.json", result)


def active(db):
    r = db.execute("SELECT value FROM meta WHERE key='inventory_run'").fetchone()
    if not r:
        return {}, None
    blocked = {x[0] for x in db.execute("SELECT sha FROM scope_exclusions")}
    levels = {
        x[0]: 0 for x in db.execute("SELECT DISTINCT sha FROM seen WHERE run=?", (r[0],)) if x[0] not in blocked
    }
    todo = list(levels)
    for p in todo:
        for (child,) in db.execute("SELECT child FROM edges WHERE parent=?", (p,)):
            if child not in levels and child not in blocked:
                levels[child] = levels[p] + 1
                todo.append(child)
    return levels, r[0]


def extraction_policy(form, config):
    """Fingerprint parser-affecting settings, not host paths or agency routing."""
    return hid(
        js(
            dict(
                format=form,
                paragraph_ordinals=2 if form == "docx" else None,
                **({"csv_strict_records": 1} if form in {"csv", "tsv"} else {}),
                **({"docx_text_separators": 1, "docx_altchunk_unsupported": 1} if form == "docx" else {}),
                **({"xlsx_sheet_inventory": 1} if form == "xlsx" else {}),
                excluded_path_fragments=sorted(set(config["excluded_path_fragments"]))
                if form in {"zip", "eml"}
                else [],
            )
        )
    )


def extraction_budget(form, limits, depth):
    """Bind effective parser resources, not the container's absolute location."""
    resources = {key: limits[key] for key in LIMITS if key != "depth"}
    # Keep prior completed work reusable under the default budget.
    if output_limit(limits) != MAX_OUTPUT_BYTES:
        resources["output_bytes"] = limits["output_bytes"]
    # Only stricter inherited ceilings need a distinct cache identity.
    for key, default in parser_ceilings(form, limits).items():
        if limits.get(key, default) < default:
            resources[key] = limits[key]
    return dict(
        limits=resources,
        remaining_depth=max(0, limits["depth"] - depth) if form in {"zip", "eml"} else None,
    )


def reconcile_edges(db, sha, digest, config, source_version):
    """Retire only proven obsolete relationships; retain immutable history.

    Partial/failed enumeration does not prove an unseen child absent. Explicit
    exclusions still retire matching links. Other parents/direct originals keep
    shared child hashes active; old blobs, receipts and units are not deleted.
    """
    from campaign_tool.records.intake.rfc822_adapter import SCHEMA as wire_schema

    incoming = {
        js(child["locator"]): child for child in digest.get("children", []) if child.get("parent_sha", sha) == sha
    }
    complete = digest.get("children_inventory_complete") is True
    stamp = now()
    for edge in list(db.execute("SELECT * FROM edges WHERE parent=?", (sha,))):
        # A legacy extraction inventory cannot prove exact-wire acquisition absent.
        try:
            locator = json.loads(edge["locator"])
        except (TypeError, ValueError):
            locator = None
        wire_acquisition = (
            isinstance(locator, dict)
            and set(locator) == {"mime", "wire_schema"}
            and locator["wire_schema"] == wire_schema
            and isinstance(locator["mime"], str)
            and len(locator["mime"]) <= 256
            and re.fullmatch(r"1(?:\.[1-9][0-9]*)*", locator["mime"]) is not None
        )
        if isinstance(locator, dict) and locator.get("wire_schema") == "mail-wire-receipt-v2":
            wire_acquisition = (
                set(locator) == {"mime", "part", "wire_schema"}
                and isinstance(locator["part"], str)
                and 0 < len(locator["part"]) <= 256
            )
        new = incoming.get(edge["locator"])
        reason = None
        if new and (new["sha"] != edge["child"] or new["name"] != edge["name"]):
            reason = "observed_relationship_replaced"
        elif not new and excluded(edge["name"], excluded_path_fragments=config["excluded_path_fragments"]):
            reason = "relationship_excluded_by_current_policy"
        elif not new and complete and not wire_acquisition:
            reason = "absent_from_completed_child_inventory"
        if reason:
            db.execute(
                "INSERT INTO edge_history VALUES(?,?,?,?,?,?,?)",
                (sha, edge["locator"], edge["child"], edge["name"], stamp, reason, source_version),
            )
            db.execute("DELETE FROM edges WHERE parent=? AND locator=?", (sha, edge["locator"]))


def run_parser(out, source, sha, form, limits, depth, excluded):
    """Launch either intake caller's parser with only its per-document inputs.

    Keep the worker snapshot separate from the parent's roots and agency rules.
    Process isolation flags do not replace filesystem or network confinement.
    """
    limit = output_limit(limits)
    out = pathlib.Path(out).absolute()
    dest = out / "derived" / sha
    cmd = [
        sys.executable, "-I", "-B", "-X", "utf8", str(pathlib.Path(__file__).resolve()),
        "_worker", "--output", str(out), "--source", os.path.abspath(source),
        "--sha", sha, "--format", form, "--depth", str(depth), "--limits", js(limits),
        "--worker-config", js({"excluded_path_fragments": excluded}),
    ]
    with private_file(dest / "stderr.log") as err:
        try:
            result = subprocess.run(
                cmd, cwd=dest, env={"TMPDIR": str(dest)}, stdin=subprocess.DEVNULL,
                stdout=err, stderr=err, close_fds=True, timeout=limits["seconds"],
            )
        except subprocess.TimeoutExpired:
            return OUTPUT_LIMIT if response_bytes(dest) > limit else "worker_timeout"
    if result.returncode == OUTPUT_LIMIT_EXIT or response_bytes(dest) > limit:
        return OUTPUT_LIMIT
    return f"worker_exit_{result.returncode}" if result.returncode else None


def failed_response(code):
    return dict(
        stage="failed",
        counts={},
        issues=[dict(code=code)],
        children=[],
        children_inventory_complete=False,
        version=VERSION,
        review_status="not_reviewed",
    )


def read_worker_digest(dest, failure, limits):
    if failure:
        return failed_response(failure)
    try:
        with secure_open(dest / "digest.json") as stream:
            length = os.fstat(stream.fileno()).st_size
            if length > output_limit(limits):
                return failed_response(OUTPUT_LIMIT)
            raw = stream.read(length + 1)
        if len(raw) != length:
            raise ValueError
        digest = json.loads(raw)
        if digest["stage"] not in ("complete", "partial", "failed", "unsupported"):
            raise ValueError
        if not isinstance(digest["counts"], dict) or not isinstance(digest["issues"], list):
            raise ValueError
        if any(not isinstance(issue["code"], str) for issue in digest["issues"]):
            raise ValueError
    except FileNotFoundError:
        return failed_response("missing_worker_digest")
    except (KeyError, TypeError, OSError, ValueError, RecursionError):
        return failed_response(OUTPUT_MISMATCH)
    return digest


def checked_artifact(path, expected, limit, *, size=None, retain=False):
    """Read consumed bytes once. Stream files needed only for verification."""
    content = None
    digest = hashlib.sha256()
    with secure_open(path) as stream:
        remaining = os.fstat(stream.fileno()).st_size
        if remaining > limit or (size is not None and remaining != size):
            raise ValueError
        if retain:
            content = stream.read(remaining)
            if len(content) != remaining:
                raise ValueError
            digest.update(content)
        else:
            while remaining:
                block = stream.read(min(1024**2, remaining))
                if not block:
                    raise ValueError
                remaining -= len(block)
                digest.update(block)
        if stream.read(1) or digest.hexdigest() != expected:
            raise ValueError
    return content


def checked_member(out, member, limits, *, retain=False):
    sha, size = member["sha"], member["bytes"]
    if not re.fullmatch("[0-9a-f]{64}", sha) or type(size) is not int or size < 0:
        raise ValueError
    return checked_artifact(out / "blobs" / sha, sha, limits["member_bytes"], size=size, retain=retain)


def checked_worker_artifacts(out, dest, sha, digest, limits, *, has_text=True):
    """Return the verified units after checking every referenced member and projection."""
    if digest["sha256"] != sha:
        raise ValueError
    members = digest["children"]
    if not isinstance(members, list) or len(members) > limits["members"]:
        raise ValueError
    remaining = limits["expanded_bytes"]
    for member in members:
        if not isinstance(member["locator"], dict) or not all(
            isinstance(member[key], str) for key in ("name", "relation", "format")
        ):
            raise ValueError
        remaining -= member["bytes"]
        if remaining < 0:
            raise ValueError
        checked_member(out, member, limits)
    artifacts = digest["artifacts"]
    limit = output_limit(limits)
    if has_text:
        checked_artifact(dest / "text.txt", artifacts["text.txt"], limit)
    return checked_artifact(dest / "units.jsonl", artifacts["units.jsonl"], limit, retain=True)


def read_worker_response(out, sha, failure, limits):
    """Confirm the same worker inventory before either database writes or uploads."""
    dest = out / "derived" / sha
    digest = read_worker_digest(dest, failure, limits)
    if digest["stage"] not in ("complete", "partial"):
        return dict(digest, children=[], children_inventory_complete=False), b""
    try:
        units = checked_worker_artifacts(out, dest, sha, digest, limits)
    except (KeyError, TypeError, ValueError, OSError):
        return failed_response(OUTPUT_MISMATCH), b""
    return digest, units


def extract(db, out, limits, retry=False, selection=None, config=None):
    import resource

    limits = dict(limits, memory_bytes=inherited_limit(resource.RLIMIT_AS, limits["memory_bytes"]))
    config = config if config is not None else load_config(output=str(out))
    levels, inv = active(db)
    if selection is not None and (not re.fullmatch(r"[a-f0-9]{64}", selection) or selection not in levels):
        raise ValueError("--sha must be a known active lowercase SHA-256; invalid/inactive selector rejected")
    run = uuid.uuid4().hex
    started = time.monotonic()
    db.execute(
        "INSERT INTO runs VALUES(?,?,?,?,?,?)",
        (run, now(), None, "extraction", "running", js(dict(limits=limits, selected_sha=selection))),
    )
    db.commit()
    done = 0
    todo = [selection] if selection else list(sorted(levels, key=lambda x: (levels[x], x)))
    queued = set(todo)
    requested = limits
    for sha in todo:
        if sha not in levels:
            continue
        doc = dict(db.execute("SELECT * FROM docs WHERE sha=?", (sha,)).fetchone())
        limits = parser_process_limits(doc["format"], requested)
        prior_digest = json.loads(doc["digest"] or "{}")
        policy = extraction_policy(doc["format"], config)
        previous_policy = prior_digest.get("extraction_policy_sha256")
        invocation_depth = levels[sha]
        budget = extraction_budget(doc["format"], limits, invocation_depth)
        budget_hash = hid(js(budget))
        previous_budget = prior_digest.get("extraction_budget_sha256")
        # Legacy container depth cannot be inferred from today's occurrence graph.
        # Unchanged non-container work can retain its recorded effective limits.
        if previous_budget is None and doc["format"] not in {"zip", "eml"}:
            old_limits = prior_digest.get("effective_limits")
            if isinstance(old_limits, dict) and all(key in old_limits for key in LIMITS):
                previous_budget = hid(js(extraction_budget(doc["format"], old_limits, 0)))
        # Old non-container/non-DOCX parsers are unchanged: keep finished work.
        if previous_policy is None and doc["format"] not in {"zip", "eml", "docx", "xlsx"}:
            previous_policy = policy
        if (
            doc["version"] == VERSION
            and previous_policy == policy
            and previous_budget == budget_hash
            and doc["stage"] not in {"pending", "running"}
            and not retry
        ):
            continue
        sources = db.execute(
            "SELECT o.* FROM occurrences o JOIN seen s ON o.oid=s.oid AND o.sha=s.sha WHERE s.run=? AND o.sha=?",
            (inv, sha),
        ).fetchall()
        blob = out / "blobs" / sha
        src = str(blob) if blob.exists() else next((x["path"] for x in sources if os.path.isfile(x["path"])), str(blob))
        dest = out / "derived" / sha
        attempt = uuid.uuid4().hex
        if dest.exists():
            previous = out / "history" / sha / attempt
            previous.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.rename(dest, previous)
            changed = db.execute(
                "UPDATE extraction_attempts SET artifact_dir=? WHERE sha=? AND artifact_dir=?",
                (str(previous), sha, str(dest)),
            ).rowcount
            if not changed and doc["digest"]:
                prior = json.loads(doc["digest"])
                db.execute(
                    "INSERT INTO extraction_attempts VALUES(?,?,?,?,?,?,?,?,?)",
                    (
                        "legacy-" + attempt,
                        sha,
                        None,
                        None,
                        prior.get("version", doc["version"]),
                        js(prior["effective_limits"]) if "effective_limits" in prior else None,
                        prior.get("stage", doc["stage"]),
                        doc["digest"],
                        str(previous),
                    ),
                )
        dest.mkdir(mode=0o700, parents=True, exist_ok=True)
        db.execute(
            "INSERT INTO extraction_attempts VALUES(?,?,?,?,?,?,?,?,?)",
            (attempt, sha, now(), None, VERSION, js(limits), "running", None, str(dest)),
        )
        db.execute("UPDATE docs SET stage='running' WHERE sha=?", (sha,))
        db.commit()
        failure = run_parser(out, src, sha, doc["format"], limits, levels[sha], config["excluded_path_fragments"])
        digest, units = read_worker_response(out, sha, failure, limits)
        digest["engine_revision"] = ENGINE_REVISION
        digest["extraction_policy_sha256"] = policy
        digest["extraction_budget"] = budget
        digest["extraction_budget_sha256"] = budget_hash
        digest["invocation_depth"] = invocation_depth
        digest["effective_limits"] = dict(limits)
        db.execute("DELETE FROM units WHERE sha=?", (sha,))
        for n, line in enumerate(io.BytesIO(units), 1):
            try:
                u = json.loads(line)
            except ValueError:
                digest["issues"].append(dict(code="truncated_unit", line=n))
                digest["stage"] = "partial"
                digest["children_inventory_complete"] = False
                break
            db.execute(
                "INSERT INTO units VALUES(?,?,?,?,?,?)",
                (sha, n, u["kind"], js(u["locator"]), u["text"], js(u["data"])),
            )
        del units
        reconcile_edges(db, sha, digest, config, doc["version"])
        for c in digest.get("children", []):
            parent = c.get("parent_sha", sha)
            loc = js(c["locator"])
            register(
                db,
                c["sha"],
                c["bytes"],
                c["format"],
                c["name"],
                "container",
                parent,
                c["locator"],
                dict(relation=c["relation"], parent_sha256=parent),
            )
            db.execute(
                "INSERT OR IGNORE INTO preservations VALUES(?,?,?,?)",
                (c["sha"], str(out / "blobs" / c["sha"]), now(), c["bytes"]),
            )
            db.execute("INSERT OR REPLACE INTO edges VALUES(?,?,?,?)", (parent, loc, c["sha"], c["name"]))
        levels, _ = active(db)
        if selection is None:
            for child in sorted(levels, key=lambda x: (levels[x], x)):
                if child not in queued:
                    todo.append(child)
                    queued.add(child)
        atomic(dest / "digest.json", digest)
        for e in digest["issues"]:
            event(db, run, "extraction", e["code"], src, sha, e.get("locator"), e.get("detail", ""))
        db.execute(
            "UPDATE docs SET stage=?,version=?,digest=? WHERE sha=?", (digest["stage"], VERSION, js(digest), sha)
        )
        db.execute(
            "UPDATE extraction_attempts SET finished=?,stage=?,digest=? WHERE id=?",
            (now(), digest["stage"], js(digest), attempt),
        )
        db.commit()
        done += 1
        if done % 25 == 0:
            print(
                js(dict(extracted_this_run=done, discovered=len(todo), seconds=round(time.monotonic() - started, 1))),
                flush=True,
            )
    summary = dict(processed=done, selected_sha=selection, seconds=round(time.monotonic() - started, 3), run_id=run)
    db.execute("UPDATE runs SET finished=?,status='finished',detail=? WHERE id=?", (now(), js(summary), run))
    db.commit()
    report(db, out, config)
    print(js(summary), flush=True)


def report_issue(issue):
    """Present a reason/locator without copying arbitrary parser exception text.

    The digest and attempt artifacts remain the original evidence. Locators are
    evidence coordinates (including archive member names), not error messages.
    """
    result = dict(issue)
    if result.get("detail"):
        result["detail"] = "See preserved extraction evidence for details."
    return result


def report(db, out, config=None):
    config = config if config is not None else load_config()
    levels, inv = active(db)
    docs = {r["sha"]: dict(r) for r in db.execute("SELECT * FROM docs") if r["sha"] in levels}
    paths = collections.defaultdict(list)
    classes = collections.defaultdict(set)
    agents = collections.defaultdict(set)
    stored = {r[0] for r in db.execute("SELECT sha FROM preservations")}
    for r in db.execute(
        "SELECT o.* FROM occurrences o JOIN seen s ON o.oid=s.oid AND o.sha=s.sha WHERE s.run=?", (inv,)
    ):
        if r["sha"] not in levels:
            continue
        paths[r["sha"]].append(r["path"])
        classes[r["sha"]].add(r["class"])
        agents[r["sha"]].update(a for a, pattern in config["agency_patterns"].items() if re.search(pattern, r["path"], re.I))
    physical_classes = collections.Counter(
        "original" if "original" in v else "generated_analysis" if "generated_analysis" in v else "unknown"
        for v in classes.values()
    )
    edges = [dict(r) for r in db.execute("SELECT * FROM edges")]
    for _ in range(LIMITS["depth"] + 1):
        for e in edges:
            if e["parent"] in levels:
                agents[e["child"]].update(agents[e["parent"]])
                classes[e["child"]].update(classes[e["parent"]])
    stages = collections.Counter()
    types = collections.Counter()
    unit_counts = collections.Counter()
    issue_counts = collections.Counter()
    agency_counts = collections.Counter()
    extraction_gaps = []
    with private_file(out / "all-agency-document-queue.jsonl") as q:
        for sha, d in sorted(docs.items()):
            stages[d["stage"]] += 1
            types[d["format"]] += 1
            digest = json.loads(d["digest"] or "{}")
            issues = [report_issue(e) for e in digest.get("issues", [])]
            if d["stage"] != "complete":
                for issue in issues or [{"code": "extraction_not_complete", "locator": None}]:
                    extraction_gaps.append(
                        dict(
                            document_id="sha256:" + sha,
                            sha256=sha,
                            stage=d["stage"],
                            reason=issue["code"],
                            locator=issue.get("locator"),
                            detail=issue.get("detail", ""),
                        )
                    )
            issue_counts.update(e["code"] for e in issues)
            hints = sorted(agents[sha]) or ["UNASSIGNED"]
            agency_counts.update(hints)
            q.write(
                js(
                    dict(
                        document_id="sha256:" + sha,
                        sha256=sha,
                        bytes=d["bytes"],
                        format=d["format"],
                        stage=d["stage"],
                        extraction_version=d["version"],
                        review_status=d["review_status"],
                        storage="preserved" if sha in stored else "indexed_only",
                        blob_path=str(out / "blobs" / sha) if sha in stored else None,
                        name_review_required=any(not pathlib.Path(p).suffix for p in paths[sha])
                        or d["format"] == "unknown",
                        agency_hints=hints,
                        agency_basis="path routing only, not confirmed custodian",
                        classification=sorted(classes[sha]) or ["unknown"],
                        source_paths=paths[sha],
                        parents=[e for e in edges if e["child"] == sha],
                        digest_path=str(out / "derived" / sha / "digest.json") if d["digest"] else None,
                        issues=issues,
                    )
                )
                + "\n"
            )
    for r in db.execute("SELECT sha,kind,count(*) AS n FROM units GROUP BY sha,kind"):
        if r["sha"] in levels:
            unit_counts[r["kind"]] += r["n"]
    with private_file(out / "occurrences.jsonl") as f:
        for r in db.execute("SELECT * FROM occurrences ORDER BY oid,first_seen"):
            f.write(js(dict(r)) + "\n")
    with private_file(out / "events.jsonl") as f:
        for r in db.execute("SELECT * FROM events"):
            f.write(js(dict(r)) + "\n")
    summary = dict(
        version=VERSION,
        inventory_run=inv,
        active_unique_documents=len(docs),
        physical_unique_hashes=db.execute("SELECT count(DISTINCT sha) FROM seen WHERE run=?", (inv,)).fetchone()[0],
        physical_occurrences=db.execute("SELECT count(*) FROM seen WHERE run=?", (inv,)).fetchone()[0],
        stages=dict(stages),
        formats=dict(types),
        units=dict(unit_counts),
        issues=dict(issue_counts),
        agency_hint_counts=dict(agency_counts),
        semantic_reviews_complete=0,
        legal_comparisons_complete=0,
        independent_reviews_complete=0,
        mailbox_coverage="not established; filesystem snapshot only",
        limitations=[
            "Path classifications and agencies are heuristics; prior analyses are leads, not primary proof.",
            "No OCR or visual review performed; text-bearing PDF pages may still contain unread image regions.",
            "CSV values retained without deduplicating rows. Workbook formulas not executed.",
            "Archive limits apply per container and depth; excluded directory descendants are not enumerated.",
            "Historical hashes and receipt metadata retained; physical source bytes are not copied.",
            "No factual, legal-conflict, missing-document or redaction conclusions are auto-approved.",
        ],
    )
    summary.update(
        physical_unique_by_class=dict(physical_classes),
        active_original_hashes=sum("original" in classes[s] for s in docs),
        preserved_active_hashes=sum(s in stored for s in docs),
        indexed_only_active_hashes=sum(s not in stored for s in docs),
        extraction_version_mismatches=sum(d["version"] not in {None, VERSION} for d in docs.values()),
    )
    summary.update(
        physical_unique_hashes=sum(v == 0 for v in levels.values()),
        physical_occurrences=db.execute(
            "SELECT count(*) FROM seen WHERE run=? AND sha NOT IN (SELECT sha FROM scope_exclusions)", (inv,)
        ).fetchone()[0],
        quarantined_hashes=db.execute("SELECT count(DISTINCT sha) FROM scope_exclusions WHERE sha!=''").fetchone()[0],
    )
    summary.update(
        retired_container_edges=db.execute("SELECT count(*) FROM edge_history").fetchone()[0],
        format_history_records=db.execute("SELECT count(*) FROM document_history").fetchone()[0],
        extraction_gaps=extraction_gaps,
    )
    inventory_state = db.execute("SELECT status FROM runs WHERE id=?", (inv,)).fetchone()
    inventory_gaps = [
        dict(reason=r["code"], path=r["path"], sha256=r["sha"] or None)
        for r in db.execute(
            "SELECT * FROM events WHERE run=? AND stage='inventory' AND code IN ('scan_error','root_error')", (inv,)
        )
    ]
    if inventory_state and inventory_state[0] == "running":
        inventory_gaps.append(dict(reason="inventory_interrupted_or_running", path=None, sha256=None))
    summary.update(
        inventory_complete=bool(inventory_state and inventory_state[0] == "complete"), inventory_gaps=inventory_gaps
    )
    issue_counts.update(gap["reason"] for gap in inventory_gaps)
    summary["issues"] = dict(issue_counts)
    summary["limitations"][
        4
    ] = "Content-addressed physical originals and children are preserved read-only from v2 onward; older hash-only history may lack bytes."
    atomic(out / "coverage.json", summary)
    atomic(out / "reports" / ((inv or "none") + "-" + uuid.uuid4().hex + ".json"), summary)
    with private_file(out / "coverage.md") as f:
        f.write("# Flock intake coverage\n\n```json\n" + json.dumps(summary, indent=2) + "\n```\n")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("command", choices=["inventory", "extract", "run", "report", "_worker"])
    p.add_argument("--config", help="explicit private JSON config; CLI roots/output override its paths")
    p.add_argument("--worker-config", help=argparse.SUPPRESS)
    p.add_argument("--output")
    p.add_argument("--root", action="append")
    p.add_argument("--retry", action="store_true")
    p.add_argument("--source")
    p.add_argument(
        "--sha", help="extract: restrict to exactly one known active hash; combine with --retry to re-extract"
    )
    p.add_argument("--format")
    p.add_argument("--depth", type=int, default=0)
    p.add_argument("--limits", default="{}")
    args = p.parse_args()
    if args.worker_config is not None and args.command != "_worker":
        p.error("--worker-config is internal to _worker")
    try:
        config = load_config(args.config, roots=args.root, output=args.output, snapshot=args.worker_config)
        validate_config(config, args.command)
        limits = {**LIMITS, **json.loads(args.limits)}
        output_limit(limits)
    except (OSError, ValueError, TypeError) as error:
        p.error(str(error))
    if args.command == "extract" and args.limits != "{}" and not args.sha:
        p.error("extract limit overrides require --sha for a bounded per-document retry")
    out = pathlib.Path(config["output"])
    os.umask(0o077)
    out.mkdir(parents=True, exist_ok=True)
    if args.command == "_worker":
        try:
            limits = parser_process_limits(args.format, limits, apply=True)
            worker(args.source, args.sha, args.format, out / "derived" / args.sha, out, limits, args.depth, config)
        except OutputLimitError:
            raise SystemExit(OUTPUT_LIMIT_EXIT) from None
        return
    import fcntl

    with (out / "writer.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        db = sqlite3.connect(out / "intake.sqlite")
        db.row_factory = sqlite3.Row
        db.executescript(SCHEMA)
        db.execute("PRAGMA journal_mode=WAL")
        try:
            if args.command in {"inventory", "run"}:
                inventory(db, out, config["roots"], config)
            if args.command in {"extract", "run"}:
                extract(db, out, limits, args.retry, args.sha, config)
            if args.command == "report":
                report(db, out, config)
        finally:
            db.close()


if __name__ == "__main__":
    main()
