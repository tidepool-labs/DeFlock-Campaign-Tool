"""CLI contracts for proposal states in a synthetic canonical census."""
import hashlib
import json

from tests.records import test_mail_resolution_proposal as fixtures


class ProposalStateTypeTests(fixtures.Workdir):
    def run_proposal(self, inventory, output):
        return self.run_main("--write-resolution-policy-proposal", output,
                             "--from-inventory", inventory, "--approval-record", self.approval)

    def assert_state_refused(self, state):
        # Unhashable JSON states must take the coded refusal path, not escape
        # as TypeError from the state membership check.
        entry = fixtures.entry("proposed", 1)
        entry["proposal"]["state"] = state
        inventory = self.inv(fixtures.census({fixtures.h("p"): entry}))
        output = self.out / "proposal.json"
        code, stdout, stderr = self.run_proposal(inventory, output)
        self.assertEqual((code, stderr), (2, ""))
        self.assertEqual(json.loads(stdout), {
            "source": "mail-history",
            "status": "refused",
            "code": "resolution_proposal_input_invalid",
        })
        self.assertFalse(output.exists())

    def test_array_state_is_refused(self):
        self.assert_state_refused([])

    def test_object_state_is_refused(self):
        self.assert_state_refused({})

    def test_proposed_state_preserves_output_bytes(self):
        subject = fixtures.h("p")
        entry = fixtures.entry("proposed", 1)
        inventory = self.inv(fixtures.census({subject: entry}))
        output = self.out / "proposal.json"
        code, stdout, stderr = self.run_proposal(inventory, output)
        self.assertEqual((code, stderr), (0, ""))
        # Specify the exact canonical bytes independently of the writer.
        binding, dependent = entry["receipts"]
        expected = {
            "schema": "approved-mail-resolution-policy-v1",
            "inventory_sha256": hashlib.sha256(inventory.read_bytes()).hexdigest(),
            "approval_sha256": hashlib.sha256(self.approval.read_bytes()).hexdigest(),
            "held": [],
            "originals": {subject: {
                "bytes": 11,
                "role": "original",
                "scope": "in_scope",
                "legacy_binding_sha256": fixtures.h(("l", 1)),
                "verification_receipt_sha256": binding["receipt_sha256"],
                "binding_occurrence_id": binding["occurrence_ids"][0],
                "dependent_receipts": [dependent["receipt_sha256"]],
            }},
        }
        expected_bytes = json.dumps(expected, sort_keys=True, separators=(",", ":")).encode()
        self.assertEqual(output.read_bytes(), expected_bytes)
        self.assertEqual(json.loads(stdout)["proposal_sha256"],
                         hashlib.sha256(expected_bytes).hexdigest())
