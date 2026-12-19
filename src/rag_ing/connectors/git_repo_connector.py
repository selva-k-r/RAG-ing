"""Git repository connector.

Clones (or updates) a public Git repository, optionally builds dbt artifacts
with `dbt parse`, and turns the selected files into LangChain Documents.

How it fits the pipeline
------------------------
1. ``sync()`` makes sure ``local_path`` holds the repo at ``ref`` (branch or tag).
2. ``build_dbt_manifest()`` runs ``dbt deps`` + ``dbt parse`` in the dbt project
   folder so that ``target/manifest.json`` exists. ``dbt parse`` only reads the
   project files; it never connects to a warehouse.
3. ``load_documents()`` returns two lists:
   - ``documents``: files to embed (README, YAML, SQL ... per include rules)
   - ``dbt_artifacts``: manifest.json, dbt_project.yml and seed CSVs. These are
     handed to the dbt artifact parser, which turns the manifest into one
     document per model / test / macro. The raw artifacts are NOT embedded.
"""

from __future__ import annotations

import logging
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

from langchain_core.documents import Document

from ..config.settings import GitRepoSourceConfig

logger = logging.getLogger(__name__)

SOURCE_TYPE = "git_repo"


@dataclass
class GitRepoLoadResult:
    documents: List[Document] = field(default_factory=list)
    dbt_artifacts: List[Document] = field(default_factory=list)
    commit: Optional[str] = None


class GitRepoError(RuntimeError):
    """Raised when the repository cannot be cloned or updated."""


class GitRepoConnector:
    """Load files (and dbt artifacts) from a Git repository."""

    def __init__(self, config: GitRepoSourceConfig | Dict[str, Any]):
        if isinstance(config, dict):
            config = GitRepoSourceConfig.model_validate(config)
        self.config = config
        self.repo_dir = Path(config.local_path).expanduser().resolve()
        self.name = config.name or self._name_from_url(config.url)

    # ------------------------------------------------------------------ #
    # Git
    # ------------------------------------------------------------------ #
    @staticmethod
    def _name_from_url(url: str) -> str:
        path = urlparse(url).path.rstrip("/")
        name = path.split("/")[-1] if path else url
        return name[:-4] if name.endswith(".git") else name

    @staticmethod
    def _run(cmd: List[str], cwd: Optional[Path] = None, timeout: int = 600) -> str:
        logger.debug("Running: %s (cwd=%s)", " ".join(cmd), cwd)
        result = subprocess.run(
            cmd, cwd=str(cwd) if cwd else None, capture_output=True, text=True, timeout=timeout
        )
        if result.returncode != 0:
            raise GitRepoError(
                f"Command failed ({result.returncode}): {' '.join(cmd)}\n{result.stderr.strip()[-2000:]}"
            )
        return result.stdout.strip()

    def sync(self) -> str:
        """Clone the repo, or fetch and check out ``ref`` if already cloned.

        Returns the checked-out commit SHA.
        """
        ref = self.config.ref
        if (self.repo_dir / ".git").exists():
            logger.info(f" Updating {self.name} at {self.repo_dir} (ref: {ref})")
            self._run(["git", "fetch", "--depth", "1", "origin", ref], cwd=self.repo_dir)
            self._run(["git", "checkout", "--force", "FETCH_HEAD"], cwd=self.repo_dir)
        else:
            if self.repo_dir.exists() and any(self.repo_dir.iterdir()):
                raise GitRepoError(
                    f"{self.repo_dir} exists and is not a git checkout; choose another local_path"
                )
            logger.info(f" Cloning {self.config.url} (ref: {ref}) into {self.repo_dir}")
            self.repo_dir.parent.mkdir(parents=True, exist_ok=True)
            self._run(
                ["git", "clone", "--depth", "1", "--branch", ref, self.config.url, str(self.repo_dir)]
            )
        commit = self._run(["git", "rev-parse", "HEAD"], cwd=self.repo_dir)
        logger.info(f" {self.name} at commit {commit[:10]}")
        return commit

    # ------------------------------------------------------------------ #
    # dbt
    # ------------------------------------------------------------------ #
    def dbt_project_dir(self) -> Optional[Path]:
        if not self.config.dbt or not self.config.dbt.enabled:
            return None
        return (self.repo_dir / self.config.dbt.project_dir).resolve()

    def build_dbt_manifest(self) -> Optional[Path]:
        """Run ``dbt deps`` and ``dbt parse`` so target/manifest.json exists.

        Returns the manifest path, or None if it could not be produced. If dbt
        fails but an older manifest exists, that one is reused with a warning.
        """
        dbt_cfg = self.config.dbt
        project_dir = self.dbt_project_dir()
        if dbt_cfg is None or project_dir is None:
            return None

        manifest = project_dir / "target" / "manifest.json"
        if not dbt_cfg.run_parse:
            return manifest if manifest.exists() else None

        if shutil.which(dbt_cfg.dbt_executable) is None:
            logger.warning(
                f" dbt executable '{dbt_cfg.dbt_executable}' not found. "
                "Install it with: pip install -e .[tuva]"
            )
            return manifest if manifest.exists() else None

        base = [dbt_cfg.dbt_executable]
        flags: List[str] = []
        if dbt_cfg.profiles_dir:
            flags += ["--profiles-dir", str((self.repo_dir / dbt_cfg.profiles_dir).resolve())]

        try:
            if dbt_cfg.run_deps:
                logger.info(" Running dbt deps (downloads dbt packages)...")
                self._run(base + ["deps"] + flags, cwd=project_dir, timeout=dbt_cfg.timeout_seconds)
            logger.info(" Running dbt parse (builds target/manifest.json, no warehouse needed)...")
            self._run(base + ["parse"] + flags, cwd=project_dir, timeout=dbt_cfg.timeout_seconds)
        except (GitRepoError, subprocess.TimeoutExpired) as e:
            logger.warning(f" dbt failed: {e}")
            if manifest.exists():
                logger.warning(" Reusing the existing target/manifest.json")
                return manifest
            return None

        return manifest if manifest.exists() else None

    # ------------------------------------------------------------------ #
    # Files -> Documents
    # ------------------------------------------------------------------ #
    @staticmethod
    def _norm(path: str) -> str:
        path = path.strip()
        while path.startswith("./"):
            path = path[2:]
        return path.strip("/")

    def _is_included(self, rel_path: str) -> bool:
        rel = rel_path.strip("/")
        for ex in self.config.exclude_paths:
            ex_n = self._norm(ex)
            if ex_n and (rel == ex_n or rel.startswith(ex_n + "/")):
                return False
        if not self.config.include_paths:
            return True
        for inc in self.config.include_paths:
            inc_n = self._norm(inc)
            if not inc_n or rel == inc_n or rel.startswith(inc_n + "/"):
                return True
        return False

    def _web_url(self) -> str:
        url = self.config.url.rstrip("/")
        return url[:-4] if url.endswith(".git") else url

    def _base_metadata(self, rel_path: str, commit: Optional[str]) -> Dict[str, Any]:
        path = Path(rel_path)
        return {
            "source": f"{self.name}/{rel_path}",
            "type": SOURCE_TYPE,
            "source_type": SOURCE_TYPE,
            "repository": self.name,
            "repository_url": self.config.url,
            "branch": self.config.ref,
            "commit": commit or "",
            "file_path": rel_path,
            "filename": path.name,
            "file_type": path.suffix.lower(),
            "title": rel_path,
            "is_code": path.suffix.lower() in {".sql", ".py", ".yml", ".yaml"},
            "url": f"{self._web_url()}/blob/{self.config.ref}/{rel_path}",
        }

    def _read_text(self, file_path: Path) -> Optional[str]:
        if file_path.stat().st_size > self.config.max_file_size_kb * 1024:
            logger.debug(f"Skipping large file: {file_path}")
            return None
        try:
            return file_path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            logger.debug(f"Skipping non-UTF-8 file: {file_path}")
            return None

    def collect_files(self, commit: Optional[str] = None) -> List[Document]:
        """Return Documents for files matching include/exclude rules."""
        types = {t.lower() for t in self.config.include_file_types}
        docs: List[Document] = []
        for file_path in sorted(self.repo_dir.rglob("*")):
            if not file_path.is_file():
                continue
            rel = file_path.relative_to(self.repo_dir).as_posix()
            if rel.startswith(".git/") or "/dbt_packages/" in f"/{rel}" or "/target/" in f"/{rel}":
                continue
            if file_path.suffix.lower() not in types or not self._is_included(rel):
                continue
            content = self._read_text(file_path)
            if not content or not content.strip():
                continue
            docs.append(Document(page_content=content, metadata=self._base_metadata(rel, commit)))
        return docs

    def collect_dbt_artifacts(self, manifest: Optional[Path], commit: Optional[str] = None) -> List[Document]:
        """Wrap manifest.json, dbt_project.yml and seed CSVs as artifact Documents."""
        project_dir = self.dbt_project_dir()
        if project_dir is None or manifest is None or not manifest.exists():
            return []

        artifacts: List[Document] = []

        def add(path: Path) -> None:
            rel = path.relative_to(self.repo_dir).as_posix()
            meta = self._base_metadata(rel, commit)
            meta["dbt_artifact"] = True
            artifacts.append(Document(page_content=path.read_text(encoding="utf-8"), metadata=meta))

        add(manifest)
        project_file = project_dir / "dbt_project.yml"
        if project_file.exists():
            add(project_file)

        seeds_dir = self.config.dbt.seeds_dir if self.config.dbt else None
        if seeds_dir:
            for csv_path in sorted((self.repo_dir / seeds_dir).rglob("*.csv")):
                add(csv_path)
        return artifacts

    def load_documents(self) -> GitRepoLoadResult:
        """Sync the repo, build dbt artifacts if configured, and collect documents."""
        commit = self.sync()
        manifest = self.build_dbt_manifest()
        if self.config.dbt and self.config.dbt.enabled and manifest is None:
            logger.warning(
                " No dbt manifest available - models/tests/macros will not be extracted. "
                "Check that dbt is installed and that `dbt parse` succeeds in "
                f"{self.dbt_project_dir()}"
            )
        result = GitRepoLoadResult(
            documents=self.collect_files(commit),
            dbt_artifacts=self.collect_dbt_artifacts(manifest, commit),
            commit=commit,
        )
        logger.info(
            f" {self.name}: {len(result.documents)} files, "
            f"{len(result.dbt_artifacts)} dbt artifact files"
        )
        return result
