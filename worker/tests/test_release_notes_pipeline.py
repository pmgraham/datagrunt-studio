"""Unit tests for the Antigravity Studio release-notes pipeline and deployment verifier."""

from __future__ import annotations

import importlib.util
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent.parent / "scripts"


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


def test_model_chain_and_fallback_from_hydrogen_to_neon(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    assert wf.resolve_model_chain("") == ("gemini-4-hydrogen", "gemini-4-neon")
    assert wf.resolve_model_chain("gemini-4-hydrogen, gemini-4-neon") == ("gemini-4-hydrogen", "gemini-4-neon")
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
        if model_name == "gemini-4-hydrogen":
            raise RuntimeError("Error 429: Quota exceeded, Status: RESOURCE_EXHAUSTED")
        return "conv-neon-123"

    monkeypatch.setattr(wf, "_chat_with_model", fake_chat)

    used = asyncio.run(wf.run_agent("bd5fece", "bd5fece feat", "1 file", "diff", repo_dir))
    assert attempted == ["gemini-4-hydrogen", "gemini-4-neon"]
    assert used == "gemini-4-neon"
    assert (repo_dir / ".antigravity_latest_session").read_text(encoding="utf-8") == "conv-neon-123"
