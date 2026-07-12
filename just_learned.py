"""
just_learned.py — diff stream of net-new conclusions, with attribution dedupe.

A conclusion lands from the deriver once for each observer peer configured on the
session. The dashboard's per-poll `/api/snapshot` sees 4x–8x duplicates of the same
atomic fact (different ``observer_id``, identical ``content``). The total counter
is honest about the *catalogue*, but it doesn't tell the user what the system just
*learned*.

This module collapses the duplicates by content fingerprint and reports net-new
facts within a rolling window. State is per-workspace, bounded by TTL.

API surface:

    compute(workspace, concl_items, now_epoch) -> dict
        Build/refresh the workspace's dedupe state from the current snapshot and
        return the JSON-ready response block (headline + recent items).

Thread-safety: ``ThreadingHTTPServer`` runs ``dashboard_snapshot`` concurrently.
All reads/writes of the dict are guarded by an internal lock.

Pure-Python, stdlib only. No external deps.

RESURRECTION SEMANTIC
---------------------
``first_seen`` is *not* "the earliest poll the fact appeared in." It is "the most
recent re-appearance." When the same fingerprint is observed in a poll and an
entry already exists, ``first_seen`` is bumped to ``now``. Consequences:

* A fact currently being observed stays in the window — the user sees it as
  novel for as long as the deriver keeps producing it.
* A fact that goes silent for ``_TTL_SECONDS`` is pruned; the next observation
  starts a fresh ``first_seen`` and the fact re-counts as novel.

This matches what the user expects: "things being learned right now" stay
visible, while genuinely dormant facts don't keep inflating ``novel_count``.

COLD START
----------
State is empty when the dashboard process starts. Without a seed, the first
poll would treat every existing conclusion as net-new, producing a misleading
"novel_count = total catalogue." Seeding happens lazily on the first compute
call for each workspace: existing items are inserted with ``first_seen`` set to
``now - _WINDOW_SECONDS``, so they exist in state (and continue to bump on
re-observation) but do not count toward ``novel_count`` on this poll.
"""
from __future__ import annotations

import hashlib
import re
import threading
import time
from typing import Any


# ---------- configuration --------------------------------------------------

_WINDOW_SECONDS = 5 * 60          # "in the last 5 minutes"
_TTL_SECONDS = 10 * 60             # forget facts after 10 minutes
_MAX_RECENT = 8                    # capped response size
_MAX_ATTRIBUTIONS = 4              # cap rendered attribution list
_MAX_CONTENT_LEN = 16_000          # hard upper bound per item; protect the dict

# whitespace + punctuation normalizer so trivial phrasing variants collapse.
_NORMALIZE_RE = re.compile(r"\s+")
_PUNCT_RE = re.compile(r"[^\w\s]")


# ---------- state ----------------------------------------------------------

# workspace -> {
#   "facts": {
#     <fp>: {
#       "content": str,                 # canonical form (lowered + trimmed)
#       "first_seen": float,            # epoch when first observed (any observer)
#       "attributions": set[str],       # observer_ids that produced this fact
#       "subject_peer": str | None,     # observed_id of first observed
#     },
#     ...
#   },
#   "seeded": bool,                     # cold-start seed already applied
# }
_STATE: dict[str, dict[str, Any]] = {}
_LOCK = threading.Lock()


# ---------- helpers --------------------------------------------------------

def _fingerprint(content: str) -> str:
    """Stable hash of a conclusion's normalized text.

    Normalization: lowercase, collapse whitespace, strip punctuation. The goal
    is to merge semantic duplicates without being overly aggressive — exact-
    match factual claims share fingerprints, paraphrases do not.

    Note that compound identifiers like "foo-bar" and "foobar" collapse to the
    same fingerprint. If the user sees that as a bug, swap the regex for one
    that preserves hyphens; the rest of the module is unchanged.
    """
    if not isinstance(content, str):
        return ""
    norm = _NORMALIZE_RE.sub(" ", _PUNCT_RE.sub("", content.lower())).strip()
    return hashlib.sha1(norm.encode("utf-8")).hexdigest()


def _prune(state: dict[str, Any], now: float) -> None:
    """Drop entries older than TTL. Mutates state in place.

    An entry exactly at the TTL boundary is evicted; the goal is bounded
    memory, not "almost-kept." Eviction is also idempotent against clock
    jitter: re-running prune on the same state is a no-op.
    """
    cutoff = now - _TTL_SECONDS
    facts = state["facts"]
    stale = [fp for fp, f in facts.items() if f["first_seen"] <= cutoff]
    for fp in stale:
        facts.pop(fp, None)


def _workspace_state(workspace: str) -> dict[str, Any]:
    ws = _STATE.get(workspace)
    if ws is None:
        ws = {"facts": {}, "seeded": False}
        _STATE[workspace] = ws
    return ws


def _seed_if_needed(state: dict[str, Any], concl_items: list[dict], now: float) -> None:
    """Cold-start: pre-populate state with existing items so they don't flood
    the novel-count headline on first poll.

    Each seeded entry's first_seen is ``now - _WINDOW_SECONDS`` — old enough to
    fall outside the novel window but young enough to survive one prune cycle
    when the seed is followed by a real observation.
    """
    if state["seeded"]:
        return
    state["seeded"] = True
    # Place seeded entries just outside the novel window (now - WINDOW - 1s)
    # but well inside the TTL (now - TTL is the eviction cutoff). This means
    # seeded items are invisible to the first poll's novel_count and survive
    # only as long as their first_seen hasn't crossed the TTL boundary.
    seeded_first_seen = now - _WINDOW_SECONDS - 1.0
    for item in concl_items:
        content = item.get("content") if isinstance(item, dict) else None
        if not isinstance(content, str) or not content.strip():
            continue
        if len(content) > _MAX_CONTENT_LEN:
            continue
        fp = _fingerprint(content)
        if not fp or fp in state["facts"]:
            continue
        observer = item.get("observer_id") or ""
        observed = item.get("observed_id")
        state["facts"][fp] = {
            "content": content.strip(),
            "first_seen": seeded_first_seen,
            "attributions": {observer} if observer else set(),
            "subject_peer": observed,
        }


# ---------- public api -----------------------------------------------------

def compute(
    workspace: str,
    concl_items: list[dict],
    now: float | None = None,
    *,
    seed: bool = True,
) -> dict:
    """Refresh dedupe state from a snapshot's conclusion items, return payload.

    Args:
        workspace: workspace id (used as the dedupe namespace).
        concl_items: list of conclusion dicts (each has at minimum
            ``content``, ``observer_id``, ``observed_id``, ``created_at``).
        now: epoch seconds; pass an explicit clock for testability.
        seed: when True (default), the first compute() for a workspace
            pre-populates state with the existing snapshot so the headline
            doesn't lie about novelty. Pass False in tests that want to
            exercise the bare insert path without seeding.

    Returns:
        dict ready to be merged into the snapshot under the ``just_learned`` key.
    """
    if now is None:
        now = time.time()

    with _LOCK:
        state = _workspace_state(workspace)
        facts = state["facts"]

        first_poll = not state["seeded"]
        if seed:
            _seed_if_needed(state, concl_items, now)
        else:
            # Caller asked us to skip seed; mark the workspace as already
            # seeded so future calls also skip.
            state["seeded"] = True
            first_poll = False

        for item in concl_items:
            content = item.get("content") if isinstance(item, dict) else None
            if not isinstance(content, str) or not content.strip():
                continue
            if len(content) > _MAX_CONTENT_LEN:
                continue
            fp = _fingerprint(content)
            if not fp:
                continue

            observer = item.get("observer_id") or ""
            observed = item.get("observed_id")
            entry = facts.get(fp)
            if entry is None:
                facts[fp] = {
                    "content": content.strip(),
                    "first_seen": now,
                    "attributions": {observer} if observer else set(),
                    "subject_peer": observed,
                }
            else:
                if observer:
                    entry["attributions"].add(observer)
                # ``first_seen`` tracks the most recent re-appearance (see the
                # module docstring's RESURRECTION SEMANTIC). On the cold-start
                # seed, ``_seed_if_needed`` has already populated entries at
                # ``first_seen = now - window``. Bumping that to ``now`` here
                # would make every existing conclusion look novel. So we
                # deliberately skip the bump on the same poll that seeded.
                if not first_poll:
                    entry["first_seen"] = now

        _prune(state, now)

        # Build response: novel facts = first seen within the window.
        window_facts = [f for f in facts.values() if now - f["first_seen"] <= _WINDOW_SECONDS]
        novel_count = len(window_facts)
        duplicates_collapsed = max(0, len(concl_items) - novel_count)

        # Sort newest-first; cap at _MAX_RECENT.
        window_facts.sort(key=lambda f: f["first_seen"], reverse=True)
        items: list[dict] = []
        for f in window_facts[:_MAX_RECENT]:
            attrs = sorted(a for a in f["attributions"] if a)
            items.append({
                "content": f["content"],
                "first_seen": f["first_seen"],
                "attributions": attrs[:_MAX_ATTRIBUTIONS],
                "agreement_score": len(attrs),
                "subject_peer": f["subject_peer"],
            })

        return {
            "window_seconds": _WINDOW_SECONDS,
            "novel_count": novel_count,
            "duplicates_collapsed": duplicates_collapsed,
            "items": items,
            "checked_at": now,
        }


def reset(workspace: str | None = None) -> None:
    """Clear dedupe state for one workspace (or all). For tests / dev."""
    with _LOCK:
        if workspace is None:
            _STATE.clear()
        else:
            _STATE.pop(workspace, None)


def state_size(workspace: str) -> int:
    """Number of facts tracked for a workspace. For tests."""
    with _LOCK:
        ws = _STATE.get(workspace)
        return 0 if ws is None else len(ws["facts"])
