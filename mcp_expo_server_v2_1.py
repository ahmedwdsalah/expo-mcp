#!/usr/bin/env python3
import json
import hashlib
import math
import os
import pickle
import re
import sys
import time
from array import array
from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

ROOT = Path(__file__).resolve().parent
SEARCH_DIRS = [ROOT / "docs", ROOT / "packages"]
ROOT_INCLUDE_FILES = {
    ROOT / "README.md",
    ROOT / "CHANGELOG.md",
    ROOT / "package.json",
}

TEXT_EXTENSIONS = {
    ".md",
    ".mdx",
    ".txt",
    ".json",
    ".ts",
    ".tsx",
    ".js",
    ".jsx",
    ".d.ts",
    ".yml",
    ".yaml",
}

IGNORED_DIR_NAMES = {
    ".git",
    ".github",
    ".vscode",
    "node_modules",
    "build",
    "dist",
    "android",
    "ios",
    "vendor",
    "Pods",
}

MAX_SEARCH_LIMIT = 200
DEFAULT_SEARCH_LIMIT = 25
MAX_READ_CHUNK = 200_000
DEFAULT_READ_CHUNK = 50_000
MAX_INDEXED_FILE_BYTES = 2_000_000
MAX_QUERY_LENGTH = 512
MAX_QUERY_TOKENS = 12
REFRESH_TTL_SECONDS = 1.0
TOKEN_RE = re.compile(r"[a-z0-9_./-]+")
CACHE_VERSION = 1
CACHE_DIR = Path.home() / "Library" / "Caches" / "expo-mcp"
CACHE_FILE = CACHE_DIR / f"index-{hashlib.sha1(str(ROOT).encode()).hexdigest()[:12]}-v{CACHE_VERSION}.pickle"


@dataclass
class IndexedDoc:
    path: Path
    rel: str
    rel_lower: str
    uri: str
    mime_type: str
    text_lower: str
    size_bytes: int
    mtime_ns: int
    doc_id: int = -1


_FILES_CACHE: Optional[List[Tuple[Path, str]]] = None
_DOCS_INDEX: Dict[str, IndexedDoc] = {}
_LAST_REFRESH = 0.0
_RESOLVED_SEARCH_DIRS: Optional[List[Path]] = None
_RESOLVED_ROOT_FILES: Optional[Set[Path]] = None
_VOCAB: Dict[str, int] = {}
_OFFSETS: array = array("i")
_POSTINGS: array = array("i")
_POSTING_SETS: Dict[int, Set[int]] = {}
_TOKEN_INDEX_READY = False
_CACHE_LOAD_TRIED = False


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _send(message: Dict[str, Any]) -> None:
    sys.stdout.write(_json_dumps(message) + "\n")
    sys.stdout.flush()


def _error_response(req_id: Any, code: int, message: str) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _ok_response(req_id: Any, result: Any) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _is_relative_to(path: Path, base: Path) -> bool:
    try:
        path.relative_to(base)
        return True
    except ValueError:
        return False


def _resolved_search_bases() -> List[Path]:
    global _RESOLVED_SEARCH_DIRS
    if _RESOLVED_SEARCH_DIRS is None:
        _RESOLVED_SEARCH_DIRS = [d.resolve() for d in SEARCH_DIRS if d.exists()]
    return _RESOLVED_SEARCH_DIRS


def _resolved_root_files() -> Set[Path]:
    global _RESOLVED_ROOT_FILES
    if _RESOLVED_ROOT_FILES is None:
        _RESOLVED_ROOT_FILES = {p.resolve() for p in ROOT_INCLUDE_FILES if p.exists()}
    return _RESOLVED_ROOT_FILES


def _is_in_search_scope(path: Path) -> bool:
    resolved = path.resolve()
    if resolved in _resolved_root_files():
        return True
    for base in _resolved_search_bases():
        if _is_relative_to(resolved, base):
            return True
    return False


def _is_text_file(path: Path) -> bool:
    suffix = path.suffix.lower()
    if suffix in TEXT_EXTENSIONS:
        return True
    if path.name.endswith(".d.ts"):
        return True
    return False


def _is_generated_docs_data(rel: str) -> bool:
    return rel.startswith("docs/public/static/data/") and rel.endswith(".json")


def _to_doc_uri(rel: str) -> str:
    return f"docs://{rel}"


def _from_doc_uri(uri: str) -> Path:
    if not uri.startswith("docs://"):
        raise ValueError("URI must start with docs://")

    rel = uri[len("docs://") :]
    candidate = (ROOT / rel).resolve()
    if not _is_in_search_scope(candidate):
        raise ValueError("URI points outside searchable scope")
    return candidate


def _mime_for(path: Path) -> str:
    if path.suffix.lower() in {".md", ".mdx"}:
        return "text/markdown"
    if _is_text_file(path):
        return "text/plain"
    return "application/octet-stream"


def _all_knowledge_files() -> List[Tuple[Path, str]]:
    global _FILES_CACHE
    if _FILES_CACHE is not None:
        return _FILES_CACHE

    discovered: List[Tuple[Path, str]] = []

    for path in sorted(ROOT_INCLUDE_FILES):
        if path.exists() and path.is_file() and _is_text_file(path):
            discovered.append((path, path.relative_to(ROOT).as_posix()))

    for base in SEARCH_DIRS:
        if not base.exists():
            continue
        # os.walk + dir pruning: never descends into node_modules/build/ios/... trees.
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = [d for d in dirnames if d not in IGNORED_DIR_NAMES]
            for name in filenames:
                path = Path(dirpath) / name
                if not _is_text_file(path):
                    continue
                discovered.append((path, path.relative_to(ROOT).as_posix()))

    dedup: Dict[str, Path] = {}
    for path, rel in discovered:
        dedup[rel] = path

    _FILES_CACHE = [(dedup[rel], rel) for rel in sorted(dedup.keys())]
    return _FILES_CACHE


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def _index_doc(path: Path, rel: str) -> Optional[IndexedDoc]:
    try:
        stat = path.stat()
    except OSError:
        return None

    size_bytes = int(stat.st_size)
    if size_bytes > MAX_INDEXED_FILE_BYTES:
        return None
    mtime_ns = int(stat.st_mtime_ns)

    cached = _DOCS_INDEX.get(rel)
    if cached and cached.mtime_ns == mtime_ns and cached.size_bytes == size_bytes:
        return cached

    text = _read_text(path)
    doc = IndexedDoc(
        path=path,
        rel=rel,
        rel_lower=rel.lower(),
        uri=_to_doc_uri(rel),
        mime_type=_mime_for(path),
        text_lower=text.lower(),
        size_bytes=size_bytes,
        mtime_ns=mtime_ns,
    )
    _DOCS_INDEX[rel] = doc
    return doc


def _build_token_index() -> None:
    global _VOCAB, _OFFSETS, _POSTINGS, _TOKEN_INDEX_READY
    vocab: Dict[str, int] = {}
    per_doc: List[array] = []

    for rel in sorted(_DOCS_INDEX):
        doc = _DOCS_INDEX[rel]
        doc.doc_id = len(per_doc)
        ids = array("i")
        for token in set(TOKEN_RE.findall(doc.text_lower)):
            tid = vocab.get(token)
            if tid is None:
                tid = len(vocab)
                vocab[token] = tid
            ids.append(tid)
        per_doc.append(ids)

    counts = array("i", bytes(4 * len(vocab)))
    for ids in per_doc:
        for tid in ids:
            counts[tid] += 1

    offsets = array("i", [0])
    total = 0
    for count in counts:
        total += count
        offsets.append(total)

    postings = array("i", bytes(4 * total))
    cursor = array("i", offsets[:-1])
    for doc_id, ids in enumerate(per_doc):
        for tid in ids:
            postings[cursor[tid]] = doc_id
            cursor[tid] += 1

    _VOCAB = vocab
    _OFFSETS = offsets
    _POSTINGS = postings
    _POSTING_SETS.clear()
    _TOKEN_INDEX_READY = True


def _posting_set(token: str) -> Optional[Set[int]]:
    tid = _VOCAB.get(token)
    if tid is None:
        return None
    cached = _POSTING_SETS.get(tid)
    if cached is None:
        if len(_POSTING_SETS) > 4096:
            _POSTING_SETS.clear()
        cached = set(_POSTINGS[_OFFSETS[tid] : _OFFSETS[tid + 1]])
        _POSTING_SETS[tid] = cached
    return cached


def _save_cache() -> None:
    state = {
        "version": CACHE_VERSION,
        "root": str(ROOT),
        "docs": [
            (doc.rel, doc.mtime_ns, doc.size_bytes, doc.mime_type, doc.text_lower)
            for doc in sorted(_DOCS_INDEX.values(), key=lambda d: d.rel)
        ],
        "vocab": _VOCAB,
        "offsets": _OFFSETS,
        "postings": _POSTINGS,
    }
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = CACHE_FILE.with_suffix(".tmp")
        with tmp.open("wb") as fh:
            pickle.dump(state, fh, protocol=pickle.HIGHEST_PROTOCOL)
        os.replace(tmp, CACHE_FILE)
    except OSError:
        pass


def _load_cache() -> bool:
    global _VOCAB, _OFFSETS, _POSTINGS, _TOKEN_INDEX_READY
    if not CACHE_FILE.exists():
        return False
    try:
        with CACHE_FILE.open("rb") as fh:
            state = pickle.load(fh)
    except Exception:
        return False

    if not isinstance(state, dict) or state.get("version") != CACHE_VERSION or state.get("root") != str(ROOT):
        return False

    current = {rel: path for path, rel in _all_knowledge_files()}
    rows = state.get("docs") or []
    if len(rows) != len(current) or {row[0] for row in rows} != set(current):
        return False

    for rel, mtime_ns, size_bytes, _mime, _text in rows:
        try:
            stat = current[rel].stat()
        except OSError:
            return False
        if int(stat.st_mtime_ns) != mtime_ns or int(stat.st_size) != size_bytes:
            return False

    for doc_id, (rel, mtime_ns, size_bytes, mime, text_lower) in enumerate(sorted(rows, key=lambda r: r[0])):
        _DOCS_INDEX[rel] = IndexedDoc(
            path=current[rel],
            rel=rel,
            rel_lower=rel.lower(),
            uri=_to_doc_uri(rel),
            mime_type=mime,
            text_lower=text_lower,
            size_bytes=size_bytes,
            mtime_ns=mtime_ns,
            doc_id=doc_id,
        )

    _VOCAB = state["vocab"]
    _OFFSETS = state["offsets"]
    _POSTINGS = state["postings"]
    _TOKEN_INDEX_READY = True
    return True


def _refresh_index(force: bool = False) -> None:
    global _LAST_REFRESH, _CACHE_LOAD_TRIED
    now = time.monotonic()
    if not force and _DOCS_INDEX and (now - _LAST_REFRESH) < REFRESH_TTL_SECONDS:
        return

    if not _CACHE_LOAD_TRIED:
        _CACHE_LOAD_TRIED = True
        if _load_cache():
            _LAST_REFRESH = now
            return

    changed = False
    valid_rels = set()
    for path, rel in _all_knowledge_files():
        valid_rels.add(rel)
        before = _DOCS_INDEX.get(rel)
        doc = _index_doc(path, rel)
        if doc is None:
            if before is not None:
                _DOCS_INDEX.pop(rel, None)
                changed = True
        elif doc is not before:
            changed = True

    if len(_DOCS_INDEX) != len(valid_rels):
        stale = [rel for rel in _DOCS_INDEX.keys() if rel not in valid_rels]
        for rel in stale:
            _DOCS_INDEX.pop(rel, None)
        changed = True

    if changed or not _TOKEN_INDEX_READY:
        _build_token_index()
        _save_cache()

    _LAST_REFRESH = now


def _safe_snippet(text: str, idx: int, qlen: int, radius: int = 120) -> str:
    if idx < 0:
        snippet = text[: min(2 * radius, len(text))]
    else:
        start = max(0, idx - radius)
        end = min(len(text), idx + qlen + radius)
        snippet = text[start:end].strip()
        if start > 0:
            snippet = "..." + snippet
        if end < len(text):
            snippet = snippet + "..."
    return re.sub(r"\s+", " ", snippet)


def _normalize_paging(arguments: Dict[str, Any]) -> Tuple[int, int]:
    raw_offset = arguments.get("offset", 0)
    raw_limit = arguments.get("limit", DEFAULT_SEARCH_LIMIT)

    try:
        offset = int(raw_offset)
    except (TypeError, ValueError):
        offset = 0

    try:
        limit = int(raw_limit)
    except (TypeError, ValueError):
        limit = DEFAULT_SEARCH_LIMIT

    offset = max(0, offset)
    limit = max(1, min(MAX_SEARCH_LIMIT, limit))
    return offset, limit


def _validate_query(query: str) -> str:
    query = query.strip()
    if not query:
        raise ValueError("query is required")
    if len(query) > MAX_QUERY_LENGTH:
        raise ValueError(f"query is too long (max {MAX_QUERY_LENGTH} characters)")
    return query


def _tokenize(text: str) -> List[str]:
    # Keep short identifiers and common separators (Expo docs + source files).
    return [t for t in re.split(r"[^a-z0-9_./-]+", text.lower()) if t]


def _first_positions(text: str, terms: List[str], cap: int = 6) -> Dict[str, List[int]]:
    positions: Dict[str, List[int]] = {}
    for term in terms:
        start = 0
        hits: List[int] = []
        while len(hits) < cap:
            idx = text.find(term, start)
            if idx == -1:
                break
            hits.append(idx)
            start = idx + len(term)
        if hits:
            positions[term] = hits
    return positions


def _near_bonus(positions: Dict[str, List[int]]) -> float:
    keys = list(positions.keys())
    if len(keys) < 2:
        return 0.0

    best = None
    for i in range(len(keys)):
        for j in range(i + 1, len(keys)):
            for p1 in positions[keys[i]]:
                for p2 in positions[keys[j]]:
                    dist = abs(p1 - p2)
                    best = dist if best is None or dist < best else best

    if best is None:
        return 0.0
    if best <= 24:
        return 1.0
    if best <= 80:
        return 0.6
    if best <= 180:
        return 0.25
    return 0.0


def _score_match(
    doc: IndexedDoc,
    query: str,
    query_lower: str,
    query_tokens: List[str],
    content_index: int,
    present_tokens: Set[str],
) -> float:
    rel_lower = doc.rel_lower
    text_lower = doc.text_lower
    score = 0.0

    path_index = rel_lower.find(query_lower)
    phrase_count = text_lower.count(query_lower) if content_index >= 0 else 0

    if path_index != -1:
        score += 120.0
        if rel_lower.endswith(query_lower):
            score += 20.0
        if path_index == 0:
            score += 10.0

    if content_index != -1:
        score += 80.0
        score += min(35.0, phrase_count * 3.5)

    if query_tokens:
        path_hits = 0
        content_hits = 0
        tf_weight = 0.0
        # Only tokens already known to appear are probed; absent tokens would just
        # burn a full scan each and can never contribute.
        token_positions = _first_positions(text_lower, [t for t in query_tokens if t in present_tokens])

        for token in query_tokens:
            in_path = token in rel_lower
            token_count = text_lower.count(token) if token in present_tokens else 0
            in_content = token_count > 0

            if in_path:
                path_hits += 1
            if in_content:
                content_hits += 1

            if token_count > 0:
                # Saturating TF weight to avoid huge files dominating ranking.
                tf_weight += min(6.0, 1.0 + math.log1p(token_count))

        coverage = (path_hits + content_hits) / (2.0 * len(query_tokens))
        score += coverage * 70.0
        score += path_hits * 14.0
        score += content_hits * 10.0
        score += tf_weight * 3.2
        score += _near_bonus(token_positions) * 22.0

        title = rel_lower.rsplit("/", 1)[-1]
        title_hits = sum(1 for token in query_tokens if token in title)
        score += title_hits * 7.0

    return score


def _list_resources() -> List[Dict[str, Any]]:
    resources: List[Dict[str, Any]] = []
    for path, rel in _all_knowledge_files():
        resources.append(
            {
                "uri": _to_doc_uri(rel),
                "name": rel,
                "description": f"Expo knowledge file: {rel}",
                "mimeType": _mime_for(path),
            }
        )
    return resources


def _read_resource(uri: str) -> Dict[str, Any]:
    path = _from_doc_uri(uri)
    if not path.exists() or not path.is_file():
        raise FileNotFoundError(f"Resource not found: {uri}")

    text = _read_text(path)
    return {
        "contents": [
            {
                "uri": uri,
                "mimeType": _mime_for(path),
                "text": text,
            }
        ]
    }


def _tool_definitions() -> List[Dict[str, Any]]:
    return [
        {
            "name": "list_docs",
            "description": "List Expo knowledge file paths with pagination. Supports optional glob pattern like docs/pages/**/*.mdx or packages/**/src/**/*.ts",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "Optional glob pattern against repo-relative paths."},
                    "offset": {"type": "integer", "minimum": 0, "description": "Start index (default 0)."},
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": MAX_SEARCH_LIMIT,
                        "description": f"Page size (default {DEFAULT_SEARCH_LIMIT}, max {MAX_SEARCH_LIMIT}).",
                    },
                },
            },
        },
        {
            "name": "search_docs",
            "description": "Search Expo knowledge files by path and content with semantic-lite relevance scoring and pagination.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Text to find in file paths or file contents."},
                    "offset": {"type": "integer", "minimum": 0, "description": "Start index in matches (default 0)."},
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": MAX_SEARCH_LIMIT,
                        "description": f"Page size (default {DEFAULT_SEARCH_LIMIT}, max {MAX_SEARCH_LIMIT}).",
                    },
                    "searchMode": {
                        "type": "string",
                        "enum": ["both", "path", "content"],
                        "description": "Search scope: both (default), path only, or content only.",
                    },
                    "rankingProfile": {
                        "type": "string",
                        "enum": ["semantic_lite", "balanced"],
                        "description": "Ranking profile (default semantic_lite).",
                    },
                    "recallMode": {
                        "type": "string",
                        "enum": ["high_precision", "high_recall"],
                        "description": "Result breadth mode (default high_precision).",
                    },
                },
                "required": ["query"],
            },
        },
        {
            "name": "read_doc",
            "description": "Read one Expo knowledge file by path with optional chunking via offset/length.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Repo-relative path, such as docs/pages/eas/ai/mcp.mdx or packages/expo/src/Expo.ts",
                    },
                    "offset": {
                        "type": "integer",
                        "minimum": 0,
                        "description": "Character offset for chunked reads (default 0).",
                    },
                    "length": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": MAX_READ_CHUNK,
                        "description": f"Characters to return (default {DEFAULT_READ_CHUNK}, max {MAX_READ_CHUNK}).",
                    },
                },
                "required": ["path"],
            },
        },
        {
            "name": "get_stats",
            "description": "Get MCP index and corpus statistics for diagnostics.",
            "inputSchema": {"type": "object", "properties": {}},
        },
    ]


def _tool_list_docs(arguments: Dict[str, Any]) -> Dict[str, Any]:
    pattern = str(arguments.get("pattern", "")).strip()
    offset, limit = _normalize_paging(arguments)

    items: List[Dict[str, Any]] = []
    for _path, rel in _all_knowledge_files():
        if pattern and not fnmatch(rel, pattern):
            continue
        items.append({"path": rel, "uri": _to_doc_uri(rel)})

    total = len(items)
    page = items[offset : offset + limit]

    payload = {
        "total": total,
        "offset": offset,
        "limit": limit,
        "hasMore": (offset + limit) < total,
        "nextOffset": offset + limit if (offset + limit) < total else None,
        "results": page,
    }
    return {"content": [{"type": "text", "text": _json_dumps(payload)}]}


def _tool_search_docs(arguments: Dict[str, Any]) -> Dict[str, Any]:
    query = _validate_query(str(arguments.get("query", "")))
    offset, limit = _normalize_paging(arguments)
    search_mode = str(arguments.get("searchMode", "both")).strip().lower() or "both"
    if search_mode not in {"both", "path", "content"}:
        raise ValueError("searchMode must be one of: both, path, content")
    ranking_profile = str(arguments.get("rankingProfile", "semantic_lite")).strip().lower() or "semantic_lite"
    if ranking_profile not in {"semantic_lite", "balanced"}:
        raise ValueError("rankingProfile must be one of: semantic_lite, balanced")
    recall_mode = str(arguments.get("recallMode", "high_precision")).strip().lower() or "high_precision"
    if recall_mode not in {"high_precision", "high_recall"}:
        raise ValueError("recallMode must be one of: high_precision, high_recall")

    query_lower = query.lower()
    query_tokens = _tokenize(query)[:MAX_QUERY_TOKENS]
    query_postings = [(token, _posting_set(token)) for token in query_tokens]
    min_token_hits = 1 if recall_mode == "high_recall" or len(query_tokens) <= 2 else 2
    results: List[Dict[str, Any]] = []

    _refresh_index()

    for rel, doc in _DOCS_INDEX.items():
        rel_lower = doc.rel_lower
        text_lower = doc.text_lower
        generated_data_file = _is_generated_docs_data(rel)
        phrase_path_hit = query_lower in rel_lower
        content_index = text_lower.find(query_lower)
        phrase_content_hit = content_index >= 0

        token_path_hits = sum(1 for token in query_tokens if token in rel_lower)
        present_tokens: Set[str] = set()
        doc_id = doc.doc_id
        for token, posting in query_postings:
            if (posting is not None and doc_id in posting) or token in text_lower:
                # Postings give exact-token hits; the substring check keeps
                # partial matches ("font" inside "useFonts") behaving as before.
                present_tokens.add(token)
        token_content_hits = len(present_tokens)
        token_hit_total = token_path_hits + token_content_hits

        if not phrase_path_hit and not phrase_content_hit and token_hit_total < min_token_hits:
            continue
        if recall_mode == "high_precision" and generated_data_file:
            # In precision mode, keep generated API dumps out of ranking.
            continue

        path_hit = phrase_path_hit or token_path_hits > 0
        content_hit = phrase_content_hit or token_content_hits > 0

        if search_mode == "path" and not path_hit:
            continue
        if search_mode == "content" and not content_hit:
            continue
        if search_mode == "both" and not (path_hit or content_hit):
            continue

        score = _score_match(doc, query, query_lower, query_tokens, content_index, present_tokens)
        if ranking_profile == "balanced":
            # Reduce path-heavy bias for broader code searches.
            score *= 0.92 if path_hit and not content_hit else 1.0

        results.append(
            {
                "path": rel,
                "uri": doc.uri,
                "pathMatch": path_hit,
                "contentMatch": content_hit,
                "pathTokenHits": token_path_hits,
                "contentTokenHits": token_content_hits,
                "generatedData": generated_data_file,
                "snippet": "",
                "score": score,
                "_pathIdx": rel_lower.find(query_lower),
                "_contentIdx": content_index,
                "_doc": doc,
            }
        )

    results.sort(
        key=lambda item: (
            -item["score"],
            item["_pathIdx"] if item["_pathIdx"] >= 0 else 10**9,
            item["path"],
        )
    )

    total = len(results)
    page = results[offset : offset + limit]
    for item in page:
        doc: IndexedDoc = item["_doc"]
        # Snippets are only needed for the returned page: read those files once.
        if item["contentMatch"]:
            text = _read_text(doc.path)
            text_lower = doc.text_lower
            snippet_idx = item["_contentIdx"]
            snippet_len = len(query)
            if snippet_idx < 0 and query_tokens:
                token_positions = [text_lower.find(token) for token in query_tokens]
                token_positions = [p for p in token_positions if p >= 0]
                if token_positions:
                    snippet_idx = min(token_positions)
                    snippet_len = len(query_tokens[0])
            item["snippet"] = _safe_snippet(text, snippet_idx, snippet_len)
        item.pop("_pathIdx", None)
        item.pop("_contentIdx", None)
        item.pop("_doc", None)

    payload = {
        "query": query,
        "searchMode": search_mode,
        "rankingProfile": ranking_profile,
        "recallMode": recall_mode,
        "total": total,
        "offset": offset,
        "limit": limit,
        "hasMore": (offset + limit) < total,
        "nextOffset": offset + limit if (offset + limit) < total else None,
        "results": page,
    }
    return {"content": [{"type": "text", "text": _json_dumps(payload)}]}


def _tool_read_doc(arguments: Dict[str, Any]) -> Dict[str, Any]:
    rel = str(arguments.get("path", "")).strip()
    if not rel:
        raise ValueError("path is required")

    candidate = (ROOT / rel).resolve()
    if not _is_in_search_scope(candidate):
        raise ValueError("path must be inside docs/, packages/, or allowed root files")
    if not candidate.exists() or not candidate.is_file():
        raise FileNotFoundError(f"File not found: {rel}")

    raw_offset = arguments.get("offset", 0)
    raw_length = arguments.get("length", DEFAULT_READ_CHUNK)

    try:
        offset = int(raw_offset)
    except (TypeError, ValueError):
        offset = 0

    try:
        length = int(raw_length)
    except (TypeError, ValueError):
        length = DEFAULT_READ_CHUNK

    offset = max(0, offset)
    length = max(1, min(MAX_READ_CHUNK, length))

    text = _read_text(candidate)
    total_chars = len(text)
    content = text[offset : offset + length]

    payload = {
        "path": candidate.relative_to(ROOT).as_posix(),
        "uri": _to_doc_uri(candidate.relative_to(ROOT).as_posix()),
        "totalChars": total_chars,
        "offset": offset,
        "length": length,
        "hasMore": (offset + length) < total_chars,
        "nextOffset": offset + length if (offset + length) < total_chars else None,
        "content": content,
    }
    return {"content": [{"type": "text", "text": _json_dumps(payload)}]}


def _tool_get_stats(_: Dict[str, Any]) -> Dict[str, Any]:
    _refresh_index()

    files_count = len(_all_knowledge_files())
    indexed_count = len(_DOCS_INDEX)
    total_indexed_bytes = sum(doc.size_bytes for doc in _DOCS_INDEX.values())

    payload = {
        "root": str(ROOT),
        "searchDirs": [str(d) for d in SEARCH_DIRS],
        "filesDiscovered": files_count,
        "filesIndexed": indexed_count,
        "filesSkippedForSize": max(0, files_count - indexed_count),
        "maxIndexedFileBytes": MAX_INDEXED_FILE_BYTES,
        "totalIndexedBytes": total_indexed_bytes,
    }
    return {"content": [{"type": "text", "text": _json_dumps(payload)}]}


def _handle_request(req: Dict[str, Any]) -> Dict[str, Any]:
    req_id = req.get("id")
    method = req.get("method")
    params = req.get("params", {})

    if method == "initialize":
        return _ok_response(
            req_id,
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}, "resources": {}},
                "serverInfo": {"name": "expo-knowledge-mcp", "version": "2.1.0"},
            },
        )

    if method == "notifications/initialized":
        return _ok_response(req_id, {})

    if method == "resources/list":
        return _ok_response(req_id, {"resources": _list_resources()})

    if method == "resources/read":
        uri = params.get("uri")
        if not uri:
            return _error_response(req_id, -32602, "Missing required parameter: uri")
        try:
            return _ok_response(req_id, _read_resource(str(uri)))
        except Exception as exc:
            return _error_response(req_id, -32000, str(exc))

    if method == "tools/list":
        return _ok_response(req_id, {"tools": _tool_definitions()})

    if method == "tools/call":
        name = params.get("name")
        arguments = params.get("arguments", {})
        if not isinstance(arguments, dict):
            return _error_response(req_id, -32602, "arguments must be an object")

        try:
            if name == "list_docs":
                return _ok_response(req_id, _tool_list_docs(arguments))
            if name == "search_docs":
                return _ok_response(req_id, _tool_search_docs(arguments))
            if name == "read_doc":
                return _ok_response(req_id, _tool_read_doc(arguments))
            if name == "get_stats":
                return _ok_response(req_id, _tool_get_stats(arguments))
            return _error_response(req_id, -32601, f"Unknown tool: {name}")
        except Exception as exc:
            return _error_response(req_id, -32000, str(exc))

    return _error_response(req_id, -32601, f"Method not found: {method}")


def main() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue

        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue

        # Ignore notifications that do not require responses.
        if "id" not in req:
            continue

        _send(_handle_request(req))


if __name__ == "__main__":
    main()
