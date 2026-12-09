#!/usr/bin/env bash
set -Eeuo pipefail
shopt -s inherit_errexit

readonly REPO_DIR="${REPO_DIR:-datagrunt-studio}"
readonly SITE_DIR="${SITE_DIR:-datagrunt-site}"
readonly EVENT_BEFORE="${EVENT_BEFORE:-}"
readonly SITE_TOKEN="${SITE_TOKEN:-}"

resolve_refs() {
  SHORT_SHA="$(git -C "$REPO_DIR" rev-parse --short=7 HEAD)"
  BASE_REF="HEAD~1"
  if [[ -n "$EVENT_BEFORE" && "$EVENT_BEFORE" != "0000000000000000000000000000000000000000" ]]; then
    if git -C "$REPO_DIR" cat-file -e "${EVENT_BEFORE}^{commit}" 2>/dev/null; then
      BASE_REF="$EVENT_BEFORE"
    fi
  fi
}

post_exists() {
  local found=""
  found="$(find "$SITE_DIR/content/blog" -type f -name "datagrunt-studio-${SHORT_SHA}-*.md" -print -quit)"
  [[ -n "$found" ]]
}

configure_git_auth() {
  local auth_header=""
  auth_header="AUTHORIZATION: basic $(printf 'x-access-token:%s' "$SITE_TOKEN" | base64 | tr -d '\n')"
  export GIT_CONFIG_COUNT=1
  export GIT_CONFIG_KEY_0="http.https://github.com/.extraheader"
  export GIT_CONFIG_VALUE_0="$auth_header"
}

commit_and_push_site() {
  git -C "$SITE_DIR" add content/
  if ! git -C "$SITE_DIR" diff-index --quiet HEAD; then
    git -C "$SITE_DIR" \
      -c user.name="github-actions[bot]" \
      -c user.email="github-actions[bot]@users.noreply.github.com" \
      commit -m "docs(studio): release notes for commit ${SHORT_SHA}"
  fi
  if ! git -C "$SITE_DIR" push origin main; then
    git -C "$SITE_DIR" pull --rebase origin main
    git -C "$SITE_DIR" push origin main
  fi
}

main() {
  [[ -d "$REPO_DIR/.git" ]] || { echo "error: REPO_DIR is not a git repo: $REPO_DIR" >&2; exit 1; }
  [[ -d "$SITE_DIR/.git" ]] || { echo "error: SITE_DIR is not a git repo: $SITE_DIR" >&2; exit 1; }
  [[ -n "$SITE_TOKEN" ]] || { echo "error: SITE_TOKEN is required" >&2; exit 1; }

  resolve_refs
  echo "[publish] Studio commit=${SHORT_SHA} diff_base=${BASE_REF}"

  if post_exists; then
    echo "[publish] Release post for ${SHORT_SHA} already exists; skipping generation."
  else
    uv pip install google-antigravity==0.1.24 python-dotenv==1.2.4
    python "${REPO_DIR}/scripts/antigravity_workflow.py" \
      --pre-merge-commit "$BASE_REF" \
      --short-sha "$SHORT_SHA"
    configure_git_auth
    commit_and_push_site
  fi

  configure_git_auth
  python3 "${REPO_DIR}/scripts/verify_site_deploy.py" \
    --site-dir "$SITE_DIR" \
    --short-sha "$SHORT_SHA"
}

main "$@"
