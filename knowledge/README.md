# Knowledge base

Seed documents for the agent's Hybrid RAG. One file = one document = one retrieval chunk.
Each file starts with a metadata header between `---` lines:

| Field | Meaning |
|---|---|
| `id` | Unique per version, e.g. `COMP-001@v2` |
| `doc_key` | Stable name used in citations, e.g. `COMP-001` |
| `doc_type` | policy, past_bug, ticket, prd, product_doc, feedback |
| `version` | Integer version number |
| `effective_date` | `YYYY-MM-DD` the version takes effect (empty = always) |
| `superseded_by` | `id` of the next version (empty = latest) |
| `conflicts_with` | `doc_key` this document is known to contradict |
| `status` | active / open / resolved / shipped / proposed |
| `source` | Where the content comes from |

Loaded into the `knowledge_docs` table by `backend.core.rag.documents.seed_knowledge`.
