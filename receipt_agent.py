"""Receipt Agent core: deterministic, fail-closed claim verification.

No LLM decides a verdict. Evidence comes from connectors (GitHub/Box/
Pinecone) at the edges; this module only judges structured evidence and
keeps a hash-chained receipt ledger. Stdlib only, runs anywhere.
"""
from __future__ import annotations

import fcntl
import datetime
import hashlib
import re
import json
import os
import threading
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

ACCEPTED = "ACCEPTED"
NEEDS_EVIDENCE = "NEEDS EVIDENCE"
REJECTED = "REJECTED"

CLAIM_TYPES = ("tests_pass", "bug_fixed", "shipped")


def _valid_branch(value) -> bool:
    return isinstance(value, str) and bool(
        re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", value)) and ".." not in value


def _valid_merged_at(value) -> bool:
    if not isinstance(value, str):
        return False
    try:
        datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
        return True
    except ValueError:
        return False
_NON_FAILING = {"success", "neutral", "skipped"}
_FAILING = {"failure", "timed_out", "cancelled", "action_required", "startup_failure"}


def canonical(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass
class Check:
    name: str
    status: str  # pass | fail | missing
    detail: str


@dataclass
class Verdict:
    verdict: str
    checks: list[Check] = field(default_factory=list)

    def to_dict(self):
        return {"verdict": self.verdict,
                "checks": [c.__dict__ for c in self.checks]}


def _check_runs(evidence: dict, checks: list[Check]) -> None:
    runs = evidence.get("check_runs")
    if not isinstance(runs, list) or not runs or not all(isinstance(r, dict) for r in runs):
        checks.append(Check("check_runs", "missing", "no CI check runs in evidence"))
        return
    if evidence.get("check_runs_complete") is not True:
        checks.append(Check("check_runs", "missing",
                            "check-run set incomplete (pagination not exhausted)"))
        return
    if any(r.get("status") not in (None, "completed") for r in runs):
        checks.append(Check("check_runs", "missing", "checks not completed"))
        return
    conclusions = [str(r.get("conclusion") or "").lower() for r in runs]
    failed = [c for c in conclusions if c in _FAILING]
    unknown = [c for c in conclusions if c not in _NON_FAILING and c not in _FAILING]
    if failed:
        checks.append(Check("check_runs", "fail", f"failing checks: {sorted(set(failed))}"))
    elif unknown:
        checks.append(Check("check_runs", "missing", f"checks not finished: {sorted(set(unknown))}"))
    elif "success" not in conclusions:
        checks.append(Check("check_runs", "missing",
                            "no successful check (all skipped/neutral, nothing ran)"))
    else:
        checks.append(Check("check_runs", "pass",
                            f"{conclusions.count('success')} check(s) passing"))


def evaluate(claim_type: str, evidence: dict | None) -> Verdict:
    """Judge one claim. Missing evidence never becomes ACCEPTED."""
    checks: list[Check] = []
    if claim_type not in CLAIM_TYPES:
        return Verdict(REJECTED, [Check("claim_type", "fail", f"unknown claim type: {claim_type}")])
    if not isinstance(evidence, dict) or not evidence:
        return Verdict(NEEDS_EVIDENCE, [Check("evidence", "missing", "no evidence supplied")])

    if evidence.get("commit_exists") is True:
        checks.append(Check("commit", "pass", "referenced commit exists"))
    elif evidence.get("commit_exists") is False:
        checks.append(Check("commit", "fail", "referenced commit does not exist"))
    else:
        checks.append(Check("commit", "missing", "commit existence not verified"))

    pr_state = str(evidence.get("pr_state", "")).lower()
    pr_merged = evidence.get("pr_merged")
    if claim_type in ("bug_fixed", "shipped"):
        if pr_merged is True and pr_state != "closed":
            checks.append(Check("pr_merged", "missing", "PR state not established closed"))
        elif pr_merged is True and not _valid_merged_at(evidence.get("pr_merged_at")):
            checks.append(Check("pr_merged", "missing", "merge time not valid"))
        elif pr_merged is True and not (
                _valid_branch(evidence.get("pr_base"))
                and _valid_branch(evidence.get("default_branch"))):
            checks.append(Check("pr_merged", "missing",
                                "base/default branch not established"))
        elif pr_merged is True and evidence["pr_base"] != evidence["default_branch"]:
            checks.append(Check("pr_merged", "missing",
                                f"merged into {evidence['pr_base']}, not default branch"))
        elif pr_merged is True:
            checks.append(Check("pr_merged", "pass", "pull request merged"))
        elif pr_state == "closed" and pr_merged is False:
            checks.append(Check("pr_merged", "fail", "pull request closed without merging"))
        elif pr_state == "open":
            checks.append(Check("pr_merged", "missing", "pull request still open"))
        else:
            checks.append(Check("pr_merged", "missing", "merge state not verified"))

    _check_runs(evidence, checks)

    if any(c.status == "fail" for c in checks):
        return Verdict(REJECTED, checks)
    if any(c.status == "missing" for c in checks):
        return Verdict(NEEDS_EVIDENCE, checks)
    return Verdict(ACCEPTED, checks)


def _tokens(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", text.lower()))


def similarity(a: str, b: str) -> float:
    """Local duplicate signal; Pinecone replaces this when connected."""
    ta, tb = _tokens(a), _tokens(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


class Ledger:
    """Append-only hash-chained receipts (JSONL). Tamper breaks verify()."""

    _lock = threading.Lock()

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.corrupt_lines = 0

    def entries(self) -> list[dict]:
        if not self.path.exists():
            self.corrupt_lines = 0
            return []
        out, corrupt = [], 0
        for line in self.path.read_text(errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
                if not isinstance(entry, dict) or not isinstance(entry.get("hash"), str) \
                        or not isinstance(entry.get("id"), str) \
                        or not isinstance(entry.get("claim"), str) \
                        or not isinstance(entry.get("verdict"), dict):
                    raise ValueError("wrong shape")
                out.append(entry)
            except (json.JSONDecodeError, ValueError):
                corrupt += 1
        self.corrupt_lines = corrupt
        return out

    def append(self, claim: str, claim_type: str, evidence: dict, verdict: Verdict,
               duplicate_of: str | None = None) -> dict:
        with Ledger._lock:
            return self._append_locked(claim, claim_type, evidence, verdict, duplicate_of)

    def _append_locked(self, claim, claim_type, evidence, verdict, duplicate_of) -> dict:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self.path.with_suffix(".lock")
        with lock_path.open("a+") as lock_fh:
            fcntl.flock(lock_fh, fcntl.LOCK_EX)
            return self._append_inner(claim, claim_type, evidence, verdict, duplicate_of)

    def _append_inner(self, claim, claim_type, evidence, verdict, duplicate_of) -> dict:
        prev = self.entries()
        prev_hash = prev[-1]["hash"] if prev else "0" * 64
        entry = {
            "id": sha256_hex(prev_hash + canonical({"claim": claim, "t": time.time()}))[:16],
            "ts": int(time.time()),
            "claim": claim,
            "claim_type": claim_type,
            "evidence": evidence,
            "evidence_hash": sha256_hex(canonical(evidence)),
            "verdict": verdict.to_dict(),
            "duplicate_of": duplicate_of,
            "prev_hash": prev_hash,
        }
        entry["hash"] = sha256_hex(prev_hash + canonical(entry))
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(canonical(entry) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        return entry

    def verify(self) -> tuple[bool, str]:
        entries = self.entries()
        if self.corrupt_lines:
            return False, f"{self.corrupt_lines} corrupt ledger line(s)"
        prev_hash = "0" * 64
        for i, entry in enumerate(entries):
            if entry.get("prev_hash") != prev_hash:
                return False, f"entry {i}: prev_hash mismatch"
            stored = entry.get("hash")
            body = {k: v for k, v in entry.items() if k != "hash"}
            if sha256_hex(prev_hash + canonical(body)) != stored:
                return False, f"entry {i}: hash mismatch (tampered)"
            if sha256_hex(canonical(entry.get("evidence", {}))) != entry.get("evidence_hash"):
                return False, f"entry {i}: evidence hash mismatch"
            prev_hash = stored
        return True, f"chain valid, {len(entries)} receipt(s)"

    def find_duplicate(self, claim: str, threshold: float = 0.8) -> dict | None:
        best, best_score = None, 0.0
        for entry in self.entries():
            score = similarity(claim, entry.get("claim", ""))
            if score > best_score:
                best, best_score = entry, score
        if best is not None and best_score >= threshold:
            return {"id": best.get("id", ""), "score": round(best_score, 3),
                    "claim": best.get("claim", "")}
        return None
