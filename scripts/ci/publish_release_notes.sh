#!/usr/bin/env bash
set -Eeuo pipefail
shopt -s inherit_errexit

readonly REPO_DIR="${REPO_DIR:-datagrunt-studio}"
readonly SITE_DIR="${SITE_DIR:-datagrunt-site}"
readonly EVENT_BEFORE="${EVENT_BEFORE:-}"
readonly SITE_TOKEN="${SITE_TOKEN:-}"
readonly BOT_NAME="github-actions[bot]"
readonly BOT_EMAIL="github-actions[bot]@users.noreply.github.com"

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

verify_site_changes_confined() {
  local base_head="${1:-}"
  local current_head=""
  if [[ -n "$base_head" ]]; then
    current_head="$(git -C "$SITE_DIR" rev-parse HEAD)"
    if [[ "$current_head" != "$base_head" ]]; then
      echo "error: refusing to push — HEAD in $SITE_DIR changed unexpectedly (${base_head} -> ${current_head})" >&2
      exit 1
    fi
  fi

  local entry="" xy="" path="" orig_path=""
  local violations=0
  local status_fd status_pid
  exec {status_fd}< <(git -C "$SITE_DIR" status --porcelain -uall -z)
  status_pid=$!

  while IFS= read -r -d '' entry <&"$status_fd"; do
    xy="${entry:0:2}"
    path="${entry:3}"
    if [[ "$path" != content/* || "$path" == *".."* ]]; then
      echo "error: refusing to push — unexpected site change outside content/: ${xy} ${path}" >&2
      violations=1
    elif [[ -L "${SITE_DIR}/${path}" ]]; then
      echo "error: refusing to push — symlink not allowed in generated site changes: ${path}" >&2
      violations=1
    fi
    if [[ "$xy" == *R* || "$xy" == *C* ]]; then
      if ! IFS= read -r -d '' orig_path <&"$status_fd"; then
        echo "error: refusing to push — malformed rename/copy entry in git status for ${path}" >&2
        violations=1
      elif [[ "$orig_path" != content/* || "$orig_path" == *".."* ]]; then
        echo "error: refusing to push — unexpected rename/copy source outside content/: ${orig_path}" >&2
        violations=1
      fi
    fi
  done

  exec {status_fd}<&-
  wait "$status_pid"

  if (( violations != 0 )); then
    echo "error: aborting publish because files outside content/ were modified in ${SITE_DIR}" >&2
    exit 1
  fi
}

commit_and_push_site() {
  git -C "$SITE_DIR" add content/
  if ! git -C "$SITE_DIR" diff-index --quiet HEAD; then
    git -C "$SITE_DIR" \
      -c user.name="$BOT_NAME" \
      -c user.email="$BOT_EMAIL" \
      commit -m "docs(studio): release notes for commit ${SHORT_SHA}"
  fi
  if ! git -C "$SITE_DIR" push origin main; then
    git -C "$SITE_DIR" \
      -c user.name="$BOT_NAME" \
      -c user.email="$BOT_EMAIL" \
      pull --rebase origin main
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
    local site_base_head=""
    site_base_head="$(git -C "$SITE_DIR" rev-parse HEAD)"
    uv pip install google-antigravity==0.1.24 python-dotenv==1.2.4
    env -u SITE_TOKEN -u GIT_CONFIG_COUNT -u GIT_CONFIG_KEY_0 -u GIT_CONFIG_VALUE_0 \
      python "${REPO_DIR}/scripts/antigravity_workflow.py" \
      --pre-merge-commit "$BASE_REF" \
      --short-sha "$SHORT_SHA"
    verify_site_changes_confined "$site_base_head"
    configure_git_auth
    commit_and_push_site
  fi

  configure_git_auth
  python3 "${REPO_DIR}/scripts/verify_site_deploy.py" \
    --site-dir "$SITE_DIR" \
    --short-sha "$SHORT_SHA"
}

if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then
  main "$@"
fi
