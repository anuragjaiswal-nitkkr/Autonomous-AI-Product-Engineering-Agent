---
id: COMP-001@v1
doc_key: COMP-001
doc_type: policy
title: COMP-001 Calling hours for recovery calls (v1)
version: 1
effective_date: 2022-10-01
superseded_by: COMP-001@v2
status: active
source: sandbox_app/docs/policies/COMP-001_calling_hours.md
---
Internal summary, not legal text. Based on RBI's 2022 instructions on recovery agents.
Recovery and collection calls to borrowers may be placed only between 08:00 and 19:00 local time
(Asia/Kolkata). No calls before 8 AM or after 7 PM. There are no exceptions, even if the borrower
asks to be called back in the evening; agents must offer a slot inside the window instead.
The dialer blocks out-of-window calls with reason BLOCKED_OUTSIDE_CALLING_WINDOW policy=COMP-001.
A blocked evening call is intended behaviour and must not be "fixed" by widening the window.
