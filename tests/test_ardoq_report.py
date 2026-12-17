import base64
import importlib.util
import io
import json
import os
import socket
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import Mock, patch


spec = importlib.util.spec_from_file_location(
    "ardoq_report", Path(__file__).parents[1] / "lambda" / "ardoq_report" / "lambda_function.py"
)
api = importlib.util.module_from_spec(spec)
spec.loader.exec_module(api)

ENV = {
    "ENTRA_TENANT_ID": "tenant",
    "ENTRA_API_AUDIENCE": "audience",
    "ENTRA_ALLOWED_CLIENT_IDS": '["consumer"]',
    "ENTRA_REQUIRED_ROLE": "IH.Ardoq.Access",
    "ARDOQ_API_URL": "https://ardoq.example/api/v2/reports",
    "DOWNSTREAM_TIMEOUT_SECONDS": "5",
    "MAXIMUM_RESPONSE_BYTES": "5242880",
}
CLAIMS = {
    "iss": "https://login.microsoftonline.com/tenant/v2.0",
    "tid": "tenant",
    "aud": "audience",
    "ver": "2.0",
    "idtyp": "app",
    "roles": "[IH.Ardoq.Access]",
    "azp": "consumer",
}


def event():
    return {
        "rawPath": "/v1/ardoq/reports",
        "headers": {"X-Ardoq-Token": "ardoq-token", "authorization": "Bearer entra-token"},
        "requestContext": {
            "requestId": "request-1",
            "http": {"method": "POST"},
            "authorizer": {"jwt": {"claims": dict(CLAIMS)}},
        },
        "body": json.dumps({"filters": {"name": "Target report"}}),
    }


def provider_response(payload):
    response = Mock()
    response.read.return_value = json.dumps(payload).encode()
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    return response


class ArdoqReportTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, ENV, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.opener = Mock()
        opener_patch = patch.object(api.urllib.request, "build_opener", return_value=self.opener)
        opener_patch.start()
        self.addCleanup(opener_patch.stop)

    def test_exact_name_filters_all_matches_and_forwards_only_ardoq_token(self):
        self.opener.open.return_value = provider_response({
            "values": [
                {"name": "Target report", "_id": "1"},
                {"name": "Target report extra", "_id": "2"},
                {"name": "Target report", "_id": "3"},
            ]
        })
        result = api.lambda_handler(event(), None)
        self.assertEqual(200, result["statusCode"])
        self.assertEqual(["1", "3"], [item["_id"] for item in json.loads(result["body"])["values"]])
        request = self.opener.open.call_args.args[0]
        self.assertEqual("GET", request.get_method())
        self.assertEqual("https://ardoq.example/api/v2/reports", request.full_url)
        self.assertEqual("Token token=ardoq-token", request.get_header("Authorization"))
        self.assertNotIn("entra-token", str(request.header_items()))
        self.assertEqual(5, self.opener.open.call_args.kwargs["timeout"])
        self.assertEqual("no-store", result["headers"]["cache-control"])

    def test_no_match_returns_empty_array(self):
        self.opener.open.return_value = provider_response({"values": [{"name": "Other"}]})
        result = api.lambda_handler(event(), None)
        self.assertEqual(200, result["statusCode"])
        self.assertEqual({"values": []}, json.loads(result["body"]))

    def test_missing_or_malformed_ardoq_token_does_not_call_provider(self):
        for token in [None, "", "two tokens", "one,two", "bad\r\nheader"]:
            with self.subTest(token=token):
                request = event()
                request["headers"]["X-Ardoq-Token"] = token
                self.assertEqual(400, api.lambda_handler(request, None)["statusCode"])
        self.opener.open.assert_not_called()

    def test_missing_or_invalid_claims_are_denied(self):
        for key, value in [
            ("iss", "wrong"), ("tid", "wrong"), ("aud", "wrong"), ("ver", "1.0"),
            ("idtyp", "user"), ("roles", "[IH.Ardoq.AccessExtra]"),
            ("azp", "other"), ("scp", "delegated"),
        ]:
            with self.subTest(key=key):
                request = event()
                request["requestContext"]["authorizer"]["jwt"]["claims"][key] = value
                self.assertEqual(403, api.lambda_handler(request, None)["statusCode"])
        request = event()
        request["requestContext"]["authorizer"] = {}
        self.assertEqual(403, api.lambda_handler(request, None)["statusCode"])
        self.opener.open.assert_not_called()

    def test_gateway_role_formats_and_malformed_roles(self):
        for role in [["Other", "IH.Ardoq.Access"], '["IH.Ardoq.Access"]', "[Other, IH.Ardoq.Access]"]:
            with self.subTest(role=role):
                request = event()
                request["requestContext"]["authorizer"]["jwt"]["claims"]["roles"] = role
                self.assertTrue(api._authorised(request))
        for role in ["[IH.Ardoq.Access", ["IH.Ardoq.Access", 1], None]:
            with self.subTest(role=role):
                request = event()
                request["requestContext"]["authorizer"]["jwt"]["claims"]["roles"] = role
                self.assertFalse(api._authorised(request))

    def test_invalid_configuration_fails_closed(self):
        for config in [
            {"ENTRA_ALLOWED_CLIENT_IDS": "[]"}, {"ENTRA_REQUIRED_ROLE": "Other"},
            {"ARDOQ_API_URL": "http://ardoq.example"},
            {"ARDOQ_API_URL": "https://app.ardoq.com/api/v2/reports"},
            {"DOWNSTREAM_TIMEOUT_SECONDS": "nan"},
            {"MAXIMUM_RESPONSE_BYTES": "5242881"},
        ]:
            with self.subTest(config=config), patch.dict(os.environ, config):
                self.assertEqual(503, api.lambda_handler(event(), None)["statusCode"])
        self.opener.open.assert_not_called()

    def test_invalid_request_and_base64_body(self):
        request = event()
        request["body"] = '{"workspaceId":"unsupported","filters":{"name":"Target report"}}'
        self.assertEqual(400, api.lambda_handler(request, None)["statusCode"])
        request = event()
        request["body"] = base64.b64encode(request["body"].encode()).decode()
        request["isBase64Encoded"] = True
        self.opener.open.return_value = provider_response({"values": []})
        self.assertEqual(200, api.lambda_handler(request, None)["statusCode"])

    def test_ardoq_errors_are_sanitised(self):
        for provider_status, expected in [(401, 502), (403, 502), (302, 502), (429, 503), (500, 502)]:
            with self.subTest(provider_status=provider_status):
                self.opener.open.side_effect = urllib.error.HTTPError(
                    "https://ardoq.example", provider_status, "ardoq-token", {}, io.BytesIO(b"secret")
                )
                with self.assertLogs(api.LOGGER, level="WARNING") as logs:
                    result = api.lambda_handler(event(), None)
                self.assertEqual(expected, result["statusCode"])
                self.assertNotIn("ardoq-token", result["body"])
                self.assertNotIn("secret", result["body"])
                self.assertNotIn("ardoq-token", str(logs.output))
                self.assertNotIn("secret", str(logs.output))

    def test_redirects_are_not_followed(self):
        self.assertIsNone(api.NoRedirect().redirect_request(None, None, 302, "", {}, "https://other.example"))

    def test_timeout_and_invalid_provider_response(self):
        self.opener.open.side_effect = socket.timeout()
        self.assertEqual(504, api.lambda_handler(event(), None)["statusCode"])
        self.opener.open.side_effect = ConnectionResetError("ardoq-token")
        with self.assertLogs(api.LOGGER, level="WARNING") as logs:
            result = api.lambda_handler(event(), None)
        self.assertEqual(502, result["statusCode"])
        self.assertNotIn("ardoq-token", str(logs.output))
        self.opener.open.side_effect = None
        self.opener.open.return_value = provider_response({"values": "invalid"})
        self.assertEqual(502, api.lambda_handler(event(), None)["statusCode"])
        self.opener.open.return_value.read.return_value = b'{"values":[{"name":"Target report","value":NaN}]}'
        self.assertEqual(502, api.lambda_handler(event(), None)["statusCode"])
        self.opener.open.return_value.read.return_value = b'{"values":[{"name":"Target report","value":1e400}]}'
        self.assertEqual(502, api.lambda_handler(event(), None)["statusCode"])

    def test_response_byte_limit_applies_to_provider_and_lambda_envelope(self):
        with patch.dict(os.environ, {"MAXIMUM_RESPONSE_BYTES": "128"}):
            response = provider_response({"values": [{"name": "Target report", "value": "a" * 150}]})
            self.opener.open.return_value = response
            self.assertEqual(502, api.lambda_handler(event(), None)["statusCode"])
            response.read.assert_called_once_with(129)
            self.opener.open.return_value = provider_response({"values": [{"name": "Target report"}]})
            self.assertEqual(502, api.lambda_handler(event(), None)["statusCode"])

    def test_five_mib_provider_boundary(self):
        prefix = b'{"values":[]}'
        response = provider_response({})
        response.read.return_value = prefix + b" " * (api.MAX_RESPONSE_BYTES - len(prefix))
        self.opener.open.return_value = response
        self.assertEqual(200, api.lambda_handler(event(), None)["statusCode"])
        response.read.return_value += b" "
        self.assertEqual(502, api.lambda_handler(event(), None)["statusCode"])


if __name__ == "__main__":
    unittest.main()
