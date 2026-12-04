"""Fail closed when a Git publication range contains likely private material.

The gate scans Git objects rather than only the final working tree. That matters
because a secret or screenshot introduced and deleted by a later commit remains
reachable through the pull-request commit graph. Generic high-confidence rules
run everywhere; a local untracked pattern file adds owner-specific literals
without publishing those private values in this repository.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import os
import re
import subprocess
import sys
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
ALLOWLIST_PATH = REPO_ROOT / ".github" / "privacy-allowlist.json"
TRIGGER_WORKFLOW_PATH = ".github/workflows/privacy-trigger.yml"
TRIGGER_WORKFLOW_NAME = "Publication privacy trigger"
REQUIRED_PR_TRIGGER_TYPES = frozenset(
    {"opened", "synchronize", "reopened", "edited", "ready_for_review"}
)
MAX_UNREVIEWED_BLOB_BYTES = 1024 * 1024
ZERO_OID = "0" * 40

# Path components that are only ever build output, a dependency tree, or a cache.
# Git ignore rules already cover the ones we know about, but they are not the
# policy: a nested copy the rules do not reach (`apps/desktop/vendor/muda/target`
# slipped through exactly that way), `git add -f`, or a new tool's output
# directory all bypass them. This list is checked against the objects that would
# actually be published, which nothing bypasses.
ARTIFACT_PATH_COMPONENTS = frozenset(
    {
        ".gradle",
        ".mypy_cache",
        ".next",
        ".parcel-cache",
        ".pytest_cache",
        ".ruff_cache",
        ".turbo",
        ".venv",
        "DerivedData",
        "Pods",
        "__pycache__",
        "build",
        "coverage",
        "dist",
        "htmlcov",
        "node_modules",
        "target",
        "venv",
    }
)

# Compiled or packaged output, by extension. Filenames are not trusted for
# *content* elsewhere in this gate, but a name ending in `.rlib` is never source
# whatever the bytes say.
ARTIFACT_PATH_SUFFIXES = (
    ".a",
    ".crate",
    ".dSYM",
    ".dmg",
    ".dylib",
    ".o",
    ".pkg",
    ".pyc",
    ".pyo",
    ".rlib",
    ".rmeta",
    ".so",
    ".whl",
)

# A copy of somebody else's source tree. Not forbidden — declared, with a reason,
# in the allowlist — because vendoring is a real decision with a maintenance cost
# and a licensing tail, and it should never arrive unnoticed inside a commit that
# claims to be about something else (2026-09-02: 438 KB of a patched dependency
# rode into a UI branch and back out again, invisible to this gate).
VENDORED_PATH_COMPONENTS = frozenset({"third-party", "third_party", "vendor", "vendored"})

# Bulk-add tripwires. Not a judgement about what is in the files: a scan this
# large means something was added that nobody chose file by file. `git add -A`
# once staged 1,876 files of a Cargo target directory, and only a private-pattern
# match inside that output stopped the commit — luck, not policy.
MAX_SCANNED_PATHS = 400
MAX_ADDED_BYTES = 8 * 1024 * 1024

# Prefix marking a finding the reporter may print. Its payload is a rule id from
# the closed table below plus an integer, and nothing else: what reaches the
# terminal is therefore a literal owned by this file, never a value derived from
# the objects being scanned. That is structural rather than a promise to write
# careful messages — CodeQL flagged the earlier version, which printed the
# finding string itself, and it was right to: one interpolated path in a policy
# message would have leaked exactly what this gate exists to contain.
POLICY_PREFIX = "policy:"

# Every sentence the gate may print, by rule id. A finding naming an id that is
# not here is treated as private and withheld — unknown means unsafe.
POLICY_RULES = {
    "artifact-output": "build, dependency, or cache output must never be committed",
    "compiled-output": "compiled or packaged output must never be committed",
    "undeclared-vendoring": (
        "undeclared vendored third-party tree; declare it in "
        ".github/privacy-allowlist.json under vendored_trees"
    ),
    "bulk-add": (
        f"more than {MAX_SCANNED_PATHS} paths in one scan; stage what you chose "
        "file by file rather than reaching for `git add -A`"
    ),
    "byte-budget": (
        f"more than {MAX_ADDED_BYTES // 1024} KiB of new content in one scan, "
        "counting each path once at its largest new version"
    ),
    "invalid-privacy-trigger": (
        "pull-request privacy trigger workflow must remain intact and run on all "
        "required pull_request events without filters or extra permissions"
    ),
}

_PLACEHOLDER_USERS = {
    "app",
    "cairndex",
    "example",
    "me",
    "owner",
    "runner",
    "user",
    "username",
    "…",
    "...",
}
_PLACEHOLDER_VALUE_PARTS = {
    "changeme",
    "change-me",
    "example",
    "fake",
    "placeholder",
    "replace-me",
    "sample",
    "synthetic",
    "test",
}
_KNOWN_SECRET_RULES = (
    (
        "private-key material",
        re.compile(r"-----BEGIN (?:[A-Z0-9]+ )?PRIVATE KEY-----"),
    ),
    (
        "GitHub credential",
        re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"),
    ),
    ("AWS access key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    (
        "OpenAI credential",
        re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{20,}\b"),
    ),
    (
        "Slack credential",
        re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{20,}\b"),
    ),
    (
        "Google API credential",
        re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b"),
    ),
)
_QUOTED_SECRET = re.compile(
    r"(?i)\b(?:password|passwd|secret|api[_-]?key|access[_-]?token|auth[_-]?token)"
    r"\s*[:=]\s*(['\"])(?P<value>[^'\"\r\n]{12,})\1"
)
_EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
# A full SHA-1 or SHA-256 object ID, as `git rev-list --objects -z` prints it
_OBJECT_ID = re.compile(rb"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_COMMIT_SHA = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
_POSIX_HOME = re.compile(r"/(?:Users|home)/([^/\s'\"`]+)")
_WINDOWS_HOME = re.compile(r"(?i)\b[A-Z]:\\Users\\([^\\\s'\"`]+)")
# A private literal can be a proper substring of this fixed codesign field name.
# Only the complete public token is exempt; its value and other occurrences are not.
_SIGNING_METADATA_KEY = re.compile(r"(?<!\w)teamidentifier(?!\w)")
_COMMIT_IDENTITY_EMAIL = re.compile(
    r"^(?P<prefix>(?:author|committer) .+ <)[^<>\r\n]+(?P<suffix>> \d+ [+-]\d{4})$",
    re.MULTILINE,
)
_DEPENDABOT_PUBLIC_SIGNOFF_EMAIL = re.compile(
    r"^(?P<prefix>Signed-off-by:[ \t]+dependabot\[bot\][ \t]+<)"
    + r"support"
    + r"@github\.com(?P<suffix>>[ \t]*)$",
    re.IGNORECASE | re.MULTILINE,
)
_BINARY_MAGIC = (
    b"\x89PNG\r\n\x1a\n",
    b"\xff\xd8\xff",
    b"GIF87a",
    b"GIF89a",
    b"%PDF-",
    b"PK\x03\x04",
    b"SQLite format 3\x00",
    b"\x7fELF",
    b"\xca\xfe\xba\xbe",
    b"\xcf\xfa\xed\xfe",
)


# Describe one reviewed binary independently of its filename
@dataclass(frozen=True)
class BinaryAllowance:
    sha256: str
    paths: frozenset[str]
    purpose: str
    provenance: str


# Describe one deliberately vendored third-party tree
@dataclass(frozen=True)
class VendoredTree:
    prefix: str
    purpose: str
    provenance: str


# Hold the repository-root, binary, and vendored-tree publication policy
@dataclass(frozen=True)
class PrivacyAllowlist:
    root_entries: frozenset[str]
    binaries: dict[str, BinaryAllowance]
    vendored_trees: tuple[VendoredTree, ...] = ()


# Run Git with byte-preserving output and a stable repository root
def _git(repo_root: Path, *args: str, input_bytes: bytes | None = None) -> bytes:
    process = subprocess.run(
        ["git", "-c", "core.quotePath=false", *args],
        cwd=repo_root,
        input=input_bytes,
        capture_output=True,
        check=False,
    )
    if process.returncode:
        message = process.stderr.decode("utf-8", errors="replace").strip()
        raise SystemExit(f"git {' '.join(args)} failed: {message}")
    return process.stdout


# Stream Git objects through one process so whole-history audits stay fast
def _cat_objects(repo_root: Path, object_ids: list[str]) -> Iterator[tuple[str, str, bytes]]:
    process = subprocess.Popen(
        ["git", "cat-file", "--batch"],
        cwd=repo_root,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert process.stdin is not None and process.stdout is not None
    try:
        for oid in object_ids:
            process.stdin.write(f"{oid}\n".encode())
            process.stdin.flush()
            header = process.stdout.readline().decode("ascii", errors="replace").strip()
            fields = header.split()
            if len(fields) != 3 or fields[1] == "missing":
                raise SystemExit(f"git cat-file could not read object {oid[:12]}")
            object_type = fields[1]
            size = int(fields[2])
            data = process.stdout.read(size)
            if process.stdout.read(1) != b"\n":
                raise SystemExit("git cat-file returned malformed batch output")
            yield oid, object_type, data
    finally:
        process.stdin.close()
        return_code = process.wait()
        if return_code:
            assert process.stderr is not None
            message = process.stderr.read().decode("utf-8", errors="replace").strip()
            raise SystemExit(f"git cat-file --batch failed: {message}")


# Load the reviewed root-path and immutable binary inventory
def load_allowlist(path: Path = ALLOWLIST_PATH) -> PrivacyAllowlist:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if payload.get("schema") != 1:
        raise SystemExit(f"{path}: unsupported privacy allowlist schema")

    binaries: dict[str, BinaryAllowance] = {}
    for item in payload.get("binaries", []):
        digest = str(item["sha256"]).lower()
        allowance = BinaryAllowance(
            sha256=digest,
            paths=frozenset(str(value) for value in item["paths"]),
            purpose=str(item["purpose"]).strip(),
            provenance=str(item["provenance"]).strip(),
        )
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise SystemExit(f"{path}: invalid binary SHA-256")
        if not allowance.paths or not allowance.purpose or not allowance.provenance:
            raise SystemExit(f"{path}: every binary needs paths, purpose, and provenance")
        if digest in binaries:
            raise SystemExit(f"{path}: duplicate binary SHA-256")
        binaries[digest] = allowance

    vendored: list[VendoredTree] = []
    for item in payload.get("vendored_trees", []):
        tree = VendoredTree(
            prefix=str(item["prefix"]).strip("/"),
            purpose=str(item["purpose"]).strip(),
            provenance=str(item["provenance"]).strip(),
        )
        if not tree.prefix or not tree.purpose or not tree.provenance:
            raise SystemExit(f"{path}: every vendored tree needs prefix, purpose, and provenance")
        vendored.append(tree)

    return PrivacyAllowlist(
        root_entries=frozenset(str(value) for value in payload["allowed_root_entries"]),
        binaries=binaries,
        vendored_trees=tuple(vendored),
    )


# Keep one pattern file per clone, in the Git directory every worktree shares.
# `--git-path` would give each linked worktree its own empty location.
def shared_pattern_path(repo_root: Path) -> Path:
    common_dir = Path(
        _git(repo_root, "rev-parse", "--path-format=absolute", "--git-common-dir")
        .decode("utf-8", errors="strict")
        .strip()
    )
    return common_dir / "cairndex-private-patterns"


# Resolve configured private-literal files without printing their locations
def _configured_pattern_paths(repo_root: Path, explicit: list[Path]) -> list[Path]:
    paths = list(explicit)
    configured = subprocess.run(
        ["git", "config", "--path", "--get-all", "cairndex.privacyPatternsFile"],
        cwd=repo_root,
        capture_output=True,
        check=False,
    )
    if configured.returncode not in {0, 1}:
        raise SystemExit("could not read cairndex.privacyPatternsFile from Git config")
    for raw in configured.stdout.decode("utf-8", errors="strict").splitlines():
        if raw.strip():
            paths.append(Path(raw.strip()).expanduser())

    environment_path = os.environ.get("CAIRNDEX_PRIVACY_PATTERNS_FILE", "").strip()
    if environment_path:
        paths.append(Path(environment_path).expanduser())

    private_git_path = shared_pattern_path(repo_root)
    if private_git_path.exists():
        paths.append(private_git_path)

    unique: list[Path] = []
    for path in paths:
        resolved = path.resolve()
        if resolved not in unique:
            unique.append(resolved)
    return unique


# Load literal private values while keeping them outside Git output
def load_private_patterns(
    repo_root: Path, explicit: list[Path], require_patterns: bool
) -> list[str]:
    patterns: list[str] = []
    for path in _configured_pattern_paths(repo_root, explicit):
        if not path.is_file():
            raise SystemExit("configured private-pattern file is missing")
        for line in path.read_text(encoding="utf-8").splitlines():
            value = line.strip()
            if value and not value.startswith("#"):
                patterns.append(value)

    if require_patterns and not patterns:
        raise SystemExit(
            "no local private patterns configured; run `just install-privacy-hooks` "
            "and populate the private pattern file before publication"
        )
    return patterns


# Identify binary or opaque payloads without trusting a filename extension
def is_binary(data: bytes) -> bool:
    if any(data.startswith(magic) for magic in _BINARY_MAGIC):
        return True
    if b"\x00" in data[:8192]:
        return True
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return True
    return False


# Add high-confidence secret, path, email, and owner-literal findings
def scan_text(text: str, label: str, private_patterns: list[str]) -> list[str]:
    findings: list[str] = []
    for rule_name, pattern in _KNOWN_SECRET_RULES:
        for match in pattern.finditer(text):
            line = text.count("\n", 0, match.start()) + 1
            findings.append(f"{label}:{line}: {rule_name}")

    for match in _QUOTED_SECRET.finditer(text):
        value = match.group("value").casefold()
        if not any(part in value for part in _PLACEHOLDER_VALUE_PARTS):
            line = text.count("\n", 0, match.start()) + 1
            findings.append(f"{label}:{line}: quoted credential-like value")

    for pattern_name, pattern in (
        ("POSIX home path", _POSIX_HOME),
        ("Windows home path", _WINDOWS_HOME),
    ):
        for match in pattern.finditer(text):
            if match.group(1).casefold() not in _PLACEHOLDER_USERS:
                line = text.count("\n", 0, match.start()) + 1
                findings.append(f"{label}:{line}: {pattern_name}")

    for match in _EMAIL.finditer(text):
        address = match.group(0).casefold()
        if not (
            address.startswith("noreply@")
            or address.endswith("@users.noreply.github.com")
            or address == "noreply@github.com"
            or address.endswith("@example.com")
            or address.endswith("@example.org")
            or address.endswith("@example.net")
            or re.search(r"@\d+x\.[a-z0-9]+$", address)
        ):
            line = text.count("\n", 0, match.start()) + 1
            findings.append(f"{label}:{line}: non-placeholder email address")

    folded = text.casefold()
    signing_keys = [match.span() for match in _SIGNING_METADATA_KEY.finditer(folded)]
    for index, private_pattern in enumerate(private_patterns, start=1):
        needle = private_pattern.casefold()
        start = folded.find(needle)
        while start >= 0:
            if any(
                begin <= start and start + len(needle) <= end and len(needle) < end - begin
                for begin, end in signing_keys
            ):
                start = folded.find(needle, start + 1)
                continue
            line = text.count("\n", 0, start) + 1
            findings.append(f"{label}:{line}: private pattern #{index}")
            break
    return findings


# Scan commit messages and metadata while accepting standard Git identity emails
def scan_commit(data: bytes, oid: str, private_patterns: list[str]) -> list[str]:
    metadata = data.decode("utf-8", errors="replace")
    metadata = _COMMIT_IDENTITY_EMAIL.sub(r"\g<prefix>you@example.com\g<suffix>", metadata)
    metadata = _DEPENDABOT_PUBLIC_SIGNOFF_EMAIL.sub(
        r"\g<prefix>noreply@github.com\g<suffix>", metadata
    )
    return scan_text(metadata, f"commit {oid[:12]}", private_patterns)


# Reject suspicious or previously unreviewed publication paths
def scan_path(
    path: str, label: str, allowlist: PrivacyAllowlist, private_patterns: list[str]
) -> list[str]:
    findings = scan_text(path, label, private_patterns)
    if not path or path.startswith("/") or "\x00" in path or "\n" in path or "\r" in path:
        findings.append(f"{label}: malformed or absolute repository path")
        return findings

    parts = PurePosixPath(path).parts
    if parts and parts[0] not in allowlist.root_entries:
        findings.append(f"{label}: unreviewed repository-root entry")
    if any(part.startswith("-") for part in parts):
        findings.append(f"{label}: flag-like path component")
    return findings


# Classify one published path against the artifact and vendoring policy
def _policy_violation(path: str, allowlist: PrivacyAllowlist) -> str | None:
    parts = PurePosixPath(path).parts
    if any(part in ARTIFACT_PATH_COMPONENTS for part in parts):
        return "artifact-output"
    if path.endswith(ARTIFACT_PATH_SUFFIXES) or any(
        part.endswith((".app", ".dSYM")) for part in parts
    ):
        return "compiled-output"
    if any(part in VENDORED_PATH_COMPONENTS for part in parts) and not any(
        path == tree.prefix or path.startswith(f"{tree.prefix}/")
        for tree in allowlist.vendored_trees
    ):
        return "undeclared-vendoring"
    return None


# Enforce what may be published at all, independently of what the bytes contain.
#
# Aggregated on purpose: every string this returns is a rule name and a count, so
# `report` can print it in full. A path is itself potentially private (a filename
# from the owner's library is user data), so no path ever appears here.
def scan_publication_policy(
    paths: Iterable[str],
    added_bytes: int,
    allowlist: PrivacyAllowlist,
    enforce_volume: bool = True,
) -> list[str]:
    counts: dict[str, int] = {}
    total = 0
    for path in paths:
        total += 1
        reason = _policy_violation(path, allowlist)
        if reason is not None:
            counts[reason] = counts.get(reason, 0) + 1

    findings = [f"{POLICY_PREFIX}{rule}:{count}" for rule, count in sorted(counts.items())]
    if not enforce_volume:
        return findings
    if total > MAX_SCANNED_PATHS:
        findings.append(f"{POLICY_PREFIX}bulk-add:{total}")
    if added_bytes > MAX_ADDED_BYTES:
        findings.append(f"{POLICY_PREFIX}byte-budget:{added_bytes // 1024}")
    return findings


# Scan one Git blob and enforce immutable binary provenance
def scan_blob(
    data: bytes,
    oid: str,
    paths: set[str],
    allowlist: PrivacyAllowlist,
    private_patterns: list[str],
) -> list[str]:
    label = f"blob {oid[:12]}"
    digest = hashlib.sha256(data).hexdigest()
    binary = is_binary(data)
    if binary:
        allowance = allowlist.binaries.get(digest)
        if allowance is None:
            return [f"{label}: unreviewed binary blob {digest}"]
        unexpected_paths = paths - set(allowance.paths)
        if unexpected_paths:
            return [f"{label}: allowlisted binary used at an unreviewed path"]
        return []

    findings: list[str] = []
    if len(data) > MAX_UNREVIEWED_BLOB_BYTES:
        findings.append(f"{label}: unreviewed text blob exceeds 1 MiB")
    text = data.decode("utf-8", errors="strict")
    findings.extend(scan_text(text, label, private_patterns))
    return findings


# Resolve annotated tags and other revisions to commit objects
def _commit_oid(repo_root: Path, revision: str) -> str:
    return _git(repo_root, "rev-parse", f"{revision}^{{commit}}").decode().strip()


# Enumerate commits and newly reachable objects for one publication range
def _range_objects(
    repo_root: Path, head: str, base: str | None, all_history: bool
) -> tuple[list[str], dict[str, set[str]]]:
    head_oid = _commit_oid(repo_root, head)
    if all_history:
        revision = head_oid
    else:
        if base is None:
            raise SystemExit("a base revision is required for a range audit")
        base_oid = _commit_oid(repo_root, base)
        merge_base = _git(repo_root, "merge-base", base_oid, head_oid).decode().strip()
        revision = f"{merge_base}..{head_oid}"

    commits = _git(repo_root, "rev-list", "--reverse", revision).decode().splitlines()
    objects: dict[str, set[str]] = {}
    records = _git(repo_root, "rev-list", "--objects", "-z", revision).split(b"\x00")
    current_oid: str | None = None
    for record in records:
        if not record:
            continue
        if record.startswith(b"path="):
            if current_oid is None:
                raise SystemExit("git rev-list returned a path without an object")
            path = record.removeprefix(b"path=").decode("utf-8", errors="surrogateescape")
            objects[current_oid].add(path)
        else:
            # A Git without NUL-delimited --objects output ignores -z and prints
            # newline-delimited "oid path" lines, which would parse as one bogus
            # record: cat-file then reads only its first object and the scan
            # passes without seeing a single blob. Fail closed instead.
            if not _OBJECT_ID.fullmatch(record):
                raise SystemExit(
                    "git rev-list --objects -z output is not NUL-delimited; "
                    "this Git is too old for the privacy gate, so upgrade Git"
                )
            current_oid = record.decode("ascii", errors="strict")
            objects.setdefault(current_oid, set())
    return commits, objects


# Scan every commit, path, and blob that a push or pull request would expose
def scan_range(
    repo_root: Path,
    head: str,
    base: str | None,
    all_history: bool,
    allowlist: PrivacyAllowlist,
    private_patterns: list[str],
) -> tuple[list[str], int, int]:
    commits, objects = _range_objects(repo_root, head, base, all_history)
    findings: list[str] = []
    blob_count = 0
    # Each path counts once, at its largest new version. The budget asks how much
    # content a change adds, and a file edited in many commits is still one file:
    # summing every version made a 49-commit stack that adds 5 MiB count as 35 MiB,
    # because each commit adds a whole new copy of the changelog or the generated
    # API schema. A blob reachable from no path still counts, under its own id.
    largest_version: dict[str, int] = {}
    published_paths: set[str] = set()
    for oid, object_type, data in _cat_objects(repo_root, list(objects)):
        paths = objects[oid]
        published_paths.update(paths)
        for path in paths:
            findings.extend(
                scan_path(path, f"path in object {oid[:12]}", allowlist, private_patterns)
            )
        if object_type == "commit":
            findings.extend(scan_commit(data, oid, private_patterns))
        elif object_type == "blob":
            blob_count += 1
            for key in paths or {oid}:
                largest_version[key] = max(largest_version.get(key, 0), len(data))
            findings.extend(scan_blob(data, oid, paths, allowlist, private_patterns))
    # The volume tripwires ask "did this change add more than anyone chose file by
    # file?", which only means something for an incremental scan. A whole-history
    # audit sees the entire repository — 818 paths and 300 MB of it today — so
    # applying them there would fail every new branch's first push, which is
    # precisely when the hook runs a history audit. The path rules still apply:
    # build output and undeclared vendoring are wrong at any point in history.
    findings.extend(
        scan_publication_policy(
            published_paths,
            sum(largest_version.values()),
            allowlist,
            enforce_volume=not all_history,
        )
    )
    return findings, len(commits), blob_count


# Scan the exact index snapshot before Git creates a commit
def scan_staged(
    repo_root: Path, allowlist: PrivacyAllowlist, private_patterns: list[str]
) -> tuple[list[str], int]:
    paths = [
        value.decode("utf-8", errors="surrogateescape")
        for value in _git(repo_root, "diff", "--cached", "--name-only", "-z").split(b"\x00")
        if value
    ]
    findings: list[str] = []
    staged_bytes = 0
    for path in paths:
        findings.extend(scan_path(path, "staged path", allowlist, private_patterns))
        stage = _git(repo_root, "ls-files", "--stage", "--", path).decode().strip()
        if not stage:
            continue
        oid = stage.split(maxsplit=2)[1]
        data = _git(repo_root, "cat-file", "blob", oid)
        staged_bytes += len(data)
        findings.extend(scan_blob(data, oid, {path}, allowlist, private_patterns))
    findings.extend(scan_publication_policy(paths, staged_bytes, allowlist))
    return findings, len(paths)


# Validate a full Git object ID without returning caller text verbatim
def _validated_sha(value: object, label: str) -> str:
    if not isinstance(value, str):
        raise SystemExit(f"invalid {label}")
    candidate = value.strip().lower()
    if not _COMMIT_SHA.fullmatch(candidate):
        raise SystemExit(f"invalid {label}")
    return candidate


# Normalize YAML 1.1's unquoted `on:` key back to `"on"` when needed
def _normalize_workflow_mapping(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    has_true_key = any(key is True or key == "true" for key in raw)
    if has_true_key and ("on" in raw or (True in raw and "true" in raw)):
        return None
    normalized: dict[str, Any] = {}
    for key, value in raw.items():
        key_name = "on" if (key is True or key == "true") else key
        if not isinstance(key_name, str):
            return None
        normalized[key_name] = value
    return normalized


# Parse YAML with PyYAML when present, or the runner's standard Ruby/yq parsers
def _parse_yaml_mapping(text: str) -> dict[str, Any] | None:
    raw: Any = None
    try:
        yaml_module: Any = importlib.import_module("yaml")

        raw = yaml_module.load(text, Loader=yaml_module.BaseLoader)
    except ImportError:
        loaded = False
        for cmd in (
            ["ruby", "-ryaml", "-rjson", "-e", "puts JSON.generate(YAML.safe_load($stdin.read))"],
            ["yq", "-o=json", "."],
        ):
            try:
                process = subprocess.run(
                    cmd,
                    input=text,
                    text=True,
                    capture_output=True,
                    check=False,
                )
            except OSError:
                continue
            if process.returncode == 0:
                try:
                    raw = json.loads(process.stdout)
                except json.JSONDecodeError:
                    return None
                loaded = True
                break
        if not loaded:
            return None
    except Exception:
        return None
    return _normalize_workflow_mapping(raw)


# Require an untampered unprivileged trigger workflow when a PR modifies it
def validate_trigger_workflow(data: bytes) -> bool:
    try:
        text = data.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return False
    doc = _parse_yaml_mapping(text)
    if doc is None:
        return False
    allowed_top = {"name", "on", "concurrency", "permissions", "jobs"}
    if not set(doc) <= allowed_top:
        return False
    if doc.get("name") != TRIGGER_WORKFLOW_NAME:
        return False
    if doc.get("permissions") != {}:
        return False
    if "concurrency" in doc:
        concurrency = doc["concurrency"]
        if not isinstance(concurrency, dict):
            return False
        if "github.event.pull_request.number" not in str(concurrency.get("group") or ""):
            return False
    on_cfg = doc.get("on")
    if not isinstance(on_cfg, dict) or set(on_cfg) != {"pull_request"}:
        return False
    pr_cfg = on_cfg["pull_request"]
    if not isinstance(pr_cfg, dict) or set(pr_cfg) != {"types"}:
        return False
    types = pr_cfg["types"]
    if not isinstance(types, list) or not all(isinstance(item, str) for item in types):
        return False
    if not set(types) >= REQUIRED_PR_TRIGGER_TYPES:
        return False
    jobs = doc.get("jobs")
    if not isinstance(jobs, dict) or not jobs:
        return False
    allowed_job_keys = {"name", "runs-on", "timeout-minutes", "steps"}
    allowed_step_keys = {"name", "id", "run", "shell"}
    for job in jobs.values():
        if not isinstance(job, dict) or not set(job) <= allowed_job_keys:
            return False
        if not isinstance(job.get("runs-on"), str) or not job["runs-on"].strip():
            return False
        steps = job.get("steps")
        if not isinstance(steps, list) or not steps:
            return False
        has_run = False
        for step in steps:
            if not isinstance(step, dict) or not set(step) <= allowed_step_keys:
                return False
            run_cmd = step.get("run")
            if isinstance(run_cmd, str) and run_cmd.strip():
                has_run = True
        if not has_run:
            return False
    return True


# Reject PR edits that delete or weaken the pull_request trigger workflow
def scan_pr_trigger_workflow(repo_root: Path, base: str, head: str) -> list[str]:
    base_oid = _commit_oid(repo_root, base)
    head_oid = _commit_oid(repo_root, head)
    merge_base = _git(repo_root, "merge-base", base_oid, head_oid).decode().strip()
    changed = _git(
        repo_root,
        "diff",
        "--no-renames",
        "--name-only",
        "-z",
        f"{merge_base}..{head_oid}",
        "--",
        TRIGGER_WORKFLOW_PATH,
    )
    if not changed:
        return []
    tree_entry = _git(repo_root, "ls-tree", "-z", head_oid, "--", TRIGGER_WORKFLOW_PATH).split(
        b"\x00"
    )[0]
    if not tree_entry:
        return [f"{POLICY_PREFIX}invalid-privacy-trigger:1"]
    meta, _, _ = tree_entry.decode("utf-8", errors="replace").partition("\t")
    fields = meta.split()
    if len(fields) != 3 or fields[1] != "blob" or fields[0] not in {"100644", "100755"}:
        return [f"{POLICY_PREFIX}invalid-privacy-trigger:1"]
    data = _git(repo_root, "cat-file", "blob", fields[2])
    if not validate_trigger_workflow(data):
        return [f"{POLICY_PREFIX}invalid-privacy-trigger:1"]
    return []


# Flatten paginated `gh api --paginate --slurp` responses into PR records
def _flatten_open_prs(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        raise SystemExit("open pull-request list must be a JSON array")
    if not raw:
        return []
    if all(isinstance(item, list) for item in raw):
        flattened: list[dict[str, Any]] = []
        for page in raw:
            for item in page:
                if not isinstance(item, dict):
                    raise SystemExit("open pull-request entry must be a JSON object")
                flattened.append(item)
        return flattened
    if all(isinstance(item, dict) for item in raw):
        return list(raw)
    raise SystemExit("open pull-request list has unexpected shape")


# Resolve open PRs matching `workflow_run.head_sha` without using untrusted fork payloads
def resolve_workflow_run(
    event_path: Path, open_prs_path: Path, output_events_dir: Path
) -> tuple[bool, str | None, list[int]]:
    event = json.loads(event_path.read_text(encoding="utf-8"))
    if not isinstance(event, dict):
        raise SystemExit("workflow_run event must be a JSON object")
    workflow_run = event.get("workflow_run")
    if not isinstance(workflow_run, dict):
        raise SystemExit("event is missing workflow_run")
    output_events_dir.mkdir(parents=True, exist_ok=True)
    for existing in output_events_dir.glob("*.json"):
        existing.unlink()

    if str(workflow_run.get("event") or "") != "pull_request":
        return False, None, []

    head_sha = _validated_sha(workflow_run.get("head_sha"), "workflow_run head_sha")
    open_prs = _flatten_open_prs(json.loads(open_prs_path.read_text(encoding="utf-8")))
    matches: list[tuple[int, dict[str, Any]]] = []
    for pr in open_prs:
        pr_head = pr.get("head")
        pr_base = pr.get("base")
        if not isinstance(pr_head, dict) or not isinstance(pr_base, dict):
            continue
        candidate_head = str(pr_head.get("sha") or "").strip().lower()
        if candidate_head != head_sha:
            continue
        number = pr.get("number")
        if not isinstance(number, int) or isinstance(number, bool) or number <= 0:
            raise SystemExit("open pull-request entry has invalid number")
        _validated_sha(pr_base.get("sha"), "PR base sha")
        matches.append((number, pr))

    if not matches:
        return False, None, []

    matches.sort(key=lambda pair: pair[0])
    numbers: list[int] = []
    for number, pr in matches:
        numbers.append(number)
        (output_events_dir / f"{number:06d}.json").write_text(
            json.dumps({"pull_request": pr}), encoding="utf-8"
        )
    return True, head_sha, numbers


# Fetch PR head and base commit objects for resolved workflow_run PR events
def fetch_pr_events(repo_root: Path, events_dir: Path) -> int:
    event_files = sorted(events_dir.glob("*.json"))
    if not event_files:
        raise SystemExit("no resolved PR events to fetch")
    for event_file in event_files:
        payload = json.loads(event_file.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise SystemExit("resolved PR event must be a JSON object")
        pr = payload.get("pull_request")
        if not isinstance(pr, dict):
            raise SystemExit("resolved PR event is missing pull_request")
        number = pr.get("number")
        if not isinstance(number, int) or isinstance(number, bool) or number <= 0:
            raise SystemExit("resolved PR event has invalid number")
        base_sha = _validated_sha((pr.get("base") or {}).get("sha"), "PR base sha")
        head_sha = _validated_sha((pr.get("head") or {}).get("sha"), "PR head sha")
        _git(
            repo_root,
            "fetch",
            "--no-tags",
            "origin",
            f"+refs/pull/{number}/head:refs/privacy-scan/pull/{number}/head",
        )
        for sha in (head_sha, base_sha):
            if (
                subprocess.run(
                    ["git", "cat-file", "-e", f"{sha}^{{commit}}"],
                    cwd=repo_root,
                    capture_output=True,
                    check=False,
                ).returncode
                != 0
            ):
                _git(repo_root, "fetch", "--no-tags", "origin", sha)
    return len(event_files)


# Scan all resolved PR events produced from one workflow_run trigger
def scan_github_events_dir(
    repo_root: Path,
    events_dir: Path,
    allowlist: PrivacyAllowlist,
    private_patterns: list[str],
) -> tuple[list[str], str]:
    event_files = sorted(events_dir.glob("*.json"))
    if not event_files:
        raise SystemExit("no resolved PR events to scan")
    findings: list[str] = []
    summaries: list[str] = []
    for event_file in event_files:
        pr_findings, pr_summary = scan_github_event(
            repo_root, event_file, allowlist, private_patterns
        )
        findings.extend(pr_findings)
        summaries.append(pr_summary)
    if len(summaries) == 1:
        return findings, summaries[0]
    return findings, f"{len(event_files)} PR events ({'; '.join(summaries)})"


# Read pull-request or push coordinates without interpolating untrusted text in a shell
def scan_github_event(
    repo_root: Path,
    event_path: Path,
    allowlist: PrivacyAllowlist,
    private_patterns: list[str],
) -> tuple[list[str], str]:
    event: dict[str, Any] = json.loads(event_path.read_text(encoding="utf-8"))
    if "pull_request" in event:
        pull_request = event["pull_request"]
        if not isinstance(pull_request, dict):
            raise SystemExit("pull_request payload must be a JSON object")
        head_obj = pull_request.get("head")
        base_obj = pull_request.get("base")
        if not isinstance(head_obj, dict) or not isinstance(base_obj, dict):
            raise SystemExit("pull_request payload is missing head or base")
        head_sha = _validated_sha(head_obj.get("sha"), "PR head sha")
        base_sha = _validated_sha(base_obj.get("sha"), "PR base sha")
        findings, commits, blobs = scan_range(
            repo_root,
            head_sha,
            base_sha,
            False,
            allowlist,
            private_patterns,
        )
        findings.extend(scan_pr_trigger_workflow(repo_root, base_sha, head_sha))
        findings.extend(
            scan_text(str(pull_request.get("title") or ""), "PR title", private_patterns)
        )
        findings.extend(scan_text(str(pull_request.get("body") or ""), "PR body", private_patterns))
        findings.extend(scan_text(str(head_obj.get("ref") or ""), "PR branch", private_patterns))
        return findings, f"{commits} PR commits and {blobs} newly reachable blobs"

    before = str(event.get("before") or ZERO_OID)
    after = str(event.get("after") or "HEAD")
    if before == ZERO_OID or not before.strip("0"):
        findings, commits, blobs = scan_range(
            repo_root, after, None, True, allowlist, private_patterns
        )
    else:
        findings, commits, blobs = scan_range(
            repo_root, after, before, False, allowlist, private_patterns
        )
    return findings, f"{commits} pushed commits and {blobs} newly reachable blobs"


# Report only a count because every finding remains derived from sensitive input
def report(findings: list[str], summary: str, private_pattern_count: int) -> int:
    if findings:
        unique = set(findings)
        # Policy findings carry a rule and a count, never a path or its bytes, so
        # printing them is what makes the failure actionable. Everything else is
        # withheld: a finding's detail is the private content itself.
        # Rebuild each printable line from the closed table rather than echoing
        # the finding: the rule id selects a literal, the tally is coerced to an
        # int, and an id this file does not know falls through to the withheld
        # count. Nothing derived from a scanned object can reach stderr here.
        printable: list[str] = []
        private = set()
        for item in unique:
            rule, _, tally = item.removeprefix(POLICY_PREFIX).partition(":")
            sentence = POLICY_RULES.get(rule) if item.startswith(POLICY_PREFIX) else None
            if sentence is None or not tally.isdigit():
                private.add(item)
                continue
            printable.append(f"policy: {sentence} ({int(tally)})")
        print("PRIVACY GATE FAILED", file=sys.stderr)
        for line in sorted(printable):
            print(line, file=sys.stderr)
        if private:
            print(
                f"{len(private)} private-content finding(s); details withheld",
                file=sys.stderr,
            )
        print("No push, pull request, tag, release, or image publication is safe.", file=sys.stderr)
        return 1
    print(f"privacy gate OK: {summary}; {private_pattern_count} private patterns")
    return 0


# Install tracked hooks and initialize the Git-private literal profile
def install_hooks(repo_root: Path) -> int:
    _git(repo_root, "config", "core.hooksPath", ".githooks")
    pattern_path = shared_pattern_path(repo_root)
    if not pattern_path.exists():
        values = {
            str(repo_root),
            f"{repo_root.anchor}{repo_root.parts[1]}/{repo_root.parts[2]}/"
            if len(repo_root.parts) >= 3
            else str(repo_root),
        }
        pattern_path.write_text(
            "# One case-insensitive private literal per line\n"
            "# This file stays inside Git metadata and is never committed\n"
            + "\n".join(sorted(values))
            + "\n",
            encoding="utf-8",
        )
    print("privacy hooks installed; maintain literals in Git's cairndex-private-patterns file")
    return 0


# Parse one explicit audit mode so callers cannot accidentally scan nothing
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--staged", action="store_true", help="scan the current Git index")
    mode.add_argument("--base", help="base revision for a commit-range audit")
    mode.add_argument(
        "--all-history", action="store_true", help="scan all history reachable from --head"
    )
    mode.add_argument("--github-event", type=Path, help="scan a GitHub pull_request or push event")
    mode.add_argument(
        "--github-events-dir",
        type=Path,
        help="scan every resolved GitHub pull-request event JSON in a directory",
    )
    mode.add_argument("--text-file", type=Path, help="scan one commit/PR metadata file")
    mode.add_argument("--install-hooks", action="store_true", help="install tracked local hooks")
    mode.add_argument(
        "--resolve-workflow-run",
        type=Path,
        help="resolve open PR events matching a GitHub workflow_run payload",
    )
    mode.add_argument(
        "--fetch-pr-events",
        type=Path,
        help="fetch commit objects for resolved PR events in a directory",
    )
    parser.add_argument("--head", default="HEAD", help="head revision for range/history audit")
    parser.add_argument("--open-prs-file", type=Path, help="GitHub open PR list JSON file")
    parser.add_argument(
        "--output-events-dir", type=Path, help="directory for resolved PR event JSON files"
    )
    parser.add_argument("--pr-title-file", type=Path, help="scan the proposed pull-request title")
    parser.add_argument("--pr-body-file", type=Path, help="scan the proposed pull-request body")
    parser.add_argument("--label", default="publication text", help="label for --text-file")
    parser.add_argument("--pattern-file", type=Path, action="append", default=[])
    parser.add_argument("--require-private-patterns", action="store_true")
    parser.add_argument("--repo-root", type=Path, default=REPO_ROOT)
    args = parser.parse_args(argv)

    repo_root = args.repo_root.resolve()
    if args.install_hooks:
        return install_hooks(repo_root)
    if args.resolve_workflow_run is not None:
        if args.open_prs_file is None or args.output_events_dir is None:
            raise SystemExit(
                "--resolve-workflow-run requires --open-prs-file and --output-events-dir"
            )
        has_prs, head_sha, pr_numbers = resolve_workflow_run(
            args.resolve_workflow_run, args.open_prs_file, args.output_events_dir
        )
        print(f"has_prs={'true' if has_prs else 'false'}")
        if head_sha is not None:
            print(f"head_sha={head_sha}")
        if pr_numbers:
            print("pr_numbers=" + " ".join(str(number) for number in pr_numbers))
        return 0
    if args.fetch_pr_events is not None:
        fetch_pr_events(repo_root, args.fetch_pr_events)
        return 0
    allowlist = load_allowlist(repo_root / ".github" / "privacy-allowlist.json")
    private_patterns = load_private_patterns(
        repo_root, args.pattern_file, args.require_private_patterns
    )

    findings: list[str]
    summary: str
    if args.staged:
        findings, paths = scan_staged(repo_root, allowlist, private_patterns)
        summary = f"{paths} staged paths"
    elif args.base is not None:
        findings, commits, blobs = scan_range(
            repo_root, args.head, args.base, False, allowlist, private_patterns
        )
        summary = f"{commits} commits and {blobs} newly reachable blobs"
    elif args.all_history:
        findings, commits, blobs = scan_range(
            repo_root, args.head, None, True, allowlist, private_patterns
        )
        summary = f"{commits} commits and {blobs} reachable blobs"
    elif args.github_event:
        findings, summary = scan_github_event(
            repo_root, args.github_event, allowlist, private_patterns
        )
    elif args.github_events_dir:
        findings, summary = scan_github_events_dir(
            repo_root, args.github_events_dir, allowlist, private_patterns
        )
    else:
        text = args.text_file.read_text(encoding="utf-8")
        findings = scan_text(text, args.label, private_patterns)
        summary = args.label

    for label, path in (
        ("proposed PR title", args.pr_title_file),
        ("proposed PR body", args.pr_body_file),
    ):
        if path is not None:
            findings.extend(scan_text(path.read_text(encoding="utf-8"), label, private_patterns))
    return report(findings, summary, len(private_patterns))


if __name__ == "__main__":
    sys.exit(main())
