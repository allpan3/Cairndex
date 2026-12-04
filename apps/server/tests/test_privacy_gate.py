"""Tests for the object-level publication privacy gate."""

from __future__ import annotations

import builtins
import hashlib
import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

_SCRIPT = Path(__file__).resolve().parents[3] / "infra" / "privacy_gate.py"
_spec = importlib.util.spec_from_file_location("privacy_gate", _SCRIPT)
assert _spec is not None and _spec.loader is not None
privacy_gate = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = privacy_gate
_spec.loader.exec_module(privacy_gate)


# Run one deterministic Git command inside a disposable repository
def git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        text=True,
        capture_output=True,
        check=True,
    )
    return result.stdout.strip()


# Create a repository with an identity that is explicitly safe to publish
def initialized_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main", "-q")
    git(repo, "config", "user.name", "Synthetic Contributor")
    git(repo, "config", "user.email", "you@example.com")
    return repo


# Build a credential-shaped value without committing a scanner trigger literally
def github_token() -> str:
    return "gh" + "p_" + "A" * 30


# Detect high-confidence credentials while keeping their bytes out of diagnostics
def test_scans_secrets_without_echoing_them():
    token = github_token()
    findings = privacy_gate.scan_text(f"value={token}", "fixture", [])
    assert findings == ["fixture:1: GitHub credential"]
    assert token not in findings[0]


# Distinguish synthetic home paths and emails from likely owner identifiers
def test_allows_placeholders_and_rejects_personal_identifiers():
    assert privacy_gate.scan_text("/Users/owner/Library you@example.com", "fixture", []) == []
    private_user = "actual" + "-person"
    private_path = "/" + "Users" + f"/{private_user}/Library"
    private_email = private_user + "@invalid" + ".dev"
    findings = privacy_gate.scan_text(f"{private_path} {private_email}", "fixture", [])
    assert "fixture:1: POSIX home path" in findings
    assert "fixture:1: non-placeholder email address" in findings


# Keep an owner-supplied literal redacted even when it causes a failure
def test_private_literal_findings_are_redacted():
    private_value = "owner-only-catalogue-name"
    findings = privacy_gate.scan_text(private_value, "fixture", [private_value])
    assert findings == ["fixture:1: private pattern #1"]
    assert private_value not in findings[0]


# Public syntax may overlap a literal without exempting its value or later text.
def test_signing_key_overlap_keeps_private_occurrences_protected():
    key = "Team" + "Identifier"
    private_value = "identifier"
    assert privacy_gate.scan_text(f"{key}=not set", "fixture", [private_value]) == []
    assert privacy_gate.scan_text(f"{key.lower()}=not set", "fixture", [private_value]) == []
    for text in (f"{key}={private_value}", f"{key}=not set {private_value}"):
        assert privacy_gate.scan_text(text, "fixture", [private_value]) == [
            "fixture:1: private pattern #1"
        ]
    text = f"{key}=not set\n{private_value}"
    assert privacy_gate.scan_text(text, "fixture", [private_value]) == [
        "fixture:2: private pattern #1"
    ]


# Do not generalize the exception to other identifiers or a complete private name.
def test_signing_key_exception_requires_a_proper_substring_of_the_exact_token():
    key = "Team" + "Identifier"
    for text in (f"Private{key}", f"{key}Suffix", f"{key}_private", f"{key}7"):
        assert privacy_gate.scan_text(text, "fixture", ["identifier"]) == [
            "fixture:1: private pattern #1"
        ]
    assert privacy_gate.scan_text(key, "fixture", [key]) == ["fixture:1: private pattern #1"]


# A public key does not exempt a whole line from credential or path inspection.
def test_signing_key_does_not_hide_secrets_or_private_paths():
    key = "Team" + "Identifier"
    secret = github_token()
    findings = privacy_gate.scan_text(f"{key}={secret}", "fixture", ["identifier"])
    assert findings == ["fixture:1: GitHub credential"]
    private_name = "owner-only-catalogue-name"
    path = "/private/" + "tmp/" + private_name
    assert privacy_gate.scan_text(path, "fixture", [private_name]) == [
        "fixture:1: private pattern #1"
    ]


# Allow Git identity emails while continuing to scan the commit message
def test_commit_identity_email_is_public_metadata():
    identity_email = "maintainer" + "@invalid" + ".dev"
    metadata = (
        "tree 0000000000000000000000000000000000000000\n"
        f"author Synthetic Maintainer <{identity_email}> 1 +0000\n"
        f"committer Synthetic Maintainer <{identity_email}> 1 +0000\n\n"
        "safe message\n"
    ).encode()
    assert privacy_gate.scan_commit(metadata, "fixture", []) == []

    message = metadata + f"Mention {identity_email} here\n".encode()
    findings = privacy_gate.scan_commit(message, "fixture", [])
    assert findings == ["commit fixture:6: non-placeholder email address"]


# Allow only Dependabot's known GitHub service sign-off, not arbitrary message emails
def test_dependabot_public_service_signoff_is_not_private_content():
    metadata = (
        b"tree 0000000000000000000000000000000000000000\n"
        b"author Synthetic Maintainer <you@example.com> 1 +0000\n"
        b"committer Synthetic Maintainer <you@example.com> 1 +0000\n\n"
        b"Bump a synthetic dependency\n\n"
    )
    service_email = b"support" + b"@github.com"
    trailer = b"Signed-off-by: dependabot[bot] <" + service_email + b">\n"
    assert privacy_gate.scan_commit(metadata + trailer, "fixture", []) == []

    mention = metadata + b"Mention " + service_email + b" here\n"
    assert privacy_gate.scan_commit(mention, "fixture", []) == [
        "commit fixture:7: non-placeholder email address"
    ]

    other_signer = metadata + b"Signed-off-by: other[bot] <" + service_email + b">\n"
    assert privacy_gate.scan_commit(other_signer, "fixture", []) == [
        "commit fixture:7: non-placeholder email address"
    ]


# Never echo diagnostics derived from private input at the publication boundary
def test_failure_report_withholds_finding_details(capsys):
    private_derived_finding = "fixture:1: owner-only-catalogue-name"
    assert privacy_gate.report([private_derived_finding], "fixture", 1) == 1
    captured = capsys.readouterr()
    assert "1 private-content finding(s); details withheld" in captured.err
    assert private_derived_finding not in captured.err


# Require review for flag-like files and new repository-root entries
def test_path_policy_catches_incident_shapes():
    allowlist = privacy_gate.load_allowlist()
    flag_findings = privacy_gate.scan_path("-D", "path", allowlist, [])
    root_findings = privacy_gate.scan_path("private-scratch", "path", allowlist, [])
    assert "path: flag-like path component" in flag_findings
    assert "path: unreviewed repository-root entry" in root_findings


# Reject the two shapes that reached a commit unnoticed on 2026-09-02
def test_artifact_and_vendored_paths_are_rejected():
    allowlist = privacy_gate.load_allowlist()
    findings = privacy_gate.scan_publication_policy(
        [
            "apps/desktop/vendor/muda/src/lib.rs",
            "apps/desktop/vendor/muda/target/debug/deps/muda.rmeta",
            "apps/web/node_modules/left-pad/index.js",
            # Outside an artifact directory, so this exercises the suffix rule
            # alone — each path reports the first rule it breaks, not all of them.
            "apps/desktop/prebuilt/libmuda.rlib",
            "apps/server/src/cairndex/main.py",
        ],
        added_bytes=1024,
        allowlist=allowlist,
    )
    rules = {item.removeprefix(privacy_gate.POLICY_PREFIX).split(":")[0] for item in findings}
    assert {"artifact-output", "undeclared-vendoring", "compiled-output"} <= rules
    # A finding carries a rule id and a tally, nothing else. A path can itself be
    # user data — a filename out of the owner's library — so none may appear, and
    # every rule id must exist in the table the reporter prints from.
    assert not any("muda" in item or "left-pad" in item or "prebuilt" in item for item in findings)
    assert rules <= set(privacy_gate.POLICY_RULES)


# A vendored tree is a decision, not a surprise: declared, it passes
def test_declared_vendored_tree_is_allowed():
    base = privacy_gate.load_allowlist()
    declared = privacy_gate.PrivacyAllowlist(
        root_entries=base.root_entries,
        binaries=base.binaries,
        vendored_trees=(
            privacy_gate.VendoredTree(
                prefix="apps/desktop/vendor/muda",
                purpose="test fixture",
                provenance="test fixture",
            ),
        ),
    )
    assert (
        privacy_gate.scan_publication_policy(
            ["apps/desktop/vendor/muda/src/lib.rs"], added_bytes=1, allowlist=declared
        )
        == []
    )


# Trip on volume alone, whatever the files contain: `git add -A` once staged
# 1,876 files of build output, and only a private-pattern match stopped it
def test_bulk_add_and_byte_budget_are_tripwires():
    allowlist = privacy_gate.load_allowlist()
    many = [
        f"apps/web/src/generated/file{index}.ts"
        for index in range(privacy_gate.MAX_SCANNED_PATHS + 1)
    ]
    bulk = privacy_gate.scan_publication_policy(many, added_bytes=0, allowlist=allowlist)
    assert any(item.startswith(f"{privacy_gate.POLICY_PREFIX}bulk-add:") for item in bulk)

    heavy = privacy_gate.scan_publication_policy(
        ["apps/web/src/App.tsx"],
        added_bytes=privacy_gate.MAX_ADDED_BYTES + 1,
        allowlist=allowlist,
    )
    assert any(item.startswith(f"{privacy_gate.POLICY_PREFIX}byte-budget:") for item in heavy)

    assert (
        privacy_gate.scan_publication_policy(
            ["apps/web/src/App.tsx"], added_bytes=1024, allowlist=allowlist
        )
        == []
    )


# A whole-history audit is not a bulk add: it is the repository
def test_volume_tripwires_do_not_apply_to_history_audits():
    allowlist = privacy_gate.load_allowlist()
    many = [f"apps/web/src/file{index}.ts" for index in range(privacy_gate.MAX_SCANNED_PATHS + 1)]
    assert (
        privacy_gate.scan_publication_policy(
            many,
            added_bytes=privacy_gate.MAX_ADDED_BYTES * 40,
            allowlist=allowlist,
            enforce_volume=False,
        )
        == []
    )
    # …but the path rules still hold there, since build output and undeclared
    # vendoring are wrong at any point in history.
    assert privacy_gate.scan_publication_policy(
        ["apps/web/node_modules/left-pad/index.js"],
        added_bytes=0,
        allowlist=allowlist,
        enforce_volume=False,
    )


# A file edited in every commit of a long branch is one file, not one per commit
def test_byte_budget_counts_each_path_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(privacy_gate, "MAX_ADDED_BYTES", 8 * 1024)
    repo = initialized_repo(tmp_path)
    (repo / "readme.md").write_text("synthetic\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "initial synthetic fixture")
    base = git(repo, "rev-parse", "HEAD")

    def budget_findings() -> list[str]:
        findings, _, _ = privacy_gate.scan_range(
            repo, "HEAD", base, False, privacy_gate.load_allowlist(), []
        )
        return [item for item in findings if "byte-budget" in item]

    # Four 3 KiB versions of one file: 12 KiB of blobs, but 3 KiB of content
    for index in range(4):
        (repo / "notes.md").write_text(f"version {index}\n" * 300, encoding="utf-8")
        git(repo, "add", "notes.md")
        git(repo, "commit", "-qm", f"edit {index}")
    assert budget_findings() == []

    # Four new 3 KiB files are 12 KiB of content
    for index in range(4):
        (repo / f"page{index}.md").write_text(f"page {index}\n" * 400, encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "add pages")
    assert budget_findings() != []


# Name the rule that fired while still withholding private detail
def test_policy_findings_are_printed_and_private_ones_are_not(capsys):
    status = privacy_gate.report(
        [
            f"{privacy_gate.POLICY_PREFIX}artifact-output:2",
            "blob abc123: private literal in a filename",
        ],
        "2 staged paths",
        2,
    )
    captured = capsys.readouterr()
    assert status == 1
    assert "build, dependency, or cache output must never be committed (2)" in captured.err
    assert "1 private-content finding(s); details withheld" in captured.err
    assert "private literal in a filename" not in captured.err


# An id this file does not know is withheld, not printed: unknown means unsafe,
# and a policy finding must never become a channel for scanned content
def test_unknown_policy_ids_and_smuggled_text_are_withheld(capsys):
    status = privacy_gate.report(
        [
            f"{privacy_gate.POLICY_PREFIX}not-a-rule:/Volumes/library/private.mkv",
            f"{privacy_gate.POLICY_PREFIX}artifact-output:/Volumes/library/private.mkv",
        ],
        "2 staged paths",
        2,
    )
    captured = capsys.readouterr()
    assert status == 1
    assert "private.mkv" not in captured.err
    assert "2 private-content finding(s); details withheld" in captured.err


# This repository vendors nothing today, and the gate should say so
def test_repository_declares_no_vendored_trees():
    assert privacy_gate.load_allowlist().vendored_trees == ()


# Declarations land before their assets; verify every asset already present.
def test_real_binary_allowlist_matches_repository_assets():
    allowlist = privacy_gate.load_allowlist()
    # A path can have several approved historical versions. Its current bytes
    # must match one exact path/digest pair, not every past version at once.
    approved: dict[str, set[str]] = {}
    for allowance in allowlist.binaries.values():
        for relative_path in allowance.paths:
            approved.setdefault(relative_path, set()).add(allowance.sha256)
    for relative_path, digests in approved.items():
        path = _SCRIPT.parent.parent / relative_path
        if not path.exists():
            continue
        data = path.read_bytes()
        assert hashlib.sha256(data).hexdigest() in digests
        assert privacy_gate.scan_blob(data, "fixture", {relative_path}, allowlist, []) == []


# A declaration-only first commit grants only the reviewed bytes at the reviewed path.
def test_binary_declaration_can_precede_exact_asset(tmp_path: Path):
    repo = initialized_repo(tmp_path)
    data = b"\x89PNG\r\n\x1a\n" + b"synthetic bytes"
    relative_path = "docs/screenshot.png"
    declaration = repo / ".github" / "privacy-allowlist.json"
    declaration.parent.mkdir()
    declaration.write_text(
        json.dumps(
            {
                "schema": 1,
                "allowed_root_entries": [".github", "docs"],
                "binaries": [
                    {
                        "sha256": hashlib.sha256(data).hexdigest(),
                        "paths": [relative_path],
                        "purpose": "Synthetic publication fixture",
                        "provenance": "Generated in this test",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    allowlist = privacy_gate.load_allowlist(declaration)
    git(repo, "add", ".github/privacy-allowlist.json")
    assert not (repo / relative_path).exists()
    assert privacy_gate.scan_staged(repo, allowlist, []) == ([], 1)
    git(repo, "commit", "-qm", "declare synthetic asset")
    base = git(repo, "rev-parse", "HEAD")

    asset = repo / relative_path
    asset.parent.mkdir()
    asset.write_bytes(data)
    git(repo, "add", relative_path)
    assert privacy_gate.scan_staged(repo, allowlist, []) == ([], 1)
    git(repo, "commit", "-qm", "add exact synthetic asset")
    assert privacy_gate.scan_range(repo, "HEAD", base, False, allowlist, []) == ([], 1, 1)

    asset.write_bytes(data + b"changed")
    git(repo, "add", relative_path)
    assert privacy_gate.scan_staged(repo, allowlist, [])[0]
    git(repo, "restore", "--staged", relative_path)
    (repo / "docs" / "other.png").write_bytes(data)
    git(repo, "add", "docs/other.png")
    assert privacy_gate.scan_staged(repo, allowlist, [])[0]


# Reject an opaque payload even when its path has no media extension
def test_unreviewed_binary_is_fatal():
    allowlist = privacy_gate.load_allowlist()
    data = b"\x89PNG\r\n\x1a\n" + b"synthetic bytes"
    findings = privacy_gate.scan_blob(data, "fixture", {"docs/evidence"}, allowlist, [])
    assert findings == [f"blob fixture: unreviewed binary blob {hashlib.sha256(data).hexdigest()}"]


# Scan blobs from intermediate commits even when the final tree deleted them
def test_range_scan_finds_a_deleted_secret_blob(tmp_path: Path):
    repo = initialized_repo(tmp_path)
    docs = repo / "docs"
    docs.mkdir()
    (docs / "readme.md").write_text("synthetic\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "initial synthetic fixture")
    base = git(repo, "rev-parse", "HEAD")

    (docs / "temporary.md").write_text(github_token(), encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "temporarily add fixture")
    (docs / "temporary.md").unlink()
    git(repo, "add", "-u")
    git(repo, "commit", "-qm", "remove fixture")

    findings, commits, blobs = privacy_gate.scan_range(
        repo,
        "HEAD",
        base,
        False,
        privacy_gate.load_allowlist(),
        [],
    )
    assert commits == 2
    assert blobs >= 1
    assert any("GitHub credential" in finding for finding in findings)


# Fail closed when Git ignores -z, instead of passing a scan that read no blobs
def test_range_scan_rejects_newline_delimited_object_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    repo = initialized_repo(tmp_path)
    docs = repo / "docs"
    docs.mkdir()
    (docs / "readme.md").write_text("synthetic\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "initial synthetic fixture")
    base = git(repo, "rev-parse", "HEAD")
    (docs / "temporary.md").write_text(github_token(), encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "add fixture")

    real_git = privacy_gate._git

    # Git 2.43 accepts -z for rev-list --objects but still prints "oid path\n"
    def git_without_nul_objects(repo_root: Path, *args: str, **kwargs: object) -> bytes:
        if args[:3] == ("rev-list", "--objects", "-z"):
            return real_git(repo_root, "rev-list", "--objects", *args[3:])
        return real_git(repo_root, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(privacy_gate, "_git", git_without_nul_objects)
    with pytest.raises(SystemExit, match="not NUL-delimited"):
        privacy_gate.scan_range(repo, "HEAD", base, False, privacy_gate.load_allowlist(), [])


# Scan the exact index bytes before Git creates a reachable commit
def test_staged_scan_rejects_new_binary(tmp_path: Path):
    repo = initialized_repo(tmp_path)
    docs = repo / "docs"
    docs.mkdir()
    (docs / "evidence").write_bytes(b"\x89PNG\r\n\x1a\n" + b"synthetic bytes")
    git(repo, "add", ".")

    findings, paths = privacy_gate.scan_staged(repo, privacy_gate.load_allowlist(), [])
    assert paths == 1
    assert any("unreviewed binary blob" in finding for finding in findings)


# Scan exact PR metadata and commit coordinates from the GitHub event payload
def test_github_event_scans_pr_title_and_deleted_blobs(tmp_path: Path):
    repo = initialized_repo(tmp_path)
    docs = repo / "docs"
    docs.mkdir()
    (docs / "readme.md").write_text("synthetic\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "initial synthetic fixture")
    base = git(repo, "rev-parse", "HEAD")
    (docs / "temporary.md").write_text("clean fixture\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "add clean fixture")
    head = git(repo, "rev-parse", "HEAD")

    event_path = tmp_path / "event.json"
    event_path.write_text(
        json.dumps(
            {
                "pull_request": {
                    "base": {"sha": base},
                    "head": {"sha": head, "ref": "feature/synthetic"},
                    "title": github_token(),
                    "body": "Synthetic PR body",
                }
            }
        ),
        encoding="utf-8",
    )
    findings, summary = privacy_gate.scan_github_event(
        repo, event_path, privacy_gate.load_allowlist(), []
    )
    assert "1 PR commits" in summary
    assert "PR title:1: GitHub credential" in findings


# Install hooks without ever placing the local pattern profile in the worktree
def test_installer_uses_git_private_storage(tmp_path: Path):
    repo = initialized_repo(tmp_path)
    assert privacy_gate.install_hooks(repo) == 0
    assert git(repo, "config", "--get", "core.hooksPath") == ".githooks"
    pattern_path = repo / ".git" / "cairndex-private-patterns"
    assert pattern_path.is_file()
    assert str(repo) in pattern_path.read_text(encoding="utf-8")
    assert not (repo / "cairndex-private-patterns").exists()


# A linked worktree, such as one an agent creates per thread, reads the clone's one file
def test_linked_worktree_reads_the_clone_pattern_file(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("CAIRNDEX_PRIVACY_PATTERNS_FILE", raising=False)
    repo = initialized_repo(tmp_path)
    (repo / "README.md").write_text("synthetic\n", encoding="utf-8")
    git(repo, "add", "README.md")
    git(repo, "commit", "-q", "-m", "synthetic base")
    (repo / ".git" / "cairndex-private-patterns").write_text(
        "synthetic-private-literal\n", encoding="utf-8"
    )
    worktree = tmp_path / "linked"
    git(repo, "worktree", "add", "-q", "--detach", str(worktree))
    patterns = privacy_gate.load_private_patterns(worktree, [], True)
    assert patterns == ["synthetic-private-literal"]


def _block_pyyaml(monkeypatch: pytest.MonkeyPatch) -> None:
    real_import = builtins.__import__
    real_import_module = privacy_gate.importlib.import_module

    def guarded_import(name: str, *args: object, **kwargs: object) -> object:
        if name == "yaml":
            raise ImportError("PyYAML blocked to exercise Ruby/yq fallback")
        return real_import(name, *args, **kwargs)  # type: ignore[arg-type]

    def guarded_import_module(name: str, package: str | None = None) -> object:
        if name == "yaml":
            raise ImportError("PyYAML blocked to exercise Ruby/yq fallback")
        return real_import_module(name, package)

    monkeypatch.setattr(builtins, "__import__", guarded_import)
    monkeypatch.setattr(privacy_gate.importlib, "import_module", guarded_import_module)


def test_tracked_privacy_workflows_keep_unprivileged_trigger_and_trusted_workflow_run(
    monkeypatch: pytest.MonkeyPatch,
):
    repo_root = _SCRIPT.parents[1]
    trigger_bytes = (repo_root / privacy_gate.TRIGGER_WORKFLOW_PATH).read_bytes()
    assert privacy_gate.validate_trigger_workflow(trigger_bytes)
    if shutil.which("ruby") is not None or shutil.which("yq") is not None:
        _block_pyyaml(monkeypatch)
        assert privacy_gate.validate_trigger_workflow(trigger_bytes)

    privacy_doc = yaml.load(
        (repo_root / ".github/workflows/privacy.yml").read_text(encoding="utf-8"),
        Loader=yaml.BaseLoader,
    )
    assert "pull_request_target" not in privacy_doc["on"]
    assert privacy_doc["on"]["workflow_run"] == {
        "workflows": [privacy_gate.TRIGGER_WORKFLOW_NAME],
        "types": ["completed"],
    }
    assert set(privacy_doc["on"]) >= {"workflow_run", "push", "workflow_dispatch"}
    assert privacy_doc["permissions"] == {"contents": "read", "statuses": "write"}
    assert "github.event.workflow_run.head_sha" in privacy_doc["concurrency"]["group"]
    checkout = privacy_doc["jobs"]["privacy"]["steps"][0]
    assert checkout["with"]["fetch-depth"] == "0"
    assert checkout["with"]["persist-credentials"] == "false"
    assert checkout["with"]["ref"] == "${{ github.sha }}"


def test_validate_trigger_workflow_rejects_weakened_or_filtered_variants(
    monkeypatch: pytest.MonkeyPatch,
):
    valid_text = (_SCRIPT.parents[1] / privacy_gate.TRIGGER_WORKFLOW_PATH).read_text(
        encoding="utf-8"
    )
    bad_variants = [
        valid_text.replace(", edited", ""),
        valid_text.replace(", ready_for_review", ""),
        valid_text.replace(
            "types: [opened, synchronize, reopened, edited, ready_for_review]",
            "types: [opened, synchronize, reopened, edited, ready_for_review]\n"
            "    paths-ignore: ['docs/**']",
        ),
        valid_text.replace(privacy_gate.TRIGGER_WORKFLOW_NAME, "Other trigger"),
        valid_text.replace("permissions: {}", "permissions:\n  contents: read"),
        valid_text.replace(
            "privacy-trigger-${{ github.event.pull_request.number }}",
            "privacy-trigger-shared",
        ),
        valid_text.replace(
            "    runs-on: ubuntu-latest",
            "    if: github.event.action == 'opened'\n    runs-on: ubuntu-latest",
        ),
        valid_text.replace(
            '      - run: ":"',
            "      - uses: actions/checkout@v7\n        run: ':'",
        ),
        valid_text.replace(
            '      - run: ":"',
            "      - if: false\n        run: ':'",
        ),
        valid_text.replace('      - run: ":"', '      - run: "   "'),
        valid_text + "env:\n  EXTRA: '1'\n",
        "not: [valid: yaml",
    ]
    for variant in bad_variants:
        assert not privacy_gate.validate_trigger_workflow(variant.encode("utf-8"))
    assert not privacy_gate.validate_trigger_workflow(b"\xff\xfe")

    if shutil.which("ruby") is not None or shutil.which("yq") is not None:
        _block_pyyaml(monkeypatch)
        for variant in bad_variants:
            assert not privacy_gate.validate_trigger_workflow(variant.encode("utf-8"))


def test_scan_github_event_validates_modified_trigger_workflow(tmp_path: Path):
    repo = initialized_repo(tmp_path)
    allowlist_dest = repo / ".github" / "privacy-allowlist.json"
    allowlist_dest.parent.mkdir(parents=True)
    allowlist_dest.write_text(
        (_SCRIPT.parents[1] / ".github" / "privacy-allowlist.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    trigger_path = repo / privacy_gate.TRIGGER_WORKFLOW_PATH
    trigger_path.parent.mkdir(parents=True, exist_ok=True)
    valid_bytes = (_SCRIPT.parents[1] / privacy_gate.TRIGGER_WORKFLOW_PATH).read_bytes()
    trigger_path.write_bytes(valid_bytes)
    (repo / "docs").mkdir()
    (repo / "docs" / "readme.md").write_text("synthetic\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "base with trigger workflow")
    base = git(repo, "rev-parse", "HEAD")

    (repo / "docs" / "readme.md").write_text("synthetic update\n", encoding="utf-8")
    git(repo, "add", "docs/readme.md")
    git(repo, "commit", "-qm", "unrelated doc change")
    clean_head = git(repo, "rev-parse", "HEAD")

    def scan_pr(head: str) -> list[str]:
        event_path = tmp_path / f"event-{head[:8]}.json"
        event_path.write_text(
            json.dumps(
                {
                    "pull_request": {
                        "base": {"sha": base},
                        "head": {"sha": head, "ref": "feature/synthetic"},
                        "title": "Synthetic PR",
                        "body": "Synthetic body",
                    }
                }
            ),
            encoding="utf-8",
        )
        findings, _ = privacy_gate.scan_github_event(
            repo, event_path, privacy_gate.load_allowlist(), []
        )
        return findings

    assert scan_pr(clean_head) == []

    weakened = valid_bytes.decode("utf-8").replace(", edited", "")
    trigger_path.write_text(weakened, encoding="utf-8")
    git(repo, "add", privacy_gate.TRIGGER_WORKFLOW_PATH)
    git(repo, "commit", "-qm", "weaken trigger workflow")
    assert f"{privacy_gate.POLICY_PREFIX}invalid-privacy-trigger:1" in scan_pr(
        git(repo, "rev-parse", "HEAD")
    )

    trigger_path.unlink()
    trigger_path.symlink_to("../privacy.yml")
    git(repo, "add", privacy_gate.TRIGGER_WORKFLOW_PATH)
    git(repo, "commit", "-qm", "replace trigger with symlink")
    assert f"{privacy_gate.POLICY_PREFIX}invalid-privacy-trigger:1" in scan_pr(
        git(repo, "rev-parse", "HEAD")
    )

    trigger_path.unlink()
    git(repo, "add", "-u")
    git(repo, "commit", "-qm", "delete trigger workflow")
    assert f"{privacy_gate.POLICY_PREFIX}invalid-privacy-trigger:1" in scan_pr(
        git(repo, "rev-parse", "HEAD")
    )


def test_resolve_workflow_run_handles_fork_prs_pagination_and_stale_heads(tmp_path: Path):
    base_sha = "a" * 40
    head_sha = "b" * 40
    other_sha = "c" * 40
    events_dir = tmp_path / "pr-events"
    events_dir.mkdir()
    (events_dir / "stale.json").write_text("{}", encoding="utf-8")

    event_path = tmp_path / "workflow_run.json"
    event_path.write_text(
        json.dumps(
            {
                "workflow_run": {
                    "event": "pull_request",
                    "head_sha": head_sha.upper(),
                    # GitHub omits pull_requests on fork PR workflow_run events.
                    "pull_requests": [],
                }
            }
        ),
        encoding="utf-8",
    )
    open_prs_path = tmp_path / "open-prs.json"
    open_prs_path.write_text(
        json.dumps(
            [
                [
                    {
                        "number": 12,
                        "title": "Other PR",
                        "body": "Body",
                        "base": {"sha": base_sha},
                        "head": {"sha": other_sha, "ref": "other"},
                    }
                ],
                [
                    {
                        "number": 156,
                        "title": "Synthetic fork PR",
                        "body": "Synthetic body",
                        "base": {"sha": base_sha},
                        "head": {"sha": head_sha, "ref": "fork-branch"},
                    },
                    {
                        "number": 99,
                        "title": "Duplicate head PR",
                        "body": "Synthetic body",
                        "base": {"sha": base_sha},
                        "head": {"sha": head_sha, "ref": "mirror-branch"},
                    },
                ],
            ]
        ),
        encoding="utf-8",
    )

    has_prs, resolved_head, numbers = privacy_gate.resolve_workflow_run(
        event_path, open_prs_path, events_dir
    )
    assert has_prs is True
    assert resolved_head == head_sha
    assert numbers == [99, 156]
    assert not (events_dir / "stale.json").exists()
    assert sorted(path.name for path in events_dir.glob("*.json")) == [
        "000099.json",
        "000156.json",
    ]

    # Non-matching head_sha (e.g. PR force-pushed or closed) resolves cleanly to no PRs.
    open_prs_path.write_text(
        json.dumps(
            [
                [
                    {
                        "number": 156,
                        "base": {"sha": base_sha},
                        "head": {"sha": other_sha, "ref": "updated-branch"},
                    }
                ]
            ]
        ),
        encoding="utf-8",
    )
    assert privacy_gate.resolve_workflow_run(event_path, open_prs_path, events_dir) == (
        False,
        None,
        [],
    )
    assert list(events_dir.glob("*.json")) == []

    # Non-pull_request workflow_run events are ignored.
    event_path.write_text(
        json.dumps({"workflow_run": {"event": "push", "head_sha": head_sha}}),
        encoding="utf-8",
    )
    assert privacy_gate.resolve_workflow_run(event_path, open_prs_path, events_dir) == (
        False,
        None,
        [],
    )


def test_fetch_pr_events_and_scan_github_events_dir(tmp_path: Path):
    upstream = tmp_path / "upstream.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", "-q", str(upstream)], check=True)

    work_parent = tmp_path / "work"
    work_parent.mkdir()
    work = initialized_repo(work_parent)
    (work / ".github").mkdir()
    (work / ".github" / "privacy-allowlist.json").write_text(
        (_SCRIPT.parents[1] / ".github" / "privacy-allowlist.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (work / "docs").mkdir()
    (work / "docs" / "readme.md").write_text("synthetic\n", encoding="utf-8")
    git(work, "add", ".")
    git(work, "commit", "-qm", "base")
    base_sha = git(work, "rev-parse", "HEAD")
    git(work, "remote", "add", "origin", str(upstream))
    git(work, "push", "-q", "origin", f"{base_sha}:refs/heads/main")

    (work / "docs" / "pr.md").write_text("synthetic pr content\n", encoding="utf-8")
    git(work, "add", "docs/pr.md")
    git(work, "commit", "-qm", "pr commit")
    head_sha = git(work, "rev-parse", "HEAD")
    git(work, "push", "-q", "origin", f"{head_sha}:refs/pull/42/head")

    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-b", "main", "-q", str(upstream), str(clone)], check=True)
    clone_allowlist = privacy_gate.load_allowlist(clone / ".github" / "privacy-allowlist.json")
    events_dir = tmp_path / "events"
    events_dir.mkdir()
    (events_dir / "000042.json").write_text(
        json.dumps(
            {
                "pull_request": {
                    "number": 42,
                    "base": {"sha": base_sha},
                    "head": {"sha": head_sha, "ref": "feature/synthetic"},
                    "title": "Synthetic PR",
                    "body": "Synthetic body",
                }
            }
        ),
        encoding="utf-8",
    )

    assert privacy_gate.fetch_pr_events(clone, events_dir) == 1
    findings, summary = privacy_gate.scan_github_events_dir(clone, events_dir, clone_allowlist, [])
    assert findings == []
    assert "1 PR commits" in summary

    # Also fail closed if any resolved PR in the directory has sensitive PR metadata.
    (events_dir / "000043.json").write_text(
        json.dumps(
            {
                "pull_request": {
                    "number": 43,
                    "base": {"sha": base_sha},
                    "head": {"sha": head_sha, "ref": "feature/synthetic"},
                    "title": github_token(),
                    "body": "Synthetic body",
                }
            }
        ),
        encoding="utf-8",
    )
    findings, summary = privacy_gate.scan_github_events_dir(clone, events_dir, clone_allowlist, [])
    assert "PR title:1: GitHub credential" in findings
    assert "2 PR events" in summary

    # CLI flags used by .github/workflows/privacy.yml work end-to-end.
    cli_events = tmp_path / "cli-events"
    wf_event = tmp_path / "wf-event.json"
    open_prs = tmp_path / "open-prs.json"
    wf_event.write_text(
        json.dumps({"workflow_run": {"event": "pull_request", "head_sha": head_sha}}),
        encoding="utf-8",
    )
    open_prs.write_text(
        json.dumps(
            [
                [
                    {
                        "number": 42,
                        "base": {"sha": base_sha},
                        "head": {"sha": head_sha, "ref": "feature/synthetic"},
                        "title": "Synthetic PR",
                        "body": "Synthetic body",
                    }
                ]
            ]
        ),
        encoding="utf-8",
    )
    resolved = subprocess.run(
        [
            sys.executable,
            str(_SCRIPT),
            "--resolve-workflow-run",
            str(wf_event),
            "--open-prs-file",
            str(open_prs),
            "--output-events-dir",
            str(cli_events),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert resolved.stdout.splitlines() == [
        "has_prs=true",
        f"head_sha={head_sha}",
        "pr_numbers=42",
    ]
    subprocess.run(
        [
            sys.executable,
            str(_SCRIPT),
            "--fetch-pr-events",
            str(cli_events),
            "--repo-root",
            str(clone),
        ],
        check=True,
    )
    scanned = subprocess.run(
        [
            sys.executable,
            str(_SCRIPT),
            "--github-events-dir",
            str(cli_events),
            "--repo-root",
            str(clone),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert scanned.returncode == 0, scanned.stderr
    assert "privacy gate OK: 1 PR commits" in scanned.stdout
