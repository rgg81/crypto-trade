import json

import httpx
import pytest

from crypto_trade.tournament.v9.model_relay import Credentials
from crypto_trade.tournament.v9.responses_review import ReviewError, review
from crypto_trade.tournament.v10.policy import ENGINE_POLICY


@pytest.mark.parametrize("status", ["incomplete", "failed", "completed"])
def test_review_retains_terminal_usage_and_never_approves_incomplete_output(status):
    events, bodies = [], []
    usage = dict(input_tokens=100, output_tokens=8192, total_tokens=8292)

    def respond(request):
        bodies.append(json.loads(request.content))
        result = dict(
            id="fixture",
            model="gpt-6.1-sol",
            status=status,
            usage=usage,
            reasoning=dict(effort="max"),
            output=[
                dict(
                    type="message",
                    role="assistant",
                    content=[dict(type="output_text", text='{"findings":[] }')],
                )
            ],
        )
        return httpx.Response(
            200,
            text="data: " + json.dumps(dict(type="response." + status, response=result)) + "\n\n",
        )

    options = dict(
        policy=ENGINE_POLICY,
        event_sink=events.append,
        max_output_tokens=32768,
        credentials=lambda: Credentials("https://api.openai.com/v1/responses", {}),
        client_factory=lambda **kw: httpx.Client(transport=httpx.MockTransport(respond), **kw),
    )
    if status == "completed":
        answer, receipt = review("organizer fixture", **options)
        assert json.loads(answer) == dict(findings=[])
        assert receipt["usage"] == usage
    else:
        with pytest.raises(ReviewError) as error:
            review("organizer fixture", **options)
        assert error.value.receipt["usage"] == usage
        assert error.value.receipt["status"] == status
    assert events[0]["response"]["usage"] == usage
    assert bodies[0]["max_output_tokens"] == 32768
    assert bodies[0]["tools"] == [] and bodies[0]["store"] is False


def test_review_rejects_an_unbounded_request_before_credentials():
    with pytest.raises(ValueError, match="ceiling"):
        review(
            "fixture",
            max_output_tokens=True,
            credentials=lambda: pytest.fail("credentials must not be requested"),
        )


def test_review_transport_failure_preserves_safe_diagnostics_without_headers_or_exception_text():
    def respond(request):
        raise httpx.ReadTimeout("PRIVATE-EXCEPTION-DETAIL")

    with pytest.raises(ReviewError) as error:
        review(
            "fixture",
            credentials=lambda: Credentials(
                "https://api.openai.com/v1/responses", {"Authorization": "PRIVATE-HEADER"}
            ),
            client_factory=lambda **kw: httpx.Client(transport=httpx.MockTransport(respond), **kw),
        )
    assert error.value.receipt == dict(transport_error="ReadTimeout")
    assert "PRIVATE" not in str(error.value) + json.dumps(error.value.receipt)
