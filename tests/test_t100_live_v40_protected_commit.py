"""Fixture DB transaction integration for protected V40 ACK/fills/checkpoints.

Uses an injected fake database with true rollback snapshots and an account lock.
NO MEXC requests, credentials, production migrations, or live-order settings.
A fake DB is NOT real PostgreSQL transaction/crash certification.
"""
from __future__ import annotations

import copy
from dataclasses import asdict, replace
from datetime import datetime, timezone, timedelta
from decimal import Decimal as D
import unittest
from unittest.mock import patch

from app.t100_live_v40_protected_commit import (
    ACK_INTENT_SQL, CURRENT_INTENT_SQL, INSERT_CHECKPOINT_SQL, INSERT_FILL_SQL,
    INSERT_FILL_SET_SQL, INSERT_REVISION_SQL, SLOT_ACK_SQL,
    SLOT_PROTECTED_SQL, UNRESOLVED_IDENTITIES_SQL, CLAIMS_FOR_COMMIT_SQL,
    PostgresProtectedV40Commit, ProtectedCommitHalted,
)
from app.t100_live_four_slot_attempt_journal import SLOT_ROW_SQL, DurableAttemptStage
from app.t100_live_execution import deterministic_t100_entry_oid
from app.t100_live_four_slot_snapshot_coordinator import LedgerSnapshot, FourSlotSnapshotResult, _ledger_digest, _venue_digest
from app.t100_live_role_preflight import TARGET_ROLE
from app.t100_v40_tag756_no_dispatch_abort import EXACT_OID, _TAG756_RETAINED_HISTORY_SQL
from app.t100_live_four_slot_reservations import (
    CHECKPOINT_IDS_SQL, RESERVATIONS_SQL,
)
from app.t100_live_durable_recovery import recover_nonflat
from app.t100_live_v40_protected_finalization import prepare_protected_entries
from tests.test_t100_live_four_slot_attempt_outcome import ProtectedOutcomeTests
from tests.test_t100_live_four_slot_attempt_journal import (
    AttemptConn, AttemptTx, lease,
)
from tests.test_t100_live_four_slot_snapshot_coordinator import fixture
from tests.test_t100_live_durable_recovery import (
    revisions_for, intent as historical_intent,
)
from tests.test_t100_live_v40_protected_finalization import deal


class CommitTx(AttemptTx):
    async def __aenter__(self):
        await super().__aenter__()
        self.backup = copy.deepcopy((
            self.conn.pg.committed_fill_sets, self.conn.pg.committed_fills,
            self.conn.pg.committed_checkpoints,
            self.conn.pg.committed_revisions,
        ))
        return self

    async def __aexit__(self, typ, err, tb):
        if typ is not None:
            (
                self.conn.pg.committed_fill_sets,
                self.conn.pg.committed_fills,
                self.conn.pg.committed_checkpoints,
                self.conn.pg.committed_revisions,
            ) = self.backup
        return await super().__aexit__(typ, err, tb)


class CommitConn(AttemptConn):
    def transaction(self, *, isolation):
        return CommitTx(self, isolation)

    async def fetch(self, query, *args):
        if query == UNRESOLVED_IDENTITIES_SQL:
            self._require_lock()
            return [
                {"external_oid": row["external_oid"], "state": row["state"]}
                for row in self.pg.new_intents
                if row["state"] in {"PREPARED", "SUBMITTING", "UNKNOWN", "REVIEW"}
            ]
        if query==CLAIMS_FOR_COMMIT_SQL:
            self._require_lock()
            return [r for r in self.pg.claims if r["signal_id"] in args[0]]
        return await super().fetch(query, *args)

    async def fetchrow(self, query, *args):
        if query == CURRENT_INTENT_SQL:
            self._require_lock()
            return next((
                copy.deepcopy(row) for row in self.pg.new_intents
                if row["external_oid"] == args[0]
            ), None)
        if query==_TAG756_RETAINED_HISTORY_SQL:
            self._require_lock()
            return self.pg.tag_proof
        if "AS fill_sets" in query and "AS claims" in query:
            self._require_lock()
            return self.pg.incident_counts
        return await super().fetchrow(query, *args)

    async def fetchval(self, query, *args):
        self._require_lock()
        if query=="SELECT current_user":
            return TARGET_ROLE
        if "SELECT critical_latched FROM public.t100_guardian_incident_state" in query:
            return self.pg.incident_latched
        if query == ACK_INTENT_SQL:
            oid, sid, orderid = args
            row = next((
                r for r in self.pg.new_intents if
                r["external_oid"] == oid and r["signal_id"] == sid
                and r["state"] == "SUBMITTING"
                and r.get("exchange_order_id") is None
            ), None)
            if row is None or self.pg.failure == "ACK":
                return None
            row["state"], row["exchange_order_id"] = "ACK", orderid
            return row["id"]
        if query == INSERT_FILL_SET_SQL:
            order_id = args[0]
            if self.pg.failure == "FILL_SET" or order_id in self.pg.committed_fill_sets:
                return None
            self.pg.committed_fill_sets[order_id] = args
            return order_id
        if query == INSERT_FILL_SQL:
            trade_id = args[0]
            if self.pg.failure == "FILL" or trade_id in self.pg.committed_fills:
                return None
            self.pg.committed_fills[trade_id] = args
            return trade_id
        if query == INSERT_CHECKPOINT_SQL:
            pid = args[0]
            if self.pg.failure == "CHECKPOINT" or pid in self.pg.committed_checkpoints:
                return None
            self.pg.committed_checkpoints[pid] = args
            return pid
        if query == INSERT_REVISION_SQL:
            if self.pg.failure == "REVISION":
                return None
            pid, version = args[:2]
            key = (pid, version)
            if key in self.pg.committed_revisions:
                return None
            self.pg.committed_revisions[key] = args
            return len(self.pg.committed_revisions)
        if query in (SLOT_ACK_SQL, SLOT_PROTECTED_SQL):
            sid, oid, holder, token = args
            target = "ACK" if query == SLOT_ACK_SQL else "PROTECTED"
            before = "SUBMITTING" if target == "ACK" else "ACK"
            row = next((r for r in self.pg.reserved
                        if r["signal_id"] == sid and r["external_oid"] == oid
                        and r["holder_id"] == holder and r["fencing_token"] == token
                        and r["state"] == before), None)
            if row is None or self.pg.failure == "SLOT_" + target:
                return None
            row["state"] = target
            return sid
        return await super().fetchval(query, *args)


class CommitAcquire:
    def __init__(self, pg): self.pg = pg
    async def __aenter__(self): return CommitConn(self.pg)
    async def __aexit__(self, *exc): return False


class CommitPool:
    def __init__(self, pg):
        self.pg = pg
    def acquire(self):
        return CommitAcquire(self.pg)


class ProtectedCommitTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        prior = ProtectedOutcomeTests()
        await prior.asyncSetUp()
        self.pg = prior.pg
        self.pg.committed_fill_sets = {}
        self.pg.committed_fills = {}
        self.pg.committed_checkpoints = {}
        self.pg.committed_revisions = {}
        self.pg.failure = None
        self.store = PostgresProtectedV40Commit(CommitPool(self.pg))
        self.prior = prior
        self.order = copy.deepcopy(prior.venue.orders[(
            "FOURTH_USDT", prior.intent.external_oid,
        )])
        self.order["feeCurrency"] = "USDT"
        self.position_rows = copy.deepcopy(prior.venue.first_positions)
        self.stop_rows = copy.deepcopy(prior.venue.first_stops)
        self.inventory = copy.deepcopy(prior.complete.result)
        self.batch = prepare_protected_entries(
            stages=[prior.stage], intents=[prior.intent],
            pre_attempt_witness=prior.before,
            orders=[self.order], positions=self.position_rows,
            stops=self.stop_rows, inventory=self.inventory,
            deals_by_order_id={"990": [deal()]},
        )

    async def commit(self):
        return await self.store.persist_offline_unclaimed(
            batch=self.batch,
            pre_attempt_witness=self.prior.before,
            lease=lease(),
            observed_at=self.pg.reserved[0]["snapshot_observed_at"],
        )

    def snapshot(self):
        return copy.deepcopy((
            self.pg.reserved, self.pg.new_intents,
            self.pg.committed_fill_sets, self.pg.committed_fills,
            self.pg.committed_checkpoints, self.pg.committed_revisions,
        ))

    async def test_protected_fourth_slot_records_commit_atomically(self):
        result = await self.commit()
        self.assertEqual(
            result.status,
            "V40_PROTECTED_RECORDS_ATOMICALLY_PERSISTED_NONAUTHORIZING",
        )
        self.assertEqual(result.entries_committed, 1)
        self.assertTrue(result.db_atomic_commit_observed)
        self.assertFalse(result.venue_state_currently_verified)
        self.assertFalse(result.live_authorization)
        self.assertFalse(result.real_post_attempted)
        self.assertEqual(self.pg.new_intents[0]["state"], "ACK")
        self.assertEqual(self.pg.new_intents[0]["exchange_order_id"], "990")
        self.assertEqual(self.pg.reserved[0]["state"], "PROTECTED")
        self.assertEqual(len(self.pg.committed_fill_sets), 1)
        self.assertEqual(len(self.pg.committed_fills), 1)
        self.assertEqual(len(self.pg.committed_checkpoints), 1)
        self.assertEqual(len(self.pg.committed_revisions), 1)

    async def test_eul789_exact_expired_claim_recovers_existing_position_sql_only(self):
        # Fixture already passed the real protected outcome and fill preparation.
        # Rebind its immutable identities to the incident and flat historical ledger.
        x=self.batch.entries[0]
        oid=deterministic_t100_entry_oid(789,"EUL_USDT")
        i=replace(x.intent,signal_id=789,symbol="EUL_USDT",external_oid=oid)
        cp=replace(x.checkpoint,symbol=i.symbol,external_oid=oid)
        fs=replace(x.fill_set,symbol=i.symbol)
        batch=replace(self.batch,entries=(replace(x,intent=i,stage=DurableAttemptStage(789,oid),checkpoint=cp,fill_set=fs),))
        tag=dict(symbol="TAG_USDT",external_oid=EXACT_OID,exchange_order_id=None,
                 volume_contracts=D("1"),stop_price=D("1"),state="REVIEW")
        eul=dict(symbol=i.symbol,external_oid=oid,exchange_order_id=None,
                 volume_contracts=i.volume_contracts,stop_price=i.stop_price,state="SUBMITTING")
        pre=FourSlotSnapshotResult("FLAT_OBSERVED_NONAUTHORIZING",
                 ledger_hash=_ledger_digest(LedgerSnapshot([],[],[tag],[],True)),
                 critical_inventory_hash=_venue_digest([],[]))
        now=datetime.now(timezone.utc)
        old=now-timedelta(hours=1)
        reservation=dict(self.pg.reserved[0],signal_id=789,symbol=i.symbol,external_oid=oid,
                         ledger_sha256=pre.ledger_hash,inventory_sha256=pre.critical_inventory_hash,
                         snapshot_observed_at=old)
        self.pg.snapshot=LedgerSnapshot([],[],[tag,eul],[],True)
        self.pg.reserved=[dict(signal_id=756,symbol="TAG_USDT",external_oid=EXACT_OID,state="RELEASED"),reservation]
        self.pg.new_intents=[dict(tag,id=1,signal_id=756),
              dict(eul,id=2,signal_id=789,reference_price=i.reference_price,notional_usdt=i.notional_usdt)]
        self.pg.claims=[dict(signal_id=789,external_oid=oid,holder_id=lease().holder_id,
                            fencing_token=lease().fencing_token,state="POST_POSSIBLE_UNRESOLVED")]
        self.pg.tag_proof=dict(tag_intent_total=1,tag_slot_total=1,tag_claim_total=0,
                               tag_checkpoint_total=0,tag_revision_total=0,exact_retained_abort=1)
        self.pg.incident_counts=dict(slots=2,intents=2,claims=1,checkpoints=0,revisions=0,fill_sets=0,fills=0)
        self.pg.incident_latched=True
        args=dict(batch=batch,pre_attempt_witness=pre,original_claim_lease=lease(),
                  reservation_observed_at=old,protection_observed_at=now)
        # Active lease, changed reservation hash, malformed TAG proof, and
        # unrelated journal rows must never create any durable checkpoint.
        before=self.snapshot()
        with self.assertRaisesRegex(ProtectedCommitHalted,"ACTIVE_OR_UNVERIFIED_LEASE"):
            await self.store.persist_eul789_recovery(**args)
        self.assertEqual(self.snapshot(),before)
        self.pg.lease_unexpired=False
        self.pg.tag_proof["tag_claim_total"]=1
        with self.assertRaisesRegex(ProtectedCommitHalted,"RETAINED_TAG756_ABORT_UNVERIFIED"):
            await self.store.persist_eul789_recovery(**args)
        self.assertEqual(self.snapshot(),before)
        self.pg.tag_proof["tag_claim_total"]=0
        result=await self.store.persist_eul789_recovery(**args)
        self.assertTrue(result.db_atomic_commit_observed)
        self.assertEqual(result.entries_committed,1)
        self.assertEqual(self.pg.new_intents[0]["state"],"REVIEW")
        self.assertEqual(self.pg.new_intents[1]["state"],"ACK")
        self.assertEqual(self.pg.reserved[1]["state"],"PROTECTED")
        self.assertEqual(len(self.pg.committed_checkpoints),1)
        self.assertEqual(len(self.pg.committed_fills),1)
        self.assertEqual(self.pg.claims[0]["state"],"POST_POSSIBLE_UNRESOLVED")
        self.assertTrue(self.pg.incident_latched)
        self.assertFalse(result.live_authorization)

    async def test_failure_in_any_atomic_step_rolls_everything_back(self):
        for failure in ("ACK", "FILL_SET", "FILL", "CHECKPOINT",
                        "REVISION", "SLOT_ACK", "SLOT_PROTECTED"):
            with self.subTest(failure=failure):
                self.pg.failure = failure
                before = self.snapshot()
                with self.assertRaises(ProtectedCommitHalted):
                    await self.commit()
                self.assertEqual(self.snapshot(), before)
        self.pg.failure = None
        self.assertEqual((await self.commit()).entries_committed, 1)

    async def test_retries_after_commit_fail_closed_no_extra_fills(self):
        await self.commit()
        snapshot = self.snapshot()
        with self.assertRaises(ProtectedCommitHalted):
            await self.commit()
        self.assertEqual(self.snapshot(), snapshot)

    async def test_stale_fence_and_other_unknown_order_block_before_write(self):
        before = self.snapshot()
        self.pg.lease_token = 100
        with self.assertRaises(ProtectedCommitHalted):
            await self.commit()
        self.assertEqual(self.snapshot(), before)
        self.pg.lease_token = lease().fencing_token
        self.pg.new_intents.append({
            "id": 32, "external_oid": "outside", "state": "UNKNOWN",
        })
        before = self.snapshot()
        with self.assertRaisesRegex(ProtectedCommitHalted, "OTHER_INTENT_UNRESOLVED"):
            await self.commit()
        self.assertEqual(self.snapshot(), before)

    async def test_synthetic_four_position_restart_reconstruction_after_commit(self):
        await self.commit()
        snap, old_orders, positions, stops = fixture(3)
        cp = self.batch.entries[0].checkpoint
        record = asdict(cp)
        # Existing recovery validator reads the same OPEN/ACK and revision
        # semantics that the production SELECT-only ledger reader projects.
        rev = {
            **record, "write_reason": "ENTRY_PROTECTED",
        }
        snap.checkpoints.append(record)
        snap.revisions.append(rev)
        snap.intents.append(historical_intent(
            symbol=cp.symbol, external_oid=cp.external_oid,
            exchange_order_id=cp.exchange_order_id,
            volume_contracts=cp.contracts, stop_price=self.prior.intent.stop_price,
            state="ACK",
        ))
        old_orders.append(self.order)
        result = recover_nonflat(
            checkpoint_rows=snap.checkpoints,
            revision_rows=snap.revisions,
            intent_rows=snap.intents,
            stop_amendment_rows=snap.stop_amendments,
            orders=old_orders,
            positions=self.position_rows,
            stops=self.stop_rows,
            positions_complete=True, stops_complete=True,
        )
        self.assertEqual(len(result.recovered), 4)
        self.assertFalse(result.live_authorization)

    async def test_public_unclaimed_commit_entry_point_is_disabled(self):
        before = self.snapshot()
        with self.assertRaisesRegex(
            ProtectedCommitHalted,
            "V40_UNCLAIMED_PROTECTED_COMMIT_API_FORBIDDEN",
        ):
            await self.store.persist(
                batch=self.batch, pre_attempt_witness=self.prior.before,
                lease=lease(),
                observed_at=self.pg.reserved[0]["snapshot_observed_at"],
            )
        self.assertEqual(self.snapshot(), before)

    async def test_offline_fixture_legacy_commit_rejects_live_environment(self):
        for env in (
            {"T100_EXECUTION_MODE": "live"},
            {"T100_LIVE_ORDER_API_ENABLED": "true"},
            {"DATABASE_URL": "postgres://never-connect"},
            {"MEXC_API_KEY": "nonsecret-fixture"},
            {"MEXC_API_SECRET": "nonsecret-fixture"},
        ):
            with self.subTest(env=list(env)):
                before = self.snapshot()
                with patch.dict("os.environ", env):
                    with self.assertRaisesRegex(
                        ProtectedCommitHalted,
                        "V40_OFFLINE_UNCLAIMED_COMMIT_ENVIRONMENT_UNSAFE",
                    ):
                        await self.commit()
                self.assertEqual(self.snapshot(), before)

    def test_offline_unclaimed_fixture_is_not_called_by_any_app_module(self):
        from pathlib import Path
        for path in Path("app").glob("t100_live_*.py"):
            text = path.read_text(encoding="utf-8")
            self.assertNotIn(
                ".persist_offline_unclaimed(",
                text,
                msg=f"Forbidden runtime offline bypass: {path.name}",
            )

    def test_only_database_adapter_no_mexc_order_transport(self):
        import inspect
        import app.t100_live_v40_protected_commit as module
        source = inspect.getsource(module)
        for forbidden in (
            "submit_short_with_stop(", "MexcTradeClient(", "._private_post(",
            "LiveMutationPermit", "httpx.",
        ):
            self.assertNotIn(forbidden, source)


if __name__ == "__main__":
    unittest.main()
