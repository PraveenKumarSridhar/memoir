#!/usr/bin/env python3
"""Concurrency stress test for just_learned.py.

Threads battle against a single workspace's dedupe state to confirm the lock
keeps the dict consistent under heavy overlap. The goal isn't to assert an
exact count; it's to assert that the dict didn't blow up while 10 threads
each inserted ~100 facts into the same workspace concurrently.

Run from the dashboard root:
    python3 tests/test_concurrency_just_learned.py
"""
from __future__ import annotations

import os
import sys
import threading
import time

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import just_learned  # noqa: E402


GREEN = "\033[32m"
RED = "\033[31m"
RESET = "\033[0m"


def main() -> None:
    print("== just_learned concurrency stress ==")
    just_learned.reset("hermes")

    n_threads = 10
    per_thread = 100
    barrier = threading.Barrier(n_threads)
    errors: list[BaseException] = []

    def worker(tid: int) -> None:
        try:
            # All threads wait at the barrier so the inserts are concurrent.
            barrier.wait()
            for i in range(per_thread):
                # Mix of overlapping + disjoint content so two threads can
                # try to insert at the same fingerprint simultaneously.
                content = (
                    f"thread-{tid} fact-{i}"
                    if i % 5
                    else f"shared-fact-{i}"
                )
                items = [
                    {
                        "content": content,
                        "observer_id": f"obs-{tid}",
                        "observed_id": f"sub-{tid}",
                    }
                ]
                just_learned.compute("hermes", items, now=time.time() + tid * 1e-6)
        except BaseException as e:
            errors.append(e)

    threads = [
        threading.Thread(target=worker, args=(t,)) for t in range(n_threads)
    ]
    t0 = time.perf_counter()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    dt = (time.perf_counter() - t0) * 1000

    if errors:
        print(f"  {RED}FAIL{RESET}  {len(errors)} thread(s) raised:")
        for e in errors[:3]:
            print(f"    {type(e).__name__}: {e}")
        sys.exit(1)

    # Each thread inserts 100 facts. i % 5 == 0 maps to "shared-fact-i"
    # (which collides across threads); i % 5 != 0 maps to per-thread
    # disjoint content. So:
    #   - disjoint per thread: 100 - 20 = 80
    #   - shared slots: 20 distinct fingerprints (i = 0, 5, 10, ..., 95)
    #   - total expected: 80 * 10 threads + 20 = 820
    expected_shared = 20
    expected_unique = (
        (per_thread - per_thread // 5) * n_threads  # disjoint per-thread
        + expected_shared                            # the shared ones
    )
    actual = just_learned.state_size("hermes")

    print(f"  threads={n_threads}  per_thread={per_thread}  elapsed_ms={dt:.1f}")
    print(f"  state_size={actual}  expected~={expected_unique}")
    ok = actual == expected_unique
    if ok:
        print(f"  {GREEN}PASS{RESET}  state_size matches the expected fingerprint count under concurrent inserts")
    else:
        print(f"  {RED}FAIL{RESET}  state_size={actual} != expected {expected_unique}")
        sys.exit(1)


if __name__ == "__main__":
    main()
