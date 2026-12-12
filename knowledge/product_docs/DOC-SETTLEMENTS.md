---
id: DOC-SETTLEMENTS@v1
doc_key: DOC-SETTLEMENTS
doc_type: product_doc
title: Settlements - how a settlement amount is calculated
version: 1
effective_date:
status: active
source: product documentation
---
A one-time settlement lets a borrower close a loan by paying less than the outstanding amount.
Calculation: take the larger of the agent's discount and the campaign discount, apply it to the
outstanding amount, then apply the FIN-012 minimum floor of 60% of principal, and never exceed the
outstanding amount. Campaign codes are configured in config.json under pricing.campaigns.
