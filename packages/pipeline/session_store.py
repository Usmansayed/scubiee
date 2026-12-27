"""Session-native context store: spans, handles, ledger, recall/expand.

Keeps full span text server-side. Agents get compact handles + short excerpts.
Repeat fetches of the same content_hash return already_in_session stubs.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any


def _store_path(repo: Path, session_id: str | None = None) -> Path:
    from pipeline.session_isolation import effective_session_id, session_data_dir

    repo_p = Path(repo).resolve()
    sid = effective_session_id(session_id)
    if sid:
        return session_data_dir(repo_p, sid) / "session_store.json"
    from pipeline.project_id import repo_runtime_dir

    base = repo_runtime_dir(repo_p)
    base.mkdir(parents=True, exist_ok=True)
    name = os.environ.get("CTX_SESSION_STORE") or "session_store.json"
    return base / name


def _empty(repo: Path) -> dict[str, Any]:
    return {
        "repo": str(repo.resolve()),
        "updated_at": time.time(),
        "topic": "",
        "turn": 0,
        "spans": {},
        "facts": [],
        "sessions": {},
        "ledger": {"served_handles": [], "approx_prompt_tokens": 0},
        "by_hash": {},  # content_hash -> handle
        "by_key": {},  # path:start:end -> handle
        "locate_thrash": {"soft": [], "exact": [], "seen": []},
    }


def load_store(repo: Path | str, *, session_id: str | None = None) -> dict[str, Any]:
    repo_p = Path(repo).resolve()
    path = _store_path(repo_p, session_id)
    if not path.is_file():
        return _empty(repo_p)
    from pipeline.session_isolation import session_json_lock

    with session_json_lock(path):
        return _read_store_file(path, repo_p, session_id)


def _read_store_file(path: Path, repo_p: Path, session_id: str | None) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("bad store")
        for k, v in _empty(repo_p).items():
            data.setdefault(k, v)
        sid = effective_session_id(session_id)
        if sid:
            data.setdefault("session_id", sid)
        return data
    except Exception:  # noqa: BLE001
        return _empty(repo_p)


def effective_session_id(session_id: str | None = None) -> str | None:
    from pipeline.session_isolation import effective_session_id as _eff

    return _eff(session_id)


def save_store(
    repo: Path | str,
    data: dict[str, Any],
    *,
    session_id: str | None = None,
) -> Path:
    repo_p = Path(repo).resolve()
    path = _store_path(repo_p, session_id)
    data["repo"] = str(repo_p)
    data["updated_at"] = time.time()
    sid = effective_session_id(session_id)
    if sid:
        data["session_id"] = sid
    # cap spans
    spans = data.get("spans") or {}
    if len(spans) > 200:
        ordered = sorted(
            spans.items(),
            key=lambda kv: float((kv[1] or {}).get("last_served_ts") or 0),
        )
        keep = dict(ordered[-200:])
        data["spans"] = keep
        data["by_hash"] = {
            h: hid for hid, sp in keep.items() for h in [sp.get("content_hash")] if h
        }
        data["by_key"] = {
            f"{sp.get('path')}:{sp.get('start_line')}:{sp.get('end_line')}": hid
            for hid, sp in keep.items()
        }
    from pipeline.session_isolation import session_json_lock

    with session_json_lock(path):
        path.write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")
    return path


def clear_store(repo: Path | str, *, session_id: str | None = None) -> dict[str, Any]:
    repo_p = Path(repo).resolve()
    empty = _empty(repo_p)
    save_store(repo_p, empty, session_id=session_id)
    return empty


def record_session_metadata(
    repo: Path | str,
    session_id: str,
    *,
    client: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Persist session attribution without changing repository-global index state."""
    repo_p = Path(repo).resolve()
    store = load_store(repo_p, session_id=session_id)
    now = time.time()
    sessions = store.setdefault("sessions", {})
    current = dict(sessions.get(session_id) or {})
    current.setdefault("started_at", now)
    current.update(metadata or {})
    current.update(
        {
            "session_id": session_id,
            "client": client or current.get("client"),
            "last_seen_at": now,
            "session_authored": True,
        }
    )
    sessions[session_id] = current
    save_store(repo_p, store, session_id=session_id)
    return dict(current)


def end_session(repo: Path | str, session_id: str) -> dict[str, Any]:
    """Mark one session ended while retaining its attribution history."""
    repo_p = Path(repo).resolve()
    store = load_store(repo_p, session_id=session_id)
    sessions = store.setdefault("sessions", {})
    current = dict(sessions.get(session_id) or {"session_id": session_id})
    current["ended_at"] = time.time()
    sessions[session_id] = current
    save_store(repo_p, store, session_id=session_id)
    return dict(current)


def _invalidate_store_paths(store: dict[str, Any], normalized: set[str]) -> int:
    spans = store.get("spans") or {}
    removed_handles = [
        handle
        for handle, span in spans.items()
        if str((span or {}).get("path") or "").replace("\\", "/") in normalized
    ]
    for handle in removed_handles:
        spans.pop(handle, None)
    store["by_hash"] = {
        str(span.get("content_hash")): handle
        for handle, span in spans.items()
        if span.get("content_hash")
    }
    store["by_key"] = {
        f"{span.get('path')}:{span.get('start_line')}:{span.get('end_line')}": handle
        for handle, span in spans.items()
    }
    focus_seen = store.get("focus_seen") or {}
    store["focus_seen"] = {
        key: value
        for key, value in focus_seen.items()
        if key.split(":", 1)[-1].replace("\\", "/") not in normalized
    }
    return len(removed_handles)


def _strip_rel_prefix(p: str) -> str:
    """Strip leading ``./`` and ``/`` only; keep dot-dirs like ``.github``."""
    while p.startswith(("./", "/")):
        p = p[2:] if p.startswith("./") else p[1:]
    return p


def invalidate_paths(repo: Path | str, paths: list[str]) -> dict[str, Any]:
    """Drop cached session spans for files rewritten by incremental sync."""
    from pipeline.session_isolation import list_session_ids

    repo_p = Path(repo).resolve()
    normalized = {
        _strip_rel_prefix(str(path).replace("\\", "/")) for path in paths if str(path)
    }
    removed_total = 0
    rewritten = 0
    session_targets: list[str | None] = [None, *_list_session_dirs(repo_p)]
    try:
        from pipeline.project_id import repo_runtime_dir

        sessions_root = repo_runtime_dir(repo_p) / "sessions"
    except Exception:  # noqa: BLE001
        sessions_root = None
    for sid in session_targets:
        # Listed sids are existing directory names: build the path directly.
        # ``_store_path`` resolves the repo and mkdirs on every call; that is
        # ~5 GIL-releasing syscalls per store, ~7s for 130 stores while a
        # search held the GIL (issue 4, invalidate_ms up to 6709).
        if sid is not None and sessions_root is not None:
            spath = sessions_root / sid / "session_store.json"
        else:
            spath = _store_path(repo_p, sid)
        if _store_cannot_mention_cached(spath, normalized):
            # Lock-free pre-filter: taking the msvcrt lock + mkdirs for each of
            # ~130 stores cost ~2s by itself. A store that never names the
            # path cannot hold a span for it.
            continue
        store = load_store(repo_p, session_id=sid)
        if not _store_mentions_paths(store, normalized):
            # Rewriting every session store on every save cost ~3.5s at 129
            # sessions and sat in front of the publish, so a saved file stayed
            # invisible to map for that long. Only touch stores that cache it.
            continue
        removed_total += _invalidate_store_paths(store, normalized)
        save_store(repo_p, store, session_id=sid)
        rewritten += 1
    return {
        "ok": True,
        "paths": sorted(normalized),
        "removed": removed_total,
        "stores_scanned": len(session_targets),
        "stores_rewritten": rewritten,
    }


def _list_session_dirs(repo_p: Path) -> list[str]:
    """``list_session_ids`` via scandir: no extra stat per entry on Windows."""
    try:
        from pipeline.project_id import repo_runtime_dir

        root = repo_runtime_dir(repo_p) / "sessions"
        with os.scandir(root) as it:
            return sorted(e.name for e in it if e.is_dir(follow_symlinks=False))
    except FileNotFoundError:
        return []
    except Exception:  # noqa: BLE001
        from pipeline.session_isolation import list_session_ids

        return list_session_ids(repo_p)


# path -> ((mtime_ns, size), paths the store caches spans / focus for)
_MENTION_CACHE: dict[str, tuple[tuple[int, int], frozenset[str]]] = {}


def _mentioned_paths(store: dict[str, Any]) -> frozenset[str]:
    """Every path ``_store_mentions_paths`` could match, normalised the same way."""
    out: set[str] = set()
    for span in (store.get("spans") or {}).values():
        p = str((span or {}).get("path") or "").replace("\\", "/")
        if p:
            out.add(p)
    for key in (store.get("focus_seen") or {}):
        out.add(str(key).split(":", 1)[-1].replace("\\", "/"))
    return frozenset(out)


def _store_cannot_mention_cached(path: Path, normalized: set[str]) -> bool:
    """``_store_file_cannot_mention`` with the parse cached on (mtime_ns, size).

    One GIL-held stat per store when nothing changed; a store is re-read only
    after it was written. Any doubt falls back to the uncached text check.
    """
    from pipeline.fast_stat import fast_stat

    st = fast_stat(path)
    if st is None:
        _MENTION_CACHE.pop(str(path), None)
        return True
    stamp = (int(st.st_mtime_ns), int(st.st_size))
    key = str(path)
    hit = _MENTION_CACHE.get(key)
    if hit is None or hit[0] != stamp:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _MENTION_CACHE.pop(key, None)
            return _store_file_cannot_mention(path, normalized)
        if not isinstance(data, dict):
            return _store_file_cannot_mention(path, normalized)
        hit = (stamp, _mentioned_paths(data))
        _MENTION_CACHE[key] = hit
    return not (hit[1] & normalized)


def _store_file_cannot_mention(path: Path, normalized: set[str]) -> bool:
    """Cheap, unlocked check: True only when the store provably has no span for these paths.

    Conservative: any read problem returns False so the locked path still runs.
    JSON escapes ``\\`` as ``\\\\``, so both spellings of each path are checked.
    """
    if not path.is_file():
        return True
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return False
    for rel in normalized:
        if not rel:
            continue
        variants = {rel, rel.replace("/", "\\\\"), rel.replace("/", "\\")}
        if any(v in raw for v in variants):
            return False
    return True


def _store_mentions_paths(store: dict[str, Any], normalized: set[str]) -> bool:
    """True when invalidating ``normalized`` would change this store."""
    for span in (store.get("spans") or {}).values():
        if str((span or {}).get("path") or "").replace("\\", "/") in normalized:
            return True
    for key in (store.get("focus_seen") or {}):
        if str(key).split(":", 1)[-1].replace("\\", "/") in normalized:
            return True
    return False


def content_hash(text: str) -> str:
    return "sha256:" + hashlib.sha256((text or "").encode("utf-8", errors="replace")).hexdigest()[:24]


def _new_handle(store: dict[str, Any]) -> str:
    n = len(store.get("spans") or {}) + 1
    return f"sp_{n:04d}_{hashlib.sha1(str(time.time()).encode()).hexdigest()[:6]}"


def _excerpt(text: str, max_chars: int) -> str:
    t = (text or "").strip()
    if len(t) <= max_chars:
        return t
    return t[: max(0, max_chars - 1)] + "…"


def token_mode() -> str:
    return (os.environ.get("CTX_TOKEN_MODE") or "savings").strip().lower()


def savings_defaults(mode: str = "map") -> dict[str, int]:
    """Budget defaults for ~50% retrieval-append target."""
    tm = token_mode()
    if tm in {"rich", "full", "debug"}:
        if mode == "map":
            return {"excerpt_chars": 1600, "max_targets": 6, "graph_budget": 4000, "top_k": 12}
        return {"excerpt_chars": 1200, "max_targets": 3, "graph_budget": 1600, "top_k": 8}
    # savings (default)
    if mode == "map":
        return {"excerpt_chars": 900, "max_targets": 5, "graph_budget": 2500, "top_k": 10}
    # savings (default): tiny face, graph optional via workspace/related
    return {"excerpt_chars": 480, "max_targets": 3, "graph_budget": 600, "top_k": 8}


def _write_store_file(path: Path, repo_p: Path, data: dict[str, Any], session_id: str | None) -> None:
    data["repo"] = str(repo_p)
    data["updated_at"] = time.time()
    sid = effective_session_id(session_id)
    if sid:
        data["session_id"] = sid
    spans = data.get("spans") or {}
    if len(spans) > 200:
        ordered = sorted(
            spans.items(),
            key=lambda kv: float((kv[1] or {}).get("last_served_ts") or 0),
        )
        keep = dict(ordered[-200:])
        data["spans"] = keep
        data["by_hash"] = {
            h: hid for hid, sp in keep.items() for h in [sp.get("content_hash")] if h
        }
        data["by_key"] = {
            f"{sp.get('path')}:{sp.get('start_line')}:{sp.get('end_line')}": hid
            for hid, sp in keep.items()
        }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")


def put_span(
    repo: Path | str,
    *,
    path: str,
    start_line: int = 0,
    end_line: int = 0,
    text: str = "",
    why: str = "",
    source: str = "",
    role: str = "",
    topic: str = "",
    excerpt_chars: int = 80,
    session_id: str | None = None,
    client: str | None = None,
    session_authored: bool = False,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Store span body server-side; return compact card with handle."""
    repo_p = Path(repo).resolve()
    sid = effective_session_id(session_id)
    store_path = _store_path(repo_p, sid)
    from pipeline.session_isolation import session_json_lock

    with session_json_lock(store_path):
        store = (
            _read_store_file(store_path, repo_p, sid)
            if store_path.is_file()
            else _empty(repo_p)
        )
        if sid:
            now = time.time()
            sessions = store.setdefault("sessions", {})
            current = dict(sessions.get(sid) or {})
            current.setdefault("started_at", now)
            current.update(metadata or {})
            current.update(
                {
                    "session_id": sid,
                    "client": client or current.get("client"),
                    "last_seen_at": now,
                    "session_authored": True,
                }
            )
            sessions[sid] = current

        path_s = (path or "").replace("\\", "/")
        text_s = text or ""
        h = content_hash(text_s)
        key = f"{path_s}:{int(start_line or 0)}:{int(end_line or 0)}"

        existing = store.get("by_hash", {}).get(h) or store.get("by_key", {}).get(key)
        if existing and existing in (store.get("spans") or {}):
            sp = store["spans"][existing]
            sp["serve_count"] = int(sp.get("serve_count") or 0) + 1
            sp["last_served_ts"] = time.time()
            ledger = store.setdefault("ledger", {"served_handles": [], "approx_prompt_tokens": 0})
            served = ledger.setdefault("served_handles", [])
            if existing not in served:
                served.append(existing)
                served[:] = served[-100:]
            if topic:
                store["topic"] = topic[:240]
            _write_store_file(store_path, repo_p, store, sid)
            return {
                "status": "already_in_session",
                "handle": existing,
                "path": sp.get("path"),
                "start_line": sp.get("start_line"),
                "end_line": sp.get("end_line"),
                "content_hash": h,
                "why": why or sp.get("why") or "",
                "role": role or sp.get("role") or "",
                "source": source or sp.get("source") or "",
                "excerpt": None,
                "hint": "already_in_session — body also rematerialized on focus/read",
                "serve_count": sp["serve_count"],
            }

        handle = _new_handle(store)
        store.setdefault("spans", {})[handle] = {
            "path": path_s,
            "start_line": int(start_line or 0),
            "end_line": int(end_line or 0),
            "content_hash": h,
            "text": text_s,
            "why": (why or "")[:200],
            "role": (role or "")[:40],
            "source": (source or "")[:40],
            "session_id": sid,
            "session_authored": bool(session_authored or sid),
            "metadata": dict(metadata or {}),
            "created_ts": time.time(),
            "last_served_ts": time.time(),
            "serve_count": 1,
        }
        store.setdefault("by_hash", {})[h] = handle
        store.setdefault("by_key", {})[key] = handle
        if topic:
            store["topic"] = topic[:240]
        ledger = store.setdefault("ledger", {"served_handles": [], "approx_prompt_tokens": 0})
        served = ledger.setdefault("served_handles", [])
        served.append(handle)
        served[:] = served[-100:]
        ledger["approx_prompt_tokens"] = int(ledger.get("approx_prompt_tokens") or 0) + max(
            1, len(_excerpt(text_s, max(40, excerpt_chars))) // 4
        )
        _write_store_file(store_path, repo_p, store, sid)
        return {
            "status": "stored",
            "handle": handle,
            "path": path_s,
            "start_line": int(start_line or 0),
            "end_line": int(end_line or 0),
            "content_hash": h,
            "why": (why or "")[:200],
            "role": (role or "")[:40],
            "source": (source or "")[:40],
            "session_id": sid,
            "session_authored": bool(session_authored or sid),
            "metadata": dict(metadata or {}),
            "excerpt": _excerpt(text_s, max(40, int(excerpt_chars))),
            "hint": "Full text is in session store. expand(handle) to materialize.",
            "serve_count": 1,
        }


def govern_targets(
    repo: Path | str,
    targets: list[dict[str, Any]],
    *,
    excerpt_chars: int | None = None,
    topic: str = "",
) -> list[dict[str, Any]]:
    """Replace target excerpts with handles + tiny excerpts."""
    if excerpt_chars is None:
        excerpt_chars = savings_defaults("map")["excerpt_chars"] // 10  # tiny face excerpt
        excerpt_chars = max(60, min(excerpt_chars, 120))
    out: list[dict[str, Any]] = []
    for t in targets or []:
        item = dict(t)
        text = item.pop("excerpt", None) or item.pop("text", None) or ""
        card = put_span(
            repo,
            path=str(item.get("file") or item.get("path") or ""),
            start_line=int(item.get("start_line") or 0),
            end_line=int(item.get("end_line") or 0),
            text=str(text),
            why=str(item.get("why") or ""),
            role=str(item.get("role") or ""),
            source="locate",
            topic=topic,
            excerpt_chars=int(excerpt_chars),
        )
        item["handle"] = card["handle"]
        item["status"] = card["status"]
        item.pop("content_hash", None)  # store-only; agents use handle
        if card["status"] == "already_in_session":
            item["excerpt"] = ""
            item["hint"] = card.get("hint")
        else:
            item["excerpt"] = card.get("excerpt") or ""
        # Face why is for routing, not a second body dump
        why = str(item.get("why") or "")
        if len(why) > 140:
            item["why"] = why[:140].rstrip() + "…"
        out.append(item)
    return out


def expand(
    repo: Path | str,
    handle: str,
    max_chars: int = 50000,
    *,
    session_id: str | None = None,
) -> dict[str, Any]:
    repo_p = Path(repo).resolve()
    sid = effective_session_id(session_id)
    store = load_store(repo_p, session_id=sid)
    hid = (handle or "").strip()
    sp = (store.get("spans") or {}).get(hid)
    if not sp:
        return {"ok": False, "error": f"unknown handle {hid}", "handle": hid}

    text = sp.get("text") or ""
    path_s = sp.get("path") or ""
    # refresh if file changed on disk
    try:
        fp = repo_p / path_s
        if fp.is_file() and int(sp.get("start_line") or 0) > 0:
            lines = fp.read_text(encoding="utf-8", errors="replace").splitlines()
            s = max(0, int(sp["start_line"]) - 1)
            e = min(len(lines), max(int(sp.get("end_line") or s + 1), s + 1))
            fresh = "\n".join(lines[s:e])
            fh = content_hash(fresh)
            if fh != sp.get("content_hash"):
                sp["text"] = fresh
                sp["content_hash"] = fh
                text = fresh
                store["by_hash"][fh] = hid
    except Exception:  # noqa: BLE001
        pass

    sp["serve_count"] = int(sp.get("serve_count") or 0) + 1
    sp["last_served_ts"] = time.time()
    save_store(repo_p, store, session_id=sid)

    max_chars = min(max(1, int(max_chars or 50000)), 500_000)
    body = text if len(text) <= max_chars else text[: max_chars - 1] + "…"
    from pipeline.capability import truncation_meta

    start_l = int(sp.get("start_line") or 0)
    end_l = int(sp.get("end_line") or start_l)
    lines_total = max(end_l, start_l)
    try:
        fp = repo_p / path_s
        if fp.is_file():
            lines_total = len(fp.read_text(encoding="utf-8-sig", errors="replace").splitlines())
    except Exception:  # noqa: BLE001
        pass
    tmeta = truncation_meta(
        text,
        start_line=start_l or 1,
        end_line=end_l or start_l,
        lines_total=lines_total,
        max_chars=max_chars,
        handle=hid,
    )
    return {
        "ok": True,
        "handle": hid,
        "path": path_s,
        "start_line": sp.get("start_line"),
        "end_line": sp.get("end_line"),
        "content_hash": sp.get("content_hash"),
        "why": sp.get("why"),
        "text": body,
        "chars": len(body),
        "truncated": tmeta.get("truncated", len(text) > max_chars),
        **{k: tmeta[k] for k in ("lines_total", "lines_returned", "next_start_line", "next") if k in tmeta},
    }


def recall(
    repo: Path | str,
    need: str = "",
    top_n: int = 20,
    *,
    session_id: str | None = None,
) -> dict[str, Any]:
    """List what the session already knows — no file bodies."""
    repo_p = Path(repo).resolve()
    sid = effective_session_id(session_id)
    store = load_store(repo_p, session_id=sid)
    need_l = (need or "").strip().lower()
    spans_out = []
    for hid, sp in (store.get("spans") or {}).items():
        blob = " ".join(
            [
                str(sp.get("path") or ""),
                str(sp.get("why") or ""),
                str(sp.get("role") or ""),
                store.get("topic") or "",
            ]
        ).lower()
        if need_l and need_l not in blob and not any(t in blob for t in need_l.split() if len(t) > 2):
            continue
        spans_out.append(
            {
                "handle": hid,
                "path": sp.get("path"),
                "start_line": sp.get("start_line"),
                "end_line": sp.get("end_line"),
                "why": (str(sp.get("why") or "")[:120] + ("…" if len(str(sp.get("why") or "")) > 120 else "")),
                "role": sp.get("role"),
                "serve_count": sp.get("serve_count"),
            }
        )
    spans_out.sort(key=lambda r: int(r.get("serve_count") or 0), reverse=True)

    # include work_session pins/heatmap lightly
    pins: list[str] = []
    hot: list[dict[str, Any]] = []
    try:
        from pipeline.work_session import heatmap, load_session

        pins = list(load_session(repo_p, session_id=sid).get("pins") or [])
        hot_raw = heatmap(repo_p, top_n=8, session_id=sid)
        hot = [
            {"file": h.get("file"), "heat": h.get("heat"), "pinned": h.get("pinned")}
            for h in hot_raw
        ]
    except Exception:  # noqa: BLE001
        pass

    return {
        "ok": True,
        "tool": "recall",
        "topic": store.get("topic") or "",
        "need": need,
        "spans": spans_out[: max(1, min(int(top_n), 40))],
        "pins": pins,
        "heatmap": hot,
        "n_spans": len(store.get("spans") or {}),
        "next": (
            "Use expand(handle) only for spans you will edit. "
            "If need is new, call focus(query) or map(query). Do not Grep."
        ),
    }


def apply_governor_to_card(repo: Path | str, card: dict[str, Any]) -> dict[str, Any]:
    """Post-process locate card: store excerpts as handles, shrink payload."""
    if not card.get("ok"):
        return card
    topic = str(card.get("query") or "")
    targets = card.get("targets") or []
    if targets:
        governed = govern_targets(repo, targets, topic=topic)
        card["targets"] = governed
        # keep map.chunk_index in sync with handles
        idx = []
        for t in governed:
            idx.append(
                {
                    "file": t.get("file"),
                    "start_line": t.get("start_line"),
                    "end_line": t.get("end_line"),
                    "role": t.get("role"),
                    "why": t.get("why"),
                    "handle": t.get("handle"),
                    "status": t.get("status"),
                }
            )
        if isinstance(card.get("map"), dict):
            card["map"]["chunk_index"] = idx
        stubs = sum(1 for t in governed if t.get("status") == "already_in_session")
        card["session"] = {
            "governed": True,
            "handles": [t.get("handle") for t in governed if t.get("handle")],
            "already_in_session": stubs,
            "token_mode": token_mode(),
        }
        card["next"] = (
            (card.get("next") or "")
            + " Spans stored as handles — recall() to list; expand(handle) for body. "
            "Re-fetch of same hash returns already_in_session stub."
        )
    # drop bulky all_hits bodies if present under related
    rel = card.get("related")
    if isinstance(rel, dict) and token_mode() in {"savings", "save", "default", ""}:
        rel.pop("all_hits", None)
        rel.pop("notes", None)
        g = str(rel.get("graph") or "")
        cap = 400 if token_mode() in {"savings", "save"} else 1800
        if len(g) > cap:
            rel["graph"] = g[:cap] + "\n…[trimmed]"
        if not g or not rel.get("graph"):
            rel.pop("graph", None)
    try:
        from pipeline.token_meter import estimate_tokens

        card["token_estimate"] = estimate_tokens(json.dumps(card, default=str))
    except Exception:  # noqa: BLE001
        card["token_estimate"] = max(1, len(json.dumps(card, default=str)) // 4)
    return card
