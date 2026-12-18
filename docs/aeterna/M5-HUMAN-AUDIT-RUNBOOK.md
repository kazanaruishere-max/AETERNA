# M5 Human Audit Runbook

Status: PREPARATION ONLY
Gate: GATE-M5 remains PENDING_HUMAN_AUDIT
Task: TASK-M5-PREP-01
Date prepared: 2026-12-05

This runbook prepares evidence for the mandatory human review. It does not approve GATE-M5, authorize an order, or permit forward testing.

---

## 1. Gate Boundary

```text
Code readiness:
- REQ-EXE-001 server-side attached SL/TP: VERIFIED by unit tests
- REQ-EXE-002 server-side trailing stop: VERIFIED by unit tests
- REQ-EXE-003 credential handling: VERIFIED by unit tests
- REQ-EXE-004/005 log redaction and ACL: VERIFIED by unit tests

Gate status:
- GATE-M5 remains PENDING_HUMAN_AUDIT until operator supplies broker-demo evidence and explicit sign-off.
```

No runbook statement in this document is a substitute for broker evidence.

## 2. Preconditions

Before any demo execution:

- [ ] Demo account only; no real capital.
- [ ] MT5 terminal logged in and connected.
- [ ] Instrument: XAUUSDm only for the first audit.
- [ ] Symbol mapping is explicit; no prefix matching.
- [ ] Order size is the minimum permitted by broker/demo rules.
- [ ] SL method is ATR-based with multiplier `1.5`, period `14`, per invariant cheatsheet.
- [ ] Desired reward-to-risk is at least `2.0`.
- [ ] `execution_enabled` state is understood and the run is deliberate, operator-supervised.
- [ ] Killswitch path is identified before sending any order.
- [ ] A clean evidence folder exists outside git tracking, for example `.handoff/audits/m5-demo/` (gitignored). Do not place screenshots/logs with account identity in tracked docs.

If any precondition is false, stop. Do not place an order.

## 3. Required Evidence

Collect all items below before requesting sign-off.

### 3.1 Order request

- [ ] Internal order request summary with fields redacted:
  - symbol
  - direction (`BUY`/`SELL`)
  - volume
  - entry_price
  - sl_price
  - tp_price
  - derived RR
  - timestamp UTC
  - config hash
- [ ] Broker request payload confirmation showing SL and TP attached at send time.
- [ ] Filling mode detected and recorded, without account/server identifiers.

### 3.2 Broker result

- [ ] Broker retcode and comment, with ticket/account/server identifiers redacted before any repo storage.
- [ ] Executed price and timestamp.
- [ ] MT5 screenshot or exported deal/position record showing SL and TP attached server-side.
- [ ] Internal ticket-to-broker mapping recorded only in a local ignored evidence file, not in public docs.
- [ ] Proof that SL/TP were server-side, not merely local virtual stops.

### 3.3 Risk controls

- [ ] Risk calculation output: `0.5%` per-trade risk invariant checked.
- [ ] R:R calculation output: `>= 2.0` checked.
- [ ] Stop-distance check against broker stop level checked.
- [ ] Killswitch sanity: emergency stop path reviewed before execution.
- [ ] No naked order: code/test evidence from `tests/test_broker_bridge.py` reviewed.

### 3.4 Log sanitization

- [ ] Sample application log redacted.
- [ ] No password, token, account ID, ticket ID, server name, balance, equity, or credential in tracked artifacts.
- [ ] DPAPI/ACL evidence reviewed from existing tests (`test_dpapi_security.py`, `test_log_sanitizer_acl.py`).

### 3.5 Operator confirmation

- [ ] Operator confirms demo-only execution.
- [ ] Operator confirms SL/TP visible in MT5.
- [ ] Operator confirms no live capital was used.
- [ ] Operator signs the template in section 8.

## 4. Execution Sequence

1. Verify state:
   - `git status --short`
   - `git log --oneline -3`
   - `uv run pytest tests/test_broker_bridge.py tests/test_position_manager.py tests/test_mt5_thread_safety.py -q`
2. Confirm demo terminal and symbol:
   - `XAUUSDm`
   - spread acceptable under project rules
   - no rollover buffer active
3. Prepare one minimum-size order request with SL and TP.
4. Validate locally:
   - RR >= 2.0
   - SL distance valid against stop level
   - volume valid against broker volume min/step/max
5. Obtain explicit operator approval immediately before send.
6. Send exactly one demo order.
7. Capture broker result and MT5 position/deal state.
8. Immediately verify attached SL/TP in broker state.
9. Close or manage the demo position according to the pre-approved audit plan.
10. Redact all evidence before storing durable notes.
11. Stop. Do not proceed to forward test based on this runbook alone.

## 5. Pass Criteria

GATE-M5 may be proposed for human sign-off only if all are true:

```text
- One demo order executed successfully.
- SL and TP are attached server-side at execution.
- Internal mapping exists in ignored local evidence.
- Executed price/timestamp/SL/TP are recorded without secrets.
- RR >= 2.0.
- No naked order.
- No live capital.
- No account/server/ticket data in tracked docs.
- Operator explicitly approves.
```

## 6. Fail Criteria

Stop and do not request sign-off if any are true:

```text
- Order rejected without a documented reason.
- SL or TP missing from broker state.
- Ticket cannot be mapped confidently.
- Account/server/credential data would be exposed.
- Real-money account is selected.
- Killswitch path is unavailable or untested.
- R:R below 2.0.
- Operator approval is missing.
```

Record the failure reason in ignored handoff notes only. Do not store secrets in git.

## 7. Redaction Checklist

Before any screenshot/log/note leaves the machine:

- [ ] Account/login number removed.
- [ ] Broker server name removed.
- [ ] Ticket/order/deal IDs removed or confined to ignored local evidence.
- [ ] Balance/equity removed.
- [ ] Password/token/API secret absent.
- [ ] Local filesystem paths reviewed.
- [ ] Public text contains no lot/equity/ticket/server or transaction instruction claim.

## 8. Sign-Off Template

Copy this block into the ignored audit note after evidence collection:

```text
GATE-M5 HUMAN AUDIT
Date UTC:
Operator:
Demo account confirmed: YES / NO
Instrument:
Direction:
Volume class (minimum / other):
Entry price:
SL price:
TP price:
RR:
Broker retcode:
Server-side SL/TP verified: YES / NO
Ticket mapping stored locally: YES / NO
Secrets redacted: YES / NO
Killswitch reviewed: YES / NO
Decision: APPROVE / REJECT
Notes:
```

Do not fill this template with real ticket/account/server values in tracked documentation.

## 9. After Sign-Off

If and only if the operator approves:

1. Record the decision in `docs/aeterna/agent-state.md` through a separate docs task.
2. Keep `GATE-VIRTUAL-JOURNAL` unchanged unless its own evidence passes.
3. Do not start forward test until both gates are actually `PASSED`.
4. Do not claim public performance or publish transaction instructions.

---

## 10. Non-Authorization

This runbook does not authorize:

```text
live trading
forward testing
public signal publication
order placement without operator supervision
commit/push/PR/merge
```

It prepares evidence only.
