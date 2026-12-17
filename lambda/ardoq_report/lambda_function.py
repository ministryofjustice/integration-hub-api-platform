"""List Ardoq report definitions for an authorised consumer."""

import base64
import binascii
import http.client
import json
import logging
import math
import os
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
import uuid


REPORTS_PATH = "/v1/ardoq/reports"
REQUIRED_ROLE = "IH.Ardoq.Access"
MAX_RESPONSE_BYTES = 5 * 1024 * 1024
CORRELATION_ID = re.compile(r"^[A-Za-z0-9._:/-]{1,128}$")
TOKEN = re.compile(r"^[!-~]+$")
LOGGER = logging.getLogger()
LOGGER.setLevel(logging.INFO)


class ConfigurationError(ValueError):
    pass


class ProviderError(Exception):
    def __init__(self, status, code, message):
        self.status = status
        self.code = code
        self.message = message


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _roles(value):
    if isinstance(value, str):
        text = value.strip()
        try:
            value = json.loads(text)
        except ValueError:
            if text.startswith("[") != text.endswith("]"):
                return []
            if text.startswith("["):
                text = text[1:-1]
            value = [role.strip() for role in text.split(",")]
            if not all(re.fullmatch(r"[A-Za-z0-9._:-]+", role) for role in value):
                return []
        if isinstance(value, str):
            value = [value]
    return value if isinstance(value, list) and all(isinstance(role, str) for role in value) else []


def _authorised(event):
    tenant = os.getenv("ENTRA_TENANT_ID", "").strip()
    audience = os.getenv("ENTRA_API_AUDIENCE", "").strip()
    role = os.getenv("ENTRA_REQUIRED_ROLE", "").strip()
    try:
        allowed = json.loads(os.getenv("ENTRA_ALLOWED_CLIENT_IDS", ""))
    except ValueError as error:
        raise ConfigurationError("Invalid authentication configuration") from error
    if (
        not tenant
        or not audience
        or role != REQUIRED_ROLE
        or not isinstance(allowed, list)
        or not allowed
        or not all(isinstance(client, str) and client.strip() for client in allowed)
    ):
        raise ConfigurationError("Invalid authentication configuration")

    claims = event.get("requestContext", {}).get("authorizer", {}).get("jwt", {}).get("claims")
    if not isinstance(claims, dict):
        return False
    return (
        claims.get("iss") == f"https://login.microsoftonline.com/{tenant}/v2.0"
        and claims.get("tid") == tenant
        and claims.get("aud") == audience
        and claims.get("ver") == "2.0"
        and claims.get("idtyp") == "app"
        and "scp" not in claims
        and role in _roles(claims.get("roles"))
        and claims.get("azp") in allowed
    )


def _configuration():
    url = os.getenv("ARDOQ_API_URL", "").strip()
    try:
        parsed = urllib.parse.urlsplit(url)
        timeout = float(os.getenv("DOWNSTREAM_TIMEOUT_SECONDS", ""))
        maximum = int(os.getenv("MAXIMUM_RESPONSE_BYTES", ""))
        port = parsed.port
    except ValueError as error:
        raise ConfigurationError("Invalid Ardoq configuration") from error
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or not re.fullmatch(r"[A-Za-z0-9.-]+", parsed.hostname)
        or parsed.hostname.rstrip(".").lower() == "app.ardoq.com"
        or any(not 33 <= ord(character) <= 126 for character in url)
        or parsed.username is not None
        or parsed.password is not None
        or port not in (None, 443)
        or parsed.query
        or parsed.fragment
        or not math.isfinite(timeout)
        or not 0 < timeout < 10
        or not 0 < maximum <= MAX_RESPONSE_BYTES
    ):
        raise ConfigurationError("Invalid Ardoq configuration")
    return url, timeout, maximum


def _request_name(event):
    body = event.get("body")
    if not isinstance(body, str) or not body:
        raise ValueError("A JSON request body is required")
    if event.get("isBase64Encoded"):
        try:
            body = base64.b64decode(body, validate=True).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError) as error:
            raise ValueError("Request body is not valid base64") from error
    try:
        payload = json.loads(body)
    except json.JSONDecodeError as error:
        raise ValueError("Request body is not valid JSON") from error
    if not isinstance(payload, dict) or set(payload) != {"filters"}:
        raise ValueError("Request body must contain only filters")
    filters = payload["filters"]
    if not isinstance(filters, dict) or set(filters) != {"name"}:
        raise ValueError("Filters must contain only name")
    name = filters["name"]
    if not isinstance(name, str) or not name.strip() or len(name) > 256:
        raise ValueError("Report name must be a non-empty string of at most 256 characters")
    return name


def _invalid_json_constant(_value):
    raise ValueError("Invalid JSON constant")


def _parse_float(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Invalid JSON number")
    return number


def _fetch_reports(url, token, timeout, maximum):
    request = urllib.request.Request(
        url,
        headers={"Authorization": f"Token token={token}", "Accept": "application/json"},
        method="GET",
    )
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=timeout) as response:
            raw = response.read(maximum + 1)
    except urllib.error.HTTPError as error:
        status = error.code
        error.close()
        if status == 429:
            raise ProviderError(503, "provider_rate_limited", "Ardoq is temporarily busy") from error
        raise ProviderError(502, "provider_error", "Ardoq could not complete the request") from error
    except (TimeoutError, socket.timeout) as error:
        raise ProviderError(504, "provider_timeout", "Ardoq timed out") from error
    except urllib.error.URLError as error:
        if isinstance(error.reason, (TimeoutError, socket.timeout)):
            raise ProviderError(504, "provider_timeout", "Ardoq timed out") from error
        raise ProviderError(502, "provider_unavailable", "Ardoq is unavailable") from error
    except (OSError, http.client.HTTPException) as error:
        raise ProviderError(502, "provider_unavailable", "Ardoq is unavailable") from error
    if len(raw) > maximum:
        raise ProviderError(502, "provider_response_too_large", "Ardoq response is too large")
    try:
        payload = json.loads(raw, parse_constant=_invalid_json_constant, parse_float=_parse_float)
    except (UnicodeDecodeError, ValueError) as error:
        raise ProviderError(502, "provider_invalid_response", "Ardoq returned an invalid response") from error
    if not isinstance(payload, dict) or not isinstance(payload.get("values"), list):
        raise ProviderError(502, "provider_invalid_response", "Ardoq returned an invalid response")
    if not all(isinstance(report, dict) for report in payload["values"]):
        raise ProviderError(502, "provider_invalid_response", "Ardoq returned an invalid response")
    return payload["values"]


def _response(status, body, request_id):
    return {
        "statusCode": status,
        "headers": {
            "content-type": "application/json",
            "x-correlation-id": request_id,
            "cache-control": "no-store",
        },
        "body": json.dumps(body, separators=(",", ":"), allow_nan=False),
    }


def _error(status, code, message, request_id):
    LOGGER.warning("Ardoq report request failed: %s", code)
    return _response(status, {"requestId": request_id, "error": {"code": code, "message": message}}, request_id)


def lambda_handler(event, context):
    headers = {str(key).lower(): value for key, value in (event.get("headers") or {}).items()}
    candidate = headers.get("x-correlation-id")
    request_id = (
        candidate
        if isinstance(candidate, str) and CORRELATION_ID.fullmatch(candidate)
        else event.get("requestContext", {}).get("requestId") or getattr(context, "aws_request_id", None) or str(uuid.uuid4())
    )
    http = event.get("requestContext", {}).get("http", {})
    if http.get("method") != "POST" or event.get("rawPath") != REPORTS_PATH:
        return _error(404, "not_found", "Route not found", request_id)
    try:
        if not _authorised(event):
            return _error(403, "forbidden", "Application is not authorised to access Ardoq", request_id)
        url, timeout, maximum = _configuration()
    except ConfigurationError:
        return _error(503, "service_misconfigured", "The service is not configured", request_id)
    token = headers.get("x-ardoq-token")
    if not isinstance(token, str) or not TOKEN.fullmatch(token) or "," in token:
        return _error(400, "invalid_ardoq_token", "A valid Ardoq token is required", request_id)
    try:
        name = _request_name(event)
    except ValueError as error:
        return _error(400, "invalid_request", str(error), request_id)
    try:
        reports = _fetch_reports(url, token, timeout, maximum)
    except ProviderError as error:
        return _error(error.status, error.code, error.message, request_id)
    response = _response(200, {"values": [report for report in reports if report.get("name") == name]}, request_id)
    if len(json.dumps(response, separators=(",", ":")).encode("utf-8")) > maximum:
        return _error(502, "provider_response_too_large", "Ardoq response is too large", request_id)
    return response
