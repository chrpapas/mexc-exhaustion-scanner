"""The integrated V40 portfolio application through successive cycles.

CI-only real PostgreSQL 16 (production migration runner, separated roles):
genuine Stage2 rows and Min30 candles are written as the scanner writes them
and read back by the restricted signal-reader role; the logical ledger is
written by the runtime role. All exchange I/O goes through the application's
real MexcTradeClient signing into the isolated in-memory venue. Release
statuses are monkeypatched in-process only (test permit provider); the
default no-evidence provider returns no permit and nothing is posted (first test).
No decision method is mocked: Stage2 validation, VOL30, admission, lot
quantization, child split, risk limits, CROSS plan, depth check, the exit
policy and the executor all run for real.
"""
from __future__ import annotations

import hashlib
import json
from datetime import timedelta
from decimal import Decimal as D

import httpx
import pytest
import pytest_asyncio

from app import t100_live_authorization as authorization
from app import t100_live_guards
from app.mexc_trade import MexcTradeClient
from app.t100_200_strategy import STRATEGY_ID
from app.t100_live_execution import LiveCaps
from app.t100_v40_portfolio_application import V40PortfolioApplication
from tests.test_t100_live_v40_stage2_source import T
from tests.test_t100_v40_render_four_slot_portfolio_worker import _env as worker_env
from tests.v40_app_postgres import (
    OWNER_DSN,
    provision_full_schema,
    reset_public_schema,
    role_pool,
)
from tests.v40_isolated_venue import Contract, IsolatedMexcVenue

KEY, SECRET, UID = "mx0isolatedkey01", "isolated-secret-0123456789", "73000077"
SYMBOLS = ("ALPHA_USDT", "BRAVO_USDT", "CHARLIE_USDT", "DELTA_USDT", "ECHO_USDT",
           "FOXTROT_USDT")
T0 = int(T.timestamp())
VOLATILE = [100.0 if i % 2 == 0 else 150.0 for i in range(49)]


def env():
    return {
        "MEXC_API_KEY": KEY, "MEXC_API_SECRET": SECRET,
        "T100_V40_ACCOUNT_UID_SHA256": hashlib.sha256(UID.encode()).hexdigest(),
    }


def caps():
    return LiveCaps(
        max_order_usdt=D("10000"), max_portfolio_usdt=D("60000"),
        max_daily_loss_usdt=D("20000"), leverage=3,
        risk_profile="T100_V40_FOUR_SLOT_PRODUCTION_TRIAL",
    )


def certify_in_test_only(monkeypatch):
    monkeypatch.setattr(t100_live_guards, "LIVE_ADAPTER_STATUS", "CERTIFIED")
    monkeypatch.setattr(t100_live_guards, "LIVE_NATIVE_STOP_AMENDMENT_STATUS", "CERTIFIED")
    monkeypatch.setattr(authorization, "V40_PORTFOLIO_RELEASE_STATUS", "CERTIFIED_LIVE")


def issue_test_permit(signal_id, symbol):
    return authorization.LiveMutationPermit(
        max_position_notional_usdt=D("10000"), max_total_notional_usdt=D("60000"),
        max_daily_loss_usdt=D("20000"), leverage=3,
        scope=authorization.V40_PORTFOLIO_SCOPE, signal_id=signal_id, symbol=symbol,
        _sentinel=authorization._PERMIT_SENTINEL,
    )


async def owner():
    import asyncpg
    return await asyncpg.connect(OWNER_DSN)


async def add_contracts(conn):
    for symbol in SYMBOLS:
        await conn.execute("""
            INSERT INTO public.contracts (symbol, base_coin, quote_coin, settle_coin,
              state, is_hidden, api_allowed, metadata, first_seen_at, last_seen_at)
            VALUES ($1, $2, 'USDT', 'USDT', 0, false, true, '{}', now(), now())
            ON CONFLICT DO NOTHING""", symbol, symbol.split("_")[0])


async def ensure_research_execution_epoch(conn):
    """Test-only pre-signal epoch; never used by production role provisioning.

    The live source requires one CURRENT epoch. Research fixtures that apply
    the real retirement first already have one; otherwise seed a boundary one
    second before the fixture's first aligned signal, leaving admission
    decisions unchanged. The disposable schema is dropped after each test.
    """
    await conn.execute("""
        INSERT INTO public.t100_v40_execution_epochs(activated_at,reason)
        SELECT $1,$2
        WHERE NOT EXISTS (
          SELECT 1 FROM public.t100_v40_execution_epochs WHERE status='CURRENT'
        )
    """, T - timedelta(seconds=1), "V40_APPLICATION_REPLAY_RESEARCH_EPOCH")


async def add_stage2(conn, signal_id, symbol, *, closes=None, amount=100000.0,
                     offset_s=0, stage1_atr7_pct=5.8, t100_tier="HIGH_225"):
    """One genuine Stage2 row plus its 49 prior completed Min30 candles."""
    await ensure_research_execution_epoch(conn)
    closes = closes or [100.0] * 49
    at = T + timedelta(seconds=offset_s)
    for i in range(1, 50):
        close = closes[i - 1]
        await conn.execute("""
            INSERT INTO public.candles (symbol, interval, open_time, open, high,
              low, close, volume, amount)
            VALUES ($1,'Min30',$2,$3,$4,$5,$3,1,$6) ON CONFLICT DO NOTHING""",
            symbol, at - timedelta(minutes=30 * i), close, close * 1.02,
            close * 0.98, amount)
    await conn.execute("""
        INSERT INTO public.t100_p2_signals (id, strategy_id, symbol, p2_at, feature_at,
          entry_price, scanner_risk_tier, physical_episode_seq, stage_no,
          stage1_return_24h, stage1_atr7_pct, stage1_strict365, stage1_eligible,
          t100_tier, eligible_stage2, trade_decision, created_at)
        VALUES ($1,$2,$3,$4,$5,$6,'standard',2,2,0.20,$7,true,true,$8,
                true,'accepted',$9)""",
        signal_id, STRATEGY_ID, symbol, at, at - timedelta(minutes=30), closes[0],
        stage1_atr7_pct, t100_tier, at + timedelta(seconds=8))


async def add_bar(conn, symbol, index, *, open_, high, low, close, offset_s=0):
    await conn.execute("""
        INSERT INTO public.candles (symbol, interval, open_time, open, high, low,
          close, volume, amount)
        VALUES ($1,'Min30',$2,$3,$4,$5,$6,1,100000)""",
        symbol, T + timedelta(seconds=offset_s) + timedelta(minutes=30 * index),
        open_, high, low, close)


@pytest_asyncio.fixture
async def world(monkeypatch):
    await provision_full_schema()
    source = await role_pool("t100_v40_signal_reader", readonly=True)
    runtime = await role_pool("t100_live_executor_runtime", readonly=False, size=3)
    venue = IsolatedMexcVenue(api_key=KEY, api_secret=SECRET, uid=UID,
                              cash="10000", leverage=3)
    for symbol in SYMBOLS:
        venue.list_contract(
            Contract(symbol, contract_size=D("1"), max_vol=D("20"),
                     price_unit=D("0.01")),
            price="100", depth_vol="200",
        )
    client = MexcTradeClient("https://api.mexc.com", api_key=KEY, api_secret=SECRET)
    client.client = venue.client(timeout=httpx.Timeout(5.0))
    clock = {"now": T0 + 25}
    notices = []

    async def notifier(kind, payload):
        notices.append((kind, payload))

    async def daily_loss():
        return D("0")

    def build(permit_provider=None, holder=None, manual=False):
        extra = {} if holder is None else {"holder_id": holder}
        env_ = dict(env())
        if manual:
            env_["T100_V40_MANUAL_RECONCILIATION_ENABLED"] = "true"
        return V40PortfolioApplication(
            env=env_, source_pool=source, runtime_pool=runtime, client=client,
            public_get=venue.client(), caps=caps(), permit_provider=permit_provider,
            notifier=notifier, daily_loss=daily_loss, clock_s=lambda: clock["now"],
            **extra,
        )

    conn = await owner()
    await add_contracts(conn)
    try:
        yield venue, build, clock, conn, notices
    finally:
        await conn.close()
        await source.close()
        await runtime.close()
        await reset_public_schema()


@pytest.mark.asyncio
async def test_default_permit_provider_never_posts(world):
    venue, build, clock, conn, notices = world
    await add_stage2(conn, 41, "ALPHA_USDT")
    report = await build().run_cycle()             # default provider: no permit
    assert report.status == "V40_APP_ENTRY_PERMIT_UNAVAILABLE", report.events
    assert report.account_identity_verified is True
    assert report.child_count == 3 and report.order_contracts == "50"
    assert venue.posts == [] and report.order_post_may_have_occurred is False
    assert report.observed_entry_plan["order_contracts"] == "50"
    assert report.observed_entry_plan["margin_mode"] == "CROSS"
    assert report.observed_entry_plan["leverage"] == 3
    assert report.observed_entry_plan["child_count"] == 3


@pytest.mark.asyncio
async def test_retired_history_full_application_intake_still_never_posts(world):
    """The real application consumes Stage2 after retirement, with zero POST."""
    import time
    from app.t100_v40_legacy_retirement import (
        CONFIRM_COMPLETED,STATUS_APPLIED,apply_eul789_retirement,
    )
    from app.t100_v40_tag756_no_dispatch_abort import (
        ABORT_REASON,EXACT_OID as TAG_OID,SIGNAL_ID as TAG_SIGNAL,SYMBOL as TAG_SYMBOL,
    )
    from tests.test_t100_v40_legacy_retirement_postgres import completed,seed

    venue, build, clock, conn, notices = world
    runtime=build().executor.pool
    await seed(runtime)
    retired=await apply_eul789_retirement(
        pool=runtime,reader=completed("125"),apply_approved=True,
        confirmation=CONFIRM_COMPLETED,
    )
    assert retired["status"]==STATUS_APPLIED,retired
    await conn.execute("""
        INSERT INTO public.t100_live_v40_slot_reservations
        (signal_id,symbol,external_oid,modeled_notional_usdt,
         ledger_sha256,inventory_sha256,snapshot_observed_at,
         holder_id,fencing_token,state)
        VALUES($1,$2,$3,100,$4,$5,clock_timestamp()-interval '3 hours',
               'tag-holder',8,'RELEASED')
    """,TAG_SIGNAL,TAG_SYMBOL,TAG_OID,"c"*64,"d"*64)
    await conn.execute("""
        INSERT INTO public.t100_live_order_intents
        (signal_id,symbol,external_oid,reference_price,notional_usdt,
         volume_contracts,stop_price,state,failure_reason)
        VALUES($1,$2,$3,2,100,50,3,'REVIEW',$4)
    """,TAG_SIGNAL,TAG_SYMBOL,TAG_OID,ABORT_REASON)
    signal_time=(int(time.time())//1800+1)*1800
    offset=signal_time-T0
    await add_stage2(conn,41,"ALPHA_USDT",offset_s=offset)
    clock["now"]=signal_time+60
    report=await build().run_cycle()
    assert report.status=="V40_APP_ENTRY_PERMIT_UNAVAILABLE",report.events
    assert report.account_identity_verified is True
    assert report.child_count==3 and report.order_contracts=="50"
    assert report.order_post_may_have_occurred is False
    assert venue.posts==[]
    # A new application epoch does not fabricate logical-position history.
    assert await conn.fetchval(
        "SELECT count(*) FROM public.t100_v40_logical_positions"
    )==0


@pytest.mark.asyncio
async def test_legacy_submitting_blocks_new_exposure_without_reset(world):
    venue, build, clock, conn, notices = world
    await add_stage2(conn, 41, "ALPHA_USDT")
    await conn.execute("""
        INSERT INTO public.t100_live_v40_slot_reservations
          (signal_id,symbol,external_oid,modeled_notional_usdt,ledger_sha256,
           inventory_sha256,snapshot_observed_at,holder_id,fencing_token,state)
        VALUES (900,'LEGACY_USDT','legacy-submitting-900',1,$1,$1,now(),'legacy',1,
                'SUBMITTING')
    """, "0" * 64)
    await conn.execute("""
        INSERT INTO public.t100_live_order_intents
          (signal_id,symbol,external_oid,reference_price,notional_usdt,
           volume_contracts,stop_price,state)
        VALUES (900,'LEGACY_USDT','legacy-submitting-900',100,1,1,75,'SUBMITTING')
    """)
    report = await build().run_cycle()
    assert report.status == "V40_APP_LEGACY_RECOVERY_REQUIRED"
    assert report.ordinary is True
    assert venue.posts == []
    assert await conn.fetchval(
        "SELECT state FROM public.t100_live_order_intents WHERE signal_id=900"
    ) == "SUBMITTING"
    assert await conn.fetchval(
        "SELECT state FROM public.t100_live_v40_slot_reservations WHERE signal_id=900"
    ) == "SUBMITTING"
    assert any("origins_checked=1" in event for event in report.events)


@pytest.mark.asyncio
async def test_full_lifecycle_through_successive_cycles(world, monkeypatch):
    venue, build, clock, conn, notices = world
    certify_in_test_only(monkeypatch)
    await add_stage2(conn, 40, "ECHO_USDT", closes=VOLATILE)       # VOL30 skip
    for signal_id, symbol in zip(range(41, 45), SYMBOLS[:4]):
        await add_stage2(conn, signal_id, symbol)
    app = build(issue_test_permit)

    # Flat account: VOL30 rejection, then four successive entries (0 -> 4).
    statuses = [(await app.run_cycle()).status for _ in range(5)]
    assert statuses == ["V40_APP_VOL30_SKIP"] + ["V40_APP_ENTRY_OPENED"] * 4
    assert (await app.run_cycle()).status == "V40_APP_FOUR_SLOTS_OCCUPIED"
    assert len(venue.positions) == 4
    for position in venue.positions.values():                      # 50 = 17+17+16
        stops = [s for s in venue.stops.values()
                 if s["positionId"] == position.position_id and s["state"] == 1]
        assert len(stops) == 3 and sum(D(str(s["vol"])) for s in stops) == position.hold_vol
    assert sum(1 for kind, _ in notices if kind.endswith("OPEN_PROTECTED")) == 4

    # Observation without new signals: candles complete, trailing decided.
    clock["now"] = T0 + 3600 + 30                                  # bar T+1800 done
    await add_bar(conn, "ALPHA_USDT", 1, open_=99, high=100, low=85, close=85.1)
    for symbol in ("BRAVO_USDT", "CHARLIE_USDT", "DELTA_USDT"):
        await add_bar(conn, symbol, 1, open_=100, high=101, low=99, close=100)
    venue.move_price("ALPHA_USDT", "85.1")
    report = await app.run_cycle()
    assert report.status == "V40_APP_FOUR_SLOTS_OCCUPIED"          # still 4 held
    alpha = [s for s in venue.stops.values()
             if s["symbol"] == "ALPHA_USDT" and s["state"] == 1]
    assert len({s["stopLossPrice"] for s in alpha}) == 1           # one trailing level
    trail = D(str(alpha[0]["stopLossPrice"]))
    assert trail < D("175")

    # Funding settles on CHARLIE; ALPHA's trail fires; BRAVO's SL75 covers
    # only partially on a thin book (residual -> delayed forced exit).
    venue.settle_funding("CHARLIE_USDT", "0.0001")
    venue.move_price("ALPHA_USDT", str(trail + D("0.5")))
    venue.set_asks("BRAVO_USDT", [("175.5", "30")])
    venue.move_price("BRAVO_USDT", "175", rebook=False)
    venue.set_book("BRAVO_USDT", price="175", depth_vol="200")
    clock["now"] = T0 + 5400 + 30
    await add_bar(conn, "ALPHA_USDT", 2, open_=85.1, high=float(trail) + 1,
                  low=85.1, close=float(trail) + 1)
    await add_bar(conn, "BRAVO_USDT", 2, open_=100, high=176, low=100, close=175)
    for symbol in ("CHARLIE_USDT", "DELTA_USDT"):
        await add_bar(conn, symbol, 2, open_=100, high=101, low=99, close=100)
    report = await app.run_cycle()
    events = " ".join(report.events)
    assert "v40l41:V40_LOGICAL_POSITION_CLOSED_SLOT_RELEASED" in events
    assert "v40l42:V40_LOGICAL_RESIDUAL_COVERED_SLOT_RELEASED" in events
    assert report.slots_in_use == 2
    assert D(report.funding_by_logical["v40l43"]) == D("0.5")      # 50 x 100 x 1e-4
    assert set(p.symbol for p in venue.positions.values()) == {"CHARLIE_USDT", "DELTA_USDT"}

    # Final accounting is exactly-once and transactionally rolls back an
    # inconsistent funding snapshot, even when the position is already closed.
    from app.t100_v40_logical_accounting import V40LogicalAccountingHalted

    closed = await app.executor.load("v40l41")
    assert closed["state"] == "CLOSED"
    assert await app.accounting.finalize(closed) == "V40_ACCOUNTING_ALREADY_FINAL"
    count_before = await conn.fetchval(
        "SELECT count(*) FROM public.t100_v40_funding_settlements WHERE position_id=$1",
        closed["position_id"],
    )
    assert count_before == 0
    async def conflicting_funding(*_args):
        return [{"id": "990001", "positionId": closed["position_id"],
                 "symbol": closed["symbol"], "settleTime": int(clock["now"] * 1000),
                 "rate": "0.0001", "positionValue": "5000", "funding": "0.5"}]

    with monkeypatch.context() as patch:
        patch.setattr(app.accounting, "collect_funding", conflicting_funding)
        with pytest.raises(V40LogicalAccountingHalted, match="V40_FUNDING_TOTAL_DIFFERS_FROM_VENUE"):
            await app.accounting.finalize(closed)
    assert await conn.fetchval(
        "SELECT count(*) FROM public.t100_v40_funding_settlements WHERE position_id=$1",
        closed["position_id"],
    ) == count_before
    assert await conn.fetchval(
        "SELECT count(*) FROM public.t100_v40_logical_accounting WHERE logical_id=$1",
        closed["logical_id"],
    ) == 1

    # Restart: a new application instance recovers the occupied positions.
    posts = len(venue.posts)
    restarted = build(issue_test_permit)
    report = await restarted.run_cycle()
    assert report.status == "V40_APP_WAIT_GENUINE_STAGE2"
    assert report.slots_in_use == 2 and len(venue.posts) == posts

    # A new genuine signal can use a freed slot (subsequent availability).
    await add_stage2(conn, 46, "FOXTROT_USDT", offset_s=5400)
    clock["now"] = T0 + 5400 + 25
    report = await restarted.run_cycle()
    assert report.status == "V40_APP_ENTRY_OPENED" and report.slots_in_use == 3


@pytest.mark.asyncio
async def test_ambiguous_entry_child_reconciled_and_unowned_exposure_halts(world, monkeypatch):
    venue, build, clock, conn, notices = world
    certify_in_test_only(monkeypatch)
    await add_stage2(conn, 41, "ALPHA_USDT")
    app = build(issue_test_permit)
    venue.inject("/order/create", "timeout_after")                 # child 1
    report = await app.run_cycle()
    assert report.status == "V40_APP_ENTRY_OPENED"
    assert len(venue.posts) == 3                                   # never re-sent
    # A position the ledger does not own (e.g. manual trade) blocks everything.
    await venue_open_manual(venue)
    report = await app.run_cycle()
    assert report.status == "V40_APP_UNOWNED_VENUE_EXPOSURE"
    assert len(report.unowned_inventory) == 1
    assert report.unowned_inventory[0]["symbol"] == "DELTA_USDT"
    assert report.unowned_inventory[0]["status"] == "UNOWNED_POSITION_RECONCILIATION_REQUIRED"


async def venue_open_manual(venue):
    client = MexcTradeClient("https://api.mexc.com", api_key=KEY, api_secret=SECRET)
    client.client = venue.client()
    await client._private_post("/api/v1/private/order/create", {
        "symbol": "DELTA_USDT", "price": "100", "vol": "1", "leverage": 3, "side": 3,
        "type": 5, "openType": 2, "positionMode": 1, "externalOid": "manual1",
    })


@pytest.mark.asyncio
async def test_foreign_account_and_review_state_fail_closed(world, monkeypatch):
    venue, build, clock, conn, notices = world
    certify_in_test_only(monkeypatch)
    await add_stage2(conn, 41, "ALPHA_USDT")
    venue.uid = "73000099"
    report = await build(issue_test_permit).run_cycle()
    assert report.status == "V40_APP_ACCOUNT_UID_BINDING_NOT_VERIFIED"
    assert venue.posts == []
    venue.uid = UID
    venue.stop_aggregation = "replace"                 # unverified hazard
    report = await build(issue_test_permit).run_cycle()
    assert report.status == "V40_APP_OPERATOR_REVIEW_REQUIRED"
    posts = len(venue.posts)
    review_app = build(issue_test_permit)
    again = await review_app.run_cycle()
    assert again.status == "V40_APP_OPERATOR_REVIEW_REQUIRED"   # latched
    assert again.review_monitor_only is True
    assert not again.ordinary
    assert again.entry_permit_result == "NOT_REQUESTED"
    assert again.review_inventory["status"] == "OBSERVED_NONAUTHORIZING"
    assert again.review_inventory["positions"] == 1
    assert again.review_inventory["logicals"][0]["symbol"] == "ALPHA_USDT"
    assert again.review_inventory["logicals"][0]["observed_positions"] == 1
    assert len(venue.posts) == posts
    assert any(kind == "review" and
               payload.get("inventory_status") == "OBSERVED_NONAUTHORIZING"
               for kind, payload in notices)
    assert json.dumps(again.events) is not None

    async def unavailable(*args, **kwargs):
        raise RuntimeError("simulated GET failure")

    monkeypatch.setattr(review_app.probe, "raw_open_positions", unavailable)
    failed_read = await review_app.run_cycle()
    assert failed_read.status == "V40_APP_OPERATOR_REVIEW_REQUIRED"
    assert failed_read.review_monitor_only is True
    assert failed_read.review_inventory == {"status": "INVENTORY_UNVERIFIED"}
    assert failed_read.entry_permit_result == "NOT_REQUESTED"
    assert len(venue.posts) == posts


@pytest.mark.asyncio
async def test_four_slot_review_native_close_durable_evidence_and_restart(world, monkeypatch):
    """Exercise real restricted-role storage and signed simulated GETs.

    Native close occurs in the isolated venue, not by a production POST.
    REVIEW remains latched and the other three positions are untouched.
    """
    venue, build, clock, conn, notices = world
    certify_in_test_only(monkeypatch)
    for signal_id, symbol in zip(range(41, 45), SYMBOLS[:4]):
        await add_stage2(conn, signal_id, symbol)
    app = build(issue_test_permit)
    for _ in range(4):
        assert (await app.run_cycle()).status == "V40_APP_ENTRY_OPENED"
    target = await app.executor.load("v40l41")
    pid = target["position_id"]
    # Isolated fixture only: simulate an incident after a known protected entry.
    await conn.execute(
        "UPDATE public.t100_v40_logical_positions SET state='REVIEW', "
        "review_reason='TEST_ISOLATED_INCIDENT' WHERE logical_id=$1",
        target["logical_id"],
    )
    posts = len(venue.posts)
    baseline = await app.run_cycle()
    assert baseline.status == "V40_APP_OPERATOR_REVIEW_REQUIRED"
    assert baseline.review_inventory["reconciliation"]["status"] == "BASELINE_OBSERVED_NONAUTHORIZING"
    # Three attached stop children execute on the target only.
    venue.move_price("ALPHA_USDT", "176")
    assert len(venue.positions) == 3
    after = await app.run_cycle()
    assert after.status == "V40_APP_OPERATOR_REVIEW_REQUIRED"
    reconciliation = after.review_inventory["reconciliation"]
    assert reconciliation["unchanged_peer_count"] == 3
    assert reconciliation["closed_record_and_funding_observed"] is True
    assert reconciliation["recorded_close_fills"]["verified"] is True
    count = reconciliation["recorded_fill_sets_persisted"]
    assert count > 0
    assert reconciliation["slot_release_allowed"] is False
    assert after.slots_in_use == 4
    assert after.live_authorization is False
    assert len(venue.posts) == posts
    stored = await conn.fetchrow(
        "SELECT count(*) AS n, sum(deal_volume) AS quantity "
        "FROM public.t100_live_order_fill_sets "
        "WHERE position_id=$1 AND side='CLOSE_SHORT'", pid,
    )
    assert stored["n"] == count
    assert stored["quantity"] == target["filled_contracts"]
    deals = await conn.fetchval(
        "SELECT count(*) FROM public.t100_live_order_fills "
        "WHERE position_id=$1 AND side='CLOSE_SHORT'", pid,
    )
    assert deals == reconciliation["recorded_close_fills"]["deal_count"]
    repeated = await app.run_cycle()
    assert repeated.review_inventory["reconciliation"]["recorded_fill_sets_persisted"] == count
    assert await conn.fetchval(
        "SELECT count(*) FROM public.t100_live_order_fill_sets "
        "WHERE position_id=$1 AND side='CLOSE_SHORT'", pid,
    ) == count
    # A new worker cannot invent the missing pre-incident inventory, but the
    # exact observed deals remain available in the durable ledger.
    restarted = build(issue_test_permit)
    result = await restarted.run_cycle()
    assert result.status == "V40_APP_OPERATOR_REVIEW_REQUIRED"
    assert result.review_inventory["reconciliation"]["status"] == "NO_MATCHING_PRIOR_OBSERVATION"
    assert await conn.fetchval(
        "SELECT count(*) FROM public.t100_live_order_fills "
        "WHERE position_id=$1 AND side='CLOSE_SHORT'", pid,
    ) == deals
    assert (await restarted.executor.load("v40l41"))["state"] == "REVIEW"
    assert len(venue.posts) == posts


@pytest.mark.asyncio
async def test_paper_transport_forwards_only_gets_and_closes_delegate():
    from app.t100_v40_portfolio_application import (
        V40PortfolioApplicationHalted,V40ReadOnlyMexcClient,
    )

    class Delegate:
        def __init__(self):
            self.closed=False
        async def _private_get(self,path,params=None):
            return "private",path,params
        async def _public_get(self,path,params=None):
            return "public",path,params
        async def close(self):
            self.closed=True

    delegate=Delegate()
    client=V40ReadOnlyMexcClient(delegate)
    assert (await client._private_get("/private",{"a":1}))==(
        "private","/private",{"a":1}
    )
    assert (await client._public_get("/public"))==("public","/public",None)
    with pytest.raises(V40PortfolioApplicationHalted) as halted:
        await client._private_post("/order",{"secret":"never-sent"})
    assert str(halted.value)=="V40_APP_READ_ONLY_POST_FORBIDDEN"
    await client.close()
    assert delegate.closed is True


@pytest.mark.asyncio
async def test_disabled_monitor_is_clean_oneshot_and_invalid_enabled_config_halts(capsys):
    from app.t100_v40_portfolio_application import run_application_monitor

    assert await run_application_monitor({}, max_cycles=1) == 0
    assert await run_application_monitor(worker_env(), max_cycles=1) == 0
    assert "V40_APP_DISABLED" in capsys.readouterr().out
    enabled_bad_paper = worker_env(
        T100_V40_PORTFOLIO_APPLICATION_ENABLED="true",
        T100_LIVE_KILL_SWITCH="false",
    )
    assert await run_application_monitor(enabled_bad_paper, max_cycles=1) == 2
    output = capsys.readouterr().out
    assert "V40_PORTFOLIO_WORKER_PAPER_ISOLATION_HALT" in output
    assert "paper_kill_switch_must_be_engaged" in output


@pytest.mark.asyncio
async def test_monitor_halt_notice_reaches_mocked_discord_transport(monkeypatch):
    import asyncio
    from app import t100_v40_discord_events as discord
    from app import t100_v40_portfolio_application as module
    from app.t100_v40_position_events import V40PositionEventChannel

    pool_options=[]
    class Pool:
        def acquire(self):
            raise AssertionError("notification test must not use SQL")

        async def close(self):
            return None

    async def create_pool(**kwargs):
        pool_options.append(kwargs)
        return Pool()

    class Events:
        def __init__(self, **kwargs):
            self.wake = asyncio.Event()

        async def run(self):
            return None

        def mark_rest_reconciled(self, now_ms):
            return None

    captured={}
    class App:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        def clock_s(self):
            return 0.0

        async def run_cycle(self):
            return module.V40AppCycleReport("V40_APP_TEST_HALT_DELIVERY")

    delivered = []

    async def send(env, notice):
        delivered.append((env, notice))
        return True

    import asyncpg
    monkeypatch.setattr(asyncpg, "create_pool", create_pool)
    monkeypatch.setattr(V40PositionEventChannel, "__init__", Events.__init__)
    monkeypatch.setattr(V40PositionEventChannel, "run", Events.run)
    monkeypatch.setattr(
        V40PositionEventChannel, "mark_rest_reconciled", Events.mark_rest_reconciled,
    )
    monkeypatch.setattr(module, "V40PortfolioApplication", App)
    monkeypatch.setattr(discord, "send_v40_notice", send)
    code = await module.run_application_monitor(
        worker_env(T100_V40_PORTFOLIO_APPLICATION_ENABLED="true"), max_cycles=1,
    )
    assert code == 2
    assert type(captured["client"]) is module.V40ReadOnlyMexcClient
    assert pool_options and all(o["max_size"]==1 for o in pool_options)
    assert len(delivered) == 1
    notice = delivered[0][1]
    assert notice.severity == "error"
    # Labelled embed format: the halt code appears as a named field, never a
    # raw comma-separated status dump.
    field_values = {f["name"]: f["value"] for f in notice.fields}
    assert "V40_APP_TEST_HALT_DELIVERY" in field_values.get("Code", "")
    assert "Halt code:" in notice.description


@pytest.mark.asyncio
async def test_fresh_start_new_guardian_and_default_application_no_orders(world):
    """Disposable PostgreSQL + in-memory venue, never production credentials."""
    from app.t100_live_guardian_readonly_once import GetOnlyMexcTransport
    from app.t100_v40_guardian_account_and_owned import observe_v40_account_and_owned
    from app.t100_v40_guardian_ledger_reader import PostgresV40GuardianLedgerReader

    venue, build, clock, conn, notices = world
    for table in (
        "t100_guardian_incident_state",
        "t100_guardian_incident_outbox",
        "t100_v40_execution_epochs",
        "t100_v40_legacy_retirements",
        "t100_live_order_intents",
        "t100_live_v40_slot_reservations",
        "t100_live_v40_dispatch_claims",
        "t100_v40_logical_positions",
        "t100_v40_child_orders",
    ):
        assert await conn.fetchval("SELECT count(*) FROM public." + table) == 0

    guardian_pool = await role_pool("t100_v40_guardian_reader", readonly=True)
    try:
        ledger = PostgresV40GuardianLedgerReader(guardian_pool)
        async with venue.client(timeout=httpx.Timeout(5.0)) as http:
            signed_get = GetOnlyMexcTransport(http, api_key=KEY, api_secret=SECRET)
            # All requests are handled by httpx.MockTransport in this fixture.
            assert not hasattr(signed_get, "_private_post")

            async def observe():
                return await observe_v40_account_and_owned(
                    ledger=ledger, signed_get=signed_get,
                )

            heartbeat = await observe()
            assert heartbeat.status == (
                "V40_GUARDIAN_FLAT_ACCOUNT_DOUBLE_GET_STANDBY_NONAUTHORIZING"
            ), heartbeat
            assert heartbeat.monitored_account_flat is True
            assert heartbeat.inventory_two_signed_get_bookends is True
            assert heartbeat.ledger_provenance_verified is True
            assert heartbeat.incident_alert is False
            assert heartbeat.legacy_retirement_archive_verified is False
            assert heartbeat.entry_allowed is heartbeat.live_authorization is False

            # Genuine scanner-shaped signal; real default permit provider.
            await add_stage2(conn, 41, "ALPHA_USDT")
            outcome = await build().run_cycle()
            assert outcome.status == "V40_APP_ENTRY_PERMIT_UNAVAILABLE", outcome.events
            assert outcome.order_post_may_have_occurred is False
            assert venue.posts == []
            assert (await observe()).monitored_account_flat is True

            # Fresh history does not make an invalid venue account healthy.
            venue.position_mode = 2
            halted = await observe()
            assert halted.status == "V40_GUARDIAN_ACCOUNT_HEDGE_MODE_UNVERIFIED_HALT"
            assert halted.incident_alert is True
            assert halted.entry_allowed is halted.live_authorization is False
            assert venue.posts == []
    finally:
        await guardian_pool.close()


async def _register_symbol(conn, venue, symbol, *, contract_size, price,
                           price_unit, max_vol, max_leverage):
    await conn.execute("""
        INSERT INTO public.contracts (symbol, base_coin, quote_coin, settle_coin,
          state, is_hidden, api_allowed, metadata, first_seen_at, last_seen_at)
        VALUES ($1, $2, 'USDT', 'USDT', 0, false, true, '{}', now(), now())
        ON CONFLICT DO NOTHING""", symbol, symbol.split("_")[0])
    venue.list_contract(
        Contract(symbol, contract_size=D(contract_size), max_vol=D(max_vol),
                 price_unit=D(price_unit), max_leverage=max_leverage),
        price=price, depth_vol="100000",
    )


async def _assert_protected_per_order_leverage(
    venue, symbol, *, contracts, stop_price, leverage=3,
):
    [position] = [p for p in venue.positions.values() if p.symbol == symbol]
    assert position.hold_vol == D(contracts)
    assert position.leverage == leverage
    stops = [s for s in venue.stops.values()
             if s["symbol"] == symbol and s["state"] == 1]
    assert len(stops) == 1
    assert D(str(stops[0]["vol"])) == D(contracts)
    assert D(str(stops[0]["stopLossPrice"])) == D(stop_price)


@pytest.mark.asyncio
async def test_take_signal_1045_unopened_default_1x_opens_at_explicit_3x(
    world, monkeypatch,
):
    venue, build, clock, conn, notices = world
    certify_in_test_only(monkeypatch)
    venue.cash = D("58.09566261")
    venue.leverage = 1                         # unopened contract default GET
    await _register_symbol(
        conn, venue, "TAKE_USDT", contract_size="10", price="0.05",
        price_unit="0.00001", max_vol="10900", max_leverage=50,
    )
    await add_stage2(
        conn, 1045, "TAKE_USDT", closes=[0.05] * 49,
        stage1_atr7_pct=4.060584671393546, t100_tier="LOW_100",
    )
    report = await build(issue_test_permit).run_cycle()
    assert report.status == "V40_APP_ENTRY_OPENED", report.events
    assert report.signal_id == 1045 and report.symbol == "TAKE_USDT"
    assert D(str(report.modeled_notional_usdt)) == D("14.5239156525")
    assert report.order_contracts == "29" and report.child_count == 1
    assert report.entry_permit_result == "RETURNED"
    assert venue.leverage == 1                 # never mutates account setting
    assert len(venue.posts) == 1
    path, payload = venue.posts[0]
    assert path == "/api/v1/private/order/create"
    assert payload["leverage"] == 3
    assert payload["side"] == 3 and payload["type"] == 5
    assert payload["openType"] == 2 and payload["positionMode"] == 1
    assert payload["vol"] == "29"
    assert D(payload["price"]) == D("0.05")
    assert D(payload["stopLossPrice"]) == D("0.0875")
    assert payload["lossTrend"] == 1
    await _assert_protected_per_order_leverage(
        venue, "TAKE_USDT", contracts="29", stop_price="0.0875",
    )


@pytest.mark.asyncio
async def test_not_signal_1059_unopened_default_1x_opens_at_explicit_3x(
    world, monkeypatch,
):
    venue, build, clock, conn, notices = world
    certify_in_test_only(monkeypatch)
    venue.cash = D("58.09566261")
    venue.leverage = 1                         # unopened contract default GET
    await _register_symbol(
        conn, venue, "NOT_USDT", contract_size="1000", price="0.0002861",
        price_unit="0.0000001", max_vol="7000", max_leverage=20,
    )
    await add_stage2(
        conn, 1059, "NOT_USDT", closes=[0.0002861] * 49,
        stage1_atr7_pct=9.356212062510407, t100_tier="HIGH_225",
    )
    report = await build(issue_test_permit).run_cycle()
    assert report.status == "V40_APP_ENTRY_OPENED", report.events
    assert report.signal_id == 1059 and report.symbol == "NOT_USDT"
    assert D(str(report.modeled_notional_usdt)) == D("36.30978913125")
    assert report.order_contracts == "126" and report.child_count == 1
    assert report.entry_permit_result == "RETURNED"
    assert venue.leverage == 1                 # never mutates account setting
    assert len(venue.posts) == 1
    path, payload = venue.posts[0]
    assert path == "/api/v1/private/order/create"
    assert payload["leverage"] == 3
    assert payload["side"] == 3 and payload["type"] == 5
    assert payload["openType"] == 2 and payload["positionMode"] == 1
    assert payload["vol"] == "126"
    assert D(payload["price"]) == D("0.0002861")
    assert D(payload["stopLossPrice"]) == D("0.0005007")
    assert payload["lossTrend"] == 1
    await _assert_protected_per_order_leverage(
        venue, "NOT_USDT", contracts="126", stop_price="0.0005007",
    )


@pytest.mark.asyncio
async def test_contract_without_3x_fails_before_permit_or_post(world, monkeypatch):
    venue, build, clock, conn, notices = world
    certify_in_test_only(monkeypatch)
    venue.contracts["ALPHA_USDT"].max_leverage = 2
    await add_stage2(conn, 41, "ALPHA_USDT")
    report = await build(issue_test_permit).run_cycle()
    assert report.status == "V40_APP_CONTRACT_LEVERAGE_UNSUPPORTED"
    assert report.entry_permit_result == "NOT_REQUESTED"
    assert report.order_post_may_have_occurred is False
    assert venue.posts == []


@pytest.mark.asyncio
async def test_contract_without_cross_margin_fails_before_permit_or_post(
    world, monkeypatch,
):
    venue, build, clock, conn, notices = world
    certify_in_test_only(monkeypatch)
    venue.contracts["ALPHA_USDT"].position_open_type = 1
    await add_stage2(conn, 41, "ALPHA_USDT")
    report = await build(issue_test_permit).run_cycle()
    assert report.status == "V40_APP_CONTRACT_CROSS_MARGIN_UNSUPPORTED"
    assert report.entry_permit_result == "NOT_REQUESTED"
    assert report.order_post_may_have_occurred is False
    assert venue.posts == []


@pytest.mark.asyncio
async def test_invalid_position_mode_fails_before_permit_or_post(world, monkeypatch):
    venue, build, clock, conn, notices = world
    certify_in_test_only(monkeypatch)
    venue.position_mode = 2                   # one-way, not Hedge Mode
    await add_stage2(conn, 41, "ALPHA_USDT")
    report = await build(issue_test_permit).run_cycle()
    assert report.status == "V40_APP_HEDGE_MODE_REQUIRED"
    assert report.entry_permit_result == "NOT_REQUESTED"
    assert report.order_post_may_have_occurred is False
    assert venue.posts == []


@pytest.mark.asyncio
async def test_mexc_leverage_rejection_is_reconciled_once_and_fails_closed(
    world, monkeypatch,
):
    venue, build, clock, conn, notices = world
    certify_in_test_only(monkeypatch)
    await add_stage2(conn, 41, "ALPHA_USDT")
    venue.inject("/order/create", "reject_leverage")
    report = await build(issue_test_permit).run_cycle()
    assert report.status == "V40_APP_OPERATOR_REVIEW_REQUIRED"
    assert any(
        "V40_LOGICAL_CHILD_POST_REJECTED_NO_RETRY" in event
        for event in report.events
    )
    assert venue.requests.count(
        ("POST", "/api/v1/private/order/create")
    ) == 1                                    # never re-sent
    assert venue.positions == {}
    assert await conn.fetchval(
        "SELECT count(*) FROM public.t100_v40_logical_positions WHERE state='REVIEW'"
    ) == 1


@pytest.mark.asyncio
async def test_unopened_default_1x_ambiguous_post_reconciles_without_resend(
    world, monkeypatch,
):
    venue, build, clock, conn, notices = world
    certify_in_test_only(monkeypatch)
    venue.leverage = 1
    await add_stage2(conn, 41, "ALPHA_USDT")
    venue.inject("/order/create", "timeout_after")     # executed, ACK lost
    report = await build(issue_test_permit).run_cycle()
    assert report.status == "V40_APP_ENTRY_OPENED", report.events
    assert report.order_post_may_have_occurred is True
    assert len(venue.posts) == 3                       # 3 children, no retry
    [position] = venue.positions.values()
    assert position.symbol == "ALPHA_USDT"
    assert position.leverage == 3
    assert position.hold_vol == D("50")
    stops = [s for s in venue.stops.values() if s["state"] == 1]
    assert len(stops) == 3 and sum(D(str(s["vol"])) for s in stops) == D("50")
    assert {D(str(s["stopLossPrice"])) for s in stops} == {D("175")}


@pytest.mark.asyncio
async def test_integrated_strategy_only_exact_lot_opens_in_isolated_venue(world):
    """No real exchange I/O: full app, isolated Postgres and mock venue."""
    from app.t100_v40_render_four_slot_portfolio_worker import _caps_from_env
    from tests.test_t100_v40_production_permit_provider import _owner_env, _provider

    venue, build, clock, conn, notices = world
    values = _owner_env(
        T100_V40_PORTFOLIO_APPLICATION_ENABLED="true",
        T100_V40_PORTFOLIO_MAX_ORDER_USDT="1",
        T100_V40_PORTFOLIO_MAX_TOTAL_USDT="1",
        T100_V40_PORTFOLIO_MAX_DAILY_LOSS_USDT="1",
    )
    provider = _provider(values)  # mock fresh Guardian/key evidence only
    app = build(provider)
    app.caps = _caps_from_env(values, strategy_sizing_only=True)

    async def obsolete_daily_cap_read():
        raise AssertionError("fixed daily-loss cap read must not be used")

    app.daily_loss = obsolete_daily_cap_read
    await add_stage2(conn, 41, "ALPHA_USDT")
    report = await app.run_cycle()
    assert report.status == "V40_APP_ENTRY_OPENED", report.events
    assert report.order_contracts == "50"
    assert report.child_count == 3
    assert report.entry_permit_result == "RETURNED"
    assert len(venue.posts) == 3
    assert sum(D(payload["vol"]) for _, payload in venue.posts) == D("50")
    assert all(D(payload["stopLossPrice"]) == D("175") for _, payload in venue.posts)
    assert all(payload["leverage"] == 3 and payload["openType"] == 2
               for _, payload in venue.posts)



@pytest.mark.asyncio
@pytest.mark.parametrize("at_entry_bookend",[False,True])
async def test_uid_700022_outage_blocks_post_and_fresh_cycle_recovers(
    world, at_entry_bookend,
):
    venue, build, clock, conn, notices = world
    if at_entry_bookend:
        await add_stage2(conn, 41, "ALPHA_USDT")
    else:
        await ensure_research_execution_epoch(conn)
    app = build()
    venue.uid_sequence = ([UID] if at_entry_bookend else []) + [700022]*3
    report = await app.run_cycle()
    assert report.status == "V40_APP_PRECHECK_READ_DEGRADED", report.events
    assert not report.account_identity_verified
    assert not report.order_post_may_have_occurred and venue.posts == []
    recovered = await app.run_cycle()
    assert recovered.status == (
        "V40_APP_ENTRY_PERMIT_UNAVAILABLE" if at_entry_bookend
        else "V40_APP_WAIT_GENUINE_STAGE2"
    ), recovered.events
    assert recovered.account_identity_verified and venue.posts == []


@pytest.mark.asyncio
async def test_uid_700022_then_real_mismatch_still_fails_closed(world):
    venue, build, clock, conn, notices = world
    venue.uid_sequence = [700022,"73000099"]
    report = await build().run_cycle()
    assert report.status == "V40_APP_ACCOUNT_UID_BINDING_NOT_VERIFIED"
    assert not report.account_identity_verified
    assert venue.posts == []
