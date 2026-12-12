# COMP-001 — Calling Hours for Recovery Calls

> **Internal summary, not legal text.** This page is the compliance team's plain-language
> summary for engineers and collection agents. It is not a copy of any regulation.
> The official RBI text is the authority; check it before relying on this page.

| Field | Value |
|---|---|
| Policy owner | Compliance |
| Applies to | All outbound collection/recovery calls (in-house agents and outsourced recovery agents) |
| Enforced in | `sandbox_app/dialer.py` (`can_place_call`), configured in `sandbox_app/config.json` → `dialer` |
| Reason code when blocked | `BLOCKED_OUTSIDE_CALLING_WINDOW policy=COMP-001` |

## Version 1 (in force until 31 Dec 2026)

**Basis:** RBI's 2022 instructions on recovery agents, which say borrowers must not be
called for recovery before 8:00 AM or after 7:00 PM.

**Our rule:**

1. Recovery calls may be placed only between **08:00 and 19:00 local time (Asia/Kolkata)**.
   Our dialer treats 19:00:00 itself as outside the window (conservative reading).
2. There are **no exceptions**, including when the borrower asks to be called later.
   Agents should offer a slot inside the window instead.
3. Every blocked attempt is logged with the reason code above.

## Version 2 (effective 1 Jan 2027)

**Basis:** RBI's new recovery directions, which keep the same 8 AM–7 PM window but
permit calls outside it when the borrower has **specifically requested or authorised** them.

**Our rule:**

1. The 08:00–19:00 window still applies to all recovery calls by default.
2. **Exception:** a call outside the window is allowed only if
   - the borrower has a callback request on file (`customers.callback_requested_at`), recorded *before* the call, and
   - the call is made close to the time the borrower asked for (`customers.preferred_callback_time`,
     within 30 minutes).
3. The exception is switched on by `dialer.allow_borrower_requested_callbacks = true` in config.
   The dialer ignores this flag for any call before 1 Jan 2027.
4. All other out-of-window calls remain blocked.

## What this means for support tickets

- Before 1 Jan 2027, a report that "the dialer blocks calls after 7 PM" describes **intended
  behaviour**. Do not change the calling window.
- From 1 Jan 2027, if a borrower *requested* an evening callback and it was blocked, check whether
  `allow_borrower_requested_callbacks` is enabled. Turning it on is a **configuration change that
  needs Compliance sign-off**, not a code change. Calls the borrower did not request must stay blocked.
