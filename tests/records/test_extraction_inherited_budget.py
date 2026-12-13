"""Actual bounded native-text child under stricter launch resource ceilings."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


@unittest.skipUnless(sys.platform.startswith('linux'), 'bounded parser runtime is Linux')
class InheritedExtractionBudgetTests(unittest.TestCase):
    def test_native_text_respects_and_reports_tighter_parent_caps(self):
        import resource
        limits = {
            resource.RLIMIT_AS: ("memory_bytes", 1024**3),
            resource.RLIMIT_FSIZE: ("file_bytes", 1024**2),
            resource.RLIMIT_CPU: ("cpu_seconds", 15),
            resource.RLIMIT_NOFILE: ("open_files", 64),
        }
        parent = {kind: resource.getrlimit(kind) for kind in limits}
        targets = {
            kind: (key, min([value, *(n for n in parent[kind] if n != resource.RLIM_INFINITY)]))
            for kind, (key, value) in limits.items()
        }
        with tempfile.TemporaryDirectory(prefix='synthetic-inherited-budget-') as temporary:
            root = Path(temporary).resolve()
            source = root/'fictional.txt'
            raw = b'Fictional native text under a stricter parent ceiling.\n'
            source.write_bytes(raw);source.chmod(0o400)
            output = root/'output';output.mkdir(mode=0o700)
            def caps():
                for kind, (_, value) in targets.items():
                    # Leave a higher hard limit available for CPU and files.
                    hard = parent[kind][1] if kind in (resource.RLIMIT_CPU, resource.RLIMIT_FSIZE) else value
                    resource.setrlimit(kind, (value, hard))
            result = subprocess.run(
                [sys.executable, "-B", "-m", "campaign_tool.records.extraction_routes",
                 "--source", str(source), "--sha256", hashlib.sha256(raw).hexdigest(),
                 "--output-root", str(output), "--format", "txt"],
                cwd=Path(__file__).resolve().parents[2], capture_output=True,
                text=True, timeout=30, preexec_fn=caps,
            )
            self.assertEqual(result.returncode,0,result.stderr)
            summary = json.loads(result.stdout)
            run = output / summary["run_id"]
            receipt = json.loads((run / "extraction.json").read_bytes())
            self.assertEqual(receipt['status'],'complete',receipt['issues'])
            self.assertEqual(receipt['units'][0]['text'],raw.decode().strip())
            metadata = json.loads((run / "derived/digest.json").read_text())
            for key, value in targets.values():
                self.assertEqual(metadata["effective_limits"][key], value, key)
            self.assertEqual(metadata["effective_limits"]["nproc"], 0)
            self.assertEqual({kind: resource.getrlimit(kind) for kind in limits}, parent)
            self.assertEqual(source.read_bytes(),raw)
            self.assertEqual(receipt['review_status'],'not_reviewed')
            self.assertFalse(receipt['original_changed'])


if __name__=='__main__':
    unittest.main()
