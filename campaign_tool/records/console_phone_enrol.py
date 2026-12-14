"""Console /phone/enrol (A6 PR 3): G's phone creates a passkey; the console keeps only its PUBLIC record.

Shown only with ``records panel --phone-enrol-dir DIR`` (journal mode; DIR an absolute owner-only 0700 directory outside
the export, the decisions journal and every other console location), behind the same Host/Origin and Access checks as
every page. GET serves a form carrying a fresh 32-byte server challenge, bound to this console by an HMAC tag and the
CSRF token, and a static same-origin script that calls ``navigator.credentials.create`` (ES256 only, user verification
required, attestation none). POST checks the token, the tag and the full registration (``phone_enrol.parse``), then
stores ONE 0600 record in DIR and shows the key fingerprint. Nothing is trusted, approved or journaled here: the trust
line is made by ``records phone-key line`` and added to the trust file at the attended sitting.
"""
import hmac
import hashlib
import secrets
import time
import urllib.parse

from . import console_layout, phone_enrol
from .outcomes.reading import esc

PATH, SCRIPT_PATH = "/phone/enrol", "/phone/enrol.js"
FIELDS = frozenset({"csrf_token", "challenge", "issued", "tag", "credential_id", "attestation_object", "client_data"})
CHALLENGE_TTL = 600  # seconds a page's challenge stays usable
PAGE_CSP = ("default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; form-action 'self'; base-uri 'none'; "
            "frame-ancestors 'none'")
SCRIPT_HEADERS = (("Content-Type", "text/javascript; charset=utf-8"), ("Cache-Control", "no-store"),
                  ("X-Content-Type-Options", "nosniff"), ("Referrer-Policy", "same-origin"),
                  ("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'"))
TITLE = "Set up this phone for approvals"
SCRIPT = r"""(function () {
  "use strict";
  var form = document.getElementById("phone-enrol");
  var button = document.getElementById("phone-enrol-create");
  var status = document.getElementById("phone-enrol-status");
  if (!form || !button || !status) { return; }
  function bytes(text) {
    var s = text.replace(/-/g, "+").replace(/_/g, "/");
    while (s.length % 4) { s += "="; }
    var raw = atob(s), out = new Uint8Array(raw.length);
    for (var i = 0; i < raw.length; i++) { out[i] = raw.charCodeAt(i); }
    return out;
  }
  function text(buffer) {
    var b = new Uint8Array(buffer), s = "";
    for (var i = 0; i < b.length; i++) { s += String.fromCharCode(b[i]); }
    return btoa(s).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  }
  if (!window.PublicKeyCredential || !navigator.credentials || !navigator.credentials.create) {
    status.textContent = "This browser cannot create a passkey. Nothing was recorded.";
    button.disabled = true;
    return;
  }
  button.addEventListener("click", function () {
    button.disabled = true;
    status.textContent = "Waiting for the passkey...";
    navigator.credentials.create({publicKey: {
      rp: {id: form.getAttribute("data-rp-id"), name: "DeFlock console"},
      user: {id: bytes(form.getAttribute("data-user-id")), name: "deflock-approver", displayName: "DeFlock approver"},
      challenge: bytes(form.elements.challenge.value),
      pubKeyCredParams: [{type: "public-key", alg: -7}],
      authenticatorSelection: {residentKey: "preferred", userVerification: "required"},
      attestation: "none",
      timeout: 120000
    }}).then(function (credential) {
      form.elements.credential_id.value = text(credential.rawId);
      form.elements.attestation_object.value = text(credential.response.attestationObject);
      form.elements.client_data.value = text(credential.response.clientDataJSON);
      status.textContent = "Recording the public key...";
      form.submit();
    }, function () {
      status.textContent = "No passkey was created. Nothing was recorded.";
      button.disabled = false;
    });
  });
}());
"""


def _rp_id(handler):
    """The WebAuthn relying-party id: the request's host, which must be the console's public HTTPS host (an IP or
    loopback address cannot hold a passkey). None otherwise."""
    public = getattr(handler.server, "public_pair", None)
    host = handler.headers.get_all("Host") or []
    return public[0] if public is not None and host == [public[0]] else None


def _tag(handler, rp_id, challenge, issued):
    message = ("%s\n%s\n%s\n%d" % (PATH, rp_id, challenge, issued)).encode("utf-8")
    return hmac.new(handler.server.phone_enrol_key, message, hashlib.sha256).hexdigest()


def _shell(body):
    """The task shell (AGE-3184): plain heading, one main button, details folded."""
    return (console_layout.start(TITLE, page_style=_STYLE, task=True) + body +
            console_layout.run_details("<p>This page reads no records. It only saves the passkey.</p>") +
            console_layout.END + "\n")


# Plain words (AGE-3184, G 12-12): what this page is for and the one thing to do. The trust rules are unchanged: the
# console keeps only the public key, and nothing is trusted until the team adds its line at a sitting with G.
_STYLE = ("button.task-primary{border:0;font:inherit;cursor:pointer}button.task-primary:disabled{opacity:.55;"
          "cursor:default}.fingerprint code{font-size:1.15rem;word-break:break-all}")
PURPOSE = "Do this once, on your own phone. It lets you approve drafts with Face ID or your passcode."
HOW = ("<details class=\"tech\"><summary>What this does</summary><p>The passkey stays on this phone. The console keeps "
       "only its public half, which can check your approvals but cannot make one. Saving it trusts nothing yet: "
       "the team adds it when you next sit down together, after you read its fingerprint aloud. Nothing is approved "
       "or sent from this page.</p></details>")
WRONG_ADDRESS = ("Open this page on your phone, at the console's public address (not this computer's own address). "
                 "Nothing was recorded.")


def _page(handler, rp_id):
    if rp_id is None:
        return _shell("<h1>%s</h1><p class=\"purpose\">%s</p><section class=\"task\"><h2>Open it on your phone</h2>"
                      "<p>%s</p></section>" % (esc(TITLE), esc(PURPOSE), esc(WRONG_ADDRESS)))
    challenge, issued = phone_enrol.b64url(secrets.token_bytes(phone_enrol.CHALLENGE_BYTES)), int(time.time())
    hidden = {"csrf_token": handler.csrf_token(), "challenge": challenge, "issued": str(issued),
              "tag": _tag(handler, rp_id, challenge, issued), "credential_id": "", "attestation_object": "",
              "client_data": ""}
    return _shell((
        "<h1>%s</h1><p class=\"purpose\">%s</p><section class=\"task\"><h2>Create a passkey</h2>"
        "<p>Tap the button, then confirm with Face ID or your passcode.</p>"
        '<form id="phone-enrol" method="post" action="%s" data-rp-id="%s" data-user-id="%s">%s'
        '<button type="button" id="phone-enrol-create" class="task-primary">Create passkey</button>'
        '<p id="phone-enrol-status" role="status"></p></form></section>%s<script src="%s" defer></script>') % (
        esc(TITLE), esc(PURPOSE), PATH, esc(rp_id), phone_enrol.b64url(secrets.token_bytes(16)),
        "".join('<input type="hidden" name="%s" value="%s">' % (esc(k), esc(v)) for k, v in hidden.items()),
        HOW, SCRIPT_PATH))


def serve(handler):
    path = handler.path.partition("?")[0]
    if path not in (PATH, SCRIPT_PATH) or getattr(handler.server, "phone_enrol_dir", None) is None:
        return False
    if path == SCRIPT_PATH:
        data = SCRIPT.encode("utf-8")
        handler.send_response(200)
        for key, value in SCRIPT_HEADERS + (("Content-Length", str(len(data))),):
            handler.send_header(key, value)
        handler.end_headers()
        handler.wfile.write(data)
        return True
    handler._send(200, _page(handler, _rp_id(handler)), csp=PAGE_CSP)
    return True


def post(handler):
    """POST /phone/enrol: store one public record or refuse with nothing stored."""
    directory = getattr(handler.server, "phone_enrol_dir", None)
    if handler.path != PATH or directory is None:
        return False
    fields = handler._body()
    if isinstance(fields, int):
        return handler._fail(fields) or True
    if set(fields) != FIELDS:
        return handler._fail(400) or True
    if not hmac.compare_digest(fields["csrf_token"].encode("utf-8"), handler.server.csrf_token.encode("ascii")):
        return handler._fail(403) or True
    rp_id = _rp_id(handler)
    if rp_id is None:
        return handler._fail(403, detail=WRONG_ADDRESS) or True
    issued, now = fields["issued"], int(time.time())
    if not (issued.isascii() and issued.isdigit() and len(issued) <= 12
            and now - CHALLENGE_TTL <= int(issued) <= now + 5
            and hmac.compare_digest(fields["tag"].encode("utf-8"),
                                    _tag(handler, rp_id, fields["challenge"], int(issued)).encode("ascii"))):
        return handler._fail(403, detail="The page expired. Nothing was recorded. Reload it and try again.") or True
    try:
        values = [phone_enrol.unb64url(fields[k]) for k in ("challenge", "credential_id", "attestation_object",
                                                             "client_data")]
        name, parsed = phone_enrol.store(directory, rp_id, *values)
    except phone_enrol.EnrolError as error:
        # The short reason stays at the end for the team; G reads the sentence before it.
        return handler._fail(400, detail="This phone's passkey could not be used. Nothing was recorded. Reload the "
                             "page and try again; if it fails again, tell the team (reason: %s)." % error) or True
    except phone_enrol.RecordLeftBehind:  # before OSError: it is one. Never claim "nothing was recorded" here
        return handler._fail(503, detail="The passkey could not be saved cleanly and part of it may remain on the "
                             "console. Do not rely on it. Tell the team so they can check.") or True
    except (OSError, ValueError):
        return handler._fail(503, detail="The console could not save the passkey right now. Nothing was recorded. "
                             "Tell the team.") or True
    handler._send(200, _shell(
        "<h1>Passkey saved</h1><section class=\"task\"><h2>One step left</h2><p>When you next sit down with the team, "
        "read these characters aloud. Until the team adds the passkey, nothing is trusted, approved or sent.</p>"
        "<p class=\"fingerprint\"><code id=\"phone-enrol-fingerprint\">%s</code></p></section>"
        "<p><a href=\"/\">Back to Home</a></p><details class=\"tech\"><summary>Technical details</summary>"
        "<p>Fingerprint: <code>%s</code></p><p>Saved record: <code>%s</code></p></details>"
        # The characters G reads are the fingerprint without its "SHA256:" label, as `ssh-keygen -l` prints them.
        % (esc(parsed["fingerprint"].partition(":")[2]), esc(parsed["fingerprint"]),
           esc(urllib.parse.quote(name)))))
    return True
