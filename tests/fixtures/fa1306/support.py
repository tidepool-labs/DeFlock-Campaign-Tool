"""Synthetic-only support for tests/records/test_fa1306.py."""
import hashlib


def policy(value):
    from campaign_tool.records.ledger import store
    from campaign_tool.records.ledger.mail_resolution_policy import ApprovedMailResolutionPolicy
    raw = store.canonical(value).encode()
    return ApprovedMailResolutionPolicy(raw, expected_sha256=hashlib.sha256(raw).hexdigest())


class World:
    def __init__(self, owner, installed=False):
        # Reuse the unchanged, fully staged producer fixture; no planner AST seams.
        from tests.records.test_original_reconciliation import OriginalReconciliationTests
        from campaign_tool.records.ledger import store, original_resolution as resolution
        self.store, self.resolution = store, resolution
        self.fixture = OriginalReconciliationTests()
        self.fixture.setUp()
        owner.addCleanup(self.fixture.doCleanups)
        self.db, self.subject = self.fixture.database, self.fixture.sha
        self.output = self.fixture.backend.output
        self.storage = str(self.output / 'blobs' / self.subject)
        raw = b'{"schema":"synthetic-verification-receipt"}'
        self.receipt = hashlib.sha256(raw).hexdigest()
        self.oid = hashlib.sha256(b'FA1306 synthetic occurrence').hexdigest()
        path = self.output / 'verification-receipts' / self.receipt
        path.parent.mkdir(mode=0o700)
        path.write_bytes(raw)
        source = dict(account='synthetic-account', folder='INBOX', uidvalidity=1, uid=7, mime_path='1.2')
        evidence = dict(receipt_sha256=self.receipt, verification_receipt_path=str(path))
        with store.ledger(self.db) as con:
            owner.assertFalse(resolution.installed(con), 'fixture must start extension-free')
            legacy = con.execute("SELECT payload_sha256 FROM legacy_rows WHERE source_table='docs'").fetchone()[0]
            con.execute('INSERT INTO occurrences VALUES(?,?,?,?,?,?,?,?)',
                        (self.oid, self.subject, 'attachment', store.canonical(source), None, None,
                         'verified_mail_export', store.canonical(evidence)))
            if installed:
                resolution.ensure_schema(con)
            con.commit()
        self.value = dict(schema='approved-mail-resolution-policy-v1', inventory_sha256='e' * 64,
                          approval_sha256='f' * 64, held=[], originals={self.subject: dict(
                              bytes=18, role='original', scope='in_scope',
                              verification_receipt_sha256=self.receipt, binding_occurrence_id=self.oid,
                              dependent_receipts=[], legacy_binding_sha256=legacy)})
        self.policy = policy(self.value)

    def append(self, con, **changes):
        args = dict(subject=self.subject, policy=self.policy, verification_receipt_sha256=self.receipt,
                    occurrence_id=self.oid, storage_path=self.storage, output_root=self.output)
        args.update(changes)
        return self.resolution.append_mail_export(con, **args)

    def snapshot(self, con):
        return list(con.iterdump())

    def extension(self, con):
        return (list(con.execute("SELECT type,name,tbl_name,sql FROM sqlite_master WHERE name LIKE 'original_resolution%' OR tbl_name='original_resolutions' ORDER BY name")),
                list(con.execute('SELECT * FROM ledger_meta WHERE key=?', (self.resolution.KEY,))))
