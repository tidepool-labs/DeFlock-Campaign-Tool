"""Direct endpoint contracts. All response bytes and transports are synthetic."""
import io
import unittest
import urllib.error
import urllib.request
from unittest.mock import Mock, patch

from campaign_tool import outbox
from campaign_tool.digest import model


class DirectTransport(unittest.TestCase):
    def setUp(self):
        self.draft = outbox.RequestDraft("fixture", "example", 1, "muckrock", "test", "test", "77")
        self.model = model.ModelConfig("https://model.example.invalid/v1")
        self.endpoint = "https://filing.example.invalid/api"
        # No test can invoke the network, including on the previous implementation.
        self.default = self.enterContext(patch.object(urllib.request, "urlopen"))
        self.factory = self.enterContext(patch.object(urllib.request, "build_opener"))

    def file(self, url, **kwargs):
        return outbox.file_muckrock(self.draft, "fixture", base_url=url, **kwargs)

    def test_both_default_transports_require_a_direct_response(self):
        client = self.factory.return_value
        client.open.side_effect = [io.BytesIO(b'{"choices":[{"message":{"content":"{}"}}]}'),
                                   io.BytesIO(b'{"id": 21}')]
        self.default.side_effect = AssertionError("default redirect transport")
        self.assertEqual(model.chat_json(self.model, []), {})
        self.assertEqual(self.file(self.endpoint).channel, "muckrock")
        self.assertEqual([call.args[0].full_url for call in client.open.call_args_list],
                         [self.model.base_url + "/chat/completions", self.endpoint + "/foia/"])
        self.assertEqual(self.factory.call_count, 2)
        for call in self.factory.call_args_list:
            handler = call.args[0]()
            self.assertIsInstance(handler, urllib.request.HTTPRedirectHandler)
            self.assertIsNone(handler.redirect_request(None, None, 302, None, None, None))

    def test_http_policy_preserves_local_models_and_rejects_plain_remote_endpoints(self):
        for url in ("http://127.0.0.1:9999/v1", "http://[::1]/v1", "http://localhost/v1"):
            model.check_config(model.ModelConfig(url))
        with self.assertRaisesRegex(model.ModelError, "HTTPS"):
            model.check_config(model.ModelConfig("http://model.example.invalid/v1"))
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
        reply = io.BytesIO(b'{"choices":[{"message":{"content":"{}"}}]}')
        reply.status = 302
        with self.assertRaisesRegex(model.ModelError, "model HTTP 302"):
            model.chat_json(self.model, [], opener=Mock(return_value=reply))
        self.assertTrue(filing.closed and reply.closed)

    def test_redirect_after_submit_is_inconclusive_and_never_makes_a_receipt(self):
        for status in (301, 302, 303, 307, 308):
            stub = Mock(side_effect=urllib.error.HTTPError(self.endpoint, status, "synthetic", {}, None))
            with self.subTest(status=status), self.assertRaises(outbox.AmbiguousFailure):
                self.file(self.endpoint, opener=stub)
            stub.assert_called_once()
        stub = Mock(side_effect=urllib.error.HTTPError(self.model.base_url, 302, "synthetic", {}, None))
        with self.assertRaisesRegex(model.ModelError, "model HTTP 302"):
            model.chat_json(self.model, [], opener=stub)
        stub.assert_called_once()
