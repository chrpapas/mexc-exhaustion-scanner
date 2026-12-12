"""The exact-origin 2040 mapping must never widen into generic GET absence."""
from __future__ import annotations

import asyncio

import pytest

from app.t100_live_guardian_readonly_once import (
    GetOnlyMexcTransport, GuardianOnceHalted,
)
from app.t100_v40_eul789_forensic_readonly import (
    OID, SYMBOL, V40Eul789ForensicGetOnly,
)

EXTERNAL = f"/api/v1/private/order/external/{SYMBOL}/{OID}"


class Response:
    def __init__(self, payload):
        self.payload = payload
    def raise_for_status(self):
        return None
    def json(self):
        return self.payload


class Client:
    def __init__(self, payload):
        self.payload = payload
        self.calls = []
    async def get(self, path, params=None, headers=None):
        self.calls.append((path, params, headers))
        return Response(self.payload)


def transport(payload):
    return GetOnlyMexcTransport(
        Client(payload), api_key="k" * 12, api_secret="s" * 16,
    )


def absent(code=2040):
    return {"success": False, "code": code, "message": "not found"}


def test_documented_2040_is_none_only_for_external_origin():
    signed = transport(absent())
    assert asyncio.run(signed._signed_get_payload(
        EXTERNAL, None, allow_missing_codes=frozenset({2040}),
    )) is None


def test_success_true_data_null_is_an_observed_absence():
    signed = transport({"success": True, "code": 0, "data": None})
    payload = asyncio.run(signed._signed_get_payload(
        EXTERNAL, None, allow_missing_codes=frozenset({2040}),
    ))
    assert payload == {"success": True, "code": 0, "data": None}


def test_2040_without_explicit_false_success_is_not_absence():
    for payload in (
        {"code": 2040}, {"success": None, "code": 2040},
        {"success": 0, "code": 2040},
    ):
        signed = transport(payload)
        with pytest.raises(GuardianOnceHalted) as error:
            asyncio.run(signed._signed_get_payload(
                EXTERNAL, None, allow_missing_codes=frozenset({2040}),
            ))
        assert str(error.value) == "MEXC_SIGNED_GET_EXPLICITLY_REJECTED"


def test_other_rejection_code_fails_closed():
    signed = transport(absent(2041))
    with pytest.raises(GuardianOnceHalted) as error:
        asyncio.run(signed._signed_get_payload(
            EXTERNAL, None, allow_missing_codes=frozenset({2040}),
        ))
    assert str(error.value) == "MEXC_SIGNED_GET_EXPLICITLY_REJECTED"


def test_2040_without_allowlist_fails_closed():
    signed = transport(absent())
    with pytest.raises(GuardianOnceHalted) as error:
        asyncio.run(signed._signed_get_payload(EXTERNAL, None))
    assert str(error.value) == "MEXC_SIGNED_GET_EXPLICITLY_REJECTED"


def test_allowlist_cannot_apply_to_an_order_id_lookup():
    signed = transport(absent())
    with pytest.raises(GuardianOnceHalted) as error:
        asyncio.run(signed._signed_get_payload(
            "/api/v1/private/order/get/123",
            None, allow_missing_codes=frozenset({2040}),
        ))
    assert str(error.value) == "SIGNED_GET_MISSING_CODE_SCOPE_INVALID"


def test_allowlist_cannot_apply_to_other_external_shapes():
    signed = transport(absent())
    with pytest.raises(GuardianOnceHalted) as error:
        asyncio.run(signed._signed_get_payload(
            "/api/v1/private/account/assets",
            None, allow_missing_codes=frozenset({2040}),
        ))
    assert str(error.value) == "SIGNED_GET_MISSING_CODE_SCOPE_INVALID"


def test_allowlist_must_be_a_frozenset_with_only_2040():
    signed = transport(absent())
    for bad in ({2040}, frozenset({2040, 2041}), frozenset({0})):
        with pytest.raises(GuardianOnceHalted) as error:
            asyncio.run(signed._signed_get_payload(
                EXTERNAL, None, allow_missing_codes=bad,
            ))
        assert str(error.value) in {
            "SIGNED_GET_MISSING_CODE_POLICY_INVALID",
            "SIGNED_GET_MISSING_CODE_SCOPE_INVALID",
        }


def test_eul789_exact_order_maps_both_absence_shapes():
    for payload in (absent(), {"success": True, "code": 0, "data": None}):
        reader = V40Eul789ForensicGetOnly(
            Client(payload), api_key="k" * 12, api_secret="s" * 16,
        )
        observation = asyncio.run(reader.exact_order(SYMBOL, OID))
        assert observation.observation == "NOT_FOUND_EXPLICIT"
        assert observation.order is None


def test_eul789_exact_order_rejects_unpinned_origin():
    reader = V40Eul789ForensicGetOnly(
        Client({"success": True, "code": 0, "data": {}}),
        api_key="k" * 12, api_secret="s" * 16,
    )
    with pytest.raises(Exception) as error:
        asyncio.run(reader.exact_order(SYMBOL, "t100v1nottheorigin"))
    assert "EUL789_EXACT_ORIGIN_NOT_PINNED" in str(error.value)
