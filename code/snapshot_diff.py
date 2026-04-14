"""Human-readable debug text for what differed between two snapshot strings."""

from __future__ import annotations

import difflib


def build_detection_debug(
    prev_snapshot: str,
    new_snapshot: str,
    prev_hash_hex: str | None,
    new_hash_hex: str,
    max_len: int = 12000,
) -> str:
    """
    Explain why a hash change fired: lengths, hashes, and a unified diff of snapshots.
    """
    prev_snapshot = prev_snapshot or ""
    new_snapshot = new_snapshot or ""

    parts: list[str] = []
    parts.append(f"Snapshot length: previous={len(prev_snapshot)} chars, current={len(new_snapshot)} chars")
    parts.append(f"Content hash (previous): {prev_hash_hex or '(none)'}")
    parts.append(f"Content hash (current):  {new_hash_hex}")

    if prev_snapshot == new_snapshot:
        parts.append(
            "Snapshot strings are identical — hash change may be from normalization or a bug; check encoding."
        )
        out = "\n".join(parts)
        return out[:max_len] if len(out) > max_len else out

    a = prev_snapshot.splitlines(keepends=True)
    b = new_snapshot.splitlines(keepends=True)
    diff = "".join(
        difflib.unified_diff(
            a,
            b,
            fromfile="previous_snapshot",
            tofile="current_snapshot",
            n=4,
        )
    )
    if diff.strip():
        parts.append("--- unified diff (lines prefixed with -/+) ---")
        parts.append(diff.rstrip())
    else:
        parts.append("Unified diff empty (e.g. only line-ending changes); scanning for first byte difference:")
        n = min(len(prev_snapshot), len(new_snapshot))
        for i in range(n):
            if prev_snapshot[i] != new_snapshot[i]:
                ctx = 40
                lo = max(0, i - ctx)
                hi = min(len(prev_snapshot), i + ctx)
                parts.append(f"First mismatch at character index {i}")
                parts.append(f"  previous[{i}] = {prev_snapshot[i]!r}")
                parts.append(f"  current[{i}]  = {new_snapshot[i]!r}")
                parts.append(f"  previous context: {prev_snapshot[lo:hi]!r}")
                parts.append(f"  current context:  {new_snapshot[lo:hi]!r}")
                break
        else:
            if len(prev_snapshot) != len(new_snapshot):
                parts.append(f"Length-only change: {len(prev_snapshot)} vs {len(new_snapshot)} chars")
            else:
                parts.append("No diff produced despite unequal strings (unexpected).")

    out = "\n".join(parts)
    if len(out) > max_len:
        return out[: max_len - 24] + "\n… [truncated for storage]"
    return out
