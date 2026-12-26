"""Offline regression: manual reconciliation coordinator (no exchange or DB)."""
from decimal import Decimal as D

from app.t100_v40_manual_reconciliation import (
    enabled,
    match_unowned_position,
)


def reservation(symbol="ALPHA_USDT", **overrides):
    row = dict(signal_id=41, symbol=symbol, contracts=D("5"), stop_price=D("175"),
               leverage=3, price_tick=D("0.01"), observed_at_s=1798000000,
               expiry_s=1798001800)
    row.update(overrides)
    return row


def position(pid="10", symbol="ALPHA_USDT"):
    return dict(positionId=pid, symbol=symbol)


def test_flag_is_off_by_default():
    assert enabled({}) is False
    assert enabled({"T100_V40_MANUAL_RECONCILIATION_ENABLED": "false"}) is False
    assert enabled({"T100_V40_MANUAL_RECONCILIATION_ENABLED": "true"}) is True


def test_single_unowned_match_is_returned():
    r = reservation()
    p = position()
    assert match_unowned_position(r, [p], owned_position_ids=set()) == p


def test_owned_position_is_never_matched():
    r = reservation()
    p = position()
    assert match_unowned_position(r, [p], owned_position_ids={"10"}) is None


def test_wrong_symbol_is_not_matched():
    r = reservation(symbol="ALPHA_USDT")
    p = position(symbol="BETA_USDT")
    assert match_unowned_position(r, [p], owned_position_ids=set()) is None


def test_ambiguous_two_matches_are_not_matched():
    r = reservation()
    p1, p2 = position("10"), position("11")
    assert match_unowned_position(r, [p1, p2], owned_position_ids=set()) is None


def test_no_matches_is_none():
    r = reservation()
    assert match_unowned_position(r, [], owned_position_ids=set()) is None
