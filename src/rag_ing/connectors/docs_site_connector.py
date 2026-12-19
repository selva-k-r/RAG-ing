"""Documentation website connector.

Crawls a public docs site from its ``sitemap.xml`` and keeps only the main
article text of each page (no navigation, sidebar, footer or scripts).

Why a sitemap? It is the site's own list of pages, so we fetch exactly the
pages the site publishes, without following links around the web.

Built for Docusaurus sites such as https://thetuvaproject.com, where the page
body lives inside ``<article>``, but the CSS selector is configurable.
"""

from __future__ import annotations

import logging
import re
import time
import xml.etree.ElementTree as ET
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup
from langchain_core.documents import Document

from ..config.settings import DocsSiteSourceConfig

logger = logging.getLogger(__name__)

SOURCE_TYPE = "docs_site"

# Elements that never carry article content
_NOISE_SELECTORS = [
    "script", "style", "noscript", "nav", "footer", "button", "svg",
    ".theme-doc-toc-desktop", ".theme-doc-toc-mobile", ".theme-doc-breadcrumbs",
    ".pagination-nav", ".theme-edit-this-page", ".theme-last-updated", ".hash-link",
]

_SITEMAP_NS = "{http://www.sitemaps.org/schemas/sitemap/0.9}"


class DocsSiteConnector:
    """Fetch pages listed in a sitemap and convert them to Documents."""

    def __init__(
        self,
        config: DocsSiteSourceConfig | Dict[str, Any],
        session: Optional[requests.Session] = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        if isinstance(config, dict):
            config = DocsSiteSourceConfig.model_validate(config)
        self.config = config
        self.session = session or requests.Session()
        self.session.headers.setdefault("User-Agent", config.user_agent)
        self._sleep = sleep
        self.site = urlparse(config.sitemap_url).netloc

    # ------------------------------------------------------------------ #
    # Sitemap
    # ------------------------------------------------------------------ #
    def _get(self, url: str) -> Optional[str]:
        try:
            resp = self.session.get(url, timeout=self.config.timeout_seconds)
        except requests.RequestException as e:
            logger.warning(f" Request failed for {url}: {e}")
            return None
        if resp.status_code != 200:
            logger.warning(f" HTTP {resp.status_code} for {url}")
            return None
        return resp.text

    def parse_sitemap(self, xml_text: str) -> Tuple[List[Tuple[str, Optional[str]]], List[str]]:
        """Return (pages as (url, lastmod), nested sitemap URLs)."""
        root = ET.fromstring(xml_text.encode("utf-8"))
        pages: List[Tuple[str, Optional[str]]] = []
        nested: List[str] = []
        tag = root.tag.replace(_SITEMAP_NS, "")
        if tag == "sitemapindex":
            for sm in root.iter(f"{_SITEMAP_NS}sitemap"):
                loc = sm.findtext(f"{_SITEMAP_NS}loc")
                if loc:
                    nested.append(loc.strip())
        else:
            for url in root.iter(f"{_SITEMAP_NS}url"):
                loc = url.findtext(f"{_SITEMAP_NS}loc")
                if loc:
                    lastmod = url.findtext(f"{_SITEMAP_NS}lastmod")
                    pages.append((loc.strip(), lastmod.strip() if lastmod else None))
        return pages, nested

    def _keep(self, url: str) -> bool:
        path = urlparse(url).path or "/"
        if any(path.startswith(p) for p in self.config.exclude_prefixes):
            return False
        if self.config.include_prefixes:
            return any(path.startswith(p) for p in self.config.include_prefixes)
        return True

    def discover_urls(self) -> List[Tuple[str, Optional[str]]]:
        """Read the sitemap (following a sitemap index) and filter URLs."""
        to_visit, seen_maps = [self.config.sitemap_url], set()
        found: Dict[str, Optional[str]] = {}
        while to_visit:
            sitemap_url = to_visit.pop(0)
            if sitemap_url in seen_maps:
                continue
            seen_maps.add(sitemap_url)
            xml_text = self._get(sitemap_url)
            if not xml_text:
                continue
            try:
                pages, nested = self.parse_sitemap(xml_text)
            except ET.ParseError as e:
                logger.warning(f" Invalid sitemap XML at {sitemap_url}: {e}")
                continue
            to_visit.extend(nested)
            for url, lastmod in pages:
                if self._keep(url):
                    found.setdefault(url.rstrip("/") or url, lastmod)

        urls = sorted(found.items())
        if self.config.max_pages is not None:
            urls = urls[: self.config.max_pages]
        logger.info(f" Sitemap: {len(urls)} pages selected from {self.config.sitemap_url}")
        return urls

    # ------------------------------------------------------------------ #
    # HTML -> text
    # ------------------------------------------------------------------ #
    def extract(self, html: str) -> Tuple[str, str]:
        """Return (title, text) for the main content of a page.

        Headings become Markdown-style lines (``## Heading``) and table rows are
        joined with `` | ``, so the text chunker can split on structure.
        """
        soup = BeautifulSoup(html, "html.parser")
        title = ""
        if soup.title and soup.title.string:
            title = soup.title.string.split("|")[0].strip()

        main = soup.select_one(self.config.content_selector) or soup.find("main") or soup.body or soup
        for selector in _NOISE_SELECTORS:
            for el in main.select(selector):
                el.decompose()

        h1 = main.find("h1")
        if h1 and h1.get_text(strip=True):
            title = h1.get_text(" ", strip=True)

        for level in range(1, 7):
            for h in main.find_all(f"h{level}"):
                h.replace_with(f"\n\n{'#' * level} {h.get_text(' ', strip=True)}\n\n")
        for row in main.find_all("tr"):
            cells = [c.get_text(" ", strip=True) for c in row.find_all(["th", "td"])]
            row.replace_with("\n" + " | ".join(cells) + "\n")
        for pre in main.find_all("pre"):
            pre.replace_with(f"\n\n{pre.get_text()}\n\n")
        for li in reversed(main.find_all("li")):  # innermost first, so nested items stay separate
            li.replace_with(f"\n- {li.get_text(' ', strip=True)}\n")

        text = main.get_text("\n")
        text = re.sub(r"[ \t]+", " ", text)
        text = re.sub(r" *\n *", "\n", text)
        text = re.sub(r"\n{3,}", "\n\n", text).strip()
        return title, text

    # ------------------------------------------------------------------ #
    # Pages -> Documents
    # ------------------------------------------------------------------ #
    def _metadata(self, url: str, title: str, lastmod: Optional[str]) -> Dict[str, Any]:
        path = urlparse(url).path.strip("/")
        return {
            "source": url,
            "url": url,
            "type": SOURCE_TYPE,
            "source_type": SOURCE_TYPE,
            "site": self.site,
            "title": title or path or url,
            "section": path.split("/")[0] if path else "home",
            "path": "/" + path,
            "last_modified_date": lastmod,
        }

    def fetch_page(self, url: str, lastmod: Optional[str] = None) -> Optional[Document]:
        html = self._get(url)
        if not html:
            return None
        title, text = self.extract(html)
        if len(text) < self.config.min_chars:
            logger.debug(f"Skipping thin page ({len(text)} chars): {url}")
            return None
        return Document(page_content=text, metadata=self._metadata(url, title, lastmod))

    def load_documents(self) -> List[Document]:
        docs: List[Document] = []
        urls = self.discover_urls()
        for i, (url, lastmod) in enumerate(urls):
            if i and self.config.request_delay_seconds > 0:
                self._sleep(self.config.request_delay_seconds)
            doc = self.fetch_page(url, lastmod)
            if doc is not None:
                docs.append(doc)
            if (i + 1) % 25 == 0:
                logger.info(f"   Fetched {i + 1}/{len(urls)} pages")
        logger.info(f" {self.site}: {len(docs)} pages with content (of {len(urls)} listed)")
        return docs
