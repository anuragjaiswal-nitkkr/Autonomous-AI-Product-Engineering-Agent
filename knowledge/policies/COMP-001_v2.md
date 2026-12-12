---
id: COMP-001@v2
doc_key: COMP-001
doc_type: policy
title: COMP-001 Calling hours for recovery calls (v2, borrower-requested callbacks)
version: 2
effective_date: 2027-01-01
superseded_by:
status: active
source: sandbox_app/docs/policies/COMP-001_calling_hours.md
---
Internal summary, not legal text. Based on RBI's new recovery directions effective 1 Jan 2027.
The 08:00 to 19:00 calling window still applies to all recovery calls by default.
Exception: a call outside the window is allowed only when the borrower has specifically requested
or authorised it: a callback request must be on file before the call, and the call must be close
(within 30 minutes) to the borrower's preferred callback time. The exception is enabled by the
dialer config flag allow_borrower_requested_callbacks, which needs Compliance sign-off.
Calls the borrower did not request remain blocked after 7 PM.
