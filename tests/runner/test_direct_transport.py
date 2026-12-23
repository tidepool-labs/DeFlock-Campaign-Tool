"""Direct endpoint contracts. All response bytes and transports are synthetic."""
import io
import unittest
import urllib.error
import urllib.request
from unittest.mock import Mock, patch

from campaign_tool import outbox


class DirectTransport(unittest.TestCase):
    def setUp(self):
        self.draft = outbox.RequestDraft("fixture", "example", 1, "muckrock", "test", "test", "77")
        self.endpoint = "https://filing.example.invalid/api"
        # No test can invoke the network, including on the previous implementation.
        self.default = self.enterContext(patch.object(urllib.request, "urlopen"))
        self.factory = self.enterContext(patch.object(urllib.request, "build_opener"))

    def file(self, url, **kwargs):
        return outbox.file_muckrock(self.draft, "fixture", base_url=url, **kwargs)

    def test_default_transport_requires_a_direct_response(self):
        client = self.factory.return_value
        client.open.side_effect = [io.BytesIO(b'{"id": 21}')]
        self.default.side_effect = AssertionError("default redirect transport")
        self.assertEqual(self.file(self.endpoint).channel, "muckrock")
        self.assertEqual([call.args[0].full_url for call in client.open.call_args_list],
                         [self.endpoint + "/foia/"])
        self.assertEqual(self.factory.call_count, 1)
        for call in self.factory.call_args_list:
            handler = call.args[0]()
            self.assertIsInstance(handler, urllib.request.HTTPRedirectHandler)
            self.assertIsNone(handler.redirect_request(None, None, 302, None, None, None))

    def test_http_policy_rejects_plain_remote_endpoints(self):
        stub = Mock(return_value=io.BytesIO(b'{"id": 21}'))
        for url in ("http://filing.example.invalid/api", "https://", self.endpoint + "?x=1", self.endpoint + "#x"):
            with self.subTest(url=url), self.assertRaisesRegex(ValueError, "HTTPS"):
                self.file(url, opener=stub)
        stub.assert_not_called()
        self.default.assert_not_called()
        self.factory.assert_not_called()

    def test_redirect_response_body_is_never_used_as_a_success_receipt(self):
        filing = io.BytesIO(b'{"id": 21}')
        filing.status = 302
        with self.assertRaises(outbox.AmbiguousFailure):
            self.file(self.endpoint, opener=Mock(return_value=filing))
        self.assertTrue(filing.closed)

    def test_redirect_after_submit_is_inconclusive_and_never_makes_a_receipt(self):
        for status in (301, 302, 303, 307, 308):
            stub = Mock(side_effect=urllib.error.HTTPError(self.endpoint, status, "synthetic", {}, None))
            with self.subTest(status=status), self.assertRaises(outbox.AmbiguousFailure):
                self.file(self.endpoint, opener=stub)
            stub.assert_called_once()
