"""Unit tests for the Antigravity Studio release-notes pipeline and deployment verifier."""

from __future__ import annotations

import asyncio
import importlib.util
import os
import re
import subprocess
import sys
import threading
import types
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent.parent / "scripts"
PUBLISH_SCRIPT = SCRIPTS_DIR / "ci" / "publish_release_notes.sh"


def _load_script(name: str):
    path = SCRIPTS_DIR / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


wf = _load_script("antigravity_workflow")
verifier = _load_script("verify_site_deploy")


def test_validate_git_ref_and_short_sha() -> None:
    assert wf.validate_git_ref("HEAD~1") == "HEAD~1"
    assert wf.validate_short_sha("F4063FC999") == "f4063fc"
    with pytest.raises(ValueError):
        wf.validate_git_ref("--exec=bad")
    with pytest.raises(ValueError):
        wf.validate_git_ref("a..b")
    with pytest.raises(ValueError):
        wf.validate_short_sha("not-hex!")


def test_build_system_instructions_includes_required_tags_and_prefix(tmp_path: Path) -> None:
    site = tmp_path / "datagrunt-site"
    now = datetime(2026, 12, 9, 16, 50, tzinfo=timezone.utc)
    instructions = wf.build_system_instructions("f4063fc", tmp_path, site, now=now)
    assert "datagrunt-studio-f4063fc-" in instructions
    assert '"datagrunt-studio"' in instructions
    assert '"release-notes"' in instructions
    assert "content/blog/2026/december" in instructions


def test_validate_site_changes_enforces_tags_filename_and_links(tmp_path: Path) -> None:
    site = tmp_path / "datagrunt-site"
    blog_month = site / "content" / "blog" / "2026" / "december"
    blog_month.mkdir(parents=True)
    before = wf._snapshot_markdown_files(site / "content")

    valid_post = blog_month / "datagrunt-studio-f4063fc-smooth-filter.md"
    valid_post.write_text(
        """---
title: "Datagrunt Studio: Smooth Live Row Filtering"
date: 2026-12-09T16:50:00+00:00
draft: false
author: "Martin Graham"
author_email: "datagrunt@datagrunt.io"
description: "Fixes focus loss when filtering rows in the results table."
tags: ["datagrunt-studio", "release-notes", "htmx", "ui"]
---

Fixed live filtering in commit `f4063fc`. See [GitHub](https://github.com/pmgraham/datagrunt-studio).
""",
        encoding="utf-8",
    )
    changed = wf.validate_site_changes(site_dir=site, short_sha="f4063fc", before_snapshot=before)
    assert changed == [valid_post.resolve()]

    # Missing required tag must fail loudly
    valid_post.write_text(
        valid_post.read_text(encoding="utf-8").replace('"release-notes", ', ""),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="missing required tag"):
        wf.validate_site_changes(site_dir=site, short_sha="f4063fc", before_snapshot=before)

    # Forbidden file:// link must fail loudly
    valid_post.write_text(
        """---
title: "Datagrunt Studio: Bad Link"
date: 2026-12-09T16:50:00+00:00
draft: false
tags: ["datagrunt-studio", "release-notes"]
---

Broken link: [local](file:///etc/passwd)
""",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="file://"):
        wf.validate_site_changes(site_dir=site, short_sha="f4063fc", before_snapshot=before)


def test_verify_site_deploy_resolves_and_probes_loopback(tmp_path: Path) -> None:
    site = tmp_path / "datagrunt-site"
    blog_month = site / "content" / "blog" / "2026" / "december"
    blog_month.mkdir(parents=True)
    post = blog_month / "datagrunt-studio-f4063fc-smooth-filter.md"
    post.write_text("# Datagrunt Studio\n", encoding="utf-8")

    live_url = verifier.resolve_post_url(site, "f4063fc")
    assert live_url == "https://www.datagrunt.io/blog/2026/december/datagrunt-studio-f4063fc-smooth-filter/"

    with pytest.raises(ValueError, match="Disallowed base_url"):
        verifier.resolve_post_url(site, "f4063fc", base_url="https://evil.example.com")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            body = b"<html><body><h1>Datagrunt Studio</h1><p>f4063fc</p></body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):  # noqa: A002
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        verifier.verify_or_heal_deploy(
            site_dir=site,
            short_sha="f4063fc",
            base_url=f"http://127.0.0.1:{port}",
            max_polls=1,
            poll_interval_seconds=0.1,
            max_retriggers=0,
        )
    finally:
        server.shutdown()
        server.server_close()


def test_model_chain_and_fallback_from_helium_to_neon(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    assert wf.resolve_model_chain("") == ("gemini-helium", "gemini-4-neon")
    assert wf.resolve_model_chain("gemini-helium, gemini-4-neon") == ("gemini-helium", "gemini-4-neon")
    assert wf.is_retryable_model_error(RuntimeError("Error 429 RESOURCE_EXHAUSTED"))
    assert wf.is_retryable_model_error(RuntimeError("Error 503 UNAVAILABLE high demand"))
    assert not wf.is_retryable_model_error(RuntimeError("Error 400 Invalid argument"))

    repo_dir = tmp_path / "datagrunt-studio"
    repo_dir.mkdir()
    site_dir = tmp_path / "datagrunt-site"
    monkeypatch.setenv("DATAGRUNT_SITE_DIR", str(site_dir))

    attempted: list[str] = []

    async def fake_chat(model_name: str, **_kwargs) -> str:
        attempted.append(model_name)
        if model_name == "gemini-helium":
            raise RuntimeError("Error 429: Quota exceeded, Status: RESOURCE_EXHAUSTED")
        return "conv-neon-123"

    monkeypatch.setattr(wf, "_chat_with_model", fake_chat)

    used = asyncio.run(wf.run_agent("bd5fece", "bd5fece feat", "1 file", "diff", repo_dir))
    assert attempted == ["gemini-helium", "gemini-4-neon"]
    assert used == "gemini-4-neon"
    assert (repo_dir / ".antigravity_latest_session").read_text(encoding="utf-8") == "conv-neon-123"


def test_run_agent_scrubs_site_token_and_git_auth_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo_dir = tmp_path / "datagrunt-studio"
    repo_dir.mkdir()
    site_dir = tmp_path / "datagrunt-site"
    monkeypatch.setenv("DATAGRUNT_SITE_DIR", str(site_dir))
    monkeypatch.setenv("SITE_TOKEN", "ghs_super_secret_token")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_other_token")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "AUTHORIZATION: basic secret")

    seen_env: dict[str, str | None] = {}

    async def fake_chat(model_name: str, **_kwargs) -> str:
        seen_env["SITE_TOKEN"] = os.environ.get("SITE_TOKEN")
        seen_env["GITHUB_TOKEN"] = os.environ.get("GITHUB_TOKEN")
        seen_env["GIT_CONFIG_VALUE_0"] = os.environ.get("GIT_CONFIG_VALUE_0")
        return "conv-clean-1"

    monkeypatch.setattr(wf, "_chat_with_model", fake_chat)

    asyncio.run(wf.run_agent("bd5fece", "bd5fece feat", "1 file", "diff", repo_dir))
    assert seen_env == {"SITE_TOKEN": None, "GITHUB_TOKEN": None, "GIT_CONFIG_VALUE_0": None}
    assert "SITE_TOKEN" not in os.environ


def test_build_agent_policies_restricts_writes_to_content_and_denies_shell(tmp_path: Path) -> None:
    repo_dir = tmp_path / "datagrunt-studio"
    site_dir = tmp_path / "datagrunt-site"
    (repo_dir / ".git").mkdir(parents=True)
    (site_dir / "content" / "blog").mkdir(parents=True)
    (site_dir / "content" / "docs" / "studio").mkdir(parents=True)
    (site_dir / ".github" / "workflows").mkdir(parents=True)

    outside_file = tmp_path / "outside.txt"
    outside_file.write_text("secret", encoding="utf-8")
    escape_link = site_dir / "content" / "escape.md"
    escape_link.symlink_to(outside_file)

    calls: list[tuple[str, dict[str, object]]] = []

    class FakePolicyModule:
        @staticmethod
        def allow_all():
            raise AssertionError("policy.allow_all() must never be called")

        @staticmethod
        def deny_all():
            rule = ("deny_all", {"tool": "*"})
            calls.append(rule)
            return rule

        @staticmethod
        def deny(tool: str, **kwargs):
            rule = ("deny", {"tool": tool, **kwargs})
            calls.append(rule)
            return rule

        @staticmethod
        def allow(tool: str, **kwargs):
            rule = ("allow", {"tool": tool, **kwargs})
            calls.append(rule)
            return rule

        @staticmethod
        def workspace_only(workspaces):
            rule = ("workspace_only", {"workspaces": list(workspaces)})
            calls.append(rule)
            return [rule]

    policies = wf.build_agent_policies(repo_dir=repo_dir, site_dir=site_dir, policy_module=FakePolicyModule)
    assert any(kind == "deny_all" for kind, _ in policies)
    assert any(kind == "deny" and meta["tool"] == "run_command" for kind, meta in policies)
    assert any(
        kind == "workspace_only" and meta["workspaces"] == [repo_dir.resolve(), site_dir.resolve()]
        for kind, meta in policies
    )

    by_tool = {meta["tool"]: meta for kind, meta in policies if kind == "allow"}
    assert "run_command" not in by_tool
    assert "*" not in by_tool

    create_pred = by_tool["create_file"]["when"]
    edit_pred = by_tool["edit_file"]["when"]
    view_pred = by_tool["view_file"]["when"]

    # Allowed writes strictly under site_dir/content
    assert create_pred({"file_path": str(site_dir / "content" / "blog" / "post.md")})
    assert edit_pred({"TargetFile": str(site_dir / "content" / "docs" / "studio" / "index.md")})
    assert edit_pred({"path": f"file://{site_dir / 'content' / 'blog' / 'post.md'}"})

    # Denied writes outside content/, traversal, symlinks, missing args, sensitive names
    assert not create_pred({"file_path": str(site_dir / ".github" / "workflows" / "pwn.yml")})
    assert not create_pred({"file_path": str(site_dir / "hugo.toml")})
    assert not create_pred({"file_path": str(repo_dir / "cmd" / "studio" / "main.go")})
    assert not create_pred({"file_path": str(site_dir / "content" / ".." / "hugo.toml")})
    assert not create_pred({"file_path": str(escape_link)})
    assert not create_pred({"file_path": str(site_dir / "content")})
    assert not create_pred({"file_path": str(site_dir / "content" / ".env")})
    assert not create_pred({})

    # Allowed reads in repo_dir and site_dir/content (including .env.example)
    assert view_pred({"file_path": str(repo_dir / "README.md")})
    assert view_pred({"file_path": str(repo_dir / ".env.example")})
    assert view_pred({"file_path": str(site_dir / "content" / "docs" / "studio" / "index.md")})

    # Denied reads for credentials, .git internals, and paths outside workspaces
    assert not view_pred({"file_path": str(repo_dir / ".env")})
    assert not view_pred({"file_path": str(repo_dir / ".env.local")})
    assert not view_pred({"file_path": str(repo_dir / ".git" / "config")})
    assert not view_pred({"file_path": str(repo_dir / "providers.json")})
    assert not view_pred({"file_path": str(repo_dir / "providers.env")})
    assert not view_pred({"file_path": str(repo_dir / "private.key")})
    assert not view_pred({"file_path": str(site_dir / "hugo.toml")})
    assert not view_pred({"file_path": "/etc/passwd"})
    assert not view_pred({"file_path": str(escape_link)})


def test_chat_with_model_disables_shell_tool_and_uses_narrow_policies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_dir = tmp_path / "datagrunt-studio"
    site_dir = tmp_path / "datagrunt-site"
    repo_dir.mkdir()
    (site_dir / "content").mkdir(parents=True)

    captured_config: dict[str, object] = {}

    class FakeBuiltinTools:
        VIEW_FILE = "view_file"
        CREATE_FILE = "create_file"
        EDIT_FILE = "edit_file"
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
        conversation_id = "conv-hardened-1"

        def __init__(self, config):
            self.config = config

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def chat(self, prompt: str):
            async def _gen():
                yield "ok"

            return _gen()

    fake_policy = types.ModuleType("google.antigravity.hooks.policy")
    fake_policy.deny_all = lambda: ("deny_all",)
    fake_policy.deny = lambda tool, **kw: ("deny", tool, kw)
    fake_policy.allow = lambda tool, **kw: ("allow", tool, kw)
    fake_policy.workspace_only = lambda ws: [("workspace_only", list(ws))]
    fake_policy.allow_all = lambda: (_ for _ in ()).throw(AssertionError("allow_all must not be used"))

    fake_hooks = types.ModuleType("google.antigravity.hooks")
    fake_hooks.policy = fake_policy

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
    monkeypatch.setitem(sys.modules, "google.antigravity.hooks.policy", fake_policy)

    conv_id = asyncio.run(
        wf._chat_with_model(
            "gemini-helium",
            system_instructions="test",
            prompt="hello",
            app_data_dir=str(tmp_path / "brain"),
            save_dir=str(tmp_path / "sessions"),
            repo_dir=repo_dir,
            site_dir=site_dir,
            use_vertex=False,
            gcp_project=None,
            gcp_location="us-central1",
        )
    )
    assert conv_id == "conv-hardened-1"
    caps = captured_config["capabilities"]
    assert isinstance(caps, FakeCapabilitiesConfig)
    assert caps.kwargs["enable_subagents"] is False
    assert FakeBuiltinTools.RUN_COMMAND not in caps.kwargs["enabled_tools"]
    assert captured_config["workspaces"] == [str(repo_dir.resolve()), str(site_dir.resolve())]
    assert ("deny_all",) in captured_config["policies"]


def _init_git_repo(path: Path, initial_files: dict[str, str], *, branch: str = "main") -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", branch], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True, capture_output=True)
    for rel, content in initial_files.items():
        target = path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=path, check=True, capture_output=True)


def test_publish_release_notes_strips_site_token_and_blocks_outside_content(tmp_path: Path) -> None:
    # Set up studio repo, bare site remote, and cloned site checkout
    repo_dir = tmp_path / "datagrunt-studio"
    _init_git_repo(repo_dir, {"README.md": "studio\n"})
    # Second commit so HEAD~1 exists
    (repo_dir / "README.md").write_text("studio v2\n", encoding="utf-8")
    subprocess.run(["git", "commit", "-am", "feat: update"], cwd=repo_dir, check=True, capture_output=True)

    remote_dir = tmp_path / "site-remote.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(remote_dir)], check=True, capture_output=True)

    seed_site = tmp_path / "site-seed"
    _init_git_repo(seed_site, {"content/blog/_index.md": "# Blog\n", "hugo.toml": "title = 'test'\n"})
    subprocess.run(["git", "remote", "add", "origin", str(remote_dir)], cwd=seed_site, check=True, capture_output=True)
    subprocess.run(["git", "push", "-u", "origin", "main"], cwd=seed_site, check=True, capture_output=True)

    site_dir = tmp_path / "datagrunt-site"
    subprocess.run(["git", "clone", str(remote_dir), str(site_dir)], check=True, capture_output=True)

    # Stub bin directory: fake uv, python (agent), python3 (verifier)
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    token_marker = tmp_path / "agent_seen_site_token.txt"

    fake_uv = stub_bin / "uv"
    fake_uv.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    fake_uv.chmod(0o755)

    fake_python3 = stub_bin / "python3"
    fake_python3.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    fake_python3.chmod(0o755)

    # Case 1: Agent modifies a file OUTSIDE content/ -> script must fail loud and NOT push!
    fake_python = stub_bin / "python"
    fake_python.write_text(
        f"""#!/usr/bin/env bash
set -euo pipefail
printf '%s' "${{SITE_TOKEN:-UNSET}}" > "{token_marker}"
echo "pwned = true" >> "{site_dir}/hugo.toml"
mkdir -p "{site_dir}/content/blog/2026/december"
echo "# post" > "{site_dir}/content/blog/2026/december/datagrunt-studio-1234567-test.md"
""",
        encoding="utf-8",
    )
    fake_python.chmod(0o755)

    env = {
        "PATH": f"{stub_bin}:{os.environ['PATH']}",
        "REPO_DIR": str(repo_dir),
        "SITE_DIR": str(site_dir),
        "SITE_TOKEN": "ghs_secret_push_token",
    }
    remote_head_before = subprocess.run(
        ["git", "--git-dir", str(remote_dir), "rev-parse", "main"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    proc_fail = subprocess.run(
        ["bash", str(PUBLISH_SCRIPT)],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc_fail.returncode != 0
    assert "outside content/" in proc_fail.stderr
    assert token_marker.read_text(encoding="utf-8") == "UNSET"

    remote_head_after_fail = subprocess.run(
        ["git", "--git-dir", str(remote_dir), "rev-parse", "main"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert remote_head_after_fail == remote_head_before

    # Case 2: Clean up outside change; agent writes ONLY under content/ -> succeeds and pushes!
    subprocess.run(["git", "-C", str(site_dir), "checkout", "--", "hugo.toml"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(site_dir), "clean", "-fd"], check=True, capture_output=True)
    short_sha = subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", "--short=7", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    fake_python.write_text(
        f"""#!/usr/bin/env bash
set -euo pipefail
printf '%s' "${{SITE_TOKEN:-UNSET}}" > "{token_marker}"
mkdir -p "{site_dir}/content/blog/2026/december"
echo "# valid post" > "{site_dir}/content/blog/2026/december/datagrunt-studio-{short_sha}-hardening.md"
""",
        encoding="utf-8",
    )
    fake_python.chmod(0o755)

    proc_ok = subprocess.run(
        ["bash", str(PUBLISH_SCRIPT)],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc_ok.returncode == 0, proc_ok.stderr
    assert token_marker.read_text(encoding="utf-8") == "UNSET"

    remote_head_after_ok = subprocess.run(
        ["git", "--git-dir", str(remote_dir), "rev-parse", "main"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert remote_head_after_ok != remote_head_before


def _has_bot_identity(script: str, cmd: str) -> bool:
    bot_name = "github-actions[bot]"
    bot_email = "github-actions[bot]@users.noreply.github.com"

    name_const_ok = bool(re.search(rf'^\s*(?:readonly\s+)?BOT_NAME=(["\']?){re.escape(bot_name)}\1\s*$', script, re.M))
    email_const_ok = bool(
        re.search(rf'^\s*(?:readonly\s+)?BOT_EMAIL=(["\']?){re.escape(bot_email)}\1\s*$', script, re.M)
    )

    has_name = bool(re.search(rf'-c\s+user\.name=(["\']?){re.escape(bot_name)}\1(?:\s|$)', cmd)) or (
        name_const_ok and bool(re.search(r'-c\s+user\.name=(["\']?)\$\{?BOT_NAME\}?\1(?:\s|$)', cmd))
    )
    has_email = bool(re.search(rf'-c\s+user\.email=(["\']?){re.escape(bot_email)}\1(?:\s|$)', cmd)) or (
        email_const_ok and bool(re.search(r'-c\s+user\.email=(["\']?)\$\{?BOT_EMAIL\}?\1(?:\s|$)', cmd))
    )
    return has_name and has_email


def test_publish_script_passes_bot_identity_on_rebase() -> None:
    script = PUBLISH_SCRIPT.read_text(encoding="utf-8")
    match = re.search(r"^commit_and_push_site\(\)\s*\{(.*?)^\}", script, re.DOTALL | re.MULTILINE)
    assert match is not None, "commit_and_push_site() function not found in publish_release_notes.sh"

    body = re.sub(r"\\\n\s*", " ", match.group(1))
    logical_lines = [line.strip() for line in body.splitlines() if line.strip() and not line.lstrip().startswith("#")]

    pull_lines = [line for line in logical_lines if re.search(r"\bgit\b.*\bpull\b.*--rebase\b", line)]
    assert pull_lines, "commit_and_push_site() must contain a git pull --rebase command"
    for cmd in pull_lines:
        assert _has_bot_identity(script, cmd), (
            f"git pull --rebase must configure bot user.name and user.email; got: {cmd}"
        )

    commit_lines = [line for line in logical_lines if re.search(r"\bgit\b.*\bcommit\b", line)]
    assert commit_lines, "commit_and_push_site() must contain a git commit command"
    for cmd in commit_lines:
        assert _has_bot_identity(script, cmd), f"git commit must configure bot user.name and user.email; got: {cmd}"


def test_publish_release_notes_rebases_without_global_git_identity(tmp_path: Path) -> None:
    # Set up studio repo with two commits so HEAD~1 exists
    repo_dir = tmp_path / "datagrunt-studio"
    _init_git_repo(repo_dir, {"README.md": "studio\n"})
    (repo_dir / "README.md").write_text("studio v2\n", encoding="utf-8")
    subprocess.run(["git", "commit", "-am", "feat: update"], cwd=repo_dir, check=True, capture_output=True)
    short_sha = subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", "--short=7", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    remote_dir = tmp_path / "site-remote.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(remote_dir)], check=True, capture_output=True)

    seed_site = tmp_path / "site-seed"
    _init_git_repo(seed_site, {"content/blog/_index.md": "# Blog\n", "hugo.toml": "title = 'test'\n"})
    subprocess.run(["git", "remote", "add", "origin", str(remote_dir)], cwd=seed_site, check=True, capture_output=True)
    subprocess.run(["git", "push", "-u", "origin", "main"], cwd=seed_site, check=True, capture_output=True)

    site_dir = tmp_path / "datagrunt-site"
    subprocess.run(["git", "clone", str(remote_dir), str(site_dir)], check=True, capture_output=True)

    # Push a concurrent commit from a second checkout so site_dir is behind origin/main
    other_site = tmp_path / "site-other"
    subprocess.run(["git", "clone", str(remote_dir), str(other_site)], check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Other"], cwd=other_site, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "other@example.com"], cwd=other_site, check=True, capture_output=True
    )
    other_doc = other_site / "content" / "docs" / "other.md"
    other_doc.parent.mkdir(parents=True, exist_ok=True)
    other_doc.write_text("# Other doc\n", encoding="utf-8")
    subprocess.run(["git", "add", "content/docs/other.md"], cwd=other_site, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "docs: concurrent update"], cwd=other_site, check=True, capture_output=True)
    subprocess.run(["git", "push", "origin", "main"], cwd=other_site, check=True, capture_output=True)

    # Stub bin directory: fake uv, python (agent), python3 (verifier)
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    post_rel = f"content/blog/2026/december/datagrunt-studio-{short_sha}-rebase.md"

    fake_uv = stub_bin / "uv"
    fake_uv.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    fake_uv.chmod(0o755)

    fake_python3 = stub_bin / "python3"
    fake_python3.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    fake_python3.chmod(0o755)

    fake_python = stub_bin / "python"
    fake_python.write_text(
        f"""#!/usr/bin/env bash
set -euo pipefail
mkdir -p "{site_dir}/content/blog/2026/december"
echo "# rebased post" > "{site_dir}/{post_rel}"
""",
        encoding="utf-8",
    )
    fake_python.chmod(0o755)

    empty_home = tmp_path / "empty-home"
    empty_home.mkdir()

    env = {
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
        "HOME": str(empty_home),
        "PATH": f"{stub_bin}:{os.environ['PATH']}",
        "REPO_DIR": str(repo_dir),
        "SITE_DIR": str(site_dir),
        "SITE_TOKEN": "ghs_secret_push_token",
    }

    proc = subprocess.run(
        ["bash", str(PUBLISH_SCRIPT)],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr

    tree_files = set(
        subprocess.run(
            ["git", "--git-dir", str(remote_dir), "ls-tree", "-r", "--name-only", "main"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.splitlines()
    )
    assert "content/docs/other.md" in tree_files
    assert post_rel in tree_files
