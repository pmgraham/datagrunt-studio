---
name: dependabot-auto-resolve
description: Parallel Dependabot PR and issue auto-resolver enforcing a zero-functional-loss before/after verification invariant and breaking-change gate via scripts/dependabot_resolver.py.
---

# Dependabot Auto-Resolve Skill

Use `scripts/dependabot_resolver.py` to discover, verify, and resolve Dependabot pull requests and issues in parallel for `pmgraham/datagrunt-studio` without regressing Go, Python worker, or loopback smoke functionality.

## Safety & Invariants Enforced

1. **Trust & Containment Gates**:
   - PRs must originate from `dependabot[bot]` or `app/dependabot`, must not be drafts, and must not be cross-repository forks.
   - Issues must originate from Dependabot or carry the `dependabot` label from an `OWNER`, `MEMBER`, or `COLLABORATOR`.
   - Changed files are strictly contained per ecosystem (`gomod`, `uv`, `github-actions`), rejecting path traversal and unexpected file edits.
2. **Zero-Functional-Loss Before/After Invariant**:
   - Captures a `before` snapshot (base commit) and an `after` snapshot (PR head or updated branch) in isolated `git worktree` directories with dynamically allocated `SMOKE_PORT` loopback ports.
   - Verifies `go vet ./...`, `go test -race -json ./...`, Python `pytest -v`, `ruff check`, `ruff format --check`, and `./scripts/smoke.sh`.
   - Blocks merge if any test fails, any previously passing test disappears (`set(before) <= set(after)`), or vet/ruff/smoke fails.
3. **Breaking-Change Gate**:
   - Scans PR descriptions/release notes for breaking-change markers and incompatible Go/Python minimum versions against `go.mod` and `worker/pyproject.toml`.
   - Verifies `.github/workflows/*.yml` changes preserve 40-char commit SHA pins and valid YAML structure.
   - Optionally invokes a read-only, env-scrubbed Antigravity SDK review (`--use-ai`) when `GEMINI_API_KEY` or `USE_VERTEX` is configured, failing closed on confirmed or unresolved breaking changes.

## CLI Workflows

### 1. Discover open trusted Dependabot PRs and issues
```bash
python3 scripts/dependabot_resolver.py discover --repo pmgraham/datagrunt-studio
```

### 2. Parallel dry-run sweep across all open PRs and issues
```bash
python3 scripts/dependabot_resolver.py sweep \
  --repo pmgraham/datagrunt-studio \
  --repo-dir . \
  --max-workers 8 \
  --dry-run
```

### 3. Live parallel sweep (with optional AI review on major/marked updates)
```bash
python3 scripts/dependabot_resolver.py sweep \
  --repo pmgraham/datagrunt-studio \
  --repo-dir . \
  --max-workers 8 \
  --use-ai
```

### 4. Resolve a single PR or issue
```bash
python3 scripts/dependabot_resolver.py resolve-pr --repo pmgraham/datagrunt-studio --pr 123 --repo-dir . --dry-run
python3 scripts/dependabot_resolver.py resolve-issue --repo pmgraham/datagrunt-studio --issue 124 --repo-dir . --dry-run
```

### 5. CI Snapshot & Evaluate Gate
```bash
python3 scripts/dependabot_resolver.py snapshot --repo-dir . --label before --out before.json
python3 scripts/dependabot_resolver.py snapshot --repo-dir . --label after --out after.json
python3 scripts/dependabot_resolver.py evaluate-pr \
  --repo pmgraham/datagrunt-studio \
  --pr 123 \
  --before-snapshot before.json \
  --after-snapshot after.json \
  --approve-and-merge \
  --out-json result.json
```
