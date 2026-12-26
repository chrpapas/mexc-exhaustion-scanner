"""Account binding through the signed Spot V3 GET /api/v3/uid.

Reader tests use the isolated venue (real request signing, real parsing).
Worker tests use the default worker path with the HTTP-level account fixture
of the integration-closure tests; no order can be submitted.
"""
from __future__ import annotations

import httpx
import pytest

import app.t100_v40_render_four_slot_portfolio_worker as worker
from app.t100_v40_account_uid_binding import (
    STATUS_BOUND,
    read_v40_account_uid_binding,
    uid_fingerprint,
)
from app.t100_v40_owned_cross_candidate_witness import V40OwnedCrossCandidateHalted
from app.t100_v40_render_four_slot_portfolio_worker import (
    run_portfolio_cycle,
    validate_portfolio_config,
)
from tests.test_t100_v40_four_slot_worker_integration_closure import (
    _PERMIT_UNAVAILABLE,
    _WITNESS_HALT,
    _consistent_env,
    _install_venue,
    _owned_account_risk,
    _Venue,
)
from tests.test_t100_v40_render_four_slot_portfolio_worker import (
    _MARKED,
    _frame,
    _FramePin,
    candidate,
)
from tests.v40_isolated_venue import IsolatedMexcVenue

KEY, SECRET = "mx0isolatedkey01", "isolated-secret-0123456789"


@pytest.mark.asyncio
async def test_uid_binding_matches_only_the_pinned_account():
    venue = IsolatedMexcVenue(api_key=KEY, api_secret=SECRET, uid="73000042")
    client = venue.client()
    bound = await read_v40_account_uid_binding(
        key=KEY, secret=SECRET, client=client,
        pinned_uid_sha256=uid_fingerprint("73000042"),
    )
    assert bound.status == STATUS_BOUND and bound.account_uid_bound is True
    assert bound.entry_allowed is False and bound.live_authorization is False
    other = await read_v40_account_uid_binding(
        key=KEY, secret=SECRET, client=client,
        pinned_uid_sha256=uid_fingerprint("73000043"),
    )
    assert other.status == "V40_ACCOUNT_UID_PIN_MISMATCH"
    assert other.account_uid_bound is False


@pytest.mark.asyncio
@pytest.mark.parametrize("fault,status", [
    ("wrong_secret", "V40_ACCOUNT_UID_GET_UNAVAILABLE"),
    ("http_500", "V40_ACCOUNT_UID_GET_UNAVAILABLE"),
    ("timeout_before", "V40_ACCOUNT_UID_GET_UNAVAILABLE"),
    ("unpinned_host", "V40_ACCOUNT_UID_HOST_UNPINNED"),
    ("bad_pin", "V40_ACCOUNT_UID_PIN_FORMAT_INVALID"),
])
async def test_uid_binding_failures_are_fixed_statuses(fault, status):
    venue = IsolatedMexcVenue(api_key=KEY, api_secret=SECRET, uid="73000042")
    client = venue.client()
    secret, pin = SECRET, uid_fingerprint("73000042")
    if fault == "wrong_secret":
        secret = "wrong-secret-0123456"
    elif fault in ("http_500", "timeout_before"):
        venue.inject("/api/v3/uid", fault)
    elif fault == "unpinned_host":
        client = httpx.AsyncClient(base_url="https://contract.mexc.com",
                                   transport=venue.transport())
    elif fault == "bad_pin":
        pin = "73000042"
    out = await read_v40_account_uid_binding(
        key=KEY, secret=secret, client=client, pinned_uid_sha256=pin,
    )
    assert out.status == status and out.account_uid_bound is False


def test_worker_config_requires_a_uid_pin():
    env = _consistent_env()
    env.pop(worker.ACCOUNT_UID_KEY)
    assert validate_portfolio_config(env).status == (
        "V40_PORTFOLIO_WORKER_ACCOUNT_UID_PIN_FORMAT_INVALID"
    )
    assert validate_portfolio_config(
        _consistent_env(T100_V40_ACCOUNT_UID_SHA256="73000001"),
    ).status == "V40_PORTFOLIO_WORKER_ACCOUNT_UID_PIN_FORMAT_INVALID"


@pytest.mark.asyncio
async def test_bound_account_is_reported_as_verified_identity(monkeypatch):
    venue = _Venue()
    _install_venue(monkeypatch, venue)
    _owned_account_risk(monkeypatch, slots=1, marked=_MARKED[1])
    _FramePin(monkeypatch, await _frame(1, (candidate(),)))
    out = await run_portfolio_cycle(_consistent_env())
    assert out.status == _PERMIT_UNAVAILABLE, out
    # Two captures (inspect, sized quote), each bookended by a signed UID GET.
    assert venue.requests.count("/api/v3/uid") == 4
    assert out.account_identity_verified is True
    assert out.entry_allowed is False and out.live_authorization is False


@pytest.mark.asyncio
@pytest.mark.parametrize("drift", [False, True])
async def test_foreign_or_drifting_account_uid_halts_before_any_order(
    monkeypatch, drift,
):
    venue = _Venue(uid="73000099") if not drift else _Venue(uid_sequence=(
        "73000001", "73000099",
    ))
    _install_venue(monkeypatch, venue)
    _owned_account_risk(monkeypatch, slots=1, marked=_MARKED[1])
    _FramePin(monkeypatch, await _frame(1, (candidate(),)))
    out = await run_portfolio_cycle(_consistent_env())
    assert out.status == _WITNESS_HALT, out
    assert out.precheck_failure_code == (
        "V40_OWNED_CROSS_ACCOUNT_UID_BINDING_NOT_VERIFIED"
    )
    assert out.account_identity_verified is False
    assert out.order_post_may_have_occurred is False
    assert venue.posts == []


def test_witness_binding_halt_code_is_stable():
    error = V40OwnedCrossCandidateHalted(
        "V40_OWNED_CROSS_ACCOUNT_UID_BINDING_NOT_VERIFIED",
    )
    assert worker._safe_code(error) == str(error)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["timeout", 429, 503])
async def test_initial_uid_read_retries_transient_failure_only(monkeypatch, failure):
    import app.t100_v40_account_uid_binding as binding

    calls = []
    pauses = []

    async def pause(seconds):
        pauses.append(seconds)

    def handle(request):
        calls.append(request.method)
        if len(calls) == 1:
            if failure == "timeout":
                raise httpx.ReadTimeout("private URL omitted", request=request)
            return httpx.Response(failure)
        return httpx.Response(200, json={"uid": "73000042"})

    monkeypatch.setattr(binding.asyncio, "sleep", pause)
    async with httpx.AsyncClient(
        base_url="https://api.mexc.com", transport=httpx.MockTransport(handle),
    ) as client:
        out = await binding.read_v40_account_uid_binding(
            key=KEY, secret=SECRET, client=client,
            pinned_uid_sha256=uid_fingerprint("73000042"), retry_transient=True,
        )
    assert out.status == STATUS_BOUND and out.account_uid_bound
    assert out.live_authorization is False and out.mexc_posts == 0
    assert calls == ["GET", "GET"] and pauses == [0.5]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure,expected_calls,expected_status", [
    (503, 3, "V40_ACCOUNT_UID_GET_UNAVAILABLE"),
    (403, 1, "V40_ACCOUNT_UID_GET_UNAVAILABLE"),
    ("mismatch", 1, "V40_ACCOUNT_UID_PIN_MISMATCH"),
    ("invalid", 1, "V40_ACCOUNT_UID_RESPONSE_INVALID"),
])
async def test_initial_uid_retry_exhaustion_or_hard_failure_is_closed(
    monkeypatch, failure, expected_calls, expected_status,
):
    import app.t100_v40_account_uid_binding as binding
    calls = []

    async def pause(seconds):
        pass

    def handle(request):
        calls.append(request.method)
        if failure == "mismatch":
            return httpx.Response(200, json={"uid": "73000043"})
        if failure == "invalid":
            return httpx.Response(200, json={})
        return httpx.Response(failure)

    monkeypatch.setattr(binding.asyncio, "sleep", pause)
    async with httpx.AsyncClient(
        base_url="https://api.mexc.com", transport=httpx.MockTransport(handle),
    ) as client:
        out = await binding.read_v40_account_uid_binding(
            key=KEY, secret=SECRET, client=client,
            pinned_uid_sha256=uid_fingerprint("73000042"), retry_transient=True,
        )
    assert out.status == expected_status
    assert out.account_uid_bound is out.entry_allowed is out.live_authorization is False
    assert out.mexc_posts == 0 and calls == ["GET"] * expected_calls


@pytest.mark.asyncio
@pytest.mark.parametrize("failure,reason", [
    (503, "V40_ACCOUNT_UID_GET_UNAVAILABLE"),
    (403, "V40_ACCOUNT_UID_GET_UNAVAILABLE"),
    ("mismatch", "V40_ACCOUNT_UID_PIN_MISMATCH"),
    ("invalid", "V40_ACCOUNT_UID_RESPONSE_INVALID"),
])
async def test_single_read_failure_emits_safe_reason(failure, reason, capsys):
    calls = []

    def handle(request):
        calls.append(request.method)
        if failure == "mismatch":
            return httpx.Response(200, json={"uid": "73000043"})
        if failure == "invalid":
            return httpx.Response(200, json={"detail": "private body"})
        return httpx.Response(failure)

    async with httpx.AsyncClient(
        base_url="https://api.mexc.com", transport=httpx.MockTransport(handle),
    ) as client:
        out = await read_v40_account_uid_binding(
            key=KEY, secret=SECRET, client=client,
            pinned_uid_sha256=uid_fingerprint("73000042"),
        )
    assert out.status == reason and not out.account_uid_bound
    assert calls == ["GET"]
    output = capsys.readouterr().out
    assert "V40_ACCOUNT_UID_BINDING_FAILURE" in output and reason in output
    if isinstance(failure, int):
        assert "V40_ACCOUNT_UID_READ_FAILURE" in output
        assert '"retrying": false' in output
    for sensitive in (KEY, SECRET, "73000042", "73000043", "private body",
                      uid_fingerprint("73000042")):
        assert sensitive not in output
