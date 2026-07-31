"""Deterministic post-execution guard for GAI-native Freecode closeout."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable, List


@dataclass
class GuardResult:
    ok: bool
    failures: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)

    def render_block(self) -> str:
        parts = []
        if self.failures:
            parts.append("failures: " + "; ".join(self.failures))
        if self.warnings:
            parts.append("warnings: " + "; ".join(self.warnings))
        return "BLOCKED: post-exec deterministic guard failed. " + " ".join(parts)


class PostExecGuard:
    def run(
        self,
        changed_files: Iterable[str],
        allowed_write_paths: Iterable[str],
        tests_seen_after_write: bool,
        artifact_paths: Iterable[str] = (),
    ) -> GuardResult:
        changed = [p for p in changed_files if p]
        allowed = {p for p in allowed_write_paths if p}
        artifact_list = [p for p in artifact_paths if p]
        failures: List[str] = []
        warnings: List[str] = []

        out_of_scope = sorted(p for p in changed if allowed and p not in allowed)
        if out_of_scope:
            failures.append(f"changed files outside MutationContract: {', '.join(out_of_scope)}")

        if changed and not tests_seen_after_write:
            failures.append("changed files exist but no test/compile command ran after the last write")

        if changed and not artifact_list:
            warnings.append("changed files have no registered artifact manifest entries")

        return GuardResult(ok=not failures, failures=failures, warnings=warnings)
