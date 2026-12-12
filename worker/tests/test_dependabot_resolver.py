"""Unit and integration-style tests for scripts/dependabot_resolver.py."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import sys
import threading
import time
import types
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent.parent / "scripts"


def _load_script(name: str):
    path = SCRIPTS_DIR / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


dr = _load_script("dependabot_resolver")


def _make_snapshot(
    *,
    label: str = "before",
    commit_sha: str = "abc1234",
    go_vet_ok: bool = True,
    go_tests_passed: tuple[str, ...] = ("github.com/pmgraham/datagrunt-studio/internal/db::TestOpen",),
    go_tests_failed: tuple[str, ...] = (),
    go_tests_skipped: tuple[str, ...] = (),
    py_tests_passed: tuple[str, ...] = ("tests/test_app.py::test_health",),
    py_tests_failed: tuple[str, ...] = (),
    py_tests_skipped: tuple[str, ...] = (),
    ruff_ok: bool = True,
    smoke_ok: bool = True,
    errors: tuple[str, ...] = (),
):
    return dr.VerificationSnapshot(
        label=label,
        commit_sha=commit_sha,
        go_vet_ok=go_vet_ok,
        go_tests_passed=go_tests_passed,
        go_tests_failed=go_tests_failed,
        go_tests_skipped=go_tests_skipped,
        py_tests_passed=py_tests_passed,
        py_tests_failed=py_tests_failed,
        py_tests_skipped=py_tests_skipped,
        ruff_ok=ruff_ok,
        smoke_ok=smoke_ok,
        errors=errors,
    )


# ---------------------------------------------------------------------------
# 1. Input validators
# ---------------------------------------------------------------------------


def test_validate_repo_accepts_valid_and_rejects_malicious() -> None:
    assert dr.validate_repo("pmgraham/datagrunt-studio") == "pmgraham/datagrunt-studio"
    assert dr.validate_repo("org_1/my.repo-2") == "org_1/my.repo-2"

    bad_repos = [
        "",
        "datagrunt-studio",
        "a/b/c",
        "-owner/repo",
        "owner/-repo",
        "owner/..repo",
        "../evil",
        "owner/.hidden",
        ".hidden/repo",
        "owner/repo name",
        "owner/repo\n",
        "owner/" + "x" * 200,
    ]
    for bad in bad_repos:
        with pytest.raises(ValueError):
            dr.validate_repo(bad)


def test_validate_git_ref_accepts_valid_and_rejects_malicious() -> None:
    assert dr.validate_git_ref("main") == "main"
    assert dr.validate_git_ref("HEAD~1") == "HEAD~1"
    assert dr.validate_git_ref("refs/heads/dependabot/go_modules/foo-1.2.3") == (
        "refs/heads/dependabot/go_modules/foo-1.2.3"
    )
    assert dr.validate_git_ref("v1.4.2") == "v1.4.2"

    bad_refs = [
        "",
        "-b",
        "--upload-pack=evil",
        "a..b",
        "refs/../etc/passwd",
        "branch with space",
        "main;id",
        "main\n",
        "a" * 257,
    ]
    for bad in bad_refs:
        with pytest.raises(ValueError):
            dr.validate_git_ref(bad)


def test_validate_positive_int_accepts_valid_and_rejects_invalid() -> None:
    assert dr.validate_positive_int(1) == 1
    assert dr.validate_positive_int(42) == 42
    assert dr.validate_positive_int("123") == 123
    assert dr.validate_positive_int(" 7 ") == 7

    for bad in (0, -1, -999, "0", "-5", "12abc", "", "   ", True, False, 1.5, None):
        with pytest.raises(ValueError):
            dr.validate_positive_int(bad)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 2. Trust gates
# ---------------------------------------------------------------------------


def test_is_trusted_dependabot_pr_gates() -> None:
    trusted_pr = {
        "author": {"login": "dependabot[bot]"},
        "isDraft": False,
        "isCrossRepository": False,
        "headRepositoryOwner": {"login": "pmgraham"},
    }
    ok, reason = dr.is_trusted_dependabot_pr(trusted_pr, "pmgraham/datagrunt-studio")
    assert ok is True
    assert "dependabot[bot]" in reason

    # Case-insensitive owner match + app/dependabot login
    app_pr = {
        "author": {"login": "app/dependabot"},
        "isDraft": False,
        "isCrossRepository": False,
        "headRepositoryOwner": {"login": "PmGraham"},
    }
    ok_app, _ = dr.is_trusted_dependabot_pr(app_pr, "pmgraham/datagrunt-studio")
    assert ok_app is True

    # Reject non-dependabot author
    non_bot = {**trusted_pr, "author": {"login": "evil-user"}}
    assert dr.is_trusted_dependabot_pr(non_bot, "pmgraham/datagrunt-studio")[0] is False

    # Reject draft PR
    draft_pr = {**trusted_pr, "isDraft": True}
    assert dr.is_trusted_dependabot_pr(draft_pr, "pmgraham/datagrunt-studio")[0] is False

    # Reject cross-repository fork PR
    fork_pr = {**trusted_pr, "isCrossRepository": True}
    assert dr.is_trusted_dependabot_pr(fork_pr, "pmgraham/datagrunt-studio")[0] is False

    # Reject mismatched headRepositoryOwner even when isCrossRepository is False
    bad_owner = {**trusted_pr, "headRepositoryOwner": {"login": "attacker"}}
    assert dr.is_trusted_dependabot_pr(bad_owner, "pmgraham/datagrunt-studio")[0] is False

    # Reject non-mapping metadata
    assert dr.is_trusted_dependabot_pr(["not", "a", "dict"], "pmgraham/datagrunt-studio")[0] is False  # type: ignore[arg-type]


def test_is_trusted_dependabot_issue_gates() -> None:
    bot_issue = {"author": {"login": "dependabot[bot]"}, "authorAssociation": "NONE", "labels": []}
    assert dr.is_trusted_dependabot_issue(bot_issue)[0] is True

    owner_labeled = {
        "author": {"login": "pmgraham"},
        "authorAssociation": "OWNER",
        "labels": [{"name": "Dependabot"}, {"name": "dependencies"}],
    }
    assert dr.is_trusted_dependabot_issue(owner_labeled)[0] is True

    collab_labeled = {
        "author": {"login": "maintainer"},
        "authorAssociation": "COLLABORATOR",
        "labels": ["dependabot"],
    }
    assert dr.is_trusted_dependabot_issue(collab_labeled)[0] is True

    # Reject random external user even with dependabot label
    external_labeled = {
        "author": {"login": "random-user"},
        "authorAssociation": "NONE",
        "labels": [{"name": "dependabot"}],
    }
    assert dr.is_trusted_dependabot_issue(external_labeled)[0] is False

    contributor_labeled = {
        "author": {"login": "driveby"},
        "authorAssociation": "CONTRIBUTOR",
        "labels": [{"name": "dependabot"}],
    }
    assert dr.is_trusted_dependabot_issue(contributor_labeled)[0] is False

    # Reject owner/collaborator issue without dependabot label
    owner_unlabeled = {
        "author": {"login": "pmgraham"},
        "authorAssociation": "OWNER",
        "labels": [{"name": "bug"}],
    }
    assert dr.is_trusted_dependabot_issue(owner_unlabeled)[0] is False


# ---------------------------------------------------------------------------
# 3. Ecosystem file containment
# ---------------------------------------------------------------------------


def test_verify_changed_files_containment() -> None:
    assert dr.verify_changed_files_containment(["go.mod"], "gomod") == (True, ())
    assert dr.verify_changed_files_containment(["go.mod", "go.sum"], "gomod") == (True, ())
    assert dr.verify_changed_files_containment(["worker/pyproject.toml"], "uv") == (True, ())
    assert dr.verify_changed_files_containment(["worker/pyproject.toml", "worker/uv.lock"], "uv") == (True, ())
    assert dr.verify_changed_files_containment([".github/workflows/ci.yml"], "github-actions") == (True, ())
    assert dr.verify_changed_files_containment([".github/workflows/release.yaml"], "github-actions") == (True, ())

    # Empty list rejected
    ok_empty, violations_empty = dr.verify_changed_files_containment([], "gomod")
    assert ok_empty is False
    assert violations_empty == ("<no-changed-files>",)

    # Source edits rejected
    ok_go_src, v_go_src = dr.verify_changed_files_containment(["go.mod", "cmd/studio/main.go"], "gomod")
    assert ok_go_src is False
    assert v_go_src == ("cmd/studio/main.go",)

    ok_smoke, v_smoke = dr.verify_changed_files_containment(["worker/pyproject.toml", "scripts/smoke.sh"], "uv")
    assert ok_smoke is False
    assert v_smoke == ("scripts/smoke.sh",)

    # Path traversal and absolute/dot-git paths rejected
    bad_paths = [
        "../go.mod",
        "worker/../cmd/studio/main.go",
        "/etc/passwd",
        ".git/config",
        "go.mod\x00evil",
        "worker\\pyproject.toml",
    ]
    for bad in bad_paths:
        ok_bad, violations_bad = dr.verify_changed_files_containment([bad], "gomod")
        assert ok_bad is False
        assert bad in violations_bad

    # Cross-ecosystem unexpected files rejected
    assert dr.verify_changed_files_containment(["worker/pyproject.toml"], "gomod")[0] is False
    assert dr.verify_changed_files_containment(["go.mod"], "uv")[0] is False
    assert dr.verify_changed_files_containment([".github/workflows/ci.yml"], "gomod")[0] is False
    assert dr.verify_changed_files_containment(["go.mod"], "github-actions")[0] is False


# ---------------------------------------------------------------------------
# 4. Dependency update parsing & breaking-change detection
# ---------------------------------------------------------------------------


def test_parse_dependency_update_across_ecosystems() -> None:
    go_patch = dr.parse_dependency_update(
        "build(deps): bump github.com/stretchr/testify from v1.9.0 to v1.9.1",
        "",
        ["go.mod", "go.sum"],
    )
    assert go_patch == dr.DependencyUpdate(
        package="github.com/stretchr/testify",
        from_version="v1.9.0",
        to_version="v1.9.1",
        ecosystem="gomod",
        bump_type="patch",
    )

    py_minor = dr.parse_dependency_update(
        "build(deps): bump fastapi from 0.115.0 to 0.116.0 in /worker",
        "",
        ["worker/pyproject.toml", "worker/uv.lock"],
    )
    assert py_minor.ecosystem == "uv"
    assert py_minor.package == "fastapi"
    assert py_minor.bump_type == "minor"

    py_major_body = dr.parse_dependency_update(
        "Update duckdb requirement in /worker",
        "Bumps [duckdb](https://github.com/duckdb/duckdb) from `1.0.0` to `2.0.0`.",
        ["worker/pyproject.toml"],
    )
    assert py_major_body.ecosystem == "uv"
    assert py_major_body.package == "duckdb"
    assert py_major_body.bump_type == "major"

    gha_digest = dr.parse_dependency_update(
        "build(deps): bump actions/checkout from 1111111 to 2222222",
        "",
        [".github/workflows/ci.yml"],
    )
    assert gha_digest.ecosystem == "github-actions"
    assert gha_digest.bump_type == "digest"

    gha_major = dr.parse_dependency_update(
        "build(deps): bump actions/setup-go from v4 to v5",
        "",
        [".github/workflows/ci.yml"],
    )
    assert gha_major.ecosystem == "github-actions"
    assert gha_major.bump_type == "major"


def test_detect_breaking_changes_markers_and_version_requirements(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("USE_VERTEX", raising=False)

    (tmp_path / "go.mod").write_text("module example.com/app\n\ngo 1.22.0\n", encoding="utf-8")
    (tmp_path / "worker").mkdir()
    (tmp_path / "worker" / "pyproject.toml").write_text(
        '[project]\nname = "w"\nrequires-python = ">=3.11"\n', encoding="utf-8"
    )

    minor_update = dr.DependencyUpdate("fastapi", "0.115.0", "0.116.0", "uv", "minor")
    for marker_body in (
        "BREAKING CHANGE: removed legacy endpoint",
        "This release is backward incompatible with older configs.",
        "Drops support for old Python clients.",
    ):
        report = dr.detect_breaking_changes(minor_update, marker_body, "", tmp_path, use_ai=False)
        assert report.has_breaking_changes is True
        assert report.reasons

    # Incompatible Go version requirement
    go_update = dr.DependencyUpdate("golang.org/x/tools", "v0.20.0", "v0.30.0", "gomod", "minor")
    go_report = dr.detect_breaking_changes(go_update, "This release requires Go 1.24 or later.", "", tmp_path)
    assert go_report.has_breaking_changes is True
    assert "incompatible_go_version" in go_report.signals

    # Incompatible Python version requirement & dropped Python version
    py_req_report = dr.detect_breaking_changes(minor_update, "", '+requires-python = ">=3.13"\n', tmp_path)
    assert py_req_report.has_breaking_changes is True
    assert "incompatible_python_version" in py_req_report.signals

    py_drop_report = dr.detect_breaking_changes(minor_update, "Drops support for Python 3.11.", "", tmp_path)
    assert py_drop_report.has_breaking_changes is True
    assert "drops_supported_python_version" in py_drop_report.signals

    # Clean minor update with no markers passes deterministically
    clean_report = dr.detect_breaking_changes(minor_update, "Bug fixes and performance improvements.", "", tmp_path)
    assert clean_report.has_breaking_changes is False


def test_detect_breaking_changes_github_actions_pinning_and_yaml(tmp_path: Path) -> None:
    wf_dir = tmp_path / ".github" / "workflows"
    wf_dir.mkdir(parents=True)
    ci_yml = wf_dir / "ci.yml"

    gha_update = dr.DependencyUpdate("actions/checkout", "v4", "v5", "github-actions", "major")

    # Unpinned tag reference must fail
    ci_yml.write_text(
        "name: CI\non: [push]\njobs:\n  test:\n    runs-on: ubuntu-latest\n"
        "    steps:\n      - uses: actions/checkout@v5\n",
        encoding="utf-8",
    )
    diff_unpinned = "+++ b/.github/workflows/ci.yml\n+      - uses: actions/checkout@v5\n"
    report_unpinned = dr.detect_breaking_changes(gha_update, "", diff_unpinned, tmp_path)
    assert report_unpinned.has_breaking_changes is True
    assert "unpinned_github_action" in report_unpinned.signals

    # Invalid YAML (tab indentation) must fail
    ci_yml.write_text(
        "name: CI\non: [push]\njobs:\n\ttest:\n    runs-on: ubuntu-latest\n",
        encoding="utf-8",
    )
    report_yaml = dr.detect_breaking_changes(gha_update, "", "+++ b/.github/workflows/ci.yml\n", tmp_path)
    assert report_yaml.has_breaking_changes is True
    assert "invalid_workflow_yaml" in report_yaml.signals

    # Full 40-char SHA + valid YAML passes
    sha = "b4ffde65f46336ab88eb53be808477a3936bae11"
    ci_yml.write_text(
        "name: CI\non: [push]\njobs:\n  test:\n    runs-on: ubuntu-latest\n"
        f"    steps:\n      - uses: actions/checkout@{sha} # v5\n",
        encoding="utf-8",
    )
    diff_pinned = f"+++ b/.github/workflows/ci.yml\n+      - uses: actions/checkout@{sha} # v5\n"
    report_ok = dr.detect_breaking_changes(gha_update, "", diff_pinned, tmp_path)
    assert report_ok.has_breaking_changes is False


def test_detect_breaking_changes_major_bump_ai_and_fail_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    major_update = dr.DependencyUpdate("duckdb", "1.0.0", "2.0.0", "uv", "major")
    breaking_body = "BREAKING CHANGE: removed deprecated SQL pragma."

    # Fail-closed when AI review is disabled
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("USE_VERTEX", raising=False)
    no_ai_report = dr.detect_breaking_changes(major_update, breaking_body, "", tmp_path, use_ai=False)
    assert no_ai_report.has_breaking_changes is True
    assert no_ai_report.ai_reviewed is False

    # Major bump with NO breaking markers and no hard failures passes even when AI is off
    clean_major = dr.detect_breaking_changes(
        major_update, "Release 2.0.0 with new optimizer.", "", tmp_path, use_ai=False
    )
    assert clean_major.has_breaking_changes is False

    # When AI review is enabled and confirms breaking changes -> blocked
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")

    async def fake_chat_breaking(model_name: str, **_kwargs) -> str:
        return json.dumps(
            {
                "has_breaking_changes": True,
                "confidence": "high",
                "reasons": ["studio_worker calls removed pragma"],
                "signals": ["api_removed"],
            }
        )

    monkeypatch.setattr(dr, "_chat_with_model", fake_chat_breaking)
    ai_block = dr.detect_breaking_changes(major_update, breaking_body, "", tmp_path, use_ai=True)
    assert ai_block.has_breaking_changes is True
    assert ai_block.ai_reviewed is True
    assert ai_block.ai_model == "gemini-4-hydrogen"

    # When AI review confirms zero impact -> passes
    async def fake_chat_safe(model_name: str, **_kwargs) -> str:
        return json.dumps(
            {
                "has_breaking_changes": False,
                "confidence": "high",
                "reasons": [],
                "signals": [],
            }
        )

    monkeypatch.setattr(dr, "_chat_with_model", fake_chat_safe)
    ai_pass = dr.detect_breaking_changes(major_update, breaking_body, "", tmp_path, use_ai=True)
    assert ai_pass.has_breaking_changes is False
    assert ai_pass.ai_reviewed is True
    assert ai_pass.ai_model == "gemini-4-hydrogen"


def test_ai_review_scrubs_env_and_falls_back_hydrogen_to_neon(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert dr.resolve_model_chain("") == ("gemini-4-hydrogen", "gemini-4-neon")
    assert dr.is_retryable_model_error(RuntimeError("Error 429 RESOURCE_EXHAUSTED"))
    assert dr.is_retryable_model_error(RuntimeError("503 UNAVAILABLE"))
    assert not dr.is_retryable_model_error(RuntimeError("400 Bad Request"))

    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secret")
    monkeypatch.setenv("GH_TOKEN", "gho_secret")
    monkeypatch.setenv("SITE_TOKEN", "ghs_secret")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "AUTHORIZATION: basic secret")

    attempted: list[str] = []
    seen_env: dict[str, str | None] = {}

    async def fake_chat(model_name: str, **_kwargs) -> str:
        attempted.append(model_name)
        seen_env["GITHUB_TOKEN"] = os.environ.get("GITHUB_TOKEN")
        seen_env["GH_TOKEN"] = os.environ.get("GH_TOKEN")
        seen_env["SITE_TOKEN"] = os.environ.get("SITE_TOKEN")
        seen_env["GIT_CONFIG_COUNT"] = os.environ.get("GIT_CONFIG_COUNT")
        seen_env["GIT_CONFIG_VALUE_0"] = os.environ.get("GIT_CONFIG_VALUE_0")
        if model_name == "gemini-4-hydrogen":
            raise RuntimeError("429 RESOURCE_EXHAUSTED")
        return '{"has_breaking_changes": false, "confidence": "high", "reasons": [], "signals": []}'

    monkeypatch.setattr(dr, "_chat_with_model", fake_chat)
    update = dr.DependencyUpdate("duckdb", "1.0.0", "2.0.0", "uv", "major")
    verdict, used_model = asyncio.run(dr._run_ai_breaking_change_review(update, "BREAKING CHANGE", "", tmp_path))

    assert attempted == ["gemini-4-hydrogen", "gemini-4-neon"]
    assert used_model == "gemini-4-neon"
    assert verdict is not None and verdict["has_breaking_changes"] is False
    assert seen_env == {
        "GITHUB_TOKEN": None,
        "GH_TOKEN": None,
        "SITE_TOKEN": None,
        "GIT_CONFIG_COUNT": None,
        "GIT_CONFIG_VALUE_0": None,
    }


def test_build_readonly_agent_policies_and_chat_with_model(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo_dir = tmp_path / "datagrunt-studio"
    (repo_dir / ".git").mkdir(parents=True)
    (repo_dir / "README.md").write_text("studio\n", encoding="utf-8")
    (repo_dir / ".env.example").write_text("FOO=bar\n", encoding="utf-8")
    (repo_dir / ".env").write_text("SECRET=1\n", encoding="utf-8")

    outside = tmp_path / "outside.txt"
    outside.write_text("nope\n", encoding="utf-8")
    escape_link = repo_dir / "escape.txt"
    escape_link.symlink_to(outside)

    class FakePolicy:
        @staticmethod
        def allow_all():
            raise AssertionError("allow_all must never be called")

        @staticmethod
        def deny_all():
            return ("deny_all", {})

        @staticmethod
        def deny(tool: str, **kwargs):
            return ("deny", {"tool": tool, **kwargs})

        @staticmethod
        def allow(tool: str, **kwargs):
            return ("allow", {"tool": tool, **kwargs})

        @staticmethod
        def workspace_only(workspaces):
            return [("workspace_only", {"workspaces": list(workspaces)})]

    policies = dr.build_readonly_agent_policies(repo_dir=repo_dir, policy_module=FakePolicy)
    assert ("deny_all", {}) in policies
    assert any(kind == "deny" and meta["tool"] == "run_command" for kind, meta in policies)
    assert any(kind == "workspace_only" and meta["workspaces"] == [repo_dir.resolve()] for kind, meta in policies)

    allowed_tools = {meta["tool"]: meta for kind, meta in policies if kind == "allow"}
    assert set(allowed_tools.keys()) == {"view_file", "list_directory", "search_directory", "find_file", "finish"}
    assert "run_command" not in allowed_tools
    assert "create_file" not in allowed_tools
    assert "edit_file" not in allowed_tools

    view_pred = allowed_tools["view_file"]["when"]
    assert view_pred({"file_path": str(repo_dir / "README.md")}) is True
    assert view_pred({"file_path": str(repo_dir / ".env.example")}) is True
    assert view_pred({"file_path": str(repo_dir / ".env")}) is False
    assert view_pred({"file_path": str(repo_dir / ".env.local")}) is False
    assert view_pred({"file_path": str(repo_dir / ".git" / "config")}) is False
    assert view_pred({"file_path": str(repo_dir / "providers.json")}) is False
    assert view_pred({"file_path": str(repo_dir / "key.pem")}) is False
    assert view_pred({"file_path": str(escape_link)}) is False
    assert view_pred({"file_path": str(outside)}) is False
    assert view_pred({"file_path": "/etc/passwd"}) is False
    assert view_pred({}) is False

    # Also verify _chat_with_model configures CapabilitiesConfig without RUN_COMMAND
    captured_config: dict[str, object] = {}

    class FakeBuiltinTools:
        VIEW_FILE = "view_file"
        LIST_DIR = "list_directory"
        SEARCH_DIR = "search_directory"
        FIND_FILE = "find_file"
        FINISH = "finish"
        RUN_COMMAND = "run_command"

    class FakeCapabilitiesConfig:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    class FakeLocalAgentConfig:
        def __init__(self, **kwargs):
            captured_config.update(kwargs)

    class FakeAgent:
        def __init__(self, config):
            self.config = config

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def chat(self, prompt: str):
            async def _gen():
                yield '{"has_breaking_changes": false}'

            return _gen()

    fake_hooks = types.ModuleType("google.antigravity.hooks")
    fake_hooks.policy = FakePolicy
    fake_ag = types.ModuleType("google.antigravity")
    fake_ag.Agent = FakeAgent
    fake_ag.BuiltinTools = FakeBuiltinTools
    fake_ag.CapabilitiesConfig = FakeCapabilitiesConfig
    fake_ag.LocalAgentConfig = FakeLocalAgentConfig
    fake_ag.hooks = fake_hooks
    fake_google = types.ModuleType("google")
    fake_google.antigravity = fake_ag

    monkeypatch.setitem(sys.modules, "google", fake_google)
    monkeypatch.setitem(sys.modules, "google.antigravity", fake_ag)
    monkeypatch.setitem(sys.modules, "google.antigravity.hooks", fake_hooks)
    monkeypatch.setitem(sys.modules, "google.antigravity.hooks.policy", FakePolicy)

    raw_out = asyncio.run(
        dr._chat_with_model(
            "gemini-4-hydrogen",
            system_instructions="sys",
            prompt="check",
            app_data_dir=str(tmp_path / "brain"),
            save_dir=str(tmp_path / "sessions"),
            repo_dir=repo_dir,
            use_vertex=False,
            gcp_project=None,
            gcp_location="us-central1",
        )
    )
    assert "has_breaking_changes" in raw_out
    caps = captured_config["capabilities"]
    assert isinstance(caps, FakeCapabilitiesConfig)
    assert caps.kwargs["enable_subagents"] is False
    assert FakeBuiltinTools.RUN_COMMAND not in caps.kwargs["enabled_tools"]


# ---------------------------------------------------------------------------
# 5. Snapshot parsers & zero-functional-loss invariant
# ---------------------------------------------------------------------------


def test_parse_go_test_json_and_pytest_verbose() -> None:
    go_stdout = "\n".join(
        [
            '{"Action":"run","Package":"pkg/a","Test":"TestPass"}',
            '{"Action":"pass","Package":"pkg/a","Test":"TestPass"}',
            '{"Action":"fail","Package":"pkg/a","Test":"TestFail"}',
            '{"Action":"pass","Package":"pkg/a","Test":"TestFail"}',
            '{"Action":"skip","Package":"pkg/b","Test":"TestSkip"}',
            '{"Action":"pass","Package":"pkg/a"}',
            "not-json-line",
        ]
    )
    go_passed, go_failed, go_skipped = dr.parse_go_test_json(go_stdout)
    assert go_passed == ("pkg/a::TestPass",)
    assert go_failed == ("pkg/a::TestFail",)
    assert go_skipped == ("pkg/b::TestSkip",)

    py_stdout = "\n".join(
        [
            "tests/test_a.py::test_ok PASSED [ 25%]",
            "tests/test_a.py::test_bad FAILED [ 50%]",
            "tests/test_a.py::test_err ERROR [ 75%]",
            "tests/test_b.py::test_skip SKIPPED [100%]",
            "FAILED tests/test_a.py::test_bad - AssertionError",
        ]
    )
    py_passed, py_failed, py_skipped = dr.parse_pytest_verbose(py_stdout)
    assert py_passed == ("tests/test_a.py::test_ok",)
    assert py_failed == ("tests/test_a.py::test_bad", "tests/test_a.py::test_err")
    assert py_skipped == ("tests/test_b.py::test_skip",)


def test_verification_snapshot_roundtrip() -> None:
    snap = _make_snapshot(
        label="after",
        commit_sha="deadbeef",
        go_tests_passed=("pkg::TestA", "pkg::TestB"),
        go_tests_skipped=("pkg::TestSkip",),
        py_tests_passed=("tests/test_x.py::test_1",),
        errors=("warn",),
    )
    payload = snap.to_dict()
    restored = dr.VerificationSnapshot.from_dict(json.loads(json.dumps(payload)))
    assert restored == snap

    with pytest.raises(ValueError):
        dr.VerificationSnapshot.from_dict("not-a-dict")  # type: ignore[arg-type]


def test_compare_before_after_snapshots_zero_functional_loss() -> None:
    before = _make_snapshot(
        label="before",
        go_tests_passed=("pkg::TestOne", "pkg::TestTwo"),
        py_tests_passed=("tests/test_a.py::test_1", "tests/test_a.py::test_2"),
    )

    # Identical (plus extra new test) passes
    after_ok = _make_snapshot(
        label="after",
        go_tests_passed=("pkg::TestOne", "pkg::TestTwo", "pkg::TestThree"),
        py_tests_passed=("tests/test_a.py::test_1", "tests/test_a.py::test_2"),
    )
    assert dr.compare_before_after_snapshots(before, after_ok).has_functional_loss is False

    # go vet failure
    assert dr.compare_before_after_snapshots(before, _make_snapshot(go_vet_ok=False)).has_functional_loss is True

    # ruff failure
    assert dr.compare_before_after_snapshots(before, _make_snapshot(ruff_ok=False)).has_functional_loss is True

    # smoke failure
    assert (
        dr.compare_before_after_snapshots(
            before, _make_snapshot(smoke_ok=False), require_smoke=True
        ).has_functional_loss
        is True
    )
    assert (
        dr.compare_before_after_snapshots(
            before,
            _make_snapshot(
                label="after",
                go_tests_passed=before.go_tests_passed,
                py_tests_passed=before.py_tests_passed,
                smoke_ok=False,
            ),
            require_smoke=False,
        ).has_functional_loss
        is False
    )

    # test failure
    fail_report = dr.compare_before_after_snapshots(
        before,
        _make_snapshot(
            go_tests_passed=("pkg::TestOne",),
            go_tests_failed=("pkg::TestTwo",),
            py_tests_passed=before.py_tests_passed,
        ),
    )
    assert fail_report.has_functional_loss is True
    assert fail_report.new_go_failures == ("pkg::TestTwo",)

    # silently skipped / dropped test
    missing_report = dr.compare_before_after_snapshots(
        before,
        _make_snapshot(
            go_tests_passed=("pkg::TestOne",),
            go_tests_skipped=("pkg::TestTwo",),
            py_tests_passed=("tests/test_a.py::test_1",),
            py_tests_skipped=("tests/test_a.py::test_2",),
        ),
    )
    assert missing_report.has_functional_loss is True
    assert missing_report.missing_go_tests == ("pkg::TestTwo",)
    assert missing_report.missing_py_tests == ("tests/test_a.py::test_2",)

    # zero after tests when before had tests
    zero_after = dr.compare_before_after_snapshots(
        before,
        _make_snapshot(go_tests_passed=(), py_tests_passed=()),
    )
    assert zero_after.has_functional_loss is True
    assert any("zero passing" in r for r in zero_after.reasons)


# ---------------------------------------------------------------------------
# 6. Parallel resolution orchestration & CLI
# ---------------------------------------------------------------------------


def test_resolve_dependabot_prs_parallel_concurrency_merge_403_behind_and_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = "pmgraham/datagrunt-studio"
    lock = threading.Lock()
    gh_calls: list[list[str]] = []
    active = 0
    max_active = 0

    pr_metas = {
        # PR 10: Safe clean merge
        10: {
            "number": 10,
            "title": "build(deps): bump github.com/pkg/errors from v0.9.0 to v0.9.1",
            "body": "Patch update",
            "author": {"login": "dependabot[bot]"},
            "isDraft": False,
            "isCrossRepository": False,
            "headRepositoryOwner": {"login": "pmgraham"},
            "baseRefName": "main",
            "headRefName": "dependabot/go_modules/pkg/errors-0.9.1",
            "headRefOid": "1111111111111111111111111111111111111111",
            "mergeStateStatus": "CLEAN",
            "mergeable": "MERGEABLE",
            "files": [{"path": "go.mod"}, {"path": "go.sum"}],
            "labels": [],
            "state": "OPEN",
        },
        # PR 11: BEHIND branch + 403 can_approve_pull_request_reviews fallback -> comments and merges
        11: {
            "number": 11,
            "title": "build(deps): bump fastapi from 0.115.0 to 0.115.6 in /worker",
            "body": "Patch update",
            "author": {"login": "dependabot[bot]"},
            "isDraft": False,
            "isCrossRepository": False,
            "headRepositoryOwner": {"login": "pmgraham"},
            "baseRefName": "main",
            "headRefName": "dependabot/pip/worker/fastapi-0.115.6",
            "headRefOid": "2222222222222222222222222222222222222222",
            "mergeStateStatus": "BEHIND",
            "mergeable": "MERGEABLE",
            "files": [{"path": "worker/pyproject.toml"}, {"path": "worker/uv.lock"}],
            "labels": [],
            "state": "OPEN",
        },
        # PR 12: Functional loss -> blocked + comment + label, never merged
        12: {
            "number": 12,
            "title": "build(deps): bump duckdb from 1.0.0 to 1.1.0 in /worker",
            "body": "Minor update",
            "author": {"login": "dependabot[bot]"},
            "isDraft": False,
            "isCrossRepository": False,
            "headRepositoryOwner": {"login": "pmgraham"},
            "baseRefName": "main",
            "headRefName": "dependabot/pip/worker/duckdb-1.1.0",
            "headRefOid": "3333333333333333333333333333333333333333",
            "mergeStateStatus": "CLEAN",
            "mergeable": "MERGEABLE",
            "files": [{"path": "worker/pyproject.toml"}],
            "labels": [],
            "state": "OPEN",
        },
    }

    def fake_create_wt(repo_dir: Path, wt_path: Path, ref: str, branch_name: str | None = None) -> None:
        wt_path.mkdir(parents=True, exist_ok=True)

    def fake_remove_wt(repo_dir: Path, wt_path: Path) -> None:
        return None

    def fake_capture_snapshot(wt_path: Path, label: str, *, run_smoke: bool = True):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
        try:
            time.sleep(0.05)
            # Identify PR from parent temp dir prefix dg-pr-<num>-
            parent_name = wt_path.parent.name
            if label == "after" and "dg-pr-12-" in parent_name:
                return _make_snapshot(label="after", py_tests_passed=())
            return _make_snapshot(label=label)
        finally:
            with lock:
                active -= 1

    def fake_run_command(cmd, cwd=None, *, timeout=30.0, env=None):
        argv = list(cmd)
        if argv[0] == "git":
            if argv[1:3] == ["rev-parse", "FETCH_HEAD"]:
                return 0, "deadbeef" * 5, ""
            return 0, "", ""
        if argv[0] == "gh":
            with lock:
                gh_calls.append(argv)
            sub = argv[1:3]
            if sub == ["pr", "view"]:
                num = int(argv[3])
                return 0, json.dumps(pr_metas[num]), ""
            if sub == ["pr", "checks"]:
                return 0, json.dumps([{"name": "ci", "state": "SUCCESS", "bucket": "pass"}]), ""
            if sub == ["pr", "update-branch"]:
                return 0, "updated", ""
            if sub == ["pr", "review"]:
                num = int(argv[3])
                if num == 11:
                    return 1, "", "HTTP 403: Resource not accessible by integration (can_approve_pull_request_reviews)"
                return 0, "approved", ""
            if sub == ["pr", "merge"]:
                return 0, "merged", ""
            if sub in (["pr", "comment"], ["pr", "edit"]):
                return 0, "", ""
        raise AssertionError(f"Unexpected command: {argv}")

    monkeypatch.setattr(dr, "_create_isolated_worktree", fake_create_wt)
    monkeypatch.setattr(dr, "_remove_worktree", fake_remove_wt)
    monkeypatch.setattr(dr, "capture_snapshot", fake_capture_snapshot)
    monkeypatch.setattr(dr, "run_command", fake_run_command)

    results = dr.resolve_dependabot_prs_parallel(repo, [10, 11, 12], tmp_path, max_workers=3, dry_run=False)
    assert max_active >= 2
    assert [r.number for r in results] == [10, 11, 12]

    r10, r11, r12 = results
    assert r10.action == "merged" and r10.approved is True and r10.merged is True
    assert r11.action == "merged" and r11.approved is False and r11.merged is True
    assert r11.details["approval_note"] is not None
    assert r12.action == "blocked" and r12.merged is False

    assert any(c[:4] == ["gh", "pr", "update-branch", "11"] for c in gh_calls)
    assert any(c[:4] == ["gh", "pr", "comment", "11"] for c in gh_calls)
    assert any(c[:4] == ["gh", "pr", "merge", "10"] and "--squash" in c and "--delete-branch" in c for c in gh_calls)
    assert any(c[:4] == ["gh", "pr", "merge", "11"] and "--squash" in c and "--delete-branch" in c for c in gh_calls)
    assert not any(c[:4] == ["gh", "pr", "merge", "12"] for c in gh_calls)
    assert any(c[:4] == ["gh", "pr", "comment", "12"] for c in gh_calls)
    assert any(c[:4] == ["gh", "pr", "edit", "12"] and "--add-label" in c for c in gh_calls)


def test_resolve_dependabot_issues_parallel_links_merged_pr_and_blocks_on_loss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = "pmgraham/datagrunt-studio"
    lock = threading.Lock()
    gh_calls: list[list[str]] = []

    issue_metas = {
        # Issue 21: already resolved by merged Dependabot PR #105
        21: {
            "number": 21,
            "title": "Bump github.com/pkg/errors from v0.9.0 to v0.9.1",
            "body": "Tracking issue",
            "author": {"login": "pmgraham"},
            "authorAssociation": "OWNER",
            "labels": [{"name": "dependabot"}],
            "state": "OPEN",
        },
        # Issue 22: candidate fix produced in worktree, but after-snapshot drops a test -> blocked without closing
        22: {
            "number": 22,
            "title": "Bump fastapi from 0.115.0 to 0.116.0 in /worker",
            "body": "Please update fastapi",
            "author": {"login": "dependabot[bot]"},
            "authorAssociation": "NONE",
            "labels": [],
            "state": "OPEN",
        },
    }

    candidate_prs = [
        {
            "number": 105,
            "title": "build(deps): bump github.com/pkg/errors from v0.9.0 to v0.9.1",
            "body": "Resolves #21",
            "author": {"login": "dependabot[bot]"},
            "state": "MERGED",
            "url": "https://github.com/pmgraham/datagrunt-studio/pull/105",
        }
    ]

    def fake_create_wt(repo_dir: Path, wt_path: Path, ref: str, branch_name: str | None = None) -> None:
        wt_path.mkdir(parents=True, exist_ok=True)

    def fake_remove_wt(repo_dir: Path, wt_path: Path) -> None:
        return None

    def fake_apply_update(wt_path: Path, update, *, repo: str, gh_env):
        return True, "Updated uv dependency fastapi -> 0.116.0"

    def fake_capture_snapshot(wt_path: Path, label: str, *, run_smoke: bool = True):
        if label == "after":
            return _make_snapshot(label="after", py_tests_passed=())
        return _make_snapshot(label="before")

    def fake_run_command(cmd, cwd=None, *, timeout=30.0, env=None):
        argv = list(cmd)
        if argv[0] == "git":
            if argv[1:3] == ["status", "--porcelain"]:
                return 0, "M  worker/pyproject.toml", ""
            return 0, "", ""
        if argv[0] == "gh":
            with lock:
                gh_calls.append(argv)
            sub = argv[1:3]
            if sub == ["pr", "list"]:
                return 0, json.dumps(candidate_prs), ""
            if argv[:2] == ["gh", "api"] and "/issues/" in argv[-1]:
                num = int(argv[-1].rsplit("/", 1)[-1])
                return 0, json.dumps(issue_metas[num]), ""
            if sub in (["issue", "close"], ["issue", "comment"]):
                return 0, "", ""
        raise AssertionError(f"Unexpected command: {argv}")

    monkeypatch.setattr(dr, "_create_isolated_worktree", fake_create_wt)
    monkeypatch.setattr(dr, "_remove_worktree", fake_remove_wt)
    monkeypatch.setattr(dr, "_apply_deterministic_issue_update", fake_apply_update)
    monkeypatch.setattr(dr, "capture_snapshot", fake_capture_snapshot)
    monkeypatch.setattr(dr, "run_command", fake_run_command)

    results = dr.resolve_dependabot_issues_parallel(repo, [21, 22], tmp_path, max_workers=2, dry_run=False)
    r21, r22 = results

    assert r21.action == "linked"
    assert r21.closed is True
    assert r21.details["linked_pr"] == 105
    assert any(c[:4] == ["gh", "issue", "close", "21"] for c in gh_calls)

    assert r22.action == "blocked"
    assert r22.closed is False
    assert r22.merged is False
    assert any(c[:4] == ["gh", "issue", "comment", "22"] for c in gh_calls)
    assert not any(c[:4] == ["gh", "issue", "close", "22"] for c in gh_calls)
    assert not any(c[:3] == ["gh", "pr", "create"] for c in gh_calls)


def test_discover_open_dependabot_filters_untrusted(monkeypatch: pytest.MonkeyPatch) -> None:
    prs = [
        {
            "number": 30,
            "author": {"login": "dependabot[bot]"},
            "isDraft": False,
            "isCrossRepository": False,
            "headRepositoryOwner": {"login": "pmgraham"},
        },
        {
            "number": 12,
            "author": {"login": "dependabot[bot]"},
            "isDraft": False,
            "isCrossRepository": False,
            "headRepositoryOwner": {"login": "pmgraham"},
        },
        {
            "number": 15,
            "author": {"login": "dependabot[bot]"},
            "isDraft": True,
            "isCrossRepository": False,
            "headRepositoryOwner": {"login": "pmgraham"},
        },
        {
            "number": 16,
            "author": {"login": "attacker"},
            "isDraft": False,
            "isCrossRepository": True,
            "headRepositoryOwner": {"login": "attacker"},
        },
    ]
    issues = [
        {"number": 44, "user": {"login": "dependabot[bot]"}, "author_association": "NONE", "labels": []},
        {
            "number": 8,
            "user": {"login": "pmgraham"},
            "author_association": "OWNER",
            "labels": [{"name": "dependabot"}],
        },
        {
            "number": 12,
            "user": {"login": "dependabot[bot]"},
            "author_association": "CONTRIBUTOR",
            "labels": [{"name": "dependencies"}],
            "pull_request": {"url": "https://api.github.com/repos/pmgraham/datagrunt-studio/pulls/12"},
        },
        {
            "number": 19,
            "user": {"login": "stranger"},
            "author_association": "NONE",
            "labels": [{"name": "dependabot"}],
        },
        {
            "number": 20,
            "user": {"login": "pmgraham"},
            "author_association": "OWNER",
            "labels": [{"name": "bug"}],
        },
    ]

    def fake_run_command(cmd, cwd=None, *, timeout=30.0, env=None):
        argv = list(cmd)
        if argv[:3] == ["gh", "pr", "list"]:
            return 0, json.dumps(prs), ""
        if argv[:2] == ["gh", "api"] and "/issues?" in argv[-1]:
            return 0, json.dumps([issues]), ""
        raise AssertionError(f"Unexpected command: {argv}")

    monkeypatch.setattr(dr, "run_command", fake_run_command)
    discovered = dr.discover_open_dependabot("pmgraham/datagrunt-studio")
    assert discovered == {"prs": [12, 30], "issues": [8, 44]}


def test_cli_main_discover_and_evaluate_pr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fake_discover_cmd(cmd, cwd=None, *, timeout=30.0, env=None):
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, json.dumps([{"number": 5, "author": {"login": "dependabot[bot]"}, "isDraft": False}]), ""
        if cmd[:2] == ["gh", "api"] and "/issues?" in cmd[-1]:
            return 0, json.dumps([{"number": 9, "user": {"login": "dependabot[bot]"}}]), ""
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(dr, "run_command", fake_discover_cmd)
    rc_disc = dr.main(["discover", "--repo", "pmgraham/datagrunt-studio"])
    assert rc_disc == 0
    disc_out = json.loads(capsys.readouterr().out)
    assert disc_out == {"prs": [5], "issues": [9]}

    before_path = tmp_path / "before.json"
    after_ok_path = tmp_path / "after_ok.json"
    after_loss_path = tmp_path / "after_loss.json"
    out_ok_path = tmp_path / "result_ok.json"
    out_block_path = tmp_path / "result_block.json"

    before_path.write_text(json.dumps(_make_snapshot(label="before").to_dict()), encoding="utf-8")
    after_ok_path.write_text(json.dumps(_make_snapshot(label="after").to_dict()), encoding="utf-8")
    after_loss_path.write_text(
        json.dumps(_make_snapshot(label="after", go_tests_passed=()).to_dict()), encoding="utf-8"
    )

    pr_meta = {
        "number": 5,
        "title": "build(deps): bump github.com/stretchr/testify from v1.9.0 to v1.9.1",
        "body": "Minor patch bump.",
        "author": {"login": "dependabot[bot]"},
        "isDraft": False,
        "isCrossRepository": False,
        "headRepositoryOwner": {"login": "pmgraham"},
        "baseRefName": "main",
        "headRefName": "dependabot/go_modules/testify-1.9.1",
        "headRefOid": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        "mergeStateStatus": "CLEAN",
        "mergeable": "MERGEABLE",
        "files": [{"path": "go.mod"}, {"path": "go.sum"}],
        "labels": [],
        "state": "OPEN",
    }

    def fake_eval_cmd(cmd, cwd=None, *, timeout=30.0, env=None):
        if cmd[:3] == ["gh", "pr", "view"]:
            return 0, json.dumps(pr_meta), ""
        if cmd[:3] == ["gh", "pr", "diff"]:
            return 0, "+require github.com/stretchr/testify v1.9.1\n", ""
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(dr, "run_command", fake_eval_cmd)

    rc_ok = dr.main(
        [
            "evaluate-pr",
            "--repo",
            "pmgraham/datagrunt-studio",
            "--pr",
            "5",
            "--before-snapshot",
            str(before_path),
            "--after-snapshot",
            str(after_ok_path),
            "--dry-run",
            "--out-json",
            str(out_ok_path),
        ]
    )
    assert rc_ok == 0
    ok_payload = json.loads(out_ok_path.read_text(encoding="utf-8"))
    assert ok_payload["action"] == "dry-run-ready"
    capsys.readouterr()

    rc_block = dr.main(
        [
            "evaluate-pr",
            "--repo",
            "pmgraham/datagrunt-studio",
            "--pr",
            "5",
            "--before-snapshot",
            str(before_path),
            "--after-snapshot",
            str(after_loss_path),
            "--dry-run",
            "--out-json",
            str(out_block_path),
        ]
    )
    assert rc_block == 1
    block_payload = json.loads(out_block_path.read_text(encoding="utf-8"))
    assert block_payload["action"] == "blocked"


# ---------------------------------------------------------------------------
# 7. Hardening regressions: CI polling grace, merge retries, inference, tags
# ---------------------------------------------------------------------------


def test_ci_poll_max_wait_and_grace_period(monkeypatch: pytest.MonkeyPatch) -> None:
    assert dr._CI_MAX_POLL_SECONDS == 600.0

    clock = {"now": 100.0}
    sleeps: list[float] = []

    def fake_monotonic() -> float:
        return clock["now"]

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock["now"] += seconds

    monkeypatch.setattr(dr.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(dr.time, "sleep", fake_sleep)

    # 1) expect_checks=True: no checks reported -> empty -> pending -> pass
    responses = iter(
        [
            (1, "", "no checks reported on the 'dependabot/foo' branch"),
            (0, "[]", ""),
            (0, json.dumps([{"name": "ci", "state": "IN_PROGRESS", "bucket": "pending"}]), ""),
            (0, json.dumps([{"name": "ci", "state": "COMPLETED", "bucket": "pass"}]), ""),
        ]
    )

    def fake_run_transition(cmd, cwd=None, *, timeout=30.0, env=None):
        return next(responses)

    monkeypatch.setattr(dr, "run_command", fake_run_transition)
    ok, detail = dr._wait_for_pr_checks(
        "pmgraham/datagrunt-studio",
        10,
        gh_env={},
        expect_checks=True,
        empty_grace_seconds=60.0,
    )
    assert ok is True
    assert "passing" in detail
    assert len(sleeps) == 3

    # 2) expect_checks=True: persistent 'no checks reported' past grace period -> fail
    clock["now"] = 100.0
    sleeps.clear()
    monkeypatch.setattr(
        dr,
        "run_command",
        lambda cmd, cwd=None, *, timeout=30.0, env=None: (1, "", "no checks reported"),
    )
    ok_nc, detail_nc = dr._wait_for_pr_checks(
        "pmgraham/datagrunt-studio",
        10,
        gh_env={},
        expect_checks=True,
        empty_grace_seconds=25.0,
    )
    assert ok_nc is False
    assert "no checks reported" in detail_nc.lower()
    assert len(sleeps) == 3  # sleeps at elapsed 0, 10, 20; stops at elapsed 30 >= 25

    # 3) expect_checks=True: persistent [] past grace period -> True with grace note
    clock["now"] = 100.0
    sleeps.clear()
    monkeypatch.setattr(
        dr,
        "run_command",
        lambda cmd, cwd=None, *, timeout=30.0, env=None: (0, "[]", ""),
    )
    ok_empty_grace, detail_empty_grace = dr._wait_for_pr_checks(
        "pmgraham/datagrunt-studio",
        10,
        gh_env={},
        expect_checks=True,
        empty_grace_seconds=15.0,
    )
    assert ok_empty_grace is True
    assert detail_empty_grace == "No CI checks reported after grace period"
    assert len(sleeps) == 2

    # 4) expect_checks=False: [] returns immediately without sleeping; no_checks fails immediately
    sleeps.clear()
    ok_empty_nowait, detail_empty_nowait = dr._wait_for_pr_checks(
        "pmgraham/datagrunt-studio",
        10,
        gh_env={},
        expect_checks=False,
    )
    assert ok_empty_nowait is True
    assert detail_empty_nowait == "All 0 CI checks passing"
    assert sleeps == []

    monkeypatch.setattr(
        dr,
        "run_command",
        lambda cmd, cwd=None, *, timeout=30.0, env=None: (1, "", "no checks reported"),
    )
    ok_nc_nowait, _ = dr._wait_for_pr_checks(
        "pmgraham/datagrunt-studio",
        10,
        gh_env={},
        expect_checks=False,
    )
    assert ok_nc_nowait is False
    assert sleeps == []


def test_approve_and_merge_pr_retries_and_already_merged(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = {"now": 0.0}
    monkeypatch.setattr(dr.time, "monotonic", lambda: clock["now"])

    def fake_sleep(seconds: float) -> None:
        clock["now"] += seconds

    monkeypatch.setattr(dr.time, "sleep", fake_sleep)

    # 1) Already MERGED in initial metadata returns immediately
    def fail_if_called(*_args, **_kwargs):
        raise AssertionError("Should not run commands when PR is already MERGED")

    monkeypatch.setattr(dr, "run_command", fail_if_called)
    approved, merged, note, err = dr._approve_and_merge_pr(
        "pmgraham/datagrunt-studio",
        5,
        {"state": "MERGED", "mergeStateStatus": "CLEAN"},
        "audit",
        gh_env={},
    )
    assert (approved, merged, note, err) == (False, True, "Already merged", None)

    # 2) Cross-runner BEHIND race: merge fails with modified base -> refreshes -> update-branch -> polls grace -> merges
    calls: list[list[str]] = []
    merge_attempts = 0
    checks_after_update = 0

    def fake_retry_cmd(cmd, cwd=None, *, timeout=30.0, env=None):
        nonlocal merge_attempts, checks_after_update
        argv = list(cmd)
        calls.append(argv)
        sub = argv[1:3]
        if sub == ["pr", "view"]:
            return 0, json.dumps({"state": "OPEN", "mergeStateStatus": "BEHIND", "mergeable": "MERGEABLE"}), ""
        if sub == ["pr", "update-branch"]:
            return 0, "updated", ""
        if sub == ["pr", "checks"]:
            if merge_attempts == 0:
                return 0, json.dumps([{"name": "ci", "state": "SUCCESS", "bucket": "pass"}]), ""
            checks_after_update += 1
            if checks_after_update == 1:
                return 1, "", "no checks reported on branch"
            return 0, json.dumps([{"name": "ci", "state": "SUCCESS", "bucket": "pass"}]), ""
        if sub == ["pr", "review"]:
            return 0, "approved", ""
        if sub == ["pr", "merge"]:
            merge_attempts += 1
            if merge_attempts == 1:
                return 1, "", "Base branch was modified. Review and try the merge again."
            return 0, "merged", ""
        raise AssertionError(f"Unexpected command: {argv}")

    monkeypatch.setattr(dr, "run_command", fake_retry_cmd)
    res = dr._approve_and_merge_pr(
        "pmgraham/datagrunt-studio",
        42,
        {"state": "OPEN", "mergeStateStatus": "CLEAN"},
        "audit",
        gh_env={},
    )
    assert res == (True, True, None, None)
    assert merge_attempts == 2
    assert checks_after_update == 2
    assert any(c[:4] == ["gh", "pr", "update-branch", "42"] for c in calls)

    # 3) "already merged" error on gh pr merge verifies PR state == MERGED
    def fake_already_merged_race(cmd, cwd=None, *, timeout=30.0, env=None):
        argv = list(cmd)
        sub = argv[1:3]
        if sub == ["pr", "checks"]:
            return 0, json.dumps([{"name": "ci", "state": "SUCCESS", "bucket": "pass"}]), ""
        if sub == ["pr", "review"]:
            return 0, "approved", ""
        if sub == ["pr", "merge"]:
            return 1, "", "Pull request #77 is already merged"
        if sub == ["pr", "view"]:
            return 0, json.dumps({"state": "MERGED"}), ""
        raise AssertionError(f"Unexpected command: {argv}")

    monkeypatch.setattr(dr, "run_command", fake_already_merged_race)
    assert dr._approve_and_merge_pr(
        "pmgraham/datagrunt-studio",
        77,
        {"state": "OPEN", "mergeStateStatus": "CLEAN"},
        "audit",
        gh_env={},
    ) == (True, True, None, None)

    # 4) update-branch non-zero with "already up to date" continues cleanly
    def fake_already_up_to_date(cmd, cwd=None, *, timeout=30.0, env=None):
        argv = list(cmd)
        sub = argv[1:3]
        if sub == ["pr", "update-branch"]:
            return 1, "", "PR branch is already up to date"
        if sub == ["pr", "checks"]:
            return 0, "[]", ""
        if sub == ["pr", "review"]:
            return 0, "approved", ""
        if sub == ["pr", "merge"]:
            return 0, "merged", ""
        raise AssertionError(f"Unexpected command: {argv}")

    monkeypatch.setattr(dr, "run_command", fake_already_up_to_date)
    assert dr._approve_and_merge_pr(
        "pmgraham/datagrunt-studio",
        88,
        {"state": "OPEN", "mergeStateStatus": "BEHIND"},
        "audit",
        gh_env={},
    ) == (True, True, None, None)


def test_parse_dependency_update_upgrade_verb() -> None:
    upd_from_to = dr.parse_dependency_update(
        "build(deps): upgrade fastapi from 0.115.0 to 0.116.0 in /worker",
        "",
        [],
    )
    assert upd_from_to.package == "fastapi"
    assert upd_from_to.from_version == "0.115.0"
    assert upd_from_to.to_version == "0.116.0"
    assert upd_from_to.ecosystem == "uv"
    assert upd_from_to.bump_type == "minor"

    upd_to_only = dr.parse_dependency_update(
        "Upgrade actions/checkout to v5",
        "",
        [],
    )
    assert upd_to_only.package == "actions/checkout"
    assert upd_to_only.to_version == "v5"
    assert upd_to_only.ecosystem == "github-actions"


def test_infer_ecosystem_from_repo_and_issue_resolution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "go.mod").write_text(
        "module github.com/pmgraham/datagrunt-studio\n\ngo 1.26.0\n\n"
        "require (\n\tgithub.com/a-h/templ v0.3.1118\n\tgolang.org/x/term v0.49.0\n)\n",
        encoding="utf-8",
    )
    (tmp_path / "worker").mkdir()
    (tmp_path / "worker" / "pyproject.toml").write_text(
        '[project]\nname = "w"\ndependencies = ["python-multipart>=0.0.9", "fastapi>=0.115,<1.0"]\n',
        encoding="utf-8",
    )
    wf_dir = tmp_path / ".github" / "workflows"
    wf_dir.mkdir(parents=True)
    (wf_dir / "ci.yml").write_text(
        "name: CI\njobs:\n  test:\n    steps:\n"
        "      - uses: actions/checkout@b4ffde65f46336ab88eb53be808477a3936bae11\n",
        encoding="utf-8",
    )

    assert dr._infer_ecosystem_from_repo(tmp_path, "github.com/a-h/templ") == "gomod"
    assert dr._infer_ecosystem_from_repo(tmp_path, "python_multipart") == "uv"
    assert dr._infer_ecosystem_from_repo(tmp_path, "actions/checkout") == "github-actions"
    assert dr._infer_ecosystem_from_repo(tmp_path, "unknown-pkg") == "unknown"

    seen_updates: list[dr.DependencyUpdate] = []

    def fake_apply(wt_path: Path, update: dr.DependencyUpdate, *, repo: str, gh_env):
        seen_updates.append(update)
        return False, "stop after inference check"

    def fake_run_command(cmd, cwd=None, *, timeout=30.0, env=None):
        argv = list(cmd)
        if argv[0] == "git":
            return 0, "", ""
        if argv[:2] == ["gh", "api"] and "/issues/55" in argv[-1]:
            return (
                0,
                json.dumps(
                    {
                        "number": 55,
                        "title": "Upgrade python_multipart to 0.0.20",
                        "body": "Security update without path hint",
                        "author": {"login": "dependabot[bot]"},
                        "authorAssociation": "NONE",
                        "labels": [],
                    }
                ),
                "",
            )
        raise AssertionError(f"Unexpected command: {argv}")

    monkeypatch.setattr(dr, "_create_isolated_worktree", lambda *_a, **_kw: None)
    monkeypatch.setattr(dr, "_remove_worktree", lambda *_a, **_kw: None)
    monkeypatch.setattr(dr, "_apply_deterministic_issue_update", fake_apply)
    monkeypatch.setattr(dr, "run_command", fake_run_command)

    result = dr._evaluate_and_resolve_single_issue(
        "pmgraham/datagrunt-studio",
        55,
        tmp_path,
        [],
        dry_run=True,
        use_ai=False,
        merge_lock=threading.Lock(),
        gh_env={},
    )
    assert result.action == "blocked"
    assert len(seen_updates) == 1
    assert seen_updates[0].ecosystem == "uv"


def test_apply_deterministic_issue_update_uv_constraints_and_gha_annotated_tags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker_dir = tmp_path / "worker"
    worker_dir.mkdir()
    pyproject = worker_dir / "pyproject.toml"
    pyproject.write_text(
        '[project]\nname = "w"\ndependencies = [\n'
        '    "fastapi>=0.115,<1.0",\n'
        '    "python_multipart>=0.0.9,<0.1.0",\n'
        "]\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(dr.shutil, "which", lambda name: f"/usr/bin/{name}")
    uv_cmds: list[list[str]] = []

    def fake_uv_run(cmd, cwd=None, *, timeout=30.0, env=None):
        uv_cmds.append(list(cmd))
        return 0, "synced", ""

    monkeypatch.setattr(dr, "run_command", fake_uv_run)

    ok_f, _ = dr._apply_deterministic_issue_update(
        tmp_path,
        dr.DependencyUpdate("fastapi", "0.115", "0.116.0", "uv", "minor"),
        repo="pmgraham/datagrunt-studio",
        gh_env={},
    )
    assert ok_f is True
    ok_pm, _ = dr._apply_deterministic_issue_update(
        tmp_path,
        dr.DependencyUpdate("python-multipart", "0.0.9", "0.0.20", "uv", "patch"),
        repo="pmgraham/datagrunt-studio",
        gh_env={},
    )
    assert ok_pm is True
    updated_toml = pyproject.read_text(encoding="utf-8")
    assert '"fastapi>=0.116.0,<1.0"' in updated_toml
    assert '"python_multipart>=0.0.20,<0.1.0"' in updated_toml
    assert len(uv_cmds) == 2

    # GitHub Actions annotated tag dereferencing + /commits fallback + lightweight tag
    wf_dir = tmp_path / ".github" / "workflows"
    wf_dir.mkdir(parents=True)
    ci_yml = wf_dir / "ci.yml"

    tag_sha = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    commit_sha_1 = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    commit_sha_2 = "cccccccccccccccccccccccccccccccccccccccc"
    commit_sha_3 = "dddddddddddddddddddddddddddddddddddddddd"

    def fake_gha_cmd(cmd, cwd=None, *, timeout=30.0, env=None):
        endpoint = cmd[-1]
        if endpoint == "repos/actions/checkout/git/ref/tags/v5":
            return 0, json.dumps({"object": {"type": "tag", "sha": tag_sha}}), ""
        if endpoint == f"repos/actions/checkout/git/tags/{tag_sha}":
            return 0, json.dumps({"object": {"type": "commit", "sha": commit_sha_1}}), ""
        if endpoint == "repos/actions/setup-go/git/ref/tags/v6":
            return 0, json.dumps({"object": {"type": "tag", "sha": tag_sha}}), ""
        if endpoint == f"repos/actions/setup-go/git/tags/{tag_sha}":
            return 1, "", "tag object not found"
        if endpoint == "repos/actions/setup-go/commits/v6":
            return 0, json.dumps({"sha": commit_sha_2}), ""
        if endpoint == "repos/astral-sh/setup-uv/git/ref/tags/v4":
            return 0, json.dumps({"object": {"type": "commit", "sha": commit_sha_3}}), ""
        raise AssertionError(f"Unexpected API call: {cmd}")

    monkeypatch.setattr(dr, "run_command", fake_gha_cmd)

    ci_yml.write_text(
        "steps:\n  - uses: actions/checkout@v4\n  - uses: actions/setup-go@v5\n  - uses: astral-sh/setup-uv@v3\n",
        encoding="utf-8",
    )

    assert (
        dr._apply_deterministic_issue_update(
            tmp_path,
            dr.DependencyUpdate("actions/checkout", "v4", "v5", "github-actions", "major"),
            repo="pmgraham/datagrunt-studio",
            gh_env={},
        )[0]
        is True
    )
    assert (
        dr._apply_deterministic_issue_update(
            tmp_path,
            dr.DependencyUpdate("actions/setup-go", "v5", "v6", "github-actions", "major"),
            repo="pmgraham/datagrunt-studio",
            gh_env={},
        )[0]
        is True
    )
    assert (
        dr._apply_deterministic_issue_update(
            tmp_path,
            dr.DependencyUpdate("astral-sh/setup-uv", "v3", "v4", "github-actions", "major"),
            repo="pmgraham/datagrunt-studio",
            gh_env={},
        )[0]
        is True
    )

    wf_content = ci_yml.read_text(encoding="utf-8")
    assert f"uses: actions/checkout@{commit_sha_1} # v5" in wf_content
    assert f"uses: actions/setup-go@{commit_sha_2} # v6" in wf_content
    assert f"uses: astral-sh/setup-uv@{commit_sha_3} # v4" in wf_content


def test_find_matching_dependabot_pr_matches_issue_branch() -> None:
    update = dr.DependencyUpdate("fastapi", "0.115.0", "0.116.0", "uv", "minor")
    untrusted_and_closed = [
        # External fork PR spoofing the fix branch name
        {
            "number": 199,
            "title": "fix(deps): automated update",
            "body": "Closes #42",
            "author": {"login": "attacker"},
            "headRefName": "fix/dependabot-issue-42",
            "isCrossRepository": True,
            "headRepositoryOwner": {"login": "attacker"},
            "state": "OPEN",
        },
        # Same-repo flag false but wrong headRepositoryOwner
        {
            "number": 200,
            "title": "fix(deps): automated update",
            "body": "",
            "author": {"login": "github-actions[bot]"},
            "headRefName": "fix/dependabot-issue-42",
            "isCrossRepository": False,
            "headRepositoryOwner": {"login": "attacker"},
            "state": "OPEN",
        },
        # Untrusted author without same-repo verification
        {
            "number": 202,
            "title": "fix(deps): automated update",
            "body": "",
            "author": {"login": "random-user"},
            "headRefName": "fix/dependabot-issue-42",
            "state": "OPEN",
        },
        # Closed (unmerged) PR must not block issue resolution
        {
            "number": 203,
            "title": "fix(deps): automated update",
            "body": "Closes #42",
            "author": {"login": "github-actions[bot]"},
            "headRefName": "fix/dependabot-issue-42",
            "isCrossRepository": False,
            "headRepositoryOwner": {"login": "pmgraham"},
            "state": "CLOSED",
        },
        # Substring issue ref #4 must not match #42
        {
            "number": 204,
            "title": "build(deps): unrelated",
            "body": "Tracks #420",
            "author": {"login": "dependabot[bot]"},
            "headRefName": "dependabot/pip/worker/other-1.0",
            "isCrossRepository": False,
            "headRepositoryOwner": {"login": "pmgraham"},
            "state": "OPEN",
        },
    ]
    assert (
        dr._find_matching_dependabot_pr(
            42,
            update,
            untrusted_and_closed,
            expected_repo="pmgraham/datagrunt-studio",
        )
        is None
    )

    candidates = [
        *untrusted_and_closed,
        {
            "number": 201,
            "title": "fix(deps): automated update",
            "body": "No issue link in body",
            "author": {"login": "github-actions[bot]"},
            "headRefName": "fix/dependabot-issue-42",
            "isCrossRepository": False,
            "headRepositoryOwner": {"login": "pmgraham"},
            "state": "OPEN",
        },
    ]
    matched = dr._find_matching_dependabot_pr(
        42,
        update,
        candidates,
        expected_repo="pmgraham/datagrunt-studio",
    )
    assert matched is not None
    assert matched["number"] == 201


def test_capture_snapshot_strips_virtual_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VIRTUAL_ENV", "/leaked/parent/.venv")
    worker_dir = tmp_path / "worker"
    venv_bin = worker_dir / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    (venv_bin / "pytest").write_text("#!/bin/sh\n", encoding="utf-8")
    (venv_bin / "ruff").write_text("#!/bin/sh\n", encoding="utf-8")
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir()
    (scripts_dir / "smoke.sh").write_text("#!/bin/sh\n", encoding="utf-8")

    monkeypatch.setattr(dr.shutil, "which", lambda name: f"/usr/bin/{name}")
    seen_envs: list[tuple[list[str], dict[str, str] | None]] = []

    def fake_run_command(cmd, cwd=None, *, timeout=30.0, env=None):
        argv = list(cmd)
        if argv[:2] == ["git", "rev-parse"]:
            return 0, "deadbeef", ""
        seen_envs.append((argv, dict(env) if env is not None else None))
        return 0, "", ""

    monkeypatch.setattr(dr, "run_command", fake_run_command)
    snap = dr.capture_snapshot(tmp_path, "before", run_smoke=True)
    assert snap.go_vet_ok is True
    assert snap.ruff_ok is True
    assert snap.smoke_ok is True
    assert len(seen_envs) == 7  # go vet, go test, pytest, ruff check, ruff format, go build, smoke.sh
    for argv, env in seen_envs:
        assert env is not None, f"Expected explicit clean env for {argv}"
        assert "VIRTUAL_ENV" not in env, f"VIRTUAL_ENV leaked into {argv}"
