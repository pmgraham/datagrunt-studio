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
from datetime import datetime, timedelta, timezone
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


@pytest.fixture(autouse=True)
def _reset_resolver_caches() -> None:
    dr._ENSURED_LABELS.clear()
    with dr._PORT_LOCK:
        dr._RECENT_PORTS.clear()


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
    assert ai_block.ai_model == "gemini-helium"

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
    assert ai_pass.ai_model == "gemini-helium"


def test_ai_review_scrubs_env_and_falls_back_helium_to_neon(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert dr.resolve_model_chain("") == ("gemini-helium", "gemini-4-neon")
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
        if model_name == "gemini-helium":
            raise RuntimeError("429 RESOURCE_EXHAUSTED")
        return '{"has_breaking_changes": false, "confidence": "high", "reasons": [], "signals": []}'

    monkeypatch.setattr(dr, "_chat_with_model", fake_chat)
    update = dr.DependencyUpdate("duckdb", "1.0.0", "2.0.0", "uv", "major")
    verdict, used_model = asyncio.run(dr._run_ai_breaking_change_review(update, "BREAKING CHANGE", "", tmp_path))

    assert attempted == ["gemini-helium", "gemini-4-neon"]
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
            "gemini-helium",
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
                num = int(argv[3])
                pr_metas[num]["headRefOid"] = "2222222222222222222222222222222222229999"
                return 0, "updated", ""
            if sub == ["pr", "review"]:
                num = int(argv[3])
                if num == 11:
                    return 1, "", "HTTP 403: Resource not accessible by integration (can_approve_pull_request_reviews)"
                return 0, "approved", ""
            if sub == ["pr", "merge"]:
                return 0, "merged", ""
            if sub in (["pr", "comment"], ["pr", "edit"], ["label", "create"]):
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
            if argv[1:] == ["diff", "--name-only"]:
                return 0, "worker/pyproject.toml", ""
            if argv[1:] in (["diff", "--cached", "--name-only"], ["ls-files", "--others", "--exclude-standard"]):
                return 0, "", ""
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
            if sub in (["issue", "close"], ["issue", "comment"], ["issue", "edit"], ["label", "create"]):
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
    assert any(c[:4] == ["gh", "issue", "edit", "22"] and "--add-label" in c for c in gh_calls)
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


def test_capture_snapshot_strips_credentials_and_provider_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stripped_env = {
        "GEMINI_API_KEY": "AIza-secret",
        "ANTHROPIC_API_KEY": "sk-ant-secret",
        "OPENAI_API_KEY": "sk-openai-secret",
        "OLLAMA_HOST": "http://127.0.0.1:11434",
        "USE_VERTEX": "true",
        "GCP_PROJECT": "secret-project",
        "GCP_LOCATION": "us-central1",
        "GOOGLE_API_KEY": "google-secret",
        "GOOGLE_APPLICATION_CREDENTIALS": "/tmp/sa.json",
        "GITHUB_TOKEN": "ghp_secret",
        "GH_TOKEN": "gho_secret",
        "SITE_TOKEN": "ghs_secret",
        "SITE_APP_PRIVATE_KEY": "-----BEGIN PRIVATE KEY-----",
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_VALUE_0": "AUTHORIZATION: basic secret",
        "VIRTUAL_ENV": "/leaked/parent/.venv",
    }
    for key, val in stripped_env.items():
        monkeypatch.setenv(key, val)

    worker_dir = tmp_path / "worker"
    worker_dir.mkdir()
    (worker_dir / "pyproject.toml").write_text('[project]\nname = "w"\n', encoding="utf-8")
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir()
    (scripts_dir / "smoke.sh").write_text("#!/bin/sh\n", encoding="utf-8")

    monkeypatch.setattr(dr.shutil, "which", lambda name: f"/usr/bin/{name}")
    seen_envs: list[tuple[list[str], dict[str, str] | None]] = []

    def fake_run_command(cmd, cwd=None, *, timeout=30.0, env=None):
        argv = list(cmd)
        seen_envs.append((argv, dict(env) if env is not None else None))
        if argv[:2] == ["git", "rev-parse"]:
            return 0, "deadbeef", ""
        if argv[:3] == ["/usr/bin/uv", "sync", "--extra"]:
            venv_bin = worker_dir / ".venv" / "bin"
            venv_bin.mkdir(parents=True, exist_ok=True)
            (venv_bin / "pytest").write_text("#!/bin/sh\n", encoding="utf-8")
            (venv_bin / "ruff").write_text("#!/bin/sh\n", encoding="utf-8")
        return 0, "", ""

    monkeypatch.setattr(dr, "run_command", fake_run_command)
    snap = dr.capture_snapshot(tmp_path, "before", run_smoke=True)
    assert snap.go_vet_ok is True
    assert snap.ruff_ok is True
    assert snap.smoke_ok is True

    observed_cmds = [argv for argv, _ in seen_envs]
    assert any(c[:3] == ["/usr/bin/uv", "sync", "--extra"] for c in observed_cmds)
    assert any(c[:2] == ["/usr/bin/go", "vet"] for c in observed_cmds)
    assert any(c[:2] == ["/usr/bin/go", "test"] for c in observed_cmds)
    assert any(c[0].endswith("/pytest") for c in observed_cmds)
    assert any(c[0].endswith("/ruff") and c[1] == "check" for c in observed_cmds)
    assert any(c[0].endswith("/ruff") and c[1] == "format" for c in observed_cmds)
    assert any(c[:2] == ["/usr/bin/go", "build"] for c in observed_cmds)
    assert any(c[0].endswith("/smoke.sh") for c in observed_cmds)

    for argv, env in seen_envs:
        assert env is not None, f"Expected explicit clean env for {argv}"
        for key in stripped_env:
            assert key not in env, f"{key} leaked into {argv}"

    assert dr._has_ai_credentials() is True
    for key, val in stripped_env.items():
        assert os.environ.get(key) == val, f"{key} was mutated in os.environ"


# ---------------------------------------------------------------------------
# 8. Zero-touch auto-merge & parallel snapshot improvements
# ---------------------------------------------------------------------------


def test_allocate_loopback_port_thread_safe_and_resets_recent_cache() -> None:
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=12) as pool:
        ports = list(pool.map(lambda _: dr._allocate_loopback_port(), range(48)))

    assert len(ports) == 48
    assert len(set(ports)) == 48
    assert all(1 <= p <= 65535 for p in ports)

    # Populate > 128 entries and verify _RECENT_PORTS resets cleanly on next allocation
    with dr._PORT_LOCK:
        dr._RECENT_PORTS.clear()
        dr._RECENT_PORTS.update(range(10000, 10129))
        assert len(dr._RECENT_PORTS) == 129

    new_port = dr._allocate_loopback_port()
    with dr._PORT_LOCK:
        assert dr._RECENT_PORTS == {new_port}


def test_capture_snapshot_syncs_worker_venv_before_go_test(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    worker_dir = tmp_path / "worker"
    worker_dir.mkdir()
    (worker_dir / "pyproject.toml").write_text('[project]\nname = "w"\n', encoding="utf-8")

    monkeypatch.setattr(dr.shutil, "which", lambda name: f"/usr/bin/{name}")
    cmds: list[list[str]] = []

    def fake_run_command(cmd, cwd=None, *, timeout=30.0, env=None):
        argv = list(cmd)
        if argv[:2] == ["git", "rev-parse"]:
            return 0, "cafebabe", ""
        cmds.append(argv)
        if argv[:3] == ["/usr/bin/uv", "sync", "--extra"]:
            venv_bin = worker_dir / ".venv" / "bin"
            venv_bin.mkdir(parents=True, exist_ok=True)
            (venv_bin / "pytest").write_text("#!/bin/sh\n", encoding="utf-8")
            (venv_bin / "ruff").write_text("#!/bin/sh\n", encoding="utf-8")
            (venv_bin / "python").write_text("#!/bin/sh\n", encoding="utf-8")
        return 0, "", ""

    monkeypatch.setattr(dr, "run_command", fake_run_command)
    snap = dr.capture_snapshot(tmp_path, "before", run_smoke=False)
    assert snap.go_vet_ok is True
    assert snap.ruff_ok is True
    assert cmds[0][:3] == ["/usr/bin/uv", "sync", "--extra"]
    go_vet_idx = next(i for i, c in enumerate(cmds) if c[:2] == ["/usr/bin/go", "vet"])
    go_test_idx = next(i for i, c in enumerate(cmds) if c[:2] == ["/usr/bin/go", "test"])
    assert 0 < go_vet_idx < go_test_idx


def test_capture_before_after_snapshots_runs_concurrently(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    before_dir = tmp_path / "before"
    after_dir = tmp_path / "after"
    before_dir.mkdir()
    after_dir.mkdir()

    lock = threading.Lock()
    active = 0
    max_active = 0

    def fake_capture(repo_dir: Path, label: str, *, run_smoke: bool = True):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
        try:
            time.sleep(0.05)
            return _make_snapshot(label=label, commit_sha=repo_dir.name)
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(dr, "capture_snapshot", fake_capture)
    before_snap, after_snap = dr._capture_before_after_snapshots(before_dir, after_dir, run_smoke=False)
    assert max_active == 2
    assert before_snap.label == "before" and before_snap.commit_sha == "before"
    assert after_snap.label == "after" and after_snap.commit_sha == "after"


def test_label_helpers_anti_spam_discovery_and_removal(monkeypatch: pytest.MonkeyPatch) -> None:
    assert dr._has_label({"labels": [{"name": "Needs-Human-Review"}]}, "needs-human-review") is True
    assert dr._has_label({"labels": ["needs-human-review"]}, "NEEDS-HUMAN-REVIEW") is True
    assert dr._has_label({"labels": [{"name": "dependencies"}]}, "needs-human-review") is False
    assert dr._has_label({}, "needs-human-review") is False
    assert dr._has_label("not-a-dict", "needs-human-review") is False  # type: ignore[arg-type]

    gh_calls: list[list[str]] = []

    def fake_run(cmd, cwd=None, *, timeout=30.0, env=None):
        argv = list(cmd)
        gh_calls.append(argv)
        return 0, "", ""

    monkeypatch.setattr(dr, "run_command", fake_run)

    # _ensure_label caches per (repo, label)
    dr._post_pr_block("pmgraham/datagrunt-studio", 10, "blocked pr", gh_env={})
    dr._post_issue_block("pmgraham/datagrunt-studio", 20, "blocked issue", gh_env={})
    label_creates = [c for c in gh_calls if c[:3] == ["gh", "label", "create"]]
    assert len(label_creates) == 1
    assert "--force" in label_creates[0]
    assert ["gh", "pr", "comment", "10", "--repo", "pmgraham/datagrunt-studio", "--body", "blocked pr"] in gh_calls
    assert [
        "gh",
        "pr",
        "edit",
        "10",
        "--repo",
        "pmgraham/datagrunt-studio",
        "--add-label",
        "needs-human-review",
    ] in gh_calls
    assert [
        "gh",
        "issue",
        "comment",
        "20",
        "--repo",
        "pmgraham/datagrunt-studio",
        "--body",
        "blocked issue",
    ] in gh_calls
    assert [
        "gh",
        "issue",
        "edit",
        "20",
        "--repo",
        "pmgraham/datagrunt-studio",
        "--add-label",
        "needs-human-review",
    ] in gh_calls

    # discover_open_dependabot requests labels and skips needs-human-review items
    seen_pr_list_cmd: list[str] = []

    def fake_discover(cmd, cwd=None, *, timeout=30.0, env=None):
        argv = list(cmd)
        if argv[:3] == ["gh", "pr", "list"]:
            seen_pr_list_cmd.extend(argv)
            return (
                0,
                json.dumps(
                    [
                        {
                            "number": 1,
                            "author": {"login": "dependabot[bot]"},
                            "isDraft": False,
                            "isCrossRepository": False,
                            "headRepositoryOwner": {"login": "pmgraham"},
                            "labels": [{"name": "needs-human-review"}],
                        },
                        {
                            "number": 2,
                            "author": {"login": "dependabot[bot]"},
                            "isDraft": False,
                            "isCrossRepository": False,
                            "headRepositoryOwner": {"login": "pmgraham"},
                            "labels": [{"name": "dependencies"}],
                        },
                    ]
                ),
                "",
            )
        if argv[:2] == ["gh", "api"] and "/issues?" in argv[-1]:
            return (
                0,
                json.dumps(
                    [
                        [
                            {
                                "number": 11,
                                "user": {"login": "dependabot[bot]"},
                                "labels": [{"name": "Needs-Human-Review"}],
                            },
                            {
                                "number": 12,
                                "user": {"login": "dependabot[bot]"},
                                "labels": [],
                            },
                        ]
                    ]
                ),
                "",
            )
        raise AssertionError(f"Unexpected command: {argv}")

    monkeypatch.setattr(dr, "run_command", fake_discover)
    discovered = dr.discover_open_dependabot("pmgraham/datagrunt-studio")
    assert discovered == {"prs": [2], "issues": [12]}
    json_idx = seen_pr_list_cmd.index("--json")
    assert "labels" in seen_pr_list_cmd[json_idx + 1].split(",")


def test_remove_needs_human_review_label_on_successful_pr_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = "pmgraham/datagrunt-studio"
    gh_calls: list[list[str]] = []

    pr_meta = {
        "number": 70,
        "title": "build(deps): bump github.com/pkg/errors from v0.9.0 to v0.9.1",
        "body": "Patch update",
        "author": {"login": "dependabot[bot]"},
        "isDraft": False,
        "isCrossRepository": False,
        "headRepositoryOwner": {"login": "pmgraham"},
        "baseRefName": "main",
        "headRefName": "dependabot/go_modules/pkg/errors-0.9.1",
        "headRefOid": "4444444444444444444444444444444444444444",
        "mergeStateStatus": "CLEAN",
        "mergeable": "MERGEABLE",
        "files": [{"path": "go.mod"}, {"path": "go.sum"}],
        "labels": [{"name": "needs-human-review"}],
        "state": "OPEN",
    }

    def fake_run(cmd, cwd=None, *, timeout=30.0, env=None):
        argv = list(cmd)
        if argv[0] == "git":
            if argv[1:3] == ["rev-parse", "FETCH_HEAD"]:
                return 0, "deadbeef" * 5, ""
            return 0, "", ""
        gh_calls.append(argv)
        sub = argv[1:3]
        if sub == ["pr", "view"]:
            return 0, json.dumps(pr_meta), ""
        if sub == ["pr", "checks"]:
            return 0, json.dumps([{"name": "ci", "state": "SUCCESS", "bucket": "pass"}]), ""
        if sub == ["pr", "review"]:
            return 0, "approved", ""
        if sub == ["pr", "merge"]:
            return 0, "merged", ""
        if sub == ["pr", "edit"]:
            return 0, "", ""
        raise AssertionError(f"Unexpected command: {argv}")

    monkeypatch.setattr(dr, "_create_isolated_worktree", lambda *_a, **_kw: None)
    monkeypatch.setattr(dr, "_remove_worktree", lambda *_a, **_kw: None)
    monkeypatch.setattr(dr, "capture_snapshot", lambda _wt, label, run_smoke=True: _make_snapshot(label=label))
    monkeypatch.setattr(dr, "run_command", fake_run)

    res = dr._evaluate_and_resolve_single_pr(
        repo,
        70,
        tmp_path,
        dry_run=False,
        use_ai=False,
        merge_lock=threading.Lock(),
        gh_env={},
    )
    assert res.action == "merged"
    assert [
        "gh",
        "pr",
        "edit",
        "70",
        "--repo",
        repo,
        "--remove-label",
        "needs-human-review",
    ] in gh_calls


def test_ci_workflow_dispatch_fallback_missing_and_transient_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = {"now": 0.0}
    sleeps: list[float] = []

    def fake_sleep(sec: float) -> None:
        sleeps.append(sec)
        clock["now"] += sec

    monkeypatch.setattr(dr.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(dr.time, "sleep", fake_sleep)

    # 1) expect_checks=True: 2 consecutive no_checks -> dispatches ci.yml ONCE -> waits and passes
    calls_1: list[list[str]] = []
    responses_1 = iter(
        [
            (1, "", "no checks reported"),
            (0, "[]", ""),
            (0, "", ""),  # workflow run ci.yml
            (0, "[]", ""),  # grace wait
            (0, json.dumps([{"name": "ci", "state": "SUCCESS", "bucket": "pass"}]), ""),
        ]
    )

    def fake_cmd_1(cmd, cwd=None, *, timeout=30.0, env=None):
        calls_1.append(list(cmd))
        return next(responses_1)

    monkeypatch.setattr(dr, "run_command", fake_cmd_1)
    ok_1, detail_1 = dr._wait_for_pr_checks_with_dispatch(
        "pmgraham/datagrunt-studio",
        15,
        gh_env={},
        expect_checks=True,
        head_branch="fix/dependabot-issue-15",
    )
    assert ok_1 is True
    assert "passing" in detail_1
    dispatch_calls_1 = [c for c in calls_1 if c[:3] == ["gh", "workflow", "run"]]
    assert dispatch_calls_1 == [
        ["gh", "workflow", "run", "ci.yml", "--repo", "pmgraham/datagrunt-studio", "--ref", "fix/dependabot-issue-15"]
    ]

    # 2) expect_checks=False: Failing CI checks -> dispatches ci.yml ONCE -> sleeps -> polls run -> passes
    clock["now"] = 0.0
    sleeps.clear()
    calls_2: list[list[str]] = []
    responses_2 = iter(
        [
            (0, json.dumps([{"name": "ci", "state": "FAILURE", "bucket": "fail"}]), ""),
            (0, "", ""),  # workflow run ci.yml
            (
                0,
                json.dumps(
                    [
                        {
                            "databaseId": 501,
                            "headSha": "deadbeef" * 5,
                            "status": "in_progress",
                            "conclusion": "",
                            "createdAt": "2026-12-13T10:00:00Z",
                        }
                    ]
                ),
                "",
            ),
            (
                0,
                json.dumps(
                    [
                        {
                            "databaseId": 501,
                            "headSha": "deadbeef" * 5,
                            "status": "completed",
                            "conclusion": "success",
                            "createdAt": "2026-12-13T10:00:00Z",
                        }
                    ]
                ),
                "",
            ),
        ]
    )

    def fake_cmd_2(cmd, cwd=None, *, timeout=30.0, env=None):
        calls_2.append(list(cmd))
        return next(responses_2)

    monkeypatch.setattr(dr, "run_command", fake_cmd_2)
    ok_2, detail_2 = dr._wait_for_pr_checks_with_dispatch(
        "pmgraham/datagrunt-studio",
        16,
        gh_env={},
        expect_checks=False,
        head_branch="dependabot/pip/worker/fastapi-0.116.0",
    )
    assert ok_2 is True
    assert "passing" in detail_2
    assert len([c for c in calls_2 if c[:3] == ["gh", "workflow", "run"]]) == 1
    assert any(c[:3] == ["gh", "run", "list"] and "--event" in c and "workflow_dispatch" in c for c in calls_2)
    assert dr._CI_POLL_INTERVAL_SECONDS in sleeps


def test_approve_and_merge_pr_unknown_refresh_and_dirty_rebase_handling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = {"now": 0.0}
    sleeps: list[float] = []

    def fake_sleep(sec: float) -> None:
        sleeps.append(sec)
        clock["now"] += sec

    monkeypatch.setattr(dr.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(dr.time, "sleep", fake_sleep)

    # 1) UNKNOWN mergeStateStatus refreshes after 2.0s sleep and merges on CLEAN
    calls_unknown: list[list[str]] = []

    def fake_unknown(cmd, cwd=None, *, timeout=30.0, env=None):
        argv = list(cmd)
        calls_unknown.append(argv)
        sub = argv[1:3]
        if sub == ["pr", "view"]:
            return (
                0,
                json.dumps(
                    {
                        "state": "OPEN",
                        "mergeStateStatus": "CLEAN",
                        "mergeable": "MERGEABLE",
                        "headRefName": "dependabot/go_modules/foo-1.0.1",
                        "headRefOid": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                    }
                ),
                "",
            )
        if sub == ["pr", "checks"]:
            return 0, json.dumps([{"name": "ci", "state": "SUCCESS", "bucket": "pass"}]), ""
        if sub == ["pr", "review"]:
            return 0, "approved", ""
        if sub == ["pr", "merge"]:
            return 0, "merged", ""
        raise AssertionError(f"Unexpected command: {argv}")

    monkeypatch.setattr(dr, "run_command", fake_unknown)
    res_unknown = dr._approve_and_merge_pr(
        "pmgraham/datagrunt-studio",
        50,
        {
            "state": "OPEN",
            "mergeStateStatus": "UNKNOWN",
            "headRefName": "dependabot/go_modules/foo-1.0.1",
            "headRefOid": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        },
        "audit",
        gh_env={},
    )
    assert res_unknown == (True, True, None, None)
    assert 2.0 in sleeps

    # 2) DIRTY mergeStateStatus without existing marker -> posts @dependabot rebase, exits 0 via resolve-pr
    head_oid = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    dirty_pr_meta = {
        "number": 51,
        "title": "build(deps): bump github.com/pkg/errors from v0.9.0 to v0.9.1",
        "body": "Patch update",
        "author": {"login": "dependabot[bot]"},
        "isDraft": False,
        "isCrossRepository": False,
        "headRepositoryOwner": {"login": "pmgraham"},
        "baseRefName": "main",
        "headRefName": "dependabot/go_modules/pkg/errors-0.9.1",
        "headRefOid": head_oid,
        "mergeStateStatus": "DIRTY",
        "mergeable": "CONFLICTING",
        "files": [{"path": "go.mod"}, {"path": "go.sum"}],
        "labels": [],
        "state": "OPEN",
    }

    existing_comments: list[dict[str, str]] = []
    dirty_calls: list[list[str]] = []

    def fake_dirty(cmd, cwd=None, *, timeout=30.0, env=None):
        argv = list(cmd)
        if argv[0] == "git":
            if argv[1:3] == ["rev-parse", "FETCH_HEAD"]:
                return 0, head_oid, ""
            return 0, "", ""
        dirty_calls.append(argv)
        sub = argv[1:3]
        if sub == ["pr", "view"]:
            return 0, json.dumps(dirty_pr_meta), ""
        if argv[:2] == ["gh", "api"] and "/comments" in argv[-1]:
            return 0, json.dumps(existing_comments), ""
        if sub in (["pr", "comment"], ["pr", "edit"], ["label", "create"]):
            return 0, "", ""
        raise AssertionError(f"Unexpected command: {argv}")

    monkeypatch.setattr(dr, "_create_isolated_worktree", lambda *_a, **_kw: None)
    monkeypatch.setattr(dr, "_remove_worktree", lambda *_a, **_kw: None)
    monkeypatch.setattr(dr, "capture_snapshot", lambda _wt, label, run_smoke=True: _make_snapshot(label=label))
    monkeypatch.setattr(dr, "run_command", fake_dirty)

    rc_rebased = dr.main(
        ["resolve-pr", "--repo", "pmgraham/datagrunt-studio", "--pr", "51", "--repo-dir", str(tmp_path)]
    )
    assert rc_rebased == 0
    comment_calls = [c for c in dirty_calls if c[:4] == ["gh", "pr", "comment", "51"]]
    assert len(comment_calls) == 1
    assert "@dependabot rebase" in comment_calls[0][-1]
    assert f"<!-- dependabot-auto-resolve-rebase:{head_oid} -->" in comment_calls[0][-1]
    assert not any(c[:4] == ["gh", "pr", "edit", "51"] for c in dirty_calls)

    # 3) DIRTY mergeStateStatus WITH existing marker -> blocks and applies needs-human-review
    dirty_calls.clear()
    existing_comments.append({"body": f"@dependabot rebase\n\n<!-- dependabot-auto-resolve-rebase:{head_oid} -->"})
    rc_still_dirty = dr.main(
        ["resolve-pr", "--repo", "pmgraham/datagrunt-studio", "--pr", "51", "--repo-dir", str(tmp_path)]
    )
    assert rc_still_dirty == 1
    assert any(c[:4] == ["gh", "pr", "edit", "51"] and "--add-label" in c for c in dirty_calls)


def test_issue_empty_uv_diff_diagnostic_and_stale_branch_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = "pmgraham/datagrunt-studio"

    # 1) Empty uv diff posts clear diagnostic via _post_issue_block
    uv_issue_meta = {
        "number": 90,
        "title": "Bump starlette from 0.40.0 to 0.41.0 in /worker",
        "body": "Transitive dependency bump",
        "author": {"login": "dependabot[bot]"},
        "authorAssociation": "NONE",
        "labels": [],
        "state": "OPEN",
    }
    uv_gh_calls: list[list[str]] = []

    def fake_uv_empty(cmd, cwd=None, *, timeout=30.0, env=None):
        argv = list(cmd)
        if argv[0] == "git":
            if argv[1:] in (
                ["diff", "--name-only"],
                ["diff", "--cached", "--name-only"],
                ["ls-files", "--others", "--exclude-standard"],
            ):
                return 0, "", ""
            return 0, "", ""
        uv_gh_calls.append(argv)
        if argv[:2] == ["gh", "api"] and "/issues/90" in argv[-1]:
            return 0, json.dumps(uv_issue_meta), ""
        if argv[1:3] in (["issue", "comment"], ["issue", "edit"], ["label", "create"]):
            return 0, "", ""
        raise AssertionError(f"Unexpected command: {argv}")

    monkeypatch.setattr(dr, "_create_isolated_worktree", lambda *_a, **_kw: None)
    monkeypatch.setattr(dr, "_remove_worktree", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        dr, "_apply_deterministic_issue_update", lambda *_a, **_kw: (True, "Updated uv dependency starlette -> 0.41.0")
    )
    monkeypatch.setattr(dr, "run_command", fake_uv_empty)

    uv_res = dr._evaluate_and_resolve_single_issue(
        repo,
        90,
        tmp_path,
        [],
        dry_run=False,
        use_ai=False,
        merge_lock=threading.Lock(),
        gh_env={},
    )
    assert uv_res.action == "blocked"
    assert "worker/pyproject.toml" in uv_res.summary
    assert "uv.lock" in uv_res.summary
    comment_bodies = [c[-1] for c in uv_gh_calls if c[:4] == ["gh", "issue", "comment", "90"]]
    assert len(comment_bodies) == 1
    assert "worker/pyproject.toml" in comment_bodies[0] and "uv.lock" in comment_bodies[0]
    assert any(c[:4] == ["gh", "issue", "edit", "90"] and "--add-label" in c for c in uv_gh_calls)

    # 2) Full issue resolution deletes stale remote branch before push, creates PR, closes & removes label
    issue_meta_ok = {
        "number": 91,
        "title": "Bump fastapi from 0.115.0 to 0.116.0 in /worker",
        "body": "Update fastapi",
        "author": {"login": "dependabot[bot]"},
        "authorAssociation": "NONE",
        "labels": [{"name": "needs-human-review"}],
        "state": "OPEN",
    }
    git_calls: list[list[str]] = []
    gh_calls: list[list[str]] = []

    def fake_full_issue(cmd, cwd=None, *, timeout=30.0, env=None):
        argv = list(cmd)
        if argv[0] == "git":
            git_calls.append(argv)
            if argv[1:] == ["diff", "--name-only"]:
                return 0, "worker/pyproject.toml", ""
            if argv[1:] in (["diff", "--cached", "--name-only"], ["ls-files", "--others", "--exclude-standard"]):
                return 0, "", ""
            if argv[:4] == ["git", "push", "origin", "--delete"]:
                return 1, "", "remote ref does not exist"
            return 0, "", ""
        gh_calls.append(argv)
        sub = argv[1:3]
        if argv[:2] == ["gh", "api"] and "/issues/91" in argv[-1]:
            return 0, json.dumps(issue_meta_ok), ""
        if sub == ["pr", "create"]:
            return 0, "https://github.com/pmgraham/datagrunt-studio/pull/301", ""
        if sub == ["pr", "view"]:
            return (
                0,
                json.dumps(
                    {
                        "state": "OPEN",
                        "mergeStateStatus": "CLEAN",
                        "headRefName": "fix/dependabot-issue-91",
                        "headRefOid": "cccccccccccccccccccccccccccccccccccccccc",
                    }
                ),
                "",
            )
        if sub == ["pr", "checks"]:
            return 0, json.dumps([{"name": "ci", "state": "SUCCESS", "bucket": "pass"}]), ""
        if sub == ["pr", "review"]:
            return 0, "approved", ""
        if sub == ["pr", "merge"]:
            return 0, "merged", ""
        if sub in (["issue", "close"], ["issue", "edit"]):
            return 0, "", ""
        raise AssertionError(f"Unexpected command: {argv}")

    monkeypatch.setattr(dr, "capture_snapshot", lambda _wt, label, run_smoke=True: _make_snapshot(label=label))
    monkeypatch.setattr(dr, "run_command", fake_full_issue)

    full_res = dr._evaluate_and_resolve_single_issue(
        repo,
        91,
        tmp_path,
        [],
        dry_run=False,
        use_ai=False,
        merge_lock=threading.Lock(),
        gh_env={},
    )
    assert full_res.action == "merged"
    assert full_res.closed is True
    assert full_res.details["created_pr"] == 301

    delete_idx = git_calls.index(["git", "push", "origin", "--delete", "fix/dependabot-issue-91"])
    push_idx = git_calls.index(["git", "push", "-u", "origin", "fix/dependabot-issue-91"])
    assert delete_idx < push_idx
    assert [
        "gh",
        "issue",
        "edit",
        "91",
        "--repo",
        repo,
        "--remove-label",
        "needs-human-review",
    ] in gh_calls


def test_ci_dispatch_skipped_when_second_poll_passes_and_merge_retry_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = {"now": 0.0}
    sleeps: list[float] = []

    def fake_sleep(sec: float) -> None:
        sleeps.append(sec)
        clock["now"] += sec

    monkeypatch.setattr(dr.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(dr.time, "sleep", fake_sleep)

    # 1) expect_checks=True + head_branch: 1st check no_checks -> sleep -> 2nd check pass -> 0 dispatches
    cmds_no_dispatch: list[list[str]] = []
    polls = iter(
        [
            (1, "", "no checks reported"),
            (0, json.dumps([{"name": "ci", "state": "SUCCESS", "bucket": "pass"}]), ""),
        ]
    )

    def fake_polls(cmd, cwd=None, *, timeout=30.0, env=None):
        cmds_no_dispatch.append(list(cmd))
        return next(polls)

    monkeypatch.setattr(dr, "run_command", fake_polls)
    ok, _ = dr._wait_for_pr_checks_with_dispatch(
        "pmgraham/datagrunt-studio",
        33,
        gh_env={},
        expect_checks=True,
        head_branch="dependabot/go_modules/foo-1.0.1",
    )
    assert ok is True
    assert len(cmds_no_dispatch) == 2
    assert not any(c[:3] == ["gh", "workflow", "run"] for c in cmds_no_dispatch)

    # 2) Jittered retry sleep respects max_total_seconds and max_attempts
    clock["now"] = 0.0
    sleeps.clear()
    monkeypatch.setattr(dr.random, "uniform", lambda _a, _b: 1.5)

    def fake_retry_fail(cmd, cwd=None, *, timeout=30.0, env=None):
        sub = list(cmd)[1:3]
        if sub == ["pr", "view"]:
            return 0, json.dumps({"state": "OPEN", "mergeStateStatus": "CLEAN", "mergeable": "MERGEABLE"}), ""
        if sub == ["pr", "checks"]:
            return 0, json.dumps([{"name": "ci", "state": "SUCCESS", "bucket": "pass"}]), ""
        if sub == ["pr", "review"]:
            return 0, "approved", ""
        if sub == ["pr", "merge"]:
            return 1, "", "Base branch was modified. Try again."
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(dr, "run_command", fake_retry_fail)
    approved, merged, _note, err = dr._approve_and_merge_pr(
        "pmgraham/datagrunt-studio",
        34,
        {"state": "OPEN", "mergeStateStatus": "CLEAN"},
        "audit",
        gh_env={},
        max_attempts=5,
        max_total_seconds=5.0,
    )
    assert approved is True and merged is False
    assert err is not None
    # attempt 1: delay = 2.0 + 1.5 = 3.5 (< 5.0); attempt 2: delay = 4.0 + 1.5 = 5.5 (clock becomes 9.0 >= 5.0);
    # attempt 3: (9.0 < 5.0) is False so loop breaks without extra sleep.
    assert sleeps == [3.5, 5.5]

    # 3) _cmd_evaluate_pr removes needs-human-review upon successful merge
    before_path = tmp_path / "before.json"
    after_path = tmp_path / "after.json"
    before_path.write_text(json.dumps(_make_snapshot(label="before").to_dict()), encoding="utf-8")
    after_path.write_text(json.dumps(_make_snapshot(label="after").to_dict()), encoding="utf-8")

    eval_calls: list[list[str]] = []
    pr_meta_labeled = {
        "number": 35,
        "title": "build(deps): bump github.com/stretchr/testify from v1.9.0 to v1.9.1",
        "body": "Patch update",
        "author": {"login": "dependabot[bot]"},
        "isDraft": False,
        "isCrossRepository": False,
        "headRepositoryOwner": {"login": "pmgraham"},
        "baseRefName": "main",
        "headRefName": "dependabot/go_modules/testify-1.9.1",
        "headRefOid": "dddddddddddddddddddddddddddddddddddddddd",
        "mergeStateStatus": "CLEAN",
        "mergeable": "MERGEABLE",
        "files": [{"path": "go.mod"}, {"path": "go.sum"}],
        "labels": [{"name": "needs-human-review"}],
        "state": "OPEN",
    }

    def fake_eval(cmd, cwd=None, *, timeout=30.0, env=None):
        argv = list(cmd)
        eval_calls.append(argv)
        sub = argv[1:3]
        if sub == ["pr", "view"]:
            return 0, json.dumps(pr_meta_labeled), ""
        if sub == ["pr", "diff"]:
            return 0, "+require github.com/stretchr/testify v1.9.1\n", ""
        if sub == ["pr", "checks"]:
            return 0, json.dumps([{"name": "ci", "state": "SUCCESS", "bucket": "pass"}]), ""
        if sub == ["pr", "review"]:
            return 0, "approved", ""
        if sub == ["pr", "merge"]:
            return 0, "merged", ""
        if sub == ["pr", "edit"]:
            return 0, "", ""
        raise AssertionError(f"Unexpected command: {argv}")

    monkeypatch.setattr(dr, "run_command", fake_eval)
    rc_eval = dr.main(
        [
            "evaluate-pr",
            "--repo",
            "pmgraham/datagrunt-studio",
            "--pr",
            "35",
            "--before-snapshot",
            str(before_path),
            "--after-snapshot",
            str(after_path),
            "--approve-and-merge",
        ]
    )
    assert rc_eval == 0
    assert [
        "gh",
        "pr",
        "edit",
        "35",
        "--repo",
        "pmgraham/datagrunt-studio",
        "--remove-label",
        "needs-human-review",
    ] in eval_calls


# ---------------------------------------------------------------------------
# 9. Review fix regressions (real git repo + CI/merge races + defensive checks)
# ---------------------------------------------------------------------------


def _init_real_git_repo(repo_dir: Path) -> str:
    """Create a real git repository with an initial commit on main and return its SHA."""
    assert dr.run_command(["git", "init", "-b", "main"], cwd=repo_dir)[0] == 0
    assert dr.run_command(["git", "config", "user.name", "Test Bot"], cwd=repo_dir)[0] == 0
    assert dr.run_command(["git", "config", "user.email", "test@example.com"], cwd=repo_dir)[0] == 0
    (repo_dir / "go.mod").write_text("module example.com/app\n\ngo 1.22.0\n", encoding="utf-8")
    (repo_dir / "worker").mkdir(parents=True, exist_ok=True)
    (repo_dir / "worker" / "pyproject.toml").write_text(
        '[project]\nname = "w"\ndependencies = ["fastapi>=0.115.0", "zope.interface>=6.0"]\n',
        encoding="utf-8",
    )
    assert dr.run_command(["git", "add", "."], cwd=repo_dir)[0] == 0
    assert dr.run_command(["git", "commit", "-m", "initial commit"], cwd=repo_dir)[0] == 0
    rc, sha, err = dr.run_command(["git", "rev-parse", "HEAD"], cwd=repo_dir)
    assert rc == 0, err
    return sha


def test_real_git_repo_before_wt_uses_base_sha_and_after_wt_uses_pr_head_sha(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    origin_dir = tmp_path / "origin.git"
    origin_dir.mkdir()
    assert dr.run_command(["git", "init", "--bare", "-b", "main"], cwd=origin_dir)[0] == 0

    work_clone = tmp_path / "seed"
    work_clone.mkdir()
    base_sha = _init_real_git_repo(work_clone)
    assert dr.run_command(["git", "remote", "add", "origin", str(origin_dir)], cwd=work_clone)[0] == 0
    assert dr.run_command(["git", "push", "-u", "origin", "main"], cwd=work_clone)[0] == 0

    # Create a distinct PR commit and push it to refs/pull/42/head
    assert dr.run_command(["git", "checkout", "-b", "dependabot/go_modules/pkg/errors-0.9.1"], cwd=work_clone)[0] == 0
    (work_clone / "go.mod").write_text("module example.com/app\n\ngo 1.22.0\n// bumped\n", encoding="utf-8")
    assert dr.run_command(["git", "add", "go.mod"], cwd=work_clone)[0] == 0
    assert dr.run_command(["git", "commit", "-m", "bump pkg/errors"], cwd=work_clone)[0] == 0
    rc_pr_sha, pr_head_sha, _ = dr.run_command(["git", "rev-parse", "HEAD"], cwd=work_clone)
    assert rc_pr_sha == 0 and pr_head_sha != base_sha
    assert dr.run_command(["git", "push", "origin", "HEAD:refs/pull/42/head"], cwd=work_clone)[0] == 0

    # Local clone used by resolver sits on main at base_sha
    local_repo = tmp_path / "local"
    assert dr.run_command(["git", "clone", str(origin_dir), str(local_repo)], cwd=tmp_path)[0] == 0

    pr_meta = {
        "number": 42,
        "title": "build(deps): bump github.com/pkg/errors from v0.9.0 to v0.9.1",
        "body": "Patch update",
        "author": {"login": "dependabot[bot]"},
        "isDraft": False,
        "isCrossRepository": False,
        "headRepositoryOwner": {"login": "pmgraham"},
        "baseRefName": "main",
        "headRefName": "dependabot/go_modules/pkg/errors-0.9.1",
        "headRefOid": pr_head_sha,
        "mergeStateStatus": "CLEAN",
        "mergeable": "MERGEABLE",
        "files": [{"path": "go.mod"}],
        "labels": [],
        "state": "OPEN",
    }

    real_run_command = dr.run_command
    observed_commits: dict[str, str] = {}

    def fake_run_command(cmd, cwd=None, *, timeout=30.0, env=None):
        argv = list(cmd)
        if argv[0] == "git":
            return real_run_command(argv, cwd=cwd, timeout=timeout, env=env)
        if argv[:3] == ["gh", "pr", "view"]:
            return 0, json.dumps(pr_meta), ""
        raise AssertionError(f"Unexpected command: {argv}")

    def fake_capture_snapshot(wt_path: Path, label: str, *, run_smoke: bool = True):
        rc, head_sha, err = real_run_command(["git", "rev-parse", "HEAD"], cwd=wt_path)
        assert rc == 0, err
        observed_commits[label] = head_sha
        return _make_snapshot(label=label, commit_sha=head_sha)

    monkeypatch.setattr(dr, "run_command", fake_run_command)
    monkeypatch.setattr(dr, "capture_snapshot", fake_capture_snapshot)

    res = dr._evaluate_and_resolve_single_pr(
        "pmgraham/datagrunt-studio",
        42,
        local_repo,
        dry_run=True,
        use_ai=False,
        merge_lock=threading.Lock(),
        gh_env={},
    )
    assert res.action == "dry-run-ready"
    assert observed_commits["before"] == base_sha
    assert observed_commits["after"] == pr_head_sha
    assert observed_commits["before"] != observed_commits["after"]


def test_real_git_repo_get_worktree_changed_files_unstaged_staged_untracked(tmp_path: Path) -> None:
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    _init_real_git_repo(repo_dir)

    # Unstaged modification to worker/pyproject.toml must return exact path without slicing off leading 'w'
    pyproject = repo_dir / "worker" / "pyproject.toml"
    pyproject.write_text(
        '[project]\nname = "w"\ndependencies = ["fastapi>=0.116.0", "zope.interface>=6.0"]\n',
        encoding="utf-8",
    )
    assert dr._get_worktree_changed_files(repo_dir) == ["worker/pyproject.toml"]

    # Stage go.mod, keep worker/pyproject.toml both staged and unstaged, and add untracked worker/uv.lock
    go_mod = repo_dir / "go.mod"
    go_mod.write_text("module example.com/app\n\ngo 1.22.0\n// staged\n", encoding="utf-8")
    assert dr.run_command(["git", "add", "go.mod", "worker/pyproject.toml"], cwd=repo_dir)[0] == 0
    pyproject.write_text(
        '[project]\nname = "w"\ndependencies = ["fastapi>=0.117.0", "zope.interface>=6.0"]\n',
        encoding="utf-8",
    )
    (repo_dir / "worker" / "uv.lock").write_text("version = 1\n", encoding="utf-8")

    changed = dr._get_worktree_changed_files(repo_dir)
    assert changed == ["worker/pyproject.toml", "go.mod", "worker/uv.lock"]


def test_ci_dispatch_and_stale_check_races(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = {"now": 0.0}
    sleeps: list[float] = []

    def fake_sleep(sec: float) -> None:
        sleeps.append(sec)
        clock["now"] += sec

    monkeypatch.setattr(dr.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(dr.time, "sleep", fake_sleep)

    # 1) expect_checks=True: dispatch failure fails closed with explicit reason
    responses_dispatch_fail = iter(
        [
            (1, "", "no checks reported"),
            (0, "[]", ""),
            (1, "", "workflow dispatch forbidden"),
        ]
    )
    monkeypatch.setattr(dr, "run_command", lambda *_a, **_kw: next(responses_dispatch_fail))
    ok_df, detail_df = dr._wait_for_pr_checks_with_dispatch(
        "pmgraham/datagrunt-studio",
        101,
        gh_env={},
        expect_checks=True,
        head_branch="fix/dependabot-issue-101",
    )
    assert ok_df is False
    assert "CI checks missing and dispatch failed" in detail_df

    # 2) expect_checks=True: dispatched=True but checks stay empty past 90s grace -> fails closed (no false-pass)
    clock["now"] = 0.0
    sleeps.clear()

    def fake_always_empty(cmd, cwd=None, *, timeout=30.0, env=None):
        argv = list(cmd)
        if argv[:3] == ["gh", "workflow", "run"]:
            return 0, "", ""
        if argv[:3] == ["gh", "pr", "checks"]:
            return 0, "[]", ""
        raise AssertionError(f"Unexpected command: {argv}")

    monkeypatch.setattr(dr, "run_command", fake_always_empty)
    ok_empty, detail_empty = dr._wait_for_pr_checks_with_dispatch(
        "pmgraham/datagrunt-studio",
        102,
        gh_env={},
        expect_checks=True,
        head_branch="fix/dependabot-issue-102",
    )
    assert ok_empty is False
    assert detail_empty == "Dispatched ci.yml but no CI checks appeared within grace period"

    # 3) Stale failing PR check does NOT abort _wait_for_dispatched_ci_run; filters by head_oid
    clock["now"] = 0.0
    sleeps.clear()
    new_oid = "9999999999999999999999999999999999999999"
    stale_oid = "1111111111111111111111111111111111111111"
    saw_commands: list[list[str]] = []

    def fake_stale_pr_check(cmd, cwd=None, *, timeout=30.0, env=None):
        argv = list(cmd)
        saw_commands.append(argv)
        sub = argv[1:3]
        if sub == ["pr", "checks"]:
            # Remains stale fail throughout
            return 0, json.dumps([{"name": "ci", "state": "FAILURE", "bucket": "fail"}]), ""
        if sub == ["workflow", "run"]:
            return 0, "", ""
        if sub == ["run", "list"]:
            run_list_calls = [c for c in saw_commands if c[1:3] == ["run", "list"]]
            if len(run_list_calls) == 1:
                return (
                    0,
                    json.dumps(
                        [
                            {
                                "databaseId": 700,
                                "headSha": stale_oid,
                                "status": "completed",
                                "conclusion": "failure",
                                "createdAt": "2026-12-13T09:00:00Z",
                            }
                        ]
                    ),
                    "",
                )
            return (
                0,
                json.dumps(
                    [
                        {
                            "databaseId": 701,
                            "headSha": new_oid,
                            "status": "completed",
                            "conclusion": "success",
                            "createdAt": "2026-12-13T10:00:00Z",
                        },
                        {
                            "databaseId": 700,
                            "headSha": stale_oid,
                            "status": "completed",
                            "conclusion": "failure",
                            "createdAt": "2026-12-13T09:00:00Z",
                        },
                    ]
                ),
                "",
            )
        raise AssertionError(f"Unexpected command: {argv}")

    monkeypatch.setattr(dr, "run_command", fake_stale_pr_check)
    ok_stale, detail_stale = dr._wait_for_pr_checks_with_dispatch(
        "pmgraham/datagrunt-studio",
        103,
        gh_env={},
        expect_checks=False,
        head_branch="dependabot/pip/worker/fastapi-0.116.0",
        head_oid=new_oid,
    )
    assert ok_stale is True
    assert "701" in detail_stale
    assert len([c for c in saw_commands if c[1:3] == ["pr", "checks"]]) == 1

    # 4) _wait_for_dispatched_ci_run fails closed if no run appears within 90s grace
    clock["now"] = 0.0
    sleeps.clear()
    monkeypatch.setattr(dr, "run_command", lambda *_a, **_kw: (0, "[]", ""))
    ok_missing, detail_missing = dr._wait_for_dispatched_ci_run(
        "pmgraham/datagrunt-studio",
        "fix/dependabot-issue-104",
        head_oid=new_oid,
        gh_env={},
    )
    assert ok_missing is False
    assert detail_missing == "Dispatched ci.yml run did not appear"

    # 5) _wait_for_dispatched_ci_run fails when conclusion != success
    clock["now"] = 0.0
    monkeypatch.setattr(
        dr,
        "run_command",
        lambda *_a, **_kw: (
            0,
            json.dumps(
                [
                    {
                        "databaseId": 808,
                        "headSha": new_oid,
                        "status": "completed",
                        "conclusion": "failure",
                        "createdAt": "2026-12-13T10:00:00Z",
                    }
                ]
            ),
            "",
        ),
    )
    ok_fail_run, detail_fail_run = dr._wait_for_dispatched_ci_run(
        "pmgraham/datagrunt-studio",
        "fix/dependabot-issue-105",
        head_oid=new_oid,
        gh_env={},
    )
    assert ok_fail_run is False
    assert "failure" in detail_fail_run


def test_post_update_branch_head_oid_polling_and_new_merge_retry_markers(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = {"now": 0.0}
    sleeps: list[float] = []

    def fake_sleep(sec: float) -> None:
        sleeps.append(sec)
        clock["now"] += sec

    monkeypatch.setattr(dr.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(dr.time, "sleep", fake_sleep)

    old_oid = "1111111111111111111111111111111111111111"
    new_oid = "2222222222222222222222222222222222222222"
    oid_polls = 0
    merge_calls = 0
    observed_head_oids: list[str] = []

    def fake_wait(
        repo,
        pr_number,
        *,
        gh_env,
        expect_checks=False,
        head_branch=None,
        head_oid="",
        max_wait_seconds=600.0,
    ):
        observed_head_oids.append(head_oid)
        return True, "All 1 CI checks passing"

    monkeypatch.setattr(dr, "_wait_for_pr_checks_with_dispatch", fake_wait)

    def fake_cmd(cmd, cwd=None, *, timeout=30.0, env=None):
        nonlocal oid_polls, merge_calls
        argv = list(cmd)
        sub = argv[1:3]
        if sub == ["pr", "update-branch"]:
            return 0, "updated", ""
        if sub == ["pr", "view"]:
            if "--json" in argv and argv[argv.index("--json") + 1] == "headRefOid":
                oid_polls += 1
                oid = old_oid if oid_polls == 1 else new_oid
                return 0, json.dumps({"headRefOid": oid}), ""
            return (
                0,
                json.dumps(
                    {
                        "state": "OPEN",
                        "mergeStateStatus": "CLEAN",
                        "mergeable": "MERGEABLE",
                        "headRefName": "dependabot/go_modules/foo-1.0.1",
                        "headRefOid": new_oid,
                    }
                ),
                "",
            )
        if sub == ["pr", "review"]:
            return 0, "approved", ""
        if sub == ["pr", "merge"]:
            merge_calls += 1
            if merge_calls == 1:
                return 1, "", "Required status check 'ci' is expected."
            if merge_calls == 2:
                return 1, "", "Waiting for status to be reported; mergeability unknown."
            return 0, "merged", ""
        raise AssertionError(f"Unexpected command: {argv}")

    monkeypatch.setattr(dr, "run_command", fake_cmd)
    res = dr._approve_and_merge_pr(
        "pmgraham/datagrunt-studio",
        110,
        {
            "state": "OPEN",
            "mergeStateStatus": "BEHIND",
            "headRefName": "dependabot/go_modules/foo-1.0.1",
            "headRefOid": old_oid,
        },
        "audit",
        gh_env={},
    )
    assert res == (True, True, None, None)
    assert oid_polls == 2
    assert observed_head_oids[0] == new_oid
    assert merge_calls == 3


def test_closed_issue_paginated_rebase_comments_and_defensive_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1) Closed issue short-circuits cleanly
    monkeypatch.setattr(
        dr,
        "run_command",
        lambda cmd, **_kw: (0, json.dumps({"number": 200, "state": "closed"}), ""),
    )
    closed_res = dr._evaluate_and_resolve_single_issue(
        "pmgraham/datagrunt-studio",
        200,
        tmp_path,
        [],
        dry_run=False,
        use_ai=False,
        merge_lock=threading.Lock(),
        gh_env={},
    )
    assert closed_res.action == "closed"
    assert closed_res.closed is True

    # 2) Paginated nested comment list detection + comment failure error return
    head_oid = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    marker = f"<!-- dependabot-auto-resolve-rebase:{head_oid} -->"
    pr_meta = {
        "author": {"login": "dependabot[bot]"},
        "isDraft": False,
        "isCrossRepository": False,
        "headRepositoryOwner": {"login": "pmgraham"},
        "state": "OPEN",
        "mergeStateStatus": "DIRTY",
        "headRefName": "dependabot/go_modules/foo-1.0.0",
        "headRefOid": head_oid,
    }

    seen_api_args: list[list[str]] = []

    def fake_paginated_comments(cmd, cwd=None, *, timeout=30.0, env=None):
        argv = list(cmd)
        if argv[:2] == ["gh", "api"]:
            seen_api_args.append(argv)
            # --paginate --slurp returns a list of pages
            return 0, json.dumps([[{"body": "unrelated"}], [{"body": f"@dependabot rebase\n\n{marker}"}]]), ""
        raise AssertionError(f"Unexpected command: {argv}")

    monkeypatch.setattr(dr, "run_command", fake_paginated_comments)
    res_persists = dr._approve_and_merge_pr("pmgraham/datagrunt-studio", 201, pr_meta, "audit", gh_env={})
    assert res_persists == (False, False, None, "Merge conflict (DIRTY) persists after @dependabot rebase")
    assert any("--paginate" in c and "--slurp" in c and "per_page=100" in c[-1] for c in seen_api_args)

    def fake_comment_fail(cmd, cwd=None, *, timeout=30.0, env=None):
        argv = list(cmd)
        if argv[:2] == ["gh", "api"]:
            return 0, json.dumps([[]]), ""
        if argv[:3] == ["gh", "pr", "comment"]:
            return 1, "", "HTTP 403 comment forbidden"
        raise AssertionError(f"Unexpected command: {argv}")

    monkeypatch.setattr(dr, "run_command", fake_comment_fail)
    res_comment_fail = dr._approve_and_merge_pr("pmgraham/datagrunt-studio", 202, pr_meta, "audit", gh_env={})
    assert res_comment_fail == (False, False, None, "Failed to request @dependabot rebase: HTTP 403 comment forbidden")

    # 3) _apply_deterministic_issue_update rejects leading '-' and supports dotted Python package names
    ok_dash_pkg, msg_dash_pkg = dr._apply_deterministic_issue_update(
        tmp_path,
        dr.DependencyUpdate("--evil-flag", "1.0.0", "1.1.0", "gomod", "minor"),
        repo="pmgraham/datagrunt-studio",
        gh_env={},
    )
    assert ok_dash_pkg is False and "leading dash" in msg_dash_pkg

    ok_dash_target, msg_dash_target = dr._apply_deterministic_issue_update(
        tmp_path,
        dr.DependencyUpdate("fastapi", "0.115.0", "--upgrade", "uv", "minor"),
        repo="pmgraham/datagrunt-studio",
        gh_env={},
    )
    assert ok_dash_target is False and "leading dash" in msg_dash_target

    worker_dir = tmp_path / "worker"
    worker_dir.mkdir(exist_ok=True)
    pyproject = worker_dir / "pyproject.toml"
    pyproject.write_text('[project]\nname = "w"\ndependencies = ["zope.interface>=6.0"]\n', encoding="utf-8")
    monkeypatch.setattr(dr.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(dr, "run_command", lambda *_a, **_kw: (0, "synced", ""))
    ok_dot, _ = dr._apply_deterministic_issue_update(
        tmp_path,
        dr.DependencyUpdate("zope-interface", "6.0", "7.0.1", "uv", "major"),
        repo="pmgraham/datagrunt-studio",
        gh_env={},
    )
    assert ok_dot is True
    assert '"zope.interface>=7.0.1"' in pyproject.read_text(encoding="utf-8")

    # 4) _evaluate_and_resolve_single_pr includes `state` in refreshed gh pr view --json under merge_lock
    pr_views: list[list[str]] = []
    pr_meta_203 = {
        "number": 203,
        "title": "build(deps): bump github.com/pkg/errors from v0.9.0 to v0.9.1",
        "body": "Patch update",
        "author": {"login": "dependabot[bot]"},
        "isDraft": False,
        "isCrossRepository": False,
        "headRepositoryOwner": {"login": "pmgraham"},
        "baseRefName": "main",
        "headRefName": "dependabot/go_modules/pkg/errors-0.9.1",
        "headRefOid": head_oid,
        "mergeStateStatus": "CLEAN",
        "mergeable": "MERGEABLE",
        "files": [{"path": "go.mod"}],
        "labels": [],
        "state": "OPEN",
    }

    def fake_pr_203(cmd, cwd=None, *, timeout=30.0, env=None):
        argv = list(cmd)
        if argv[0] == "git":
            if argv[1:3] == ["rev-parse", "FETCH_HEAD"]:
                return 0, head_oid, ""
            return 0, "", ""
        sub = argv[1:3]
        if sub == ["pr", "view"]:
            pr_views.append(argv)
            return 0, json.dumps(pr_meta_203), ""
        if sub == ["pr", "checks"]:
            return 0, json.dumps([{"name": "ci", "state": "SUCCESS", "bucket": "pass"}]), ""
        if sub == ["pr", "review"]:
            return 0, "approved", ""
        if sub == ["pr", "merge"]:
            return 0, "merged", ""
        raise AssertionError(f"Unexpected command: {argv}")

    monkeypatch.setattr(dr, "_create_isolated_worktree", lambda *_a, **_kw: None)
    monkeypatch.setattr(dr, "_remove_worktree", lambda *_a, **_kw: None)
    monkeypatch.setattr(dr, "capture_snapshot", lambda _wt, label, run_smoke=True: _make_snapshot(label=label))
    monkeypatch.setattr(dr, "run_command", fake_pr_203)
    res_203 = dr._evaluate_and_resolve_single_pr(
        "pmgraham/datagrunt-studio",
        203,
        tmp_path,
        dry_run=False,
        use_ai=False,
        merge_lock=threading.Lock(),
        gh_env={},
    )
    assert res_203.action == "merged"
    assert len(pr_views) >= 2
    refresh_json_fields = pr_views[1][pr_views[1].index("--json") + 1].split(",")
    assert "state" in refresh_json_fields


def test_cmd_sweep_preserves_gh_env_after_scrub_sensitive_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_sweep_secret")
    monkeypatch.setenv("GH_TOKEN", "gho_sweep_secret")
    monkeypatch.setenv("SITE_TOKEN", "ghs_sweep_secret")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "AUTHORIZATION: basic secret")

    pr_meta = {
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
        "files": [{"path": "go.mod"}],
        "labels": [],
        "state": "OPEN",
    }
    issue_meta = {
        "number": 20,
        "title": "Bump github.com/pkg/errors from v0.9.0 to v0.9.1",
        "body": "Tracking issue",
        "author": {"login": "dependabot[bot]"},
        "authorAssociation": "NONE",
        "labels": [],
        "state": "OPEN",
    }
    candidate_prs = [
        {
            "number": 10,
            "title": "build(deps): bump github.com/pkg/errors from v0.9.0 to v0.9.1",
            "body": "Resolves #20",
            "author": {"login": "dependabot[bot]"},
            "state": "MERGED",
            "url": "https://github.com/pmgraham/datagrunt-studio/pull/10",
            "headRefName": "dependabot/go_modules/pkg/errors-0.9.1",
            "isCrossRepository": False,
            "headRepositoryOwner": {"login": "pmgraham"},
        }
    ]

    recorded_gh_envs: list[tuple[list[str], dict[str, str] | None]] = []

    def fake_detect_breaking(update, body, diff_text, repo_dir, *, use_ai=False):
        # Simulate AI review scrubbing os.environ during PR resolution phase
        dr.scrub_sensitive_env()
        return dr.BreakingChangeReport(False, "high", (), (), False, None)

    def fake_run_command(cmd, cwd=None, *, timeout=30.0, env=None):
        argv = list(cmd)
        if argv[0] == "git":
            if argv[1:3] == ["rev-parse", "FETCH_HEAD"]:
                return 0, "deadbeef" * 5, ""
            return 0, "", ""
        if argv[0] == "gh":
            recorded_gh_envs.append((argv, dict(env) if env is not None else None))
            if argv[:3] == ["gh", "pr", "list"]:
                if "--state" in argv and argv[argv.index("--state") + 1] == "all":
                    return 0, json.dumps(candidate_prs), ""
                return 0, json.dumps([pr_meta]), ""
            if argv[:2] == ["gh", "api"] and "/issues?" in argv[-1]:
                return 0, json.dumps([[issue_meta]]), ""
            if argv[:2] == ["gh", "api"] and "/issues/20" in argv[-1]:
                return 0, json.dumps(issue_meta), ""
            if argv[:3] == ["gh", "pr", "view"]:
                return 0, json.dumps(pr_meta), ""
            if argv[:3] == ["gh", "pr", "checks"]:
                return 0, json.dumps([{"name": "ci", "state": "SUCCESS", "bucket": "pass"}]), ""
            if argv[:3] == ["gh", "pr", "review"]:
                return 0, "approved", ""
            if argv[:3] == ["gh", "pr", "merge"]:
                return 0, "merged", ""
            if argv[:3] == ["gh", "issue", "close"]:
                return 0, "", ""
        raise AssertionError(f"Unexpected command: {argv}")

    monkeypatch.setattr(dr, "_create_isolated_worktree", lambda *_a, **_kw: None)
    monkeypatch.setattr(dr, "_remove_worktree", lambda *_a, **_kw: None)
    monkeypatch.setattr(dr, "capture_snapshot", lambda _wt, label, run_smoke=True: _make_snapshot(label=label))
    monkeypatch.setattr(dr, "detect_breaking_changes", fake_detect_breaking)
    monkeypatch.setattr(dr, "run_command", fake_run_command)

    rc = dr.main(["sweep", "--repo", "pmgraham/datagrunt-studio", "--repo-dir", str(tmp_path), "--max-workers", "1"])
    assert rc == 0
    out_payload = json.loads(capsys.readouterr().out)
    assert [(item["kind"], item["number"], item["action"]) for item in out_payload] == [
        ("pr", 10, "merged"),
        ("issue", 20, "linked"),
    ]

    # os.environ was scrubbed during PR resolution
    for key in ("GITHUB_TOKEN", "GH_TOKEN", "SITE_TOKEN", "GIT_CONFIG_COUNT", "GIT_CONFIG_VALUE_0"):
        assert os.environ.get(key) is None

    # Issue resolution phase still received the pre-scrub captured gh_env
    issue_cmds = [
        (argv, env)
        for argv, env in recorded_gh_envs
        if argv[:3] == ["gh", "issue", "close"]
        or (argv[:2] == ["gh", "api"] and "/issues/20" in argv[-1])
        or (argv[:3] == ["gh", "pr", "list"] and "--state" in argv and argv[argv.index("--state") + 1] == "all")
    ]
    assert len(issue_cmds) == 3
    for argv, env in issue_cmds:
        assert env is not None, f"Missing env for {argv}"
        assert env["GITHUB_TOKEN"] == "ghp_sweep_secret"
        assert env["GH_TOKEN"] == "gho_sweep_secret"
        assert env["SITE_TOKEN"] == "ghs_sweep_secret"
        assert env["GIT_CONFIG_COUNT"] == "1"
        assert env["GIT_CONFIG_VALUE_0"] == "AUTHORIZATION: basic secret"


def test_wait_for_pr_checks_with_dispatch_excludes_existing_run_ids_and_approve_preserves_retry_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = {"now": 0.0}

    def fake_sleep(sec: float) -> None:
        clock["now"] += sec

    monkeypatch.setattr(dr.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(dr.time, "sleep", fake_sleep)

    # 1) Pre-existing workflow_dispatch databaseId is excluded even when headSha matches
    head_oid = "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"
    run_list_polls = 0

    def fake_exclude_cmd(cmd, cwd=None, *, timeout=30.0, env=None):
        nonlocal run_list_polls
        argv = list(cmd)
        sub = argv[1:3]
        if sub == ["pr", "checks"]:
            return 0, json.dumps([{"name": "ci", "state": "FAILURE", "bucket": "fail"}]), ""
        if sub == ["workflow", "run"]:
            return 0, "", ""
        if sub == ["run", "list"]:
            run_list_polls += 1
            if "--json" in argv and argv[argv.index("--json") + 1] == "databaseId":
                return 0, json.dumps([{"databaseId": 500}, {"databaseId": 499}]), ""
            if run_list_polls == 2:
                return (
                    0,
                    json.dumps(
                        [
                            {
                                "databaseId": 500,
                                "headSha": head_oid,
                                "status": "completed",
                                "conclusion": "failure",
                                "createdAt": "2026-12-13T10:00:00Z",
                            }
                        ]
                    ),
                    "",
                )
            return (
                0,
                json.dumps(
                    [
                        {
                            "databaseId": 501,
                            "headSha": head_oid,
                            "status": "completed",
                            "conclusion": "success",
                            "createdAt": "2026-12-13T10:01:00Z",
                        },
                        {
                            "databaseId": 500,
                            "headSha": head_oid,
                            "status": "completed",
                            "conclusion": "failure",
                            "createdAt": "2026-12-13T10:00:00Z",
                        },
                    ]
                ),
                "",
            )
        raise AssertionError(f"Unexpected command: {argv}")

    monkeypatch.setattr(dr, "run_command", fake_exclude_cmd)
    ok_excl, detail_excl = dr._wait_for_pr_checks_with_dispatch(
        "pmgraham/datagrunt-studio",
        301,
        gh_env={},
        expect_checks=False,
        head_branch="dependabot/pip/worker/fastapi-0.116.0",
        head_oid=head_oid,
    )
    assert ok_excl is True
    assert "501" in detail_excl
    assert run_list_polls == 3

    # 2) _approve_and_merge_pr preserves require_checks=True across retries after BEHIND update-branch
    clock["now"] = 0.0
    real_wait = dr._wait_for_pr_checks_with_dispatch
    observed_wait_flags: list[tuple[bool, bool]] = []

    def spy_wait(repo, pr_number, *, gh_env, expect_checks=False, allow_fail_dispatch=True, **kwargs):
        observed_wait_flags.append((expect_checks, allow_fail_dispatch))
        return real_wait(
            repo,
            pr_number,
            gh_env=gh_env,
            expect_checks=expect_checks,
            allow_fail_dispatch=allow_fail_dispatch,
            **kwargs,
        )

    monkeypatch.setattr(dr, "_wait_for_pr_checks_with_dispatch", spy_wait)

    merge_attempts_1 = 0
    attempt2_checks = 0

    def fake_preserve_require(cmd, cwd=None, *, timeout=30.0, env=None):
        nonlocal merge_attempts_1, attempt2_checks
        argv = list(cmd)
        sub = argv[1:3]
        if sub == ["pr", "update-branch"]:
            return 0, "updated", ""
        if sub == ["pr", "view"]:
            if "--json" in argv and argv[argv.index("--json") + 1] == "headRefOid":
                return 0, json.dumps({"headRefOid": head_oid}), ""
            return (
                0,
                json.dumps(
                    {
                        "state": "OPEN",
                        "mergeStateStatus": "CLEAN",
                        "mergeable": "MERGEABLE",
                        "headRefName": "dependabot/go_modules/foo-1.0.1",
                        "headRefOid": head_oid,
                    }
                ),
                "",
            )
        if sub == ["pr", "checks"]:
            if merge_attempts_1 == 0:
                return 0, json.dumps([{"name": "ci", "state": "SUCCESS", "bucket": "pass"}]), ""
            attempt2_checks += 1
            if attempt2_checks == 1:
                return 0, "[]", ""
            return 0, json.dumps([{"name": "ci", "state": "SUCCESS", "bucket": "pass"}]), ""
        if sub == ["pr", "review"]:
            return 0, "approved", ""
        if sub == ["pr", "merge"]:
            merge_attempts_1 += 1
            if merge_attempts_1 == 1:
                return 1, "", "Base branch was modified. Try again."
            return 0, "merged", ""
        raise AssertionError(f"Unexpected command: {argv}")

    monkeypatch.setattr(dr, "run_command", fake_preserve_require)
    res_preserve = dr._approve_and_merge_pr(
        "pmgraham/datagrunt-studio",
        302,
        {
            "state": "OPEN",
            "mergeStateStatus": "BEHIND",
            "headRefName": "dependabot/go_modules/foo-1.0.1",
            "headRefOid": "1111111111111111111111111111111111111111",
        },
        "audit",
        gh_env={},
        expect_checks=False,
    )
    assert res_preserve == (True, True, None, None)
    assert observed_wait_flags == [(True, True), (True, True)]
    assert attempt2_checks == 2

    # 3) _approve_and_merge_pr dispatches fail-recovery ci.yml at most once across retry attempts
    clock["now"] = 0.0
    observed_wait_flags.clear()
    dispatch_count = 0

    def fake_single_fail_dispatch(cmd, cwd=None, *, timeout=30.0, env=None):
        nonlocal dispatch_count
        argv = list(cmd)
        sub = argv[1:3]
        if sub == ["pr", "view"]:
            return (
                0,
                json.dumps(
                    {
                        "state": "OPEN",
                        "mergeStateStatus": "CLEAN",
                        "mergeable": "MERGEABLE",
                        "headRefName": "dependabot/go_modules/foo-1.0.1",
                        "headRefOid": head_oid,
                    }
                ),
                "",
            )
        if sub == ["pr", "checks"]:
            return 0, json.dumps([{"name": "ci", "state": "FAILURE", "bucket": "fail"}]), ""
        if sub == ["run", "list"]:
            if "--json" in argv and argv[argv.index("--json") + 1] == "databaseId":
                return 0, "[]", ""
            return (
                0,
                json.dumps(
                    [
                        {
                            "databaseId": 601,
                            "headSha": head_oid,
                            "status": "completed",
                            "conclusion": "success",
                            "createdAt": "2026-12-13T10:02:00Z",
                        }
                    ]
                ),
                "",
            )
        if sub == ["workflow", "run"]:
            dispatch_count += 1
            return 0, "", ""
        if sub == ["pr", "review"]:
            return 0, "approved", ""
        if sub == ["pr", "merge"]:
            return 1, "", "Base branch was modified. Try again."
        raise AssertionError(f"Unexpected command: {argv}")

    monkeypatch.setattr(dr, "run_command", fake_single_fail_dispatch)
    res_single_dispatch = dr._approve_and_merge_pr(
        "pmgraham/datagrunt-studio",
        303,
        {
            "state": "OPEN",
            "mergeStateStatus": "CLEAN",
            "headRefName": "dependabot/go_modules/foo-1.0.1",
            "headRefOid": head_oid,
        },
        "audit",
        gh_env={},
        expect_checks=False,
        max_attempts=3,
    )
    assert res_single_dispatch == (True, False, None, "Failing CI checks: ci")
    assert dispatch_count == 1
    assert observed_wait_flags == [(False, True), (False, False)]


def test_dirty_pr_comment_api_failure_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = {"now": 0.0}
    sleeps: list[float] = []

    def fake_sleep(sec: float) -> None:
        sleeps.append(sec)
        clock["now"] += sec

    monkeypatch.setattr(dr.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(dr.time, "sleep", fake_sleep)

    head_oid = "ffffffffffffffffffffffffffffffffffffffff"
    marker = f"<!-- dependabot-auto-resolve-rebase:{head_oid} -->"
    pr_meta = {
        "author": {"login": "dependabot[bot]"},
        "isDraft": False,
        "isCrossRepository": False,
        "headRepositoryOwner": {"login": "pmgraham"},
        "state": "OPEN",
        "mergeStateStatus": "DIRTY",
        "headRefName": "dependabot/go_modules/foo-1.0.0",
        "headRefOid": head_oid,
    }

    # 1) Transient gh api failure retries after 2.0s and detects existing marker without duplicate rebase comment
    api_attempts = 0
    comment_calls: list[list[str]] = []

    def fake_transient_api_error(cmd, cwd=None, *, timeout=30.0, env=None):
        nonlocal api_attempts
        argv = list(cmd)
        if argv[:2] == ["gh", "api"] and "/comments" in argv[-1]:
            api_attempts += 1
            if api_attempts == 1:
                return 1, "", "HTTP 502 Bad Gateway"
            return 0, json.dumps([[{"body": f"@dependabot rebase\n\n{marker}"}]]), ""
        if argv[:3] == ["gh", "pr", "view"]:
            return 0, json.dumps(pr_meta), ""
        if argv[:3] == ["gh", "pr", "comment"]:
            comment_calls.append(argv)
            return 0, "", ""
        raise AssertionError(f"Unexpected command: {argv}")

    monkeypatch.setattr(dr, "run_command", fake_transient_api_error)
    res_retry = dr._approve_and_merge_pr("pmgraham/datagrunt-studio", 401, pr_meta, "audit", gh_env={}, max_attempts=3)
    assert res_retry == (False, False, None, "Merge conflict (DIRTY) persists after @dependabot rebase")
    assert api_attempts == 2
    assert sleeps == [2.0]
    assert comment_calls == []

    # 2) Persistent gh api failure fails closed and never posts @dependabot rebase
    clock["now"] = 0.0
    sleeps.clear()
    comment_calls.clear()

    def fake_persistent_api_error(cmd, cwd=None, *, timeout=30.0, env=None):
        argv = list(cmd)
        if argv[:2] == ["gh", "api"] and "/comments" in argv[-1]:
            return 1, "", "HTTP 500 Internal Server Error"
        if argv[:3] == ["gh", "pr", "view"]:
            return 0, json.dumps(pr_meta), ""
        if argv[:3] == ["gh", "pr", "comment"]:
            comment_calls.append(argv)
            return 0, "", ""
        raise AssertionError(f"Unexpected command: {argv}")

    monkeypatch.setattr(dr, "run_command", fake_persistent_api_error)
    approved, merged, note, err = dr._approve_and_merge_pr(
        "pmgraham/datagrunt-studio",
        402,
        pr_meta,
        "audit",
        gh_env={},
        max_attempts=2,
    )
    assert approved is False
    assert merged is False
    assert note is None
    assert err is not None and err.startswith("Failed to inspect PR comments before rebase:")
    assert "HTTP 500 Internal Server Error" in err
    assert sleeps == [2.0]
    assert comment_calls == []


def test_codeql_only_checks_trigger_ci_dispatch_and_pass_once_ci_appears(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = {"now": 0.0}
    sleeps: list[float] = []

    def fake_sleep(sec: float) -> None:
        sleeps.append(sec)
        clock["now"] += sec

    monkeypatch.setattr(dr.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(dr.time, "sleep", fake_sleep)

    codeql_only = [
        {"name": "Analyze (go)", "state": "COMPLETED", "bucket": "pass", "workflow": "CodeQL"},
        {"name": "Analyze (python)", "state": "IN_PROGRESS", "bucket": "pending", "workflow": ""},
    ]
    with_ci_checks = [
        {"name": "Analyze (go)", "state": "COMPLETED", "bucket": "pass", "workflow": "CodeQL"},
        {"name": "Analyze (python)", "state": "COMPLETED", "bucket": "pass", "workflow": ""},
        {"name": "Python worker (pytest + ruff)", "state": "COMPLETED", "bucket": "pass", "workflow": "CI"},
        {"name": "Go web app (vet + test -race + smoke)", "state": "COMPLETED", "bucket": "pass", "workflow": "CI"},
    ]

    calls: list[list[str]] = []
    responses = iter(
        [
            (0, json.dumps(codeql_only), ""),  # initial check -> no_ci_checks
            (0, json.dumps(codeql_only), ""),  # re-check after 10s -> still no_ci_checks
            (0, "", ""),  # gh workflow run ci.yml
            (0, json.dumps(codeql_only), ""),  # grace wait -> no_ci_checks
            (0, json.dumps(with_ci_checks), ""),  # CI checks appear and pass
        ]
    )

    def fake_cmd(cmd, cwd=None, *, timeout=30.0, env=None):
        argv = list(cmd)
        calls.append(argv)
        return next(responses)

    monkeypatch.setattr(dr, "run_command", fake_cmd)
    ok, detail = dr._wait_for_pr_checks_with_dispatch(
        "pmgraham/datagrunt-studio",
        501,
        gh_env={},
        expect_checks=True,
        head_branch="fix/dependabot-issue-501",
    )
    assert ok is True
    assert "passing" in detail
    assert any(c[:3] == ["gh", "workflow", "run"] and "ci.yml" in c for c in calls)
    checks_calls = [c for c in calls if c[:3] == ["gh", "pr", "checks"]]
    assert checks_calls
    assert all("workflow" in c[c.index("--json") + 1].split(",") for c in checks_calls)


def test_required_status_check_expected_triggers_force_ci_dispatch_on_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = {"now": 0.0}
    sleeps: list[float] = []

    def fake_sleep(sec: float) -> None:
        sleeps.append(sec)
        clock["now"] += sec

    monkeypatch.setattr(dr.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(dr.time, "sleep", fake_sleep)
    monkeypatch.setattr(dr.random, "uniform", lambda _a, _b: 1.0)

    head_oid = "1234567890abcdef1234567890abcdef12345678"
    calls: list[list[str]] = []
    merge_calls = 0
    run_list_calls = 0

    def fake_cmd(cmd, cwd=None, *, timeout=30.0, env=None):
        nonlocal merge_calls, run_list_calls
        argv = list(cmd)
        calls.append(argv)
        sub = argv[1:3]
        if sub == ["pr", "view"]:
            return (
                0,
                json.dumps(
                    {
                        "state": "OPEN",
                        "mergeStateStatus": "CLEAN",
                        "mergeable": "MERGEABLE",
                        "headRefName": "dependabot/go_modules/foo-1.2.3",
                        "headRefOid": head_oid,
                    }
                ),
                "",
            )
        if sub == ["pr", "checks"]:
            # Only CodeQL check exists initially when expect_checks=False
            return (
                0,
                json.dumps([{"name": "Analyze (go)", "state": "COMPLETED", "bucket": "pass", "workflow": "CodeQL"}]),
                "",
            )
        if sub == ["pr", "review"]:
            return 0, "approved", ""
        if sub == ["pr", "merge"]:
            merge_calls += 1
            if merge_calls == 1:
                return 1, "", 'Required status check "Python worker (pytest + ruff)" is expected.'
            return 0, "merged", ""
        if sub == ["run", "list"]:
            run_list_calls += 1
            if "--json" in argv and argv[argv.index("--json") + 1] == "databaseId":
                return 0, json.dumps([{"databaseId": 800}]), ""
            return (
                0,
                json.dumps(
                    [
                        {
                            "databaseId": 801,
                            "headSha": head_oid,
                            "status": "completed",
                            "conclusion": "success",
                            "createdAt": "2026-12-14T10:00:00Z",
                        },
                        {
                            "databaseId": 800,
                            "headSha": head_oid,
                            "status": "completed",
                            "conclusion": "success",
                            "createdAt": "2026-12-14T09:00:00Z",
                        },
                    ]
                ),
                "",
            )
        if sub == ["workflow", "run"]:
            return 0, "", ""
        raise AssertionError(f"Unexpected command: {argv}")

    monkeypatch.setattr(dr, "run_command", fake_cmd)
    res = dr._approve_and_merge_pr(
        "pmgraham/datagrunt-studio",
        502,
        {
            "state": "OPEN",
            "mergeStateStatus": "CLEAN",
            "headRefName": "dependabot/go_modules/foo-1.2.3",
            "headRefOid": head_oid,
        },
        "audit",
        gh_env={},
        expect_checks=False,
    )
    assert res == (True, True, None, None)
    assert merge_calls == 2
    assert run_list_calls == 2
    dispatch_calls = [c for c in calls if c[:3] == ["gh", "workflow", "run"]]
    assert dispatch_calls == [
        [
            "gh",
            "workflow",
            "run",
            "ci.yml",
            "--repo",
            "pmgraham/datagrunt-studio",
            "--ref",
            "dependabot/go_modules/foo-1.2.3",
        ]
    ]
    assert sleeps[0] == 1.0


def test_approve_and_merge_pr_unknown_polls_inner_loop_without_exhausting_max_attempts_1(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = {"now": 0.0}
    sleeps: list[float] = []

    def fake_sleep(sec: float) -> None:
        sleeps.append(sec)
        clock["now"] += sec

    monkeypatch.setattr(dr.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(dr.time, "sleep", fake_sleep)

    view_calls = 0

    def fake_cmd(cmd, cwd=None, *, timeout=30.0, env=None):
        nonlocal view_calls
        argv = list(cmd)
        sub = argv[1:3]
        if sub == ["pr", "view"]:
            view_calls += 1
            merge_state = "UNKNOWN" if view_calls < 3 else "CLEAN"
            return (
                0,
                json.dumps(
                    {
                        "state": "OPEN",
                        "mergeStateStatus": merge_state,
                        "mergeable": "MERGEABLE" if merge_state == "CLEAN" else "UNKNOWN",
                        "headRefName": "dependabot/go_modules/foo-1.0.1",
                        "headRefOid": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                    }
                ),
                "",
            )
        if sub == ["pr", "checks"]:
            return 0, json.dumps([{"name": "ci", "state": "SUCCESS", "bucket": "pass"}]), ""
        if sub == ["pr", "review"]:
            return 0, "approved", ""
        if sub == ["pr", "merge"]:
            return 0, "merged", ""
        raise AssertionError(f"Unexpected command: {argv}")

    monkeypatch.setattr(dr, "run_command", fake_cmd)
    res = dr._approve_and_merge_pr(
        "pmgraham/datagrunt-studio",
        503,
        {
            "state": "OPEN",
            "mergeStateStatus": "UNKNOWN",
            "headRefName": "dependabot/go_modules/foo-1.0.1",
            "headRefOid": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        },
        "audit",
        gh_env={},
        max_attempts=1,
    )
    assert res == (True, True, None, None)
    assert view_calls == 3
    assert sleeps == [2.0, 2.0, 2.0]


def test_resolve_issue_merges_orphaned_fix_branch_pr_and_skips_duplicate_link_comments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = "pmgraham/datagrunt-studio"

    # 1) Orphaned open fix/dependabot-issue-601 PR is verified, merged with expect_checks=True, and closes issue
    issue_601 = {
        "number": 601,
        "title": "Bump fastapi from 0.115.0 to 0.116.0 in /worker",
        "body": "Update fastapi",
        "author": {"login": "dependabot[bot]"},
        "authorAssociation": "NONE",
        "labels": [{"name": "needs-human-review"}],
        "state": "OPEN",
    }
    pr_601_meta = {
        "number": 701,
        "title": "fix(deps): resolve #601 (fastapi 0.116.0)",
        "body": "Closes #601",
        "author": {"login": "github-actions[bot]"},
        "isDraft": False,
        "isCrossRepository": False,
        "headRepositoryOwner": {"login": "pmgraham"},
        "baseRefName": "main",
        "headRefName": "fix/dependabot-issue-601",
        "headRefOid": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
        "mergeStateStatus": "CLEAN",
        "mergeable": "MERGEABLE",
        "files": [{"path": "worker/pyproject.toml"}],
        "labels": [],
        "state": "OPEN",
        "url": "https://github.com/pmgraham/datagrunt-studio/pull/701",
    }
    candidate_prs_601 = [
        {
            "number": 701,
            "title": pr_601_meta["title"],
            "body": pr_601_meta["body"],
            "author": {"login": "github-actions[bot]"},
            "state": "OPEN",
            "url": pr_601_meta["url"],
            "headRefName": "fix/dependabot-issue-601",
            "isCrossRepository": False,
            "headRepositoryOwner": {"login": "pmgraham"},
        }
    ]

    gh_calls_601: list[list[str]] = []
    observed_expect_checks: list[bool] = []
    real_approve = dr._approve_and_merge_pr

    def spy_approve(repo_arg, pr_num_arg, pr_meta_arg, audit_body, *, gh_env, expect_checks=False, **kwargs):
        observed_expect_checks.append(expect_checks)
        return real_approve(
            repo_arg,
            pr_num_arg,
            pr_meta_arg,
            audit_body,
            gh_env=gh_env,
            expect_checks=expect_checks,
            **kwargs,
        )

    def fake_cmd_601(cmd, cwd=None, *, timeout=30.0, env=None):
        argv = list(cmd)
        if argv[0] == "git":
            if argv[1:3] == ["rev-parse", "FETCH_HEAD"]:
                return 0, "deadbeef" * 5, ""
            return 0, "", ""
        gh_calls_601.append(argv)
        sub = argv[1:3]
        if argv[:2] == ["gh", "api"] and "/issues/601" in argv[-1]:
            return 0, json.dumps(issue_601), ""
        if sub == ["pr", "view"]:
            return 0, json.dumps(pr_601_meta), ""
        if sub == ["pr", "checks"]:
            return (
                0,
                json.dumps(
                    [
                        {
                            "name": "Python worker (pytest + ruff)",
                            "state": "COMPLETED",
                            "bucket": "pass",
                            "workflow": "CI",
                        }
                    ]
                ),
                "",
            )
        if sub == ["pr", "review"]:
            return 0, "approved", ""
        if sub == ["pr", "merge"]:
            return 0, "merged", ""
        if sub in (["issue", "close"], ["issue", "edit"]):
            return 0, "", ""
        raise AssertionError(f"Unexpected command: {argv}")

    monkeypatch.setattr(dr, "_create_isolated_worktree", lambda *_a, **_kw: None)
    monkeypatch.setattr(dr, "_remove_worktree", lambda *_a, **_kw: None)
    monkeypatch.setattr(dr, "capture_snapshot", lambda _wt, label, run_smoke=True: _make_snapshot(label=label))
    monkeypatch.setattr(dr, "_approve_and_merge_pr", spy_approve)
    monkeypatch.setattr(dr, "run_command", fake_cmd_601)

    res_601 = dr._evaluate_and_resolve_single_issue(
        repo,
        601,
        tmp_path,
        candidate_prs_601,
        dry_run=False,
        use_ai=False,
        merge_lock=threading.Lock(),
        gh_env={},
    )
    assert res_601.action == "merged"
    assert res_601.merged is True
    assert res_601.closed is True
    assert res_601.details["linked_pr"] == 701
    assert observed_expect_checks == [True]
    assert any(c[:4] == ["gh", "pr", "merge", "701"] for c in gh_calls_601)
    assert any(
        c[:4] == ["gh", "issue", "close", "601"] and "Resolved and merged via PR #701." in c for c in gh_calls_601
    )
    assert [
        "gh",
        "issue",
        "edit",
        "601",
        "--repo",
        repo,
        "--remove-label",
        "needs-human-review",
    ] in gh_calls_601

    # 2) Open dependabot[bot] PR skips duplicate "Tracked by open Dependabot PR #..." comment when present
    issue_602 = {
        "number": 602,
        "title": "Bump github.com/pkg/errors from v0.9.0 to v0.9.1",
        "body": "Tracking issue",
        "author": {"login": "dependabot[bot]"},
        "authorAssociation": "NONE",
        "labels": [],
        "state": "OPEN",
    }
    candidate_prs_602 = [
        {
            "number": 702,
            "title": "build(deps): bump github.com/pkg/errors from v0.9.0 to v0.9.1",
            "body": "Resolves #602",
            "author": {"login": "dependabot[bot]"},
            "state": "OPEN",
            "url": "https://github.com/pmgraham/datagrunt-studio/pull/702",
            "headRefName": "dependabot/go_modules/pkg/errors-0.9.1",
            "isCrossRepository": False,
            "headRepositoryOwner": {"login": "pmgraham"},
        }
    ]
    existing_issue_comments: list[list[dict[str, str]]] = [
        [{"body": "Tracked by open Dependabot PR #702 (https://github.com/pmgraham/datagrunt-studio/pull/702)."}]
    ]
    gh_calls_602: list[list[str]] = []

    def fake_cmd_602(cmd, cwd=None, *, timeout=30.0, env=None):
        argv = list(cmd)
        gh_calls_602.append(argv)
        if argv[:2] == ["gh", "api"] and "/comments" in argv[-1]:
            return 0, json.dumps(existing_issue_comments), ""
        if argv[:2] == ["gh", "api"] and "/issues/602" in argv[-1]:
            return 0, json.dumps(issue_602), ""
        if argv[:3] == ["gh", "issue", "comment"]:
            return 0, "", ""
        raise AssertionError(f"Unexpected command: {argv}")

    monkeypatch.setattr(dr, "run_command", fake_cmd_602)
    res_602_dup = dr._evaluate_and_resolve_single_issue(
        repo,
        602,
        tmp_path,
        candidate_prs_602,
        dry_run=False,
        use_ai=False,
        merge_lock=threading.Lock(),
        gh_env={},
    )
    assert res_602_dup.action == "linked"
    assert res_602_dup.closed is False
    assert not any(c[:3] == ["gh", "issue", "comment"] for c in gh_calls_602)

    # Without an existing matching comment (even if #7020 exists), posts comment once
    gh_calls_602.clear()
    existing_issue_comments[:] = [[{"body": "Tracked by open Dependabot PR #7020 (unrelated)."}]]
    res_602_new = dr._evaluate_and_resolve_single_issue(
        repo,
        602,
        tmp_path,
        candidate_prs_602,
        dry_run=False,
        use_ai=False,
        merge_lock=threading.Lock(),
        gh_env={},
    )
    assert res_602_new.action == "linked"
    assert [c for c in gh_calls_602 if c[:4] == ["gh", "issue", "comment", "602"]] == [
        [
            "gh",
            "issue",
            "comment",
            "602",
            "--repo",
            repo,
            "--body",
            "Tracked by open Dependabot PR #702 (https://github.com/pmgraham/datagrunt-studio/pull/702).",
        ]
    ]


def test_behind_update_branch_conflict_and_transient_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = {"now": 0.0}
    sleeps: list[float] = []

    def fake_sleep(sec: float) -> None:
        sleeps.append(sec)
        clock["now"] += sec

    monkeypatch.setattr(dr.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(dr.time, "sleep", fake_sleep)
    monkeypatch.setattr(dr.random, "uniform", lambda _a, _b: 1.0)

    repo = "pmgraham/datagrunt-studio"
    head_oid = "cccccccccccccccccccccccccccccccccccccccc"
    behind_pr_meta = {
        "author": {"login": "dependabot[bot]"},
        "isDraft": False,
        "isCrossRepository": False,
        "headRepositoryOwner": {"login": "pmgraham"},
        "state": "OPEN",
        "mergeStateStatus": "BEHIND",
        "headRefName": "dependabot/go_modules/foo-1.0.1",
        "headRefOid": head_oid,
    }

    # 1) BEHIND gh pr update-branch merge conflict triggers @dependabot rebase (REBASED)
    conflict_calls: list[list[str]] = []

    def fake_behind_conflict(cmd, cwd=None, *, timeout=30.0, env=None):
        argv = list(cmd)
        conflict_calls.append(argv)
        sub = argv[1:3]
        if sub == ["pr", "update-branch"]:
            return 1, "", "pull request branch cannot be cleanly updated due to merge conflict"
        if argv[:2] == ["gh", "api"] and "/comments" in argv[-1]:
            return 0, json.dumps([[]]), ""
        if sub == ["pr", "comment"]:
            return 0, "", ""
        raise AssertionError(f"Unexpected command: {argv}")

    monkeypatch.setattr(dr, "run_command", fake_behind_conflict)
    res_conflict = dr._approve_and_merge_pr(repo, 801, behind_pr_meta, "audit", gh_env={})
    assert res_conflict == (False, False, "Requested @dependabot rebase for merge conflict", "REBASED")
    comment_calls = [c for c in conflict_calls if c[:4] == ["gh", "pr", "comment", "801"]]
    assert len(comment_calls) == 1
    assert f"@dependabot rebase\n\n<!-- dependabot-auto-resolve-rebase:{head_oid} -->" == comment_calls[0][-1]

    # 2) BEHIND gh pr update-branch transient error retries and merges
    clock["now"] = 0.0
    sleeps.clear()
    update_attempts = 0
    new_oid = "dddddddddddddddddddddddddddddddddddddddd"

    def fake_behind_transient(cmd, cwd=None, *, timeout=30.0, env=None):
        nonlocal update_attempts
        argv = list(cmd)
        sub = argv[1:3]
        if sub == ["pr", "update-branch"]:
            update_attempts += 1
            if update_attempts == 1:
                return 1, "", "HTTP 502 Bad Gateway: please try again"
            return 0, "updated", ""
        if sub == ["pr", "view"]:
            if "--json" in argv and argv[argv.index("--json") + 1] == "headRefOid":
                return 0, json.dumps({"headRefOid": new_oid}), ""
            return (
                0,
                json.dumps(
                    {
                        "state": "OPEN",
                        "mergeStateStatus": "BEHIND",
                        "mergeable": "MERGEABLE",
                        "headRefName": "dependabot/go_modules/foo-1.0.1",
                        "headRefOid": head_oid,
                    }
                ),
                "",
            )
        if sub == ["pr", "checks"]:
            return (
                0,
                json.dumps([{"name": "Go web app (vet + test -race + smoke)", "bucket": "pass", "workflow": "CI"}]),
                "",
            )
        if sub == ["pr", "review"]:
            return 0, "approved", ""
        if sub == ["pr", "merge"]:
            return 0, "merged", ""
        raise AssertionError(f"Unexpected command: {argv}")

    monkeypatch.setattr(dr, "run_command", fake_behind_transient)
    res_retry = dr._approve_and_merge_pr(repo, 802, behind_pr_meta, "audit", gh_env={})
    assert res_retry == (True, True, None, None)
    assert update_attempts == 2
    assert sleeps == [3.0]


def test_dirty_pr_rebase_grace_window(monkeypatch: pytest.MonkeyPatch) -> None:
    repo = "pmgraham/datagrunt-studio"
    head_oid = "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"
    marker = f"<!-- dependabot-auto-resolve-rebase:{head_oid} -->"
    pr_meta = {
        "author": {"login": "dependabot[bot]"},
        "isDraft": False,
        "isCrossRepository": False,
        "headRepositoryOwner": {"login": "pmgraham"},
        "state": "OPEN",
        "mergeStateStatus": "DIRTY",
        "headRefName": "dependabot/go_modules/foo-1.0.1",
        "headRefOid": head_oid,
    }

    now_utc = datetime.now(timezone.utc)
    recent_ts = (now_utc - timedelta(seconds=60)).strftime("%Y-%m-%dT%H:%M:%SZ")
    stale_ts = (now_utc - timedelta(seconds=240)).strftime("%Y-%m-%dT%H:%M:%SZ")
    comment_created_at = recent_ts
    posted_comments: list[list[str]] = []

    def fake_cmd(cmd, cwd=None, *, timeout=30.0, env=None):
        argv = list(cmd)
        if argv[:2] == ["gh", "api"] and "/comments" in argv[-1]:
            return (
                0,
                json.dumps([[{"body": f"@dependabot rebase\n\n{marker}", "created_at": comment_created_at}]]),
                "",
            )
        if argv[:3] == ["gh", "pr", "comment"]:
            posted_comments.append(argv)
            return 0, "", ""
        raise AssertionError(f"Unexpected command: {argv}")

    monkeypatch.setattr(dr, "run_command", fake_cmd)

    # Recent (< 180s) rebase marker comment returns REBASED instead of blocking
    res_recent = dr._approve_and_merge_pr(repo, 810, pr_meta, "audit", gh_env={})
    assert res_recent == (False, False, "Waiting for @dependabot rebase to complete", "REBASED")
    assert posted_comments == []

    # Stale (>= 180s) rebase marker comment blocks
    comment_created_at = stale_ts
    res_stale = dr._approve_and_merge_pr(repo, 810, pr_meta, "audit", gh_env={})
    assert res_stale == (False, False, None, "Merge conflict (DIRTY) persists after @dependabot rebase")
    assert posted_comments == []


def test_resolve_pr_close_linked_issues_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = "pmgraham/datagrunt-studio"
    pr_url = "https://github.com/pmgraham/datagrunt-studio/pull/901"
    pr_meta = {
        "number": 901,
        "title": "build(deps): bump fastapi from 0.115.0 to 0.116.0 in /worker",
        "body": "Bumps fastapi from 0.115.0 to 0.116.0.\n\nCloses #910",
        "author": {"login": "dependabot[bot]"},
        "isDraft": False,
        "isCrossRepository": False,
        "headRepositoryOwner": {"login": "pmgraham"},
        "baseRefName": "main",
        "headRefName": "dependabot/pip/worker/fastapi-0.116.0",
        "headRefOid": "1234123412341234123412341234123412341234",
        "mergeStateStatus": "CLEAN",
        "mergeable": "MERGEABLE",
        "files": [{"path": "worker/pyproject.toml"}],
        "labels": [],
        "state": "OPEN",
        "url": pr_url,
    }
    open_issues_payload = [
        [
            {
                "number": 910,
                "title": "Bump fastapi from 0.115.0 to 0.116.0",
                "body": "Security update for fastapi",
                "user": {"login": "app/dependabot"},
                "author_association": "NONE",
                "labels": [{"name": "needs-human-review"}],
                "state": "open",
            },
            {
                "number": 911,
                "title": "Bump unrelated-pkg from 1.0.0 to 1.1.0",
                "body": "Unrelated update",
                "user": {"login": "dependabot[bot]"},
                "author_association": "NONE",
                "labels": [],
                "state": "open",
            },
            {
                "number": 901,
                "title": pr_meta["title"],
                "body": pr_meta["body"],
                "user": {"login": "dependabot[bot]"},
                "pull_request": {"url": pr_url},
                "state": "open",
            },
        ]
    ]

    gh_calls: list[list[str]] = []

    def fake_cmd(cmd, cwd=None, *, timeout=30.0, env=None):
        argv = list(cmd)
        if argv[0] == "git":
            if argv[1:3] == ["rev-parse", "FETCH_HEAD"]:
                return 0, "12341234" * 5, ""
            return 0, "", ""
        gh_calls.append(argv)
        sub = argv[1:3]
        if sub == ["pr", "view"]:
            return 0, json.dumps(pr_meta), ""
        if sub == ["pr", "checks"]:
            return 0, json.dumps([{"name": "Python worker (pytest + ruff)", "bucket": "pass", "workflow": "CI"}]), ""
        if sub == ["pr", "review"]:
            return 0, "approved", ""
        if sub == ["pr", "merge"]:
            return 0, "merged", ""
        if argv[:2] == ["gh", "api"] and "/issues?state=open" in argv[-1]:
            return 0, json.dumps(open_issues_payload), ""
        if sub in (["issue", "close"], ["issue", "edit"]):
            return 0, "", ""
        raise AssertionError(f"Unexpected command: {argv}")

    monkeypatch.setattr(dr, "_create_isolated_worktree", lambda *_a, **_kw: None)
    monkeypatch.setattr(dr, "_remove_worktree", lambda *_a, **_kw: None)
    monkeypatch.setattr(dr, "capture_snapshot", lambda _wt, label, run_smoke=True: _make_snapshot(label=label))
    monkeypatch.setattr(dr, "run_command", fake_cmd)

    # 1) Default (close_linked_issues=False) does not query issues
    rc_default = dr.main(["resolve-pr", "--repo", repo, "--pr", "901", "--repo-dir", str(tmp_path)])
    assert rc_default == 0
    out_default = json.loads(capsys.readouterr().out)
    assert out_default[0]["action"] == "merged"
    assert "closed_issues" not in out_default[0]["details"]
    assert not any(c[:2] == ["gh", "api"] and "/issues?state=open" in c[-1] for c in gh_calls)

    # 2) With --close-linked-issues, closes matching open Dependabot issue #910 and removes needs-human-review
    gh_calls.clear()
    rc_close = dr.main(
        ["resolve-pr", "--repo", repo, "--pr", "901", "--repo-dir", str(tmp_path), "--close-linked-issues"]
    )
    assert rc_close == 0
    out_close = json.loads(capsys.readouterr().out)
    assert out_close[0]["action"] == "merged"
    assert out_close[0]["details"]["closed_issues"] == [910]
    assert [
        "gh",
        "issue",
        "close",
        "910",
        "--repo",
        repo,
        "--comment",
        f"Resolved by merged Dependabot PR #901 ({pr_url}).",
    ] in gh_calls
    assert [
        "gh",
        "issue",
        "edit",
        "910",
        "--repo",
        repo,
        "--remove-label",
        "needs-human-review",
    ] in gh_calls
    assert not any(c[:4] == ["gh", "issue", "close", "911"] for c in gh_calls)


def test_real_git_repo_base_branch_sync_merges_advanced_main_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    origin_dir = tmp_path / "origin.git"
    origin_dir.mkdir()
    assert dr.run_command(["git", "init", "--bare", "-b", "main"], cwd=origin_dir)[0] == 0

    work_clone = tmp_path / "seed"
    work_clone.mkdir()
    initial_sha = _init_real_git_repo(work_clone)
    assert dr.run_command(["git", "remote", "add", "origin", str(origin_dir)], cwd=work_clone)[0] == 0
    assert dr.run_command(["git", "push", "-u", "origin", "main"], cwd=work_clone)[0] == 0

    # Branch Dependabot PR from initial_sha
    assert dr.run_command(["git", "checkout", "-b", "dependabot/go_modules/pkg/errors-0.9.1"], cwd=work_clone)[0] == 0
    (work_clone / "go.mod").write_text("module example.com/app\n\ngo 1.22.0\n// bumped\n", encoding="utf-8")
    assert dr.run_command(["git", "add", "go.mod"], cwd=work_clone)[0] == 0
    assert dr.run_command(["git", "commit", "-m", "bump pkg/errors"], cwd=work_clone)[0] == 0
    rc_pr_sha, pr_head_sha, _ = dr.run_command(["git", "rev-parse", "HEAD"], cwd=work_clone)
    assert rc_pr_sha == 0 and pr_head_sha != initial_sha
    assert dr.run_command(["git", "push", "origin", "HEAD:refs/pull/43/head"], cwd=work_clone)[0] == 0

    # Advance main with an unrelated extra file/test commit after the PR branched
    assert dr.run_command(["git", "checkout", "main"], cwd=work_clone)[0] == 0
    (work_clone / "worker" / "tests").mkdir(parents=True, exist_ok=True)
    (work_clone / "worker" / "tests" / "test_new_feature.py").write_text(
        "def test_new_feature() -> None:\n    assert True\n", encoding="utf-8"
    )
    assert dr.run_command(["git", "add", "worker/tests/test_new_feature.py"], cwd=work_clone)[0] == 0
    assert dr.run_command(["git", "commit", "-m", "add new feature test on main"], cwd=work_clone)[0] == 0
    rc_base_sha, base_sha, _ = dr.run_command(["git", "rev-parse", "HEAD"], cwd=work_clone)
    assert rc_base_sha == 0 and base_sha not in {initial_sha, pr_head_sha}
    assert dr.run_command(["git", "push", "origin", "main"], cwd=work_clone)[0] == 0

    local_repo = tmp_path / "local"
    assert dr.run_command(["git", "clone", str(origin_dir), str(local_repo)], cwd=tmp_path)[0] == 0

    pr_meta = {
        "number": 43,
        "title": "build(deps): bump github.com/pkg/errors from v0.9.0 to v0.9.1",
        "body": "Patch update",
        "author": {"login": "dependabot[bot]"},
        "isDraft": False,
        "isCrossRepository": False,
        "headRepositoryOwner": {"login": "pmgraham"},
        "baseRefName": "main",
        "headRefName": "dependabot/go_modules/pkg/errors-0.9.1",
        "headRefOid": pr_head_sha,
        "mergeStateStatus": "BEHIND",
        "mergeable": "MERGEABLE",
        "files": [{"path": "go.mod"}],
        "labels": [],
        "state": "OPEN",
    }

    real_run_command = dr.run_command
    real_detect_breaking = dr.detect_breaking_changes
    observed_commits: dict[str, str] = {}
    observed_has_new_test: dict[str, bool] = {}
    observed_diffs: list[str] = []

    def fake_run_command(cmd, cwd=None, *, timeout=30.0, env=None):
        argv = list(cmd)
        if argv[0] == "git":
            return real_run_command(argv, cwd=cwd, timeout=timeout, env=env)
        if argv[:3] == ["gh", "pr", "view"]:
            return 0, json.dumps(pr_meta), ""
        raise AssertionError(f"Unexpected command: {argv}")

    def fake_capture_snapshot(wt_path: Path, label: str, *, run_smoke: bool = True):
        rc, head_sha, err = real_run_command(["git", "rev-parse", "HEAD"], cwd=wt_path)
        assert rc == 0, err
        observed_commits[label] = head_sha
        observed_has_new_test[label] = (wt_path / "worker" / "tests" / "test_new_feature.py").is_file()
        return _make_snapshot(label=label, commit_sha=head_sha)

    def spy_detect_breaking(update, body, diff_text, repo_dir, *, use_ai=False):
        observed_diffs.append(diff_text)
        return real_detect_breaking(update, body, diff_text, repo_dir, use_ai=use_ai)

    monkeypatch.setattr(dr, "run_command", fake_run_command)
    monkeypatch.setattr(dr, "capture_snapshot", fake_capture_snapshot)
    monkeypatch.setattr(dr, "detect_breaking_changes", spy_detect_breaking)

    res = dr._evaluate_and_resolve_single_pr(
        "pmgraham/datagrunt-studio",
        43,
        local_repo,
        dry_run=True,
        use_ai=False,
        merge_lock=threading.Lock(),
        gh_env={},
    )
    assert res.action == "dry-run-ready"
    assert observed_commits["before"] == base_sha
    assert observed_commits["after"] != base_sha
    assert observed_commits["after"] != pr_head_sha
    assert observed_has_new_test == {"before": True, "after": True}
    assert len(observed_diffs) == 1
    assert "// bumped" in observed_diffs[0]
    assert "test_new_feature" not in observed_diffs[0]


def test_real_git_repo_base_branch_sync_conflict_requests_dependabot_rebase(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    origin_dir = tmp_path / "origin.git"
    origin_dir.mkdir()
    assert dr.run_command(["git", "init", "--bare", "-b", "main"], cwd=origin_dir)[0] == 0

    work_clone = tmp_path / "seed"
    work_clone.mkdir()
    initial_sha = _init_real_git_repo(work_clone)
    assert dr.run_command(["git", "remote", "add", "origin", str(origin_dir)], cwd=work_clone)[0] == 0
    assert dr.run_command(["git", "push", "-u", "origin", "main"], cwd=work_clone)[0] == 0

    # PR branch modifies go.mod
    assert dr.run_command(["git", "checkout", "-b", "dependabot/go_modules/pkg/errors-0.9.1"], cwd=work_clone)[0] == 0
    (work_clone / "go.mod").write_text("module example.com/app\n\ngo 1.22.0\n// pr-bump\n", encoding="utf-8")
    assert dr.run_command(["git", "add", "go.mod"], cwd=work_clone)[0] == 0
    assert dr.run_command(["git", "commit", "-m", "pr bump go.mod"], cwd=work_clone)[0] == 0
    rc_pr_sha, pr_head_sha, _ = dr.run_command(["git", "rev-parse", "HEAD"], cwd=work_clone)
    assert rc_pr_sha == 0 and pr_head_sha != initial_sha
    assert dr.run_command(["git", "push", "origin", "HEAD:refs/pull/44/head"], cwd=work_clone)[0] == 0

    # Main advances with a conflicting edit to go.mod
    assert dr.run_command(["git", "checkout", "main"], cwd=work_clone)[0] == 0
    (work_clone / "go.mod").write_text("module example.com/app\n\ngo 1.23.0\n// main-conflict\n", encoding="utf-8")
    assert dr.run_command(["git", "add", "go.mod"], cwd=work_clone)[0] == 0
    assert dr.run_command(["git", "commit", "-m", "conflicting main change"], cwd=work_clone)[0] == 0
    assert dr.run_command(["git", "push", "origin", "main"], cwd=work_clone)[0] == 0

    local_repo = tmp_path / "local"
    assert dr.run_command(["git", "clone", str(origin_dir), str(local_repo)], cwd=tmp_path)[0] == 0

    pr_meta = {
        "number": 44,
        "title": "build(deps): bump github.com/pkg/errors from v0.9.0 to v0.9.1",
        "body": "Patch update",
        "author": {"login": "dependabot[bot]"},
        "isDraft": False,
        "isCrossRepository": False,
        "headRepositoryOwner": {"login": "pmgraham"},
        "baseRefName": "main",
        "headRefName": "dependabot/go_modules/pkg/errors-0.9.1",
        "headRefOid": pr_head_sha,
        "mergeStateStatus": "DIRTY",
        "mergeable": "CONFLICTING",
        "files": [{"path": "go.mod"}],
        "labels": [],
        "state": "OPEN",
    }

    real_run_command = dr.run_command
    gh_calls: list[list[str]] = []

    def fake_run_command(cmd, cwd=None, *, timeout=30.0, env=None):
        argv = list(cmd)
        if argv[0] == "git":
            return real_run_command(argv, cwd=cwd, timeout=timeout, env=env)
        gh_calls.append(argv)
        sub = argv[1:3]
        if sub == ["pr", "view"]:
            return 0, json.dumps(pr_meta), ""
        if argv[:2] == ["gh", "api"] and "/comments" in argv[-1]:
            return 0, json.dumps([[]]), ""
        if sub == ["pr", "comment"]:
            return 0, "", ""
        raise AssertionError(f"Unexpected command: {argv}")

    monkeypatch.setattr(dr, "run_command", fake_run_command)
    monkeypatch.setattr(
        dr,
        "capture_snapshot",
        lambda *_a, **_kw: pytest.fail("capture_snapshot should not run when base merge conflicts"),
    )

    res = dr._evaluate_and_resolve_single_pr(
        "pmgraham/datagrunt-studio",
        44,
        local_repo,
        dry_run=False,
        use_ai=False,
        merge_lock=threading.Lock(),
        gh_env={},
    )
    assert res.action == "rebased"
    assert res.approved is False
    assert res.merged is False
    assert res.closed is False
    comment_calls = [c for c in gh_calls if c[:4] == ["gh", "pr", "comment", "44"]]
    assert len(comment_calls) == 1
    assert comment_calls[0][-1] == f"@dependabot rebase\n\n<!-- dependabot-auto-resolve-rebase:{pr_head_sha} -->"
    assert not any(c[:3] == ["gh", "pr", "edit"] for c in gh_calls)


def test_real_git_repo_shallow_clone_unshallows_before_base_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    origin_dir = tmp_path / "origin.git"
    origin_dir.mkdir()
    assert dr.run_command(["git", "init", "--bare", "-b", "main"], cwd=origin_dir)[0] == 0

    work_clone = tmp_path / "seed"
    work_clone.mkdir()
    initial_sha = _init_real_git_repo(work_clone)
    assert dr.run_command(["git", "remote", "add", "origin", str(origin_dir)], cwd=work_clone)[0] == 0
    assert dr.run_command(["git", "push", "-u", "origin", "main"], cwd=work_clone)[0] == 0

    # Branch Dependabot PR from initial_sha
    assert dr.run_command(["git", "checkout", "-b", "dependabot/go_modules/pkg/errors-0.9.1"], cwd=work_clone)[0] == 0
    (work_clone / "go.mod").write_text("module example.com/app\n\ngo 1.22.0\n// bumped\n", encoding="utf-8")
    assert dr.run_command(["git", "add", "go.mod"], cwd=work_clone)[0] == 0
    assert dr.run_command(["git", "commit", "-m", "bump pkg/errors"], cwd=work_clone)[0] == 0
    rc_pr_sha, pr_head_sha, _ = dr.run_command(["git", "rev-parse", "HEAD"], cwd=work_clone)
    assert rc_pr_sha == 0 and pr_head_sha != initial_sha
    assert dr.run_command(["git", "push", "origin", "HEAD:refs/pull/45/head"], cwd=work_clone)[0] == 0

    # Advance main with an unrelated extra file/test commit after the PR branched
    assert dr.run_command(["git", "checkout", "main"], cwd=work_clone)[0] == 0
    (work_clone / "worker" / "tests").mkdir(parents=True, exist_ok=True)
    (work_clone / "worker" / "tests" / "test_new_feature.py").write_text(
        "def test_new_feature() -> None:\n    assert True\n", encoding="utf-8"
    )
    assert dr.run_command(["git", "add", "worker/tests/test_new_feature.py"], cwd=work_clone)[0] == 0
    assert dr.run_command(["git", "commit", "-m", "add new feature test on main"], cwd=work_clone)[0] == 0
    rc_base_sha, base_sha, _ = dr.run_command(["git", "rev-parse", "HEAD"], cwd=work_clone)
    assert rc_base_sha == 0 and base_sha not in {initial_sha, pr_head_sha}
    assert dr.run_command(["git", "push", "origin", "main"], cwd=work_clone)[0] == 0

    local_repo = tmp_path / "local"
    assert (
        dr.run_command(
            ["git", "clone", "--depth=1", "--branch", "main", f"file://{origin_dir}", str(local_repo)],
            cwd=tmp_path,
        )[0]
        == 0
    )
    rc_shallow_before, shallow_before, _ = dr.run_command(
        ["git", "rev-parse", "--is-shallow-repository"], cwd=local_repo
    )
    assert rc_shallow_before == 0 and shallow_before.strip() == "true"

    pr_meta = {
        "number": 45,
        "title": "build(deps): bump github.com/pkg/errors from v0.9.0 to v0.9.1",
        "body": "Patch update",
        "author": {"login": "dependabot[bot]"},
        "isDraft": False,
        "isCrossRepository": False,
        "headRepositoryOwner": {"login": "pmgraham"},
        "baseRefName": "main",
        "headRefName": "dependabot/go_modules/pkg/errors-0.9.1",
        "headRefOid": pr_head_sha,
        "mergeStateStatus": "BEHIND",
        "mergeable": "MERGEABLE",
        "files": [{"path": "go.mod"}],
        "labels": [],
        "state": "OPEN",
    }

    real_run_command = dr.run_command
    observed_commits: dict[str, str] = {}
    observed_has_new_test: dict[str, bool] = {}

    def fake_run_command(cmd, cwd=None, *, timeout=30.0, env=None):
        argv = list(cmd)
        if argv[0] == "git":
            return real_run_command(argv, cwd=cwd, timeout=timeout, env=env)
        if argv[:3] == ["gh", "pr", "view"]:
            return 0, json.dumps(pr_meta), ""
        raise AssertionError(f"Unexpected command: {argv}")

    def fake_capture_snapshot(wt_path: Path, label: str, *, run_smoke: bool = True):
        rc, head_sha, err = real_run_command(["git", "rev-parse", "HEAD"], cwd=wt_path)
        assert rc == 0, err
        observed_commits[label] = head_sha
        observed_has_new_test[label] = (wt_path / "worker" / "tests" / "test_new_feature.py").is_file()
        return _make_snapshot(label=label, commit_sha=head_sha)

    monkeypatch.setattr(dr, "run_command", fake_run_command)
    monkeypatch.setattr(dr, "capture_snapshot", fake_capture_snapshot)

    res = dr._evaluate_and_resolve_single_pr(
        "pmgraham/datagrunt-studio",
        45,
        local_repo,
        dry_run=True,
        use_ai=False,
        merge_lock=threading.Lock(),
        gh_env={},
    )
    assert res.action == "dry-run-ready"
    assert observed_commits["before"] == base_sha
    assert observed_commits["after"] not in {base_sha, pr_head_sha}
    assert observed_has_new_test == {"before": True, "after": True}
    rc_shallow_after, shallow_after, _ = dr.run_command(["git", "rev-parse", "--is-shallow-repository"], cwd=local_repo)
    assert rc_shallow_after == 0 and shallow_after.strip() == "false"


def test_dependabot_workflow_uses_full_history_checkout() -> None:
    repo_root = SCRIPTS_DIR.parent
    workflow_rel = ".github/workflows/dependabot-auto-resolve.yml"
    workflow_text = (repo_root / workflow_rel).read_text(encoding="utf-8")

    # Dependency-free parser for jobs.<job_id>.steps[*].with mappings
    job_checkout_with: dict[str, dict[str, str]] = {}
    in_jobs = False
    current_job: str | None = None
    in_steps = False
    current_step_name: str | None = None
    in_with = False
    with_indent: int | None = None

    for raw_line in workflow_text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))

        if indent == 0:
            in_jobs = stripped == "jobs:"
            current_job = None
            in_steps = False
            current_step_name = None
            in_with = False
            with_indent = None
            continue
        if not in_jobs:
            continue

        if indent == 2 and stripped.endswith(":"):
            current_job = stripped[:-1]
            in_steps = False
            current_step_name = None
            in_with = False
            with_indent = None
            continue
        if current_job is None:
            continue

        if indent == 4:
            in_steps = stripped == "steps:"
            current_step_name = None
            in_with = False
            with_indent = None
            continue
        if not in_steps:
            continue

        if indent == 6 and stripped.startswith("- "):
            current_step_name = None
            in_with = False
            with_indent = None
            item = stripped[2:].strip()
            if item.startswith("name:"):
                current_step_name = item.split(":", 1)[1].strip().strip("\"'")
            continue

        if indent == 8:
            if stripped.startswith("name:"):
                current_step_name = stripped.split(":", 1)[1].strip().strip("\"'")
                in_with = False
                with_indent = None
            elif stripped == "with:":
                in_with = current_step_name == "Checkout main branch"
                with_indent = None
                if in_with:
                    job_checkout_with[current_job] = {}
            else:
                in_with = False
                with_indent = None
            continue

        if in_with and current_step_name == "Checkout main branch" and ":" in stripped:
            if with_indent is None:
                with_indent = indent
            if indent == with_indent:
                key, value = stripped.split(":", 1)
                job_checkout_with[current_job][key.strip()] = value.strip().strip("\"'")

    for job_id in ("resolve-on-ci-complete", "resolve-issue", "sweep-prs", "sweep-issues"):
        assert job_id in job_checkout_with, f"Missing 'Checkout main branch' step with: block in job {job_id}"
        assert job_checkout_with[job_id].get("fetch-depth") == "0", (
            f"Expected fetch-depth: 0 in job {job_id}, got {job_checkout_with[job_id]!r}"
        )

    failures, signals = dr._check_workflow_files(repo_root, f"+++ b/{workflow_rel}\n")
    assert failures == []
    assert signals == []


def test_sweep_close_linked_issues_flag_forwarded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    recorded_kwargs: list[dict[str, object]] = []

    monkeypatch.setattr(dr, "discover_open_dependabot", lambda _repo, gh_env=None: {"prs": [10], "issues": []})

    def fake_resolve_prs(
        repo: str,
        pr_numbers,
        repo_dir: Path,
        **kwargs,
    ):
        recorded_kwargs.append(dict(kwargs))
        return [
            dr.ResolutionResult(
                kind="pr",
                number=10,
                action="merged",
                approved=True,
                merged=True,
                closed=True,
                summary="merged",
                details={},
            )
        ]

    monkeypatch.setattr(dr, "resolve_dependabot_prs_parallel", fake_resolve_prs)
    monkeypatch.setattr(dr, "resolve_dependabot_issues_parallel", lambda *_a, **_kw: [])

    rc_default = dr.main(["sweep", "--repo", "pmgraham/datagrunt-studio", "--repo-dir", str(tmp_path)])
    assert rc_default == 0
    capsys.readouterr()
    assert recorded_kwargs[-1]["close_linked_issues"] is False

    rc_flag = dr.main(
        ["sweep", "--repo", "pmgraham/datagrunt-studio", "--repo-dir", str(tmp_path), "--close-linked-issues"]
    )
    assert rc_flag == 0
    capsys.readouterr()
    assert recorded_kwargs[-1]["close_linked_issues"] is True


def test_parse_dependency_update_strips_trailing_period_without_backticks() -> None:
    upd_body = dr.parse_dependency_update(
        "Update fastapi requirement in /worker",
        "Bumps [fastapi](https://github.com/fastapi/fastapi) from 0.115.0 to 0.116.0.",
        ["worker/pyproject.toml"],
    )
    assert upd_body.package == "fastapi"
    assert upd_body.from_version == "0.115.0"
    assert upd_body.to_version == "0.116.0"
    assert upd_body.ecosystem == "uv"
    assert upd_body.bump_type == "minor"

    upd_title = dr.parse_dependency_update(
        "Bump actions/setup-go from 7.0.0 to 7.1.0.",
        "",
        [".github/workflows/ci.yml"],
    )
    assert upd_title.from_version == "7.0.0"
    assert upd_title.to_version == "7.1.0"
    assert upd_title.bump_type == "minor"


def test_apply_deterministic_issue_update_gha_v_prefix_and_subactions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wf_dir = tmp_path / ".github" / "workflows"
    wf_dir.mkdir(parents=True)
    ci_yml = wf_dir / "ci.yml"
    codeql_yaml = wf_dir / "codeql.yaml"

    tag_sha = "1111111111111111111111111111111111111111"
    commit_sha = "2222222222222222222222222222222222222222"
    codeql_sha = "3333333333333333333333333333333333333333"
    api_calls: list[str] = []

    def fake_gha_cmd(cmd, cwd=None, *, timeout=30.0, env=None):
        endpoint = cmd[-1]
        api_calls.append(endpoint)
        if endpoint == "repos/actions/setup-go/git/ref/tags/7.1.0":
            return 1, "", "Not Found"
        if endpoint == "repos/actions/setup-go/git/ref/tags/v7.1.0":
            return 0, json.dumps({"object": {"type": "tag", "sha": tag_sha}}), ""
        if endpoint == f"repos/actions/setup-go/git/tags/{tag_sha}":
            return 1, "", "tag lookup error"
        if endpoint == "repos/actions/setup-go/commits/v7.1.0":
            return 0, json.dumps({"sha": commit_sha}), ""
        if endpoint == "repos/github/codeql-action/git/ref/tags/v3.28.0":
            return 1, "", "Not Found"
        if endpoint == "repos/github/codeql-action/git/ref/tags/3.28.0":
            return 0, json.dumps({"object": {"type": "commit", "sha": codeql_sha}}), ""
        raise AssertionError(f"Unexpected API call: {cmd}")

    monkeypatch.setattr(dr, "run_command", fake_gha_cmd)

    ci_yml.write_text(
        "steps:\n  - uses: actions/setup-go@v6\n",
        encoding="utf-8",
    )
    codeql_yaml.write_text(
        "steps:\n  - uses: github/codeql-action/init@v3.27.0\n  - uses: github/codeql-action/analyze@v3.27.0\n",
        encoding="utf-8",
    )

    ok_go, msg_go = dr._apply_deterministic_issue_update(
        tmp_path,
        dr.DependencyUpdate("actions/setup-go", "7.0.0", "7.1.0", "github-actions", "minor"),
        repo="pmgraham/datagrunt-studio",
        gh_env={},
    )
    assert ok_go is True, msg_go
    assert f"uses: actions/setup-go@{commit_sha} # v7.1.0" in ci_yml.read_text(encoding="utf-8")
    assert "repos/actions/setup-go/commits/v7.1.0" in api_calls

    ok_cq, msg_cq = dr._apply_deterministic_issue_update(
        tmp_path,
        dr.DependencyUpdate("github/codeql-action", "v3.27.0", "v3.28.0", "github-actions", "minor"),
        repo="pmgraham/datagrunt-studio",
        gh_env={},
    )
    assert ok_cq is True, msg_cq
    cq_text = codeql_yaml.read_text(encoding="utf-8")
    assert f"uses: github/codeql-action/init@{codeql_sha} # 3.28.0" in cq_text
    assert f"uses: github/codeql-action/analyze@{codeql_sha} # 3.28.0" in cq_text


def test_apply_deterministic_issue_update_gomod_v_prefix_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dr.shutil, "which", lambda name: f"/usr/bin/{name}")
    go_calls: list[list[str]] = []

    def fake_go_cmd(cmd, cwd=None, *, timeout=30.0, env=None):
        argv = list(cmd)
        go_calls.append(argv)
        if argv[1:] == ["get", "golang.org/x/term@0.49.0"]:
            return 1, "", "go: golang.org/x/term@0.49.0: invalid version: unknown revision 0.49.0"
        if argv[1:] == ["get", "golang.org/x/term@v0.49.0"]:
            return 0, "", ""
        if argv[1:] == ["mod", "tidy"]:
            return 0, "", ""
        raise AssertionError(f"Unexpected go command: {argv}")

    monkeypatch.setattr(dr, "run_command", fake_go_cmd)

    ok, msg = dr._apply_deterministic_issue_update(
        tmp_path,
        dr.DependencyUpdate("golang.org/x/term", "0.48.0", "0.49.0", "gomod", "minor"),
        repo="pmgraham/datagrunt-studio",
        gh_env={},
    )
    assert ok is True
    assert msg == "Updated gomod dependency golang.org/x/term@v0.49.0"
    assert go_calls == [
        ["/usr/bin/go", "get", "golang.org/x/term@0.49.0"],
        ["/usr/bin/go", "get", "golang.org/x/term@v0.49.0"],
        ["/usr/bin/go", "mod", "tidy"],
    ]


def test_verify_and_merge_pr_core_short_circuits_merged_and_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = "pmgraham/datagrunt-studio"
    pr_url = "https://github.com/pmgraham/datagrunt-studio/pull/950"
    base_meta = {
        "number": 950,
        "title": "build(deps): bump fastapi from 0.115.0 to 0.116.0 in /worker",
        "body": "Bumps fastapi from 0.115.0 to 0.116.0.\n\nCloses #951",
        "author": {"login": "dependabot[bot]"},
        "isDraft": False,
        "isCrossRepository": False,
        "headRepositoryOwner": {"login": "pmgraham"},
        "baseRefName": "main",
        "headRefName": "dependabot/pip/worker/fastapi-0.116.0",
        "headRefOid": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        "files": [{"path": "worker/pyproject.toml"}],
        "labels": [],
        "url": pr_url,
    }

    monkeypatch.setattr(
        dr,
        "_create_isolated_worktree",
        lambda *_a, **_kw: pytest.fail("_create_isolated_worktree should not run for MERGED/CLOSED PRs"),
    )

    closed_calls: list[list[str]] = []
    open_issues_payload = [
        [
            {
                "number": 951,
                "title": "Bump fastapi from 0.115.0 to 0.116.0",
                "body": "Update fastapi",
                "user": {"login": "dependabot[bot]"},
                "author_association": "NONE",
                "labels": [],
                "state": "open",
            }
        ]
    ]

    def fake_merged_cmd(cmd, cwd=None, *, timeout=30.0, env=None):
        argv = list(cmd)
        if argv[0] == "git":
            raise AssertionError(f"git command should not run: {argv}")
        closed_calls.append(argv)
        if argv[:2] == ["gh", "api"] and "/issues?state=open" in argv[-1]:
            return 0, json.dumps(open_issues_payload), ""
        if argv[:3] == ["gh", "issue", "close"]:
            return 0, "", ""
        raise AssertionError(f"Unexpected command: {argv}")

    monkeypatch.setattr(dr, "run_command", fake_merged_cmd)
    res_merged = dr._verify_and_merge_pr_core(
        repo,
        950,
        {**base_meta, "state": "MERGED"},
        tmp_path,
        dry_run=False,
        use_ai=False,
        merge_lock=threading.Lock(),
        gh_env={},
        close_linked_issues=True,
    )
    assert res_merged.action == "merged"
    assert res_merged.merged is True
    assert res_merged.closed is True
    assert res_merged.approved is False
    assert res_merged.summary == "PR #950 is already merged"
    assert res_merged.details["closed_issues"] == [951]
    assert any(c[:4] == ["gh", "issue", "close", "951"] for c in closed_calls)

    monkeypatch.setattr(
        dr,
        "run_command",
        lambda cmd, **_kw: pytest.fail(f"No command should run for CLOSED PR: {cmd}"),
    )
    res_closed = dr._verify_and_merge_pr_core(
        repo,
        950,
        {**base_meta, "state": "CLOSED"},
        tmp_path,
        dry_run=False,
        use_ai=False,
        merge_lock=threading.Lock(),
        gh_env={},
        close_linked_issues=True,
    )
    assert res_closed.action == "closed"
    assert res_closed.merged is False
    assert res_closed.closed is True
    assert res_closed.approved is False
    assert res_closed.summary == "PR #950 is already closed"


def test_approve_and_merge_pr_recovers_concurrent_merge_across_steps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = "pmgraham/datagrunt-studio"

    # 1) Merged right before gh pr update-branch
    def fake_merged_before_update(cmd, cwd=None, *, timeout=30.0, env=None):
        sub = list(cmd)[1:3]
        if sub == ["pr", "update-branch"]:
            return 1, "", "GraphQL: Pull Request is closed"
        if sub == ["pr", "view"]:
            return 0, json.dumps({"state": "MERGED"}), ""
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(dr, "run_command", fake_merged_before_update)
    assert dr._approve_and_merge_pr(
        repo,
        960,
        {"state": "OPEN", "mergeStateStatus": "BEHIND"},
        "audit",
        gh_env={},
        max_attempts=1,
    ) == (False, True, None, None)

    # 2) Merged right before gh pr review --approve
    def fake_merged_before_review(cmd, cwd=None, *, timeout=30.0, env=None):
        sub = list(cmd)[1:3]
        if sub == ["pr", "checks"]:
            return 0, json.dumps([{"name": "ci", "state": "SUCCESS", "bucket": "pass"}]), ""
        if sub == ["pr", "review"]:
            return 1, "", "GraphQL: Pull request cannot be reviewed because it is closed"
        if sub == ["pr", "view"]:
            return 0, json.dumps({"state": "MERGED"}), ""
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(dr, "run_command", fake_merged_before_review)
    assert dr._approve_and_merge_pr(
        repo,
        961,
        {"state": "OPEN", "mergeStateStatus": "CLEAN"},
        "audit",
        gh_env={},
        max_attempts=1,
    ) == (False, True, None, None)

    # 3) Merged right before gh pr merge (non-"already merged" error message)
    def fake_merged_before_merge(cmd, cwd=None, *, timeout=30.0, env=None):
        sub = list(cmd)[1:3]
        if sub == ["pr", "checks"]:
            return 0, json.dumps([{"name": "ci", "state": "SUCCESS", "bucket": "pass"}]), ""
        if sub == ["pr", "review"]:
            return 0, "approved", ""
        if sub == ["pr", "merge"]:
            return 1, "", "GraphQL: Pull request is in an invalid state for merging"
        if sub == ["pr", "view"]:
            return 0, json.dumps({"state": "MERGED"}), ""
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(dr, "run_command", fake_merged_before_merge)
    assert dr._approve_and_merge_pr(
        repo,
        962,
        {"state": "OPEN", "mergeStateStatus": "CLEAN"},
        "audit",
        gh_env={},
        max_attempts=1,
    ) == (True, True, None, None)


def test_evaluate_issue_recovers_when_gh_pr_create_already_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = "pmgraham/datagrunt-studio"
    issue_meta = {
        "number": 970,
        "title": "Bump fastapi from 0.115.0 to 0.116.0 in /worker",
        "body": "Update fastapi",
        "author": {"login": "dependabot[bot]"},
        "authorAssociation": "NONE",
        "labels": [{"name": "needs-human-review"}],
        "state": "OPEN",
    }

    monkeypatch.setattr(dr, "_create_isolated_worktree", lambda *_a, **_kw: None)
    monkeypatch.setattr(dr, "_remove_worktree", lambda *_a, **_kw: None)
    monkeypatch.setattr(dr, "_apply_deterministic_issue_update", lambda *_a, **_kw: (True, "Updated uv"))
    monkeypatch.setattr(dr, "_get_worktree_changed_files", lambda _wt: ["worker/pyproject.toml"])
    monkeypatch.setattr(dr, "capture_snapshot", lambda _wt, label, run_smoke=True: _make_snapshot(label=label))
    monkeypatch.setattr(
        dr,
        "detect_breaking_changes",
        lambda *_a, **_kw: dr.BreakingChangeReport(False, "high", (), (), False, None),
    )

    # 1) Existing PR is OPEN -> recovers PR #975, approves/merges it, and closes issue #970
    calls_open: list[list[str]] = []

    def fake_cmd_open(cmd, cwd=None, *, timeout=30.0, env=None):
        argv = list(cmd)
        if argv[0] == "git":
            if argv[1:3] == ["rev-parse", "FETCH_HEAD"]:
                return 0, "deadbeef" * 5, ""
            return 0, "", ""
        calls_open.append(argv)
        sub = argv[1:3]
        if argv[:2] == ["gh", "api"] and "/issues/970" in argv[-1]:
            return 0, json.dumps(issue_meta), ""
        if sub == ["pr", "create"]:
            return 1, "", 'a pull request for branch "fix/dependabot-issue-970" into branch "main" already exists'
        if sub == ["pr", "list"]:
            return (
                0,
                json.dumps(
                    [{"number": 975, "state": "OPEN", "url": "https://github.com/pmgraham/datagrunt-studio/pull/975"}]
                ),
                "",
            )
        if sub == ["pr", "view"]:
            return (
                0,
                json.dumps(
                    {
                        "state": "OPEN",
                        "mergeStateStatus": "CLEAN",
                        "headRefName": "fix/dependabot-issue-970",
                        "headRefOid": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                    }
                ),
                "",
            )
        if sub == ["pr", "checks"]:
            return (
                0,
                json.dumps([{"name": "Python worker (pytest + ruff)", "bucket": "pass", "workflow": "CI"}]),
                "",
            )
        if sub == ["pr", "review"]:
            return 0, "approved", ""
        if sub == ["pr", "merge"]:
            return 0, "merged", ""
        if sub in (["issue", "close"], ["issue", "edit"]):
            return 0, "", ""
        raise AssertionError(f"Unexpected command: {argv}")

    monkeypatch.setattr(dr, "run_command", fake_cmd_open)
    res_open = dr._evaluate_and_resolve_single_issue(
        repo,
        970,
        tmp_path,
        [],
        dry_run=False,
        use_ai=False,
        merge_lock=threading.Lock(),
        gh_env={},
    )
    assert res_open.action == "merged"
    assert res_open.merged is True
    assert res_open.closed is True
    assert res_open.details["created_pr"] == 975
    assert any(c[:4] == ["gh", "pr", "merge", "975"] for c in calls_open)
    assert any(c[:4] == ["gh", "issue", "close", "970"] for c in calls_open)

    # 2) Existing PR is already MERGED -> closes issue #970 and returns merged without calling pr merge
    calls_merged: list[list[str]] = []

    def fake_cmd_merged(cmd, cwd=None, *, timeout=30.0, env=None):
        argv = list(cmd)
        if argv[0] == "git":
            if argv[1:3] == ["rev-parse", "FETCH_HEAD"]:
                return 0, "deadbeef" * 5, ""
            return 0, "", ""
        calls_merged.append(argv)
        sub = argv[1:3]
        if argv[:2] == ["gh", "api"] and "/issues/970" in argv[-1]:
            return 0, json.dumps(issue_meta), ""
        if sub == ["pr", "create"]:
            return 1, "", 'a pull request for branch "fix/dependabot-issue-970" already exists'
        if sub == ["pr", "list"]:
            return (
                0,
                json.dumps(
                    [{"number": 976, "state": "MERGED", "url": "https://github.com/pmgraham/datagrunt-studio/pull/976"}]
                ),
                "",
            )
        if sub in (["issue", "close"], ["issue", "edit"]):
            return 0, "", ""
        raise AssertionError(f"Unexpected command: {argv}")

    monkeypatch.setattr(dr, "run_command", fake_cmd_merged)
    res_merged = dr._evaluate_and_resolve_single_issue(
        repo,
        970,
        tmp_path,
        [],
        dry_run=False,
        use_ai=False,
        merge_lock=threading.Lock(),
        gh_env={},
    )
    assert res_merged.action == "merged"
    assert res_merged.merged is True
    assert res_merged.closed is True
    assert res_merged.details["created_pr"] == 976
    assert any(c[:4] == ["gh", "issue", "close", "970"] for c in calls_merged)
    assert not any(c[:3] == ["gh", "pr", "merge"] for c in calls_merged)


# ---------------------------------------------------------------------------
# 8. Thread-safe env, commit identity, parsing, non-CI masking, issue conflicts
# ---------------------------------------------------------------------------


def test_thread_safe_os_environ_access_concurrent_scrub_and_clean(monkeypatch: pytest.MonkeyPatch) -> None:
    from concurrent.futures import ThreadPoolExecutor

    assert isinstance(dr._ENV_LOCK, type(threading.Lock()))

    monkeypatch.setenv("ANTIGRAVITY_MODELS", "gemini-helium,gemini-4-neon")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("VIRTUAL_ENV", "/tmp/venv")
    for round_idx in range(10):
        for i in range(15):
            monkeypatch.setenv(f"GIT_CONFIG_{round_idx}_{i}", f"val-{i}")
        monkeypatch.setenv("GITHUB_TOKEN", "ghp_secret")
        monkeypatch.setenv("GH_TOKEN", "gho_secret")

        def worker(idx: int) -> tuple[dict[str, str], tuple[str, ...], bool]:
            if idx % 2 == 0:
                dr.scrub_sensitive_env()
            env = dr._clean_uv_env()
            models = dr.resolve_model_chain()
            has_creds = dr._has_ai_credentials()
            return env, models, has_creds

        with ThreadPoolExecutor(max_workers=8) as executor:
            outcomes = list(executor.map(worker, range(16)))

        assert len(outcomes) == 16
        for env, models, has_creds in outcomes:
            assert "VIRTUAL_ENV" not in env
            assert models == ("gemini-helium", "gemini-4-neon")
            assert has_creds is True
        assert os.environ.get("GITHUB_TOKEN") is None
        assert not any(k.startswith("GIT_CONFIG_") for k in os.environ)


def test_issue_git_commit_uses_self_contained_github_actions_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    origin_dir = tmp_path / "origin.git"
    origin_dir.mkdir()
    assert dr.run_command(["git", "init", "--bare", "-b", "main"], cwd=origin_dir)[0] == 0

    seed_dir = tmp_path / "seed"
    seed_dir.mkdir()
    _init_real_git_repo(seed_dir)
    assert dr.run_command(["git", "remote", "add", "origin", str(origin_dir)], cwd=seed_dir)[0] == 0
    assert dr.run_command(["git", "push", "-u", "origin", "main"], cwd=seed_dir)[0] == 0

    # Clone into local_repo and explicitly avoid setting local/global user.name or user.email
    local_repo = tmp_path / "local"
    assert dr.run_command(["git", "clone", str(origin_dir), str(local_repo)], cwd=tmp_path)[0] == 0
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", "/dev/null")
    for var in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL", "EMAIL"):
        monkeypatch.delenv(var, raising=False)

    issue_meta = {
        "number": 950,
        "title": "Bump fastapi from 0.115.0 to 0.116.0 in /worker",
        "body": "Update fastapi",
        "author": {"login": "dependabot[bot]"},
        "authorAssociation": "NONE",
        "labels": [],
        "state": "OPEN",
    }

    real_run_command = dr.run_command
    recorded_git_cmds: list[list[str]] = []

    def fake_apply(wt_path: Path, update, *, repo: str, gh_env):
        (wt_path / "worker" / "pyproject.toml").write_text(
            '[project]\nname = "w"\ndependencies = ["fastapi>=0.116.0", "zope.interface>=6.0"]\n',
            encoding="utf-8",
        )
        return True, "Updated uv dependency fastapi -> 0.116.0"

    def fake_cmd(cmd, cwd=None, *, timeout=30.0, env=None):
        argv = list(cmd)
        if argv[0] == "git":
            recorded_git_cmds.append(argv)
            return real_run_command(argv, cwd=cwd, timeout=timeout, env=env)
        sub = argv[1:3]
        if argv[:2] == ["gh", "api"] and "/issues/950" in argv[-1]:
            return 0, json.dumps(issue_meta), ""
        if sub == ["pr", "create"]:
            return 0, "https://github.com/pmgraham/datagrunt-studio/pull/951", ""
        if sub == ["pr", "view"]:
            return (
                0,
                json.dumps(
                    {
                        "state": "OPEN",
                        "mergeStateStatus": "CLEAN",
                        "headRefName": "fix/dependabot-issue-950",
                        "headRefOid": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                    }
                ),
                "",
            )
        if sub == ["pr", "checks"]:
            return 0, json.dumps([{"name": "Python worker (pytest + ruff)", "bucket": "pass", "workflow": "CI"}]), ""
        if sub == ["pr", "review"]:
            return 0, "approved", ""
        if sub == ["pr", "merge"]:
            return 0, "merged", ""
        if sub == ["issue", "close"]:
            return 0, "", ""
        raise AssertionError(f"Unexpected command: {argv}")

    monkeypatch.setattr(dr, "_apply_deterministic_issue_update", fake_apply)
    monkeypatch.setattr(dr, "capture_snapshot", lambda _wt, label, run_smoke=True: _make_snapshot(label=label))
    monkeypatch.setattr(dr, "run_command", fake_cmd)

    res = dr._evaluate_and_resolve_single_issue(
        "pmgraham/datagrunt-studio",
        950,
        local_repo,
        [],
        dry_run=False,
        use_ai=False,
        merge_lock=threading.Lock(),
        gh_env={},
    )
    assert res.action == "merged"
    assert res.merged is True
    assert res.closed is True

    commit_cmds = [c for c in recorded_git_cmds if "commit" in c]
    assert len(commit_cmds) == 1
    assert commit_cmds[0][:6] == [
        "git",
        "-c",
        "user.name=github-actions[bot]",
        "-c",
        "user.email=github-actions[bot]@users.noreply.github.com",
        "commit",
    ]
    assert commit_cmds[0][6] == "-m"

    rc_log, log_out, _ = real_run_command(
        ["git", "--git-dir", str(origin_dir), "log", "-1", "--format=%an <%ae>", "fix/dependabot-issue-950"]
    )
    assert rc_log == 0
    assert log_out == "github-actions[bot] <github-actions[bot]@users.noreply.github.com>"


def test_parse_dependency_update_plural_verbs_periods_body_fallback_and_grouped_major() -> None:
    # 1) Plural verbs + trailing sentence periods in title
    plural_bumps = dr.parse_dependency_update(
        "Bumps fastapi from 0.115.0 to 0.116.0. in /worker",
        "",
        ["worker/pyproject.toml"],
    )
    assert plural_bumps.package == "fastapi"
    assert plural_bumps.from_version == "0.115.0"
    assert plural_bumps.to_version == "0.116.0"
    assert plural_bumps.bump_type == "minor"

    plural_updates = dr.parse_dependency_update(
        "Updates actions/checkout to v5.",
        "",
        [".github/workflows/ci.yml"],
    )
    assert plural_updates.package == "actions/checkout"
    assert plural_updates.to_version == "v5"

    plural_upgrades = dr.parse_dependency_update(
        "Upgrades github.com/pkg/errors from v0.9.0 to v0.9.1.",
        "",
        ["go.mod"],
    )
    assert plural_upgrades.package == "github.com/pkg/errors"
    assert plural_upgrades.from_version == "v0.9.0"
    assert plural_upgrades.to_version == "v0.9.1"
    assert plural_upgrades.bump_type == "patch"

    # 2) Trailing period in _BODY_BUMPS_RE without backticks
    body_period = dr.parse_dependency_update(
        "Update duckdb requirement in /worker",
        "Bumps [duckdb](https://github.com/duckdb/duckdb) from 1.0.0 to 2.0.0.",
        ["worker/pyproject.toml"],
    )
    assert body_period.package == "duckdb"
    assert body_period.from_version == "1.0.0"
    assert body_period.to_version == "2.0.0"
    assert body_period.bump_type == "major"

    # 3) Body fallback to _TITLE_BUMP_RE and _TITLE_BUMP_IN_RE when title and _BODY_BUMPS_RE yield no package
    body_fallback_from_to = dr.parse_dependency_update(
        "Security advisory for worker dependency",
        "Please note: bumps fastapi from 0.115.0 to 0.116.0.",
        ["worker/pyproject.toml"],
    )
    assert body_fallback_from_to.package == "fastapi"
    assert body_fallback_from_to.from_version == "0.115.0"
    assert body_fallback_from_to.to_version == "0.116.0"
    assert body_fallback_from_to.bump_type == "minor"

    body_fallback_to_only = dr.parse_dependency_update(
        "Dependabot alert #42",
        "Upgrades actions/setup-go to v5.",
        [".github/workflows/ci.yml"],
    )
    assert body_fallback_to_only.package == "actions/setup-go"
    assert body_fallback_to_only.to_version == "v5"

    # 4) Grouped Dependabot PR with multiple _BODY_BUMPS_RE matches promotes bump_type to major if any is major
    grouped_major = dr.parse_dependency_update(
        "build(deps): bump the uv group across 1 directory with 2 updates",
        (
            "Updates the requirements on fastapi and duckdb.\n\n"
            "Bumps [fastapi](https://github.com/tiangolo/fastapi) from `0.115.0` to `0.115.6`.\n"
            "Bumps [duckdb](https://github.com/duckdb/duckdb) from `1.0.0` to `2.0.0`.\n"
        ),
        ["worker/pyproject.toml", "worker/uv.lock"],
    )
    assert grouped_major.package == "fastapi"
    assert grouped_major.bump_type == "major"

    grouped_minor = dr.parse_dependency_update(
        "build(deps): bump the uv group across 1 directory with 2 updates",
        (
            "Bumps [fastapi](https://github.com/tiangolo/fastapi) from `0.115.0` to `0.116.0`.\n"
            "Bumps [uvicorn](https://github.com/encode/uvicorn) from `0.30.0` to `0.30.1`.\n"
        ),
        ["worker/pyproject.toml"],
    )
    assert grouped_minor.package == "fastapi"
    assert grouped_minor.bump_type == "minor"


def test_non_ci_check_failure_does_not_dispatch_ci_workflow(monkeypatch: pytest.MonkeyPatch) -> None:
    # 1) Failing CodeQL check with passing CI checks -> 'Failing non-CI checks:' and NO ci.yml dispatch
    calls_codeql_fail: list[list[str]] = []

    def fake_codeql_fail(cmd, cwd=None, *, timeout=30.0, env=None):
        argv = list(cmd)
        calls_codeql_fail.append(argv)
        if argv[:3] == ["gh", "pr", "checks"]:
            return (
                0,
                json.dumps(
                    [
                        {"name": "Analyze (go)", "state": "FAILURE", "bucket": "fail", "workflow": "CodeQL"},
                        {
                            "name": "Python worker (pytest + ruff)",
                            "state": "COMPLETED",
                            "bucket": "pass",
                            "workflow": "CI",
                        },
                    ]
                ),
                "",
            )
        raise AssertionError(f"Unexpected command (ci.yml must not be dispatched): {argv}")

    monkeypatch.setattr(dr, "run_command", fake_codeql_fail)
    status, detail = dr._check_pr_ci_status("pmgraham/datagrunt-studio", 960, gh_env={})
    assert status == "fail"
    assert detail == "Failing non-CI checks: Analyze (go)"

    ok_wait, wait_detail = dr._wait_for_pr_checks_with_dispatch(
        "pmgraham/datagrunt-studio",
        960,
        gh_env={},
        expect_checks=False,
        head_branch="dependabot/go_modules/foo-1.0.1",
        allow_fail_dispatch=True,
    )
    assert ok_wait is False
    assert wait_detail == "Failing non-CI checks: Analyze (go)"
    assert not any(c[:3] == ["gh", "workflow", "run"] for c in calls_codeql_fail)

    # 2) Failing CI check alongside CodeQL -> 'Failing CI checks:' and dispatches ci.yml
    calls_ci_fail: list[list[str]] = []
    monkeypatch.setattr(dr.time, "sleep", lambda _s: None)

    def fake_ci_fail(cmd, cwd=None, *, timeout=30.0, env=None):
        argv = list(cmd)
        calls_ci_fail.append(argv)
        if argv[:3] == ["gh", "pr", "checks"]:
            return (
                0,
                json.dumps(
                    [
                        {"name": "Analyze (go)", "state": "FAILURE", "bucket": "fail", "workflow": "CodeQL"},
                        {
                            "name": "Python worker (pytest + ruff)",
                            "state": "FAILURE",
                            "bucket": "fail",
                            "workflow": "CI",
                        },
                    ]
                ),
                "",
            )
        if argv[:3] == ["gh", "run", "list"]:
            if "--json" in argv and argv[argv.index("--json") + 1] == "databaseId":
                return 0, "[]", ""
            return (
                0,
                json.dumps(
                    [
                        {
                            "databaseId": 961,
                            "headSha": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                            "status": "completed",
                            "conclusion": "success",
                            "createdAt": "2026-12-20T00:00:00Z",
                        }
                    ]
                ),
                "",
            )
        if argv[:3] == ["gh", "workflow", "run"]:
            return 0, "", ""
        raise AssertionError(f"Unexpected command: {argv}")

    monkeypatch.setattr(dr, "run_command", fake_ci_fail)
    status_ci, detail_ci = dr._check_pr_ci_status("pmgraham/datagrunt-studio", 961, gh_env={})
    assert status_ci == "fail"
    assert detail_ci == "Failing CI checks: Analyze (go), Python worker (pytest + ruff)"

    ok_ci_wait, detail_ci_wait = dr._wait_for_pr_checks_with_dispatch(
        "pmgraham/datagrunt-studio",
        961,
        gh_env={},
        expect_checks=False,
        head_branch="dependabot/go_modules/foo-1.0.1",
        head_oid="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        allow_fail_dispatch=True,
    )
    assert ok_ci_wait is True
    assert "961" in detail_ci_wait
    assert any(c[:3] == ["gh", "workflow", "run"] for c in calls_ci_fail)


def test_approve_and_merge_pr_returns_issue_pr_conflict_for_fix_branch(monkeypatch: pytest.MonkeyPatch) -> None:
    repo = "pmgraham/datagrunt-studio"

    # 1) DIRTY fix/dependabot-issue-* PR returns ISSUE_PR_CONFLICT without posting @dependabot rebase
    def fail_if_called(*_a, **_kw):
        raise AssertionError("Should not invoke gh commands for DIRTY issue PR")

    monkeypatch.setattr(dr, "run_command", fail_if_called)
    res_dirty = dr._approve_and_merge_pr(
        repo,
        970,
        {
            "state": "OPEN",
            "mergeStateStatus": "DIRTY",
            "headRefName": "fix/dependabot-issue-970",
            "headRefOid": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        },
        "audit",
        gh_env={},
    )
    assert res_dirty == (False, False, None, "ISSUE_PR_CONFLICT")

    # 2) BEHIND fix/dependabot-issue-* PR whose update-branch fails with conflict returns ISSUE_PR_CONFLICT
    def fake_behind_conflict(cmd, cwd=None, *, timeout=30.0, env=None):
        argv = list(cmd)
        if argv[:3] == ["gh", "pr", "update-branch"]:
            return 1, "", "pull request branch cannot be cleanly updated due to merge conflict"
        raise AssertionError(f"Unexpected command: {argv}")

    monkeypatch.setattr(dr, "run_command", fake_behind_conflict)
    res_behind = dr._approve_and_merge_pr(
        repo,
        971,
        {
            "state": "OPEN",
            "mergeStateStatus": "BEHIND",
            "headRefName": "fix/dependabot-issue-971",
            "headRefOid": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
        },
        "audit",
        gh_env={},
    )
    assert res_behind == (False, False, None, "ISSUE_PR_CONFLICT")


def test_new_issue_pr_conflict_rebuilds_force_with_lease_and_respects_rebuild_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = "pmgraham/datagrunt-studio"
    issue_meta = {
        "number": 980,
        "title": "Bump fastapi from 0.115.0 to 0.116.0 in /worker",
        "body": "Update fastapi",
        "author": {"login": "dependabot[bot]"},
        "authorAssociation": "NONE",
        "labels": [{"name": "needs-human-review"}],
        "state": "OPEN",
    }

    # 1) Newly created PR hits ISSUE_PR_CONFLICT once -> releases merge_lock -> rebuilds -> force-with-lease -> merges
    git_calls: list[list[str]] = []
    gh_calls: list[list[str]] = []
    merge_lock = threading.Lock()
    snapshot_lock_states: list[bool] = []
    pr_view_calls = 0

    def fake_apply(wt_path: Path, update, *, repo: str, gh_env):
        return True, "Updated uv dependency fastapi -> 0.116.0"

    def fake_snapshot(_wt: Path, label: str, *, run_smoke: bool = True):
        snapshot_lock_states.append(merge_lock.locked())
        return _make_snapshot(label=label)

    def fake_cmd(cmd, cwd=None, *, timeout=30.0, env=None):
        nonlocal pr_view_calls
        argv = list(cmd)
        if argv[0] == "git":
            git_calls.append(argv)
            if argv[1:] == ["diff", "--name-only"]:
                return 0, "worker/pyproject.toml", ""
            if argv[1:] in (["diff", "--cached", "--name-only"], ["ls-files", "--others", "--exclude-standard"]):
                return 0, "", ""
            if argv[:4] == ["git", "push", "origin", "--delete"]:
                return 1, "", "remote ref does not exist"
            return 0, "", ""
        gh_calls.append(argv)
        sub = argv[1:3]
        if argv[:2] == ["gh", "api"] and "/issues/980" in argv[-1]:
            return 0, json.dumps(issue_meta), ""
        if sub == ["pr", "create"]:
            return 0, "https://github.com/pmgraham/datagrunt-studio/pull/981", ""
        if sub == ["pr", "view"]:
            pr_view_calls += 1
            merge_state = "DIRTY" if pr_view_calls == 1 else "CLEAN"
            return (
                0,
                json.dumps(
                    {
                        "state": "OPEN",
                        "mergeStateStatus": merge_state,
                        "headRefName": "fix/dependabot-issue-980",
                        "headRefOid": f"{pr_view_calls:040x}",
                        "labels": [],
                    }
                ),
                "",
            )
        if sub == ["pr", "checks"]:
            return 0, json.dumps([{"name": "Python worker (pytest + ruff)", "bucket": "pass", "workflow": "CI"}]), ""
        if sub == ["pr", "review"]:
            return 0, "approved", ""
        if sub == ["pr", "merge"]:
            return 0, "merged", ""
        if sub in (["issue", "close"], ["issue", "edit"], ["issue", "comment"], ["label", "create"]):
            return 0, "", ""
        raise AssertionError(f"Unexpected command: {argv}")

    monkeypatch.setattr(dr, "_create_isolated_worktree", lambda *_a, **_kw: None)
    monkeypatch.setattr(dr, "_remove_worktree", lambda *_a, **_kw: None)
    monkeypatch.setattr(dr, "_apply_deterministic_issue_update", fake_apply)
    monkeypatch.setattr(dr, "capture_snapshot", fake_snapshot)
    monkeypatch.setattr(dr, "run_command", fake_cmd)

    res_ok = dr._evaluate_and_resolve_single_issue(
        repo,
        980,
        tmp_path,
        [],
        dry_run=False,
        use_ai=False,
        merge_lock=merge_lock,
        gh_env={},
    )
    assert res_ok.action == "merged"
    assert res_ok.merged is True
    assert res_ok.closed is True
    assert res_ok.details["created_pr"] == 981
    assert res_ok.details["conflict_rebuilds"] == 1
    assert all(locked is False for locked in snapshot_lock_states)
    assert ["git", "push", "origin", "--delete", "fix/dependabot-issue-980"] in git_calls
    assert ["git", "push", "-u", "origin", "fix/dependabot-issue-980"] in git_calls
    assert [
        "git",
        "-c",
        "remote.origin.fetch=+refs/heads/*:refs/remotes/origin/*",
        "push",
        "--force-with-lease",
        "-u",
        "origin",
        "fix/dependabot-issue-980",
    ] in git_calls
    assert any(c[:4] == ["gh", "issue", "close", "980"] for c in gh_calls)
    assert ["gh", "issue", "edit", "980", "--repo", repo, "--remove-label", "needs-human-review"] in gh_calls

    # 2) Persistent conflicts stop after at most 2 rebuilds and block the issue
    git_calls.clear()
    gh_calls.clear()
    pr_view_calls = 0

    def fake_always_dirty(cmd, cwd=None, *, timeout=30.0, env=None):
        argv = list(cmd)
        if argv[0] == "git":
            git_calls.append(argv)
            if argv[1:] == ["diff", "--name-only"]:
                return 0, "worker/pyproject.toml", ""
            if argv[1:] in (["diff", "--cached", "--name-only"], ["ls-files", "--others", "--exclude-standard"]):
                return 0, "", ""
            return 0, "", ""
        gh_calls.append(argv)
        sub = argv[1:3]
        if argv[:2] == ["gh", "api"] and "/issues/980" in argv[-1]:
            return 0, json.dumps(issue_meta), ""
        if sub == ["pr", "create"]:
            return 0, "https://github.com/pmgraham/datagrunt-studio/pull/982", ""
        if sub == ["pr", "view"]:
            return (
                0,
                json.dumps(
                    {
                        "state": "OPEN",
                        "mergeStateStatus": "DIRTY",
                        "headRefName": "fix/dependabot-issue-980",
                        "headRefOid": "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee",
                        "labels": [],
                    }
                ),
                "",
            )
        if sub in (["issue", "comment"], ["issue", "edit"], ["label", "create"]):
            return 0, "", ""
        raise AssertionError(f"Unexpected command: {argv}")

    monkeypatch.setattr(dr, "run_command", fake_always_dirty)
    res_blocked = dr._evaluate_and_resolve_single_issue(
        repo,
        980,
        tmp_path,
        [],
        dry_run=False,
        use_ai=False,
        merge_lock=threading.Lock(),
        gh_env={},
    )
    assert res_blocked.action == "blocked"
    assert res_blocked.merged is False
    assert res_blocked.closed is False
    assert res_blocked.details["conflict_rebuilds"] == 2
    force_pushes = [
        c
        for c in git_calls
        if c
        == [
            "git",
            "-c",
            "remote.origin.fetch=+refs/heads/*:refs/remotes/origin/*",
            "push",
            "--force-with-lease",
            "-u",
            "origin",
            "fix/dependabot-issue-980",
        ]
    ]
    assert len(force_pushes) == 2
    assert any(c[:4] == ["gh", "issue", "comment", "980"] for c in gh_calls)
    assert any(c[:4] == ["gh", "issue", "edit", "980"] and "--add-label" in c for c in gh_calls)


def test_real_git_repo_existing_issue_pr_conflict_rebuilds_and_merges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    origin_dir = tmp_path / "origin.git"
    origin_dir.mkdir()
    assert dr.run_command(["git", "init", "--bare", "-b", "main"], cwd=origin_dir)[0] == 0

    seed_dir = tmp_path / "seed"
    seed_dir.mkdir()
    _init_real_git_repo(seed_dir)
    assert dr.run_command(["git", "remote", "add", "origin", str(origin_dir)], cwd=seed_dir)[0] == 0
    assert dr.run_command(["git", "push", "-u", "origin", "main"], cwd=seed_dir)[0] == 0

    # Create existing fix/dependabot-issue-990 branch editing go.mod
    assert dr.run_command(["git", "checkout", "-b", "fix/dependabot-issue-990"], cwd=seed_dir)[0] == 0
    (seed_dir / "go.mod").write_text("module example.com/app\n\ngo 1.22.0\n// old issue branch\n", encoding="utf-8")
    assert dr.run_command(["git", "add", "go.mod"], cwd=seed_dir)[0] == 0
    assert dr.run_command(["git", "commit", "-m", "old issue fix"], cwd=seed_dir)[0] == 0
    _, old_head_sha, _ = dr.run_command(["git", "rev-parse", "HEAD"], cwd=seed_dir)
    assert dr.run_command(["git", "push", "-u", "origin", "fix/dependabot-issue-990"], cwd=seed_dir)[0] == 0
    assert dr.run_command(["git", "push", "origin", "HEAD:refs/pull/991/head"], cwd=seed_dir)[0] == 0

    # Advance origin/main with a conflicting edit to go.mod
    assert dr.run_command(["git", "checkout", "main"], cwd=seed_dir)[0] == 0
    (seed_dir / "go.mod").write_text("module example.com/app\n\ngo 1.23.0\n// merged other PR\n", encoding="utf-8")
    assert dr.run_command(["git", "add", "go.mod"], cwd=seed_dir)[0] == 0
    assert dr.run_command(["git", "commit", "-m", "conflicting main update"], cwd=seed_dir)[0] == 0
    _, new_main_sha, _ = dr.run_command(["git", "rev-parse", "HEAD"], cwd=seed_dir)
    assert dr.run_command(["git", "push", "origin", "main"], cwd=seed_dir)[0] == 0

    # Clone local_repo before fetch (single-branch-style local clone)
    local_repo = tmp_path / "local"
    assert (
        dr.run_command(
            ["git", "clone", "--single-branch", "-b", "main", str(origin_dir), str(local_repo)], cwd=tmp_path
        )[0]
        == 0
    )

    issue_meta = {
        "number": 990,
        "title": "Bump github.com/pkg/errors from v0.9.0 to v0.9.1",
        "body": "Security update",
        "author": {"login": "dependabot[bot]"},
        "authorAssociation": "NONE",
        "labels": [],
        "state": "OPEN",
    }
    pr_meta = {
        "number": 991,
        "title": "fix(deps): resolve #990 (github.com/pkg/errors v0.9.1)",
        "body": "Closes #990",
        "author": {"login": "github-actions[bot]"},
        "isDraft": False,
        "isCrossRepository": False,
        "headRepositoryOwner": {"login": "pmgraham"},
        "baseRefName": "main",
        "headRefName": "fix/dependabot-issue-990",
        "headRefOid": old_head_sha,
        "mergeStateStatus": "DIRTY",
        "mergeable": "CONFLICTING",
        "files": [{"path": "go.mod"}],
        "labels": [],
        "state": "OPEN",
        "url": "https://github.com/pmgraham/datagrunt-studio/pull/991",
    }
    candidate_prs = [
        {
            "number": 991,
            "title": pr_meta["title"],
            "body": pr_meta["body"],
            "author": {"login": "github-actions[bot]"},
            "state": "OPEN",
            "url": pr_meta["url"],
            "headRefName": "fix/dependabot-issue-990",
            "isCrossRepository": False,
            "headRepositoryOwner": {"login": "pmgraham"},
        }
    ]

    real_run_command = dr.run_command
    gh_calls: list[list[str]] = []
    git_calls: list[list[str]] = []
    snapshot_commits: list[tuple[str, str]] = []

    def fake_apply(wt_path: Path, update, *, repo: str, gh_env):
        (wt_path / "go.mod").write_text(
            "module example.com/app\n\ngo 1.23.0\n// merged other PR\nrequire github.com/pkg/errors v0.9.1\n",
            encoding="utf-8",
        )
        return True, "Updated gomod dependency github.com/pkg/errors@v0.9.1"

    def fake_snapshot(wt_path: Path, label: str, *, run_smoke: bool = True):
        rc, sha, _ = real_run_command(["git", "rev-parse", "HEAD"], cwd=wt_path)
        assert rc == 0
        snapshot_commits.append((label, sha))
        return _make_snapshot(label=label, commit_sha=sha)

    def fake_cmd(cmd, cwd=None, *, timeout=30.0, env=None):
        argv = list(cmd)
        if argv[0] == "git":
            git_calls.append(argv)
            return real_run_command(argv, cwd=cwd, timeout=timeout, env=env)
        gh_calls.append(argv)
        sub = argv[1:3]
        if argv[:2] == ["gh", "api"] and "/issues/990" in argv[-1]:
            return 0, json.dumps(issue_meta), ""
        if sub == ["pr", "view"]:
            # After force-push, origin/fix/dependabot-issue-990 has advanced beyond old_head_sha -> CLEAN
            _, cur_sha, _ = real_run_command(
                ["git", "--git-dir", str(origin_dir), "rev-parse", "fix/dependabot-issue-990"]
            )
            cur_meta = dict(pr_meta)
            if cur_sha != old_head_sha:
                cur_meta["headRefOid"] = cur_sha
                cur_meta["mergeStateStatus"] = "CLEAN"
                cur_meta["mergeable"] = "MERGEABLE"
            return 0, json.dumps(cur_meta), ""
        if sub == ["pr", "checks"]:
            return (
                0,
                json.dumps([{"name": "Go web app (vet + test -race + smoke)", "bucket": "pass", "workflow": "CI"}]),
                "",
            )
        if sub == ["pr", "review"]:
            return 0, "approved", ""
        if sub == ["pr", "merge"]:
            return 0, "merged", ""
        if sub == ["issue", "close"]:
            return 0, "", ""
        raise AssertionError(f"Unexpected command: {argv}")

    monkeypatch.setattr(dr, "_apply_deterministic_issue_update", fake_apply)
    monkeypatch.setattr(dr, "capture_snapshot", fake_snapshot)
    monkeypatch.setattr(dr, "run_command", fake_cmd)

    res = dr._evaluate_and_resolve_single_issue(
        "pmgraham/datagrunt-studio",
        990,
        local_repo,
        candidate_prs,
        dry_run=False,
        use_ai=False,
        merge_lock=threading.Lock(),
        gh_env={},
    )
    assert res.action == "merged"
    assert res.merged is True
    assert res.closed is True
    assert res.details["linked_pr"] == 991
    assert res.details["conflict_rebuilds"] == 1
    assert set(snapshot_commits) == {("before", new_main_sha), ("after", new_main_sha)}
    assert [
        "git",
        "-c",
        "remote.origin.fetch=+refs/heads/*:refs/remotes/origin/*",
        "push",
        "--force-with-lease",
        "-u",
        "origin",
        "fix/dependabot-issue-990",
    ] in git_calls
    # Must NOT post @dependabot rebase or block comments on the PR during rebuild recovery
    assert not any(c[:3] == ["gh", "pr", "comment"] for c in gh_calls)
    assert not any(c[:3] == ["gh", "pr", "edit"] for c in gh_calls)
    assert any(c[:4] == ["gh", "issue", "close", "990"] for c in gh_calls)

    # Verify rebuilt remote branch is parented on new_main_sha
    _, rebuilt_parent, _ = real_run_command(
        ["git", "--git-dir", str(origin_dir), "rev-parse", "fix/dependabot-issue-990^"]
    )
    assert rebuilt_parent == new_main_sha


def test_python_extras_normalization_in_ecosystem_inference_and_uv_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert dr._strip_py_extras("datagrunt[pdf,rationalize]") == "datagrunt"
    assert dr._strip_py_extras("fastapi") == "fastapi"
    assert dr._strip_py_extras("  python_multipart [standard]  ") == "python_multipart"

    worker_dir = tmp_path / "worker"
    worker_dir.mkdir()
    pyproject = worker_dir / "pyproject.toml"
    pyproject.write_text(
        '[project]\nname = "w"\ndependencies = [\n'
        '    "datagrunt[pdf,rationalize]>=0.1.0,<1.0",\n'
        '    "my-lib>=1.0.0",\n'
        "]\n",
        encoding="utf-8",
    )

    assert dr._infer_ecosystem_from_repo(tmp_path, "datagrunt[pdf,rationalize]") == "uv"
    assert dr._infer_ecosystem_from_repo(tmp_path, "my_lib[extra]") == "uv"

    monkeypatch.setattr(dr.shutil, "which", lambda name: f"/usr/bin/{name}")
    uv_cmds: list[list[str]] = []

    def fake_uv_run(cmd, cwd=None, *, timeout=30.0, env=None):
        uv_cmds.append(list(cmd))
        return 0, "synced", ""

    monkeypatch.setattr(dr, "run_command", fake_uv_run)

    ok, msg = dr._apply_deterministic_issue_update(
        tmp_path,
        dr.DependencyUpdate("datagrunt[pdf,rationalize]", "0.1.0", "0.2.0", "uv", "minor"),
        repo="pmgraham/datagrunt-studio",
        gh_env={},
    )
    assert ok is True
    assert "datagrunt" in msg
    updated_toml = pyproject.read_text(encoding="utf-8")
    assert '"datagrunt[pdf,rationalize]>=0.2.0,<1.0"' in updated_toml
    assert uv_cmds == [["/usr/bin/uv", "sync", "--upgrade-package", "datagrunt", "--extra", "dev"]]


def test_parse_dependency_update_unicode_and_ascii_arrows() -> None:
    unicode_from_to = dr.parse_dependency_update(
        "Bump datagrunt[pdf,rationalize] from 0.1.0 → 0.2.0 in /worker",
        "",
        ["worker/pyproject.toml"],
    )
    assert unicode_from_to == dr.DependencyUpdate(
        package="datagrunt[pdf,rationalize]",
        from_version="0.1.0",
        to_version="0.2.0",
        ecosystem="uv",
        bump_type="minor",
    )

    unicode_to_only = dr.parse_dependency_update(
        "Update fastapi → 0.116.0 in /worker",
        "",
        ["worker/pyproject.toml"],
    )
    assert unicode_to_only.package == "fastapi"
    assert unicode_to_only.to_version == "0.116.0"
    assert unicode_to_only.ecosystem == "uv"

    ascii_from_to = dr.parse_dependency_update(
        "Upgrade actions/checkout from v4 -> v5",
        "",
        [".github/workflows/ci.yml"],
    )
    assert ascii_from_to.package == "actions/checkout"
    assert ascii_from_to.from_version == "v4"
    assert ascii_from_to.to_version == "v5"
    assert ascii_from_to.bump_type == "major"

    body_unicode = dr.parse_dependency_update(
        "Security advisory",
        "Upgrades duckdb from 1.0.0 → 2.0.0.",
        ["worker/pyproject.toml"],
    )
    assert body_unicode.package == "duckdb"
    assert body_unicode.from_version == "1.0.0"
    assert body_unicode.to_version == "2.0.0"
    assert body_unicode.bump_type == "major"


def test_compare_before_after_snapshots_fails_closed_on_before_errors() -> None:
    before_with_errors = _make_snapshot(
        label="before",
        errors=("go test failed to compile", "pytest timed out"),
    )
    after_clean = _make_snapshot(label="after")

    report = dr.compare_before_after_snapshots(before_with_errors, after_clean)
    assert report.has_functional_loss is True
    assert any(
        "Before-snapshot recorded execution errors: go test failed to compile; pytest timed out" in reason
        for reason in report.reasons
    )


def test_rebuild_and_retry_issue_pr_merge_waits_for_head_ref_oid_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = "pmgraham/datagrunt-studio"
    old_oid = "1111111111111111111111111111111111111111"
    pushed_sha = "2222222222222222222222222222222222222222"
    issue_meta = {
        "number": 995,
        "title": "Bump fastapi from 0.115.0 to 0.116.0 in /worker",
        "body": "Update fastapi",
        "author": {"login": "dependabot[bot]"},
        "labels": [],
        "state": "OPEN",
    }
    update = dr.DependencyUpdate("fastapi", "0.115.0", "0.116.0", "uv", "minor")

    clock = {"now": 0.0}
    sleeps: list[float] = []

    def fake_sleep(sec: float) -> None:
        sleeps.append(sec)
        clock["now"] += sec

    monkeypatch.setattr(dr.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(dr.time, "sleep", fake_sleep)
    monkeypatch.setattr(dr, "_create_isolated_worktree", lambda *_a, **_kw: None)
    monkeypatch.setattr(dr, "_remove_worktree", lambda *_a, **_kw: None)
    monkeypatch.setattr(dr, "_apply_deterministic_issue_update", lambda *_a, **_kw: (True, "Updated uv"))
    monkeypatch.setattr(dr, "_get_worktree_changed_files", lambda _wt: ["worker/pyproject.toml"])
    monkeypatch.setattr(dr, "capture_snapshot", lambda _wt, label, run_smoke=True: _make_snapshot(label=label))
    monkeypatch.setattr(
        dr,
        "detect_breaking_changes",
        lambda *_a, **_kw: dr.BreakingChangeReport(False, "high", (), (), False, None),
    )

    pr_view_calls = 0
    seen_approve_metas: list[dict[str, object]] = []
    real_approve = dr._approve_and_merge_pr

    def spy_approve(
        repo_arg: str,
        pr_num_arg: int,
        pr_meta_arg: dict[str, object],
        audit_body_arg: str,
        *,
        gh_env,
        expect_checks: bool = False,
        head_branch: str | None = None,
        max_attempts: int = 20,
        max_total_seconds: float = 1500.0,
    ):
        seen_approve_metas.append(dict(pr_meta_arg))
        return real_approve(
            repo_arg,
            pr_num_arg,
            pr_meta_arg,
            audit_body_arg,
            gh_env=gh_env,
            expect_checks=expect_checks,
            head_branch=head_branch,
            max_attempts=max_attempts,
            max_total_seconds=max_total_seconds,
        )

    monkeypatch.setattr(dr, "_approve_and_merge_pr", spy_approve)

    def fake_cmd(cmd, cwd=None, *, timeout=30.0, env=None):
        nonlocal pr_view_calls
        argv = list(cmd)
        if argv[0] == "git":
            if argv[1:3] == ["rev-parse", "FETCH_HEAD"]:
                return 0, "0000000000000000000000000000000000000000", ""
            if argv[1:3] == ["rev-parse", "HEAD"]:
                return 0, pushed_sha, ""
            return 0, "", ""
        sub = argv[1:3]
        if sub == ["pr", "view"]:
            pr_view_calls += 1
            if pr_view_calls == 1:
                # Stale GitHub view immediately after force-with-lease
                return (
                    0,
                    json.dumps(
                        {
                            "state": "OPEN",
                            "mergeStateStatus": "DIRTY",
                            "headRefName": "fix/dependabot-issue-995",
                            "headRefOid": old_oid,
                            "labels": [],
                        }
                    ),
                    "",
                )
            if pr_view_calls == 2:
                # headRefOid updated, mergeability still computing
                return (
                    0,
                    json.dumps(
                        {
                            "state": "OPEN",
                            "mergeStateStatus": "UNKNOWN",
                            "headRefName": "fix/dependabot-issue-995",
                            "headRefOid": pushed_sha,
                            "labels": [],
                        }
                    ),
                    "",
                )
            return (
                0,
                json.dumps(
                    {
                        "state": "OPEN",
                        "mergeStateStatus": "CLEAN",
                        "headRefName": "fix/dependabot-issue-995",
                        "headRefOid": pushed_sha,
                        "labels": [],
                    }
                ),
                "",
            )
        if sub == ["pr", "checks"]:
            return (
                0,
                json.dumps([{"name": "Python worker (pytest + ruff)", "bucket": "pass", "workflow": "CI"}]),
                "",
            )
        if sub == ["pr", "review"]:
            return 0, "approved", ""
        if sub == ["pr", "merge"]:
            return 0, "merged", ""
        if sub == ["issue", "close"]:
            return 0, "", ""
        raise AssertionError(f"Unexpected command: {argv}")

    monkeypatch.setattr(dr, "run_command", fake_cmd)

    res = dr._rebuild_and_retry_issue_pr_merge(
        repo,
        995,
        996,
        tmp_path,
        "fix/dependabot-issue-995",
        update,
        issue_meta,
        "Update fastapi",
        use_ai=False,
        merge_lock=threading.Lock(),
        gh_env={},
        is_existing_pr=False,
    )
    assert res.action == "merged"
    assert res.merged is True
    assert res.closed is True
    assert res.details["conflict_rebuilds"] == 1
    assert pr_view_calls == 3
    assert sleeps == [2.0, 2.0]
    assert len(seen_approve_metas) == 1
    assert seen_approve_metas[0]["headRefOid"] == pushed_sha
    assert seen_approve_metas[0]["mergeStateStatus"] == "CLEAN"


def test_behind_update_branch_workflows_permission_falls_back_to_dependabot_rebase(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = "pmgraham/datagrunt-studio"
    head_oid = "abababababababababababababababababababab"
    dependabot_pr_meta = {
        "author": {"login": "dependabot[bot]"},
        "isDraft": False,
        "isCrossRepository": False,
        "headRepositoryOwner": {"login": "pmgraham"},
        "state": "OPEN",
        "mergeStateStatus": "BEHIND",
        "headRefName": "dependabot/github_actions/actions/checkout-5",
        "headRefOid": head_oid,
    }

    calls: list[list[str]] = []

    def fake_workflows_perm(cmd, cwd=None, *, timeout=30.0, env=None):
        argv = list(cmd)
        calls.append(argv)
        sub = argv[1:3]
        if sub == ["pr", "update-branch"]:
            return (
                1,
                "",
                "GraphQL: refusing to allow a GitHub App to create or update workflow "
                "`.github/workflows/ci.yml` without `workflows` permission (updatePullRequestBranch)",
            )
        if argv[:2] == ["gh", "api"] and "/comments" in argv[-1]:
            return 0, json.dumps([[]]), ""
        if sub == ["pr", "comment"]:
            return 0, "", ""
        raise AssertionError(f"Unexpected command: {argv}")

    monkeypatch.setattr(dr, "run_command", fake_workflows_perm)
    res_dep = dr._approve_and_merge_pr(repo, 910, dependabot_pr_meta, "audit", gh_env={})
    assert res_dep == (False, False, "Requested @dependabot rebase for merge conflict", "REBASED")
    comment_calls = [c for c in calls if c[:4] == ["gh", "pr", "comment", "910"]]
    assert len(comment_calls) == 1
    assert comment_calls[0][-1] == f"@dependabot rebase\n\n<!-- dependabot-auto-resolve-rebase:{head_oid} -->"

    # Non-Dependabot / issue-fix PR hitting workflow permission error returns Failed to update BEHIND branch
    non_dep_pr_meta = {
        "author": {"login": "github-actions[bot]"},
        "isDraft": False,
        "isCrossRepository": False,
        "headRepositoryOwner": {"login": "pmgraham"},
        "state": "OPEN",
        "mergeStateStatus": "BEHIND",
        "headRefName": "fix/dependabot-issue-911",
        "headRefOid": head_oid,
    }
    calls.clear()

    def fake_non_dep_workflows_perm(cmd, cwd=None, *, timeout=30.0, env=None):
        argv = list(cmd)
        calls.append(argv)
        sub = argv[1:3]
        if sub == ["pr", "update-branch"]:
            return 1, "", "Cannot update workflow file due to missing workflow permission"
        if sub == ["pr", "view"]:
            return 0, json.dumps({"state": "OPEN"}), ""
        raise AssertionError(f"Unexpected command: {argv}")

    monkeypatch.setattr(dr, "run_command", fake_non_dep_workflows_perm)
    res_non_dep = dr._approve_and_merge_pr(repo, 911, non_dep_pr_meta, "audit", gh_env={})
    assert res_non_dep == (
        False,
        False,
        None,
        "Failed to update BEHIND branch: Cannot update workflow file due to missing workflow permission",
    )
    assert not any(c[:3] == ["gh", "pr", "comment"] for c in calls)


def test_approve_and_merge_pr_recovers_from_stale_failing_ci_after_behind_update_branch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = "pmgraham/datagrunt-studio"
    old_oid = "1111111111111111111111111111111111111111"
    new_oid = "2222222222222222222222222222222222222222"
    head_branch = "dependabot/go_modules/foo-1.0.2"

    clock = {"now": 0.0}
    sleeps: list[float] = []

    def fake_sleep(sec: float) -> None:
        sleeps.append(sec)
        clock["now"] += sec

    monkeypatch.setattr(dr.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(dr.time, "sleep", fake_sleep)

    real_wait = dr._wait_for_pr_checks_with_dispatch
    observed_wait_calls: list[tuple[bool, bool, str]] = []

    def spy_wait(
        repo_arg,
        pr_num_arg,
        *,
        gh_env,
        expect_checks=False,
        allow_fail_dispatch=True,
        force_ci_dispatch=False,
        head_oid="",
        **kwargs,
    ):
        observed_wait_calls.append((expect_checks, force_ci_dispatch, head_oid))
        return real_wait(
            repo_arg,
            pr_num_arg,
            gh_env=gh_env,
            expect_checks=expect_checks,
            allow_fail_dispatch=allow_fail_dispatch,
            force_ci_dispatch=force_ci_dispatch,
            head_oid=head_oid,
            **kwargs,
        )

    monkeypatch.setattr(dr, "_wait_for_pr_checks_with_dispatch", spy_wait)

    pr_meta = {
        "state": "OPEN",
        "mergeStateStatus": "BEHIND",
        "headRefName": head_branch,
        "headRefOid": old_oid,
    }
    saw_commands: list[list[str]] = []

    def fake_stale_after_update(cmd, cwd=None, *, timeout=30.0, env=None):
        argv = list(cmd)
        saw_commands.append(argv)
        sub = argv[1:3]
        if sub == ["pr", "update-branch"]:
            return 0, "updated", ""
        if sub == ["pr", "view"]:
            if "--json" in argv and argv[argv.index("--json") + 1] == "headRefOid":
                return 0, json.dumps({"headRefOid": new_oid}), ""
            return (
                0,
                json.dumps(
                    {
                        "state": "OPEN",
                        "mergeStateStatus": "CLEAN",
                        "mergeable": "MERGEABLE",
                        "headRefName": head_branch,
                        "headRefOid": new_oid,
                    }
                ),
                "",
            )
        if sub == ["pr", "checks"]:
            # Stale failure from pre-update commit
            return 0, json.dumps([{"name": "ci", "state": "FAILURE", "bucket": "fail"}]), ""
        if sub == ["workflow", "run"]:
            return 0, "", ""
        if sub == ["run", "list"]:
            if "--json" in argv and argv[argv.index("--json") + 1] == "databaseId":
                return 0, json.dumps([{"databaseId": 800}]), ""
            return (
                0,
                json.dumps(
                    [
                        {
                            "databaseId": 801,
                            "headSha": new_oid,
                            "status": "completed",
                            "conclusion": "success",
                            "createdAt": "2026-12-22T14:00:00Z",
                        },
                        {
                            "databaseId": 800,
                            "headSha": old_oid,
                            "status": "completed",
                            "conclusion": "failure",
                            "createdAt": "2026-12-22T13:50:00Z",
                        },
                    ]
                ),
                "",
            )
        if sub == ["pr", "review"]:
            return 0, "approved", ""
        if sub == ["pr", "merge"]:
            return 0, "merged", ""
        raise AssertionError(f"Unexpected command: {argv}")

    monkeypatch.setattr(dr, "run_command", fake_stale_after_update)
    res = dr._approve_and_merge_pr(repo, 920, pr_meta, "audit", gh_env={}, expect_checks=False)
    assert res == (True, True, None, None)
    assert observed_wait_calls == [(True, False, new_oid), (True, True, new_oid)]
    assert 1.0 in sleeps
    assert [
        "gh",
        "workflow",
        "run",
        "ci.yml",
        "--repo",
        repo,
        "--ref",
        head_branch,
    ] in saw_commands


def test_issue_push_workflows_permission_blocks_gracefully(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = "pmgraham/datagrunt-studio"
    update = dr.DependencyUpdate("actions/checkout", "v4", "v5", "github-actions", "major")
    gh_calls: list[list[str]] = []
    push_error = (
        "! [remote rejected] fix/dependabot-issue-950 -> fix/dependabot-issue-950 "
        "(refusing to allow a GitHub App to create or update workflow `.github/workflows/ci.yml` "
        "without `workflows` permission)"
    )

    monkeypatch.setattr(dr, "_create_isolated_worktree", lambda *_a, **_kw: None)
    monkeypatch.setattr(dr, "_remove_worktree", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        dr, "_apply_deterministic_issue_update", lambda *_a, **_kw: (True, "Updated actions/checkout to v5")
    )
    monkeypatch.setattr(dr, "_get_worktree_changed_files", lambda _wt: [".github/workflows/ci.yml"])
    monkeypatch.setattr(dr, "capture_snapshot", lambda _wt, label, run_smoke=True: _make_snapshot(label=label))
    monkeypatch.setattr(
        dr,
        "detect_breaking_changes",
        lambda *_a, **_kw: dr.BreakingChangeReport(False, "high", (), (), False, None),
    )

    def fake_cmd(cmd, cwd=None, *, timeout=30.0, env=None):
        argv = list(cmd)
        if argv[0] == "git":
            if argv[:4] == ["git", "push", "-u", "origin"]:
                return 1, "", push_error
            if argv[:4] == ["git", "push", "origin", "--delete"]:
                return 1, "", "remote ref does not exist"
            return 0, "", ""
        gh_calls.append(argv)
        if argv[1:3] in (["issue", "comment"], ["issue", "edit"], ["label", "create"]):
            return 0, "", ""
        raise AssertionError(f"Unexpected command: {argv}")

    monkeypatch.setattr(dr, "run_command", fake_cmd)

    early_res, pr_body, pushed_sha = dr._build_verify_and_push_issue_branch(
        repo,
        950,
        tmp_path,
        "fix/dependabot-issue-950",
        update,
        "Bump actions/checkout from v4 to v5",
        dry_run=False,
        use_ai=False,
        gh_env={},
        force_push=False,
    )
    assert early_res is not None
    assert early_res.kind == "issue"
    assert early_res.number == 950
    assert early_res.action == "blocked"
    assert early_res.approved is False
    assert early_res.merged is False
    assert early_res.closed is False
    assert "workflows" in early_res.summary.lower()
    assert early_res.details["changed_files"] == [".github/workflows/ci.yml"]
    assert pr_body == ""
    assert pushed_sha == ""
    comment_calls = [c for c in gh_calls if c[:4] == ["gh", "issue", "comment", "950"]]
    assert len(comment_calls) == 1
    assert "workflows" in comment_calls[0][-1].lower()
    assert any(c[:4] == ["gh", "issue", "edit", "950"] and "--add-label" in c for c in gh_calls)

    # Non-workflow push failure still raises RuntimeError
    push_error = "fatal: could not read from remote repository"
    gh_calls.clear()
    with pytest.raises(RuntimeError, match="git push failed: fatal: could not read from remote repository"):
        dr._build_verify_and_push_issue_branch(
            repo,
            950,
            tmp_path,
            "fix/dependabot-issue-950",
            update,
            "Bump actions/checkout from v4 to v5",
            dry_run=False,
            use_ai=False,
            gh_env={},
            force_push=False,
        )
