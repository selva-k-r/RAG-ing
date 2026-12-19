# ADR-001: A supervisor routes questions to domain agents; numbers come from SQL

- **Status:** Proposed
- **Date:** 2026-12-12

## Context

OrgMind started as one RAG pipeline: every question goes through the same retrieval over one vector index. That works for "what does this model do?" over code and docs. It does not fit the rest of what OrgMind is meant to answer:

- Questions about **delivery** ("what is blocked?", "how many points did Team A finish?", "will we make the sprint?") are counts, durations and forecasts over structured records. Vector search returns similar text; it cannot add up story points.
- **Business documents** (definitions, policies, program rules) need different chunking and citation than SQL models.
- One prompt that has to handle every kind of source grows until no one can test it.

## Decision

1. A **supervisor** reads each question and sends it to one or more **domain agents**, then merges their answers and keeps every citation.
2. Each agent owns its sources and tools:

   | Agent | Sources | Tools |
   | --- | --- | --- |
   | Code | dbt manifest, git repo | retrieval over code documents, lineage lookup |
   | Docs | documentation site | retrieval over pages |
   | Business | business and program documents | retrieval with section-level citation |
   | Delivery | issues, sprints, status history, comments | fixed, tested SQL metric functions over dbt models; retrieval over comments for the "why" |

3. **Numbers come from SQL, never from generated text.** The Delivery agent calls metric functions backed by dbt models with dbt tests. The model chooses which function to call; it does not write free SQL in v1.
4. Each agent has its **own evaluation set**, and the README reports only numbers those runs produce.

## Consequences

- Positive: each agent can be tested and improved on its own; numeric answers are reproducible; adding a domain means adding an agent, not rewriting one prompt.
- Negative: a routing step adds latency and one more place to be wrong. Routing accuracy needs its own test questions.
- Follow-ups: ADR-002 on the velocity forecast method; an ADR on per-document access control before any real organization's data is loaded.

## Options considered

- **One pipeline, bigger prompt.** Rejected: cannot answer numeric questions reliably, and hard to test.
- **Text-to-SQL for delivery questions.** Deferred: free SQL generation is harder to make correct than a small set of tested functions. Revisit once the metric set is stable.
