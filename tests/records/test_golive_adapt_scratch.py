"""The go-live adapter suites keep their synthetic files out of the checkout.

test_host_check.NoMutation snapshots the whole checkout and requires it unchanged. Parallel
pre-push shards share that checkout, so a scratch directory another shard creates inside it
fails that assertion (AGE-3234, DF-03 at 14:53:34 on 12-12). Fails if any of these suites
creates a temporary directory under the checkout again.
"""
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SUITES = ("tests.records.test_golive_adapt_portal", "tests.records.test_golive_adapt_health",
          "tests.records.test_golive_adapt_pair")


class ScratchOutsideCheckout(unittest.TestCase):
    def test_adapter_suites_create_no_directory_in_the_checkout(self):
        made, real = [], tempfile.mkdtemp

        def recording(*args, **kwargs):
            path = real(*args, **kwargs)
            made.append(Path(path).resolve())
            return path
        suite = unittest.defaultTestLoader.loadTestsFromNames(SUITES)
        with mock.patch.object(tempfile, "mkdtemp", recording):
            result = unittest.TextTestRunner(stream=io.StringIO(), verbosity=0).run(suite)
        self.assertTrue(result.wasSuccessful(), result.failures + result.errors)
        self.assertTrue(made)
        self.assertEqual([p for p in made if p.is_relative_to(ROOT)], [])


if __name__ == "__main__":
    unittest.main()
