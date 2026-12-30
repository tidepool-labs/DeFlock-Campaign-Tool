"""BF-df-pii-everywhere: every registered publishing path runs the shared privacy lint, no emitting module or function is
unregistered, and the email, phone and plate patterns have one copy. Synthetic values only; no assertion or message prints one."""
import ast
import importlib.util
import json
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from campaign_tool import privacy_patterns, publish_paths
from campaign_tool.content import ContentError

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples" / "fictional-campaign"
VALUES = {"email": "jane.doe@example.invalid", "phone": "805-555-0142", "plate": "7ABC123"}
EXPECTED_EXCEPTIONS = [("tools/flock_email.py", "email")]
# Older wording BLOCKERS (review-status / state tools) that predate the alert-only guard; pinned, reviewed, not new copies.
CLAIM_WORDING_BLOCKERS = {"campaign_tool/content.py", "tools/flock_state.py", "tools/run_report_review.py"}
# Modules the walk below flags that were read and emit nothing a member of the public could read (reason each).
REVIEWED_NOT_PUBLISHING = {
    "tools/flock_facts.py": "private fact tables", "tools/flock_monitor.py": "private monitor output",
    "tools/flock_region.py": "private region tables", "tools/records_search.py": "private search index",
    "tools/flock_deadlines.py": "private deadline report, linted by the shared patterns", "tools/collection_triage.py": "private triage report",
    "tools/agency_verify.py": "private verification report",
    "tools/flock_redaction_record.py": "private redaction record", "tools/flock_privacy_scan.py": "the scanner itself",
    "tools/store_inventory.py": "private inventory", "tools/flock_privacy.py": "re-exports the shared patterns",
}
MODULE_WRITE = {"write_text", "write_bytes", "replace", "copyfile", "copy", "copy2", "copytree", "move", "rename", "write", "_write",
                "_write_text", "_write_json", "_write_private", "_write_atomic"}
FILE_WRITE = {"write_text", "write_bytes", "_write", "_write_text", "_write_json", "_write_private", "_write_atomic"}
PAIR_WRITE = {"copyfile", "copy", "copy2", "copytree", "move"}  # two arguments; a bare .copy() is dict.copy
MARK = re.compile(r"^(public|feed\.xml|agency-cards\.js|social|briefs|cards)$|^(kit/social|public/)")
USES = ("privacy_patterns", "flock_privacy")
SKIP = re.compile(r"tools/(accept_|fc\d)|^campaign_tool/records/|^campaign_tool/(privacy_patterns|publish_paths)\.py$|^tools/(check_public_tree|ci_affected)")
TEXT_ONLY = {"flock-page", "flock-publish-stage"}  # these tools refuse without printing the category per value


def modules(root):
    for base in ("campaign_tool", "tools"):
        for path in sorted((root / base).rglob("*.py")):
            rel = path.relative_to(root).as_posix()
            if not SKIP.search(rel):
                yield rel, ast.parse(path.read_text(encoding="utf-8"))


def emitters(root):
    """Module paths that write to a public output root, the feed, the cards or kit/social, or that load the shared lint."""
    found = set()
    for rel, tree in modules(root):
        writes = marks = uses = False
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
                writes = writes or name in MODULE_WRITE
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                marks = marks or bool(MARK.search(node.value))
                uses = uses or node.value in USES or node.value.endswith(("flock_privacy.py", "privacy_patterns.py"))
            if isinstance(node, (ast.ImportFrom, ast.Import)):
                uses = uses or any(part in USES for part in re.split(r"[ .]", ast.unparse(node)))
        if (writes and marks) or uses:
            found.add(rel)
    return found


def unregistered(root):
    named = {entry["module"] for entry in publish_paths.PUBLISH_PATHS}
    return sorted(emitters(root) - named - set(REVIEWED_NOT_PUBLISHING))


def is_write(call):
    func = call.func
    name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
    receiver = ast.unparse(func.value) if isinstance(func, ast.Attribute) else ""
    if name in FILE_WRITE:
        return True
    if name in PAIR_WRITE:
        return len(call.args) >= 2
    if name == "rename":
        return len(call.args) == 1
    if name == "replace":  # Path.replace(target) takes one argument, os.replace(a, b) two, str.replace(a, b) is not os.
        return len(call.args) == 1 or receiver == "os"
    if name == "write":
        return not receiver.startswith(("sys.std", "stdout", "stderr"))
    return False


def writers(tree):
    """Qualified names of the outermost functions whose body (nested functions included) writes a file."""
    found = []

    def visit(node, prefix):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if any(isinstance(n, ast.Call) and is_write(n) for n in ast.walk(child)):
                    found.append(prefix + child.name)
            elif isinstance(child, ast.ClassDef):
                visit(child, prefix + child.name + ".")
            else:
                visit(child, prefix)
    visit(tree, "")
    return found


def function_problems(root):
    """Assertion (b), functions: every function that writes a file in a registered module is bound to a registry id."""
    ids = {entry["id"] for entry in publish_paths.PUBLISH_PATHS}
    bound = {}
    problems = ["%s: unknown registry id for %s:%s" % (i, m, f) for i, m, f in publish_paths.EMISSION_SITES if i not in ids]
    for _, module, function in publish_paths.EMISSION_SITES:
        bound.setdefault(module, set()).add(function)
    for module in sorted({e["module"] for e in publish_paths.PUBLISH_PATHS if e["module"].endswith(".py")} | set(bound)):
        if not (root / module).is_file():
            continue
        found = set(writers(ast.parse((root / module).read_text(encoding="utf-8"))))
        problems += ["%s:%s writes a file and is not bound to a registry entry" % (module, f) for f in sorted(found - bound.get(module, set()))]
        problems += ["%s:%s is bound but writes nothing now" % (module, f) for f in sorted(bound.get(module, set()) - found)]
    return problems


def pattern_copies(root):
    """(module, category) for every module other than the shared home that defines an email, phone or plate pattern."""
    found = []
    trees = list(modules(root))
    public_scan = root / "campaign_tool/records/public_scan.py"
    if public_scan.is_file():
        trees.append(("campaign_tool/records/public_scan.py", ast.parse(public_scan.read_text(encoding="utf-8"))))
    for rel, tree in trees:
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and 6 < len(node.value) < 700:
                s = node.value
                if "@" in s and "\\." in s and "{2" in s:
                    found.append((rel, "email"))
                if "\\d{3}" in s and "\\d{4}" in s:
                    found.append((rel, "phone"))
                if ("[A-Z]{3}" in s or "[A-Za-z]{3}" in s) and ("\\d{3}" in s or "\\d{4}" in s):
                    found.append((rel, "plate"))
    return found


def claim_copies(root):
    return sorted(rel for rel, tree in modules(root) if rel != "campaign_tool/legal_claims.py" for node in ast.walk(tree)
                  if isinstance(node, ast.Constant) and isinstance(node.value, str) and "violat" in node.value and "unlawful" in node.value
                  and "illegal" in node.value and rel not in ("tools/flock_compare.py",))


def second_copies(root):
    allowed = {(m, c) for m, c, _ in privacy_patterns.PATTERN_EXCEPTIONS}
    found = pattern_copies(root)
    # An exception permits one definition, not unlimited additional regexes in that module.
    for pair in allowed:
        if pair in found:
            found.remove(pair)
    return sorted(found)


def tool(name):
    spec = importlib.util.spec_from_file_location("_t_" + name, ROOT / "tools" / (name + ".py"))
    spec.loader.exec_module(module := importlib.util.module_from_spec(spec))
    return module


class Drivers:
    """feed(entry, value) -> the refusal text the path produced for a synthetic artefact holding value, or None when it did not."""
    def __init__(self, case, root=ROOT):
        self.case, self.root = case, root

    def campaign(self):
        folder = Path(tempfile.mkdtemp(prefix="synthetic-pii-"))
        self.case.addCleanup(shutil.rmtree, folder, True)
        shutil.copytree(EXAMPLE, folder / "c", ignore=shutil.ignore_patterns("public"))
        return folder / "c"

    def feed(self, entry, value):
        try:
            return getattr(self, "drive_" + entry["driver"])(entry, value)
        except (ContentError, ValueError) as exc:
            return str(exc)

    def drive_instagram(self, entry, value):
        from campaign_tool.social_instagram import build_instagram
        root = self.campaign()
        source = root / "instagram.json"
        source.write_text(json.dumps({"brand": "Cedar Campaign", "site": "cedar.example", "drafts": [
            {"id": "stats", "kind": "stat", "public_reviewed": True, "value": "42%", "context": "Sample: " + value,
             "label": "Cedar County", "lead": "The policy limits searches.",
             "url": "https://audit.example/summary", "source": "Cedar Audit", "source_date": "2024-01-01"},
        ]}), encoding="utf-8")
        try:
            build_instagram(root, source, "lint-test")
        finally:
            self.case.assertFalse((root / "kit/instagram").exists(), "a refused draft must write nothing")

    def drive_publish(self, entry, value):
        mod = tool("flock_publish")
        finding = {"finding_id": "N1", "topic": "retention", "claim_class": next(iter(mod.compare.CLASSES)), "rating": "strong",
                   "text": "Reads are kept. " + value, "cites": [], "review": {"status": "pending"}}
        return "; ".join(mod.finding_errors(finding)) or None

    def drive_instagram_publisher(self, entry, value):
        from campaign_tool import social_publish

        batch = self.campaign()
        state = batch.parent / "publish-state"
        (batch / "index.html").touch()
        (batch / "stats.txt").write_text("7 trees\n" + value, encoding="utf-8")
        args = SimpleNamespace(action="queue", state_dir=state, batch=batch,
                               first_due="2027-01-04T12:00:00-08:00", cards=["stats=7"])
        try:
            with mock.patch.object(social_publish, "_browser", return_value="not invoked"):
                social_publish.run(args)
        finally:
            self.case.assertFalse((state / "queue.json").exists(), "a refused card must never be queued")

    def drive_report(self, entry, value):
        errs = []
        tool("flock_report").lint({"deny": []}, "Basis. " + value, "", {}, 0, [], {}, [], errs)
        return "; ".join(errs) or None

    def borrowed(self, module, name, method):
        """An existing flock test case, set up (its fixtures are the tool's own); cleaned up with this test."""
        case = getattr(importlib.import_module("tests.flock." + module), name)(method)
        case.setUp()
        self.case.addCleanup(case.doCleanups)
        return case

    def drive_page(self, entry, value):
        case = self.borrowed("test_page", "FlockPageTest", "test_lint_rejects_common_phone_formats_without_echoing_them")
        story = json.loads(json.dumps(case.story))
        story["dek"] += " Note " + value
        code, out = case.lint(story)
        return out if code == 1 else None

    def drive_stage(self, entry, value):
        module = importlib.import_module("tests.flock.test_publish_stage")
        case = self.borrowed("test_publish_stage", "PublishStageTest", "test_copy_refusals_are_named")
        case.approve("O1")
        n1 = module.block("search-purpose", classification="documented_fact")
        case.write_copy({"N1": {**n1, "author": "Saw " + value}, "O1": module.block("outside-access")})
        code, out = case.stage()
        return out if code == 1 else None

    def drive_email(self, entry, value):
        case = self.borrowed("test_email_lint", "EmailLintTests", "test_private_patterns_named_never_printed")
        case.edit("Please reference", value + " Please reference")
        rules = case.rules(case.lint())
        return "; ".join(rules) if any(rule.startswith("private") for rule in rules) else None


def source_problem(entry, root=ROOT):
    """The static half of assertion (a): the module still names its entry point and still carries every lint call."""
    try:
        publish_paths.check_marker(entry["marker"])
    except ValueError:
        return "%s: invalid lint marker" % entry["id"]
    path = root / entry["module"]
    if not path.is_file():
        return "%s: %s is gone" % (entry["id"], entry["module"])
    text = path.read_text(encoding="utf-8")
    if entry["entry_point"].split(".")[-1] not in (root / entry["module"]).read_text(encoding="utf-8"):
        return "%s: entry point %s not found in %s" % (entry["id"], entry["entry_point"], entry["module"])
    for marker in (entry["marker"],) if isinstance(entry["marker"], str) else entry["marker"]:
        if marker not in text:
            return "%s: %s lost its lint call %s" % (entry["id"], entry["module"], marker)
    return None


def lint_problems(drivers, entries):
    """Assertion (a): problems naming the path, for every entry that does not refuse a synthetic email, phone and plate."""
    problems = []
    for entry in entries:
        if problem := source_problem(entry, drivers.root):
            problems.append(problem)
        for category, value in VALUES.items():
            refusal = drivers.feed(entry, value)
            if refusal is None:
                problems.append("%s (%s): %s not refused" % (entry["id"], entry["module"], category))
            elif value in refusal or (entry["id"] not in TEXT_ONLY and category not in refusal.lower()):
                problems.append("%s (%s): refusal does not name %s alone" % (entry["id"], entry["module"], category))
    return problems


class RegistryTests(unittest.TestCase):
    def test_a_every_registered_path_runs_the_lint(self):
        self.assertEqual(lint_problems(Drivers(self), publish_paths.PUBLISH_PATHS), [])

    def test_b_no_emitting_module_or_function_is_unregistered(self):
        self.assertEqual(unregistered(ROOT), [])
        self.assertEqual(function_problems(ROOT), [])

    def test_c_one_copy_of_the_patterns(self):
        self.assertEqual(second_copies(ROOT), [])
        self.assertEqual(set(claim_copies(ROOT)), CLAIM_WORDING_BLOCKERS)  # a NEW copy of the claim words fails, and so does a blind search
        self.assertEqual([(m, c) for m, c, _ in privacy_patterns.PATTERN_EXCEPTIONS], EXPECTED_EXCEPTIONS)
        self.assertTrue(all(reason.strip() for _, _, reason in privacy_patterns.PATTERN_EXCEPTIONS))

    def test_registry_shape_and_audience(self):
        keys = {"id", "module", "entry_point", "artefact_kind", "audience", "lint", "redaction_required", "marker", "driver", "note"}
        ids = [entry["id"] for entry in publish_paths.PUBLISH_PATHS]
        self.assertEqual(len(ids), len(set(ids)))
        for entry in publish_paths.PUBLISH_PATHS:
            self.assertEqual(set(entry), keys)
            self.assertIn(entry["audience"], ("public", "pre-public"))
            self.assertIn(entry["lint"], ("privacy", "privacy+legal"))
            self.assertTrue(hasattr(Drivers, "drive_" + entry["driver"]), entry["id"])

    def test_refusals_name_category_and_place_never_the_value(self):
        for category, value in VALUES.items():
            note = privacy_patterns.refusal("findings[0].summary", "x " + value)
            self.assertEqual(note, "privacy lint: findings[0].summary: " + category)
            self.assertNotIn(value, note)


class SeededFailureControls(unittest.TestCase):
    def tree(self, *parts):
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder, True)
        for part in ("campaign_tool", "tools"):
            (folder / part).mkdir(parents=True)
        for rel in parts:
            shutil.copyfile(ROOT / rel, folder / rel)
        return folder

    def test_control_1_a_registered_path_without_its_lint_fails_a_naming_it(self):
        entries = [e for e in publish_paths.PUBLISH_PATHS if e["id"] == "instagram-drafts"]
        case = SimpleNamespace(addCleanup=self.addCleanup, assertFalse=lambda *a: None)  # with the lint off the driver's batch is written
        with mock.patch("campaign_tool.social_instagram.refusal", lambda where, text: None):
            problems = lint_problems(Drivers(case), entries)
        self.assertEqual(problems, ["instagram-drafts (campaign_tool/social_instagram.py): %s not refused" % c for c in VALUES])
        self.assertIn("lost its lint call", source_problem({**entries[0], "marker": "no_such_lint_call("}))

    def test_control_2_a_new_unregistered_emitter_fails_b_naming_the_file(self):
        folder = self.tree()
        (folder / "campaign_tool" / "new_page.py").write_text('def go(root):\n    (root / "public" / "x.html").write_text("hi")\n')
        (folder / "campaign_tool" / "quiet.py").write_text("def go():\n    return 1\n")
        self.assertEqual(unregistered(folder), ["campaign_tool/new_page.py"])

    def test_control_2b_a_new_unguarded_output_in_a_registered_module_fails_b_naming_the_function(self):
        folder = self.tree("campaign_tool/social_instagram.py")
        text = (ROOT / "campaign_tool/social_instagram.py").read_text(encoding="utf-8")
        (folder / "campaign_tool/social_instagram.py").write_text(text + '\n\ndef leak(path, text):\n    path.write_text(text)\n', encoding="utf-8")
        self.assertEqual(function_problems(folder), ["campaign_tool/social_instagram.py:leak writes a file and is not bound to a registry entry"])

    def test_control_3_a_second_email_regex_fails_c_naming_the_module(self):
        folder = self.tree()
        (folder / "campaign_tool" / "weak_copy.py").write_text('import re\nMAIL = re.compile(r"[a-z]+@[a-z]+\\.[a-z]{2,}")\n')
        self.assertEqual(second_copies(folder), [("campaign_tool/weak_copy.py", "email")])
        (folder / "campaign_tool" / "weak_copy.py").write_text('import re\nCALL = re.compile(r"\\d{3}-\\d{3}-\\d{4}")\nCAR = re.compile(r"\\d[A-Z]{3}\\d{3}")\n')
        self.assertEqual(second_copies(folder), [("campaign_tool/weak_copy.py", "phone"), ("campaign_tool/weak_copy.py", "plate")])
        for rel in ("campaign_tool/content.py", "campaign_tool/records/public_scan.py"):
            with self.subTest(module=rel):
                path = folder / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text((ROOT / rel).read_text(encoding="utf-8") +
                                '\nMAIL = re.compile(r"[a-z]+@[a-z]+\\.[a-z]{2,}")\n', encoding="utf-8")
                self.assertIn((rel, "email"), second_copies(folder))
                path.unlink()


class PublicTreeScanTests(unittest.TestCase):
    def test_public_tree_scan_still_refuses_a_seeded_denied_artefact(self):
        from campaign_tool.records.public_scan import violations
        self.assertEqual(violations("private/x.txt", b"fine")[0][2], "private_path")
        self.assertEqual(violations("index.html", b"fine"), [])


if __name__ == "__main__":
    unittest.main()
