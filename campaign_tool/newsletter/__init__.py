"""Newsletter drafts from published findings and upcoming meetings.

``build_draft(manifest)`` returns ``{"subject", "html", "text", "counts"}``
from a manifest (published findings since the last
send, upcoming meetings, campaign name and base URL). It contains no personal
data by construction: the manifest never carries subscriber identities, and
unsubscribe is handled by the provider through the ``{{ unsubscribe }}``
placeholder Brevo substitutes per recipient. Nothing here sends.
"""
from .draft import UNSUBSCRIBE_PLACEHOLDER, build_draft, load_manifest, write_draft

__all__ = ["UNSUBSCRIBE_PLACEHOLDER", "build_draft", "load_manifest", "write_draft"]
