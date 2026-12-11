"""Synthetic Access assertions bind review-click provenance to the verified bytes."""
import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from campaign_tool.records import console_access
from tests.records.test_console_hosted_decisions import CFG, EMAIL, NOW, TestKey, headers, write_keys


class ReviewAccessProvenanceTests(unittest.TestCase):
    def test_only_real_verified_synthetic_assertions_produce_provenance(self):
        key, wrong = TestKey(1), TestKey(2)
        with tempfile.TemporaryDirectory() as tmp:
            keys = write_keys(Path(tmp), key.jwk())
            token = key.token()
            proof = console_access.click_provenance(headers(token), CFG, keys, NOW)
            self.assertEqual(proof, {'sub': 'synthetic', 'email': EMAIL, 'iat': NOW - 10,
                                     'token_sha256': hashlib.sha256(token.encode()).hexdigest()})
            for bad in (wrong.token(), key.token(exp=NOW), key.token(email='other@example.test'),
                        key.token(aud=['f' * 64]), key.token(sub='')):
                self.assertIsNone(console_access.click_provenance(headers(bad), CFG, keys, NOW))
            self.assertIsNone(console_access.click_provenance(headers(), CFG, keys, NOW))

    def test_uses_verified_parts_without_rechecking_another_assertion(self):
        parts = ['header', 'payload', 'c2ln']
        claims = {'sub': 'subject', 'email': 'actor@example.test', 'iat': 123}
        with patch.object(console_access, 'load_keys', return_value={'key': (1, 1)}), \
                patch.object(console_access, '_checked', return_value=(parts, {'kid': 'key'})) as checked, \
                patch.object(console_access, 'rs256_valid', return_value=True) as verify, \
                patch.object(console_access, '_decode', return_value=claims):
            proof = console_access.click_provenance({}, {'email': 'actor@example.test'}, 'unused', 123)
        checked.assert_called_once()
        self.assertEqual(verify.call_args.args[0], b'header.payload')
        assert proof is not None
        self.assertEqual(proof['token_sha256'], hashlib.sha256('.'.join(parts).encode()).hexdigest())
        self.assertNotIn('c2ln', repr(proof))


if __name__ == '__main__':
    unittest.main()
