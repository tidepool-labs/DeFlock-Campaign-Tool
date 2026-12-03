"""A2: verify the console consumes a sealed, run-bound export, not the mutable project."""
import hashlib
import json
from pathlib import Path
import stat

from . import console_export
from .rehearse_console import _build_export, _empty_private, _output, _RUN_ID

STAGES = ("A2",)
TITLE = "Console export: build, import, and verify the selected immutable snapshot"


def run(sandbox):
    sandbox = Path(sandbox)
    result = {"stages": list(STAGES), "steps": [], "codes": [], "manual_steps": []}

    def step(name, code="OK", paths=()):
        result["steps"].append({"name": name, "code": code, "outputs": [_output(sandbox, p) for p in paths]})
        if code != "OK":
            result["codes"].append(code)
        return result

    if sandbox.resolve() != sandbox or not _empty_private(sandbox):
        return step("build_import", "SANDBOX_INVALID")
    root, manifest = _build_export(sandbox)  # real build -> tar -> import with fictional project and anchor
    step("build_import", paths=[manifest])
    selected = manifest.parent
    if (root / "current").readlink() != selected.relative_to(root):
        return step("selected_run", "CURRENT_EXPORT_MISMATCH")
    data = json.loads(manifest.read_bytes())
    item = f"run-outputs/{_RUN_ID}/text-state.json"
    if (data["schema"] != console_export.SCHEMA or data["run_id"] != _RUN_ID
            or data["files"].get(item) != hashlib.sha256(b"{}\n").hexdigest()):
        return step("selected_run", "EXPORT_RUN_MISMATCH")
    step("selected_run", paths=[selected / item])
    actual = {}
    for path in [selected, *selected.rglob("*")]:
        mode = path.lstat().st_mode
        if stat.S_ISDIR(mode) and stat.S_IMODE(mode) == 0o500:
            continue
        if not stat.S_ISREG(mode) or stat.S_IMODE(mode) != 0o400:
            return step("sealed_snapshot", "EXPORT_NOT_SEALED")
        if path != manifest:
            actual[path.relative_to(selected).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    if actual != data["files"]:
        return step("sealed_snapshot", "EXPORT_FILES_MISMATCH")
    return step("sealed_snapshot", paths=[manifest])
