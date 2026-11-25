"""Explicitly bounded V13 mailbox waits; participant defaults belong to the frozen export."""

from crypto_trade.tournament.v9.sdk.client import MAX_MESSAGE
from crypto_trade.tournament.v9.sdk.client import _mailbox_request as _shared_request

RESPONSE_COMPLETION_ALLOWANCE_SECONDS = 60
REQUEST_TIMEOUT = None  # The participant export replaces this with its frozen round-bound value.

__all__ = ["MAX_MESSAGE", "REQUEST_TIMEOUT", "_mailbox_request"]


def request_timeout_seconds(active_round_seconds):
    if type(active_round_seconds) is not int or active_round_seconds <= 0:
        raise ValueError("the V13 transport requires an explicit positive active-round budget")
    return active_round_seconds + RESPONSE_COMPLETION_ALLOWANCE_SECONDS


def _mailbox_request(address, data, *, request_timeout):
    if request_timeout is None:
        raise ValueError("V13 participant requests require the frozen exported SDK timeout")
    return _shared_request(
        address,
        data,
        response_schema="top40-v13-mailbox-response-v1",
        request_timeout=request_timeout,
    )
