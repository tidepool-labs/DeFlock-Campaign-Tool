"""The strict readers of understanding.evidence that the outcome steps and the row mapper stand on. Synthetic data only."""
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from campaign_tool.records.understanding import evidence


class JsonTests(unittest.TestCase):
    def test_a_repeated_key_or_a_number_json_does_not_have_is_refused(self):
        self.assertEqual(evidence.decode(b'{"a":[1,{"b":null}]}'), {"a": [1, {"b": None}]})
        for raw, code in ((b'{"a":1,"a":2}', "duplicate_json_key"), (b'[{"b":{"a":1,"a":1}}]', "duplicate_json_key"),
                          (b'{"a":NaN}', "nonfinite_json"), (b"[-Infinity]", "nonfinite_json")):
            with self.subTest(raw=raw), self.assertRaisesRegex(ValueError, "^" + code + "$"):
                evidence.decode(raw)

    def test_a_hash_is_64_small_hex_digits_and_the_same_for_every_key_order(self):
        good = evidence.sha(b"synthetic")
        self.assertEqual(good, hashlib.sha256(b"synthetic").hexdigest())
        self.assertTrue(evidence.is_hash(good))
        for bad in (good[1:], good + "0", good + "\n", good.upper(), good.encode(), None):
            self.assertFalse(evidence.is_hash(bad), bad)
        self.assertEqual(evidence.sha({"b": "\u00e9", "a": 1}), hashlib.sha256('{"a":1,"b":"\u00e9"}'.encode()).hexdigest())
        with self.assertRaises(ValueError):
            evidence.sha({"a": float("nan")})


class ReadPinnedTests(unittest.TestCase):
    RAW = b"synthetic private bytes"

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.path = self.root / "receipt.json"
        self.path.write_bytes(self.RAW)
        self.path.chmod(0o600)

    def refused(self, code, path=None, pin=None, **kw):
        with self.assertRaisesRegex(ValueError, "^" + code + "$"):
            evidence.read_pinned(path or self.path, pin or evidence.sha(self.RAW), **kw)

    def test_the_exact_private_bytes_are_read(self):
        self.assertEqual(evidence.read_pinned(self.path, evidence.sha(self.RAW), len(self.RAW)), self.RAW)

    def test_other_bytes_no_hash_or_too_many_bytes_are_refused(self):
        self.refused("artifact_hash_mismatch", pin=evidence.sha(b"other"))
        self.refused("artifact_hash_required", pin="not a hash")
        self.refused("private_artifact_bound", limit=len(self.RAW) - 1)

    def test_a_link_in_any_part_of_the_path_is_refused(self):
        link, folder = self.root / "link.json", self.root / "folder"
        link.symlink_to(self.path)
        folder.symlink_to(self.root)
        self.refused("symlink_artifact", path=link)
        self.refused("symlink_artifact", path=folder / self.path.name)

    def test_only_an_owner_only_regular_file_of_this_user_is_read(self):
        for mode in (0o640, 0o604):
            self.path.chmod(mode)
            self.refused("private_artifact_bound")
        self.path.chmod(0o600)
        with mock.patch.object(evidence.os, "geteuid", return_value=os.geteuid() + 1):
            self.refused("private_artifact_bound")
        fifo = self.root / "fifo"
        os.mkfifo(fifo, 0o600)
        self.refused("private_artifact_bound", path=fifo)

    def test_a_file_that_changes_while_it_is_read_is_refused(self):
        real, more = os.read, [b" and more"]

        def reading(fd, size):
            block = real(fd, size)
            if more:
                with self.path.open("ab") as stream:
                    stream.write(more.pop())
            return block

        for limit, code in ((1000, "artifact_changed"), (len(self.RAW), "artifact_size_bound")):
            self.path.write_bytes(self.RAW)
            more[:] = [b" and more"]
            with self.subTest(limit=limit), mock.patch.object(evidence.os, "read", reading):
                self.refused(code, limit=limit)


class UnitTests(unittest.TestCase):
    ORIGINAL, RECEIPT = evidence.sha(b"synthetic original"), evidence.sha(b"synthetic receipt")
    RAW = {"kind": "text", "locator": {"page": 1}, "text": "Synthetic.", "data": {"rows": [["a"], (["b"],)]}}

    def test_a_unit_is_named_by_its_source_its_place_and_its_bytes(self):
        unit = evidence.unit(self.RAW, self.ORIGINAL, self.RECEIPT, 2)
        payload = hashlib.sha256(json.dumps(self.RAW, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        self.assertEqual((unit["original_sha256"], unit["artifact_sha256"], unit["ordinal"]), (self.ORIGINAL, payload, 2))
        self.assertEqual(unit["unit_id"], evidence.sha([unit["import_id"], 2, payload]))
        self.assertEqual(unit["import_id"], evidence.sha(["receipt-bound-derivative-v1", self.ORIGINAL, self.RECEIPT, "native"]))
        self.assertEqual({k: unit[k] for k in self.RAW}, self.RAW)
        for made, given in zip(unit["data"]["rows"], self.RAW["data"]["rows"]):  # a copy: no later change reaches it
            self.assertIsNot(made, given)
        self.assertIsNot(unit["data"]["rows"][1][0], self.RAW["data"]["rows"][1][0])

    def test_anything_that_is_no_whole_unit_is_refused(self):
        ring = {"rows": []}
        ring["rows"].append(ring)
        shared = ["twice"]
        evidence.unit({**self.RAW, "data": {"a": shared, "b": shared}}, self.ORIGINAL, self.RECEIPT, 1)  # shared is no ring
        for code, change, ordinal in (
                ("unit_shape", {"more": 1}, 1), ("unit_payload_shape", {"text": None}, 1), ("unit_payload_shape", {"locator": []}, 1),
                ("unit_payload_shape", {"data": []}, 1), ("unit_payload_shape", {"kind": None}, 1), ("unit_ordinal", {}, 0),
                ("unit_ordinal", {}, True), ("circular_reference", {"data": ring}, 1),
                ("unit_size_bound", {"text": "x" * evidence.MAX_UNIT_BYTES}, 1)):
            with self.subTest(code=code, change=list(change)), self.assertRaisesRegex(ValueError, "^" + code + "$"):
                evidence.unit({**self.RAW, **change}, self.ORIGINAL, self.RECEIPT, ordinal)
        with self.assertRaisesRegex(ValueError, "^unit_shape$"):
            evidence.unit(list(self.RAW), self.ORIGINAL, self.RECEIPT, 1)
        for hashes in (("no hash", self.RECEIPT), (self.ORIGINAL, "no hash")):
            with self.assertRaisesRegex(ValueError, "^unit_source_binding$"):
                evidence.unit(self.RAW, *hashes, 1)
        full = {**self.RAW, "text": ""}
        full["text"] = "x" * (evidence.MAX_UNIT_BYTES - len(evidence.canonical(full)))
        self.assertEqual(evidence.unit(full, self.ORIGINAL, self.RECEIPT, 1)["text"], full["text"])


if __name__ == "__main__":
    unittest.main()
