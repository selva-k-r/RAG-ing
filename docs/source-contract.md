# Source contract

What each OrgMind agent reads, and the rules for adding a source. Sample organization: The Tuva Project.

| Domain | Source | Type in `config.yaml` | Status | Notes |
| --- | --- | --- | --- | --- |
| Code | tuva-health/tuva-core at `v1.0.0` | `git_repo` | Working | Apache 2.0. Parsed with `dbt parse` on DuckDB. |
| Code docs | thetuvaproject.com | `docs_site` | Working | Fetched at ingest time. Page text is not committed to this repo. |
| Business docs | Tuva data-mart and knowledge pages; public program documents in `data/` | `docs_site`, `local_file` | Planned | Section-level citations. |
| Delivery | tuva-core public GitHub issues and pull requests | planned | Planned | Real activity, no sprints. |
| Delivery | Synthetic Jira-style dataset: issues, sprints, status history, comments | planned | Planned | Generated, so sprint and velocity data can be published. |

## Rules for adding a source

1. Public or synthetic data only. No employer or client data, in code, config, docs, tests or examples.
2. Record the licence. If a site states no licence, read it at ingest time and do not commit copies of its content.
3. Every document carries `source`, `source_location` and a stable ID, so answers can cite it.
4. Every source gets questions in its agent's evaluation set before its numbers are quoted anywhere.
