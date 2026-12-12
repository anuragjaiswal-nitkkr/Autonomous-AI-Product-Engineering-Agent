---
id: DOC-DIALER@v1
doc_key: DOC-DIALER
doc_type: product_doc
title: Dialer - how outbound calls are placed
version: 1
effective_date:
status: active
source: product documentation
---
The dialer places outbound collection calls for agents. Before every call it checks the COMP-001
calling window in the borrower's local time (Asia/Kolkata). Allowed calls are logged as call_placed;
blocked calls are logged as call_blocked with a reason code. Unanswered or busy calls are retried
after 120 minutes. Settings live in config.json under dialer.
