"""Tests for the Tuva Project sources: git_repo + docs_site connectors and
source-agnostic dbt artifact processing.

All tests run offline: the git repo is a local repository created in a temp
folder, and the docs site is a fake HTTP session.
"""

import json
import subprocess
from pathlib import Path

import pytest
from langchain_core.documents import Document

from src.rag_ing.connectors.docs_site_connector import DocsSiteConnector
from src.rag_ing.connectors.git_repo_connector import GitRepoConnector
from src.rag_ing.modules.corpus_embedding import CorpusEmbeddingModule
from src.rag_ing.utils.dbt_artifacts import DBTArtifactParser
from src.rag_ing.utils.ingestion_tracker_sqlite import IngestionTrackerSQLite


# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #
def tiny_manifest() -> dict:
    """A minimal dbt manifest: 2 packages with models, 1 utility package with only a macro."""
    return {
        "metadata": {"project_name": "integration_tests"},
        "nodes": {
            "model.cms_hcc.cms_hcc__patient_risk_scores": {
                "resource_type": "model",
                "name": "cms_hcc__patient_risk_scores",
                "package_name": "cms_hcc",
                "schema": "cms_hcc",
                "database": "tuva",
                "description": "Risk scores for each enrollee in the payment year.",
                "columns": {
                    "person_id": {"name": "person_id", "description": "Unique patient id."},
                    "payment_risk_score": {"name": "payment_risk_score", "description": ""},
                },
                "raw_code": "select * from {{ ref('cms_hcc__patient_risk_scores_monthly') }}",
                "config": {"materialized": "table"},
                "tags": ["cms_hcc"],
                "original_file_path": "models/cms_hcc/final/cms_hcc__patient_risk_scores.sql",
                "depends_on": {"nodes": []},
            },
            "test.the_tuva_project.not_null_person_id": {
                "resource_type": "test",
                "name": "not_null_person_id",
                "package_name": "the_tuva_project",
                "raw_code": "{{ test_not_null(**_dbt_generic_test_kwargs) }}",
                "depends_on": {"nodes": ["model.cms_hcc.cms_hcc__patient_risk_scores"]},
                "original_file_path": "models/core/core_models.yml",
            },
            "seed.the_tuva_project.terminology__admit_source": {
                "resource_type": "seed",
                "name": "terminology__admit_source",
                "package_name": "the_tuva_project",
                "description": "Admit source codes.",
                "original_file_path": "seeds/terminology/terminology__admit_source.csv",
            },
        },
        "macros": {
            "macro.the_tuva_project.cast_date": {
                "name": "cast_date", "package_name": "the_tuva_project",
                "macro_sql": "{% macro cast_date(col) %}cast({{ col }} as date){% endmacro %}",
            },
            "macro.dbt_utils.star": {
                "name": "star", "package_name": "dbt_utils",
                "macro_sql": "{% macro star() %}*{% endmacro %}",
            },
        },
        "sources": {},
        "parent_map": {},
        "child_map": {},
    }


def git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def local_repo(tmp_path: Path) -> Path:
    """A small git repo shaped like tuva-core (README, integration_tests, models)."""
    repo = tmp_path / "origin"
    (repo / "integration_tests" / "target").mkdir(parents=True)
    (repo / "models" / "core").mkdir(parents=True)
    (repo / "seeds" / "terminology").mkdir(parents=True)
    (repo / ".github").mkdir()
    (repo / "README.md").write_text("# Tuva core\nThe main dbt package.\n")
    (repo / ".github" / "notes.md").write_text("internal notes\n")
    (repo / "integration_tests" / "dbt_project.yml").write_text("name: integration_tests\nvars:\n  claims_enabled: true\n")
    (repo / "integration_tests" / "target" / "manifest.json").write_text(json.dumps(tiny_manifest()))
    (repo / "models" / "core" / "core.sql").write_text("select 1\n")
    (repo / "seeds" / "terminology" / "terminology__admit_source.csv").write_text("admit_source_code,admit_source_description\n")
    git("init", "-q", "-b", "main", cwd=repo)
    git("-c", "user.email=t@example.com", "-c", "user.name=t", "add", "-A", cwd=repo)
    # target/ is normally git-ignored; force-add the fake manifest for the test
    git("add", "-f", "integration_tests/target/manifest.json", cwd=repo)
    git("-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-q", "-m", "init", cwd=repo)
    return repo


def repo_config(origin: Path, tmp_path: Path, **overrides) -> dict:
    cfg = {
        "url": origin.as_uri(),
        "ref": "main",
        "local_path": str(tmp_path / "clone"),
        "name": "tuva-core",
        "include_paths": ["README.md", "integration_tests/dbt_project.yml"],
        "include_file_types": [".md", ".yml"],
        "dbt": {"project_dir": "integration_tests", "run_deps": False, "run_parse": False},
    }
    cfg.update(overrides)
    return cfg


def bare_module() -> CorpusEmbeddingModule:
    """A CorpusEmbeddingModule without __init__ (no embeddings or vector store needed)."""
    return object.__new__(CorpusEmbeddingModule)


# --------------------------------------------------------------------------- #
# Git repo connector
# --------------------------------------------------------------------------- #
def test_git_repo_clone_and_include_rules(local_repo, tmp_path):
    connector = GitRepoConnector(repo_config(local_repo, tmp_path))
    result = connector.load_documents()

    paths = sorted(d.metadata["file_path"] for d in result.documents)
    assert paths == ["README.md", "integration_tests/dbt_project.yml"]
    readme = next(d for d in result.documents if d.metadata["file_path"] == "README.md")
    assert readme.metadata["type"] == "git_repo"
    assert readme.metadata["source"] == "tuva-core/README.md"
    assert len(readme.metadata["commit"]) == 40


def test_git_repo_empty_include_means_everything_but_excludes(local_repo, tmp_path):
    cfg = repo_config(local_repo, tmp_path, include_paths=[], exclude_paths=["./.github"],
                      include_file_types=[".md", ".sql"])
    docs = GitRepoConnector(cfg).load_documents().documents
    paths = sorted(d.metadata["file_path"] for d in docs)
    # .github is excluded by prefix (and must not be confused with "github")
    assert paths == ["README.md", "models/core/core.sql"]


def test_git_repo_dbt_artifacts_and_resync(local_repo, tmp_path):
    cfg = repo_config(local_repo, tmp_path)
    cfg["dbt"]["seeds_dir"] = "seeds"
    connector = GitRepoConnector(cfg)
    result = connector.load_documents()
    artifact_paths = sorted(d.metadata["file_path"] for d in result.dbt_artifacts)
    assert artifact_paths == [
        "integration_tests/dbt_project.yml",
        "integration_tests/target/manifest.json",
        "seeds/terminology/terminology__admit_source.csv",
    ]
    # A second load updates the existing clone instead of failing
    assert GitRepoConnector(cfg).load_documents().commit == result.commit


def test_git_repo_without_dbt_has_no_artifacts(local_repo, tmp_path):
    cfg = repo_config(local_repo, tmp_path, dbt=None)
    assert GitRepoConnector(cfg).load_documents().dbt_artifacts == []


# --------------------------------------------------------------------------- #
# dbt artifact processing (any source)
# --------------------------------------------------------------------------- #
def test_parser_adds_columns_and_filters_utility_macros(tmp_path):
    (tmp_path / "manifest.json").write_text(json.dumps(tiny_manifest()))
    parser = DBTArtifactParser(str(tmp_path))

    all_docs = parser.extract_sql_documents()
    project_docs = parser.extract_sql_documents(project_macros_only=True)
    macro_names = lambda docs: sorted(d["metadata"]["dbt_name"] for d in docs if d["metadata"]["dbt_type"] == "macro")
    assert macro_names(all_docs) == ["cast_date", "star"]
    assert macro_names(project_docs) == ["cast_date"]

    model = next(d for d in project_docs if d["metadata"]["dbt_type"] == "model")
    assert "- person_id: Unique patient id." in model["summary"]
    assert "- payment_risk_score" in model["summary"]
    assert model["metadata"]["dbt_package"] == "cms_hcc"


def test_process_dbt_artifacts_reads_source_key_and_seeds_dir():
    """Local files store their path in 'source', not 'file_path' - both must work."""
    docs = [
        Document(page_content=json.dumps(tiny_manifest()), metadata={"source": "proj/target/manifest.json"}),
        Document(page_content="name: proj\n", metadata={"source": "proj/dbt_project.yml"}),
        Document(page_content="admit_source_code,admit_source_description\n",
                 metadata={"source": "proj/seeds/terminology/terminology__admit_source.csv"}),
    ]
    out = bare_module()._process_dbt_artifacts(
        docs, source_type="git_repo", seeds_dir="seeds", project_macros_only=True,
        source_prefix="tuva-core@v1.0.0", extra_metadata={"repository": "tuva-core"},
    )
    by_type = {}
    for d in out:
        by_type.setdefault(d.metadata["dbt_type"], []).append(d)
    assert set(by_type) == {"model", "test", "macro", "seed"}
    assert len(by_type["macro"]) == 1

    model = by_type["model"][0]
    assert model.metadata["source"] == "tuva-core@v1.0.0::model.cms_hcc.cms_hcc__patient_risk_scores"
    assert model.metadata["type"] == "git_repo"
    assert model.metadata["repository"] == "tuva-core"
    # Summary first, then the code
    assert model.page_content.startswith("DBT Model: cms_hcc__patient_risk_scores")
    assert "Code:\nselect * from" in model.page_content
    # Every generated document has a unique source id
    assert len({d.metadata["source"] for d in out}) == len(out)


def test_process_dbt_artifacts_legacy_azure_defaults():
    docs = [
        Document(page_content=json.dumps(tiny_manifest()), metadata={"file_path": "/dbt_anthem/target/manifest.json"}),
        Document(page_content="name: x\n", metadata={"file_path": "/dbt_anthem/dbt_project.yml"}),
        Document(page_content="a,b\n", metadata={"file_path": "/dbt_anthem/seeds/x.csv"}),  # not under /data/
    ]
    out = bare_module()._process_dbt_artifacts(docs)
    assert {d.metadata["source_type"] for d in out} == {"azure_devops"}
    assert {d.metadata["source"] for d in out} == {"dbt_manifest"}
    assert not any(d.metadata["dbt_type"] == "seed" for d in out)


def test_process_dbt_artifacts_without_manifest_returns_nothing():
    docs = [Document(page_content="name: x\n", metadata={"file_path": "dbt_project.yml"})]
    assert bare_module()._process_dbt_artifacts(docs) == []


# --------------------------------------------------------------------------- #
# Incremental tracking
# --------------------------------------------------------------------------- #
def test_incremental_tracking_skips_unchanged_and_flags_updates(tmp_path):
    module = bare_module()
    module._ingestion_tracker = IngestionTrackerSQLite(db_path=str(tmp_path / "tracker.db"))

    def make(text):
        return [Document(page_content=text, metadata={"source": "https://x/doc", "type": "docs_site"})]

    first = module._apply_incremental_tracking(make("v1 text"), "docs_site")
    assert len(first) == 1 and not first[0].metadata.get("needs_vector_cleanup")
    module._ingestion_tracker.record_processed_document(
        source_type="docs_site", document_id="https://x/doc", source_location="x", source_branch="",
        content="chunk text differs from source", content_hash=first[0].metadata["source_content_hash"],
        chunk_count=2,
    )

    assert module._apply_incremental_tracking(make("v1 text"), "docs_site") == []
    changed = module._apply_incremental_tracking(make("v2 text"), "docs_site")
    assert len(changed) == 1 and changed[0].metadata["needs_vector_cleanup"] is True


# --------------------------------------------------------------------------- #
# Docs site connector
# --------------------------------------------------------------------------- #
SITEMAP_INDEX = """<?xml version="1.0" encoding="UTF-8"?>
<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <sitemap><loc>https://docs.example.org/sitemap-pages.xml</loc></sitemap>
</sitemapindex>"""

SITEMAP_PAGES = """<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>https://docs.example.org/input-layer</loc><lastmod>2026-11-01</lastmod></url>
  <url><loc>https://docs.example.org/data-marts/cms-hccs/</loc></url>
  <url><loc>https://docs.example.org/archive/old-page</loc></url>
  <url><loc>https://docs.example.org/thin</loc></url>
</urlset>"""

PAGE = """<html><head><title>Input Layer | The Tuva Project</title></head><body>
<nav class="navbar">Docs Knowledge Community</nav>
<div class="theme-doc-breadcrumbs">Home / Tuva Core</div>
<article>
  <header><h1>Input Layer</h1></header>
  <p>The input layer is the set of tables a connector populates.</p>
  <h2>Tables</h2>
  <table><tr><th>Table</th><th>Grain</th></tr><tr><td>medical_claim</td><td>claim line</td></tr></table>
  <ul><li>eligibility</li><li>pharmacy_claim</li></ul>
  <pre><code>select * from input_layer.medical_claim</code></pre>
  <p>""" + ("More detail about mapping source data. " * 8) + """</p>
</article>
<nav class="pagination-nav">Previous Next</nav>
<footer>Copyright The Tuva Project</footer>
<script>var x = 1;</script>
</body></html>"""


class FakeResponse:
    def __init__(self, text, status_code=200):
        self.text, self.status_code = text, status_code


class FakeSession:
    def __init__(self, routes):
        self.routes, self.headers, self.requested = routes, {}, []

    def get(self, url, timeout=None):
        self.requested.append(url)
        return FakeResponse(self.routes[url]) if url in self.routes else FakeResponse("", 404)


def docs_connector(**overrides):
    cfg = {
        "sitemap_url": "https://docs.example.org/sitemap.xml",
        "exclude_prefixes": ["/archive/"],
        "request_delay_seconds": 0.5,
    }
    cfg.update(overrides)
    routes = {
        "https://docs.example.org/sitemap.xml": SITEMAP_INDEX,
        "https://docs.example.org/sitemap-pages.xml": SITEMAP_PAGES,
        "https://docs.example.org/input-layer": PAGE,
        "https://docs.example.org/thin": "<html><body><article><p>Too short</p></article></body></html>",
    }
    sleeps = []
    connector = DocsSiteConnector(cfg, session=FakeSession(routes), sleep=sleeps.append)
    return connector, sleeps


def test_docs_sitemap_index_and_prefix_filters():
    connector, _ = docs_connector()
    urls = [u for u, _ in connector.discover_urls()]
    assert urls == [
        "https://docs.example.org/data-marts/cms-hccs",
        "https://docs.example.org/input-layer",
        "https://docs.example.org/thin",
    ]
    connector, _ = docs_connector(include_prefixes=["/data-marts/"])
    assert [u for u, _ in connector.discover_urls()] == ["https://docs.example.org/data-marts/cms-hccs"]


def test_docs_extract_keeps_article_only():
    connector, _ = docs_connector()
    title, text = connector.extract(PAGE)
    assert title == "Input Layer"
    assert text.startswith("# Input Layer")
    assert "## Tables" in text
    assert "Table | Grain" in text and "medical_claim | claim line" in text
    assert "- eligibility" in text
    assert "select * from input_layer.medical_claim" in text
    for noise in ("Docs Knowledge Community", "Previous Next", "Copyright", "var x", "Home / Tuva Core"):
        assert noise not in text


def test_docs_load_documents_skips_missing_and_thin_pages_politely():
    connector, sleeps = docs_connector()
    docs = connector.load_documents()
    assert [d.metadata["url"] for d in docs] == ["https://docs.example.org/input-layer"]
    meta = docs[0].metadata
    assert meta["type"] == "docs_site"
    assert meta["section"] == "input-layer"
    assert meta["last_modified_date"] == "2026-11-01"
    assert sleeps == [0.5, 0.5]  # a pause between each of the 3 page requests


# --------------------------------------------------------------------------- #
# Retrieval evaluation helpers
# --------------------------------------------------------------------------- #
def test_eval_metrics_and_question_file():
    import importlib.util
    import yaml

    spec = importlib.util.spec_from_file_location("evaluate_retrieval", Path("scripts/evaluate_retrieval.py"))
    ev = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ev)

    retrieved = [
        {"dbt_name": "core__patient"},
        {"path": "/data-marts/cms-hccs/"},
        {"dbt_name": "cms_hcc__patient_risk_scores"},
    ]
    expected = [{"dbt_name": "cms_hcc__patient_risk_scores"}, {"path": "/data-marts/cms-hccs"}]
    assert ev.first_hit_rank(retrieved, expected, k=5) == 2
    assert ev.first_hit_rank(retrieved, expected, k=1) is None
    assert ev.first_hit_rank([{"file_path": "integration_tests/dbt_project.yml"}],
                             [{"file_path": "integration_tests/dbt_project.yml"}], 5) == 1
    assert ev.score([1, 2, None, 4]) == {"hit_rate": 0.75, "mrr": (1 + 0.5 + 0.25) / 4}

    questions = yaml.safe_load(Path("eval/tuva_questions.yaml").read_text())["questions"]
    assert len({q["id"] for q in questions}) == len(questions) >= 10
    for q in questions:
        for rule in q["expected"]:
            ev.matches({}, rule)  # every rule uses a known key
