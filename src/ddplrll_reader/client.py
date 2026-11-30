"""High-level client: query → download referenced files → save JSON-LD."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
from pathlib import Path

import httpx

from ddplrll_reader.config import Settings
from ddplrll_reader.downloader import (
    download_bundle,
    download_files_and_rewrite,
    load_manifest,
    rewrite_bundle_urls,
    save_manifest,
)
from ddplrll_reader.models import CroissantResponse
from ddplrll_reader.token_refresh import (
    BearerAuth,
    TokenExpiredError,
    TokenProvider,
    log_token_expiry,
)

logger = logging.getLogger(__name__)

MAX_IDS_PER_QUERY = 100


class DdplrllDatasetClient:
    """Convenience wrapper around the collections API (text, audio, and video).

    Parameters
    ----------
    settings : Settings | None
        Configuration object.  When *None* a new ``Settings()`` is created
        which reads from env-vars / ``.env``.
    """

    def __init__(self, settings: Settings | None = None, *, interactive: bool | None = None) -> None:
        self.settings = settings or Settings()
        # Reads the token afresh for every request and, in a terminal, asks for a new one
        # when it expires (see token_refresh); interactive=False fails instead.
        self.auth = BearerAuth(TokenProvider(self.settings, interactive=interactive))

    def _log_token_expiry(self) -> None:
        if token := self.settings.auth_token:
            log_token_expiry(token)

    # ── public helpers ────────────────────────────────────────────────

    def query(self, **filters) -> dict:
        """Query the API synchronously and return the raw JSON dict.

        Accepts the same filters as :meth:`aquery`.
        """
        return asyncio.run(self.aquery(**filters))

    async def aquery(
        self,
        *,
        media_type: str | None = None,
        collection_id: str | None = None,
        provider: str | None = None,
        language: str | None = None,
        keyword: str | None = None,
        theme: str | None = None,
        author: str | None = None,
        year: int | None = None,
        limit: int | None = None,
        ids: list[str] | str | None = None,
        seed: str | None = None,
        offset: int | None = None,
    ) -> dict:
        """Query ``/api/collections/query`` asynchronously and return the raw JSON dict.

        All filters are optional and combinable; unset filters fall back to ``Settings``.

        media_type
            ``Text``, ``Audio``, or ``Video``.
        collection_id
            Restrict to a single collection.
        provider
            Provider name (partial, case-insensitive), e.g. ``National Statistics Office``.
        language
            Collection language name or code (partial), e.g. ``nya``.
        keyword, theme
            File or collection keyword / theme (partial).
        author
            Text file author (partial).
        year
            Text publication year, or a year inside the collection's coverage.
        limit
            Max file entries returned (1-100).
        ids
            File ids (``@id`` values, max 100) to return exactly; a list or comma-separated string.
        seed
            Makes the sample reproducible: the same seed and filters always give the same order.
        offset
            Files to skip in the seeded order (requires *seed*); step it by *limit* to page
            through all matches without overlap.
        """
        s = self.settings
        filters: dict[str, str | int | None] = {
            "MediaType": media_type or s.media_type,
            "CollectionId": collection_id or s.collection_id,
            "Provider": provider or s.provider,
            "Language": language or s.language,
            "Keyword": keyword or s.keyword,
            "Theme": theme or s.theme,
            "Author": author or s.author,
            "Year": year or s.year,
            "Limit": limit or (None if ids else s.limit),
            "Ids": ",".join(ids) if isinstance(ids, (list, tuple)) else ids,
            "Seed": seed,
        }
        params: dict[str, str | int] = {k: v for k, v in filters.items() if v}
        if offset is not None:
            params["Offset"] = offset

        url = f"{s.api_base_url.rstrip('/')}/api/collections/query"

        logger.info("GET %s  params=%s", url, params)

        async with httpx.AsyncClient(
            timeout=s.request_timeout,
            verify=s.verify_ssl,
            auth=self.auth,
        ) as client:
            resp = await client.get(url, params=params)
            resp.raise_for_status()
            return resp.json()

    # ── full pipeline ────────────────────────────────────────────────

    def run(self, **kwargs) -> Path:
        """Run the full pipeline synchronously and return the JSON-LD path.

        Accepts the same arguments as :meth:`arun`.
        """
        return asyncio.run(self.arun(**kwargs))

    async def arun(
        self,
        *,
        output_dir: str | None = None,
        download: bool | None = None,
        **filters,
    ) -> Path:
        """Run the full pipeline:

        1. Query the API (``filters`` are passed to :meth:`aquery`, including
           ``ids``, ``seed`` and ``offset``).
        2. (Optionally) download all files referenced in ``sc:contentUrl``,
           including audio/video transcriptions. Files recorded in
           ``<output_dir>/downloaded.json`` by an earlier run are not downloaded again.
        3. Rewrite ``sc:contentUrl`` to point to the local files.
        4. Save the resulting JSON-LD document to *output_dir*.

        Returns the ``Path`` to the saved JSON-LD file.
        """
        self._log_token_expiry()
        data = await self.aquery(**filters)
        return await self._download_and_save(data, output_dir, download)

    async def _download_and_save(self, data: dict, output_dir: str | None, download: bool | None) -> Path:
        out = Path(output_dir or self.settings.output_dir).resolve()
        out.mkdir(parents=True, exist_ok=True)
        files_dir = out / "files"

        should_download = download if download is not None else self.settings.download_files
        has_graph = bool(data.get("@graph") or data.get("graph"))

        if not has_graph:
            logger.warning(data.get("message") or "The API returned no datasets.")
        elif should_download:
            manifest = load_manifest(out)
            try:
                data = await download_files_and_rewrite(
                    data,
                    files_dir=files_dir,
                    auth=self.auth,
                    api_base_url=self.settings.api_base_url,
                    manifest=manifest,
                    max_concurrent=self.settings.max_concurrent_downloads,
                    timeout=self.settings.download_timeout,
                    file_timeout=self.settings.file_download_timeout,
                    verify_ssl=self.settings.verify_ssl,
                )
            finally:
                logger.info("Download record (%d files) → %s", len(manifest), save_manifest(out, manifest))

        jsonld_path = out / "dataset.jsonld"
        jsonld_path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        logger.info("Saved JSON-LD → %s", jsonld_path)

        return jsonld_path

    # ── specific files ───────────────────────────────────────────────

    def download_files(self, ids: list[str], **kwargs) -> Path:
        """Download specific files by id synchronously.

        Accepts the same arguments as :meth:`adownload_files`.
        """
        return asyncio.run(self.adownload_files(ids, **kwargs))

    async def adownload_files(
        self,
        ids: list[str],
        *,
        output_dir: str | None = None,
        download: bool | None = None,
    ) -> Path:
        """Fetch exactly the files with these ids (``@id`` values from an earlier JSON-LD or
        from ``/api/catalog/collections/{id}/files``), with their transcriptions.

        Ids are requested in batches of 100 and merged into one ``dataset.jsonld``. Files
        already recorded in ``<output_dir>/downloaded.json`` are not downloaded again.
        """
        wanted = list(dict.fromkeys(i.strip() for i in ids if i and i.strip()))
        if not wanted:
            raise ValueError("No file ids given.")

        self._log_token_expiry()
        responses = [
            await self.aquery(ids=wanted[i : i + MAX_IDS_PER_QUERY])
            for i in range(0, len(wanted), MAX_IDS_PER_QUERY)
        ]
        data = merge_responses(responses)

        found = {
            fo.get("@id")
            for dataset in data.get("@graph", [])
            for fo in dataset.get("distribution", [])
        }
        if missing := [i for i in wanted if i not in found]:
            logger.warning(
                "%d id(s) matched no file (unknown, or a transcription id): %s",
                len(missing), ", ".join(missing[:10]) + (" …" if len(missing) > 10 else ""),
            )
        return await self._download_and_save(data, output_dir, download)

    # ── whole collections ────────────────────────────────────────────

    def list_collections(self, **filters) -> list[dict]:
        """List matching collections synchronously.

        Accepts the same filters as :meth:`alist_collections`.
        """
        return asyncio.run(self.alist_collections(**filters))

    async def alist_collections(
        self,
        *,
        media_type: str | None = None,
        provider: str | None = None,
        language: str | None = None,
        theme: str | None = None,
        year: int | None = None,
    ) -> list[dict]:
        """Return every collection matching the filters, walking all catalog pages.

        Uses ``/api/catalog/collections``, which is paged in a stable order, so unlike
        :meth:`aquery` the result is complete rather than a random sample.
        """
        s = self.settings
        filters: dict[str, str | int | None] = {
            "MediaType": media_type or s.media_type,
            "Provider": provider or s.provider,
            "Language": language or s.language,
            "Theme": theme or s.theme,
            "Year": year or s.year,
        }
        params: dict[str, str | int] = {k: v for k, v in filters.items() if v}
        url = f"{s.api_base_url.rstrip('/')}/api/catalog/collections"

        collections: list[dict] = []
        async with httpx.AsyncClient(timeout=s.request_timeout, verify=s.verify_ssl, auth=self.auth) as client:
            page = 1
            while True:
                logger.info("GET %s  params=%s page=%d", url, params, page)
                resp = await client.get(url, params={**params, "Page": page, "PageSize": 50})
                resp.raise_for_status()
                body = resp.json()
                collections.extend(body.get("results", []))
                if page >= body.get("totalPages", 0):
                    return collections
                page += 1

    def download_collections(self, **kwargs) -> list[Path]:
        """Download whole collections synchronously.

        Accepts the same arguments as :meth:`adownload_collections`.
        """
        return asyncio.run(self.adownload_collections(**kwargs))

    async def adownload_collections(
        self,
        *,
        output_dir: str | None = None,
        keep_zip: bool = False,
        **filters,
    ) -> list[Path]:
        """Download **every** file of every matching audio/video collection.

        Each collection's bundle (``/api/collections/{id}/bundle``) holds all its media
        files, each followed by its transcription, plus a ``metadata.jsonld`` Croissant
        document. It is extracted to ``<output_dir>/<collection id>/``.

        ``filters`` are passed to :meth:`alist_collections`. Text collections cannot be
        bundled by the API and are skipped with a warning. Collections whose folder
        already exists are skipped, so an interrupted run can simply be restarted.

        Returns the extracted collection folders. Raises ``RuntimeError`` after trying
        every collection if any of them failed.
        """
        s = self.settings
        out = Path(output_dir or s.output_dir).resolve()
        self._log_token_expiry()
        collections = await self.alist_collections(**filters)
        if not collections:
            logger.warning("No collections matched %s.", filters)
            return []

        folders: list[Path] = []
        failed: list[str] = []
        for c in collections:
            cid, name = c["id"], c.get("name", "")
            if c.get("mediaType") == "Text":
                logger.warning(
                    "Skipping text collection %s (%s): the API cannot bundle text.", cid, name
                )
                continue

            dest = out / cid
            if dest.exists():
                logger.info("Skipping %s: already downloaded to %s", cid, dest)
                # Also fixes folders downloaded before URLs were rewritten.
                await asyncio.to_thread(rewrite_bundle_urls, dest)
                folders.append(dest)
                continue

            logger.info("Collection %s – %s (%s files)", cid, name, c.get("items", "?"))
            try:
                folders.append(
                    await download_bundle(
                        f"{s.api_base_url.rstrip('/')}/api/collections/{cid}/bundle",
                        dest_dir=dest,
                        auth=self.auth,
                        timeout=s.download_timeout,
                        verify_ssl=s.verify_ssl,
                        keep_zip=keep_zip,
                    )
                )
            except TokenExpiredError:
                raise  # every remaining collection would fail the same way
            except Exception as exc:  # keep going; report every failure at the end
                logger.error("Failed to download collection %s: %s", cid, exc)
                failed.append(cid)

        if failed:
            raise RuntimeError(f"Failed to download collection(s): {', '.join(failed)}")
        return folders

    # ── validated query ───────────────────────────────────────────────

    def query_validated(self, **filters) -> CroissantResponse:
        """Like :meth:`query` but returns a validated Pydantic model."""
        raw = self.query(**filters)
        return CroissantResponse.model_validate(raw)


def merge_responses(responses: list[dict]) -> dict:
    """Combine several ``/api/collections/query`` responses into one document.

    Datasets (collections) that appear in several responses are merged into one node.
    Responses without a graph (no-match messages) are ignored.
    """
    graphs = [r for r in responses if r.get("@graph") or r.get("graph")]
    if not graphs:
        return {"message": "None of the requested files were found."}

    merged = copy.deepcopy(graphs[0])
    merged.pop("graph", None)
    datasets: dict[str, dict] = {}
    for response in graphs:
        for dataset in response.get("@graph") or response.get("graph") or []:
            key = dataset.get("@id") or dataset.get("sc:name") or str(len(datasets))
            if key in datasets:
                datasets[key].setdefault("distribution", []).extend(
                    copy.deepcopy(dataset.get("distribution", []))
                )
            else:
                datasets[key] = copy.deepcopy(dataset)
    merged["@graph"] = list(datasets.values())

    returned = sum(len(d.get("distribution", [])) for d in merged["@graph"])
    merged["samplingInfo"] = {
        "totalMatched": returned,
        "limit": returned,
        "returned": returned,
        "randomSample": False,
    }
    return merged


def preview_jsonld(jsonld_path: "str | Path") -> None:
    """Print a summary of a saved Croissant JSON-LD file.

    Shows sampling info (totalMatched, returned, randomSample), the name,
    provider, media type and file count of each dataset in ``@graph``, and key
    metadata fields of the first file entry.
    """

    def _get(node: dict, *keys: str) -> object:
        for k in keys:
            v = node.get(k)
            if v is not None:
                return v
        return None

    def _org_name(node: dict, *keys: str) -> object:
        org = _get(node, *keys)
        return _get(org, "sc:name", "scName") if isinstance(org, dict) else org

    with open(jsonld_path, encoding="utf-8") as fh:
        data = json.load(fh)

    datasets = data.get("@graph") or data.get("graph") or []
    if not datasets:
        print(f"\n{data.get('message') or 'No datasets returned.'}")
        return

    sampling = data.get("samplingInfo", {})
    print(
        f"\nMatched: {sampling.get('totalMatched')}  "
        f"Returned: {sampling.get('returned')}  "
        f"Random sample: {sampling.get('randomSample')}"
        + (f"  Seed: {sampling['seed']}  Offset: {sampling.get('offset')}" if sampling.get("seed") else "")
    )

    for dataset in datasets:
        print(f"\nDataset : {_get(dataset, 'sc:name', 'scName')}")
        print(f"Provider: {_org_name(dataset, 'sc:provider', 'scProvider')}")
        print(f"Media   : {_get(dataset, 'ddpv:mediaType', 'ddpvMediaType')}")
        print(f"Files   : {len(dataset.get('distribution', []))}")

    files = datasets[0].get("distribution", [])
    if not files:
        return

    f0 = files[0]
    print("\nFirst file:")
    for label, *keys in [
        ("Name    ", "sc:name", "scName"),
        ("URL     ", "sc:contentUrl", "scContentUrl"),
        ("Author  ", "sc:author", "scAuthor"),
        ("Keywords", "sc:keywords", "scKeywords"),
        ("Format  ", "sc:encodingFormat", "scEncodingFormat"),
        ("Duration", "ebucore:duration", "ebucoreDuration"),
    ]:
        val = _get(f0, *keys)
        if val is not None:
            print(f"  {label}: {val}")

    transcription = _get(f0, "ddpv:transcription", "ddpvTranscription")
    if isinstance(transcription, dict):
        print(f"  Transcr.: {_get(transcription, 'sc:contentUrl', 'scContentUrl')}")
