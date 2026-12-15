"""TAG 756 all-order-state venue evidence is signed/read-only, nonauthorizing."""
import asyncio

import pytest

from app.t100_v40_tag756_venue_history_readonly import (
    _zero_history, audit_tag_history_with_owned_positions_signed_get,
    audit_tag_venue_signed_get,run_tag756_venue_forensic_once,V40TagHistoryGetOnly,PATH,
)


class ReadOnlyVenue:
    def __init__(self,*,history=None,positions=None,stops=None,counts=None,
                 mode=1,fault=None):
        self.history=[] if history is None else history
        self.positions=[] if positions is None else positions
        self.stops=[] if stops is None else stops
        self.counts=({
            "sumCount":0,"limitOrderCount":0,"planOrderCount":0,
            "trackOrderCount":0,"stopOrderCount":0,
        } if counts is None else counts)
        self.mode=mode
        self.calls=[]
        self.fault=fault

    async def all_state_history(self):
        self.calls.append("history")
        if self.fault=="history":
            raise RuntimeError("EXCHANGE_API_KEY_MUST_NOT_BE_LOGGED")
        return self.history

    async def _private_get(self,path,params=None):
        self.calls.append(path)
        if self.fault==path:
            raise RuntimeError("EXCHANGE_API_KEY_MUST_NOT_BE_LOGGED")
        if path=="/api/v1/private/position/open_positions":
            if params and params.get("symbol"):
                return [r for r in self.positions if r.get("symbol")==params["symbol"]]
            return self.positions
        if path=="/api/v1/private/stoporder/open_orders":
            if params and params.get("symbol"):
                return [r for r in self.stops if r.get("symbol")==params["symbol"]]
            return self.stops
        if path=="/api/v1/private/order/open_order_total_count":
            return self.counts
        if path=="/api/v1/private/position/position_mode":
            return self.mode
        raise AssertionError("NOT_SIGNED_GET_ALLOWLIST")


def test_history_ambiguity_is_never_interpreted_as_no_trades():
    assert _zero_history([]) is True
    assert _zero_history({"resultList":[],"totalCount":0,"totalPage":1})
    for value in (None,{},{"resultList":[]},[{}],
                  {"resultList":[],"totalCount":1,"totalPage":1},
                  {"resultList":[],"totalCount":0,"totalPage":"1"},
                  {"resultList":[{}],"totalCount":0,"totalPage":1}):
        assert not _zero_history(value)


def test_signed_two_passes_prove_only_no_history_at_observation_not_abort_permission():
    v=ReadOnlyVenue()
    out=asyncio.run(audit_tag_venue_signed_get(v))
    assert out["status"]=="V40_TAG756_TWO_SIGNED_HISTORY_AND_ACCOUNT_GETS_EMPTY_READONLY"
    assert out["signed_two_passes"] is True
    assert out["all_account_positions_and_orders_flat"] is True
    assert out["all_order_states_observed"] is True
    assert v.calls.count("history")==2
    assert v.calls.count("/api/v1/private/order/open_order_total_count")==2
    assert not out["abort_or_latch_release_authorized"]
    assert out["mexc_posts"]==out["database_writes"]==0
    assert not out["entry_allowed"] and not out["live_authorization"]


@pytest.mark.parametrize("fault,expected",[
    ({"history":[{"orderId":"1"}]},
     "V40_TAG756_HISTORY_NONEMPTY_OR_SCHEMA_UNKNOWN"),
    ({"history":{"resultList":[],"totalCount":3,"totalPage":1}},
     "V40_TAG756_HISTORY_NONEMPTY_OR_SCHEMA_UNKNOWN"),
    ({"positions":[{"positionId":"11"}]},
     "V40_TAG756_ACCOUNT_FLATNESS_UNVERIFIED"),
    ({"stops":[{"id":"22"}]},
     "V40_TAG756_ACCOUNT_FLATNESS_UNVERIFIED"),
    ({"counts":{"sumCount":1,"limitOrderCount":1,
                "planOrderCount":0,"trackOrderCount":0,"stopOrderCount":0}},
     "V40_TAG756_ACCOUNT_FLATNESS_UNVERIFIED"),
    ({"mode":2},"V40_TAG756_ACCOUNT_FLATNESS_UNVERIFIED"),
    ({"fault":"history"},"V40_TAG756_SIGNED_VENUE_GET_UNAVAILABLE"),
    ({"fault":"/api/v1/private/position/open_positions"},
     "V40_TAG756_SIGNED_VENUE_GET_UNAVAILABLE"),
])
def test_any_signed_venue_nonempty_or_unknown_halting_nonmutating(fault,expected):
    out=asyncio.run(audit_tag_venue_signed_get(ReadOnlyVenue(**fault)))
    assert out["status"]==expected
    assert not out["abort_or_latch_release_authorized"]
    assert out["mexc_posts"]==out["database_writes"]==0
    assert "EXCHANGE_API_KEY" not in str(out)


def test_retained_tag_history_allows_only_separately_owned_other_positions():
    other=ReadOnlyVenue(
        positions=[{"positionId":"11","symbol":"ALPHA_USDT"}],
        stops=[{"id":"22","symbol":"ALPHA_USDT"}],
    )
    out=asyncio.run(audit_tag_history_with_owned_positions_signed_get(other))
    assert out["status"]==(
        "V40_TAG756_RETAINED_HISTORY_EMPTY_BESIDE_OWNED_POSITIONS_READONLY"
    )
    assert out["signed_two_passes"] is True
    assert out["tag_position_and_stops_absent"] is True
    assert out["all_account_positions_and_orders_flat"] is False
    assert out["mexc_posts"]==out["database_writes"]==0
    assert not out["entry_allowed"] and not out["live_authorization"]

    tag=ReadOnlyVenue(positions=[{"positionId":"12","symbol":"TAG_USDT"}])
    out=asyncio.run(audit_tag_history_with_owned_positions_signed_get(tag))
    assert out["status"]=="V40_TAG756_CURRENT_EXPOSURE_OR_HEDGE_UNVERIFIED"
    assert out["signed_two_passes"] is False


def test_disabled_venue_audit_does_not_connect_or_read_credentials():
    out=asyncio.run(run_tag756_venue_forensic_once({}))
    assert out["status"]=="V40_TAG756_VENUE_FORENSIC_DISABLED"
    assert out["mexc_posts"]==0
    assert not out["live_authorization"]


def test_venue_history_get_class_allowlists_only_tag756_allstates_first_page():
    assert V40TagHistoryGetOnly._allowed(PATH)
    assert not V40TagHistoryGetOnly._allowed(
        "/api/v1/private/order/list/history_orders/XRP_USDT"
    )
