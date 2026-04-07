"""
memos-mcp-server — bridges any MCP client (VS Code, Claude Code, Cursor) to a
local MemOS instance.

By default it stores into the same MemOS scope (`user_id = kb-{companyId}`)
that the Paperclip agent-memory plugin's pre-run hook auto-injects from, so
human notes entered via VS Code become visible to every Paperclip agent run
on the next heartbeat — no plugin changes required.

Configuration is read from environment variables (set in your MCP host's
config, e.g. ~/Library/Application Support/Code/User/mcp.json on macOS):

    MEMOS_URL          MemOS base URL                  (default: http://localhost:8000)
    MEMOS_USER_ID      MemOS user_id scope             (default: kb-<company>)
    MEMOS_CUBE_ID      MemOS cube id (Paperclip companyId)
    MEMOS_AUTHOR       Author tag stamped on entries   (default: human)
    MEMOS_TIMEOUT_SEC  HTTP timeout in seconds          (default: 15)

Three tools are exposed:
    memos_remember(content, category, project, tags) -> str
    memos_search(query, top_k, only_human) -> str
    memos_recent(hours, source) -> str
"""

from __future__ import annotations

import os
import sys
import re
import json
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from mcp.server.fastmcp import FastMCP

from sanitizer import scan_and_redact, format_detection_summary


# ── Configuration ──────────────────────────────────────────────

MEMOS_URL = os.environ.get("MEMOS_URL", "http://localhost:8000").rstrip("/")
MEMOS_CUBE_ID = os.environ.get(
    "MEMOS_CUBE_ID",
    "8140ec32-3969-4269-87b5-6b9fe4f28913",  # Animus Group, fallback default
)
MEMOS_USER_ID = os.environ.get("MEMOS_USER_ID", f"kb-{MEMOS_CUBE_ID}")
MEMOS_AUTHOR = os.environ.get("MEMOS_AUTHOR", "human")
MEMOS_TIMEOUT_SEC = float(os.environ.get("MEMOS_TIMEOUT_SEC", "120"))
ORIGIN_TAG = os.environ.get("MEMOS_ORIGIN", "vscode")

ALLOWED_CATEGORIES = {"decision", "learning", "fact", "preference", "note", "convention"}


def _log(message: str) -> None:
    """Log to stderr — stdout is reserved for MCP protocol traffic."""
    print(f"[memos-mcp-server] {message}", file=sys.stderr, flush=True)


# ── MemOS HTTP client ──────────────────────────────────────────

_client = httpx.Client(timeout=MEMOS_TIMEOUT_SEC)


def memos_health() -> tuple[bool, str]:
    """Returns (ok, message). Used at startup and on demand."""
    try:
        r = _client.get(f"{MEMOS_URL}/health")
        if r.status_code == 200:
            try:
                body = r.json()
                version = body.get("version", "unknown")
                service = body.get("service", "memos")
                return True, f"{service} reachable at {MEMOS_URL} (version {version})"
            except Exception:
                return True, f"reachable at {MEMOS_URL} (no version info)"
        return False, f"unhealthy: HTTP {r.status_code}"
    except Exception as exc:
        return False, f"unreachable at {MEMOS_URL}: {exc}"


def _format_metadata_block(
    category: str,
    project: str | None,
    tags: list[str] | None,
    extra: dict[str, str] | None = None,
) -> str:
    """Build the inline metadata block appended to memory content."""
    lines = [
        "[source: human]",
        f"[author: {MEMOS_AUTHOR}]",
        f"[origin: {ORIGIN_TAG}]",
        f"[category: {category}]",
        f"[stored_at: {datetime.now(timezone.utc).isoformat(timespec='seconds')}]",
    ]
    if project:
        lines.append(f"[project: {project}]")
    if tags:
        lines.append(f"[tags: {', '.join(tags)}]")
    if extra:
        for k, v in extra.items():
            lines.append(f"[{k}: {v}]")
    return "\n".join(lines)


def _store(content: str, metadata_block: str) -> dict[str, Any]:
    """POST /product/add — returns the parsed response body."""
    body = {
        "user_id": MEMOS_USER_ID,
        "writable_cube_ids": [MEMOS_CUBE_ID],
        "messages": [
            {
                "role": "user",
                "content": f"{content}\n\n{metadata_block}",
            }
        ],
        "async_mode": "sync",
    }
    r = _client.post(f"{MEMOS_URL}/product/add", json=body)
    r.raise_for_status()
    try:
        return r.json()
    except Exception:
        return {"raw": r.text}


def _search(query: str, top_k: int) -> list[dict[str, Any]]:
    """POST /product/search — returns a flat list of memory dicts."""
    body = {
        "query": query,
        "user_id": MEMOS_USER_ID,
        "readable_cube_ids": [MEMOS_CUBE_ID],
        "top_k": top_k,
        "mode": "fast",
    }
    r = _client.post(f"{MEMOS_URL}/product/search", json=body)
    r.raise_for_status()
    body_json = r.json()
    data = body_json.get("data") or {}

    flat: list[dict[str, Any]] = []
    for mem_type, entries in data.items():
        if isinstance(entries, str) and len(entries) > 5:
            flat.append({"id": mem_type, "content": entries, "type": mem_type})
            continue
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            for mem in entry.get("memories", []) or []:
                content = mem.get("memory") or ""
                if not content or len(content) <= 5:
                    continue
                flat.append(
                    {
                        "id": mem.get("id", ""),
                        "content": content,
                        "score": mem.get("score"),
                        "type": mem_type,
                        "metadata": mem.get("metadata", {}) or {},
                    }
                )
    return flat


# ── Helpers for tool output formatting ─────────────────────────

_TAG_RE = re.compile(r"\[([a-z_]+):\s*([^\]]+)\]")


def _extract_tags(content: str) -> dict[str, str]:
    """Pull `[key: value]` tags out of memory content."""
    return {m.group(1): m.group(2).strip() for m in _TAG_RE.finditer(content)}


def _strip_tags(content: str) -> str:
    """Remove the inline `[key: value]` metadata block from content for display."""
    # Strip lines that are entirely a tag plus optional whitespace
    return "\n".join(
        line for line in content.splitlines() if not _TAG_RE.fullmatch(line.strip())
    ).strip()


def _format_results(results: list[dict[str, Any]], limit: int) -> str:
    """Render search results as readable markdown for the LLM."""
    if not results:
        return "No memories matched."
    rows: list[str] = [f"**{len(results)} match(es)** (showing up to {limit}):\n"]
    for i, r in enumerate(results[:limit], 1):
        tags = _extract_tags(r["content"])
        body = _strip_tags(r["content"])
        if len(body) > 600:
            body = body[:600] + "…"
        score = r.get("score")
        score_str = f" (score {score:.3f})" if isinstance(score, (int, float)) else ""

        # Tags may have been stripped by MemOS LLM consolidation, in which case
        # the entry is a paraphrased "evolving knowledge object" rather than raw.
        meta_parts: list[str] = []
        if tags.get("category"):
            meta_parts.append(f"`{tags['category']}`")
        if tags.get("source"):
            who = tags["source"]
            if tags.get("author"):
                who += f"/{tags['author']}"
            meta_parts.append(who)
        if tags.get("project"):
            meta_parts.append(f"project={tags['project']}")
        if tags.get("stored_at"):
            meta_parts.append(tags["stored_at"])
        if not meta_parts:
            meta_parts.append("(consolidated)")
        meta_parts.append(f"type={r.get('type', '?')}")
        meta_line = " · ".join(meta_parts)
        rows.append(f"### {i}. {meta_line}{score_str}\n\n{body}\n")
    return "\n".join(rows)


# ── MCP server + tools ─────────────────────────────────────────

mcp = FastMCP("memos")


@mcp.tool()
def memos_remember(
    content: str,
    category: str = "note",
    project: str | None = None,
    tags: list[str] | None = None,
) -> str:
    """Store a memory in MemOS, visible to both human and Paperclip agent searches.

    The content is sanitized (credentials, API keys, tokens, JWTs etc. are
    redacted) before being stored. Use this to capture decisions, conventions,
    debugging insights, or anything you want to recall later — or want your
    Paperclip agents to know about on their next run.

    Args:
        content: The text to remember. Will be auto-sanitized for credentials.
        category: One of decision, learning, fact, preference, note, convention.
        project: Optional project tag, e.g. "paperclip", "accounts", "memos".
        tags: Optional free-form tag list.
    """
    if not content.strip():
        return "ERROR: empty content, nothing to store."

    if category not in ALLOWED_CATEGORIES:
        return (
            f"ERROR: category must be one of {sorted(ALLOWED_CATEGORIES)}, "
            f"got {category!r}."
        )

    scan = scan_and_redact(content)
    safe = scan.redacted_content
    redaction_note = ""
    if scan.has_sensitive_data:
        summary = format_detection_summary(scan.detections)
        redaction_note = f" (sanitized: {summary})"
        _log(f"Redacted sensitive content before storing: {summary}")

    metadata = _format_metadata_block(category, project, tags)
    try:
        resp = _store(safe, metadata)
    except httpx.HTTPError as exc:
        return f"ERROR: MemOS request failed: {exc}"

    # MemOS /product/add returns either a dict { data: { task_id } } in async
    # mode, or { data: [memory_ids...] } in sync mode. Handle both shapes.
    suffix = ""
    if isinstance(resp, dict):
        data = resp.get("data")
        if isinstance(data, dict):
            task_id = data.get("task_id")
            if task_id:
                suffix = f" (task_id: {task_id})"
        elif isinstance(data, list) and data:
            suffix = f" ({len(data)} memory id(s))"
    return f"Stored as `{category}` in MemOS{suffix}.{redaction_note}"


@mcp.tool()
def memos_search(query: str, top_k: int = 5, only_human: bool = False) -> str:
    """Search MemOS for memories matching a query.

    Returns the top matches as a markdown list with score, source, category,
    project, and content excerpt. Searches the same scope that Paperclip
    agents read from, so results include both human notes and any agent KB
    entries (completed issues, executive briefs, indexed documents).

    Args:
        query: Natural language query, e.g. "rename routine convention".
        top_k: Maximum number of results to return (default 5, max 25).
        only_human: If True, filter results to entries with [source: human].
            Use this when you specifically want notes Seth wrote, not agent runs.
    """
    if not query.strip():
        return "ERROR: empty query."

    capped_k = max(1, min(int(top_k), 25))
    try:
        results = _search(query, capped_k * 4 if only_human else capped_k)
    except httpx.HTTPError as exc:
        return f"ERROR: MemOS request failed: {exc}"

    if only_human:
        results = [r for r in results if _extract_tags(r["content"]).get("source") == "human"]

    return _format_results(results, capped_k)


@mcp.tool()
def memos_recent(hours: int = 24, source: str | None = None) -> str:
    """List recent memories from the last N hours.

    Useful for "what was I working on yesterday?". Searches with a wildcard
    query then sorts client-side by stored_at timestamp.

    Args:
        hours: How many hours back to look (default 24).
        source: Optional filter on the [source: ...] tag, e.g. "human".
    """
    if hours <= 0:
        return "ERROR: hours must be > 0."

    try:
        results = _search("*", 50)
    except httpx.HTTPError as exc:
        return f"ERROR: MemOS request failed: {exc}"

    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    fresh: list[dict[str, Any]] = []
    for r in results:
        tags = _extract_tags(r["content"])
        if source and tags.get("source") != source:
            continue
        stored_at_raw = tags.get("stored_at")
        if not stored_at_raw:
            continue
        try:
            stored_at = datetime.fromisoformat(stored_at_raw.replace("Z", "+00:00"))
            if stored_at.tzinfo is None:
                stored_at = stored_at.replace(tzinfo=timezone.utc)
        except Exception:
            continue
        if stored_at >= cutoff:
            r["_stored_at"] = stored_at
            fresh.append(r)

    fresh.sort(key=lambda x: x.get("_stored_at"), reverse=True)
    if not fresh:
        return f"No memories from the last {hours} hours" + (f" with source={source}" if source else "") + "."
    return _format_results(fresh, len(fresh))


# ── Entry point ────────────────────────────────────────────────


def run_main() -> None:
    ok, msg = memos_health()
    if ok:
        _log(msg)
    else:
        _log(f"WARNING: {msg}")
        _log("Server will start anyway, but tool calls will return errors until MemOS is reachable.")
    _log(f"Config: user_id={MEMOS_USER_ID}, cube_id={MEMOS_CUBE_ID}, author={MEMOS_AUTHOR}")
    mcp.run(transport="stdio")


if __name__ == "__main__":
    run_main()
