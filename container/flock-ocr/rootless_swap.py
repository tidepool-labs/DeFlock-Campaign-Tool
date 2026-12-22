#!/usr/bin/env python3
"""Rootless driver for the OCR container swap (docs/RECORDS-OCR-CONTAINER-ROOTLESS.md).

One script, five swap modes and a prune subcommand:

  --dry-run   Read-only. Runs R1 discovery (docker info/inspect/ps, systemctl
              --user show) and prints every later command without running it.
              Writes nothing, not even the private directory.
  --apply     Executes runbook-rootless.json in order. Any failing step runs
              the rollback path named by its on_fail. Stops at the snapshot
              gate unless snapshot, evidence and restore test all passed.
  --resume    Continues a run held at [A2] (current state differs from the
              snapshot) after the owner reviewed the diff: --accept-a2 SHA256.
  --rollback  Runs the rollback path for the step a held or interrupted run
              stopped at.
  --rehearse  Creates a throwaway container with synthetic volume and bind
              mounts (default 1 GiB), runs the same preflight and [R1]..[A5]
              against it with stand-ins only for the engine build ([B1], [B2],
              [V1], [A4]) and a simulated pause unit, checks the result and
              removes everything it created. CI runs it on rootless Docker.
  prune       List superseded run directories; delete only with --apply.

[R1] ends with a preflight that refuses the run, before anything is stopped,
on each failure an earlier attempt met late: an off-main or stale checkout, a
leftover recipe dist/, an unpinned malformed SQLite database or a stale pin,
overflow-owned entries, a create-only [C2] probe whose settings differ, and
too little free space for S1 + S2/S3 extraction + A2 + a restore. [B1]/[B2]
build in $RUN/build.

No sudo. Data steps run in throwaway helper containers (`docker run --rm`) as
root of the rootless daemon's user namespace, which is the host user plus its
subuid range: exactly the IDs that own the mounted files. Live mounts are
mounted read-only in every helper except the restore of a rollback. Helpers
write only into a fresh run directory below the private directory. Container,
unit, tag and directory names are arguments; none are stored in Git.

Exit codes: 0 done, 1 failed and rolled back, 2 refused before any change,
3 held at [A2] for owner review, 4 rollback failed (everything left stopped).
"""
import argparse
import datetime
import fcntl
import hashlib
import http.client
import importlib.util
import json
import os
import re
import secrets
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path

RECIPE = Path(__file__).resolve().parent
DIST = RECIPE / "dist"
RUNBOOK = RECIPE / "runbook-rootless.json"
LIVE, PRIV, REC = "/live", "/private", "/recipe"
HELPER_LABEL = "deflock.flock-swap.helper=1"
HELPER_CAPS = ("CHOWN", "DAC_OVERRIDE", "FOWNER", "FSETID", "SETFCAP")
TAR = ("tar", "--numeric-owner", "--acls", "--xattrs")
OVERFLOW_ID = "65534"
BUSY = {"active", "activating", "deactivating", "reloading", "refreshing"}
EXIT_OK, EXIT_ROLLED_BACK, EXIT_REFUSED, EXIT_HELD, EXIT_ESCALATE = 0, 1, 2, 3, 4
IGNORED_TOP = {"Id", "Created", "Image", "State", "ResolvConfPath", "HostnamePath", "HostsPath",
               "LogPath", "GraphDriver", "RestartCount", "NetworkSettings", "SizeRw",
               "SizeRootFs", "ExecIDs",
               # Docker API >= 1.48 reports the image's own manifest descriptor (digest =
               # the image ID) on the container: image identity, like "Image".
               "ImageManifestDescriptor"}
# HostConfig booleans the daemon stores as null when a container was created by an
# older daemon or without the field, and as false when the same body is POSTed to a
# newer daemon (seen at C2 on dockerd 29.6, API 1.55: saved null -> created false).
# null and false mean the same thing; treat them as equal when diffing.
HOSTCONFIG_NULL_IS_FALSE = ("OomKillDisable",)
# More HostConfig values the create endpoint stores in a canonical form, from a
# create-only probe against rootless dockerd 29.6.2 / API 1.55 (old image, no
# mounts, network none, never started, removed after inspect; see
# docs/RECORDS-OCR-CONTAINER-ROOTLESS.md "[C2] settings diff"). Each maps both
# sides of the diff to one form; the create body is unchanged. Everything else,
# including MaskedPaths/ReadonlyPaths (null = default masks, [] = none) and
# Config.Entrypoint/Cmd, stays strict.
HOSTCONFIG_EQUIVALENT = {
    "MemorySwappiness": lambda v: None if v == -1 else v,                 # -1 stored as null
    "PidsLimit": lambda v: None if isinstance(v, int) and v <= 0 else v,  # 0, -1 stored as null
    "ConsoleSize": lambda v: [0, 0] if v is None else v,                  # null stored as [0, 0]
    "Mounts": lambda v: v or None,                                        # [] omitted
    "Links": lambda v: v or None,                                         # [] stored as null
    "Tmpfs": lambda v: v or None,                                         # {} omitted
    "Sysctls": lambda v: v or None,                                       # {} omitted
    "StorageOpt": lambda v: v or None,                                    # {} omitted
    "Annotations": lambda v: v or None,                                   # {} omitted
}
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
UNIT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9@_.:-]*")
TAG_RE = re.compile(r"[a-z0-9][a-z0-9._/-]*:[A-Za-z0-9_][A-Za-z0-9_.-]*")
IMAGE_ID_RE = re.compile(r"sha256:[0-9a-f]{64}")
HEX64_RE = re.compile(r"[0-9a-f]{64}")
ATTEMPT_RE = re.compile(r"attempt-(\d{3,})")
MARGIN = 512 << 20  # free-space margin on top of every budget
PROBE_SUFFIX = "-swap-probe"
# HostConfig fields the create-only [C2] probe leaves out: the probe must never
# mount live data. Real [C2] still compares them.
PROBE_STRIPPED = ("Binds", "Mounts", "VolumesFrom")
REHEARSAL_LABEL = "deflock.flock-swap.rehearsal"
REHEARSAL_WHEEL = "flock_swap_rehearsal-0.0.0-py3-none-any.whl"
_MISSING = object()


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, RECIPE / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


snapshot_evidence = _load("flock_ocr_snapshot_evidence", "snapshot_evidence.py")
preflight = _load("flock_ocr_preflight", "preflight.py")
check_runbook = _load("flock_ocr_check_runbook", "check_runbook.py")
prune_runs = _load("flock_ocr_prune_runs", "prune_runs.py")


class StepFailed(Exception):
    """A step failed; the driver takes the step's rollback path."""


class Held(Exception):
    """[A2] found differences that need the owner's review."""


def load_plan(path=RUNBOOK):
    plan = json.loads(Path(path).read_text())
    errors = check_runbook.check(plan)
    if errors:
        raise StepFailed("runbook-rootless.json violates ordering rules: " + "; ".join(errors))
    return plan


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def within(child, parent):
    child, parent = os.path.normpath(child), os.path.normpath(parent)
    return child == parent or child.startswith(parent.rstrip("/") + "/")


# TRUST-MOUNT-PIN-1: the in-container engine a rendered records wrapper runs (CONTAINER_ENGINE_DIR).
CONTAINER_ENGINE_RE = re.compile(r"/workspace(?:/[A-Za-z0-9_][A-Za-z0-9_.-]*)*/engine-([0-9a-f]{7,40})")
RELEASE_COMMIT_LINE_RE = re.compile(r"^RELEASE_COMMIT=['\"]?([0-9a-f]{40})['\"]?$", re.M)
PYTHONPATH_RE = re.compile(r"PYTHONPATH=(\S+)")
# The second form (deploy/records-runtime/release.py): no RELEASE_COMMIT line, and one link that a release moves.
CONTAINER_LINK_RE = re.compile(r"/workspace(?:/[A-Za-z0-9_][A-Za-z0-9_.-]*)*/engine-current")


def wrapper_engine(text, readlink=None):
    """The single in-container engine directory of a rendered run-records.sh, or ValueError.

    A rendered wrapper's ENGINE_DIR is the HOST source tree (records-engine/source-<sha>); it reaches
    PYTHONPATH only as "$ENGINE_DIR". The engine the container runs is the literal PYTHONPATH value of
    the wrapper's `docker exec ... env PYTHONPATH=<dir>` lines. Every literal value must be one and the
    same /workspace/.../engine-<sha> directory, and <sha> must be a prefix of the wrapper's single
    RELEASE_COMMIT: zero values, two distinct values, another shape or another commit refuse.

    A wrapper without a RELEASE_COMMIT line may name /workspace/.../engine-current instead. `readlink`
    reads that link in the container; its text must be exactly engine-<40 hex>, the engine returned here.
    """
    commits = RELEASE_COMMIT_LINE_RE.findall(text)
    values = set()
    for line in text.splitlines():
        if line.lstrip().startswith("#"):
            continue
        for raw in PYTHONPATH_RE.findall(line):
            value = raw.strip("'\"")
            if not value.startswith("$"):  # "$ENGINE_DIR" is the host engine
                values.add(value)
    link = min(values, default="")
    if readlink and len(values) == 1 and "RELEASE_COMMIT=" not in text and CONTAINER_LINK_RE.fullmatch(link):
        target = readlink(link)
        if not re.fullmatch(r"engine-[0-9a-f]{40}", target):
            raise ValueError(f"the wrapper's in-container link {link} does not name one engine-<40 hex> directory")
        return os.path.join(os.path.dirname(link), target)
    if len(commits) != 1:
        raise ValueError("the wrapper has no single 40-hex RELEASE_COMMIT line")
    if not values:
        raise ValueError("the wrapper names no in-container engine (no literal PYTHONPATH value)")
    if len(values) != 1:
        raise ValueError(f"the wrapper names {len(values)} distinct in-container PYTHONPATH values: {sorted(values)}")
    engine = values.pop()
    match = CONTAINER_ENGINE_RE.fullmatch(engine)
    if not match or os.path.normpath(engine) != engine:
        raise ValueError(f"the wrapper's in-container PYTHONPATH {engine!r} is not a /workspace/.../engine-<sha> "
                         "directory")
    if not commits[0].startswith(match.group(1)):
        raise ValueError(f"the wrapper's in-container engine {engine} is not RELEASE_COMMIT {commits[0][:12]}")
    return engine


def overflow_owners(manifest):
    """Paths whose uid or gid is the overflow ID: unmapped in the namespace."""
    return sorted(p for p, e in manifest["entries"].items() if OVERFLOW_ID in e["owner"].split(":"))


def describe_non_archivable(paths, kinds=None):
    """One log fragment naming every excluded special file by path."""
    kinds = kinds or {}
    return ", ".join(f"{p} ({kinds[p]})" if p in kinds else p for p in paths)


# ---- container settings: create body and inspect diff (pure functions) ----

def _own_ids(inspect):
    ident = inspect.get("Id") or ""
    return {ident, ident[:12]}


def _endpoints(inspect):
    nets = (inspect.get("NetworkSettings") or {}).get("Networks") or {}
    own = _own_ids(inspect)
    result = {}
    for name, endpoint in sorted(nets.items()):
        endpoint = endpoint or {}
        entry = {}
        aliases = sorted(a for a in endpoint.get("Aliases") or [] if a not in own)
        if aliases:
            entry["Aliases"] = aliases
        for key in ("IPAMConfig", "Links", "DriverOpts"):
            if endpoint.get(key):
                entry[key] = endpoint[key]
        result[name] = entry
    return result


TRUST_MOUNT = {"Type": "bind", "Source": "/etc/deflock", "Target": "/etc/deflock", "ReadOnly": True}


def trust_mounts(mounts, action):
    """Only the single fixed directory bind may be added/dropped. Conflicts are refused."""
    mounts = json.loads(json.dumps(mounts or []))
    if action not in ("add", "drop"):
        raise StepFailed("invalid trust mount action")
    existing = [m for m in mounts if m.get("Target") == TRUST_MOUNT["Target"]]
    if existing and existing != [TRUST_MOUNT]:
        raise StepFailed("conflicting trust mount")
    if action == "add":
        if not existing:
            mounts.append(dict(TRUST_MOUNT))
    else:
        mounts = [m for m in mounts if m != TRUST_MOUNT]
    return mounts


def _trust_view(before, after, action):
    """Normalize only the authorized mount delta; all other inspect fields stay strict."""
    before, after = json.loads(json.dumps(before)), json.loads(json.dumps(after))
    before.setdefault("HostConfig", {})["Mounts"] = trust_mounts(
        before.get("HostConfig", {}).get("Mounts"), action)
    # Inspect's derived mount includes daemon fields; require the exact source, type, RO and default propagation.
    for view in (before, after):
        matches = [m for m in view.get("Mounts", []) if m.get("Destination") == "/etc/deflock"]
        for m in matches:
            if (m.get("Type"), m.get("Source"), m.get("RW"), m.get("Propagation", "rprivate")) != (
                    "bind", "/etc/deflock", False, "rprivate") or m.get("Mode", "") not in ("", "ro"):
                raise StepFailed("conflicting derived trust mount")
    old = [m for m in before.get("Mounts", []) if m.get("Destination") == "/etc/deflock"]
    new = [m for m in after.get("Mounts", []) if m.get("Destination") == "/etc/deflock"]
    expected = 1 if action == "add" else 0
    if len(new) != expected or len(old) > 1:
        raise StepFailed("trust mount change missing or duplicated")
    for view in (before, after):
        view["Mounts"] = [m for m in view.get("Mounts", []) if m.get("Destination") != "/etc/deflock"]
    return before, after


def create_body(before, new_image_id, trust_mount=None):
    """Engine API create body: the saved settings with only the image changed."""
    body = json.loads(json.dumps(before["Config"]))
    body["Image"] = new_image_id
    host = json.loads(json.dumps(before["HostConfig"]))
    if trust_mount:
        host["Mounts"] = trust_mounts(host.get("Mounts"), trust_mount)
    body["HostConfig"] = host
    mode = host.get("NetworkMode") or ""
    if mode not in ("host", "none") and not mode.startswith("container:"):
        body["NetworkingConfig"] = {"EndpointsConfig": _endpoints(before)}
    return body


def _env_map(values):
    out = {}
    for item in values or []:
        key, sep, value = item.partition("=")
        out[key] = value if sep else None
    return out


def _normalize(inspect):
    data = {k: v for k, v in inspect.items() if k not in IGNORED_TOP}
    config = dict(data.get("Config") or {})
    for key in ("Image", "Env", "Labels"):
        config.pop(key, None)
    data["Config"] = config
    host = dict(data.get("HostConfig") or {})
    for key in HOSTCONFIG_NULL_IS_FALSE:
        if host.get(key) is None:  # absent or null: the daemon's false
            host[key] = False
    for key, canon in HOSTCONFIG_EQUIVALENT.items():
        host[key] = canon(host.get(key))
    data["HostConfig"] = host
    data["Mounts"] = sorted(data.get("Mounts") or [],
                            key=lambda m: (m.get("Destination", ""), m.get("Type", "")))
    data["Networks"] = _endpoints(inspect)
    return data


def default_normalisations(before, after):
    """HostConfig fields stored differently that the two tables above treat as equal (for the log)."""
    left, right = (before.get("HostConfig") or {}), (after.get("HostConfig") or {})
    tables = {**dict.fromkeys(HOSTCONFIG_NULL_IS_FALSE, lambda v: False if v is None else v),
              **HOSTCONFIG_EQUIVALENT}
    return [f"HostConfig.{k}: {json.dumps(left.get(k))} == {json.dumps(right.get(k))}"
            for k, canon in sorted(tables.items())
            if left.get(k) != right.get(k) and canon(left.get(k)) == canon(right.get(k))]


def inspect_diff(before, after, old_image_config, new_image_config, trust_mount=None):
    """Setting names that differ beyond image, ID, creation and state.

    Env and Labels may only gain keys that the new image itself adds (keys the
    old image did not have, with the new image's value); every saved key must
    keep its value.
    """
    diffs = []
    if trust_mount:
        try:
            before, after = _trust_view(before, after, trust_mount)
        except StepFailed:
            return ["trust_mount"]
    a, b = _normalize(before), _normalize(after)
    for key in sorted(set(a) | set(b)):
        left, right = a.get(key), b.get(key)
        if isinstance(left, dict) and isinstance(right, dict) and key in ("Config", "HostConfig"):
            diffs.extend(f"{key}.{sub}" for sub in sorted(set(left) | set(right))
                         if left.get(sub) != right.get(sub))
        elif left != right:
            diffs.append(key)
    for field, convert in (("Env", _env_map), ("Labels", lambda v: dict(v or {}))):
        old = convert((before.get("Config") or {}).get(field))
        new = convert((after.get("Config") or {}).get(field))
        old_image = convert((old_image_config or {}).get(field))
        new_image = convert((new_image_config or {}).get(field))
        diffs.extend(f"Config.{field}.{k}" for k, v in sorted(old.items()) if new.get(k, _MISSING) != v)
        diffs.extend(f"Config.{field}.{k}" for k in sorted(set(new) - set(old))
                     if k in old_image or new_image.get(k, _MISSING) != new[k])
    return diffs


def anonymous_volumes(inspect):
    """Volume mounts not named in Binds or Mounts: a create would make new ones."""
    host = inspect.get("HostConfig") or {}
    named = {b.split(":")[1] for b in host.get("Binds") or [] if b.count(":") >= 1}
    named |= {m.get("Target") for m in host.get("Mounts") or []}
    return sorted(m["Destination"] for m in inspect.get("Mounts") or []
                  if m.get("Type") == "volume" and m.get("Destination") not in named)


def probe_body(before):
    """[C2] create body for the preflight probe: old image, same settings, no mounts."""
    body = create_body(before, before["Image"])
    for key in PROBE_STRIPPED:
        body["HostConfig"].pop(key, None)
    return body


def _probe_view(inspect):
    view = json.loads(json.dumps(inspect))
    view.pop("Name", None)
    view["Mounts"] = []
    host = view.get("HostConfig") or {}
    for key in PROBE_STRIPPED:
        host.pop(key, None)
    view["HostConfig"] = host
    return view


def probe_diff(before, probe, image_config):
    """inspect_diff of the probe against the saved inspect, mounts and name left out."""
    return inspect_diff(_probe_view(before), _probe_view(probe), image_config, image_config)


def space_budget(tar_bytes, largest_extract, sqlite_bytes):
    """Peak private-dir bytes from [S1] to the end of an [RB-C] restore after [A2].

    At that moment the run dir holds the S1 archives and S2 backups, the A2
    archives and backups, and one preserved current-state archive per
    restored mount (worst case: all of them) plus its verify extract. Extracts
    (S2, S3, A2, restore verify) run one mount at a time and are deleted
    before the next, so only the largest counts, once.
    """
    parts = {"s1_archives": tar_bytes, "s2_sqlite_backups": sqlite_bytes,
             "a2_archives": tar_bytes, "a2_sqlite_backups": sqlite_bytes,
             "restore_preservation": tar_bytes, "largest_extract": largest_extract, "margin": MARGIN}
    return parts, sum(parts.values())


# SPACE-RULE-1: the space rule a run is gated on, fixed at [R1] in state.json.
SPACE_RULE_STANDARD = "standard"
SPACE_RULE_SAME_IMAGE_TRUST_ADD = "same-image-trust-add"


def _trust_anchor_mount(item):
    return (item.get("Type"), item.get("Source"), item.get("Destination"), item.get("RW")) == (
        "bind", "/etc/deflock", "/etc/deflock", False)


def space_rule(trust_mount, reuse, before, mounts, excluded):
    """SPACE-RULE-1: which space budget gates this run.

    The smaller rule applies only to a same-image `--trust-mount add` recreate:
    `--reuse-image` names the image the target already runs, and the derived
    mounts are exactly the running container's mounts minus the read-only
    /etc/deflock trust bind (nothing excluded, so every mount is snapshotted).
    Such a recreate changes no image and no data mount, so [A2] can show the
    data unchanged against the S1 manifests without a second archive set.
    Every other run, a `--trust-mount drop` (the R.1 rollback) included, keeps
    the standard 7x rule.
    """
    if trust_mount != "add" or not reuse:
        return SPACE_RULE_STANDARD
    if not before.get("Image") or reuse.get("new_image_id") != before.get("Image"):
        return SPACE_RULE_STANDARD
    if any(item.get("destination") != "/etc/deflock" for item in excluded):
        return SPACE_RULE_STANDARD
    running = sorted((m.get("Type"), os.path.normpath(m.get("Source") or ""), m.get("Destination"), m.get("RW"))
                     for m in before.get("Mounts") or [] if not _trust_anchor_mount(m))
    derived = sorted((m["type"], m["source"], m["destination"], m["rw"]) for m in mounts)
    if not derived or derived != running:
        return SPACE_RULE_STANDARD
    return SPACE_RULE_SAME_IMAGE_TRUST_ADD


def same_image_space_budget(tar_bytes, largest_extract, sqlite_bytes):
    """Peak private-dir bytes for a same-image trust-mount add (SPACE-RULE-1).

    The run keeps one verified backup: the S1 archives (verified by the S2
    integrity check and the S3 fresh restore) and the S2 SQLite backups. The
    S2/S3 extracts run one mount at a time and are deleted, so only the
    largest counts, once. [A2] writes manifests only; an [RB-C] preservation
    is gated again when it is needed (Swap.preserve_current).
    """
    parts = {"s1_archives": tar_bytes, "s2_sqlite_backups": sqlite_bytes,
             "largest_extract": largest_extract, "margin": MARGIN}
    return parts, sum(parts.values())


# ---- side effects (replaced by a fake in tests) ----

class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, path, timeout=120):
        super().__init__("localhost", timeout=timeout)
        self._path = path

    def connect(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._path)
        self.sock = sock


class System:
    """Real commands, Engine API, process scan, clock and disk space."""

    def run(self, argv, timeout):
        try:
            result = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
        except subprocess.TimeoutExpired:
            return 124, "", f"timed out after {timeout}s"
        except OSError as error:
            return 127, "", str(error)
        return result.returncode, result.stdout, result.stderr

    def _socket_path(self):
        host = os.environ.get("DOCKER_HOST", "")
        if not host:
            code, out, _ = self.run(["docker", "context", "inspect", "--format",
                                     "{{.Endpoints.docker.Host}}"], 30)
            host = out.strip() if code == 0 else ""
        if not host.startswith("unix://"):
            raise StepFailed("the Docker endpoint is not a local unix socket")
        return host[len("unix://"):]

    def docker_api(self, method, path, body):
        connection = _UnixConnection(self._socket_path())
        try:
            connection.request(method, path, body=json.dumps(body),
                               headers={"Content-Type": "application/json"})
            response = connection.getresponse()
            raw = response.read().decode("utf-8", "replace")
        finally:
            connection.close()
        try:
            return response.status, json.loads(raw) if raw else {}
        except ValueError:
            return response.status, {"message": raw[:400]}

    def open_files_under(self, roots):
        """Own-user processes with a cwd, root or open file under a source.

        Processes of other host users are not visible without privilege; the
        container check in confirm_quiescent is the primary control.
        """
        uid, me, hits = os.getuid(), os.getpid(), []
        for entry in os.scandir("/proc"):
            if not entry.name.isdigit() or int(entry.name) == me:
                continue
            base = f"/proc/{entry.name}"
            try:
                if os.stat(base).st_uid != uid:
                    continue
                links = [os.readlink(f"{base}/{n}") for n in ("cwd",)]
                links += [os.readlink(f"{base}/fd/{fd}") for fd in os.listdir(f"{base}/fd")]
            except OSError:
                continue
            for link in links:
                if any(within(link, root) for root in roots):
                    try:
                        comm = Path(f"{base}/comm").read_text().strip()
                    except OSError:
                        comm = "?"
                    hits.append(f"pid {entry.name} ({comm})")
                    break
        return hits

    def sleep(self, seconds):
        time.sleep(seconds)

    def now(self):
        return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def disk_free(self, path):
        return shutil.disk_usage(path).free


# ---- the driver ----

class Swap:
    def __init__(self, args, system=None, plan=None, out=None):
        self.args = args
        self.system = system or System()
        self.plan = plan or load_plan()
        self.out = out or sys.stdout
        self.dry = args.mode == "dry-run"
        self.state = {}
        self.before = None
        self.rbc_differs = []
        self.lock_handle = None
        self.pins = json.loads((RECIPE / "pins.json").read_text())
        self.main_impl = {"R1": self.r1_record, "Q1": self.q1_pause, "Q2": self.q2_stop,
                          "S1": self.s1_snapshot, "S2": self.s2_evidence, "S3": self.s3_restore_test,
                          "G1": self.g1_gate, "B1": self.b1_wheel, "B2": self.b2_image,
                          "V1": self.v1_verify_image, "C1": self.c1_rename, "C2": self.c2_create,
                          "C3": self.c3_start, "A1": self.a1_requiesce, "A2": self.a2_accept_data,
                          "A3": self.a3_restart, "A4": self.a4_reverify, "A5": self.release_writers}
        self.rollback_impl = {"confirm_stopped": self.rb_confirm_stopped,
                              "validate_data": self.rb_validate_data,
                              "start_old": self.rb_start_old,
                              "release_writers": lambda path: self.release_writers(),
                              "rename_old_back": self.rb_rename_old_back,
                              "stop_all_mount_users": self.rb_stop_all,
                              "set_aside_new": self.rb_set_aside_new,
                              "compare_data": self.rb_compare_data,
                              "restore": self.rb_restore}

    # -- output and commands --

    def log(self, message):
        print(message, file=self.out, flush=True)

    def sh(self, argv, effect=False, timeout=600, check=True):
        """Run argv. In dry-run, commands with an effect are printed, not run."""
        argv = [str(a) for a in argv]
        if self.dry and effect:
            self.log("    would run: " + shlex.join(argv))
            return 0, "", ""
        code, out, err = self.system.run(argv, timeout)
        if effect:
            self.log("    ran: " + shlex.join(argv) + f"  -> exit {code}")
        if check and code != 0:
            raise StepFailed(f"{shlex.join(argv[:4])} ... exit {code}: {(err or out).strip()[-400:]}")
        return code, out, err

    def fail(self, message):
        raise StepFailed(message)

    @property
    def run_dir(self):
        return Path(self.state["run_dir"])

    @property
    def build_dir(self):
        """[B1]/[B2] build context: requirements.lock, .dockerignore and dist/ inside $RUN."""
        return Path(self.state["run_dir"]) / "build"

    def mkdir(self, rel):
        if self.dry:
            return
        path = self.run_dir / rel
        path.mkdir(parents=True, exist_ok=True, mode=0o700)

    def write_json(self, rel, data):
        if self.dry:
            self.log(f"    would write $RUN/{rel}")
            return
        path = self.run_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n")

    def read_json(self, rel):
        return json.loads((self.run_dir / rel).read_text())

    def save_state(self):
        if self.dry or "run_dir" not in self.state:
            return
        tmp = self.run_dir / "state.json.tmp"
        tmp.write_text(json.dumps(self.state, indent=1, sort_keys=True) + "\n")
        os.replace(tmp, self.run_dir / "state.json")

    # -- docker helpers --

    def inspect(self, ref, effect=False):
        code, out, _ = self.sh(["docker", "inspect", "--type", "container", ref], effect=effect, check=False)
        if self.dry and effect:
            return None
        if code != 0:
            return None
        return json.loads(out)[0]

    def image_inspect(self, ref):
        code, out, _ = self.sh(["docker", "image", "inspect", ref], check=False)
        if code != 0:
            self.fail(f"cannot inspect image {ref}")
        return json.loads(out)[0]

    def image_config(self, ref):
        return self.image_inspect(ref).get("Config") or {}

    def image_id(self, ref):
        """The image ID a tag resolves to now, or None when it does not exist."""
        code, out, _ = self.sh(["docker", "image", "inspect", "--format", "{{.Id}}", ref], check=False)
        return out.strip() if code == 0 else None

    def mount_users(self):
        """Every container (any state) whose mounts overlap a snapshotted mount."""
        code, out, err = self.sh(["docker", "ps", "-aq", "--no-trunc"])
        ids = out.split()
        if not ids:
            return []
        code, out, err = self.sh(["docker", "inspect", "--type", "container", *ids])
        users = []
        for info in json.loads(out):
            if any(self._overlaps(m, mine) for m in info.get("Mounts") or [] for mine in self.state["mounts"]):
                users.append(info)
        return users

    @staticmethod
    def _overlaps(theirs, mine):
        if theirs.get("Type") == "volume" and mine["type"] == "volume" and theirs.get("Name") == mine["name"]:
            return True
        source = theirs.get("Source") or ""
        return bool(source) and (within(source, mine["source"]) or within(mine["source"], source))

    def helper(self, command, live="ro", only=None, timeout=None, check=True):
        """Run command in a throwaway helper as namespace root.

        /private is this run's directory, /recipe is this directory read-only,
        /live/<label> are the snapshotted mounts (read-only unless live='rw').
        """
        argv = ["docker", "run", "--rm", "--network", "none", "--user", "0:0",
                "--security-opt", "no-new-privileges", "--cap-drop", "ALL"]
        for cap in HELPER_CAPS:
            argv += ["--cap-add", cap]
        argv += ["--label", HELPER_LABEL,
                 "--mount", f"type=bind,src={self.state['run_dir']},dst={PRIV}",
                 "--mount", f"type=bind,src={RECIPE},dst={REC},readonly"]
        if live:
            for mount in self.state["mounts"]:
                if only is None or mount["label"] in only:
                    argv += ["--mount", self._mount_arg(mount, readonly=live == "ro")]
        argv += ["--entrypoint", command[0], self.state["helper_image"], *command[1:]]
        return self.sh(argv, effect=True, timeout=timeout or self.args.helper_timeout, check=check)

    @staticmethod
    def _mount_arg(mount, readonly):
        if mount["type"] == "volume":
            spec = f"type=volume,src={mount['name']},dst={LIVE}/{mount['label']},volume-nocopy"
        else:
            spec = f"type=bind,src={mount['source']},dst={LIVE}/{mount['label']}"
        return spec + (",readonly" if readonly else "")

    def evidence_cmd(self, *args):
        return ["python3", "-B", "-I", f"{REC}/snapshot_evidence.py", *args]

    def live_manifest(self, label):
        _, out, _ = self.helper(self.evidence_cmd("manifest", f"{LIVE}/{label}"), only=[label])
        return None if self.dry else json.loads(out)

    def private_manifest(self, rel):
        _, out, _ = self.helper(self.evidence_cmd("manifest", f"{PRIV}/{rel}"), live=None)
        return None if self.dry else json.loads(out)

    def require_equal(self, left, right, what):
        """Archivable entries must be equal; special files are named, not compared.

        GNU tar cannot archive a socket (and the helper cannot recreate a
        device), so a restored tree never holds them. They are excluded from
        the equality check and listed by path in the log; any regular file,
        directory or symlink difference still fails.
        """
        if self.dry:
            return
        diff, excluded = self.compare(left, right)
        if diff:
            shown = ", ".join(diff[:5]) + (", ..." if len(diff) > 5 else "")
            self.fail(f"{what}: {len(diff)} difference(s): {shown}")
        self.log(f"    {what}: manifests equal")
        if excluded:
            self.log(f"    {what}: {len(excluded)} non-archivable special file(s) excluded from the "
                     f"comparison: {describe_non_archivable(excluded)}")

    @staticmethod
    def compare(left, right):
        """(differing archivable paths, excluded special-file paths)."""
        return snapshot_evidence.compare_archivable(left, right)

    # -- quiescence --

    def unit_state(self, unit):
        code, out, _ = self.sh(["systemctl", "--user", "show", "--property=LoadState,ActiveState", unit],
                               check=False)
        values = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
        return values.get("LoadState", "unknown"), values.get("ActiveState", "unknown")

    def stop_pause_units(self):
        for base in self.state["pause_units"]:
            self.sh(["systemctl", "--user", "stop", f"{base}.timer"], effect=True)
            if not self.dry:
                waited = 0
                while self.unit_state(f"{base}.service")[1] in BUSY:
                    if waited >= self.args.mail_wait:
                        self.fail(f"{base}.service still running after {waited}s; not interrupting it")
                    self.system.sleep(5)
                    waited += 5
            self.sh(["systemctl", "--user", "stop", f"{base}.service"], effect=True)

    def confirm_quiescent(self):
        if self.dry:
            self.log("    would confirm: no container using the mounts is running, pause units inactive,"
                     " no own process has a file open under a mount source")
            return
        running = [c["Name"].lstrip("/") for c in self.mount_users() if c["State"]["Running"]]
        if running:
            self.fail(f"mount users still running: {running}")
        for base in self.state["pause_units"]:
            for unit in (f"{base}.timer", f"{base}.service"):
                if self.unit_state(unit)[1] in BUSY:
                    self.fail(f"{unit} is not stopped")
        hits = self.system.open_files_under([m["source"] for m in self.state["mounts"]])
        if hits:
            self.fail(f"host processes still use a mount source: {hits}")
        self.log("    quiescent: no mount user running, pause units stopped, no open files")

    def stop_users(self):
        for info in self.mount_users():
            if info["State"]["Running"]:
                self.sh(["docker", "stop", "--time", str(self.args.stop_timeout), info["Id"]], effect=True)
            else:
                self.log(f"    already stopped: {info['Name'].lstrip('/')}")

    def wait_running(self, name, expect_id):
        if self.dry:
            return
        info = None
        for _ in range(6):
            info = self.inspect(name)
            if info and info["State"]["Running"]:
                break
            self.system.sleep(5)
        if not info or info["Id"] != expect_id:
            self.fail(f"{name} is not the expected container")
        restarts = info.get("RestartCount", 0)
        self.system.sleep(5)
        info = self.inspect(name)
        if not info["State"]["Running"] or info.get("RestartCount", 0) != restarts:
            self.fail(f"{name} did not stay running")
        waited = 0
        while (info["State"].get("Health") or {}).get("Status") == "starting":
            if waited >= self.args.health_wait:
                break
            self.system.sleep(5)
            waited += 5
            info = self.inspect(name)
        health = (info["State"].get("Health") or {}).get("Status")
        if health not in (None, "healthy"):
            self.fail(f"{name} health is {health}")
        self.log(f"    running: {name}" + (f" ({health})" if health else ""))

    # -- archive, evidence and restore test (shared by S1-S3 and A2) --

    def snapshot_mounts(self, prefix):
        """Baseline manifests, space check, raw archives; no database opened."""
        baselines, total = {}, 0
        for mount in self.state["mounts"]:
            label = mount["label"]
            baseline = self.live_manifest(label)
            self.write_json(f"{prefix}/{label}.baseline.json", baseline)
            if baseline is not None:
                special = snapshot_evidence.non_archivable(baseline)
                self.state.setdefault("non_archivable", {}).setdefault(prefix, {})[label] = special
                if special:
                    self.log(f"    {label}: {len(special)} non-archivable special file(s), recorded in the "
                             "manifest but not restored from the archive; excluded from every "
                             f"equality check: {describe_non_archivable(sorted(special), special)}")
                unmapped = overflow_owners(baseline)
                if unmapped:
                    self.fail(f"{label}: {len(unmapped)} entr(y/ies) owned by an ID outside the "
                              "rootless namespace (overflow 65534); a rootless archive cannot preserve them")
                # Round file payloads to filesystem blocks and allow tar/PAX
                # headers, directory entries and metadata per manifest entry.
                total += snapshot_evidence.copy_estimate(baseline["entries"])
            baselines[label] = baseline
        if not self.dry:
            estimates = [snapshot_evidence.space_estimate(b["entries"]) for b in baselines.values()]
            tar = sum(e["tar_bytes"] for e in estimates)
            same_image = self.state.get("space_rule") == SPACE_RULE_SAME_IMAGE_TRUST_ADD
            if same_image and prefix == "s1":
                # SPACE-RULE-1: the same rule as the preflight, on the fresh baselines.
                # [A2] of such a run writes no archives (a2_accept_data).
                sqlite = int((self.state.get("preflight") or {}).get("sqlite_bytes", 0))
                copies, (_, need) = {"s1_evidence": 1, "scratch_extract": 1}, same_image_space_budget(
                    tar, max(e["extract_bytes"] for e in estimates), sqlite)
                format_need = need
            else:
                # S1 and A2 each retain an archive plus SQLite backups (2 copies).
                # One evidence/restore-test extract can remain after a failure;
                # rollback then needs a current-state archive and its verify extract.
                # At A2, S1 is already on disk, so only budget remaining allocations.
                copies = {"s1_evidence": 2 if prefix == "s1" else 0,
                          "a2_evidence": 2, "scratch_extract": 1, "rollback_preservation": 2}
                need = sum(copies.values()) * total + (512 << 20)
                # Keep main's format-aware tar/extract floor as well: small mounts
                # still need tar record padding even when the copy estimate is tiny.
                if prefix == "s1":
                    sqlite = int((self.state.get("preflight") or {}).get("sqlite_bytes", 0))
                    _, format_need = space_budget(tar, max(e["extract_bytes"] for e in estimates), sqlite)
                else:
                    format_need = tar + MARGIN
                need = max(need, format_need)
            free = self.system.disk_free(self.run_dir)
            self.write_json(f"{prefix}/space-budget.json", {
                "format_budget_bytes": format_need, "space_rule": self.state.get("space_rule", SPACE_RULE_STANDARD),
                "estimated_copy_bytes": total, "copies": copies, "reserve_bytes": 512 << 20,
                "required_free_bytes": need, "available_bytes": free})
            self.log(f"    {prefix} space budget: " + (
                f"space rule {SPACE_RULE_SAME_IMAGE_TRUST_ADD}: S1 archives {tar} + S2 backups + largest extract "
                "+ 512 MiB reserve" if same_image and prefix == "s1" else
                f"{copies}, {total} bytes/copy + 512 MiB reserve") + f"; needs {need}, available {free}")
            if free < need:
                self.fail(f"private dir has {free} bytes free, needs {need}")
        else:
            self.log(f"    would budget {'S1 + ' if prefix == 's1' else ''}A2 archives/backups, "
                     "scratch extract and rollback preservation/verify together + 512 MiB")
        self.mkdir(prefix)
        for mount in self.state["mounts"]:
            label = mount["label"]
            self.helper([*TAR, "-cpf", f"{PRIV}/{prefix}/{label}.tar", "-C", f"{LIVE}/{label}", "."],
                        only=[label])
            after = self.live_manifest(label)
            self.write_json(f"{prefix}/{label}.after-tar.json", after)
            self.require_equal(baselines[label], after, f"{label} live after tar vs baseline")
        return baselines

    def accepted_per_mount(self, baselines):
        """Assign each --accept-malformed-sqlite pin to the mount(s) holding it.

        A pin applies to a mount only if that mount's baseline manifest has a
        regular file at RELPATH whose SHA-256 equals the pin. A pin that no
        snapshotted mount holds at that hash fails the step: the owner's
        evidence no longer describes the data.
        """
        accepted = self.state.get("accepted_malformed_sqlite") or {}
        per_mount = {m["label"]: {} for m in self.state["mounts"]}
        if self.dry:
            for rel, digest in sorted(accepted.items()):
                self.log(f"    would exempt from the SQLite integrity requirement only: {rel} (sha256 {digest})")
            return per_mount
        for rel, digest in sorted(accepted.items()):
            hits = [label for label in per_mount
                    if (baselines[label]["entries"].get(rel) or {}).get("type") == "f"
                    and baselines[label]["entries"][rel].get("sha256") == digest]
            if not hits:
                self.fail(f"--accept-malformed-sqlite {rel}: no snapshotted mount holds that path "
                          "with the pinned sha256")
            for label in hits:
                per_mount[label][rel] = digest
        return per_mount

    def sqlite_evidence(self, archives, prefix, baselines):
        """SQLite backup + integrity_check on an isolated extract of each archive.

        Returns (backups, accepted): backup hashes by "label/rel", and the
        hash-pinned malformed databases that were exempted, by "label/rel".
        """
        backups, accepted = {}, {}
        per_mount = self.accepted_per_mount(baselines)
        live_args = [x for m in self.state["mounts"] for x in ("--live", f"{LIVE}/{m['label']}")]
        for mount in self.state["mounts"]:
            label = mount["label"]
            inspect_rel = f"{prefix}/inspect/{label}"
            pins = per_mount[label]
            pin_args = [x for rel, digest in sorted(pins.items())
                        for x in ("--accept-malformed", f"{rel}={digest}")]
            self.mkdir(inspect_rel)
            self.helper([*TAR, "-xpf", f"{PRIV}/{archives}/{label}.tar", "-C", f"{PRIV}/{inspect_rel}"],
                        live=None)
            code, out, err = self.helper(self.evidence_cmd(
                "sqlite-evidence", f"{PRIV}/{inspect_rel}", "--out", f"{PRIV}/{prefix}/sqlite/{label}",
                *live_args, *pin_args), check=False)
            if not self.dry:
                if code != 0:
                    failure = f"{prefix}/{label}.sqlite-evidence-failure.json"
                    self.write_json(failure, {"exit": code, "stderr": err.splitlines()})
                    self.fail(f"{label}: sqlite-evidence exit {code}: {err.strip()[-300:]} "
                              f"(every failure: $RUN/{failure})")
                report = json.loads(out)
                files = sum(e["type"] == "f" for e in baselines[label]["entries"].values())
                if report.get("ok") is not True or report.get("files_inspected") != files:
                    self.fail(f"{label}: sqlite-evidence not ok or inspected "
                              f"{report.get('files_inspected')} of {files} files")
                exempted = {}
                for rel, item in report["databases"].items():
                    if item.get("accepted_malformed"):
                        if pins.get(rel) != item.get("sha256"):
                            self.fail(f"{label}: sqlite-evidence exempted a database that was not pinned")
                        exempted[rel] = item["sha256"]
                        continue
                    backup = self.run_dir / prefix / "sqlite" / label / (rel + ".backup")
                    actual = sha256_file(backup)
                    if actual != item["backup_sha256"]:
                        self.fail(f"{label}: backup hash mismatch for a database")
                    backups[f"{label}/{rel}"] = actual
                if exempted != pins:
                    self.fail(f"{label}: pinned malformed database(s) not reported as exempted: "
                              f"{sorted(set(pins) - set(exempted))}")
                accepted.update({f"{label}/{rel}": digest for rel, digest in exempted.items()})
                self.write_json(f"{prefix}/{label}.sqlite-evidence.json", report)
                self.log(f"    {label}: {len(report['databases']) - len(exempted)} database(s) integrity ok, "
                         f"{len(exempted)} hash-pinned malformed exempted, {files} files inspected")
            self.helper(["rm", "-rf", "--one-file-system", f"{PRIV}/{inspect_rel}"], live=None)
        return backups, accepted

    def restore_test(self, archives, prefix, baselines):
        """Fresh extract equals the baseline; the live mount still equals it."""
        for mount in self.state["mounts"]:
            label = mount["label"]
            rel = f"{prefix}/restore-test/{label}"
            self.mkdir(rel)
            self.helper([*TAR, "-xpf", f"{PRIV}/{archives}/{label}.tar", "-C", f"{PRIV}/{rel}"], live=None)
            restored = self.private_manifest(rel)
            self.write_json(f"{prefix}/{label}.restored.json", restored)
            self.require_equal(baselines[label], restored, f"{label} fresh restore vs baseline")
            live = self.live_manifest(label)
            self.write_json(f"{prefix}/{label}.live-after.json", live)
            self.require_equal(baselines[label], live, f"{label} live vs baseline")
            self.helper(["rm", "-rf", "--one-file-system", f"{PRIV}/{rel}"], live=None)

    def baseline(self, label):
        return self.read_json(f"s1/{label}.baseline.json")

    def gate_ok(self):
        if self.dry:
            return True
        path = self.run_dir / "snapshot-receipt.json"
        return path.is_file() and json.loads(path.read_text()).get("snapshot_ok") is True

    def require_gate(self):
        if not self.gate_ok():
            self.fail("snapshot gate not passed: snapshot-receipt.json lacks snapshot_ok true")

    # -- main steps --

    def check_private(self):
        private = Path(os.path.expanduser(self.args.private))
        if not private.is_absolute():
            self.fail("--private must be an absolute path")
        for parent in (private, *private.parents):
            if (parent / ".git").exists():
                self.fail("--private is inside a Git checkout")
        stamp = re.sub(r"[^0-9TZ]", "", self.system.now())
        self.state["private"] = str(private)
        self.state["run_dir"] = str(private / f"run-{stamp}")
        if not private.exists():
            if self.dry:
                self.log(f"    would create {private} (mode 0700)")
                return
            private.mkdir(parents=True, mode=0o700)
        info = os.lstat(private)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            self.fail("--private must be a real directory owned by this user")
        if stat.S_IMODE(info.st_mode) != 0o700:
            if self.dry:
                self.log("    would chmod 0700 the private directory")
            else:
                os.chmod(private, 0o700)
        if self.dry:
            return
        self.lock_handle = _lock(private)
        os.mkdir(self.run_dir, mode=0o700)
        os.chmod(self.run_dir, 0o700)

    def derive_mounts(self, before):
        if anonymous_volumes(before):
            self.fail(f"anonymous volume(s) at {anonymous_volumes(before)}: a recreate would not keep them")
        for mount in (before.get("HostConfig") or {}).get("Mounts") or []:
            if (mount.get("VolumeOptions") or {}).get("Subpath"):
                self.fail("volume subpath mounts are not supported by this driver")
        mounts, excluded = [], []
        for item in sorted(before.get("Mounts") or [], key=lambda m: m["Destination"]):
            kind = item.get("Type")
            if (kind, item.get("Source"), item.get("Destination"), item.get("RW")) == (
                    "bind", "/etc/deflock", "/etc/deflock", False):
                excluded.append({"type": kind, "destination": "/etc/deflock", "reason": "external read-only trust anchor"})
                continue
            if kind == "tmpfs":
                excluded.append({"type": kind, "destination": item["Destination"], "reason": "not persistent"})
                continue
            if kind not in ("volume", "bind"):
                self.fail(f"unsupported mount type {kind!r}")
            for value in (item.get("Name") or "", item.get("Source") or ""):
                if any(ch in value for ch in ',"\n'):
                    self.fail("a mount name or source contains a comma, quote or newline")
            if not item.get("Source"):
                self.fail("a mount has no source")
            if kind == "bind":
                try:
                    mode = os.stat(item["Source"]).st_mode
                except OSError as error:
                    self.fail(f"cannot classify a bind source: {error.strerror}")
                if stat.S_ISSOCK(mode):
                    excluded.append({"type": "bind-socket", "destination": item["Destination"],
                                     "reason": "socket, not data"})
                    continue
                if not stat.S_ISDIR(mode):
                    self.fail(f"bind source for {item['Destination']} is not a directory; "
                              "file binds are not supported by this driver")
            mounts.append({"label": f"m{len(mounts):02d}", "type": kind, "name": item.get("Name"),
                           "source": os.path.normpath(item["Source"]), "destination": item["Destination"],
                           "rw": item.get("RW")})
        for i, a in enumerate(mounts):
            for b in mounts[i + 1:]:
                if within(a["source"], b["source"]) or within(b["source"], a["source"]):
                    self.fail(f"mount sources of {a['label']} and {b['label']} overlap")
        if not mounts:
            self.fail("the container has no persistent mounts to snapshot")
        return mounts, excluded

    def preflight_trust(self, before):
        action = self.state.get("trust_mount")
        if not action:
            return
        # Validate create delta before Q1 even on drop. Never interpret Binds as authority.
        create_body(before, before["Image"], action)
        if any(b.split(":")[1] == "/etc/deflock" for b in before.get("HostConfig", {}).get("Binds") or []
               if ":" in b):
            self.fail("trust path already configured in Binds")
        if action != "add":
            return
        engine_approval = _load("flock_trust_approval", "../../campaign_tool/approval.py")
        try:
            # Force the unchanged HOST rule, not the namespace dispatcher.
            engine_approval._require_root_host(engine_approval.TRUSTED_SIGNERS)
        except (OSError, engine_approval.ApprovalError):
            self.fail("host approval anchor unavailable")
        try:
            text = Path(self.state["records_wrapper"]).read_text()
        except (OSError, UnicodeDecodeError) as error:
            self.fail(f"cannot read the records wrapper: {error}")
        try:
            engine = wrapper_engine(text, self.container_link)
        except ValueError as error:
            self.fail(f"cannot identify the wrapper's single engine pin: {error}")
        self.state["engine_dir"] = engine
        self.log(f"    records wrapper in-container engine: {engine}")
        self.check_anchor_engine(engine)

    def check_engine_mount(self, mounts, excluded):
        """The recreate keeps only snapshotted mounts: the engine's whole work tree must live on them.

        The work tree is the engine's parent (/workspace/<name>/work), which also holds pylib-pillow,
        records-project and sandbox. Both the work directory and the engine must sit on a snapshotted
        mount (the deepest mount covering each path), and no excluded mount may lie inside the work
        tree: a retained engine submount must not mask an excluded work mount, and vice versa.
        """
        engine = self.state.get("engine_dir")
        if not engine:
            return
        work = os.path.dirname(engine)
        for path, what in ((work, "work tree"), (engine, "engine")):
            holders = [(len(os.path.normpath(m["destination"])), m in mounts, m) for m in mounts + excluded
                       if within(path, m["destination"])]
            if not holders:
                self.fail(f"the wrapper's {what} {path} is on no mount of the container; a recreate would lose it")
            _, kept, holder = max(holders, key=lambda h: h[0])
            if not kept:
                self.fail(f"the mount holding the wrapper's {what} {path} ({holder['type']}:{holder['destination']}) "
                          f"is not snapshotted ({holder['reason']}); a recreate would lose it")
            self.log(f"    {what} {path} is on snapshotted mount {holder['label']}={holder['destination']}")
        for item in excluded:
            if within(item["destination"], work):
                self.fail(f"excluded mount {item['type']}:{item['destination']} lies inside the wrapper's work tree "
                          f"{work} ({item['reason']}); a recreate would lose it")

    def container_link(self, path):
        """The text of a link as the container's user reads it; empty when it is none."""
        code, out, _ = self.sh(["docker", "exec", "-u", "coder", self.state["container"], "readlink", path], check=False)
        return out.removesuffix("\n") if code == 0 else ""

    def check_anchor_engine(self, engine):
        code, out, _ = self.sh(["docker", "exec", "-u", "coder", "-w", engine, self.state["container"],
                                "/opt/campaign-tool/venv/bin/python", "-B", "-m", "campaign_tool.approval",
                                "--anchor-status"], check=False)
        if code != 0 or not out.startswith("anchor "):
            self.fail("pinned engine is not DEFERRED-capable (anchor-status)")

    def check_reuse(self, before, tag_id):
        """Validate --reuse-image: an earlier run built and V1-verified this tag on this base image."""
        args = self.args
        prev_dir = Path(os.path.expanduser(args.reuse_image)).resolve()
        if prev_dir.parent != Path(self.state["private"]).resolve():
            self.fail("--reuse-image must be a run directory directly under --private")
        if str(prev_dir) == str(Path(self.state["run_dir"]).resolve()):
            self.fail("--reuse-image must name an earlier run")
        try:
            prev = json.loads((prev_dir / "state.json").read_text())
        except (OSError, ValueError) as error:
            raise StepFailed(f"--reuse-image: cannot read {prev_dir}/state.json: {error}") from error
        if Path(str(prev.get("run_dir", ""))).resolve() != prev_dir:
            self.fail("--reuse-image: state.json belongs to another run directory")
        image, wheel = str(prev.get("new_image_id", "")), str(prev.get("wheel_sha256", ""))
        if prev.get("new_tag") != args.new_tag:
            self.fail(f"--reuse-image: that run built {prev.get('new_tag')!r}, not --new-tag {args.new_tag}")
        if "V1" not in (prev.get("done") or []):
            self.fail("--reuse-image: that run did not pass [V1]")
        if not IMAGE_ID_RE.fullmatch(image) or not HEX64_RE.fullmatch(wheel):
            self.fail("--reuse-image: that run recorded no valid image ID and wheel sha256")
        same_image = bool(getattr(args, "trust_mount", None)) and image == before["Image"]
        if not same_image and prev.get("old_image") != before["Image"]:
            self.fail("--reuse-image: that image was built on another base image than the target's")
        if tag_id != image:
            self.fail(f"--reuse-image: {args.new_tag} resolves to {tag_id}, not the recorded {image}")
        old_layers = (self.image_inspect(before["Image"]).get("RootFS") or {}).get("Layers") or []
        new_layers = (self.image_inspect(image).get("RootFS") or {}).get("Layers") or []
        if not same_image and (not old_layers or len(new_layers) <= len(old_layers) or new_layers[:len(old_layers)] != old_layers):
            self.fail("--reuse-image: the image's layers do not extend the target's image layers")
        return {"run_dir": str(prev_dir), "new_image_id": image, "wheel_sha256": wheel}

    @property
    def retained_name(self):
        # Existing receipts predate the label and always used -pre-ocr.
        return f"{self.state['container']}-pre-{self.state.get('retained_label', 'ocr')}"

    def r1_record(self):
        args, st = self.args, self.state
        st.update({"container": args.container, "pause_units": list(args.pause_unit),
                   "new_tag": args.new_tag, "build_python": args.build_python,
                   "accepted_malformed_sqlite": dict(args.accepted_malformed_sqlite),
                   "done": [], "phase": "running", "trust_mount": getattr(args, "trust_mount", None),
                   "records_wrapper": getattr(args, "records_wrapper", None)})
        _, out, _ = self.sh(["docker", "info", "--format", "{{json .SecurityOptions}}"], check=False)
        if "name=rootless" not in out:
            self.fail("the Docker daemon is not rootless; this driver needs rootless Docker")
        for value in (str(RECIPE),):
            if "," in value:
                self.fail("the recipe path contains a comma")
        self.check_private()
        if "," in st["run_dir"]:
            self.fail("the private path contains a comma")
        before = self.inspect(args.container)
        if before is None:
            self.fail(f"container {args.container} not found")
        self.before = before
        self.preflight_trust(before)
        st.update({"old_id": before["Id"], "old_image": before["Image"],
                   "target_was_running": bool(before["State"]["Running"])})
        st["helper_image"] = args.helper_image or before["Image"]
        st["retained_label"] = getattr(args, "retained_label", None) or "ocr"
        for name in (self.retained_name, args.container + "-ocr-failed"):
            if self.inspect(name) is not None:
                self.fail(f"a container named {name} already exists")
        tag_id = self.image_id(args.new_tag)
        if args.reuse_image:
            st["reuse"] = self.check_reuse(before, tag_id)
            self.log(f"    reusing {args.new_tag} = {st['reuse']['new_image_id']} built and V1-verified by "
                     f"{st['reuse']['run_dir']}; [B1]/[B2] will not rebuild, [V1] runs again")
        elif tag_id is not None:
            self.fail(f"image tag {args.new_tag} already exists; choose a new tag, or --reuse-image the run "
                      "that built and verified it")
        st["mounts"], st["excluded"] = self.derive_mounts(before)
        self.check_engine_mount(st["mounts"], st["excluded"])
        st["space_rule"] = space_rule(st.get("trust_mount"), st.get("reuse"), before, st["mounts"], st["excluded"])
        self.log(f"    space rule: {st['space_rule']}" + (
            " (same image, only the read-only /etc/deflock bind added; one verified backup kept)"
            if st["space_rule"] == SPACE_RULE_SAME_IMAGE_TRUST_ADD else " (7x)"))
        st["timers_active"] = {}
        for base in st["pause_units"]:
            for unit in (f"{base}.timer", f"{base}.service"):
                load, active = self.unit_state(unit)
                if load != "loaded":
                    self.fail(f"user unit {unit} is not loaded (LoadState={load}); no sudo path exists")
            st["timers_active"][base] = self.unit_state(f"{base}.timer")[1] == "active"
        users = self.mount_users()
        st["users_running_at_r1"] = [u["Id"] for u in users if u["State"]["Running"] and u["Id"] != before["Id"]]
        self.log(f"    container {args.container}: image {before['Image'][:19]}..., "
                 f"running={st['target_was_running']}")
        self.log(f"    {len(st['mounts'])} mount(s) to snapshot: "
                 + ", ".join(f"{m['label']}={m['type']}:{m['destination']}" for m in st["mounts"]))
        for item in st["excluded"]:
            self.log(f"    not snapshotted: {item['type']}:{item['destination']} ({item['reason']})")
        self.log("    mount users: " + ", ".join(u["Name"].lstrip("/") + ("*" if u["State"]["Running"] else "")
                                                  for u in users) + "  (* running)")
        self.log("    pause timers active: " + json.dumps(st["timers_active"]))
        for rel, digest in sorted(st["accepted_malformed_sqlite"].items()):
            self.log(f"    hash-pinned malformed SQLite (integrity exemption only): {rel} sha256 {digest}")
        self.write_json("inspect-before.json", before)
        self.write_json("mount-users.json", [{"id": u["Id"], "name": u["Name"], "running": u["State"]["Running"]}
                                             for u in users])
        if before["State"]["Running"]:
            _, top, _ = self.sh(["docker", "top", args.container], check=False)
            self.write_json("processes-before.json", {"docker_top": top.splitlines()})
        self.helper(["sh", "-c", "command -v tar >/dev/null && python3 -c 'import sqlite3' && "
                     "tar --acls --xattrs -cf /dev/null --files-from /dev/null"], live=None, timeout=300)
        self.preflight(before)
        self.save_state()

    # -- preflight (inside [R1]: every check runs before anything is stopped) --

    def preflight(self, before):
        """Catch, before [Q1], every failure an earlier attempt met late.

        Attempts 1-6 (2026-10-19/20) failed at S2 (malformed test fixture), S3
        (sockets), C2 (API defaults in the inspect diff), B1 (a leftover
        dist/), stale or off-main checkouts and A2 (free space). Each has a
        check here; any finding refuses the run with nothing changed.
        """
        self.log("    preflight: checks for every failure an earlier attempt met after S1")
        st = self.state
        st["preflight"] = {}
        self.preflight_checkout()
        self.preflight_recipe_dist()
        surveys = self.preflight_survey()
        self.preflight_c2_probe(before)
        self.preflight_budget(surveys)
        self.write_json("preflight.json", st["preflight"])

    def git(self, *args):
        code, out, err = self.sh(["git", "-C", str(RECIPE.parents[1]), *args], check=False)
        return code, out.rstrip(), err.strip()  # keep porcelain's leading status column

    def checkout_problems(self):
        """Why the checkout running this driver is not main at origin/main, clean."""
        problems = []
        _, branch, _ = self.git("symbolic-ref", "--quiet", "--short", "HEAD")
        code, head, err = self.git("rev-parse", "--verify", "HEAD")
        if code != 0:
            return None, [f"not a git checkout ({err[-200:]})"]
        _, origin, _ = self.git("rev-parse", "--verify", "--quiet", "refs/remotes/origin/main")
        if branch != "main":
            problems.append(f"checkout is on {branch or 'a detached HEAD'!r}, not main")
        if not origin:
            problems.append("refs/remotes/origin/main is missing (git fetch origin first)")
        elif head != origin:
            problems.append(f"HEAD {head[:12]} is not origin/main {origin[:12]} "
                            "(git fetch origin && git merge --ff-only origin/main)")
        _, dirty, _ = self.git("status", "--porcelain", "--untracked-files=no")
        if dirty:
            problems.append(f"tracked files are modified: {dirty.splitlines()[:5]}")
        _, untracked, _ = self.git("status", "--porcelain", "--untracked-files=all", "--",
                                   str(RECIPE.relative_to(RECIPE.parents[1])))
        extra = [line[3:] for line in untracked.splitlines() if line.startswith("??")]
        if extra:
            problems.append(f"untracked files in the recipe directory: {extra[:5]}")
        return head, problems

    def preflight_checkout(self):
        """Off-main / stale checkout (attempts 4 and 5 silently ran stale code)."""
        head, problems = self.checkout_problems()
        self.state["recipe_commit"] = head
        self.state["preflight"]["checkout"] = {"commit": head, "problems": problems}
        if problems:
            self.fail("preflight: the driver checkout is not main at origin/main: " + "; ".join(problems))
        self.log(f"    preflight: checkout is main at origin/main {head[:12]}, tracked files clean")

    def preflight_recipe_dist(self):
        """A leftover recipe dist/ (attempt 4 failed at B1 on it).

        [B1]/[B2] now build in $RUN/build, so no run writes the recipe's dist/;
        anything there is left by an older driver or by hand and is refused
        rather than moved or deleted.
        """
        dist = Path(DIST)
        if dist.is_symlink() or (dist.exists() and not dist.is_dir()) or (dist.is_dir() and any(dist.iterdir())):
            entries = sorted(p.name for p in dist.iterdir()) if dist.is_dir() and not dist.is_symlink() else []
            self.fail(f"preflight: {dist} must be absent or empty (holds {entries or 'a non-directory'}); "
                      "this driver builds in $RUN/build; move it aside by hand into --private")
        self.log("    preflight: recipe dist/ absent or empty; B1/B2 build in $RUN/build")

    def preflight_survey(self):
        """Read-only survey of each live mount: S2 fixtures, S3 special files, IDs, sizes."""
        pins = self.state.get("accepted_malformed_sqlite") or {}
        pin_args = [x for rel, digest in sorted(pins.items()) for x in ("--accept-malformed", f"{rel}={digest}")]
        surveys = {}
        for mount in self.state["mounts"]:
            label = mount["label"]
            code, out, err = self.helper(self.evidence_cmd("survey", f"{LIVE}/{label}", *pin_args),
                                         only=[label], check=False)
            if self.dry:
                continue
            if code != 0:
                self.fail(f"preflight: {label}: survey exit {code}: {err.strip()[-300:]}")
            surveys[label] = json.loads(out)
            self.write_json(f"preflight/{label}.survey.json", surveys[label])
        if self.dry:
            self.log("    would refuse on: overflow-owned entries, an unpinned malformed SQLite database, a pin "
                     "no mount holds at its hash; would name every special file")
            return surveys
        problems = []
        # Structured record of what the survey refused on (the rehearsal's
        # fault mode checks that the refusal names the injected fixture).
        findings = self.state["preflight"]["survey_findings"] = {
            "overflow_owned": {}, "unpinned_malformed": {}, "stale_pins": []}
        for label, report in surveys.items():
            if report["overflow_owned"]:
                findings["overflow_owned"][label] = sorted(report["overflow_owned"])
                problems.append(f"{label}: {len(report['overflow_owned'])} entr(y/ies) owned by the overflow ID "
                                f"65534 (outside the rootless namespace; S1 would refuse): "
                                f"{report['overflow_owned'][:5]}")
            bad = sorted(rel for rel, item in report["sqlite"].items() if item["status"] == "malformed")
            if bad:
                findings["unpinned_malformed"][label] = bad
                problems.append(f"{label}: {len(bad)} SQLite database(s) fail integrity_check read-only and are "
                                f"not pinned (S2 would fail): {bad[:5]}; confirm read-only that each is an "
                                "intentional fixture, then pin it with --accept-malformed-sqlite RELPATH=SHA256, "
                                "or re-run if it was being written")
            special = report["non_archivable"]
            if special:
                self.log(f"    preflight: {label}: {len(special)} non-archivable special file(s) (S3/A2 exclude "
                         f"them from every equality check; the archive cannot restore them): "
                         f"{describe_non_archivable(sorted(special), special)}")
        for rel, digest in sorted(pins.items()):
            statuses = {label: r["pins"].get(rel) for label, r in surveys.items()}
            if "accepted" not in statuses.values():
                findings["stale_pins"].append(rel)
                problems.append(f"--accept-malformed-sqlite {rel}: no mount holds it at sha256 {digest} "
                                f"(per mount: {statuses}); S2 would fail")
        if problems:
            self.fail("preflight: " + " | ".join(problems))
        dbs = sum(len(r["sqlite"]) for r in surveys.values())
        self.log(f"    preflight: {dbs} SQLite database(s) pass integrity_check read-only or match their pin; "
                 "no overflow-owned entries")
        return surveys

    def preflight_c2_probe(self, before):
        """Create (never start) a probe from the old image and diff it like [C2] (attempt 3)."""
        st = self.state
        name = st["container"] + PROBE_SUFFIX
        body = probe_body(before)
        path = "/containers/create?name=" + urllib.parse.quote(name)
        if self.dry:
            self.log(f"    would POST {path} (saved settings, old image, no mounts), diff it the way C2 does, "
                     "then docker rm -v it")
            return
        if self.inspect(name) is not None:
            self.fail(f"preflight: a container named {name} already exists; remove it by hand")
        status, response = self.system.docker_api("POST", path, body)
        self.log(f"    preflight: POST {path} -> {status}")
        if status != 201 or not response.get("Id"):
            self.fail(f"preflight: C2 probe create failed: {status} {str(response.get('message', ''))[:300]}")
        try:
            probe = self.inspect(response["Id"])
            if probe is None:
                self.fail("preflight: the C2 probe vanished before it could be inspected")
            if probe["State"]["Running"]:
                self.fail("preflight: the C2 probe is running")
            diff = probe_diff(before, probe, self.image_config(before["Image"]))
        finally:
            self.sh(["docker", "rm", "-v", response["Id"]], effect=True)
        self.write_json("preflight/c2-probe-diff.json", diff)
        st["preflight"]["c2_probe_diff"] = diff
        for line in default_normalisations(before, probe):
            self.log(f"    preflight: API default, treated as equal: {line}")
        if diff:
            self.fail(f"preflight: C2 would fail: a create-only probe with the saved settings differs: {diff}")
        self.log("    preflight: C2 probe settings equal apart from image, ID, creation, state and mounts")

    def preflight_budget(self, surveys):
        """Space for S1 + S2/S3 extraction + A2 + an RB-C restore, up front (attempt 6 failed at A2).

        A same-image trust-mount add (SPACE-RULE-1, space_rule) needs only its one
        verified backup: the S1 archives and S2 backups plus the largest extract.
        """
        rule = self.state.get("space_rule", SPACE_RULE_STANDARD)
        if self.dry:
            if rule == SPACE_RULE_SAME_IMAGE_TRUST_ADD:
                self.log(f"    would require free space for S1 archives + S2 backups + the largest S2/S3 extract "
                         f"+ 512 MiB (space rule {rule}: one verified backup kept)")
            else:
                self.log("    would require free space for S1 archives + S2/S3 extract + A2 + restore + 512 MiB")
            return
        tar = sum(r["tar_bytes"] for r in surveys.values())
        extract = max(r["extract_bytes"] for r in surveys.values())
        sqlite = sum(r["sqlite_bytes"] for r in surveys.values())
        total = sum(r["estimated_copy_bytes"] for r in surveys.values())
        if rule == SPACE_RULE_SAME_IMAGE_TRUST_ADD:
            parts, format_need = same_image_space_budget(tar, extract, sqlite)
            need = format_need
        else:
            parts, format_need = space_budget(tar, extract, sqlite)
            need = max(7 * total + MARGIN, format_need)
        free = self.system.disk_free(self.run_dir)
        self.state["preflight"].update({"budget": parts, "need": need, "free": free, "sqlite_bytes": sqlite,
                                       "estimated_copy_bytes": total, "format_budget_bytes": format_need,
                                       "space_rule": rule})
        shown = ", ".join(f"{k} {v}" for k, v in parts.items())
        if free < need:
            self.fail(f"preflight: private dir has {free} bytes free, the run needs {need} ({shown}); free "
                      f"{need - free} bytes first (superseded run dirs under --private are the operator's)")
        self.log(f"    preflight: space {free} bytes free >= {need} needed ({shown}; space rule {rule})")

    def q1_pause(self):
        self.stop_pause_units()
        if not self.dry:
            for base in self.state["pause_units"]:
                for unit in (f"{base}.timer", f"{base}.service"):
                    if self.unit_state(unit)[1] in BUSY:
                        self.fail(f"{unit} did not stop")
        self.write_json("pause.json", {"paused_at": self.system.now(), "units": self.state["pause_units"]})

    def q2_stop(self):
        self.stop_users()
        self.confirm_quiescent()

    def s1_snapshot(self):
        self.snapshot_mounts("s1")

    def s1_baselines(self):
        return {m["label"]: (None if self.dry else self.baseline(m["label"])) for m in self.state["mounts"]}

    def s2_evidence(self):
        backups, accepted = self.sqlite_evidence("s1", "s2", self.s1_baselines())
        self.state["sqlite_backups"] = backups
        self.state["sqlite_accepted_malformed"] = accepted

    def s3_restore_test(self):
        self.restore_test("s1", "s3", self.s1_baselines())

    def g1_gate(self):
        missing = [s for s in ("S1", "S2", "S3") if s not in self.state["done"]]
        if missing and not self.dry:
            self.fail(f"snapshot steps not passed: {missing}")
        archives, special = {}, {}
        if not self.dry:
            for mount in self.state["mounts"]:
                archives[mount["label"]] = sha256_file(self.run_dir / "s1" / f"{mount['label']}.tar")
                special[mount["label"]] = snapshot_evidence.non_archivable(self.baseline(mount["label"]))
        receipt = {"snapshot_ok": True, "variant": "rootless", "completed_at": self.system.now(),
                   "archives_sha256": archives, "sqlite_backups_sha256": self.state.get("sqlite_backups", {}),
                   "sqlite_accepted_malformed_sha256": self.state.get("sqlite_accepted_malformed", {}),
                   "non_archivable": special,
                   "old_container_id": self.state["old_id"], "old_image": self.state["old_image"]}
        if self.state.get("reuse"):
            receipt["reused_image"] = self.state["reuse"]
        self.write_json("snapshot-receipt.json", receipt)
        self.state["archives_sha256"] = archives

    @property
    def build_context(self):
        return self.build_dir

    def b1_wheel(self):
        self.require_gate()
        reuse = self.state.get("reuse")
        if reuse:
            self.state["wheel_sha256"] = reuse["wheel_sha256"]
            self.log(f"    not rebuilt: reusing wheel sha256 {reuse['wheel_sha256']} recorded by {reuse['run_dir']}")
            return
        if self.dry:
            self.log(f"    would create isolated build context {self.build_context}")
        else:
            self.build_context.mkdir(parents=True, mode=0o700)
            for name in (".dockerignore", "requirements.lock"):
                shutil.copyfile(RECIPE / name, self.build_context / name)
        _, out, _ = self.sh([sys.executable, "-B", RECIPE / "build_wheel.py", "--build-python",
                             self.state["build_python"], "--dist", self.build_context / "dist", "--provenance-out",
                             Path(self.state["run_dir"]) / "wheel-provenance.json"], effect=True, timeout=3600)
        if self.dry:
            self.state["wheel_sha256"] = "<WHEEL_SHA256>"
            return
        lines = [l for l in out.splitlines() if l.startswith("WHEEL_SHA256=")]
        value = lines[-1].split("=", 1)[1].strip() if lines else ""
        if not HEX64_RE.fullmatch(value):
            self.fail("build_wheel.py did not print WHEEL_SHA256")
        self.state["wheel_sha256"] = value

    def b2_image(self):
        self.require_gate()
        st = self.state
        reuse = st.get("reuse")
        if reuse:
            current = self.image_id(st["new_tag"])
            if current != reuse["new_image_id"]:
                self.fail(f"{st['new_tag']} now resolves to {current}, not the recorded {reuse['new_image_id']}")
            st["new_image_id"] = reuse["new_image_id"]
            self.log(f"    not rebuilt: {st['new_tag']} = {current} (checked at [R1] and again now)")
            return
        commit = self.pins["engine"]["commit"]
        context = self.build_dir
        for name in ("requirements.lock", ".dockerignore"):
            if self.dry:
                self.log(f"    would copy {RECIPE / name} into the build context $RUN/build")
            else:
                shutil.copy2(RECIPE / name, context / name)
        self.sh([sys.executable, "-B", RECIPE / "preflight.py", "--base-image", st["old_image"],
                 "--engine-commit", commit, "--wheel-sha256", st["wheel_sha256"], "--tag", st["new_tag"],
                 "--context", self.build_context],
                effect=True, timeout=300)
        command = preflight.build_command(argparse.Namespace(
            base_image=st["old_image"], engine_commit=commit, wheel_sha256=st["wheel_sha256"],
            engine_manifest_sha256=self.pins["engine"]["manifest_sha256"], tag=st["new_tag"],
            context=self.build_context))
        self.sh(command, effect=True, timeout=7200)
        _, out, _ = self.sh(["docker", "image", "inspect", "--format", "{{.Id}}", st["new_tag"]], effect=True)
        st["new_image_id"] = "<NEW_IMAGE_ID>" if self.dry else out.strip()
        if not self.dry and not IMAGE_ID_RE.fullmatch(st["new_image_id"]):
            self.fail("could not resolve the new image ID")

    def v1_verify_image(self):
        self.require_gate()
        image = self.state["new_image_id"]
        _, out, _ = self.sh([sys.executable, "-B", RECIPE / "verify.py", "--image", image],
                            effect=True, timeout=900)
        if not self.dry and "verify: OK" not in out:
            self.fail("verify.py --image did not report verify: OK")
        _, out, _ = self.sh(["docker", "run", "--rm", "--network", "none", "--entrypoint", "find", image,
                             "/opt/campaign-tool", "-maxdepth", "2"], effect=True, timeout=300)
        if self.dry:
            return
        root = "/opt/campaign-tool"
        allowed = {root, f"{root}/ENGINE_COMMIT", f"{root}/requirements.lock", f"{root}/venv", f"{root}/dist",
                   f"{root}/dist/{self.pins['engine']['wheel_filename']}"}
        listed = set(out.split())
        extra = sorted(p for p in listed if p not in allowed and not p.startswith(f"{root}/venv/"))
        if extra or f"{root}/dist/{self.pins['engine']['wheel_filename']}" not in listed:
            self.fail(f"/opt/campaign-tool listing is not exactly the engine layout: {extra}")

    def c1_rename(self):
        self.require_gate()
        name = self.state["container"]
        self.sh(["docker", "rename", name, self.retained_name], effect=True)
        info = self.inspect(self.retained_name, effect=True)
        if not self.dry and (info is None or info["Id"] != self.state["old_id"]):
            self.fail("renamed container is not the recorded old container")

    def c2_create(self):
        self.require_gate()
        st = self.state
        before = self.before or self.read_json("inspect-before.json")
        body = create_body(before, st["new_image_id"], st.get("trust_mount"))
        if st.get("trust_mount"):
            self.log("    trust mount " + st["trust_mount"] + ": " + json.dumps(TRUST_MOUNT, sort_keys=True))
        path = "/containers/create?name=" + urllib.parse.quote(st["container"])
        if self.dry:
            self.log(f"    would POST {path} (saved Config/HostConfig/endpoints, Image=<NEW_IMAGE_ID>)")
            self.log("    would diff docker inspect against inspect-before.json")
            return
        status, response = self.system.docker_api("POST", path, body)
        self.log(f"    POST {path} -> {status}")
        if status != 201 or not response.get("Id"):
            self.fail(f"create failed: {status} {str(response.get('message', ''))[:300]}")
        st["new_id"] = response["Id"]
        self.save_state()
        after = self.inspect(st["new_id"])
        diff = inspect_diff(before, after, self.image_config(st["old_image"]), self.image_config(st["new_image_id"]), st.get("trust_mount"))
        self.write_json("inspect-new.json", after)
        self.write_json("create-diff.json", diff)
        if after["Image"] != st["new_image_id"] or after["State"]["Running"]:
            self.fail("the created container is not the new image or is running")
        for line in default_normalisations(before, after):
            self.log(f"    API default, treated as equal: {line}")
        if diff:
            self.fail(f"replacement settings differ from the saved ones: {diff}")
        self.log("    created; settings equal apart from image, ID, creation and state")

    def c3_start(self):
        self.require_gate()
        self.sh(["docker", "start", self.state["container"]], effect=True)
        self.wait_running(self.state["container"], self.state.get("new_id"))

    def a1_requiesce(self):
        self.sh(["docker", "stop", "--time", str(self.args.stop_timeout), self.state["container"]], effect=True)
        self.stop_users()
        self.confirm_quiescent()

    def a2_accept_data(self):
        if self.state.get("space_rule") == SPACE_RULE_SAME_IMAGE_TRUST_ADD:
            baselines = self.a2_manifests_only()
        else:
            baselines = self.snapshot_mounts("a2")
            self.sqlite_evidence("a2", "a2", baselines)
            self.restore_test("a2", "a2", baselines)
        if self.dry:
            self.log("    would compare each a2 baseline with the s1 baseline; any difference holds for review")
            return
        diff, excluded = {}, {}
        for mount in self.state["mounts"]:
            changed, special = self.compare(self.baseline(mount["label"]), baselines[mount["label"]])
            if changed:
                diff[mount["label"]] = changed
            if special:
                excluded[mount["label"]] = special
        for label, special in sorted(excluded.items()):
            self.log(f"    {label}: {len(special)} non-archivable special file(s) excluded from the S1 "
                     f"comparison: {describe_non_archivable(special)}")
        self.write_json("a2/diff.json", diff)
        if diff:
            digest = sha256_file(self.run_dir / "a2" / "diff.json")
            self.state["a2_diff_sha256"] = digest
            raise Held(f"{sum(map(len, diff.values()))} path(s) differ from the S1 snapshot in "
                       f"{len(diff)} mount(s); review {self.run_dir / 'a2' / 'diff.json'} (sha256 {digest})")
        self.log("    current state equals the S1 snapshot")
        if self.state.get("space_rule") == SPACE_RULE_SAME_IMAGE_TRUST_ADD:
            self.log("    the S1 archive (S2 integrity, S3 fresh restore) stays the one verified backup of this state")

    def a2_manifests_only(self):
        """[A2] under SPACE-RULE-1: live manifests only, no second archive set.

        The replacement runs the target's own image with only the read-only
        /etc/deflock bind added. [A2] writes each live manifest as the a2
        baseline (--resume reads it) and compares it with S1. When they are
        equal, the S1 archive is a verified backup of exactly this state; any
        difference holds for owner review, as in every run.
        """
        if self.dry:
            self.log(f"    would write each a2 live manifest only (space rule {SPACE_RULE_SAME_IMAGE_TRUST_ADD}): "
                     "no a2 archive, SQLite backup or restore test; the S1 archive stays the one verified backup")
            return {m["label"]: None for m in self.state["mounts"]}
        baselines = {}
        for mount in self.state["mounts"]:
            label = mount["label"]
            baselines[label] = self.live_manifest(label)
            self.write_json(f"a2/{label}.baseline.json", baselines[label])
        return baselines

    def a3_restart(self):
        self.sh(["docker", "start", self.state["container"]], effect=True)
        self.wait_running(self.state["container"], self.state.get("new_id"))

    def a4_reverify(self):
        _, out, _ = self.sh([sys.executable, "-B", RECIPE / "verify.py", "--container", self.state["container"]],
                            effect=True, timeout=900)
        if not self.dry and "verify: OK" not in out:
            self.fail("verify.py --container did not report verify: OK")

    def release_writers(self):
        for ident in self.state.get("users_running_at_r1", []):
            self.sh(["docker", "start", ident], effect=True)
        for base, active in self.state.get("timers_active", {}).items():
            if active:
                self.sh(["systemctl", "--user", "start", f"{base}.timer"], effect=True)
            else:
                self.log(f"    {base}.timer was not active at R1; left stopped")

    # -- rollback steps --

    def rb_confirm_stopped(self, path):
        st = self.state
        current = self.inspect(st["container"])
        if path == "RB-B" and current is not None and current["Id"] != st["old_id"]:
            if current["State"]["Running"]:
                raise StepFailed("a replacement is running in a path where it never started")
            self.sh(["docker", "rename", st["container"], f"{st['container']}-ocr-failed"], effect=True)
        if "S1" not in st.get("started", []):
            # Failure in Q1/Q2: nothing was copied, opened or restored. The
            # path's start and release steps return every user to its R1 state.
            self.log("    no data step started; nothing to confirm before restoring the R1 state")
            return
        self.confirm_quiescent()

    def rb_validate_data(self, path):
        mounts = [m for m in self.state["mounts"] if (self.run_dir / "s1" / f"{m['label']}.baseline.json").is_file()]
        if not mounts:
            self.log("    S1 never wrote a baseline: nothing was copied, opened or restored")
            return
        for mount in mounts:
            label = mount["label"]
            live = self.live_manifest(label)
            if not self.compare(self.baseline(label), live)[0]:
                self.log(f"    {label}: live equals the S1 baseline")
                continue
            if path == "RB-C":
                raise StepFailed(f"{label}: live differs from the S1 baseline after restore")
            if not self.gate_ok():
                raise StepFailed(f"{label}: live data changed while every user was stopped and no "
                                 "gate-verified archive exists; leaving everything stopped")
            self.restore_mount(label)
            self.require_equal(self.baseline(label), self.live_manifest(label), f"{label} restored vs baseline")

    def rb_start_old(self, path):
        st = self.state
        info = self.inspect(st["container"])
        if info is None or info["Id"] != st["old_id"] or info["Image"] != st["old_image"]:
            raise StepFailed(f"{st['container']} is not the recorded old container and image")
        if not st.get("target_was_running"):
            self.log(f"    {st['container']} was not running at R1; left stopped")
            return
        self.sh(["docker", "start", st["container"]], effect=True)
        self.wait_running(st["container"], st["old_id"])

    def rb_rename_old_back(self, path):
        st = self.state
        old = self.inspect(self.retained_name)
        if old is None:
            current = self.inspect(st["container"])
            if current is None or current["Id"] != st["old_id"]:
                raise StepFailed("the old container is neither renamed nor under its name")
            self.log("    rename never happened; old container keeps its name")
            return
        if old["Id"] != st["old_id"]:
            raise StepFailed(f"{self.retained_name} is not the recorded old container")
        if self.inspect(st["container"]) is not None:
            raise StepFailed(f"{st['container']} is still taken; the replacement was not set aside")
        self.sh(["docker", "rename", self.retained_name, st["container"]], effect=True)

    def rb_stop_all(self, path):
        self.stop_pause_units()
        self.stop_users()
        self.confirm_quiescent()

    def rb_set_aside_new(self, path):
        st = self.state
        current = self.inspect(st["container"])
        if current is not None and current["Id"] != st["old_id"]:
            if current["State"]["Running"]:
                raise StepFailed("the replacement is still running")
            self.sh(["docker", "rename", st["container"], f"{st['container']}-ocr-failed"], effect=True)
        else:
            self.log("    no replacement under the container name")

    def rb_compare_data(self, path):
        self.rbc_differs = []
        for mount in self.state["mounts"]:
            label = mount["label"]
            diff, excluded = self.compare(self.baseline(label), self.live_manifest(label))
            if diff:
                self.rbc_differs.append(label)
            if excluded:
                self.log(f"    {label}: {len(excluded)} non-archivable special file(s) excluded from the "
                         f"comparison: {describe_non_archivable(excluded)}")
        self.write_json("rollback/compare.json", {"differs": self.rbc_differs})
        self.log(f"    mounts differing from S1: {self.rbc_differs or 'none'}")

    def rb_restore(self, path):
        # Preserve every changed mount before clearing any of them. In
        # particular, a later mount's shortfall or failed verification must
        # not leave an earlier mount already restored.
        prepared = self.prepare_restores(self.rbc_differs)
        for label in self.rbc_differs:
            self.restore_mount(label, prepared[label])
        if not self.rbc_differs:
            self.log("    nothing to restore")

    # Preservation of the pre-restore state. Each capture is a numbered attempt
    # directory $RUN/rollback/<label>/attempt-NNN holding current.json (live
    # manifest), current.tar and, written last, receipt.json. An attempt
    # directory is created exclusively and never written again: a retried or
    # interrupted rollback adds a new attempt instead of truncating an old
    # one, so the first capture (the only copy of replacement-only work) can
    # never be replaced by an empty or partial restore.

    def _attempt_dirs(self, label):
        root = self.run_dir / "rollback" / label
        if not root.is_dir():
            return []
        return sorted(p for p in root.iterdir() if p.is_dir() and ATTEMPT_RE.fullmatch(p.name))

    def validated_preservations(self, label):
        """Validate every receipted attempt for label; return them oldest first.

        Any receipted attempt whose files no longer match its receipt (or the
        hashes recorded in state) stops the rollback before live data is
        touched. Attempts without a receipt were interrupted before they were
        verified; they are kept untouched and never relied on.
        """
        recorded = {a["attempt"]: a for a in self.state.get("preservations", {}).get(label, [])}
        valid = []
        for path in self._attempt_dirs(label):
            receipt_path = path / "receipt.json"
            if not receipt_path.is_file():
                self.log(f"    {label}: {path.name} has no receipt (interrupted capture); kept untouched, not used")
                continue
            receipt = json.loads(receipt_path.read_text())
            problems = []
            if receipt.get("label") != label or receipt.get("attempt") != path.name:
                problems.append("receipt names another attempt")
            for name, key in (("current.tar", "archive_sha256"), ("current.json", "manifest_sha256")):
                f = path / name
                if not f.is_file() or sha256_file(f) != receipt.get(key):
                    problems.append(f"{name} differs from its receipt")
            known = recorded.get(path.name)
            if known is not None and any(known.get(k) != receipt.get(k)
                                         for k in ("archive_sha256", "manifest_sha256")):
                problems.append("receipt differs from the hashes recorded in state.json")
            if problems:
                raise StepFailed(f"{label}: preserved {path.name} failed validation ({'; '.join(problems)}); "
                                 "leaving live data untouched")
            valid.append((path, receipt))
        missing = set(recorded) - {p.name for p, _ in valid}
        if missing:
            raise StepFailed(f"{label}: preserved attempt(s) {sorted(missing)} recorded in state.json are "
                             "missing or unreceipted; leaving live data untouched")
        return valid

    def preserve_current(self, label, current):
        """Capture live <label> into a new, exclusive attempt directory and verify it."""
        dirs = self._attempt_dirs(label)
        number = 1 + max((int(ATTEMPT_RE.fullmatch(p.name).group(1)) for p in dirs), default=0)
        name = f"attempt-{number:03d}"
        rel = f"rollback/{label}/{name}"
        path = self.run_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.mkdir(mode=0o700)  # exclusive: never reuse an attempt directory
        (path / "current.json").write_text(json.dumps(current, indent=1, sort_keys=True) + "\n")
        self.helper([*TAR, "-cpf", f"{PRIV}/{rel}/current.tar", "-C", f"{LIVE}/{label}", "."], only=[label])
        check_rel = f"rollback/verify/{label}-{name}"
        self.mkdir(check_rel)
        self.helper([*TAR, "-xpf", f"{PRIV}/{rel}/current.tar", "-C", f"{PRIV}/{check_rel}"], live=None)
        self.require_equal(current, self.private_manifest(check_rel), f"{label} {name} current-state archive")
        self.helper(["rm", "-rf", "--one-file-system", f"{PRIV}/{check_rel}"], live=None)
        receipt = {"label": label, "attempt": name, "created": self.system.now(),
                   "archive_sha256": sha256_file(path / "current.tar"),
                   "manifest_sha256": sha256_file(path / "current.json"),
                   "non_archivable": snapshot_evidence.non_archivable(current),
                   "verified": "extracted to an isolated directory; manifest equal to live"}
        tmp = path / "receipt.json.tmp"
        tmp.write_text(json.dumps(receipt, indent=1, sort_keys=True) + "\n")
        os.replace(tmp, path / "receipt.json")
        for f in ("current.tar", "current.json", "receipt.json"):
            os.chmod(path / f, 0o400)
        self.state.setdefault("preservations", {}).setdefault(label, []).append(
            {k: receipt[k] for k in ("attempt", "archive_sha256", "manifest_sha256", "created")})
        self.save_state()
        self.log(f"    {label}: current state preserved and verified in $RUN/{rel}")
        return path

    def prepare_restores(self, labels):
        """Validate S1 and preserve all live states, without writing any live mount."""
        prepared = {}
        for label in labels:
            if not self.gate_ok():
                raise StepFailed("refusing to restore without a passed snapshot gate")
            receipt = self.read_json("snapshot-receipt.json")
            archive = self.run_dir / "s1" / f"{label}.tar"
            if sha256_file(archive) != receipt["archives_sha256"].get(label):
                raise StepFailed(f"{label}: S1 archive hash differs from the receipt")
            previous = self.validated_preservations(label)
            current = self.live_manifest(label)
            match = next((p for p, _ in reversed(previous)
                          if not self.compare(json.loads((p / "current.json").read_text()), current)[0]),
                         None)
            prepared[label] = (previous, current, match)

        missing = [label for label, (_, _, match) in prepared.items() if match is None]
        if missing and self.state.get("space_rule") == SPACE_RULE_SAME_IMAGE_TRUST_ADD:
            # All new archives coexist, but their verification extracts are
            # sequential and removed after verification. Reused receipts need
            # neither another archive nor a verification extract.
            estimates = [snapshot_evidence.space_estimate(prepared[label][1]["entries"])
                         for label in missing]
            need = sum(e["tar_bytes"] for e in estimates) + max(e["extract_bytes"] for e in estimates) + MARGIN
            free = self.system.disk_free(self.run_dir)
            if free < need:
                raise StepFailed(f"{', '.join(missing)}: preserving the current state needs {need} bytes free, "
                                 f"the private dir has {free} (space rule {SPACE_RULE_SAME_IMAGE_TRUST_ADD}); "
                                 "live data left untouched")

        for label, (previous, current, match) in prepared.items():
            if match is not None:
                self.log(f"    {label}: live already preserved in $RUN/rollback/{label}/{match.name}; not re-archived")
            else:
                match = self.preserve_current(label, current)
            # Also validate newly written receipt/hash/state identities before
            # any mount can enter the destructive phase.
            self.validated_preservations(label)
            prepared[label] = (previous, current, match)
        return prepared

    def restore_mount(self, label, prepared=None):
        """Restore S1 only after the caller's preservation phase has completed."""
        if prepared is None:
            prepared = self.prepare_restores([label])[label]
        previous, current, match = prepared
        # Invariant before any destructive step: a receipted, validated
        # attempt holds exactly the live state about to be cleared.
        self.state.setdefault("restoring", {})[label] = {"preserved_in": match.name, "clear_started": True}
        self.save_state()
        self.helper(["find", f"{LIVE}/{label}", "-mindepth", "1", "-delete"], live="rw", only=[label])
        self.helper([*TAR, "-xpf", f"{PRIV}/s1/{label}.tar", "-C", f"{LIVE}/{label}"], live="rw", only=[label])
        self.state["restoring"][label]["extracted"] = True
        self.save_state()
        kept = [p.name for p, _ in previous if p.name != match.name]
        self.log(f"    {label}: S1 restored; preserved states in $RUN/rollback/{label}/: "
                 f"{', '.join(kept + [match.name])}")
        cleared = snapshot_evidence.non_archivable(current)
        if cleared:
            self.log(f"    {label}: {len(cleared)} non-archivable special file(s) were cleared with the mount; "
                     f"S1 does not restore sockets: {describe_non_archivable(sorted(cleared), cleared)}")

    # -- runners --

    def run_main(self, start_after=None):
        steps = self.plan["main"]
        if start_after is not None:
            steps = steps[[s["id"] for s in steps].index(start_after) + 1:]
        for step in steps:
            self.log(f"[{step['id']}] {step['kind']}: {step.get('does', '')}")
            self.state["current"] = step["id"]
            self.state.setdefault("started", []).append(step["id"])
            self.save_state()
            try:
                self.main_impl[step["id"]]()
            except Held as held:
                self.state["phase"] = "held_a2"
                self.save_state()
                self.log(f"HOLD at [{step['id']}]: {held}")
                self.log("  Everything stays stopped. After owner review run --resume with "
                         "--accept-a2 <sha256>, or --rollback.")
                return EXIT_HELD
            except Exception as error:  # every failure takes the step's path
                detail = str(error) if isinstance(error, StepFailed) else f"{type(error).__name__}: {error}"
                self.log(f"FAIL at [{step['id']}]: {detail}")
                if step["on_fail"] == "stop_unchanged" or self.dry:
                    self.state["phase"] = "refused"
                    self.save_state()
                    self.log("  Nothing was changed.")
                    return EXIT_REFUSED
                return self.rollback(step["on_fail"])
            self.state.setdefault("done", []).append(step["id"])
            self.save_state()
        if self.dry:
            self.log("Rollback paths (taken on failure of the step that names them):")
            for name, steps in self.plan["rollback"].items():
                for step in steps:
                    self.log(f"  [{step['id']}] {step['kind']}: {step.get('does', '')}")
            self.log("dry-run: OK (nothing was changed)")
            return EXIT_OK
        self.state["phase"] = "complete"
        self.save_state()
        self.log(f"swap: OK. Keep {self.retained_name}, the old image and $RUN until the owner "
                 "signs off; then remove them. Watch the next coordinator and mail job complete.")
        return EXIT_OK

    def rollback(self, path):
        self.log(f"ROLLBACK {path}")
        self.state["phase"] = f"rollback:{path}"
        self.save_state()
        for step in self.plan["rollback"][path]:
            self.log(f"[{step['id']}] {step['kind']}: {step.get('does', '')}")
            self.state["rollback_current"] = step["id"]
            self.save_state()
            try:
                self.rollback_impl[step["kind"]](path)
            except Exception as error:
                detail = str(error) if isinstance(error, StepFailed) else f"{type(error).__name__}: {error}"
                self.state["phase"] = "escalated"
                self.save_state()
                self.log(f"ESCALATE at [{step['id']}]: {detail}")
                self.log("  Rollback stopped. Leave every mount user stopped and the pause units stopped; "
                         "the owner decides the next action.")
                return EXIT_ESCALATE
        self.state["phase"] = "rolled_back"
        self.save_state()
        self.log(f"rollback {path}: complete; the old container and writers are restored")
        return EXIT_ROLLED_BACK

    def resume(self):
        st = self.state
        if st.get("phase") != "held_a2":
            self.log(f"refused: run phase is {st.get('phase')!r}, not held_a2")
            return EXIT_REFUSED
        accepted = (self.args.accept_a2 or "").strip()
        actual = sha256_file(self.run_dir / "a2" / "diff.json")
        if not accepted or accepted != st.get("a2_diff_sha256") or accepted != actual:
            self.log("refused: --accept-a2 must equal the sha256 of the reviewed $RUN/a2/diff.json")
            return EXIT_REFUSED
        self.log("[A2] resume: owner accepted the reviewed differences; re-checking quiescence and data")
        try:
            self.confirm_quiescent()
            for mount in st["mounts"]:
                label = mount["label"]
                self.require_equal(self.read_json(f"a2/{label}.baseline.json"), self.live_manifest(label),
                                   f"{label} live vs reviewed a2 baseline")
        except Exception as error:
            self.log(f"FAIL at [A2] resume: {error}")
            return self.rollback("RB-C")
        if st.get("space_rule") == SPACE_RULE_SAME_IMAGE_TRUST_ADD:
            # A manifest-only A2 hold has no verified backup of the changed
            # state. Owner acceptance is not preservation evidence. Capture a
            # fresh, exclusive set without overwriting the reviewed baselines
            # or any interrupted attempt; snapshot_mounts re-gates the extra
            # space using the existing A2 budget before writing archives.
            try:
                prefix = "a2/accepted-" + secrets.token_hex(16)
                (self.run_dir / prefix).mkdir(mode=0o700)
                baselines = self.snapshot_mounts(prefix)
                for mount in st["mounts"]:
                    label = mount["label"]
                    self.require_equal(self.read_json(f"a2/{label}.baseline.json"), baselines[label],
                                       f"{label} accepted snapshot vs reviewed a2 baseline")
                self.sqlite_evidence(prefix, prefix, baselines)
                self.restore_test(prefix, prefix, baselines)
                self.confirm_quiescent()
                for mount in st["mounts"]:
                    label = mount["label"]
                    self.require_equal(baselines[label], self.live_manifest(label),
                                       f"{label} live vs verified accepted snapshot")
            except Exception as error:
                self.log(f"refused: [A2] accepted-state preservation failed: {error}; "
                         "everything stays stopped; evidence kept, run remains held_a2")
                return EXIT_REFUSED
            st["a2_accepted_evidence"] = prefix
            self.log(f"    accepted A2 state archived, SQLite integrity checked and fresh restore verified: $RUN/{prefix}")
        st["a2_accepted"] = accepted
        st["phase"] = "running"
        st["done"].append("A2")
        self.save_state()
        return self.run_main(start_after="A2")

    def rollback_held(self):
        phase = self.state.get("phase")
        if phase in ("complete", "rolled_back"):
            self.log(f"refused: run phase is {phase}; a later rollback is the owner's manual runbook")
            return EXIT_REFUSED
        current = self.state.get("current")
        step = next(s for s in self.plan["main"] if s["id"] == current)
        if step["on_fail"] == "stop_unchanged":
            self.log("refused: the run stopped at R1; nothing changed")
            return EXIT_REFUSED
        return self.rollback(step["on_fail"])


# ---- rehearsal: the real sequence against a throwaway target ----

class RehearsalSystem(System):
    """Real Docker; the rehearsal's own pause unit is simulated in memory.

    CI runners have no systemd --user session, and the rehearsal must never
    touch a real unit. Only systemctl calls naming one of `units` are
    answered here; any other systemctl call still runs for real.
    """

    def __init__(self, units):
        self.units = dict(units)
        self.unit_log = []

    def run(self, argv, timeout):
        argv = [str(a) for a in argv]
        if argv[:2] == ["systemctl", "--user"] and argv[-1] in self.units:
            verb, unit = argv[2], argv[-1]
            if verb == "show":
                return 0, f"LoadState=loaded\nActiveState={self.units[unit]}\n", ""
            if verb in ("stop", "start"):
                self.units[unit] = "inactive" if verb == "stop" else "active"
                self.unit_log.append(f"{verb} {unit}")
                return 0, "", ""
            return 1, "", f"rehearsal: unsupported systemctl verb {verb}"
        return super().run(argv, timeout)


class RehearsalSwap(Swap):
    """Swap with stand-ins for the steps that need the pinned engine build.

    The anchor-status engine precondition is simulated; actual activation must be
    checked independently before rehearsal. So is the check that the wrapper's engine
    and its work tree are on snapshotted mounts (the real --dry-run runs it). The host anchor rule and
    the wrapper's engine identification are not simulated.
    [B1] writes a synthetic wheel into $RUN/build/dist, [B2] layers it onto
    the throwaway target's image with docker build, [V1] and [A4] check that
    wheel by hash in the image and in the running replacement. Every other
    step, the preflight included, is the code --apply runs; only the checkout
    check reports instead of refusing (CI rehearses pull-request heads).
    """

    def preflight_checkout(self):
        head, problems = self.checkout_problems()
        self.state["recipe_commit"] = head
        self.state["preflight"]["checkout"] = {"commit": head, "problems": problems, "rehearsal": True}
        if problems:
            self.log("    preflight: rehearsal only, --apply would refuse this checkout: " + "; ".join(problems))
        else:
            self.log(f"    preflight: checkout is main at origin/main {head[:12]}")

    def check_anchor_engine(self, engine):
        # Like B1/V1 this is an explicit stand-in: the synthetic target has no pinned engine.
        # The attended runbook must check the real engine independently before rehearsal.
        self.log("    rehearsal: anchor-status engine precondition is simulated; real activation check required separately")

    def check_engine_mount(self, mounts, excluded):
        # The throwaway target mounts only synthetic data, never the wrapper's engine tree; the
        # --dry-run against the real target runs this check for real.
        if self.state.get("engine_dir"):
            self.log(f"    rehearsal: engine-mount check for {self.state['engine_dir']} is simulated; "
                     "the real --dry-run runs it")

    def b1_wheel(self):
        self.require_gate()
        import zipfile
        dist = self.build_dir / "dist"
        dist.mkdir(parents=True, mode=0o700)
        wheel = dist / REHEARSAL_WHEEL
        with zipfile.ZipFile(wheel, "w") as archive:
            info = zipfile.ZipInfo("flock_swap_rehearsal/__init__.py", date_time=(2026, 10, 20, 0, 0, 0))
            archive.writestr(info, f"REHEARSAL = {self.state['container']!r}\n")
        self.state["wheel_sha256"] = sha256_file(wheel)
        self.log(f"    rehearsal: synthetic wheel {REHEARSAL_WHEEL} sha256 {self.state['wheel_sha256']} "
                 "in $RUN/build/dist")

    def b2_image(self):
        self.require_gate()
        st = self.state
        dockerfile = self.build_dir / "Dockerfile.rehearsal"
        dockerfile.write_text(f"FROM {st['old_image']}\nCOPY dist/ /opt/flock-swap-rehearsal/dist/\n"
                              f"LABEL {REHEARSAL_LABEL}.image=\"{st['container']}\"\n")
        self.sh(["docker", "build", "--pull=false", "-f", dockerfile, "-t", st["new_tag"], self.build_dir],
                effect=True, timeout=1800)
        st["new_image_id"] = self.image_id(st["new_tag"])
        if not st["new_image_id"] or not IMAGE_ID_RE.fullmatch(st["new_image_id"]):
            self.fail("could not resolve the rehearsal image ID")

    def _wheel_hash_in(self, argv):
        _, out, _ = self.sh([*argv, f"/opt/flock-swap-rehearsal/dist/{REHEARSAL_WHEEL}"], effect=True, timeout=300)
        if out.split()[:1] != [self.state["wheel_sha256"]]:
            self.fail(f"rehearsal wheel hash differs: {out.strip()[:120]}")

    def v1_verify_image(self):
        self.require_gate()
        image = self.state["new_image_id"]
        old = (self.image_inspect(self.state["old_image"]).get("RootFS") or {}).get("Layers") or []
        new = (self.image_inspect(image).get("RootFS") or {}).get("Layers") or []
        if not old or len(new) <= len(old) or new[:len(old)] != old:
            self.fail("the rehearsal image's layers do not extend the target's image layers")
        self._wheel_hash_in(["docker", "run", "--rm", "--network", "none", "--entrypoint", "sha256sum", image])

    def a4_reverify(self):
        self._wheel_hash_in(["docker", "exec", self.state["container"], "sha256sum"])


class Rehearsal:
    """`--rehearse`: build a throwaway target, run [R1]..[A5], check, clean up."""

    def __init__(self, args, system=None, out=None):
        self.args, self.out = args, out or sys.stdout
        self.root = Path(os.path.expanduser(args.private))
        # Owner identity: a UTC second plus 32 random bits, unique per
        # invocation. It names every resource and is the value of the
        # rehearsal label, so cleanup only ever matches this invocation's.
        self.stamp = None
        self.system = system
        # Filled only once this invocation has proved it created the resource;
        # cleanup touches nothing else.
        self.created = {"volume": None, "bind": None, "private": None, "tag": None}

    @property
    def label(self):
        return f"{REHEARSAL_LABEL}={self.stamp}"

    def owned_dir(self, path, kind):
        """Create `path` under the scratch root; refuse to adopt an existing one."""
        try:
            path.mkdir(mode=0o700)
        except FileExistsError:
            raise StepFailed(f"{kind} {path} already exists; the rehearsal never adopts a resource it did "
                             "not create (another rehearsal may own it)") from None
        self.created[kind] = path

    def log(self, message):
        print(message, file=self.out, flush=True)

    def sh(self, argv, timeout=600, check=True):
        argv = [str(a) for a in argv]
        code, out, err = self.system.run(argv, timeout)
        self.log("    rehearsal ran: " + shlex.join(argv) + f"  -> exit {code}")
        if check and code != 0:
            raise StepFailed(f"{shlex.join(argv[:4])} ... exit {code}: {(err or out).strip()[-400:]}")
        return code, out, err

    def base_image(self):
        code, out, _ = self.sh(["docker", "image", "inspect", "--format", "{{.Id}}", self.args.rehearse_image],
                               check=False)
        if code != 0 or not IMAGE_ID_RE.fullmatch(out.strip()):
            raise StepFailed(f"rehearsal image {self.args.rehearse_image} is not local; docker pull it first "
                             "(the rehearsal never pulls)")
        return out.strip()

    def volume_owner(self, volume):
        code, out, _ = self.sh(["docker", "volume", "inspect", "--format",
                                f'{{{{index .Labels "{REHEARSAL_LABEL}"}}}}', volume], check=False)
        return out.strip() if code == 0 else None

    def setup(self, base):
        name, label = self.name, self.label
        volume, bind = f"{name}-data", self.root / f"{name}-bind"
        self.owned_dir(self.root / f"{name}-private", "private")
        if self.volume_owner(volume) is not None:
            raise StepFailed(f"volume {volume} already exists; the rehearsal never adopts a resource it did not "
                             "create (another rehearsal may own it)")
        self.sh(["docker", "volume", "create", "--label", label, volume])
        # `docker volume create` succeeds on an existing name without relabelling
        # it: the label proves this invocation made the volume.
        owner = self.volume_owner(volume)
        if owner != self.stamp:
            raise StepFailed(f"volume {volume} is labelled for rehearsal {owner!r}, not {self.stamp!r}; "
                             "left untouched")
        self.created["volume"] = volume
        self.owned_dir(bind, "bind")
        _, out, _ = self.sh(["docker", "run", "--rm", "--network", "none", "--user", "0:0", "--cap-drop", "ALL",
                             "--cap-add", "CHOWN", "--cap-add", "DAC_OVERRIDE", "--cap-add", "FOWNER",
                             "--label", label,
                             "--mount", f"type=volume,src={volume},dst=/fx/data",
                             "--mount", f"type=bind,src={bind},dst=/fx/records",
                             "--mount", f"type=bind,src={RECIPE},dst={REC},readonly",
                             "--entrypoint", "python3", base, "-B", "-I", f"{REC}/rehearsal_fixture.py",
                             "--mib", str(self.args.rehearse_mib), "/fx/data", "/fx/records"], timeout=1800)
        fixture = json.loads(out)
        self.sh(["docker", "create", "--name", name, "--label", label, "--restart", "unless-stopped",
                 "--init", "--network", "none", "--env", "FLOCK_SWAP_REHEARSAL=1",
                 "--mount", f"type=volume,src={volume},dst=/data",
                 "--mount", f"type=bind,src={bind},dst=/records",
                 "--tmpfs", "/scratch",
                 "--health-cmd", "test -d /data/state", "--health-interval", "2s", "--health-retries", "3",
                 "--entrypoint", "sleep", base, "infinity"])
        self.sh(["docker", "start", name])
        return fixture

    def swap_args(self, base, pins):
        return argparse.Namespace(
            mode="apply", rehearse=True, container=self.name, pause_unit=[f"{self.name}-mail"],
            private=str(self.root / f"{self.name}-private"), new_tag=self.tag,
            trust_mount=self.args.trust_mount, records_wrapper=self.args.records_wrapper,
            reuse_image=None, build_python=None, helper_image=base, accept_a2=None,
            mail_wait=60, stop_timeout=20, health_wait=120, helper_timeout=3600,
            accepted_malformed_sqlite=dict(pins))

    def verify_result(self, swap):
        st = swap.state
        new = swap.inspect(self.name)
        old = swap.inspect(self.name + "-pre-ocr")
        problems = []
        if not new or new["Image"] != st.get("new_image_id") or not new["State"]["Running"]:
            problems.append("the replacement is not running the rehearsal image under the target name")
        if not old or old["Id"] != st["old_id"] or old["State"]["Running"]:
            problems.append("the old container is not kept, stopped, as <name>-pre-ocr")
        if self.system.units.get(f"{self.name}-mail.timer") != "active":
            problems.append("the simulated pause timer was not released")
        if st.get("phase") != "complete" or st.get("done", [])[-1:] != ["A5"]:
            problems.append(f"run phase {st.get('phase')!r}, last step {st.get('done', [])[-1:]}")
        return problems

    def fault_verdict(self, swap, code, fixture):
        """Why the run is NOT proof that the preflight caught the unpinned fixture.

        Exit 2 at [R1] alone is not enough: an unrelated refusal (not rootless,
        a missing container, a leftover dist/) exits the same way before the
        survey ever looks at the fixture. The survey's own findings must name
        exactly the fixture's withheld pins and nothing else, and nothing may
        have changed.
        """
        st = swap.state
        expected = sorted(fixture["pins"])
        problems = []
        if code != EXIT_REFUSED or st.get("phase") != "refused":
            problems.append(f"driver exit {code}, phase {st.get('phase')!r}; not a refusal with nothing changed")
        if st.get("current") != "R1" or st.get("started") != ["R1"] or st.get("done"):
            problems.append(f"refused at {st.get('current')!r} after {st.get('done')}, not inside [R1]")
        findings = (st.get("preflight") or {}).get("survey_findings")
        if findings is None:
            problems.append("the refusal came before the preflight survey ran")
        else:
            named = sorted(rel for rels in findings["unpinned_malformed"].values() for rel in rels)
            if named != expected:
                problems.append(f"the survey refused on unpinned {named}, not on the injected fixture {expected}")
            if findings["overflow_owned"] or findings["stale_pins"]:
                problems.append(f"the survey also refused on unrelated findings: overflow-owned "
                                f"{findings['overflow_owned']}, stale pins {findings['stale_pins']}")
        if getattr(self.system, "unit_log", None):
            problems.append(f"the simulated pause units changed: {self.system.unit_log}")
        target = swap.inspect(self.name)
        if (not target or target["Id"] != st.get("old_id") or target["Image"] != st.get("old_image")
                or not target["State"]["Running"]):
            problems.append("the throwaway target is not still running unchanged under its name")
        return problems

    def cleanup(self, base):
        """Remove only what this invocation demonstrably created."""
        label = self.label
        # The label value is this invocation's unique owner identity, proven on
        # this daemon by the volume it created first; no container of this
        # rehearsal can exist before that.
        if self.created["volume"]:
            _, out, _ = self.sh(["docker", "ps", "-aq", "--no-trunc", "--filter", f"label={label}"], check=False)
            for ident in out.split():
                self.sh(["docker", "rm", "-f", "-v", ident], check=False)
        if self.created["tag"]:
            code, out, _ = self.system.run(["docker", "image", "inspect", "--format",
                                            f'{{{{index .Config.Labels "{REHEARSAL_LABEL}.image"}}}}',
                                            self.created["tag"]], 60)
            if code == 0 and out.strip() == self.name:  # built by this invocation's [B2]
                self.sh(["docker", "image", "rm", self.created["tag"]], check=False)
        if self.created["volume"]:
            self.sh(["docker", "volume", "rm", self.created["volume"]], check=False)
        if self.args.rehearse_keep:
            self.log(f"rehearsal: kept {self.created['bind']} and {self.created['private']}")
            return
        # Namespace-owned files (uid 1000 inside) are not the host user's to
        # delete: empty them as namespace root through a helper that mounts
        # only the directories this invocation created ($RUN is inside its own
        # private directory). Mounting the shared scratch root instead would
        # make every other rehearsal's bind directory look in use to its [Q2].
        # The host user then removes the emptied directories it made.
        doomed = [p for p in (self.created["bind"], self.created["private"]) if p is not None and p.exists()]
        if doomed and base:
            mounts = [x for i, p in enumerate(doomed) for x in ("--mount", f"type=bind,src={p},dst=/rehearsal/{i}")]
            self.sh(["docker", "run", "--rm", "--network", "none", "--user", "0:0", "--cap-drop", "ALL",
                     "--cap-add", "DAC_OVERRIDE", "--cap-add", "FOWNER", "--label", label, *mounts,
                     "--entrypoint", "find", base, *[f"/rehearsal/{i}" for i in range(len(doomed))],
                     "-xdev", "-mindepth", "1", "-delete"], check=False)
        for path in doomed:
            try:
                path.rmdir()
            except OSError as error:
                self.log(f"rehearsal: could not remove {path}: {error}")

    def run(self):
        root = self.root
        if not root.is_absolute():
            self.log("refused: --private must be an absolute path")
            return EXIT_REFUSED
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        second = re.sub(r"[^0-9tz]", "", datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dt%H%M%Sz"))
        self.stamp = f"{second}-{secrets.token_hex(4)}"
        self.name = f"flock-swap-rehearsal-{self.stamp}"
        self.tag = f"flock-swap-rehearsal:{self.stamp}"
        units = {f"{self.name}-mail.timer": "active", f"{self.name}-mail.service": "inactive"}
        self.system = self.system or RehearsalSystem(units)
        self.log(f"rootless_swap: REHEARSAL {self.name} ({self.args.rehearse_mib} MiB synthetic, "
                 f"image {self.args.rehearse_image}); nothing outside this rehearsal is touched")
        base, swap, code = None, None, EXIT_ESCALATE
        try:
            base = self.base_image()
            fixture = self.setup(base)
            pins = {} if self.args.rehearse_fault == "unpinned-fixture" else fixture["pins"]
            self.created["tag"] = self.tag  # removed only if its image carries this run's label
            swap = RehearsalSwap(self.swap_args(base, pins), system=self.system, out=self.out)
            try:
                code = swap.run_main()
            finally:
                if swap.lock_handle is not None:
                    swap.lock_handle.close()
            if self.args.rehearse_fault == "unpinned-fixture":
                problems = self.fault_verdict(swap, code, fixture)
                if problems:
                    self.log("rehearsal: fault unpinned-fixture NOT caught: " + "; ".join(problems))
                    return EXIT_ROLLED_BACK
                self.log(f"rehearsal: fault unpinned-fixture caught in the R1 preflight: the survey refused on "
                         f"exactly {sorted(fixture['pins'])}, nothing changed")
                return EXIT_OK
            if code != EXIT_OK:
                self.log(f"rehearsal: FAILED, driver exit {code}")
                return code
            problems = self.verify_result(swap)
            if problems:
                self.log("rehearsal: FAILED after A5: " + "; ".join(problems))
                return EXIT_ROLLED_BACK
            self.log("rehearsal: OK, the R1 preflight through A5 passed against the throwaway target")
            return EXIT_OK
        except StepFailed as error:
            self.log(f"rehearsal: setup FAILED: {error}")
            return EXIT_ESCALATE
        finally:
            self.cleanup(base)

def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", dest="mode", action="store_const", const="dry-run")
    mode.add_argument("--apply", dest="mode", action="store_const", const="apply")
    mode.add_argument("--rehearse", dest="mode", action="store_const", const="rehearse",
                      help="run the preflight and [R1]..[A5] against a throwaway container with synthetic mounts "
                           "it creates and removes itself (--private is the rehearsal's own scratch root)")
    mode.add_argument("--resume", metavar="RUN_DIR", help="continue a run held at A2")
    mode.add_argument("--rollback", metavar="RUN_DIR", help="roll back a held or interrupted run")
    parser.add_argument("--container", help="target container name")
    parser.add_argument("--retained-label", help="keep the old container as <target>-pre-<label> (default: ocr)")
    parser.add_argument("--pause-unit", action="append", default=[],
                        help="systemd --user unit base name; BASE.timer is stopped, then BASE.service")
    parser.add_argument("--private", help="owner-private directory outside Git (created 0700)")
    parser.add_argument("--new-tag", help="new image tag that does not exist yet (name:tag), or the tag "
                                          "that --reuse-image built")
    parser.add_argument("--trust-mount", choices=("add", "drop"), help="opt-in fixed read-only /etc/deflock directory bind")
    parser.add_argument("--records-wrapper", help="existing rendered records wrapper; its single in-container engine (the literal "
                             "/workspace/.../engine-<sha> PYTHONPATH value, <sha> a prefix of RELEASE_COMMIT) must "
                             "support anchor-status (required for trust-mount add)")
    parser.add_argument("--reuse-image", metavar="PREV_RUN_DIR",
                        help="reuse the --new-tag image that an earlier run under --private built and passed "
                             "[V1] with; [B1]/[B2] skip the rebuild, [V1] runs again (--apply/--dry-run)")
    parser.add_argument("--build-python", help="interpreter with the pinned wheel build tools "
                                               "(not needed with --reuse-image)")
    parser.add_argument("--helper-image", help="image for data helpers (default: the old image ID)")
    parser.add_argument("--accept-a2", help="sha256 of the reviewed a2/diff.json (with --resume)")
    parser.add_argument("--mail-wait", type=int, default=900, help="seconds to wait for a running service")
    parser.add_argument("--stop-timeout", type=int, default=120, help="docker stop --time")
    parser.add_argument("--health-wait", type=int, default=300, help="seconds to wait for a health check")
    parser.add_argument("--helper-timeout", type=int, default=7200, help="seconds per helper command (tar, manifest)")
    parser.add_argument("--rehearse-image", default="python:3.12-slim-bookworm",
                        help="local image for the throwaway target and helpers (needs GNU tar, python3, sqlite3; "
                             "never pulled)")
    parser.add_argument("--rehearse-mib", type=int, default=1024, help="synthetic mount data in MiB (default 1024)")
    parser.add_argument("--rehearse-fault", choices=("unpinned-fixture",),
                        help="inject a historical failure; the rehearsal passes only if the preflight refuses it")
    parser.add_argument("--rehearse-keep", action="store_true", help="keep the synthetic data and run dir")
    parser.add_argument("--accept-malformed-sqlite", action="append", default=[], metavar="RELPATH=SHA256",
                        help="exempt one known, intentionally corrupt database from the SQLite integrity "
                             "requirement only; RELPATH is relative to its mount, SHA256 pins its bytes "
                             "(repeatable; --apply/--dry-run)")
    args = parser.parse_args(argv)
    if args.retained_label is not None:
        if args.mode not in ("dry-run", "apply") or not NAME_RE.fullmatch(args.retained_label):
            parser.error("--retained-label needs a plain label on --dry-run or --apply; rollback uses the receipt")
    if args.trust_mount == "add" and not args.records_wrapper:
        parser.error("--trust-mount add requires --records-wrapper")
    if args.records_wrapper and args.trust_mount != "add":
        parser.error("--records-wrapper requires --trust-mount add")
    try:
        args.accepted_malformed_sqlite = snapshot_evidence.parse_accepted(args.accept_malformed_sqlite)
    except ValueError as error:
        parser.error(str(error).replace("--accept-malformed ", "--accept-malformed-sqlite ", 1))
    if args.mode == "rehearse":
        given = [f"--{n.replace('_', '-')}" for n in ("container", "new_tag", "reuse_image", "build_python",
                                                       "helper_image", "accept_a2") if getattr(args, n)]
        given += ["--pause-unit"] * bool(args.pause_unit) + ["--accept-malformed-sqlite"] * bool(
            args.accepted_malformed_sqlite)
        if given:
            parser.error(f"--rehearse makes its own target, unit, tag and pins; not allowed: {', '.join(given)}")
        if not args.private:
            parser.error("required: --private (the rehearsal's scratch root, outside Git)")
        if args.rehearse_mib < 1:
            parser.error("--rehearse-mib must be at least 1")
        return args
    if args.rehearse_fault or args.rehearse_keep:
        parser.error("--rehearse-fault/--rehearse-keep need --rehearse")
    if args.resume or args.rollback:
        if args.accept_malformed_sqlite:
            parser.error("--accept-malformed-sqlite is fixed at --apply; the run's state.json keeps it")
        if args.trust_mount:
            parser.error("--trust-mount is fixed at --apply; state.json keeps it")
        if args.reuse_image:
            parser.error("--reuse-image is fixed at --apply; the run's state.json keeps it")
        args.run_dir = args.resume or args.rollback
        args.mode = "resume" if args.resume else "rollback"
        return args
    needed = ("container", "private", "new_tag") + (() if args.reuse_image else ("build_python",))
    missing = [f"--{n.replace('_', '-')}" for n in needed if not getattr(args, n)]
    if not args.pause_unit:
        missing.append("--pause-unit")
    if missing:
        parser.error("required: " + ", ".join(missing))
    if not NAME_RE.fullmatch(args.container):
        parser.error("--container must be a plain container name")
    for base in args.pause_unit:
        if not UNIT_RE.fullmatch(base) or base.endswith((".timer", ".service")):
            parser.error("--pause-unit takes the unit base name without .timer/.service")
    if not TAG_RE.fullmatch(args.new_tag):
        parser.error("--new-tag must be name:tag")
    if args.helper_image and not (IMAGE_ID_RE.fullmatch(args.helper_image) or "@sha256:" in args.helper_image):
        parser.error("--helper-image must be an image ID or digest reference")
    return args


def _lock(private):
    handle = open(Path(private) / ".flock-swap.lock", "w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        raise SystemExit("another rootless_swap.py run holds the lock")
    return handle


def main(argv=None, system=None, out=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "prune":
        return prune_runs.main(argv[1:], system=system or System(), out=out,
                               swap_class=Swap, lock=_lock)
    args = parse_args(argv)
    if args.mode == "rehearse":
        return Rehearsal(args, system=system, out=out).run()
    swap = Swap(args, system=system, out=out)
    if args.mode in ("resume", "rollback"):
        run_dir = Path(args.run_dir).resolve()
        state = json.loads((run_dir / "state.json").read_text())
        if Path(state["run_dir"]).resolve() != run_dir:
            swap.log("refused: state.json belongs to another run directory")
            return EXIT_REFUSED
        swap.state = state
        swap.lock_handle = _lock(state["private"])
        try:
            return swap.resume() if args.mode == "resume" else swap.rollback_held()
        finally:
            swap.lock_handle.close()
    swap.log("rootless_swap: DRY RUN (read-only discovery; nothing below is executed)"
             if swap.dry else "rootless_swap: APPLY")
    try:
        return swap.run_main()
    finally:
        if swap.lock_handle is not None:
            swap.lock_handle.close()


if __name__ == "__main__":
    sys.exit(main())
