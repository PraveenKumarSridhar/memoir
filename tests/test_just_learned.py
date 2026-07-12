#!/usr/bin/env python3
"""Self-test for just_learned.py. Four cases.

Run from the dashboard root:
    python3 tests/test_just_learned.py
"""
from __future__ import annotations

import sys
import os

# Allow running the file directly from anywhere.
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import just_learned  # noqa: E402


GREEN = "\033[32m"
RED = "\033[31m"
RESET = "\033[0m"


_failures: list[str] = []


def _ok(name: str, *asserts: bool) -> None:
    if all(asserts):
        print(f"  {GREEN}PASS{RESET}  {name}")
    else:
        msg = f"{name}  (failed asserts: {[i for i, a in enumerate(asserts) if not a]})"
        print(f"  {RED}FAIL{RESET}  {msg}")
        _failures.append(msg)


def case_identity_dedupe() -> None:
    """Two conclusions with identical content but different observers -> 1
    fact, agreement_score=2."""
    just_learned.reset("hermes")
    items = [
        {
            "content": "PK's favorite language is Rust",
            "observer_id": "hermes",
            "observed_id": "user-default-praveenkumar",
        },
        {
            "content": "PK's favorite language is Rust",
            "observer_id": "user-default-praveenkumar",
            "observed_id": "user-default-praveenkumar",
        },
    ]
    out = just_learned.compute("hermes", items, now=1000.0, seed=False)
    _ok(
        "identity dedupe collapses to one fact with two attributions",
        out["novel_count"] == 1,
        out["duplicates_collapsed"] == 1,
        len(out["items"]) == 1,
        out["items"][0]["agreement_score"] == 2,
        set(out["items"][0]["attributions"])
        == {"hermes", "user-default-praveenkumar"},
        just_learned.state_size("hermes") == 1,
    )


def case_subject_attribution() -> None:
    """observed_id is surfaced as subject_peer."""
    just_learned.reset("hermes")
    items = [
        {
            "content": (
                "Honcho at /v3/workspaces/{ws}/conclusions returns "
                "observer_id/observed_id."
            ),
            "observer_id": "hermes",
            "observed_id": "user-default-praveenkumar",
        },
    ]
    out = just_learned.compute("hermes", items, now=1000.0, seed=False)
    _ok(
        "subject_peer comes from observed_id",
        out["items"][0]["subject_peer"] == "user-default-praveenkumar",
    )


def case_ttl_prune() -> None:
    """Entries older than TTL must be evicted by _prune()."""
    state = {"facts": {}}
    now = 5000.0
    state["facts"]["fp_old"] = {
        "content": "old fact",
        "first_seen": now - 700.0,
        "attributions": {"hermes"},
        "subject_peer": "p",
    }
    state["facts"]["fp_new"] = {
        "content": "fresh fact",
        "first_seen": now - 30.0,
        "attributions": {"hermes"},
        "subject_peer": "p",
    }
    just_learned._prune(state, now)
    _ok(
        "ttl prune removes entries older than threshold",
        "fp_old" not in state["facts"],
        "fp_new" in state["facts"],
    )


def case_window_5min() -> None:
    """Only facts whose first_seen is within 5 minutes of the current poll
    count as novel. State survives across compute() calls until pruned."""
    just_learned.reset("hermes")

    # T0: insert an anchor fact.
    t0 = 10000.0
    items_t0 = [{"content": "anchor", "observer_id": "hermes", "observed_id": "p"}]
    out0 = just_learned.compute("hermes", items_t0, now=t0, seed=False)
    assert out0["novel_count"] == 1, "precondition: anchor fact is novel at t0"

    # T1 = +7 min: anchor is now 7 min old (TTL is 10, but the 5-min window
    # prunes it from the response). novel_count falls to 0.
    t1 = t0 + 7 * 60
    out1 = just_learned.compute("hermes", [], now=t1)
    _ok(
        "facts older than the 5min window are pruned out of novel_count",
        out1["novel_count"] == 0,
        out1["items"] == [],
    )

    # T2 = T1 + 5 min = T0 + 12 min: anchor was created 12 min ago, well past
    # TTL (10 min). _prune evicts it on this poll. Re-introducing it then
    # creates a fresh entry with first_seen=T2 and agreement_score=1.
    t2 = t1 + 5 * 60
    out2 = just_learned.compute(
        "hermes",
        [{"content": "anchor", "observer_id": "hermes", "observed_id": "p"}],
        now=t2,
        seed=False,
    )
    _ok(
        "re-inserted fact after TTL eviction is treated as new",
        out2["novel_count"] == 1,
        out2["items"][0]["agreement_score"] == 1,
    )


def case_cold_start_seed() -> None:
    """On a fresh workspace (no prior state), existing items must NOT count
    as net-new. They are seeded with first_seen = now - WINDOW, so the
    headline doesn't lie."""
    just_learned.reset("hermes")
    items = [
        {"content": "alpha", "observer_id": "hermes", "observed_id": "p"},
        {"content": "beta", "observer_id": "hermes", "observed_id": "p"},
        {"content": "gamma", "observer_id": "hermes", "observed_id": "p"},
    ]
    now = 50000.0
    out = just_learned.compute("hermes", items, now=now)
    _ok(
        "cold-start: seeded items exist in state but are not novel",
        out["novel_count"] == 0,
        out["items"] == [],
        just_learned.state_size("hermes") == 3,  # all three seeded
    )
    # A subsequent poll where the seeded items re-appear should bump
    # first_seen to now -> they become novel again, just like normal.
    out_after = just_learned.compute("hermes", items, now=now + 1)
    _ok(
        "cold-start: subsequent re-observation is the same as a real re-observation",
        out_after["novel_count"] == 3,
    )


def case_oversized_content() -> None:
    """Items longer than _MAX_CONTENT_LEN are dropped, not crashed on."""
    just_learned.reset("hermes")
    huge = "x" * (just_learned._MAX_CONTENT_LEN + 1)
    items = [
        {"content": huge, "observer_id": "hermes", "observed_id": "p"},
        {"content": "tiny", "observer_id": "hermes", "observed_id": "p"},
    ]
    out = just_learned.compute("hermes", items, now=100.0, seed=False)
    _ok(
        "oversized content is dropped, small content survives",
        out["novel_count"] == 1,
        just_learned.state_size("hermes") == 1,
    )


def case_empty_concl_items() -> None:
    """Calling compute() with an empty list returns a clean empty panel."""
    just_learned.reset("hermes")
    out = just_learned.compute("hermes", [], now=42.0)
    _ok(
        "empty concl_items returns clean empty panel",
        out["novel_count"] == 0,
        out["items"] == [],
        out["duplicates_collapsed"] == 0,
        out["window_seconds"] == just_learned._WINDOW_SECONDS,
    )


def main() -> None:
    print("== just_learned selftest ==")
    case_identity_dedupe()
    case_subject_attribution()
    case_ttl_prune()
    case_window_5min()
    case_cold_start_seed()
    case_oversized_content()
    case_empty_concl_items()
    if _failures:
        print(f"\nFAILED: {len(_failures)} of {7} cases")
        sys.exit(1)
    print("\n  all 7 cases passed")


if __name__ == "__main__":
    main()
