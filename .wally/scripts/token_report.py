#!/usr/bin/env python3
"""Refresh the current conversation's task usage from local client logs."""
from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time
from typing import Any
from urllib.parse import unquote

sys.dont_write_bytecode = True

START = "<!-- TOKEN_USAGE_START -->"
END = "<!-- TOKEN_USAGE_END -->"
TOKEN_FILE_NAME = "token.json"

# Kept inline (not imported from _token_common) because this script is copied
# standalone into .codebuddy/scripts/ and .codex/scripts/ without a hooks-dir import.
CLIENT_CODEBUDDY = "codebuddy"
CLIENT_CURSOR = "cursor"
CLIENT_CODEX = "codex"
CLIENT_CLAUDE = "claude"
CLIENT_ANTIGRAVITY = "antigravity"
CODEBUDDY_SOURCES = ("ide_index", "cli_jsonl")


def as_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def as_float(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def token_work_disabled(branch: str) -> bool:
    name = (branch or "").strip()
    if name in ("master", "main"):
        return True
    return name == "release" or name.startswith("release/")


def git_branch(repo: Path) -> str:
    try:
        return (
            subprocess.check_output(
                ["git", "branch", "--show-current"],
                cwd=str(repo),
                stderr=subprocess.DEVNULL,
                timeout=3,
            )
            .decode("utf-8", errors="replace")
            .strip()
        )
    except Exception:
        return ""


def find_repo(start: Path) -> Path | None:
    cur = start.resolve()
    while True:
        if (cur / ".wally").is_dir():
            return cur
        if cur.parent == cur:
            return None
        cur = cur.parent


def find_overview(repo: Path, branch: str) -> Path | None:
    candidates = []
    for path in (repo / ".wally" / "plans").glob("*/00-overview.md"):
        if path.parent.name.startswith(("_", ".")):
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        match = re.search(r"\|\s*(?:Branch|\u5206\u652f)\s*\|\s*`?([^`\n\r|]+)`?\s*\|", text)
        if match and match.group(1).strip() == branch:
            candidates.append(path)
    if not candidates:
        return None
    candidates.sort(key=lambda path: path.stat().st_mtime, reverse=True)
    return candidates[0]


def format_time(value: Any) -> str:
    number = as_int(value)
    if not number:
        return "—"
    # IDE/CLI timestamps are milliseconds since epoch.
    if number > 10_000_000_000:
        number /= 1000
    try:
        return datetime.fromtimestamp(number).strftime("%Y-%m-%d %H:%M:%S")
    except (OSError, OverflowError, ValueError):
        return str(value)


def markdown_prompt(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return "_No prompt captured_"
    return (
        text.replace("\\", "\\\\")
        .replace("|", "\\|")
        .replace("\r\n", "\n")
        .replace("\r", "\n")
        .replace("\n", "<br>")
    )


def format_credit(value: float) -> str:
    return f"{value:.2f}" if value else "—"


def client_label(item: dict) -> str:
    """Resolve the client for a record, tolerating pre-`client` CodeBuddy rows."""
    client = str(item.get("client") or "").strip()
    if client == CLIENT_CURSOR:
        return "Cursor"
    if client == CLIENT_CLAUDE:
        return "Claude"
    if client == CLIENT_ANTIGRAVITY:
        return "Antigravity"
    if client == CLIENT_CODEX:
        if item.get("agent_type") == "guardian":
            return "Codex / guardian approval agent"
        return "Codex / subagent" if item.get("agent_kind") == "subagent" else "Codex / main session"
    if client == CLIENT_CODEBUDDY or item.get("source") in CODEBUDDY_SOURCES:
        return "CodeBuddy"
    return "—"


def _usage(item: dict) -> dict:
    usage = item.get("usage")
    return usage if isinstance(usage, dict) else {}


def record_client(item: dict) -> str:
    """Client identity. CodeBuddy rows written before ``client`` existed keep only ``source``."""
    client = str(item.get("client") or "").strip()
    if client in (CLIENT_CURSOR, CLIENT_CODEX, CLIENT_CODEBUDDY, CLIENT_CLAUDE):
        return client
    if item.get("source") in CODEBUDDY_SOURCES:
        return CLIENT_CODEBUDDY
    return client or str(item.get("source") or "")


def _same_codebuddy_run(previous: dict, item: dict) -> bool:
    """True when two ledger rows are consecutive steps of one user prompt."""
    if record_client(previous) != record_client(item) or record_client(item) == CLIENT_CURSOR:
        return False
    prompt = str(item.get("prompt") or "").strip()
    if not prompt or prompt != str(previous.get("prompt") or "").strip():
        return False
    return str(item.get("session_id") or "") == str(previous.get("session_id") or "")


def rollup_turns(requests: list[dict]) -> list[dict]:
    """Collapse the per-request ledger into one row per user turn.

    Cursor is already one ``generation_id`` and must not be summed. Codex model
    calls that share a thread and ``root_turn_id`` are one turn. CodeBuddy has
    no turn id, so a contiguous run with the same session and prompt is one turn.
    Each of those calls reports its own final usage, so the turn total is a sum.
    """
    groups: list[list[dict]] = []
    codex_groups: dict[tuple, list[dict]] = {}
    for item in requests:
        if item.get("client") == CLIENT_CURSOR:
            groups.append([item])
            continue
        root_turn = str(item.get("root_turn_id") or "")
        if item.get("client") == CLIENT_CODEX and root_turn:
            key = (
                str(item.get("session_id") or ""),
                str(item.get("thread_id") or ""),
                str(item.get("agent_kind") or ""),
                str(item.get("agent_type") or ""),
                root_turn,
            )
            bucket = codex_groups.get(key)
            if bucket is None:
                bucket = []
                codex_groups[key] = bucket
                groups.append(bucket)
            bucket.append(item)
            continue
        previous = groups[-1][-1] if groups else None
        if previous is not None and _same_codebuddy_run(previous, item):
            groups[-1].append(item)
            continue
        groups.append([item])
    return [_merge_turn(group) for group in groups]


def _merge_turn(group: list[dict]) -> dict:
    if len(group) == 1:
        return group[0]
    usage = {
        "input_tokens": 0,
        "uncached_input_tokens": 0,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "credit": 0.0,
    }
    reasoning = None
    models: list[str] = []
    prompt = ""
    started = None
    for item in group:
        raw = _usage(item)
        for key in usage:
            if key == "credit":
                usage[key] += as_float(raw.get(key))
            else:
                usage[key] += as_int(raw.get(key))
        if "reasoning_output_tokens" in raw:
            reasoning = as_int(reasoning) + as_int(raw.get("reasoning_output_tokens"))
        model = str(item.get("model") or "").strip()
        if model and model not in models:
            models.append(model)
        if not prompt and str(item.get("prompt") or "").strip():
            prompt = str(item.get("prompt") or "")
        stamp = as_int(item.get("started_at"))
        if stamp and (started is None or stamp < started):
            started = stamp
    if reasoning is not None:
        usage["reasoning_output_tokens"] = reasoning
    merged = dict(group[0])
    merged["prompt"] = prompt or group[0].get("prompt") or ""
    merged["model"] = " / ".join(models) if models else group[0].get("model")
    if started is not None:
        merged["started_at"] = started
    merged["usage"] = usage
    merged["_calls"] = len(group)
    return merged


def render(requests: list[dict], token_rel: str, collection: dict | None = None,
           warning: str = "") -> str:
    rows = []
    totals: dict[str, float] = {
        "input_tokens": 0,
        "uncached_input_tokens": 0,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
        "output_tokens": 0,
        "reasoning_output_tokens": 0,
        "total_tokens": 0,
        "credit": 0.0,
    }
    turns = rollup_turns(requests)
    for index, item in enumerate(turns, 1):
        usage = _usage(item)
        for key in totals:
            if key == "credit":
                if item.get("client") not in (CLIENT_CODEX, CLIENT_CLAUDE):
                    totals[key] += as_float(usage.get(key))
            else:
                totals[key] += as_int(usage.get(key))
        prompt = markdown_prompt(item.get("prompt"))
        calls = as_int(item.get("_calls"))
        if calls > 1:
            prompt += f"<br>_Aggregated {calls} model calls for this turn_"
        raw_sid = str(item.get("session_id") or "").strip().replace("|", "\\|")
        sid_cell = f"`{raw_sid}`" if raw_sid else "—"
        rows.append(
            "| {idx} | {client} | {sid} | {time} | {prompt} | `{model}` | {inp:,} | "
            "{miss:,} | {read:,} | {write:,} | {out:,} | {reasoning} | {total:,} | {credit} |\n".format(
                idx=index,
                client=client_label(item),
                sid=sid_cell,
                time=format_time(item.get("started_at")),
                prompt=prompt,
                model=str(item.get("model") or "unknown").replace("|", "\\|"),
                inp=as_int(usage.get("input_tokens")),
                miss=as_int(usage.get("uncached_input_tokens")),
                read=as_int(usage.get("cache_read_tokens")),
                write=as_int(usage.get("cache_write_tokens")),
                out=as_int(usage.get("output_tokens")),
                reasoning=(f'{as_int(usage["reasoning_output_tokens"]):,}'
                           if "reasoning_output_tokens" in usage else "—"),
                total=as_int(usage.get("total_tokens")),
                credit=("—" if item.get("client") in (CLIENT_CODEX, CLIENT_CLAUDE, CLIENT_ANTIGRAVITY)
                        else format_credit(as_float(usage.get("credit")))),
            )
        )

    if not rows:
        rows.append("| _No records collected_ | — | — | — | — | — | — | — | — | — | — | — | — | — |\n")
    else:
        summary = f"Records: {len(turns)} turns"
        if len(turns) != len(requests):
            summary += f"(model requests {len(requests)})"
        rows.append(
            "| **Total** | — | — | — | **{}** | — | {:,} | {:,} | {:,} | {:,} | "
            "{:,} | {:,} | **{:,}** | **{}** |\n".format(
                summary,
                int(totals["input_tokens"]),
                int(totals["uncached_input_tokens"]),
                int(totals["cache_read_tokens"]),
                int(totals["cache_write_tokens"]),
                int(totals["output_tokens"]),
                int(totals["reasoning_output_tokens"]),
                int(totals["total_tokens"]),
                format_credit(totals["credit"]),
            )
        )

    detail_note = f"Per-request details are in this task's `{token_rel}`."
    return (
        "{start}\n"
        "| # | Client | Session | Time | Prompt | Model | Total input | Uncached input | Cache read | "
        "Cache write | Output | of which reasoning | Tokens | Credit |\n"
        "|---|--------|---------|------|--------|------|----------|------------|--------|"
        "--------|------|----------------|--------|--------|\n"
        "{rows}"
        "\n{health}\n"
        "> Accounting: `Total input = Uncached input + Cache read + Cache write`; "
        "`Tokens = Total input + Output`; reasoning is part of output and is not counted twice. {detail_note}\n"
        "> Granularity: one row = one user conversation turn, matching one Cursor `generation_id`. "
        "Cursor hook usage is deduplicated by turn, and team exports are counted by usage event. "
        "Group Codex by thread and `root_turn_id`, and CodeBuddy / Antigravity by consecutive same-prompt requests in a session. "
        "**Sum** calls within a turn into one row, including each call's cache reads. "
        "Codex, Cursor and Antigravity Credit is `—`; no cost estimate is made.\n"
        "> Snapshot: only persisted, collected usage at report generation; later requests are excluded.\n"
        "{end}\n"
    ).format(start=START, rows="".join(rows), end=END, detail_note=detail_note,
             health=render_health(requests, collection or {}, warning))


def render_health(requests: list[dict], collection: dict, warning: str) -> str:
    lines = []
    mode = collection.get("mode")
    codex = [r for r in requests if r.get("client") == CLIENT_CODEX]
    if codex:
        main = [r for r in codex if r.get("agent_kind") != "subagent" and r.get("agent_type") != "guardian"]
        sub = [r for r in codex if r.get("agent_kind") == "subagent" and r.get("agent_type") != "guardian"]
        guardian = [r for r in codex if r.get("agent_type") == "guardian"]
        def count(rows):
            return sum(as_int((r.get("usage") or {}).get("total_tokens")) for r in rows)
        approvals = f"guardian approvals {len(guardian)} model requests / {count(guardian):,} tokens; " if guardian else ""
        lines.append(f"> Observed Codex usage: main session {len(main)} model requests / {count(main):,} tokens; "
                     f"subagents {len(sub)} model requests / {count(sub):,} tokens; {approvals}total {len(codex)} model requests / {count(codex):,} tokens.")
    status_labels = {"ok": "collected snapshot", "partial": "partial data", "missing": "missing log",
                     "unsupported": "legacy cumulative logs unsupported", "pending": "waiting for persisted usage"}
    sessions = (collection.get("codex") or {}).get("sessions", {})
    for session, health in sessions.items():
        label = status_labels.get(health.get("status"), "unknown collection status")
        sources = ", ".join(f'{x.get("thread_id", "?")}: {status_labels.get(x.get("status"), "unknown")}'
                           for x in health.get("sources", []))
        lines.append(f"> Codex collection status: {label} (root session {session}, as of {health.get('as_of', 'unknown')}).")
        if sources:
            lines.append("> Thread status: " + sources + ".")
        discovery = health.get("guardian_discovery", {})
        if discovery.get("status") != "ok":
            lines.append("> Guardian discovery is incomplete or unverified; the snapshot may omit internal approval usage.")
    if not sessions and mode != "offline":
        lines.append("> Codex collection status: not registered; usage cannot be assumed complete or zero.")
    if warning:
        lines.append("> Collection note: " + warning)
    if not requests:
        lines.append("> No usage records collected; this does not mean complete zero usage.")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Zero-Hook Offline Scanners (CodeBuddy IDE/CLI, Codex, Claude Code)
# ---------------------------------------------------------------------------

_CB_IDE_DATA_ROOTS = (
    "Library/Application Support/CodeBuddyExtension/Data",
    ".config/CodeBuddyExtension/Data",
    "AppData/Roaming/CodeBuddyExtension/Data",
)


def _parse_iso_ms(raw: Any) -> int:
    if isinstance(raw, (int, float)):
        val = int(raw)
        return val if val > 10**12 else val * 1000
    if isinstance(raw, str) and raw.strip():
        text = raw.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            return int(datetime.fromisoformat(text).timestamp() * 1000)
        except ValueError:
            try:
                return int(datetime.strptime(text, "%Y-%m-%d %H:%M:%S").timestamp() * 1000)
            except ValueError:
                return 0
    return 0


def _normalize_offline_usage(raw: dict) -> dict:
    if not isinstance(raw, dict):
        return {
            "input_tokens": 0, "uncached_input_tokens": 0,
            "cache_read_tokens": 0, "cache_write_tokens": 0,
            "output_tokens": 0, "reasoning_output_tokens": 0,
            "total_tokens": 0, "credit": 0.0,
        }
    cache_read = as_int(
        raw.get("cache_read_tokens")
        or raw.get("cached_input_tokens")
        or raw.get("cache_read_input_tokens")
        or raw.get("cacheTokens")
    )
    cache_write = as_int(
        raw.get("cache_write_tokens")
        or raw.get("cache_write_input_tokens")
        or raw.get("cache_creation_input_tokens")
        or raw.get("cachedWriteTokens")
    )
    out = as_int(raw.get("output_tokens") or raw.get("outputTokens"))
    reasoning = as_int(raw.get("reasoning_output_tokens") or raw.get("reasoningTokens"))
    if "uncached_input_tokens" in raw and "input_tokens" not in raw:
        uncached = as_int(raw.get("uncached_input_tokens"))
        inp = uncached + cache_read + cache_write
    else:
        inp = as_int(raw.get("input_tokens") or raw.get("inputTokens"))
        uncached = as_int(raw.get("cachedMissTokens")) or max(0, inp - cache_read - cache_write)
    total = as_int(raw.get("total_tokens") or raw.get("totalTokens")) or (inp + out)
    credit = as_float(raw.get("credit"))
    return {
        "input_tokens": inp,
        "uncached_input_tokens": uncached,
        "cache_read_tokens": cache_read,
        "cache_write_tokens": cache_write,
        "output_tokens": out,
        "reasoning_output_tokens": reasoning,
        "total_tokens": total,
        "credit": credit,
    }


def parse_task_window_ms(overview: Path, since_arg: str = "", until_arg: str = "") -> tuple[int, int]:
    now_ms = int(time.time() * 1000)
    text = overview.read_text(encoding="utf-8")
    opened = re.search(r"(?m)^<!-- wally:token-opened-at: ([^\n]+?) -->$", text)
    if not opened:
        opened = re.search(r"(?m)^\|\s*01\s*\|\s*Clarify\s*\|\s*([^|\n]+)", text)
    start_ms = _parse_iso_ms(opened.group(1).strip()) if opened else 0
    if not start_ms:
        raise ValueError("Task opening time is missing or invalid in 00-overview.md.")
    since_ms = _parse_iso_ms(since_arg) if since_arg else start_ms
    until_ms = _parse_iso_ms(until_arg) if until_arg else now_ms
    start_ms, end_ms = max(start_ms, since_ms), min(until_ms, now_ms)
    if not since_ms or not until_ms or start_ms > end_ms:
        raise ValueError("Invalid token report time window.")
    return start_ms, end_ms


def _clean_prompt_text(text: str) -> str:
    if not text:
        return ""
    m = re.search(r"<user_query>\s*(.*?)\s*</user_query>", text, re.DOTALL)
    if m:
        return m.group(1).strip()
    cleaned = re.sub(r"<system-reminder\b.*?</system-reminder>", "", text, flags=re.DOTALL).strip()
    return cleaned or text.strip()


def _extract_content_text(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and item.get("type") in ("text", "input_text") and item.get("text"):
                parts.append(str(item["text"]))
            elif isinstance(item, str) and item.strip():
                parts.append(item.strip())
        return "\n".join(parts).strip()
    return ""


def _repo_path_variants(repo: Path) -> set[str]:
    variants = {str(repo), str(repo.resolve())}
    for v in list(variants):
        if v.startswith("/private/tmp/"):
            variants.add(v[len("/private"):])
        elif v.startswith("/tmp/"):
            variants.add("/private" + v)
    return {v.rstrip("/") for v in variants if v}


def _project_slugs(variants: set[str]) -> set[str]:
    slugs = {p.replace("/", "-") for p in variants}
    slugs.update(re.sub(r"[^A-Za-z0-9-]", "-", p) for p in variants)
    return slugs | {slug.lstrip("-") for slug in slugs}


def scan_codebuddy_offline(repo: Path, branch: str, start_ms: int, end_ms: int) -> list[dict]:
    records: list[dict] = []
    variants = _repo_path_variants(repo)
    hashes = {hashlib.md5(v.encode("utf-8")).hexdigest() for v in variants}

    # 1. CodeBuddy IDE: history/<md5(repo_path)>/<session_id>/index.json
    home = _client_home()
    roots = [home / rel for rel in _CB_IDE_DATA_ROOTS]
    env_dir = os.environ.get("CODEBUDDY_EXTENSION_DATA")
    if env_dir:
        roots.append(Path(env_dir))
    for root in roots:
        if not root.is_dir():
            continue
        for ws_hash in hashes:
            for idx_path in root.glob(f"*/CodeBuddyIDE/*/history/{ws_hash}/*/index.json"):
                try:
                    if idx_path.stat().st_mtime * 1000 < start_ms - 3600_000:
                        continue
                    data = json.loads(idx_path.read_text(encoding="utf-8", errors="replace"))
                except (OSError, ValueError):
                    continue
                if not isinstance(data, dict) or not isinstance(data.get("requests"), list):
                    continue
                session_id = idx_path.parent.name
                meta_map = {
                    m["id"]: m for m in (data.get("messages") or [])
                    if isinstance(m, dict) and m.get("id")
                }
                msg_cache: dict[str, dict] = {}

                def _read_msg(mid: str, sdir: Path = idx_path.parent, msg_cache: dict[str, dict] = msg_cache) -> dict:
                    if mid not in msg_cache:
                        try:
                            val = json.loads((sdir / "messages" / f"{mid}.json").read_text(encoding="utf-8", errors="replace"))
                            msg_cache[mid] = val if isinstance(val, dict) else {}
                        except (OSError, ValueError):
                            msg_cache[mid] = {}
                    return msg_cache[mid]

                for req in data["requests"]:
                    if not isinstance(req, dict) or not req.get("id") or not isinstance(req.get("usage"), dict):
                        continue
                    ts = _parse_iso_ms(req.get("startedAt"))
                    if ts and (ts < start_ms or ts > end_ms):
                        continue
                    usage = _normalize_offline_usage(req["usage"])
                    if usage["total_tokens"] <= 0:
                        continue
                    refs = req.get("messages") or []
                    prompt, model = "", "unknown"
                    for mid in reversed(list(refs)):
                        role = meta_map.get(mid, {}).get("role")
                        if role == "user" and not prompt:
                            mobj = _read_msg(mid)
                            raw_body = mobj.get("message")
                            body = json.loads(raw_body) if isinstance(raw_body, str) else (raw_body if isinstance(raw_body, dict) else {})
                            prompt = _clean_prompt_text(_extract_content_text(body.get("content")))[:500]
                        elif role == "assistant" and model == "unknown":
                            mobj = _read_msg(mid)
                            try:
                                extra = json.loads(mobj.get("extra") or "{}")
                            except ValueError:
                                extra = {}
                            if isinstance(extra, dict):
                                model = str(extra.get("modelName") or extra.get("modelId") or "unknown")
                    records.append({
                        "request_id": str(req["id"]),
                        "session_id": session_id,
                        "branch": branch,
                        "client": CLIENT_CODEBUDDY,
                        "source": "ide_index",
                        "transcript_path": str(idx_path),
                        "started_at": ts,
                        "prompt": prompt,
                        "model": model,
                        "usage": usage,
                    })

    # 2. CodeBuddy CLI: ~/.codebuddy/projects/<dashed-repo-path>/*.jsonl
    cli_root = home / ".codebuddy" / "projects"
    if cli_root.is_dir():
        slugs = _project_slugs(variants)
        for slug in slugs:
            proj_dir = cli_root / slug
            if not proj_dir.is_dir():
                continue
            for jpath in proj_dir.glob("*.jsonl"):
                try:
                    if jpath.stat().st_mtime * 1000 < start_ms - 3600_000:
                        continue
                    msgs = []
                    for ln in jpath.read_text(encoding="utf-8", errors="replace").splitlines():
                        try:
                            obj = json.loads(ln)
                            if isinstance(obj, dict):
                                msgs.append(obj)
                        except ValueError:
                            continue
                except OSError:
                    continue
                by_id = {m["id"]: m for m in msgs if m.get("id")}
                for m in msgs:
                    if m.get("role") != "assistant" or not m.get("id"):
                        continue
                    ts = _parse_iso_ms(m.get("timestamp") or m.get("createdAt"))
                    if ts and (ts < start_ms or ts > end_ms):
                        continue
                    usage = {}
                    provider = m.get("providerData") if isinstance(m.get("providerData"), dict) else {}
                    raw_u = provider.get("rawUsage") if isinstance(provider.get("rawUsage"), dict) else {}
                    for container, key in ((provider, "usage"), (provider, "rawUsage"), (m.get("message"), "usage")):
                        if isinstance(container, dict) and isinstance(container.get(key), dict):
                            u = _normalize_offline_usage(container[key])
                            if u["total_tokens"] > 0:
                                if not u["credit"] and raw_u:
                                    u["credit"] = as_float(raw_u.get("credit"))
                                usage = u
                                break
                    if not usage:
                        continue
                    prompt = ""
                    seen: set[str] = set()
                    node = by_id.get(str(m.get("parentId") or ""))
                    while isinstance(node, dict) and str(node.get("id") or "") not in seen:
                        seen.add(str(node.get("id") or ""))
                        if node.get("role") == "user":
                            prompt = _clean_prompt_text(_extract_content_text(node.get("content")))[:500]
                            break
                        node = by_id.get(str(node.get("parentId") or ""))
                    records.append({
                        "request_id": str(m["id"]),
                        "session_id": jpath.stem,
                        "branch": branch,
                        "client": CLIENT_CODEBUDDY,
                        "source": "cli_jsonl",
                        "transcript_path": str(jpath),
                        "started_at": ts,
                        "prompt": prompt,
                        "model": str(m.get("model") or provider.get("model") or "unknown"),
                        "usage": usage,
                    })
    return records


def codex_opening_time(repo: Path, opened_at: datetime) -> datetime:
    """Find the still-active root turn if Codex supplied its current thread."""
    thread_id = os.environ.get("CODEX_THREAD_ID", "").strip()
    if not thread_id:
        return opened_at
    home = Path(os.environ.get("CODEX_HOME") or _client_home() / ".codex")
    for path in _accessible_logs(home / "sessions", "**/rollout-*.jsonl"):
        if not path.stem.endswith("-" + thread_id):
            continue
        active = None
        try:
            with path.open(encoding="utf-8") as fh:
                meta = json.loads(fh.readline()).get("payload", {})
                if (meta.get("id") != thread_id
                        or not (_repo_path_variants(Path(meta.get("cwd") or "/")) & _repo_path_variants(repo))):
                    continue
                for line in fh:
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if row.get("type") != "event_msg":
                        continue
                    event = row.get("payload") or {}
                    if event.get("type") == "task_started":
                        stamp = _parse_iso_ms(row.get("timestamp"))
                        active = datetime.fromtimestamp(stamp / 1000).astimezone() if stamp else None
                    elif event.get("type") in ("task_complete", "turn_aborted"):
                        active = None
        except (OSError, ValueError, AttributeError):
            continue
        if active and active <= opened_at:
            return active
    return opened_at


def scan_codex_offline(repo: Path, branch: str, start_ms: int, end_ms: int) -> list[dict]:
    records: list[dict] = []
    variants = _repo_path_variants(repo)
    codex_home = Path(os.environ.get("CODEX_HOME") or _client_home() / ".codex")
    if not codex_home.is_dir():
        return records
    for folder in (codex_home / "sessions", codex_home / "archived_sessions"):
        if not folder.is_dir():
            continue
        for jpath in folder.glob("**/*.jsonl"):
            try:
                if jpath.stat().st_mtime * 1000 < start_ms - 3600_000:
                    continue
                with jpath.open("r", encoding="utf-8", errors="replace") as fh:
                    first_line = fh.readline()
                    if not first_line:
                        continue
                    meta_row = json.loads(first_line)
                    if meta_row.get("type") != "session_meta" or not isinstance(meta_row.get("payload"), dict):
                        continue
                    meta = meta_row["payload"]
                    cwd = str(meta.get("cwd") or "").rstrip("/")
                    if not cwd:
                        continue
                    cwd_variants = _repo_path_variants(Path(cwd))
                    if not (cwd_variants & variants):
                        continue
                    lines = fh.read().splitlines()
            except (OSError, ValueError):
                continue

            source = meta.get("source")
            sub = source.get("subagent", {}) if isinstance(source, dict) else {}
            spawn = sub.get("thread_spawn", {}) if isinstance(sub, dict) else {}
            thread_id = str(meta.get("id") or "")
            session_id = str(meta.get("session_id") or thread_id)
            parent_tid = str(meta.get("parent_thread_id") or spawn.get("parent_thread_id") or "")
            agent_type = "guardian" if sub.get("other") == "guardian" else ""
            contexts: dict[str, dict] = {}
            cur_turn = ""
            for ln in lines:
                if not ln.strip():
                    continue
                try:
                    row = json.loads(ln)
                except ValueError:
                    continue
                if not isinstance(row, dict) or not isinstance(row.get("payload"), dict):
                    continue
                kind = row.get("type")
                payload = row["payload"]
                if kind == "turn_context":
                    cur_turn = str(payload.get("turn_id") or "")
                    ctx = contexts.setdefault(cur_turn, {})
                    ctx["model"] = str(payload.get("model") or "unknown")
                    ctx["root_turn_id"] = str(payload.get("root_turn_id") or cur_turn)
                elif kind == "event_msg" and payload.get("type") == "task_started":
                    cur_turn = str(payload.get("turn_id") or "")
                elif kind == "event_msg" and payload.get("type") == "item_completed":
                    item = payload.get("item") or {}
                    if item.get("type") == "UserMessage" and agent_type != "guardian":
                        t_id = str(payload.get("turn_id") or cur_turn)
                        contexts.setdefault(t_id, {})["prompt"] = _extract_content_text(item.get("content"))[:500]
                elif kind == "response_item" and agent_type != "guardian":
                    if payload.get("type") == "message" and payload.get("role") == "user":
                        contexts.setdefault(cur_turn, {})["prompt"] = _extract_content_text(payload.get("content"))[:500]
                elif kind == "token_usage_record":
                    if thread_id and payload.get("thread_id") and payload.get("thread_id") != thread_id:
                        continue
                    resp_id = str(payload.get("response_id") or "")
                    turn_id = str(payload.get("turn_id") or cur_turn)
                    root_turn = str(payload.get("root_turn_id") or turn_id)
                    if not resp_id:
                        continue
                    ts = _parse_iso_ms(row.get("timestamp"))
                    if ts and (ts < start_ms or ts > end_ms):
                        continue
                    usage = _normalize_offline_usage(payload.get("usage") or {})
                    if usage["total_tokens"] <= 0:
                        continue
                    ctx = contexts.get(turn_id, {})
                    records.append({
                        "request_id": "codex:" + resp_id,
                        "client": CLIENT_CODEX,
                        "source": "codex_rollout",
                        "session_id": session_id,
                        "branch": branch,
                        "thread_id": thread_id,
                        "turn_id": turn_id,
                        "root_turn_id": root_turn,
                        "parent_thread_id": parent_tid,
                        "agent_kind": "subagent" if parent_tid else "main",
                        **({"agent_type": "guardian"} if agent_type == "guardian" else {}),
                        "transcript_path": str(jpath),
                        "started_at": ts,
                        "prompt": ctx.get("prompt", ""),
                        "model": ctx.get("model", "unknown"),
                        "usage": usage,
                    })
    return records


def scan_claude_offline(repo: Path, branch: str, start_ms: int, end_ms: int) -> list[dict]:
    records: list[dict] = []
    variants = _repo_path_variants(repo)
    roots = [_client_home() / ".claude" / "projects"]
    env_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    if env_dir:
        roots.append(Path(env_dir) / "projects")
    slugs = _project_slugs(variants)
    for root in roots:
        if not root.is_dir():
            continue
        for slug in slugs:
            proj_dir = root / slug
            if not proj_dir.is_dir():
                continue
            for jpath in proj_dir.glob("*.jsonl"):
                try:
                    if jpath.stat().st_mtime * 1000 < start_ms - 3600_000:
                        continue
                    lines = jpath.read_text(encoding="utf-8", errors="replace").splitlines()
                except OSError:
                    continue
                last_prompt = ""
                by_req: dict[str, dict] = {}
                for idx, ln in enumerate(lines):
                    if not ln.strip():
                        continue
                    try:
                        entry = json.loads(ln)
                    except ValueError:
                        continue
                    if not isinstance(entry, dict):
                        continue
                    msg = entry.get("message") if isinstance(entry.get("message"), dict) else {}
                    role = str(msg.get("role") or entry.get("type") or "").strip()
                    if role == "user" and not entry.get("isMeta"):
                        txt = _extract_content_text(msg.get("content") if msg else entry.get("content"))
                        if txt:
                            last_prompt = txt[:500]
                        continue
                    raw_usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else None
                    if not raw_usage:
                        continue
                    entry_branch = str(entry.get("gitBranch") or "").strip()
                    if entry_branch and branch and entry_branch != branch:
                        continue
                    ts = _parse_iso_ms(entry.get("timestamp"))
                    if ts and (ts < start_ms or ts > end_ms):
                        continue
                    req_id = str(entry.get("requestId") or msg.get("id") or entry.get("uuid") or f"claude-{jpath.stem}-{idx}").strip()
                    usage = _normalize_offline_usage({
                        "uncached_input_tokens": raw_usage.get("input_tokens"),
                        "cache_read_input_tokens": raw_usage.get("cache_read_input_tokens"),
                        "cache_creation_input_tokens": raw_usage.get("cache_creation_input_tokens"),
                        "output_tokens": raw_usage.get("output_tokens"),
                    })
                    if usage["total_tokens"] <= 0:
                        continue
                    by_req[req_id] = {
                        "request_id": req_id,
                        "session_id": str(entry.get("sessionId") or jpath.stem),
                        "branch": branch,
                        "client": CLIENT_CLAUDE,
                        "source": "claude_offline",
                        "transcript_path": str(jpath),
                        "started_at": ts,
                        "prompt": last_prompt,
                        "model": str(msg.get("model") or "unknown"),
                        "usage": usage,
                    }
                records.extend(by_req.values())
    return records


def _antigravity_app_dirs() -> list[Path]:
    names = ("antigravity", "antigravity-cli", "antigravity-ide")
    candidates = [_client_home() / ".gemini" / name for name in names]
    for key in ("ANTIGRAVITY_APP_DATA_DIR", "GEMINI_ANTIGRAVITY_DIR"):
        if os.environ.get(key):
            candidates.append(Path(os.environ[key]).expanduser())
    return candidates


def _antigravity_workspace_conversations(app_dir: Path, variants: set[str]) -> set[str]:
    """Resolve Antigravity conversation IDs strictly owned by the target workspace."""
    db_path = app_dir / "conversation_summaries.db"
    conn = None
    try:
        if not db_path.is_file():
            return set()
        try:
            conn = sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=0.3)
        except sqlite3.Error:
            conn = sqlite3.connect(db_path.as_uri() + "?mode=ro&immutable=1", uri=True, timeout=0.3)
        rows = conn.execute(
            "SELECT conversation_id, workspace_uris, parent_conversation_id FROM conversation_summaries"
        ).fetchall()
    except (sqlite3.Error, OSError):
        return set()
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    matched: set[str] = set()
    parents: dict[str, str] = {}
    for conv_id, raw_uris, parent_id in rows:
        cid = str(conv_id or "").strip()
        if not cid:
            continue
        if parent_id:
            parents[cid] = str(parent_id).strip()
        if not raw_uris:
            continue
        try:
            uris = json.loads(raw_uris) if isinstance(raw_uris, str) else raw_uris
        except ValueError:
            continue
        if not isinstance(uris, list):
            continue
        for uri in uris:
            if not isinstance(uri, str):
                continue
            path_str = unquote(uri)
            if path_str.startswith("file://"):
                path_str = path_str[len("file://"):]
            if path_str and (_repo_path_variants(Path(path_str)) & variants):
                matched.add(cid)
                break

    # Include direct/nested subagent conversations belonging to a matched parent conversation.
    changed = True
    while changed:
        changed = False
        for cid, pid in parents.items():
            if pid in matched and cid not in matched:
                matched.add(cid)
                changed = True
    return matched


def scan_antigravity_offline(repo: Path, branch: str, start_ms: int, end_ms: int) -> list[dict]:
    """Scan Antigravity local transcripts strictly bound to the target workspace."""
    records: list[dict] = []
    variants = _repo_path_variants(repo)
    app_dirs = _antigravity_app_dirs()
    seen_dirs: set[str] = set()
    for app_dir in app_dirs:
        key = str(app_dir)
        brain_root = app_dir / "brain"
        if key in seen_dirs:
            continue
        seen_dirs.add(key)
        owned_convs = _antigravity_workspace_conversations(app_dir, variants)
        if not owned_convs:
            continue
        for conv_id in sorted(owned_convs):
            tpath = brain_root / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
            try:
                if tpath.stat().st_mtime * 1000 < start_ms - 3600_000:
                    continue
                raw_text = tpath.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            last_prompt = ""
            for ln in raw_text.splitlines():
                if not ln.strip():
                    continue
                try:
                    entry = json.loads(ln)
                except ValueError:
                    continue
                if not isinstance(entry, dict):
                    continue
                etype = str(entry.get("type") or "")
                if etype == "USER_INPUT":
                    content = str(entry.get("content") or "")
                    m = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", content, re.DOTALL)
                    prompt = m.group(1).strip() if m else content.strip()
                    if prompt:
                        last_prompt = prompt[:500]
                    continue
                if etype != "PLANNER_RESPONSE":
                    continue
                ts = _parse_iso_ms(entry.get("created_at"))
                if ts and (ts < start_ms or ts > end_ms):
                    continue
                usage = _normalize_offline_usage({
                    "uncached_input_tokens": entry.get("input_tokens"),
                    "cache_read_tokens": entry.get("cache_read_tokens"),
                    "cache_write_tokens": entry.get("cache_write_tokens"),
                    "output_tokens": entry.get("output_tokens"),
                })
                if usage["total_tokens"] <= 0:
                    continue
                step_idx = entry.get("step_index")
                req_id = f"antigravity:{conv_id}:{step_idx}"
                records.append({
                    "request_id": req_id,
                    "session_id": conv_id,
                    "branch": branch,
                    "client": CLIENT_ANTIGRAVITY,
                    "source": "antigravity_transcript",
                    "transcript_path": str(tpath),
                    "started_at": ts,
                    "prompt": last_prompt,
                    "model": str(entry.get("model") or "unknown"),
                    "usage": usage,
                })
    return records


def _client_home() -> Path:
    configured = os.environ.get("WALLY_CLIENT_HOME")
    return Path(configured).expanduser() if configured else Path.home()


# Retain read/uninstall compatibility for separately provisioned legacy hooks.
_CURSOR_GLOBAL_USAGE_LOG = _client_home() / ".wally" / "wally-init" / "cursor_usage.jsonl"
_CURSOR_HOOK_MARKER = "cursor_token_hook.py"


def _cursor_global_usage_log() -> Path:
    return _client_home() / ".wally" / "wally-init" / "cursor_usage.jsonl"


def _cursor_prompts_dir() -> Path:
    return _client_home() / ".wally" / "wally-init" / "cursor_prompts"


def _record_in_window(rec: dict, start_ms: int, end_ms: int) -> bool:
    """True when a record's [started_at, finished_at] interval overlaps [start_ms, end_ms]."""
    ts = as_int(rec.get("started_at"))
    if ts <= 0:
        return False
    fin = as_int(rec.get("finished_at"))
    end_ts = max(ts, fin) if fin > 0 else ts
    return ts <= end_ms and end_ts >= start_ms


def uninstall_global_cursor_hook() -> bool:
    """Remove Wally's user-level Cursor hook entries from ~/.cursor/hooks.json."""
    cfg_path = _client_home() / ".cursor" / "hooks.json"
    if not cfg_path.is_file():
        return False
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        if not isinstance(cfg, dict) or not isinstance(cfg.get("hooks"), dict):
            return False
    except (OSError, ValueError):
        return False
    changed = False
    for event in ("beforeSubmitPrompt", "afterAgentResponse", "stop"):
        bucket = cfg["hooks"].get(event)
        if not isinstance(bucket, list):
            continue
        kept = [
            e for e in bucket
            if not (isinstance(e, dict) and _CURSOR_HOOK_MARKER in str(e.get("command") or ""))
        ]
        if len(kept) != len(bucket):
            cfg["hooks"][event] = kept
            changed = True
    if changed:
        tmp = cfg_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(cfg_path)
    return changed


def scan_cursor_global_offline(repo: Path, branch: str, start_ms: int, end_ms: int) -> list[dict]:
    """Read user-level ~/.wally/wally-init/cursor_usage.jsonl and max-merge by generation_id."""
    usage_log = _cursor_global_usage_log()
    if not usage_log.is_file():
        return []
    variants = _repo_path_variants(repo)
    merged: dict[str, dict] = {}
    try:
        lines = usage_log.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    for ln in lines:
        if not ln.strip():
            continue
        try:
            rec = json.loads(ln)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        repo_root = str(rec.get("repo_root") or "").rstrip("/")
        if not repo_root or not (_repo_path_variants(Path(repo_root)) & variants):
            continue
        ts = _parse_iso_ms(rec.get("started_at"))
        fin = _parse_iso_ms(rec.get("finished_at"))
        end_ts = max(ts, fin) if fin > 0 else ts
        if ts <= 0 or ts > end_ms or end_ts < start_ms or (rec.get("branch") and rec["branch"] != branch):
            continue
        rid = str(rec.get("request_id") or "").strip()
        usage = _normalize_offline_usage(rec.get("usage") or {})
        if not rid or usage["total_tokens"] <= 0:
            continue
        prev = merged.get(rid)
        if prev is None:
            item = {
                "request_id": rid,
                "session_id": str(rec.get("session_id") or ""),
                "branch": str(rec.get("branch") or branch),
                "client": CLIENT_CURSOR,
                "source": "cursor_global_hook",
                "started_at": ts,
                "prompt": str(rec.get("prompt") or ""),
                "model": str(rec.get("model") or "unknown"),
                "usage": usage,
            }
            if fin > 0:
                item["finished_at"] = fin
            merged[rid] = item
        else:
            pu = prev["usage"]
            for k in ("input_tokens", "uncached_input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens", "total_tokens"):
                pu[k] = max(as_int(pu.get(k)), as_int(usage.get(k)))
            if fin > 0:
                prev["finished_at"] = max(as_int(prev.get("finished_at")), fin)
            if not prev.get("prompt") and rec.get("prompt"):
                prev["prompt"] = str(rec["prompt"])
            if prev.get("model") == "unknown" and rec.get("model"):
                prev["model"] = str(rec["model"])
    return list(merged.values())


def scan_cursor_usage_export(path: Path, session_id: str, branch: str) -> list[dict]:
    """Read an explicitly supplied Cursor Admin API usage export without credentials."""
    payload = json.loads(path.read_text(encoding="utf-8"))
    events = payload.get("usageEvents") if isinstance(payload, dict) else None
    if not isinstance(events, list):
        raise ValueError("Cursor usage export must contain a usageEvents array.")
    records = []
    for event in events:
        if not isinstance(event, dict) or event.get("conversationId") != session_id:
            continue
        raw = event.get("tokenUsage")
        if not isinstance(raw, dict):
            continue
        timestamp = event.get("timestamp")
        started_at = _parse_iso_ms(int(timestamp) if str(timestamp).isdigit() else timestamp)
        usage = _normalize_offline_usage({
            "uncached_input_tokens": raw.get("inputTokens"),
            "output_tokens": raw.get("outputTokens"),
            "cache_read_tokens": raw.get("cacheReadTokens"),
            "cache_write_tokens": raw.get("cacheWriteTokens"),
        })
        if not started_at or not usage["total_tokens"]:
            continue
        model = str(event.get("model") or "unknown")
        identity = [session_id, started_at, model, usage]
        request_id = event.get("id") or hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
        records.append({"request_id": "cursor-export:" + str(request_id), "session_id": session_id,
                        "branch": branch, "client": CLIENT_CURSOR, "source": "cursor_usage_export",
                        "started_at": started_at, "model": model, "usage": usage})
    return records


def scan_cursor_cli_log(path: Path, repo: Path, session_id: str, branch: str) -> list[dict]:
    """Read completed Cursor CLI stream-json turns for this workspace and session."""
    records = []
    variants = _repo_path_variants(repo)
    selected = False
    observed_at = 0
    model = "unknown"
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            if row.get("type") == "system" and row.get("subtype") == "init":
                cwd = row.get("cwd")
                selected = bool(row.get("session_id") == session_id and isinstance(cwd, str)
                                and cwd and _repo_path_variants(Path(cwd)) & variants)
                observed_at = 0
                model = str(row.get("model") or "unknown")
            if not selected or row.get("session_id") != session_id:
                continue
            observed_at = max(observed_at, _parse_iso_ms(row.get("timestamp_ms")))
            if row.get("type") != "result":
                continue
            raw = row.get("usage")
            request_id = row.get("request_id")
            if observed_at and request_id and isinstance(raw, dict):
                usage = _normalize_offline_usage({
                    "uncached_input_tokens": raw.get("inputTokens"),
                    "output_tokens": raw.get("outputTokens"),
                    "cache_read_tokens": raw.get("cacheReadTokens"),
                    "cache_write_tokens": raw.get("cacheWriteTokens"),
                    "reasoning_output_tokens": raw.get("reasoningTokens"),
                })
                if usage["total_tokens"]:
                    records.append({"request_id": "cursor-cli:" + str(request_id),
                                    "session_id": session_id, "branch": branch,
                                    "client": CLIENT_CURSOR, "source": "cursor_cli_log",
                                    "started_at": observed_at, "model": model, "usage": usage})
            observed_at = 0
    return records


SCANNERS = {
    CLIENT_CODEBUDDY: ("CodeBuddy", scan_codebuddy_offline, "CODEBUDDY_SESSION_ID"),
    CLIENT_CODEX: ("Codex", scan_codex_offline, "CODEX_THREAD_ID"),
    CLIENT_CLAUDE: ("Claude Code", scan_claude_offline, "CLAUDE_SESSION_ID"),
    CLIENT_ANTIGRAVITY: ("Antigravity", scan_antigravity_offline, "ANTIGRAVITY_CONVERSATION_ID"),
    CLIENT_CURSOR: ("Cursor", scan_cursor_global_offline, "CURSOR_CONVERSATION_ID"),
}


def _accessible_logs(root: Path, pattern: str):
    """Skip locations outside the current client's sandbox."""
    try:
        yield from root.glob(pattern)
    except PermissionError:
        return


def _local_conversation_files(repo: Path):
    """Yield workspace-owned (client, session ID, log file) candidates."""
    home = _client_home()
    variants = _repo_path_variants(repo)
    slugs = _project_slugs(variants)
    claude_config = Path(os.environ.get("CLAUDE_CONFIG_DIR") or home / ".claude").expanduser()
    for slug in slugs:
        for path in _accessible_logs(claude_config / "projects" / slug, "*.jsonl"):
            yield CLIENT_CLAUDE, path.stem, path
        for path in _accessible_logs(home / ".codebuddy" / "projects" / slug, "*.jsonl"):
            yield CLIENT_CODEBUDDY, path.stem, path
        for path in _accessible_logs(home / ".cursor" / "projects" / slug / "agent-transcripts", "*/*.jsonl"):
            if path.stem == path.parent.name:
                yield CLIENT_CURSOR, path.stem, path
    codebuddy_roots = [home / rel for rel in _CB_IDE_DATA_ROOTS]
    if os.environ.get("CODEBUDDY_EXTENSION_DATA"):
        codebuddy_roots.append(Path(os.environ["CODEBUDDY_EXTENSION_DATA"]))
    for root in codebuddy_roots:
        for variant in variants:
            workspace_hash = hashlib.md5(variant.encode("utf-8")).hexdigest()
            for path in _accessible_logs(root, f"*/CodeBuddyIDE/*/history/{workspace_hash}/*/messages/*.json"):
                yield CLIENT_CODEBUDDY, path.parent.parent.name, path
    for app_dir in _antigravity_app_dirs():
        for session in _antigravity_workspace_conversations(app_dir, variants):
            path = app_dir / "brain" / session / ".system_generated" / "logs" / "transcript.jsonl"
            yield CLIENT_ANTIGRAVITY, session, path


def _cursor_prompt_opening_ms(session_id: str, created_ms: int) -> int:
    """Recover the active Cursor turn's beforeSubmitPrompt timestamp for a session."""
    if not session_id or created_ms <= 0:
        return 0
    prompts_dir = _cursor_prompts_dir()
    if not prompts_dir.is_dir():
        return 0
    prompts: list[tuple[int, str]] = []
    for ppath in _accessible_logs(prompts_dir, "*.json"):
        try:
            data = json.loads(ppath.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or str(data.get("conversation_id") or "").strip() != session_id:
            continue
        started = _parse_iso_ms(data.get("started_at"))
        if 0 < started <= created_ms:
            prompts.append((started, ppath.stem))
    if not prompts:
        return 0
    flushed: dict[str, int] = {}
    usage_log = _cursor_global_usage_log()
    if usage_log.is_file():
        try:
            for ln in usage_log.read_text(encoding="utf-8", errors="replace").splitlines():
                if not ln.strip():
                    continue
                try:
                    rec = json.loads(ln)
                except ValueError:
                    continue
                if isinstance(rec, dict) and str(rec.get("session_id") or "") == session_id:
                    rid = str(rec.get("request_id") or "").strip()
                    if rid:
                        fin = _parse_iso_ms(rec.get("finished_at"))
                        flushed[rid] = max(flushed.get(rid, 0), fin)
        except OSError:
            pass
    prompts.sort(key=lambda pair: pair[0], reverse=True)
    for started, gen_id in prompts:
        if gen_id not in flushed:
            return started
    latest_started, latest_gen = prompts[0]
    latest_fin = flushed.get(latest_gen, 0)
    if latest_fin >= created_ms or (latest_fin == 0 and latest_started >= created_ms - 120_000):
        return latest_started
    return 0


def _codebuddy_ide_turn_time(path: Path, limit_ms: int = 0) -> int:
    """Recover the opening user/request timestamp from a CodeBuddy IDE session's index.json."""
    if path.name == "index.json":
        idx_path = path
        target_mid = ""
    else:
        idx_path = path.parent.parent / "index.json"
        target_mid = path.stem
    if not idx_path.is_file():
        return 0
    try:
        data = json.loads(idx_path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return 0
    if not isinstance(data, dict):
        return 0
    messages = [m for m in (data.get("messages") or []) if isinstance(m, dict) and m.get("id")]
    requests = [r for r in (data.get("requests") or []) if isinstance(r, dict)]

    def _msg_ts(entry: dict) -> int:
        ts = _parse_iso_ms(entry.get("createdAt") or entry.get("timestamp") or entry.get("created_at"))
        if ts:
            return ts
        mfile = idx_path.parent / "messages" / (str(entry.get("id")) + ".json")
        try:
            mobj = json.loads(mfile.read_text(encoding="utf-8", errors="replace"))
            if isinstance(mobj, dict):
                return _parse_iso_ms(mobj.get("createdAt") or mobj.get("timestamp") or mobj.get("created_at"))
        except (OSError, ValueError):
            pass
        return 0

    if target_mid:
        target_idx = -1
        for i, entry in enumerate(messages):
            if str(entry.get("id")) == target_mid:
                target_idx = i
                break
        user_id = ""
        user_ms = 0
        if target_idx >= 0:
            for j in range(target_idx, -1, -1):
                if str(messages[j].get("role") or "") == "user":
                    user_id = str(messages[j].get("id"))
                    user_ms = _msg_ts(messages[j])
                    break
        req_ms = 0
        for req in requests:
            refs = set(str(x) for x in (req.get("messages") or []))
            if target_mid in refs or (user_id and user_id in refs):
                rts = _parse_iso_ms(req.get("startedAt"))
                if rts and (not req_ms or rts < req_ms):
                    req_ms = rts
        cands = [t for t in (user_ms, req_ms) if t > 0 and (not limit_ms or t <= limit_ms)]
        return min(cands) if cands else 0

    for entry in reversed(messages):
        if str(entry.get("role") or "") == "user":
            ts = _msg_ts(entry)
            if ts > 0 and (not limit_ms or ts <= limit_ms):
                return ts
    best_req = 0
    for req in requests:
        rts = _parse_iso_ms(req.get("startedAt"))
        if rts > 0 and (not limit_ms or rts <= limit_ms):
            best_req = max(best_req, rts)
    return best_req


def _marker_turn_time(recent: bytes, marker: bytes) -> int:
    """Match evidence in one transcript and recover its preceding user timestamp."""
    if marker not in recent:
        return -1
    user_ms = 0
    for line in recent.splitlines():
        try:
            row = json.loads(line)
        except (UnicodeDecodeError, ValueError):
            if marker in line:
                return user_ms
            continue
        if isinstance(row, dict) and not row.get("isMeta") and not row.get("isSidechain"):
            message = row.get("message") if isinstance(row.get("message"), dict) else {}
            role = row.get("role") or message.get("role") or row.get("type")
            content = message.get("content") if message else row.get("content")
            if row.get("type") == "USER_INPUT" or (role == "user" and _extract_content_text(content)):
                user_ms = _parse_iso_ms(row.get("timestamp") or row.get("created_at") or row.get("createdAt"))
        if marker in line:
            return user_ms
    return -1


def _latest_jsonl_user_ms(path: Path, limit_ms: int) -> int:
    """Recover the latest human user-turn timestamp <= limit_ms from a JSONL transcript."""
    try:
        stat = path.stat()
        with path.open("rb") as handle:
            handle.seek(max(0, stat.st_size - 2 * 1024 * 1024))
            chunk = handle.read()
    except OSError:
        return 0
    user_ms = 0
    for line in chunk.splitlines():
        try:
            row = json.loads(line)
        except (UnicodeDecodeError, ValueError):
            continue
        if not isinstance(row, dict) or row.get("isMeta") or row.get("isSidechain"):
            continue
        message = row.get("message") if isinstance(row.get("message"), dict) else {}
        role = row.get("role") or message.get("role") or row.get("type")
        content = message.get("content") if message else row.get("content")
        if row.get("type") == "USER_INPUT" or (role == "user" and _extract_content_text(content)):
            ts = _parse_iso_ms(row.get("timestamp") or row.get("created_at") or row.get("createdAt"))
            if 0 < ts <= limit_ms:
                user_ms = ts
    return user_ms


def _session_opening_ms(client: str, session_id: str, path: Path, limit_ms: int) -> int:
    if client == CLIENT_CURSOR:
        return _cursor_prompt_opening_ms(session_id, limit_ms)
    if client == CLIENT_CODEBUDDY and (path.parent.name == "messages" or path.name == "index.json"):
        idx = path.parent.parent / "index.json" if path.parent.name == "messages" else path
        return _codebuddy_ide_turn_time(idx, limit_ms)
    return _latest_jsonl_user_ms(path, limit_ms)


def opening_turn_time(repo: Path, opened_at: datetime) -> datetime:
    """Recover the active opening-turn timestamp across all supported IDEs without guessing."""
    opened_ms = int(opened_at.timestamp() * 1000)
    opened_sec = opened_at.timestamp()

    # 1. Explicit session environment variable(s), filtered to sessions owned by this repo
    env_hits = [(name, os.environ.get(env, "").strip()) for name, (_, _, env) in SCANNERS.items()]
    present = [(name, val) for name, val in env_hits if val]
    if present:
        resolved: list[datetime] = []
        for client, session_id in present:
            if client == CLIENT_CODEX:
                candidate = codex_opening_time(repo, opened_at)
                if candidate < opened_at:
                    resolved.append(candidate)
            elif client == CLIENT_CURSOR:
                # Require a workspace-owned Cursor transcript before consulting global cursor_prompts
                owned = any(c == CLIENT_CURSOR and sid == session_id for c, sid, _ in _local_conversation_files(repo))
                if owned:
                    ms = _cursor_prompt_opening_ms(session_id, opened_ms)
                    if 0 < ms <= opened_ms:
                        resolved.append(datetime.fromtimestamp(ms / 1000).astimezone())
            else:
                for c, sid, path in _local_conversation_files(repo):
                    if c == client and sid == session_id:
                        ms = _session_opening_ms(client, session_id, path, opened_ms)
                        if 0 < ms <= opened_ms:
                            resolved.append(datetime.fromtimestamp(ms / 1000).astimezone())
                            break
        if len(resolved) == 1:
            return resolved[0]
        if len(resolved) > 1:
            return opened_at

    # 2. No explicit env var: only accept a unique active workspace session modified in the last 120s
    active: dict[tuple[str, str], tuple[float, Path]] = {}
    window_start = opened_sec - 120.0
    window_end = opened_sec + 5.0
    for client, session_id, path in _local_conversation_files(repo):
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        if not (window_start <= mtime <= window_end):
            continue
        key = (client, session_id)
        prev = active.get(key)
        if prev is None or mtime > prev[0]:
            active[key] = (mtime, path)
    # Also consider CodeBuddy IDE index.json directly in case messages/ wasn't touched recently
    home = _client_home()
    variants = _repo_path_variants(repo)
    cb_roots = [home / rel for rel in _CB_IDE_DATA_ROOTS]
    if os.environ.get("CODEBUDDY_EXTENSION_DATA"):
        cb_roots.append(Path(os.environ["CODEBUDDY_EXTENSION_DATA"]))
    for root in cb_roots:
        for variant in variants:
            ws_hash = hashlib.md5(variant.encode("utf-8")).hexdigest()
            for idx_path in _accessible_logs(root, f"*/CodeBuddyIDE/*/history/{ws_hash}/*/index.json"):
                try:
                    mtime = idx_path.stat().st_mtime
                except OSError:
                    continue
                if window_start <= mtime <= window_end:
                    key = (CLIENT_CODEBUDDY, idx_path.parent.name)
                    prev = active.get(key)
                    if prev is None or mtime > prev[0]:
                        active[key] = (mtime, idx_path)

    if len(active) != 1:
        return opened_at
    (client, session_id), (_, path) = next(iter(active.items()))
    turn_ms = _session_opening_ms(client, session_id, path, opened_ms)
    if opened_ms - 7200_000 <= turn_ms <= opened_ms:
        return datetime.fromtimestamp(turn_ms / 1000).astimezone()
    return opened_at


def locate_current_session(repo: Path, marker: str) -> tuple[str, str, int]:
    """Resolve only an exact fresh marker, declining a missing or ambiguous match."""
    if not re.fullmatch(r"[a-f0-9]{32}", marker):
        raise ValueError("Use a fresh 32-character lowercase hexadecimal session marker.")
    target = marker.encode("ascii")
    matches: dict[tuple[str, str], int] = {}
    recent_since = time.time() - 15 * 60
    now_ms = int(time.time() * 1000)
    for client, session, path in _local_conversation_files(repo):
        try:
            stat = path.stat()
            if stat.st_mtime < recent_since:
                continue
            with path.open("rb") as handle:
                handle.seek(max(0, stat.st_size - 2 * 1024 * 1024))
                turn_ms = _marker_turn_time(handle.read(), target)
        except OSError:
            continue
        if turn_ms >= 0:
            if turn_ms == 0:
                if client == CLIENT_CODEBUDDY and path.parent.name == "messages":
                    turn_ms = _codebuddy_ide_turn_time(path, now_ms)
                elif client == CLIENT_CURSOR:
                    turn_ms = _cursor_prompt_opening_ms(session, now_ms)
            key = (client, session)
            matches[key] = max(matches.get(key, 0), turn_ms)
    if len(matches) != 1:
        raise ValueError("Session marker is missing or ambiguous in local transcripts. Retry after the tool result is logged or pass --client and --session-id.")
    (client, session), turn_ms = next(iter(matches.items()))
    return client, session, turn_ms


def current_session(client: str, session_id: str) -> tuple[str, str]:
    if client or session_id:
        if client in SCANNERS and session_id.strip():
            return client, session_id.strip()
        raise ValueError("Provide both --client and --session-id.")
    candidates = [(name, os.environ.get(env, "").strip()) for name, (_, _, env) in SCANNERS.items()]
    present = [(name, value) for name, value in candidates if value]
    if len(present) == 1:
        return present[0]
    raise ValueError("Current conversation is unknown or ambiguous. Pass --client and --session-id.")


def collect_offline_requests(
    repo: Path,
    branch: str,
    overview: Path,
    client: str,
    session_id: str,
    *,
    since_arg: str = "",
    until_arg: str = "",
) -> tuple[list[dict], dict]:
    start_ms, end_ms = parse_task_window_ms(overview, since_arg, until_arg)
    label, scan, _ = SCANNERS[client]
    scope = {"client": client, "session_id": session_id, "branch": branch, "start_ms": start_ms}
    cli_log = os.environ.get("WALLY_CURSOR_CLI_LOG") if client == CLIENT_CURSOR else None
    export = os.environ.get("WALLY_CURSOR_USAGE_EXPORT") if client == CLIENT_CURSOR else None
    if cli_log:
        scope["source"] = "cursor_cli_log"
    elif export:
        scope["source"] = "cursor_usage_export"
    store_file = overview.parent / TOKEN_FILE_NAME
    saved = []
    try:
        store = json.loads(store_file.read_text(encoding="utf-8"))
        if isinstance(store, dict) and (store.get("collection") or {}).get("scope") == scope:
            rows = store.get("requests")
            if isinstance(rows, list):
                saved = [r for r in rows if isinstance(r, dict)]
    except (OSError, ValueError, AttributeError):
        pass
    if cli_log:
        current = scan_cursor_cli_log(Path(cli_log).expanduser(), repo, session_id, branch)
    elif export:
        current = scan_cursor_usage_export(Path(export).expanduser(), session_id, branch)
    else:
        current = scan(repo, branch, start_ms, end_ms)
    candidates = saved + current
    threads = {session_id}
    if client == CLIENT_CODEX:
        # Use links exported by the client, never timestamps or prompt similarity.
        threads.update(r["thread_id"] for r in candidates
                       if r.get("session_id") == session_id and r.get("thread_id"))
        while True:
            children = {r["thread_id"] for r in candidates
                        if r.get("parent_thread_id") in threads and r.get("thread_id")}
            if children <= threads:
                break
            threads.update(children)
    records = {}
    for rec in candidates:
        rid = rec.get("request_id")
        belongs = rec.get("session_id") == session_id or (
            client == CLIENT_CODEX and rec.get("thread_id") in threads)
        if rid and belongs and rec.get("client") == client and _record_in_window(rec, start_ms, end_ms):
            records[rid] = rec
    collection = {
        "mode": "offline",
        "scanned_clients": [label],
        "scope": scope,
        "window_label": " ~ ".join(datetime.fromtimestamp(ms / 1000).isoformat(timespec="seconds")
                                   for ms in (start_ms, end_ms)),
    }
    return sorted(records.values(), key=lambda r: (as_int(r.get("started_at")), r["request_id"])), collection


def write_token_store(path: Path, requests: list[dict], collection: dict) -> None:
    """Persist the same collected requests that the overview summary describes."""
    payload = {
        "version": 1,
        "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "collection": collection,
        "requests": requests,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name("token.json.tmp." + str(os.getpid()))
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def git_user_name(repo: Path | None) -> str:
    raw = ""
    if repo is not None:
        try:
            raw = (
                subprocess.check_output(
                    ["git", "config", "user.name"],
                    cwd=str(repo),
                    stderr=subprocess.DEVNULL,
                    timeout=3,
                )
                .decode("utf-8", errors="replace")
                .strip()
            )
        except Exception:
            raw = ""
    if not raw:
        raw = (os.environ.get("USER") or os.environ.get("USERNAME") or "").strip()
    return re.sub(r"\s+", " ", re.sub(r"[\r\n|]+", " ", raw)).strip()


def meta_agent_label(item: dict) -> str:
    """Normalize client identity for concise 00-overview.md Meta Agent listing."""
    client = str(item.get("client") or "").strip()
    if client == CLIENT_CURSOR:
        return "Cursor"
    if client == CLIENT_CLAUDE:
        return "Claude"
    if client == CLIENT_ANTIGRAVITY:
        return "Antigravity"
    if client == CLIENT_CODEX:
        return "Codex"
    if client == CLIENT_CODEBUDDY or item.get("source") in CODEBUDDY_SOURCES:
        return "CodeBuddy"
    return ""


def summarize_overview_meta(requests: list[dict] | None, repo: Path | None = None) -> dict[str, str]:
    models: list[str] = []
    agents: list[str] = []
    for item in requests or []:
        if not isinstance(item, dict):
            continue
        model = re.sub(r"\s+", " ", re.sub(r"[\r\n|]+", " ", str(item.get("model") or ""))).strip()
        if model and model not in ("—", "-") and model not in models:
            models.append(model)
        agent = meta_agent_label(item)
        if agent and agent not in agents:
            agents.append(agent)
    return {
        "owner": git_user_name(repo) if repo is not None else "",
        "models": ", ".join(models),
        "agents": ", ".join(agents),
    }


def patch_overview_meta(text: str, *, owner: str = "", models: str = "", agents: str = "") -> str:
    """Backfill Meta Owner (only if blank) and observed Model/Agent rows in 00-overview.md."""
    meta_match = re.search(r"(?ms)(^##\s+Meta\b.*?)(?=^##\s+|\Z)", text)
    if not meta_match:
        return text
    section = meta_match.group(1)

    def _replace_row(sec: str, labels: str, value: str, *, only_if_empty: bool) -> str:
        if not value:
            return sec
        pattern = re.compile(rf"(?m)^(\|\s*(?:{labels})\s*\|)([^|\n]*)\|$")
        def _sub(match: re.Match) -> str:
            existing = match.group(2).strip()
            if only_if_empty and existing:
                return match.group(0)
            return f"{match.group(1)} {value} |"
        return pattern.sub(_sub, sec, count=1)

    section = _replace_row(section, r"Owner|\u8d1f\u8d23\u4eba", owner, only_if_empty=True)
    section = _replace_row(section, r"Model|\u6a21\u578b", models, only_if_empty=False)
    section = _replace_row(section, r"Agent|\u4f7f\u7528\u7684\s*Agent", agents, only_if_empty=False)
    return text[: meta_match.start(1)] + section + text[meta_match.end(1) :]


def patch_overview(
    path: Path,
    block: str,
    requests: list[dict] | None = None,
    repo: Path | None = None,
) -> None:
    text = path.read_text(encoding="utf-8")
    pattern = re.compile(
        re.escape(START) + r".*?" + re.escape(END)
        + r"\n?(?:\n?> (?:\u53e3\u5f84|\u7c92\u5ea6)\uff1a[^\n]*\n?)*",
        re.DOTALL,
    )
    if not pattern.search(text):
        raise RuntimeError(f"{path} missing Token marker")
    if text.count(START) != 1 or text.count(END) != 1:
        raise RuntimeError(f"{path} Token marker is not unique")
    updated, count = pattern.subn(lambda _: block.rstrip("\n") + "\n", text, count=1)
    if count != 1:
        raise RuntimeError(f"{path} Token marker is not unique")
    if requests is not None or repo is not None:
        meta = summarize_overview_meta(requests, repo=repo)
        updated = patch_overview_meta(
            updated,
            owner=meta["owner"],
            models=meta["models"],
            agents=meta["agents"],
        )
    temporary = path.with_name(path.name + ".tmp." + str(os.getpid()))
    try:
        temporary.write_text(updated, encoding="utf-8")
        temporary.replace(path)
    finally:
        if temporary.exists():
            temporary.unlink()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("repo", nargs="?", default=None)
    parser.add_argument("--branch")
    parser.add_argument("--client", choices=SCANNERS)
    parser.add_argument("--session-id", default="")
    parser.add_argument("--session-marker", help="Fresh marker from this conversation")
    parser.add_argument("--new-session-marker", action="store_true",
                        help="Print a fresh marker for runtime session identification")
    parser.add_argument("--overview")
    parser.add_argument("--since", default="", help="Override window start (YYYY-MM-DD HH:MM:SS)")
    parser.add_argument("--until", default="", help="Override window end (YYYY-MM-DD HH:MM:SS)")
    parser.add_argument("--dry-run", action="store_true", help="Scan and print report without editing 00-overview.md")
    parser.add_argument("--quiet", action="store_true", help="Suppress stdout summary (used by checkpoint auto-refresh)")
    parser.add_argument("--force", action="store_true", help="Allow scanning on main/master/release branches")
    parser.add_argument("--uninstall-cursor-hook", action="store_true", help="Remove Wally user-level Cursor hook from ~/.cursor/hooks.json")
    parser.add_argument("--no-refresh", action="store_true", help="Use only the saved usage store")
    args = parser.parse_args()

    if args.session_marker and (args.client or args.session_id):
        parser.error("--session-marker cannot be combined with --client or --session-id.")

    if args.new_session_marker:
        import uuid

        print(uuid.uuid4().hex)
        return 0

    if args.uninstall_cursor_hook:
        removed = uninstall_global_cursor_hook()
        print("[OK] Removed Wally hook from ~/.cursor/hooks.json" if removed else "[OK] No Wally hook found")
        return 0

    start = Path(
        args.repo
        or os.environ.get("CODEBUDDY_PROJECT_DIR")
        or os.environ.get("CLAUDE_PROJECT_DIR")
        or os.environ.get("CURSOR_PROJECT_DIR")
        or os.getcwd()
    )
    repo = find_repo(start)
    if repo is None:
        print("[ERROR] Cannot find the .wally directory", file=sys.stderr)
        return 1
    branch = args.branch or git_branch(repo)
    if token_work_disabled(branch) and not (args.force or args.no_refresh):
        print(f"[SKIP] Token rollup is disabled for branch {branch!r}", file=sys.stderr)
        return 0
    overview = Path(args.overview) if args.overview else find_overview(repo, branch)
    if overview is None:
        print(f"[ERROR] Cannot find 00-overview.md for branch {branch!r}", file=sys.stderr)
        return 1

    warning = ""
    if args.no_refresh:
        token_file = overview.parent / TOKEN_FILE_NAME
        collection = {}
        requests = []
        try:
            store = json.loads(token_file.read_text(encoding="utf-8"))
            if not isinstance(store, dict) or not isinstance(store.get("requests"), list):
                raise ValueError("invalid token store")
            requests = sorted(
                (item for item in store["requests"] if isinstance(item, dict)),
                key=lambda item: (as_int(item.get("started_at")), str(item.get("request_id") or "")),
            )
            metadata = store.get("collection") or {}
            if isinstance(metadata, dict):
                collection = metadata
            else:
                warning = "Usage collection status is unreadable."
        except (OSError, ValueError):
            warning = "Usage ledger missing or unreadable; do not assume zero usage."
    else:
        try:
            if args.session_marker:
                client, session_id, _ = locate_current_session(repo, args.session_marker)
            else:
                client, session_id = current_session(args.client, args.session_id)
            requests, collection = collect_offline_requests(
                repo, branch, overview, client, session_id,
                since_arg=args.since, until_arg=args.until,
            )
        except (OSError, ValueError) as exc:
            print("[ERROR] " + str(exc), file=sys.stderr)
            return 2
        if client == CLIENT_CURSOR and not requests:
            warning = "Cursor session identified, but local chat logs did not provide usable token usage."
            collection["status"] = "unobserved"
        if not args.dry_run:
            write_token_store(overview.parent / TOKEN_FILE_NAME, requests, collection)
    rendered = render(requests, TOKEN_FILE_NAME, collection, warning)
    if args.dry_run:
        print(rendered)
    else:
        patch_overview(overview, rendered, requests=requests, repo=repo)
    total = sum(
        as_int((item.get("usage") or {}).get("total_tokens")) for item in requests
    )
    credit = sum(
        as_float((item.get("usage") or {}).get("credit")) for item in requests
    )
    by_client: dict[str, int] = {}
    for item in requests:
        c = str(item.get("client") or "unknown")
        by_client[c] = by_client.get(c, 0) + 1
    client_summary = ", ".join(f"{k}={v}" for k, v in sorted(by_client.items())) or "none"
    if not args.quiet:
        print(
            f"[OK] Observed token snapshot: {len(rollup_turns(requests))} conversation turns, "
            f"model requests {len(requests)}({client_summary}), observed {total:,} tokens, "
            f"{format_credit(credit)} credit → {overview}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
