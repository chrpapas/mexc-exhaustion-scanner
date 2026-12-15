# V40 supervised experimental mode — implementation proposal

**Proposal only: no authorization, artifact, trading, migration or deployment
is performed by this document. All exchange outcomes remain UNVERIFIED until
observed. This is not a normal-release design and does not set any release
constant.**

## 1. Architecture finding

The repository already contains the beginning of the required separation:

- `t100-v40-four-slot-supervised-validation-evidence/v1` permits an explicitly
  bounded validation with exact approved signals, slot/gross caps and five
  deferred outcome fields.
- `require_certified_transport_permit()` accepts a portfolio permit marked
  `supervised_validation=True` without requiring the normal release constants.
- `V40ProductionPermitProvider` still enforces current guardian, account, key,
  journal, lot, leverage and scope evidence at permit request.

That is not yet a complete experimental mode. In particular, the native-stop
amendment experiment is still blocked by a normal-release assertion:

- `app/t100_v40_native_stop_amend_transport.py`
- `app/t100_v40_portfolio_native_stop_transport.py`
- `app/t100_v40_portfolio_stop_supervisor_port.py`
- `app/t100_v40_unreleased_native_stop_cycle.py`

each require `LIVE_NATIVE_STOP_AMENDMENT_STATUS == "CERTIFIED"` before their
other checks. Thus the system can currently demand amendment lifecycle
evidence while preventing the bounded experiment that would collect it.
Flipping that constant would falsely certify undocumented venue behavior and
is not an acceptable solution.

The old four-slot worker also retains its one-order/child-split limitation.
The integrated `V40PortfolioApplication` is the only proposed experiment
runtime; this proposal does not revive the older worker.

## 2. Separation of authorization and certification

Use three distinct objects. None may be substituted for another.

### A. Supervised Experiment Authorization (SEA)

A short-lived, independently signed authorization to perform a bounded
experiment. It is **not** evidence that exchange behavior works.

Required fields:

| Field | Rule |
|---|---|
| `schema` | `t100-v40-supervised-experiment-authorization/v1` |
| `experiment_id` | unique ASCII identifier; every journal/permit/evidence row must carry it |
| `code_revision` | exact deployed 40-character SHA |
| `account_scope_sha256`, `account_uid_sha256` | dedicated account/key binding |
| `issued_at`, `expires_at` | shortest practical window, maximum 24 hours |
| `approved_signal_ids` | 1–4 unique current Stage2 IDs; first experiment starts with one |
| `max_open_positions` | 1 for first experiment; expansion requires a new SEA |
| `max_portfolio_gross_after_entry_usdt` | positive cap derived from unchanged frozen lots |
| `max_daily_loss_usdt`, `leverage` | unchanged execution controls |
| `independent_reviewer` / `account_owner` | out-of-band approvals, not environment flags |
| `emergency_runbook_digest` | exact reviewed owned-close/reconciliation procedure |
| `artifact_sha256` | digest of exact SEA bytes, stored as a Render secret |

The SEA contains **no outcome certification booleans**. It must not be accepted
by the normal release loader.

### B. Supervised Experiment Permit (SEP)

A typed, action-bound permit derived from a valid SEA and current entry-time
evidence. It is not a global adapter or native-stop certification.

Use a distinct `SupervisedExperimentPermit` type (or an equivalent explicit
scope, never a truthy environment flag) carrying:

- `experiment_id`, SEA digest, exact `signal_id` and `symbol`;
- action: `ENTRY`, `PROTECT`, `MANAGE`, or `EMERGENCY_CLOSE`;
- exact notional/gross/loss/leverage limits and current projected exposure;
- `management_only` for every non-entry action;
- current guardian/account/key/journal evidence references;
- experiment state and fencing token.

`ENTRY` is valid only for an approved signal while the experiment is armed and
below its cap. `PROTECT` covers native-stop placement/tightening only.
`MANAGE` covers delayed exits and risk-reducing trims. `EMERGENCY_CLOSE` covers
only the existing exact-position, one-claim close path.

### C. Experiment Outcome Report (EOR)

A separate append-only, independently reviewed report produced from actual
post-experiment evidence. It never authorizes an entry or amendment and cannot
be loaded as a release artifact.

Each outcome starts as `UNOBSERVED`. It may become `OBSERVED_PASS`,
`OBSERVED_FAIL` or `NOT_APPLICABLE` only with signed evidence references:

- exact native attached-stop lifecycle;
- live liquidation survival through SL75;
- per-position trailing and delayed exit;
- stop-amendment terminal reconciliation;
- four-slot positive close and funding reconciliation;
- partial-fill conservation, restart/reconnect behavior and emergency events.

`NOT_APPLICABLE` is allowed for an outcome the bounded experiment did not
encounter (for example, price never reached the stop). It is not a pass and
cannot support normal release certification.

## 3. Experiment state machine

Durable state transitions are keyed by `experiment_id` and a monotonically
increasing revision. No in-memory state is sufficient after restart.

```text
DRAFT
  -> AUTHORIZED_READ_ONLY          SEA signed; preflight collected
  -> ARMED                         current account/guardian/lot evidence valid
  -> ACTIVE                        first entry POST may have occurred
  -> HALT_NEW_EXPOSURE             any unexpected behavior, operator stop or expiry
  -> RECONCILING                   exact order/deal/stop/funding history recovered
  -> FLAT_CLOSED                   two flat bookends + terminal journal agreement
  -> OUTCOME_REVIEWED              EOR signed out of band
```

Additional transitions:

- `ARMED -> RECONCILING` for an unknown entry outcome; no retry.
- `ACTIVE -> HALT_NEW_EXPOSURE` is always permitted and is the default on any
  anomaly.
- `HALT_NEW_EXPOSURE` still permits protection, risk-reducing exits and exact
  emergency close, but never another entry.
- `RECONCILING` cannot return to `ACTIVE`. A new experiment requires verified
  flatness and a new SEA.
- Expiry disables new entries but not management of an already-open position.
- Deleting history, replacing a journal or changing `experiment_id` to retry is
  invalid.

## 4. Native-stop experiment without global certification

Replace the stop paths' first global-status check with an explicit two-lane
authorization decision:

```text
normal-release permit
    -> existing behavior unchanged:
       LIVE_NATIVE_STOP_AMENDMENT_STATUS must be CERTIFIED

valid SEP(PROTECT, exact experiment/signal/position/stop)
    -> no global constant is consulted or changed
    -> require all existing safeguards below
```

The second lane must still require:

- exact owned position ID, entry origin, native stop ID and current price;
- two critical-field-equal signed account/ledger bookends and fresh guardian;
- stop-market semantics (`stopLossType=0`, `stopLossReverse=2`, `lossTrend=1`),
  full effective protective quantity and SHORT side;
- tightening only, never relaxation, cancel/replace or quantity reduction;
- durable PREPARED -> SUBMITTING before any POST and at most one POST;
- redacted UNKNOWN on error/timeout, no automatic retry;
- independent signed GET and durable completion handoff before the amendment
  is treated as observed;
- new exposure halted if identity, quantity, state or provenance drifts.

Apply this helper to the four stop modules listed in section 1. Do not route
the legacy send-then-read MEXC adapter into the experiment. Its unsafe helper
remains disabled.

Normal-release `require_certified_transport_permit()` and all three global
status constants remain unchanged. An SEP is never accepted as a normal
production permit.

## 5. Minimum safeguards before the first experiment

These are independent of exchange outcomes and cannot be deferred:

1. Exact deployed-SHA review and unchanged strategy parity attestation using
   existing evidence; no new backtest is required.
2. Current Stage2 proof for the exact approved signal(s): `t100_p2_signals`,
   49 causal bars, original `(p2_at,id)` order and one valid CURRENT epoch
   with strict `p2_at > activated_at`.
3. Dedicated account/UID/key binding, order read/write scope and no withdrawal
   permission; fresh guardian unlatched/outbox-clear; two signed account
   inventory bookends with no unowned positions, stops or orders.
4. Current public/private CROSS contract and tier data, equity, exact unchanged
   lot/child plan, current tick/volume/depth checks and a positive independently
   modeled SL75 collateral surplus. Live liquidation survival is not asserted.
5. Native-stop request-contract review only: documented fields, position/stop
   identity, full-volume semantics, ACK limits and protection gap. This is not
   a venue lifecycle certificate.
6. Reviewed emergency runbook and continuously present incident responder who
   accepts slippage and partial-fill risk. The exact owned-close path must be
   available; orphan/manual position adoption remains forbidden.
7. Immutable journal/fencing, leader/claim recovery and a proven way to stop
   new exposure immediately while continuing protection and reconciliation.
8. Signed SEA with exact scope/digest/expiry, and entry-time permit evidence
   passing at the moment of the first action.

## 6. Evidence collected during the experiment

Store raw signed payloads securely outside Git; commit only redacted hashes
and reviewer notes. Every record includes `experiment_id`, UTC time, action,
request hash, pre/post inventory hashes and a result status. No record is an
attestation by itself.

| Experiment event | Evidence required | Outcome that may be evaluated afterward |
|---|---|---|
| Entry and child fills | order/external OID, deals, position delta, exact lot/child quantities, fees and origin | fill/partial-fill conservation; no duplicate POST |
| Attached SL75 | native stop ID, position ID, side, state, market type, full quantity, no reverse and readback time | attached protection, not trigger execution |
| Stop trigger, if it occurs | actual trigger event, executed order/deals, position reduction, terminal stop history | native-stop execution; never infer from cancel/close |
| Trailing/amendment | completed-bar cursor, old/new stop, same native ID, one POST, signed GET and terminal history | trailing and amendment terminal reconciliation |
| Partial native exit/delayed cover | residual quantity, turnover-quota use, delayed child fills and final flatness | per-position delayed exit and no over-cover |
| Funding/accounting | settlement IDs exactly once, fee/realized-PnL/funding totals and terminal reconciliation | funding accounting, later four-slot reconciliation |
| Restart/WebSocket | journal reload, REST resync, event deduplication and zero duplicate actions | durable recovery and transport degradation |
| Unexpected behavior | first anomaly, HALT_NEW_EXPOSURE transition, responder action and final state | incident handling; never silently converted to a pass |

An outcome that did not occur remains `UNOBSERVED` or `NOT_APPLICABLE`; the EOR
must not promote it to `OBSERVED_PASS`.

## 7. Implementation sequence

1. Add strict SEA/SEP/EOR types and loaders with no runtime wiring. Reject SEA
   or EOR documents in the normal release loader.
2. Add the two-lane experiment transport-permit helper and route the four stop
   modules through it. Keep the normal lane and global constants unchanged.
3. Bind `experiment_id` into the integrated application's existing logical,
   child, stop and incident journals (a later reviewed schema change if needed;
   no migration is performed for this proposal).
4. Add offline tests for wrong scope/signal/stop, loosening, duplicate POST,
   missing bookends, unknown outcomes, restart reconciliation, expiry and the
   rule that an EOR can never authorize another action.
5. Collect one-position read-only evidence, obtain the SEA out of band, then
   conduct the bounded experiment under the existing live-trial controls.
   Expand to four slots only with a new SEA after flat terminal reconciliation.
6. Only a later normal-release review may consider observed EOR evidence. An
   experiment never sets `V40_PORTFOLIO_RELEASE_STATUS`,
   `LIVE_ADAPTER_STATUS` or `LIVE_NATIVE_STOP_AMENDMENT_STATUS`.

## 8. Acceptance invariants

- No SEA, SEP or EOR alone can produce a POST.
- No global certification constant changes during an experiment.
- Every entry is exact-signal/cap bound; no frozen lot is resized.
- Every native stop remains full-volume MARKET SL75 and tightening-only.
- Any unexpected behavior immediately blocks new exposure while preserving
  protection, emergency recovery and durable reconciliation.
- Every outcome remains explicitly unverified until genuine evidence exists.
