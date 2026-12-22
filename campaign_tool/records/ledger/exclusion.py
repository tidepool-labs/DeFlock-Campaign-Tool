"""Which originals must never be shown or used as agency evidence.

Kept outside ledger.store: that file's hash is part of the legacy import identity.
"""

# WP1 writes "out_of_scope"; "excluded" is the legacy label. Both must exclude.
EXCLUDED_SCOPES = frozenset({"excluded", "out_of_scope"})
EXCLUDED_ROLE = "excluded_unrelated_personal"


def scope_excluded(row):
    """True when an original must never be shown or used as agency evidence."""
    return row["role"] == EXCLUDED_ROLE or row["scope"] in EXCLUDED_SCOPES
