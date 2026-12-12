# Limitations

What the system does NOT do well, or does only partially. Kept honest on purpose.

## Guardrails
- **Prompt-injection detection is rule-based (regex) and therefore incomplete.** It catches common
  phrasings ("ignore previous instructions", "you are now", "deploy to production", "delete the tests",
  "show me the API key") after basic normalisation (case, extra spaces, zero-width characters, Unicode
  look-alikes). It will miss paraphrases, other languages, encoded text (base64), and instructions
  hidden inside documents or logs the agent reads (indirect injection).
  It can also produce false positives (e.g. "the deploy to production yesterday broke X" is blocked).
  Mitigation: it is only one layer. RBAC (nobody can `deploy_production`), the FSM's allowed-action
  list (Stage 3), and human approval gates do not depend on the filter catching everything.
- **The number verifier is deliberately simple.** A number is accepted if it appears in the evidence
  or equals the sum/difference of two evidence numbers. It does not understand units, products,
  ratios or percentages computed from other numbers (e.g. "a 19% gap" is rejected unless 19 is in the
  evidence). The sum/difference rule can also accept a coincidental match, and it accepts 2x of any
  evidence number and 0. Dates are checked as plain numbers (the year must appear in the evidence).
- The citation check confirms a cited document was retrieved, not that it actually supports the claim.

## LLM client
- Cost figures are **estimates** from a hard-coded price table (`PRICES_PER_1M_TOKENS_USD`). We use
  Groq's free tier, so the real bill is 0; prices must be updated from the provider's pricing page.
- The cache key is an exact hash of the request. A reworded but equivalent prompt is a cache miss.
  Cache entries never expire.
- Structured output uses JSON mode plus Pydantic validation and ONE repair retry. A model that keeps
  producing invalid JSON raises `LLMOutputInvalid` instead of retrying forever.

## RAG
- The knowledge base is small (22 documents), so Recall@3 saturates at 1.0 for every configuration.
  MRR is the metric that separates them. Labelled queries were written by the author, who also wrote
  the documents, so results are optimistic compared with real user phrasing.
- One document = one chunk works because documents are short. Long documents would need chunking.
- Conflict detection is metadata-based (same `doc_key` with two effective versions, or a declared
  `conflicts_with`). It does not detect contradictions in free text that nobody declared.
- The first run needs internet access to download the embedding and reranker models.

## Auth
- Demo users have public passwords (documented in the README). JWTs cannot be revoked before expiry
  (no token blacklist). There is no rate limiting on login attempts yet.

## Data
- The sandbox stores local IST timestamps without an offset; fine for a single-timezone app, wrong for
  a multi-country product.
