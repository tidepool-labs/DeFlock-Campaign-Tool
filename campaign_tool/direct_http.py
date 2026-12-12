"""HTTP transport for calls that require a direct response from the configured endpoint."""
import urllib.error
import urllib.request


class RefuseRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def read_direct(response):
    """Some adapters return a response for 3xx instead of raising HTTPError."""
    status = getattr(response, "status", None)
    if isinstance(status, int) and 300 <= status < 400:
        raise urllib.error.HTTPError("", status, "redirect refused", {}, None)
    return response.read()


def direct_urlopen(request, timeout):
    """Surface 3xx as HTTPError so the caller can handle an uncertain result."""
    return urllib.request.build_opener(RefuseRedirects).open(request, timeout=timeout)
