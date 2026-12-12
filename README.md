# OrgMind

**Ask your organization.** OrgMind is a chat assistant over an organization's knowledge: its code, the documentation about that code, its business documents and its delivery work. Answers come with the sources they were built from.

> OrgMind was called RAG-ing. The Python package is still `rag_ing`; it will be renamed in a later milestone.

## Why

In most data teams the answer to "where does this number come from?" is spread across a dbt repo, a docs site, a policy PDF and a ticket thread, and people end up asking the one senior engineer who knows. OrgMind puts those sources behind one chat window and shows its working.

## What works today

The current code is a document-grounded RAG pipeline over one sample organization, [The Tuva Project](https://thetuvaproject.com), an open-source healthcare data model built in dbt.

- **Code source (`git_repo`)**: clones [tuva-health/tuva-core](https://github.com/tuva-health/tuva-core) at `v1.0.0`, runs `dbt deps` and `dbt parse` on DuckDB (no warehouse needed) and turns `manifest.json` into one document per model, test and macro, with descriptions and lineage.
- **Docs source (`docs_site`)**: reads the site's `sitemap.xml` and keeps the article text of each page; `/archive/` is skipped. Pages are fetched at ingest time and are not stored in this repo.
- **Retrieval**: multi-query expansion, hybrid semantic + keyword search, result aggregation, cross-encoder reranking, optional two-tier storage (summaries + chunks).
- **Generation**: Azure OpenAI, with prompts that restrict answers to the retrieved context; source documents are returned with each answer.
- **UI**: FastAPI app with search and chat pages.
- **Evaluation**: `eval/tuva_questions.yaml` (12 questions with expected sources) and `scripts/evaluate_retrieval.py` (hit rate@k and MRR).

No evaluation results are published yet. The first baseline run closes milestone 1.

## Where it is going

OrgMind is moving from one retrieval pipeline to a supervisor that routes each question to a domain agent. See [ADR-001](docs/adr/ADR-001-supervisor-and-domain-agents.md).

| Agent | Answers questions about | Status |
| --- | --- | --- |
| Code | dbt models, tests, macros, lineage | Retrieval exists; agent wrapper planned |
| Docs | the documentation site | Retrieval exists; agent wrapper planned |
| Business | definitions, rules and program documents | Planned |
| Delivery | status, blockers, scope change, velocity forecast | Planned; numbers come from tested SQL, not from vector search |

The sources each agent reads are listed in the [source contract](docs/source-contract.md).

## Quick start

Needs Python 3.8+, Git and an Azure OpenAI deployment.

```bash
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\Activate.ps1
pip install -e ".[tuva]"         # adds dbt-core and dbt-duckdb for `dbt parse`

cp .env.example .env             # then set AZURE_OPENAI_API_KEY, AZURE_OPENAI_ENDPOINT, AZURE_OPENAI_API_VERSION

python main.py --ingest          # needs access to github.com, hub.getdbt.com and thetuvaproject.com
python main.py --ui              # then open http://localhost:8000
python scripts/evaluate_retrieval.py
```

Other commands: `python main.py --query "..."`, `--status`, `--health-check`, `--debug`.

Re-running `--ingest` only re-embeds documents whose text changed; a hash per document is kept in a SQLite tracker.

## Configuration

`config.yaml` holds sources, retrieval settings, models and prompts. Sources other than the two Tuva ones (local files, Confluence, Azure DevOps) are present but disabled.

## Project layout

```
main.py                 CLI entry point
config.yaml             sources, retrieval, models, prompts
src/rag_ing/
  connectors/           git_repo, docs_site, azure_devops, confluence
  modules/              ingestion, retrieval, LLM orchestration, UI, evaluation logging
  retrieval/            query expansion, multi-query, hybrid context, aggregation
  utils/                dbt artifact parsing and lineage, ingestion tracker, chunking
ui/                     FastAPI app, templates, static assets
prompts/                prompt templates
eval/                   evaluation question sets
scripts/                evaluation runner
docs/adr/               architecture decision records
tests/                  unit tests
```

## Known limits

- Tested against one sample organization only (Tuva).
- Azure OpenAI is the only provider wired for embeddings and generation in the default config.
- No authentication or per-document access control yet.
- No licence file has been chosen yet.
