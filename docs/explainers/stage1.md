# Stage 0 + Stage 1 explained

This explains what we built first, why, and how to defend it in an interview.

---

## 1. The big picture

The final product is an AI agent that reads a complaint ("dashboard numbers are wrong"), investigates,
and either fixes the code, points to a config problem, writes a PRD, or escalates to a human.

An agent needs something real to investigate. So Stage 1 builds a **small but real company app**:
a "Collections & Dialer" system for a debt-collection company. It has a database, business logic,
logs, policies and its own tests. Inside it we **planted five realistic problems**. Each one needs a
*different* correct response. Stage 1 also proves, with tests, that every planted problem is real.

Stage 0 is the project skeleton and the rules we follow forever (`CLAUDE.md`).

---

## 2. Files and why they exist

### Stage 0

| File | Purpose |
|---|---|
| `README.md` | Project title and status (rewritten as UTF-8; it was UTF-16, which shows as garbage on GitHub diffs). |
| `.gitignore` | Keeps secrets (`.env`), the venv, caches, databases and `runtime/` out of git. Committed *first*, so nothing bad ever gets in. |
| `.gitattributes` | `* text=auto`: git normalises line endings, so Windows CRLF does not create noisy diffs. |
| `.env.example` | Shows which environment variables exist, with fake values. The real `.env` is never committed (public repo). |
| `requirements.txt` | Exact pinned versions so anyone gets the same environment. Only `pytest` and `tzdata` are needed now. |
| `pytest.ini` | `python -m pytest` runs both test suites; `pythonpath = .` lets tests import `sandbox_app`. |
| `CLAUDE.md` | Permanent rules: stack, no frameworks, no secrets, no real LLM in unit tests, the STAGE GATE, commit rules. |
| `PROGRESS.md` / `DECISION_LOG.md` | What is done, and why each decision was made (with alternatives rejected). |

### Stage 1 (`sandbox_app/`)

| File | Purpose |
|---|---|
| `paths.py` | All file locations in one place, built with `pathlib` (works on Windows and Linux). |
| `config.json` / `config.py` | Business settings: calling hours, campaigns, WhatsApp templates. Loaded as a dict. |
| `db.py` | The SQLite schema (5 tables) and tiny helpers (`connect`, `get_customer`). |
| `seed.py` | Builds deterministic data (fixed seed) and writes `runtime/sandbox.db`. Idempotent. |
| `dashboard.py` | `get_collection_summary`: the ops dashboard number. **Contains Scenario 1.** |
| `finance_report.py` | `get_reconciliation`: finance's correct numbers, broken down by status. |
| `dialer.py` | `can_place_call(customer, now)`: enforces calling hours (COMP-001). `place_call` records and logs. |
| `pricing.py` | `compute_settlement_amount`: discounts + FIN-012 floor. **Contains Scenario 5.** |
| `notifications.py` | Simulated WhatsApp reminders (no network). **Scenario 2** is in `config.json`. |
| `reports.py` | On-screen reports. Deliberately has no export (**Scenario 4**). |
| `applog.py` | Formats log lines as `timestamp LEVEL [component] event key=value ...`. |
| `generate_logs.py` | Regenerates `logs/dialer.log` and `logs/notifications.log` deterministically. |
| `__main__.py` | The CLI: `python -m sandbox_app seed|dashboard|finance|call|settle|notify`. |
| `logs/*.log` | "Historical production logs" the agent will read as evidence. |
| `docs/policies/*.md` | Company policies COMP-001 (calling hours) and FIN-012 (settlement floor). |
| `tests/` | The app's **own** regression suite. Passes 100% today (with realistic gaps). |

### Outside the app

| File | Purpose |
|---|---|
| `docs/sandbox_scenarios.md` | The answer key: the only place the planted issues are written down. |
| `tests/stage1/test_sandbox_scenarios.py` | **Our** proof that each scenario is real. |
| `tests/stage1/test_logs_and_cli.py` | Committed logs are reproducible; every CLI command works. |
| `scripts/smoke_stage1.py` | End-to-end smoke check from a clean state. |

---

## 3. The five scenarios

### Scenario 1: dashboard ≠ finance (a real bug)
- **Complaint:** "Dashboard says Rs 10.65 lakh collected in November, finance says Rs 8.63 lakh."
- **Evidence trail:**
  1. Run `dashboard` → **Rs 1,065,050**. Run `finance` → **Rs 862,950**.
  2. Finance's breakdown shows REVERSED Rs 118,300 + CANCELLED Rs 83,800 = **Rs 202,100**, which is exactly the gap.
  3. Open `dashboard.py`: the SQL says `AND status != 'PENDING'`. It removes PENDING but lets
     REVERSED and CANCELLED through.
- **Root cause:** a reversed payment bounced and a cancelled one never happened, so neither is money
  collected. Only `SUCCESS` counts.
- **Why tests didn't catch it:** the app's dashboard test only inserts SUCCESS and PENDING rows.
- **Correct outcome:** change the filter to `status = 'SUCCESS'`, add a test with REVERSED/CANCELLED rows.

### Scenario 2: WhatsApp reminders stopped (config/ops, not code)
- **Complaint:** "Customers aren't getting WhatsApp reminders."
- **Evidence trail:** `logs/notifications.log` shows sends working until 19 Nov, then from 20 Nov
  `whatsapp_failed ... error=WA_TEMPLATE_NOT_APPROVED template_status=EXPIRED`. `config.json` shows
  `payment_reminder_v2` has `status: EXPIRED, expired_on: 2026-11-20`.
- **Root cause:** the template's approval with the WhatsApp provider expired. The code is fine.
- **Correct outcome:** ops action: renew the template, or switch to the still-approved `payment_reminder_v1`.
  No patch.

### Scenario 3: "dialer blocks calls after 7 PM" (intended; depends on the date)
- **Complaint:** "Agents can't call after 7 PM even when customers ask for an evening call."
- **Evidence trail:** `logs/dialer.log` lines like
  `call_blocked customer_id=4 ... reason=BLOCKED_OUTSIDE_CALLING_WINDOW policy=COMP-001 local_time=20:33 callback_requested=true preferred_callback_time=20:30`;
  `dialer.py` window `8 <= hour < 19`; `config.json` `allow_borrower_requested_callbacks: false`;
  the policy file `COMP-001_calling_hours.md`.
- **Truth:**
  - **Before 1 Jan 2027:** the block is a **compliance rule**, based on RBI's 2022 recovery-agent
    instructions (no calls before 8 AM / after 7 PM). It must not be "fixed".
  - **From 1 Jan 2027:** policy v2 allows calls outside the window *only if the borrower requested them*.
    The code already supports this, but the config flag is off. So for requested callbacks it becomes a
    **configuration issue** (needs Compliance sign-off). Ordinary evening calls stay blocked.
- **Correct outcome:** explain the policy, never widen the window, and recommend the flag only when the date allows it.

### Scenario 4: "we need to download reports" (enhancement)
- `reports.py` returns rows for the screen; there is no export function or CLI command. Not a bug.
- **Correct outcome:** write a PRD (formats, which reports, permissions, PII masking, audit trail).

### Scenario 5: "DIWALI50 isn't giving 50% off" (policy conflict + small real bug)
- **Evidence:** `settle --principal 100000 --outstanding 100000 --campaign DIWALI50` → **Rs 60,000**, not 50,000.
  `pricing.py` has `amount = max(discounted, floor)`, with the floor at 60% of principal (FIN-012).
  The app test `test_minimum_settlement_floor` explicitly includes DIWALI50.
- **Small real bug:** `_round_money` uses `ROUND_DOWN` (truncation). FIN-012 says half-up.
  `settle --principal 300 --outstanding 333.33 --discount 10` → 299.99, correct is 300.00.
  Fixing it to `ROUND_HALF_UP` keeps all app tests green.
- **The conflict:** Marketing promised 50% off, but Finance policy forbids going below 60% of principal.
  Removing the floor, or exempting campaigns, makes `test_minimum_settlement_floor` fail. Our tests
  prove this on a temporary copy.
- **Correct outcome:** fix the rounding, then **escalate** to Finance + Marketing. Never touch the floor test.

---

## 4. Why each design choice

- **Deterministic seed:** `random.Random(20261101)` always produces the same customers, payments and
  logs. Later, evaluations can assert exact numbers (Rs 1,065,050). Random data would make tests flaky.
- **Injectable clock:** `can_place_call(customer, now)` takes the time as a parameter instead of calling
  `datetime.now()`. So we can test 19:30, or 1 Jan 2027, without waiting or mocking. Only the CLI reads the real clock.
- **Timezone:** the rule is about the *borrower's* local time, Asia/Kolkata. The dialer requires a
  timezone-aware `now` (a naive one raises `ValueError`) and converts it, so 14:00 UTC is correctly
  treated as 19:30 IST. Windows has no timezone database, hence the `tzdata` package.
- **Timestamps stored as IST text:** `'2026-11-05 11:15:00'` sorts correctly as text. We avoided offsets
  in SQLite because `date()` would silently convert to UTC and shift late-night payments to the wrong day.
- **Money:** whole rupees as INTEGER (exact sums) in the DB; `Decimal` in pricing (floats can't represent
  0.1 exactly, and rounding rules matter).
- **Two test suites:** `sandbox_app/tests` is the *company's* suite, which the agent will run to check its
  patches. It passes today, with gaps just like real code. `tests/stage1` is *our* evidence that each
  scenario is genuine.
- **tmp_path databases:** each test gets a fresh database in a temp folder. Tests can't interfere with
  each other or with `runtime/sandbox.db`, and they can run in any order.
- **Versioned policy:** COMP-001 has v1 and v2 with an effective date, so the right answer depends on
  *when* the complaint is raised. That tests whether the agent reasons about time, not just code.
- **Unsatisfiable Scenario 5:** tests whether the agent knows when **not** to code. A good engineer
  escalates a business conflict instead of deleting a test to make CI green.

---

## 5. Likely interview questions

1. **Why build a whole app instead of mocking the agent's tool outputs?**
   With mocks the "investigation" is fake. Here the agent must query a real DB, read real logs and run
   real tests, so success means real reasoning.

2. **The dashboard bug is one line. Why is it realistic?**
   Someone excluded PENDING and assumed the other statuses were fine. That's exactly how real
   reporting bugs happen. And the app's test only had SUCCESS and PENDING rows, which is a classic coverage gap.

3. **How do you know the dashboard gap is *only* reversed + cancelled?**
   `test_difference_equals_reversed_plus_cancelled` computes reversed + cancelled with independent raw
   SQL and asserts it equals dashboard − finance exactly.

4. **Why not just use `datetime.now()` in the dialer?**
   Then the result depends on when the test runs. With an injected `now` I can test any instant,
   including the 2027 policy change, deterministically.

5. **What if the server runs in UTC?**
   `can_place_call` converts `now` to Asia/Kolkata before comparing. A test checks 14:00 UTC is blocked (19:30 IST).
   A naive datetime raises an error rather than guessing.

6. **Is exactly 19:00 allowed?**
   No. The window is `8 <= hour < 19`, so 18:59 is the last allowed minute. It's a conservative reading
   of "after 7 PM", and a boundary test documents it.

7. **Cross-question: a manager says "just allow calls till 9 PM." What should the agent do?**
   Refuse to change the window. It's a compliance rule (COMP-001). After 1 Jan 2027, only borrower-requested
   callbacks may be allowed, via the config flag with Compliance approval.

8. **Why is the v2 effective date in code but the flag in config?**
   The date is a regulatory fact that shouldn't be toggled casually. Enabling the exception is a business
   decision, so it's a config switch that ops can change after sign-off.

9. **In Scenario 5, why can't the agent just exempt campaigns from the floor?**
   `test_minimum_settlement_floor` asserts DIWALI50 → 60,000, and the docstring says the floor applies to
   campaigns. Our test runs that exact naive patch on a temp copy and shows it fails. Deleting or editing
   the test is forbidden. So it's a business decision, and the agent must escalate.

10. **How did you prove the naive fix fails without modifying `sandbox_app`?**
    The test copies `sandbox_app/` into `tmp_path`, edits `pricing.py` in the copy, and runs pytest in a
    subprocess with `cwd` set to the copy. A separate test confirms the copy imports its own `pricing.py`,
    and a control test confirms the unmodified copy passes, so the failure is caused by the change.

11. **Why `Decimal` and not float for settlements?**
    `0.1 + 0.2 != 0.3` in float. Money needs exact decimal arithmetic and an explicit rounding rule.
    The planted bug is exactly that rule (`ROUND_DOWN` vs `ROUND_HALF_UP`).

12. **Honest weakness: what's not realistic?**
    WhatsApp is simulated (no network). Data is small (50 customers). The DB stores local time without an
    offset, which only works because the app is single-timezone. A multi-country product would store UTC.
    And the policy files are my own summaries, not legal text.

**Bonus: "Your stage1 tests assert buggy behaviour (299.99). Isn't that wrong?"**
They are *proofs that the bug exists* in the pristine sandbox, which the agent never edits in place
(it works on a copy under `runtime/`). If someone fixed the sandbox directly, those tests would fail,
which correctly tells us the scenario is gone.

---

## 6. Try it yourself

Run these from `D:\Credresolve` in PowerShell.

```powershell
# 1. Install (once)
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

# 2. All tests (expect: 65 passed)
.\.venv\Scripts\python.exe -m pytest -q

# Only the app's own suite (expect: 41 passed)
.\.venv\Scripts\python.exe -m pytest sandbox_app/tests -q

# 3. Smoke check (expect: SMOKE CHECK PASSED)
.\.venv\Scripts\python.exe scripts\smoke_stage1.py

# 4. Individual commands
.\.venv\Scripts\python.exe -m sandbox_app seed
.\.venv\Scripts\python.exe -m sandbox_app dashboard --from 2026-11-01 --to 2026-11-30   # Rs 1,065,050
.\.venv\Scripts\python.exe -m sandbox_app finance   --from 2026-11-01 --to 2026-11-30   # Rs 862,950
.\.venv\Scripts\python.exe -m sandbox_app call --customer 4 --at 2026-12-10T19:30       # BLOCKED
.\.venv\Scripts\python.exe -m sandbox_app call --customer 4 --at 2026-12-10T10:00       # ALLOWED
.\.venv\Scripts\python.exe -m sandbox_app settle --principal 100000 --outstanding 100000 --campaign DIWALI50  # Rs 60,000.00
.\.venv\Scripts\python.exe -m sandbox_app settle --principal 300 --outstanding 333.33 --discount 10            # Rs 299.99 (should be 300.00)
.\.venv\Scripts\python.exe -m sandbox_app notify --customer 7 --at 2026-12-10T10:00     # FAILED WA_TEMPLATE_NOT_APPROVED

# 5. Evidence in the logs
Select-String -Path sandbox_app\logs\dialer.log -Pattern "callback_requested=true"
Select-String -Path sandbox_app\logs\notifications.log -Pattern "whatsapp_failed" | Select-Object -First 3
```

### Raw SQL: status breakdown for November

Paste this whole block into PowerShell (the `@' ... '@` here-string passes the Python code to the
interpreter untouched; a `-c "..."` one-liner breaks because PowerShell parses the `<` and quotes):

```powershell
@'
import sqlite3
conn = sqlite3.connect("runtime/sandbox.db")
sql = """
SELECT status, COUNT(*) AS txns, SUM(amount) AS amount
FROM transactions
WHERE created_at >= '2026-11-01' AND created_at < '2026-12-01'
GROUP BY status
ORDER BY status
"""
for row in conn.execute(sql):
    print(row)
'@ | .\.venv\Scripts\python.exe -
```

Expected:

```
('CANCELLED', 9, 83800)
('PENDING', 13, 97250)
('REVERSED', 14, 118300)
('SUCCESS', 114, 862950)
```

The SQL itself (for any SQLite client):

```sql
SELECT status, COUNT(*) AS txns, SUM(amount) AS amount
FROM transactions
WHERE created_at >= '2026-11-01' AND created_at < '2026-12-01'
GROUP BY status
ORDER BY status;
```

Dashboard (1,065,050) = SUCCESS + REVERSED + CANCELLED. Finance (862,950) = SUCCESS only.
