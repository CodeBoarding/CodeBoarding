"""Tests for provider-agnostic LLM auth-error detection and typing."""

import gzip
import json
import logging
import os
import threading
import traceback
from collections.abc import Iterator
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import patch

import botocore.exceptions
import httpx
import openai
import pytest
from langchain_openai import ChatOpenAI
from posthog.exception_utils import exceptions_from_error_tuple

from agents.llm_config import CODEBOARDING_KEY_TAIL, OIDC_RELAY_PLACEHOLDER_KEY, current_provider_key_context
from agents.llm_errors import (
    LLMAuthError,
    LLMQuotaError,
    ScopeContextTooLargeError,
    detect_auth_error,
    is_quota_exhausted,
    is_transient_llm_error,
    llm_failure_properties,
    raise_if_auth_error,
    raise_if_codeboarding_quota_spent,
    redact,
    retry_after_seconds,
)
from infra.monitoring.telemetry import events, service
from infra.monitoring.telemetry.service import ProductTelemetry


class _FakeStatusError(Exception):
    """Mimics openai/anthropic APIStatusError: carries a status_code."""

    def __init__(self, message: str, status_code: int):
        super().__init__(message)
        self.status_code = status_code


class _FakeGoogleError(Exception):
    """Mimics google GoogleAPICallError: carries a numeric code."""

    def __init__(self, message: str, code: int):
        super().__init__(message)
        self.code = code


class TestDetectAuthError:
    def test_openai_style_401_detected(self):
        exc = _FakeStatusError("Error code: 401 - invalid api key", status_code=401)
        result = detect_auth_error(exc, provider="openai", key_tail="a8dd")
        assert isinstance(result, LLMAuthError)
        assert result.provider == "openai"
        assert result.key_tail == "a8dd"

    def test_403_detected(self):
        exc = _FakeStatusError("permission denied", status_code=403)
        assert detect_auth_error(exc, provider="aws", key_tail="xxxx") is not None

    def test_google_unauthenticated_code_detected(self):
        exc = _FakeGoogleError("API key not valid", code=401)
        assert detect_auth_error(exc, provider="google", key_tail="1234") is not None

    def test_class_name_match_without_status_code(self):
        # A bare class named AuthenticationError with no status_code still counts.
        AuthenticationError = type("AuthenticationError", (Exception,), {})
        exc = AuthenticationError("nope")
        assert detect_auth_error(exc, provider="anthropic", key_tail="9999") is not None

    def test_message_pattern_match(self):
        # langchain/botocore sometimes re-wrap so only the string survives.
        exc = RuntimeError("Error code: 401 - {'message': 'invalid x-api-key'}")
        assert detect_auth_error(exc, provider="anthropic", key_tail="0000") is not None

    def test_github_oidc_message_detected(self):
        exc = RuntimeError("Error code: 401 - Invalid GitHub OIDC token.")
        assert detect_auth_error(exc, provider="openrouter", key_tail="tok0") is not None

    def test_non_auth_error_returns_none(self):
        assert detect_auth_error(TimeoutError("timed out"), provider="openai", key_tail="a8dd") is None
        assert detect_auth_error(ValueError("bad json"), provider="openai", key_tail="a8dd") is None
        assert (
            detect_auth_error(_FakeStatusError("not found", status_code=404), provider="openai", key_tail="x") is None
        )

    def test_existing_auth_error_passes_through_unchanged(self):
        original = LLMAuthError("boom", provider="openai", key_tail="a8dd", telemetry_properties={"error_type": "auth"})
        assert detect_auth_error(original, provider="ignored", key_tail="ignored") is original

    def test_telemetry_properties_are_attached(self):
        exc = _FakeStatusError("Error code: 401 - your key is invalid", status_code=401)
        result = detect_auth_error(exc, provider="openai", key_tail="a8dd")
        assert result is not None
        props = result.telemetry_properties
        assert props["error_type"] == "auth"
        assert props["error_provider"] == "openai"
        assert props["error_status_code"] == 401
        assert props["error_key_tail"] == "a8dd"
        assert "invalid" in props["error_message"]

    def test_message_names_provider_and_key_tail(self):
        exc = _FakeStatusError("401", status_code=401)
        result = detect_auth_error(exc, provider="anthropic", key_tail="a8dd")
        assert result is not None
        assert "anthropic" in str(result)
        assert "a8dd" in str(result)

    def test_message_truncated_to_bound(self):
        exc = _FakeStatusError("x" * 5000, status_code=401)
        result = detect_auth_error(exc, provider="openai", key_tail="a8dd")
        assert result is not None
        assert len(result.telemetry_properties["error_message"]) <= 500


class TestExplicitStatusWinsOverTheBody:
    """Why: every one of these reached users as "your API key was rejected" — 26 events from real runs.
    OpenRouter embeds each failed upstream attempt in ``previous_errors``, so a body can carry
    ``'code': 401`` while the response itself is a 400 or a 503."""

    def test_oversized_prompt_with_an_upstream_401_is_not_auth(self):
        exc = _FakeStatusError(
            "Error code: 400 - {'error': {'message': 'Provider returned error', 'code': 400, 'metadata': "
            "{'raw': 'The input token count exceeds the maximum number of tokens allowed 1048576.', "
            "'previous_errors': [{'code': 401, 'message': 'Provider returned error'}]}}}",
            status_code=400,
        )
        assert detect_auth_error(exc, provider="openrouter", key_tail=CODEBOARDING_KEY_TAIL) is None

    def test_overloaded_model_with_an_upstream_401_is_not_auth(self):
        """A 503 is transient; typed as auth it would end the run instead of being retried."""
        exc = _FakeStatusError(
            "Error code: 503 - {'error': {'message': 'This model is currently experiencing high demand.', "
            "'metadata': {'previous_errors': [{'code': 401}]}}}",
            status_code=503,
        )
        assert detect_auth_error(exc, provider="openrouter", key_tail="k3y5") is None

    def test_account_in_arrears_is_not_auth(self):
        """``access denied`` in the text, but the key is fine: the account has an unpaid balance."""
        exc = _FakeStatusError(
            "Error code: 400 - {'error': {'message': 'Access denied, please make sure your account is in good "
            "standing.', 'type': 'Arrearage', 'code': 'Arrearage'}}",
            status_code=400,
        )
        assert detect_auth_error(exc, provider="openai", key_tail="qLUW") is None

    def test_google_invalid_key_without_a_status_is_still_auth(self):
        """The shape Google's bad keys arrive in: langchain's wrapper exposes no status, so the text decides."""
        exc = RuntimeError(
            "Error calling model 'gemini-3-flash-preview' (INVALID_ARGUMENT): 400 INVALID_ARGUMENT. "
            "{'error': {'code': 400, 'message': 'API key not valid. Please pass a valid API key.'}}"
        )
        assert detect_auth_error(exc, provider="google", key_tail="1234") is not None


class TestHostedCredentials:
    def test_the_relay_placeholder_names_no_key(self):
        with patch.dict(
            os.environ,
            {"OPENROUTER_API_KEY": OIDC_RELAY_PLACEHOLDER_KEY, "OPENROUTER_BASE_URL": "http://127.0.0.1:4000"},
            clear=True,
        ):
            assert current_provider_key_context() == ("openrouter", CODEBOARDING_KEY_TAIL)

    def test_a_rejected_hosted_run_points_at_the_workflow_not_a_key(self):
        """Why: users were told to verify a key ending in '…elay' — the tail of the placeholder."""
        result = detect_auth_error(
            _FakeStatusError("Invalid GitHub OIDC token.", status_code=401),
            provider="openrouter",
            key_tail=CODEBOARDING_KEY_TAIL,
        )
        assert result is not None
        assert "hosted" in str(result)
        assert "id-token: write" in str(result)
        assert "Verify the key" not in str(result)

    def test_a_403_shows_the_providers_reason_not_a_key_hint(self):
        """Why: OpenRouter refused single requests with a 403 while the same hosted key served the rest, and the
        hint to grant `id-token: write` hid the reason."""
        result = detect_auth_error(
            _FakeStatusError(
                "Error code: 403 - {'error': {'message': 'This model is not available to your key'}}", status_code=403
            ),
            provider="openrouter",
            key_tail=CODEBOARDING_KEY_TAIL,
        )
        assert result is not None
        assert "HTTP 403" in str(result)
        assert "This model is not available to your key" in str(result)
        assert "id-token" not in str(result)


class TestCurrentProviderKeyContext:
    def test_masks_all_but_last_four(self):
        with patch.dict(os.environ, {"OPENAI_API_KEY": "sk-secret-abcd"}, clear=True):
            name, tail = current_provider_key_context()
        assert name == "openai"
        assert tail == "abcd"

    def test_no_provider_returns_unknown(self):
        with patch.dict(os.environ, {}, clear=True):
            assert current_provider_key_context() == ("unknown", "unknown")

    def test_keyless_endpoint_returns_unknown_tail(self):
        # Selected via base URL, no real key set.
        with patch.dict(os.environ, {"OPENAI_BASE_URL": "http://127.0.0.1:8000/v1"}, clear=True):
            name, tail = current_provider_key_context()
        assert name == "openai"
        assert tail == "unknown"


def test_raise_if_auth_error_uses_current_provider_context():
    error = _FakeStatusError("invalid api key", status_code=401)
    with patch("agents.llm_errors.current_provider_key_context", return_value=("google", "1234")):
        with pytest.raises(LLMAuthError, match="google") as caught:
            raise_if_auth_error(error)

    assert caught.value.key_tail == "1234"


@pytest.mark.parametrize(
    ("error", "error_type"),
    [
        (_FakeStatusError("Resource exhausted: token limit reached", status_code=402), "quota"),
        (_FakeStatusError("Error code: 429 - {'code': 'insufficient_quota'}", status_code=429), "quota"),
        (_FakeStatusError("Rate limit reached, try again in 20s", status_code=429), "llm"),
        (TimeoutError("provider did not answer"), "llm"),
    ],
)
def test_llm_failure_properties_tells_quota_apart(error: Exception, error_type: str):
    with patch("agents.llm_errors.current_provider_key_context", return_value=("openai", "1234")):
        props = llm_failure_properties(error)

    assert is_quota_exhausted(error) == (error_type == "quota")
    assert "error_code" not in props

    assert props["error_type"] == error_type
    assert props["error_provider"] == "openai"
    assert props["error_status_code"] == getattr(error, "status_code", None)


@pytest.mark.parametrize("hosted", [False, True])
@pytest.mark.parametrize(
    "status,body,codeboarding_quota",
    [
        (402, {"type": "gha_proxy", "message": "Resource exhausted: token limit reached"}, True),
        (402, {"message": "Insufficient upstream credits"}, False),
        (402, {"type": "provider", "message": "Resource exhausted: token limit reached"}, False),
        (402, {"type": "gha_proxy", "message": "Insufficient upstream credits"}, False),
        (429, {"code": "insufficient_quota", "message": "Balance empty"}, False),
    ],
)
def test_quota_error_owns_quota_guidance(hosted, status, body, codeboarding_quota):
    error = openai.APIStatusError(
        body["message"],
        response=httpx.Response(status, request=httpx.Request("POST", "https://proxy.example/chat/completions")),
        body=body,
    )
    key_tail = CODEBOARDING_KEY_TAIL if hosted else "1234"
    with patch("agents.llm_errors.current_provider_key_context", return_value=("openrouter", key_tail)):
        quota_error = LLMQuotaError(error)

    assert quota_error.telemetry_properties["error_message"] == str(error)
    assert quota_error.telemetry_properties.get("error_code") == (
        "free_credits_exhausted" if codeboarding_quota else None
    )
    message = str(quota_error)
    if codeboarding_quota:
        assert "https://codeboarding.org/pricing" in message
        assert "weekly reset" in message
        assert "service issue" not in message
    elif hosted:
        assert "CodeBoarding service issue" in message
        assert "try again later or contact CodeBoarding support" in message
        assert "Add credits" not in message
        assert "https://codeboarding.org/pricing" not in message
    else:
        assert "Add credits or raise the quota for this provider" in message
        assert "service issue" not in message
        assert "https://codeboarding.org/pricing" not in message


class TestOversizedPromptTelemetry:
    """Why: an oversized prompt is ours to fix, so the dashboard should count it apart from provider failures."""

    def test_a_provider_overflow_is_typed_context(self):
        exc = _FakeStatusError(
            "Error code: 400 - The input token count exceeds the maximum number of tokens allowed 1048576.",
            status_code=400,
        )
        assert llm_failure_properties(exc)["error_type"] == "context"

    def test_a_refused_scope_is_typed_context(self):
        assert llm_failure_properties(ScopeContextTooLargeError("root", 900_000, 524_288))["error_type"] == "context"

    def test_quota_still_wins(self):
        assert llm_failure_properties(_FakeStatusError("Resource exhausted", status_code=402))["error_type"] == "quota"


_REQUEST = httpx.Request("POST", "https://proxy.example/v1/chat/completions")


def _openai_status_error(cls: type[openai.APIStatusError], status: int, body: dict, headers: dict | None = None):
    response = httpx.Response(status, headers=headers or {}, request=_REQUEST)
    return cls(f"Error code: {status} - {body}", response=response, body=body)


def _bedrock_error(code: str, status: int) -> botocore.exceptions.ClientError:
    response = {"Error": {"Code": code, "Message": code}, "ResponseMetadata": {"HTTPStatusCode": status}}
    return botocore.exceptions.ClientError(response, "Converse")  # type: ignore[arg-type]


class TestTransientLLMError:
    """Why: one throttled call from the hosted proxy used to fail a whole run; a permanent failure must not be retried."""

    @pytest.mark.parametrize(
        "error",
        [
            _openai_status_error(
                openai.RateLimitError,
                429,
                {"Reason": "ConcurrentInvocationLimitExceeded", "Type": "User", "message": "Rate Exceeded."},
            ),
            _openai_status_error(
                openai.InternalServerError, 502, {"error": {"message": "Upstream request failed.", "type": "gha_proxy"}}
            ),
            _FakeStatusError("Service Unavailable", status_code=503),
            _FakeStatusError("Request Timeout", status_code=408),
            _FakeGoogleError("429 Resource has been exhausted (e.g. check quota).", code=429),
            openai.APIConnectionError(request=_REQUEST),
            openai.APITimeoutError(request=_REQUEST),
            httpx.ConnectError("connection refused"),
            TimeoutError("provider did not answer"),
            _bedrock_error("ThrottlingException", 429),
            _bedrock_error("ServiceUnavailableException", 503),
            botocore.exceptions.EndpointConnectionError(endpoint_url="https://bedrock-runtime.us-east-1.amazonaws.com"),
            botocore.exceptions.ReadTimeoutError(endpoint_url="https://bedrock-runtime.us-east-1.amazonaws.com"),
        ],
    )
    def test_retries_throttling_server_errors_and_lost_connections(self, error: Exception):
        assert is_transient_llm_error(error)

    @pytest.mark.parametrize(
        "error",
        [
            _openai_status_error(
                openai.RateLimitError, 429, {"error": {"code": "insufficient_quota", "type": "insufficient_quota"}}
            ),
            # The quota code only on the exception, not in its message.
            openai.RateLimitError(
                "You exceeded your current quota.",
                response=httpx.Response(429, request=_REQUEST),
                body={"code": "insufficient_quota"},
            ),
            _bedrock_error("ValidationException", 400),
            _FakeStatusError("Resource exhausted: token limit reached", status_code=402),
            _openai_status_error(openai.AuthenticationError, 401, {"error": {"message": "invalid api key"}}),
            _FakeStatusError("permission denied", status_code=403),
            _openai_status_error(openai.BadRequestError, 400, {"error": {"message": "invalid tool schema"}}),
            _FakeStatusError("not found", status_code=404),
            ValueError("planner returned malformed JSON"),
        ],
    )
    def test_never_retries_auth_quota_or_request_errors(self, error: Exception):
        assert not is_transient_llm_error(error)

    def test_reads_retry_after_seconds(self):
        error = _openai_status_error(openai.RateLimitError, 429, {}, headers={"Retry-After": "7"})
        assert retry_after_seconds(error) == 7.0

    def test_reads_retry_after_ms(self):
        error = _openai_status_error(openai.RateLimitError, 429, {}, headers={"retry-after-ms": "1500"})
        assert retry_after_seconds(error) == 1.5

    def test_reads_retry_after_http_date(self):
        error = _openai_status_error(
            openai.RateLimitError, 429, {}, headers={"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}
        )
        with patch("agents.llm_errors.time.time", return_value=1792567660.0):  # 07:27:40 GMT that day
            assert retry_after_seconds(error) == 20.0

    @pytest.mark.parametrize(
        "error",
        [
            _openai_status_error(openai.RateLimitError, 429, {}),
            _openai_status_error(
                openai.RateLimitError, 429, {}, headers={"Retry-After": "Wed, 21 Oct 2026 07:27:00 GMT"}
            ),
            _openai_status_error(openai.RateLimitError, 429, {}, headers={"Retry-After": "soon"}),
            _FakeStatusError("Rate limit reached", status_code=429),
            _bedrock_error("ThrottlingException", 429),
        ],
    )
    def test_no_retry_after_when_absent_unreadable_or_past(self, error: Exception):
        with patch("agents.llm_errors.time.time", return_value=1792567660.0):
            assert retry_after_seconds(error) is None


# The Action points Core at its local OIDC relay, with no /v1 (configure-auth.sh).
_HOSTED_ENV = {"OPENROUTER_API_KEY": OIDC_RELAY_PLACEHOLDER_KEY, "OPENROUTER_BASE_URL": "http://127.0.0.1:4000"}
_SPENT_QUOTA = httpx.Response(
    402, json={"error": {"type": "gha_proxy", "message": "Resource exhausted: token limit reached"}}
)


def _check_quota(env: dict[str, str], answer: httpx.Response | Exception, requests: list[httpx.Request]) -> None:
    def proxy(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if isinstance(answer, Exception):
            raise answer
        return answer

    with (
        httpx.Client(transport=httpx.MockTransport(proxy)) as client,
        patch.dict(os.environ, env, clear=True),
        patch("agents.llm_errors.ChatOpenAI", partial(ChatOpenAI, http_client=client)),
    ):
        raise_if_codeboarding_quota_spent()


class TestQuotaCheckBeforeTheRun:
    def test_a_spent_quota_raises_the_runtime_error_and_reports_it(self):
        requests: list[httpx.Request] = []
        with patch("agents.llm_errors.capture_error") as capture_error, pytest.raises(LLMQuotaError) as caught:
            _check_quota(_HOSTED_ENV, _SPENT_QUOTA, requests)

        capture_error.assert_called_once_with("quota_check", caught.value)
        assert caught.value.telemetry_properties["error_code"] == "free_credits_exhausted"
        assert "https://codeboarding.org/pricing" in str(caught.value)
        assert [(request.method, str(request.url)) for request in requests] == [("GET", "http://127.0.0.1:4000/models")]
        assert requests[0].headers["authorization"] == f"Bearer {OIDC_RELAY_PLACEHOLDER_KEY}"

    @pytest.mark.parametrize(
        "answer",
        [
            httpx.Response(200, json={"data": []}),
            # A 402 that is not the proxy's own quota answer is never read as the user's quota.
            httpx.Response(402, json={"error": {"code": 402, "message": "Insufficient credits"}}),
            httpx.Response(500, json={"error": {"type": "gha_proxy", "message": "Upstream unavailable."}}),
            httpx.ConnectError("relay is down"),
            httpx.ReadTimeout("proxy is slow"),
        ],
    )
    def test_any_other_answer_lets_the_run_go_on(self, answer: httpx.Response | Exception):
        requests: list[httpx.Request] = []
        with patch("agents.llm_errors.capture_error") as capture_error:
            _check_quota(_HOSTED_ENV, answer, requests)
        assert len(requests) == 1
        capture_error.assert_not_called()

    def test_an_own_key_is_not_checked(self):
        requests: list[httpx.Request] = []
        _check_quota({"OPENROUTER_API_KEY": "sk-or-own-1234"}, _SPENT_QUOTA, requests)
        assert requests == []


# Built in two parts so no source line PostHog quotes around a frame can contain it.
_PROMPT = "def secret_" + "business_logic(): return 42"


def _openai_error(answer: httpx.Response | Exception) -> openai.APIError:
    """The error the openai SDK raises for *answer*, with its real message, response and request."""

    def relay(request: httpx.Request) -> httpx.Response:
        if isinstance(answer, Exception):
            raise answer
        return answer

    client = openai.OpenAI(
        api_key="sk-test-key",
        base_url="http://127.0.0.1:4000/api/v1",
        max_retries=0,
        http_client=httpx.Client(transport=httpx.MockTransport(relay)),
    )
    with pytest.raises(openai.APIError) as caught:
        client.chat.completions.create(
            model="google/gemini-3.8-flash",
            messages=[{"role": "user", "content": _PROMPT}],
            extra_query={"key": "query-secret"},
        )
    return caught.value


def _refused(metadata: dict, headers: dict | None = None) -> openai.APIError:
    """OpenRouter's 403 for an input its moderation refused."""
    body = {"error": {"code": 403, "message": "Moderation refused the request", "metadata": metadata}}
    return _openai_error(httpx.Response(403, headers=headers, json=body))


_FLAGGED = {"reasons": ["violence"], "flagged_input": _PROMPT}
# Where OpenRouter echoes refused input: under its own ``flagged_input``, or inside a JSON string whose escape
# spells that key.
_REFUSALS = [
    pytest.param(_FLAGGED, id="flagged_input"),
    pytest.param({"raw": '{"metadata": {"\\u0066lagged_input": "' + _PROMPT + '"}}'}, id="escaped key"),
]

_HTTP_FACT_PREFIXES = ("error_header_", "error_body_", "error_request_")


class TestRedact:
    @pytest.mark.parametrize(
        ("text", "redacted"),
        [
            ("{'flagged_input': 'code'}", "{'[redacted]"),
            ('{"\\u0066lagged_input": "code"}', '{"[redacted]'),
            ("Input FLAGGED by moderation", "Input [redacted]"),
            ("Error code: 400", "Error code: 400"),
        ],
    )
    def test_cuts_where_refused_input_could_start(self, text: str, redacted: str):
        assert redact(text) == redacted


class TestHttpFailureFacts:
    """Why: a customer's run failed on an empty-bodied 400 that named none of the hops it crossed."""

    def test_an_empty_400_says_which_hop_answered(self):
        headers = {
            "x-codeboarding-request-id": "lambda-1",
            "x-amzn-requestid": "req-1",
            "x-amzn-errortype": "InvalidRequestException",
            "x-other": "dropped",
        }
        error = _openai_error(httpx.Response(400, headers=headers, content=b""))

        properties = llm_failure_properties(error)

        assert error.request.url.query == b"key=query-secret"
        assert properties["error_status_code"] == 400
        assert properties["error_header_x_codeboarding_request_id"] == "lambda-1"
        assert properties["error_header_x_amzn_requestid"] == "req-1"
        assert properties["error_header_x_amzn_errortype"] == "InvalidRequestException"
        assert not any("x_other" in key for key in properties)
        assert properties["error_body_length"] == 0
        assert properties["error_request_method"] == "POST"
        assert properties["error_request_host"] == "127.0.0.1:4000"
        assert properties["error_request_path"] == "/api/v1/chat/completions"
        assert properties["error_request_bytes"] > len(_PROMPT)
        for secret in (_PROMPT, "query-secret", "sk-test-key"):
            assert secret not in json.dumps(properties)

    def test_the_answer_is_found_behind_the_error_raised_from_it(self):
        error = _openai_error(httpx.Response(400, headers={"x-codeboarding-request-id": "lambda-1"}))
        try:
            raise RuntimeError("agent run failed") from error
        except RuntimeError as wrapper:
            properties = llm_failure_properties(wrapper)

        assert properties["error_status_code"] == 400
        assert properties["error_header_x_codeboarding_request_id"] == "lambda-1"

    def test_an_answer_handled_earlier_is_not_reported_with_a_later_error(self):
        throttled = _openai_error(httpx.Response(429, headers={"x-codeboarding-request-id": "lambda-1"}))
        try:
            try:
                raise throttled
            except openai.APIError:
                raise ValueError("unreadable retry state")
        except ValueError as later:
            assert later.__context__ is throttled
            properties = llm_failure_properties(later)

        assert properties["error_status_code"] is None
        assert not any(key.startswith(_HTTP_FACT_PREFIXES) for key in properties)

    def test_a_request_that_got_no_answer_says_where_it_went(self):
        error = _openai_error(httpx.ConnectError("connection refused"))

        properties = llm_failure_properties(error)

        assert isinstance(error, openai.APIConnectionError)
        assert properties["error_status_code"] is None
        assert properties["error_request_host"] == "127.0.0.1:4000"
        assert properties["error_request_path"] == "/api/v1/chat/completions"
        assert not any(key.startswith(("error_header_", "error_body_")) for key in properties)

    def test_an_error_without_an_http_exchange_adds_nothing(self):
        properties = llm_failure_properties(TimeoutError("provider did not answer"))

        assert not any(key.startswith(_HTTP_FACT_PREFIXES) for key in properties)

    def test_unreadable_headers_leave_the_other_facts(self):
        """Why: the facts are gathered while an error is handled; one that raised would replace that error."""

        class BrokenHeaders:
            def get(self, name: str) -> str:
                raise RuntimeError("unreadable headers")

        error = _FakeStatusError("Error code: 402 - spent", status_code=402)
        error.response = SimpleNamespace(  # type: ignore[attr-defined]
            status_code=402, headers=BrokenHeaders(), request=httpx.Request("POST", "http://proxy.test/v1/chat")
        )

        properties = llm_failure_properties(error)

        assert properties["error_status_code"] == 402
        assert properties["error_request_host"] == "proxy.test"
        assert LLMQuotaError(error).telemetry_properties["error_type"] == "quota"


class TestRefusedInputStaysPrivate:
    """Why: OpenRouter echoes the input it refused, and that input is the customer's code."""

    @pytest.mark.parametrize("metadata", _REFUSALS)
    def test_the_refused_input_is_never_reported(self, metadata: dict):
        error = _refused(metadata, headers={"x-codeboarding-request-id": "lambda-1"})

        properties = llm_failure_properties(error)
        auth = detect_auth_error(error, provider="openrouter", key_tail="hosted")

        assert auth is not None
        assert _PROMPT in str(error)
        for reported in (properties, auth.telemetry_properties):
            assert _PROMPT not in json.dumps(reported)
            assert reported["error_message"].endswith("[redacted]")
            assert "Moderation refused the request" in reported["error_message"]
            assert reported["error_header_x_codeboarding_request_id"] == "lambda-1"
        assert _PROMPT not in str(auth)
        assert "Moderation refused the request" in str(auth)

    @pytest.mark.parametrize("metadata", _REFUSALS)
    def test_the_refused_input_reaches_neither_posthog_nor_the_log(
        self, metadata: dict, caplog: pytest.LogCaptureFixture
    ):
        error = _refused(metadata)
        with (
            patch("agents.llm_errors.current_provider_key_context", return_value=("openrouter", "hosted")),
            pytest.raises(LLMAuthError) as caught,
            caplog.at_level(logging.DEBUG),
        ):
            try:
                raise error
            except openai.APIError as handled:  # as the scope agent calls it: while handling the SDK's error
                raise_if_auth_error(handled)

        sent = exceptions_from_error_tuple((type(caught.value), caught.value, caught.value.__traceback__))
        assert [exception["type"] for exception in sent] == ["LLMAuthError"]
        assert _PROMPT not in json.dumps(sent, default=str)
        assert _PROMPT not in "".join(traceback.format_exception(caught.value))
        assert _PROMPT not in json.dumps(caught.value.telemetry_properties)
        assert _PROMPT not in caplog.text
        assert "Moderation refused the request" in caplog.text

    def test_a_rejected_key_keeps_the_sdk_error_in_the_chain(self):
        # Why: auth failures are counted by ``AuthenticationError`` among an event's ``$exception_types``.
        error = _openai_error(httpx.Response(401, json={"error": {"message": "User not found."}}))
        with (
            patch("agents.llm_errors.current_provider_key_context", return_value=("openrouter", "k3y0")),
            pytest.raises(LLMAuthError) as caught,
        ):
            try:
                raise error
            except openai.APIError as handled:
                raise_if_auth_error(handled)

        sent = exceptions_from_error_tuple((type(caught.value), caught.value, caught.value.__traceback__))
        assert caught.value.__cause__ is error
        assert [exception["type"] for exception in sent] == ["AuthenticationError", "LLMAuthError"]


class _IngestServer(ThreadingHTTPServer):
    batches: list[dict]


class _Ingest(BaseHTTPRequestHandler):
    """Stands in for PostHog's ``/batch/`` endpoint and keeps every payload it is sent."""

    server: _IngestServer

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if self.headers.get("Content-Encoding") == "gzip":
            body = gzip.decompress(body)
        self.server.batches.append(json.loads(body))
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture
def posthog_payloads(monkeypatch) -> Iterator[list[dict]]:
    """Payloads the real PostHog client sends, through a fresh ``ProductTelemetry`` pointed at a local server."""
    server = _IngestServer(("127.0.0.1", 0), _Ingest)
    server.batches = []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.delenv("DO_NOT_TRACK", raising=False)
    monkeypatch.setenv("CODEBOARDING_TELEMETRY", "true")
    monkeypatch.setattr(service, "POSTHOG_HOST", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setattr(ProductTelemetry, "_instance", None)
    fresh = ProductTelemetry()
    monkeypatch.setattr(events, "telemetry", fresh)
    yield server.batches
    if fresh._client is not None:
        fresh._client.shutdown()
    server.shutdown()
    server.server_close()


def test_a_refused_call_on_actions_reaches_posthog_joinable_and_redacted(posthog_payloads, monkeypatch):
    """Why: the event a failed Action run sends must join the proxy's by account, run and request id."""
    for name, value in {
        "GITHUB_ACTIONS": "true",
        "GITHUB_RUN_ID": "9001",
        "GITHUB_RUN_ATTEMPT": "2",
        "GITHUB_REPOSITORY_OWNER_ID": "42",
        "CODEBOARDING_TELEMETRY_USER_ID": "github-owner:42",
    }.items():
        monkeypatch.setenv(name, value)
    error = _refused(_FLAGGED, headers={"x-codeboarding-request-id": "lambda-1"})
    with patch("agents.llm_errors.current_provider_key_context", return_value=("openrouter", "hosted")):
        try:
            try:
                raise error
            except openai.APIError as handled:
                raise_if_auth_error(handled)
        except LLMAuthError as auth:
            events.capture_error("run_full", auth)

    [event] = [event for batch in posthog_payloads for event in batch["batch"] if event["event"] == "$exception"]
    properties = event["properties"]
    assert event["distinct_id"] == "github-owner:42"
    assert (properties["github_run_id"], properties["github_run_attempt"], properties["github_owner_id"]) == (
        "9001",
        "2",
        "42",
    )
    assert properties["error_header_x_codeboarding_request_id"] == "lambda-1"
    assert properties["$exception_list"][0]["type"] == "LLMAuthError"
    assert _PROMPT not in json.dumps(posthog_payloads)
