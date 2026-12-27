"""Fetch clean markdown from yapit.md documents, URLs, and local files, and set your colour scheme.

Auth: set YAPIT_TOKEN to an API token from your yapit.md account settings.
Shared documents can be fetched without auth. Creating documents
or accessing private docs requires a yapit.md account.

Self-hosted instances: point at your server with YAPIT_BASE_URL. If the
server runs with AUTH_ENABLED=false, no token is needed.

Examples:

    yapit fetch https://example.com/article
    yapit fetch paper.pdf --ai -o .
    yapit list
    yapit list --json | jq '.[].title'
    yapit set-scheme scheme.txt

    # Self-hosted
    YAPIT_BASE_URL=http://localhost yapit fetch paper.pdf
"""

from __future__ import annotations

import json as json_mod
import os
import re
import sys
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime
from importlib.metadata import version as pkg_version
from pathlib import Path
from typing import Annotated, Literal, NoReturn
from urllib.parse import urlparse

import httpx
import tyro
from tyro.extras import SubcommandApp

_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
_YAPIT_LISTEN_RE = re.compile(r"yapit\.md/listen/([0-9a-f-]{36})", re.IGNORECASE)
# ![alt](destination "title"), the title in any CommonMark form: "…", '…' or (…)
_IMAGE_RE = re.compile(r"""!\[([^\]]*)\]\(((?:\\.|[^()\\]|\([^()]*\))+?)(\s+(?:"[^"]*"|'[^']*'|\([^()]*\)))?\s*\)""")
_IMAGE_DOWNLOAD_WORKERS = 8
_BACKSLASH_ESCAPE_RE = re.compile(r"\\([!-/:-@\[-`{-~])")
_PAGE_RANGE_RE = re.compile(r"^(\d+)(?:-(\d+))?$")

app = SubcommandApp()


def _parse_pages(spec: str) -> list[int]:
    """Parse a human-friendly page spec like '1-5,8,12' into 0-indexed page indices."""
    indices: list[int] = []
    for part in spec.split(","):
        part = part.strip()
        m = _PAGE_RANGE_RE.match(part)
        if not m:
            _die(f"invalid page spec: {part!r} (expected e.g. '1-5,8,12')")
        start = int(m.group(1))
        end = int(m.group(2)) if m.group(2) else start
        if start < 1:
            _die("page numbers start at 1")
        if end < start:
            _die(f"invalid page range: {start}-{end}")
        indices.extend(range(start - 1, end))
    return sorted(set(indices))


def _err(msg: str) -> None:
    print(msg, file=sys.stderr)


def _die(msg: str) -> NoReturn:
    _err(f"error: {msg}")
    sys.exit(1)


def _raise_for_status(resp: httpx.Response) -> None:
    """Like resp.raise_for_status(), but prints the server's error detail."""
    if resp.is_success:
        return
    if resp.status_code == 401:
        if "authorization" in resp.request.headers:
            _die(
                "server rejected YAPIT_TOKEN (401 unauthorized): "
                "it may be revoked, or issued by a server other than YAPIT_BASE_URL"
            )
        _die("server requires sign-in (401 unauthorized): set YAPIT_TOKEN to an API token for your account on it")
    detail = None
    try:
        body = resp.json()
        detail = body.get("detail") if isinstance(body, dict) else None
        if isinstance(detail, dict):
            detail = detail.get("message") or detail.get("detail")
    except Exception:
        pass
    if detail:
        _die(detail)
    _die(f"{resp.request.url} answered {resp.status_code} {resp.reason_phrase}")


_MAX_RETRIES = 5
_RETRY_BASE_DELAY = 7.0


def _retry_request(method: Callable[..., httpx.Response], *args: object, **kwargs: object) -> httpx.Response:
    """Call an httpx method, retrying on 429 and transient transport errors with exponential backoff."""
    delay = _RETRY_BASE_DELAY
    for attempt in range(_MAX_RETRIES + 1):
        try:
            resp = method(*args, **kwargs)
        except httpx.TransportError as exc:
            if attempt == _MAX_RETRIES:
                raise
            _err(f"transport error ({type(exc).__name__}: {exc}), retrying in {delay:.0f}s...")
        else:
            if resp.status_code != 429:
                return resp
            if attempt == _MAX_RETRIES:
                return resp
            _err(f"rate limited, retrying in {delay:.0f}s...")
        time.sleep(delay)
        delay = min(delay * 1.5, 60)
    return resp  # unreachable


# --- Auth ---


def _resolve_base_url(base_url: str) -> str:
    return (base_url or os.environ.get("YAPIT_BASE_URL", "https://yapit.md")).rstrip("/")


def _token() -> str | None:
    """The API token from YAPIT_TOKEN, or None for selfhost / public-doc flows."""
    return os.environ.get("YAPIT_TOKEN") or None


def _auth_headers(token: str | None) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"} if token else {}


# --- Input resolution ---


def resolve_input(url_or_id: str) -> tuple[Literal["uuid", "url", "file", "text"], str]:
    """Classify input as a yapit document UUID, external URL, local file, or text."""
    if _UUID_RE.match(url_or_id):
        return "uuid", url_or_id

    m = _YAPIT_LISTEN_RE.search(url_or_id)
    if m:
        return "uuid", m.group(1)

    path = Path(url_or_id)
    if path.exists() and path.is_file():
        return "file", str(path.resolve())

    parsed = urlparse(url_or_id)
    if parsed.scheme in ("http", "https"):
        return "url", url_or_id
    if "." in url_or_id.split("/")[0]:
        return "url", f"https://{url_or_id}"

    if url_or_id == "-":
        return "text", sys.stdin.read()

    _die(f"cannot resolve input: {url_or_id!r} (not a UUID, URL, or file path)")
    raise AssertionError


# --- Prompt resolution ---


def _resolve_prompt(literal: str | None, file: str | None, input_is_stdin: bool) -> str | None:
    """Resolve --prompt / --prompt-file into a string, or None if neither set."""
    if literal is not None and file is not None:
        _die("--prompt and --prompt-file are mutually exclusive")
    if literal is not None:
        return literal
    if file is None:
        return None
    if file == "-":
        if input_is_stdin:
            _die("--prompt-file - cannot be used when input is also '-' (stdin already consumed)")
        return sys.stdin.read()
    try:
        return Path(file).read_text(encoding="utf-8")
    except OSError as e:
        _die(f"failed to read --prompt-file {file!r}: {e}")
    raise AssertionError  # unreachable


# --- Document creation ---


def create_from_url(
    client: httpx.Client,
    url: str,
    ai: bool,
    pages: list[int] | None = None,
    extraction_prompt: str | None = None,
) -> tuple[str, str | None]:
    """Create a document from an external URL. Returns (doc_id, title)."""
    prepare_body: dict = {"url": url}
    if extraction_prompt is not None:
        prepare_body["extraction_prompt"] = extraction_prompt
    resp = _retry_request(client.post, "/v1/documents/prepare", json=prepare_body, timeout=30)
    _raise_for_status(resp)
    prep = resp.json()

    doc_hash = prep["hash"]
    endpoint = prep["endpoint"]
    title = prep["metadata"].get("title")

    _err(f"Creating document from {endpoint}...")

    if endpoint == "website":
        if pages:
            _err("warning: --pages ignored for website URLs")
        if extraction_prompt:
            _err("warning: --prompt/--prompt-file ignored for website URLs")
        resp = _retry_request(client.post, "/v1/documents/website", json={"hash": doc_hash}, timeout=60)
        _raise_for_status(resp)
        data = resp.json()
        return data["id"], data.get("title") or title

    if endpoint == "document":
        body: dict = {"hash": doc_hash, "ai_transform": ai, "batch_mode": False}
        if pages is not None:
            body["pages"] = pages
        if extraction_prompt is not None:
            body["extraction_prompt"] = extraction_prompt
        resp = _retry_request(client.post, "/v1/documents/document", json=body, timeout=60)
        _raise_for_status(resp)

        if resp.status_code == 201:
            data = resp.json()
            return data["id"], data.get("title") or title

        return _poll_extraction(client, resp.json()["extraction_id"], title)

    _die(f"unexpected endpoint type: {endpoint}")
    raise AssertionError


def create_from_file(
    client: httpx.Client,
    file_path: str,
    ai: bool,
    pages: list[int] | None = None,
    extraction_prompt: str | None = None,
    source_url: str | None = None,
) -> tuple[str, str | None]:
    """Create a document from a local file. Returns (doc_id, title)."""
    path = Path(file_path)
    content_type = _guess_content_type(path)

    _err(f"Uploading {path.name}...")
    file_content = path.read_bytes()
    fields = {"extraction_prompt": extraction_prompt, "source_url": source_url}
    upload_data = {k: v for k, v in fields.items() if v is not None} or None
    resp = _retry_request(
        client.post,
        "/v1/documents/prepare/upload",
        files={"file": (path.name, file_content, content_type)},
        data=upload_data,
        timeout=60,
    )
    _raise_for_status(resp)
    prep = resp.json()

    doc_hash = prep["hash"]
    endpoint = prep["endpoint"]
    title = prep["metadata"].get("title")

    _err(f"Creating document from {endpoint}...")

    if endpoint == "document":
        body: dict = {"hash": doc_hash, "ai_transform": ai, "batch_mode": False}
        if pages is not None:
            body["pages"] = pages
        if extraction_prompt is not None:
            body["extraction_prompt"] = extraction_prompt
        resp = _retry_request(client.post, "/v1/documents/document", json=body, timeout=60)
        _raise_for_status(resp)

        if resp.status_code == 201:
            data = resp.json()
            return data["id"], data.get("title") or title

        return _poll_extraction(client, resp.json()["extraction_id"], title)

    if endpoint == "website":
        if pages:
            _err("warning: --pages ignored for website files")
        if extraction_prompt:
            _err("warning: --prompt/--prompt-file ignored for website files")
        resp = _retry_request(client.post, "/v1/documents/website", json={"hash": doc_hash}, timeout=60)
        _raise_for_status(resp)
        data = resp.json()
        return data["id"], data.get("title") or title

    if endpoint == "text":
        if pages:
            _err("warning: --pages ignored for text files")
        if extraction_prompt:
            _err("warning: --prompt/--prompt-file ignored for text files")
        content = path.read_text(encoding="utf-8")
        return _create_text(client, content, title=path.stem)

    _die(f"unexpected endpoint type for file: {endpoint}")
    raise AssertionError


def _create_text(client: httpx.Client, content: str, title: str | None = None) -> tuple[str, str | None]:
    """Create a document from plain text/markdown. Returns (doc_id, title)."""
    resp = _retry_request(
        client.post,
        "/v1/documents/text",
        json={"content": content, "title": title},
        timeout=30,
    )
    _raise_for_status(resp)
    data = resp.json()
    return data["id"], data.get("title") or title


def _guess_content_type(path: Path) -> str:
    suffix = path.suffix.lower()
    return {
        ".pdf": "application/pdf",
        ".html": "text/html",
        ".htm": "text/html",
        ".txt": "text/plain",
        ".md": "text/markdown",
        ".markdown": "text/markdown",
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
        ".gif": "image/gif",
    }.get(suffix, "application/octet-stream")


def _poll_extraction(client: httpx.Client, extraction_id: str, title: str | None) -> tuple[str, str | None]:
    """Poll extraction status until complete. Returns (doc_id, title)."""
    interval = 0.5
    max_interval = 3.0
    last_completed = -1

    while True:
        resp = _retry_request(
            client.post,
            "/v1/documents/extraction/status",
            json={"extraction_id": extraction_id},
            timeout=15,
        )
        _raise_for_status(resp)
        status = resp.json()

        completed = len(status.get("completed_pages", []))
        total = status["total_pages"]

        if status["status"] == "complete":
            if status.get("error"):
                _die(f"extraction failed: {status['error']}")
            doc_id = status.get("document_id")
            if not doc_id:
                _die("extraction completed but no document_id returned")
            _err(f"Extracted {total}/{total} pages")
            return doc_id, title

        if completed != last_completed:
            _err(f"Extracting... {completed}/{total} pages")
            last_completed = completed
        time.sleep(interval)
        interval = min(interval * 1.5, max_interval)


# --- Markdown fetching ---


def fetch_markdown(base_url: str, doc_id: str, annotated: bool, token: str | None) -> str:
    """Fetch markdown for a document. Auth optional — shared docs work without it."""
    suffix = "md-annotated" if annotated else "md"
    url = f"{base_url}/api/v1/documents/{doc_id}/{suffix}"
    headers = {"Authorization": f"Bearer {token}"} if token else {}

    resp = httpx.get(url, headers=headers, timeout=30)
    if resp.status_code == 200:
        return resp.text
    if resp.status_code == 404:
        hint = "" if token else " (private doc? set YAPIT_TOKEN)"
        _die(f"document {doc_id} not found{hint}")
    _raise_for_status(resp)
    raise AssertionError  # unreachable


def fetch_document_metadata(base_url: str, doc_id: str, token: str | None) -> tuple[str | None, str | None, str | None]:
    """Fetch document title, source URL, and capture date from the API.

    The capture date is when the server created the document — i.e. when the
    source was fetched from its origin, not when this CLI pulled it.
    """
    url = f"{base_url}/api/v1/documents/{doc_id}"
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    resp = httpx.get(url, headers=headers, timeout=15)
    if resp.status_code != 200:
        return None, None, None
    data = resp.json()
    title = data.get("title")
    source_url = (data.get("metadata_dict") or {}).get("url")
    created = data.get("created")
    accessed = datetime.fromisoformat(created).astimezone().date().isoformat() if created else None
    return title, source_url, accessed


# --- Save to directory ---


def _slugify(title: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", title).strip("-").lower()
    return slug[:250] or "untitled"


def _image_source(url: str, base_url: str) -> str | None:
    """The URL to download an image destination from, or None if it stays as written."""
    if url.startswith("data:"):
        return None
    target = _BACKSLASH_ESCAPE_RE.sub(r"\1", url)
    if target.startswith("/"):
        target = f"{base_url}{target}"
    elif not target.startswith(("http://", "https://")):
        return None
    if not Path(urlparse(target).path).name:
        return None
    return target


def _download_image(full_url: str, path: Path) -> bool:
    try:
        resp = httpx.get(full_url, timeout=15, follow_redirects=True)
        resp.raise_for_status()
    except httpx.HTTPError:
        _err(f"warning: failed to download image {full_url}")
        return False
    path.write_bytes(resp.content)
    return True


def download_document_images(markdowns: list[str], slug: str, base_url: str, doc_dir: Path) -> list[str]:
    """Download every image the markdowns reference to <slug>-<N>.<ext>, and point them there.

    N counts distinct destinations in document order across all the markdowns,
    so an image shared by the main and annotated markdown maps to one file.
    """
    filenames: dict[str, tuple[str, str]] = {}
    for markdown in markdowns:
        for match in _IMAGE_RE.finditer(markdown):
            url = match.group(2).strip()
            full_url = _image_source(url, base_url)
            if url in filenames or full_url is None:
                continue
            ext = Path(urlparse(full_url).path).suffix or ".png"
            filenames[url] = (full_url, f"{slug}-{len(filenames) + 1}{ext}")

    total = len(filenames)
    downloaded: set[str] = set()
    with ThreadPoolExecutor(max_workers=_IMAGE_DOWNLOAD_WORKERS) as pool:
        futures = {
            pool.submit(_download_image, full_url, doc_dir / filename): url
            for url, (full_url, filename) in filenames.items()
        }
        for done, future in enumerate(as_completed(futures), 1):
            if future.result():
                downloaded.add(futures[future])
            if sys.stderr.isatty():
                print(f"\rimages: {done}/{total}", end="\n" if done == total else "", file=sys.stderr, flush=True)
            elif done == total:
                _err(f"images: {done}/{total}")

    def replace_image(match: re.Match) -> str:
        alt, url, title = match.group(1), match.group(2).strip(), match.group(3) or ""
        if url not in downloaded:
            return match.group(0)
        return f"![{alt}](./{filenames[url][1]}{title})"

    return [_IMAGE_RE.sub(replace_image, markdown) for markdown in markdowns]


def _yaml_frontmatter(title: str | None, source_url: str | None, accessed: str | None) -> str:
    """Build YAML frontmatter string. Returns empty string if no metadata."""
    fields: list[str] = []
    if title:
        escaped = title.replace('"', '\\"')
        fields.append(f'title: "{escaped}"')
    if source_url:
        fields.append(f"source: {source_url}")
    if accessed:
        fields.append(f"accessed: {accessed}")
    if not fields:
        return ""
    return "---\n" + "\n".join(fields) + "\n---\n\n"


def save_to_directory(
    md: str,
    annotated_md: str | None,
    title: str | None,
    base_url: str,
    output_dir: Path,
    source_url: str | None = None,
    accessed: str | None = None,
    download_images: bool = True,
    name: str | None = None,
) -> Path:
    """Save markdown, annotated version, and images to a directory. Returns the path."""
    slug = _slugify(name or title or "untitled")
    doc_dir = output_dir / slug

    if doc_dir.exists():
        _die(f"output directory already exists: {doc_dir}")

    doc_dir.mkdir(parents=True)

    if download_images:
        md, *annotated = download_document_images(
            [md, *([annotated_md] if annotated_md else [])], slug, base_url, doc_dir
        )
        if annotated:
            annotated_md = annotated[0]

    frontmatter = _yaml_frontmatter(title, source_url, accessed)
    (doc_dir / f"{slug}.md").write_text(frontmatter + md, encoding="utf-8")
    if annotated_md:
        (doc_dir / "TTS.md").write_text(annotated_md, encoding="utf-8")

    return doc_dir


# --- Commands ---


@dataclass
class FetchArgs:
    """Fetch clean markdown from a URL, file, UUID, or stdin.

    Markdown goes to stdout, progress/errors to stderr. Pipe-friendly.

    -o saves to <dir>/<slug>/ containing <slug>.md, TTS.md, and images.
    Prints the output path to stdout. Errors if the directory exists.

    Examples:

        yapit fetch https://example.com/article
        yapit fetch paper.pdf --ai -o .
        yapit fetch paper.pdf --ai --prompt "Extract only the abstract."
        yapit fetch paper.pdf --ai --prompt-file ./my-prompt.txt
        yapit fetch 550e8400-e29b-41d4-a716-446655440000 --annotated
        echo "hello world" | yapit fetch -
    """

    input: Annotated[str, tyro.conf.Positional]
    """URL, file path, yapit document UUID, or yapit.md/listen/... link. Use "-" for stdin."""

    annotated: bool = False
    """Include TTS annotations (yap-speak, yap-show, yap-cap tags)."""

    output_dir: Annotated[str | None, tyro.conf.arg(aliases=["-o"])] = None
    """Save markdown, TTS annotations, and images to <output-dir>/<slug>/."""

    name: Annotated[str | None, tyro.conf.arg(aliases=["-n"])] = None
    """With -o: override the directory and file name (default: slugified title)."""

    images: bool = True
    """With -o: download images. Use --no-images to skip."""

    tts: bool = True
    """With -o: save TTS.md (annotated version). Use --no-tts to skip."""

    pages: Annotated[str | None, tyro.conf.arg(aliases=["-p"])] = None
    """Pages to extract from PDFs (1-indexed, inclusive). Single: '5'. Range: '1-5'. List: '1,3,7-10'. Default: all."""

    ai: bool = False
    """Use AI extraction for PDFs (uses quota)."""

    prompt: Annotated[str | None, tyro.conf.arg(aliases=["-P"])] = None
    """Custom extraction prompt for AI extraction. Requires --ai. Mutually exclusive with --prompt-file."""

    prompt_file: str | None = None
    """Path to a file containing the extraction prompt. Use '-' for stdin. Requires --ai."""

    source_url: str | None = None
    """URL a local file was fetched from. Recorded as the document's source, and used to resolve its relative links."""

    base_url: str = ""
    """Yapit instance URL. Default: https://yapit.md. Env: YAPIT_BASE_URL."""


@app.command(name="fetch")
def cmd_fetch(args: FetchArgs) -> None:
    """Fetch clean markdown from a URL, file, UUID, or stdin."""
    base_url = _resolve_base_url(args.base_url)
    token = _token()

    input_is_stdin = args.input == "-"
    extraction_prompt = _resolve_prompt(args.prompt, args.prompt_file, input_is_stdin)
    if extraction_prompt is not None and not args.ai:
        _die("--prompt/--prompt-file requires --ai")

    input_type, value = resolve_input(args.input)
    if args.source_url and input_type != "file":
        _err("warning: --source-url ignored for non-file input")
    page_indices = _parse_pages(args.pages) if args.pages else None
    doc_id: str = ""
    title: str | None = None
    source_url: str | None = None

    if input_type == "uuid":
        if page_indices:
            _err("warning: --pages ignored when fetching an existing document")
        if extraction_prompt:
            _err("warning: --prompt/--prompt-file ignored when fetching an existing document")
        doc_id = value

    elif input_type == "url":
        client = httpx.Client(base_url=f"{base_url}/api", headers=_auth_headers(token), timeout=30)
        doc_id, title = create_from_url(
            client,
            value,
            ai=args.ai,
            pages=page_indices,
            extraction_prompt=extraction_prompt,
        )
        source_url = value
        _err(f"Document created: {base_url}/listen/{doc_id}")

    elif input_type == "file":
        client = httpx.Client(base_url=f"{base_url}/api", headers=_auth_headers(token), timeout=30)
        doc_id, title = create_from_file(
            client,
            value,
            ai=args.ai,
            pages=page_indices,
            extraction_prompt=extraction_prompt,
            source_url=args.source_url,
        )
        _err(f"Document created: {base_url}/listen/{doc_id}")

    elif input_type == "text":
        if page_indices:
            _err("warning: --pages ignored for text input")
        if extraction_prompt:
            _err("warning: --prompt/--prompt-file ignored for text input")
        client = httpx.Client(base_url=f"{base_url}/api", headers=_auth_headers(token), timeout=30)
        doc_id, title = _create_text(client, value)
        _err(f"Document created: {base_url}/listen/{doc_id}")

    else:
        raise AssertionError(f"unexpected input type: {input_type}")

    api_title, api_source_url, accessed = fetch_document_metadata(base_url, doc_id, token)
    if not title:
        title = api_title
    if not source_url:
        source_url = api_source_url
    md = fetch_markdown(base_url, doc_id, annotated=False, token=token)

    if args.output_dir is not None:
        annotated_md = None if not args.tts else fetch_markdown(base_url, doc_id, annotated=True, token=token)
        doc_dir = save_to_directory(
            md,
            annotated_md,
            title,
            base_url,
            Path(args.output_dir),
            source_url=source_url,
            accessed=accessed,
            download_images=args.images,
            name=args.name,
        )
        print(doc_dir)
    else:
        if args.annotated:
            md = fetch_markdown(base_url, doc_id, annotated=True, token=token)
        frontmatter = _yaml_frontmatter(title, source_url, accessed)
        print(frontmatter + md, end="" if md.endswith("\n") else "\n")


@dataclass
class ListArgs:
    """List your documents with titles and URLs.

    JSON schema (--json):

        [{"id": "uuid", "title": "str|null", "url": "str", "created": "iso8601", "public": bool}]

    Examples:

        yapit list
        yapit list --json | jq '.[] | select(.title | test("arxiv"; "i"))'
        yapit list --limit 200
    """

    json: bool = False
    """Emit JSON to stdout."""

    limit: int = 50
    """Max documents to fetch (0 = all)."""

    base_url: str = ""
    """Yapit instance URL. Default: https://yapit.md. Env: YAPIT_BASE_URL."""


@app.command(name="list")
def cmd_list(args: ListArgs) -> None:
    """List your documents with titles and URLs."""
    base_url = _resolve_base_url(args.base_url)
    token = _token()

    docs: list[dict] = []
    offset = 0
    page_size = min(args.limit, 100) if args.limit > 0 else 100

    while True:
        resp = httpx.get(
            f"{base_url}/api/v1/documents",
            headers=_auth_headers(token),
            params={"offset": offset, "limit": page_size},
            timeout=15,
        )
        _raise_for_status(resp)
        page = resp.json()
        if not page:
            break
        docs.extend(page)
        if len(page) < page_size:
            break
        if args.limit > 0 and len(docs) >= args.limit:
            docs = docs[: args.limit]
            break
        offset += len(page)

    rows = [
        {
            "id": d["id"],
            "title": d["title"],
            "url": f"{base_url}/listen/{d['id']}",
            "created": d["created"],
            "public": d["is_public"],
        }
        for d in docs
    ]

    if args.json:
        print(json_mod.dumps(rows, indent=2))
        return

    if not rows:
        _err("No documents found.")
        return

    max_title = max(len(r["title"] or "(untitled)") for r in rows)
    max_title = min(max_title, 60)
    for r in rows:
        title = (r["title"] or "(untitled)")[:60]
        print(f"{title:<{max_title}}  {r['url']}")


# --- Custom colour scheme ---


def _scheme_request(method: str, base_url: str, body: dict | None = None) -> dict | None:
    try:
        resp = httpx.request(
            method, f"{base_url}/api/v1/users/me/scheme", headers=_auth_headers(_token()), json=body, timeout=30
        )
    except httpx.TransportError as e:
        _die(f"cannot reach {base_url}: {e}")
    if resp.status_code == 404:
        _die(f"the Yapit server at {base_url} is too old to keep a custom scheme for an account")
    _raise_for_status(resp)
    return resp.json()


@dataclass
class SetSchemeArgs:
    """Set your account's custom colour scheme from a file or stdin.

    The file holds the mode and thirteen colours, one per line, as hex, rgb(), hsl() or oklch() with plain numbers. Text around them is ignored. `yapit get-scheme` prints one in this format.

    A scheme the server refuses leaves the one you have: the reasons go to stderr and the exit code is 1. Text that is faint on its background is a warning, and the scheme is set.

    Needs YAPIT_TOKEN, unless the server runs without auth.

    Examples:

        yapit set-scheme scheme.txt
        yapit get-scheme | sed 's/^primary: .*/primary: #e0a030/' | yapit set-scheme -
    """

    input: Annotated[str, tyro.conf.Positional]
    """File holding the scheme. Use "-" for stdin."""

    base_url: str = ""
    """Yapit instance URL. Default: https://yapit.md. Env: YAPIT_BASE_URL."""


@app.command(name="set-scheme")
def cmd_set_scheme(args: SetSchemeArgs) -> None:
    """Set your account's custom colour scheme from a file or stdin."""
    if args.input == "-":
        text = sys.stdin.buffer.read().decode(errors="replace")
    else:
        try:
            text = Path(args.input).read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            _die(f"failed to read {args.input!r}: {e}")

    sent = _scheme_request("PUT", _resolve_base_url(args.base_url), {"text": text})
    for line in (sent or {})["faint"]:
        _err(f"warning: {line}")
    _err("Scheme set. A signed-in Yapit page puts it on by itself, at the latest when you next look at it.")


@dataclass
class GetSchemeArgs:
    """Print your account's custom colour scheme, in the format set-scheme reads.

    With none set, stdout stays empty and the exit code is 0.

    JSON schema (--json), null with none set:

        {"mode": "dark|light", "colours": {"background": "str", "surface": "str", ...}}

    Examples:

        yapit get-scheme > scheme.txt
        yapit get-scheme --json | jq -r .colours.primary
    """

    json: bool = False
    """Emit JSON to stdout."""

    base_url: str = ""
    """Yapit instance URL. Default: https://yapit.md. Env: YAPIT_BASE_URL."""


@app.command(name="get-scheme")
def cmd_get_scheme(args: GetSchemeArgs) -> None:
    """Print your account's custom colour scheme."""
    scheme = _scheme_request("GET", _resolve_base_url(args.base_url))
    if args.json:
        print(json_mod.dumps(scheme and {"mode": scheme["mode"], "colours": scheme["colours"]}, indent=2))
    elif scheme is None:
        _err("No custom scheme is set.")
    else:
        print(f"mode: {scheme['mode']}")
        for name, colour in scheme["colours"].items():
            print(f"{name}: {colour}")


def main() -> None:
    if "--version" in sys.argv or "-V" in sys.argv:
        print(f"yapit {pkg_version('yapit')}")
        sys.exit(0)

    app.cli(description=__doc__, config=(tyro.conf.OmitArgPrefixes,))
