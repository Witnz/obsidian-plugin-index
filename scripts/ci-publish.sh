#!/usr/bin/env bash
# Publish the two trees as single-commit orphan branches and force-push both in ONE atomic push.
# History-less on purpose: the repository never grows, and a consumer fetches --depth 1.
#
#   usage: ci-publish.sh CORPUS_TREE DATA_TREE
#   env:   GITHUB_REPOSITORY, GH_TOKEN (write access), BASE_DATA, BASE_CORPUS (heads the build started from)
#
# Atomic + force-with-lease: if either branch moved since the build started, or the host rejects the push (for
# example secret-scanning push protection), BOTH branches stay exactly as they were.
set -euo pipefail
corpus="$(cd "${1:?corpus tree}" && pwd)"; data="$(cd "${2:?data tree}" && pwd)"
repo="${GITHUB_REPOSITORY:?GITHUB_REPOSITORY is not set}"
: "${GH_TOKEN:?GH_TOKEN is not set}"
url="${REMOTE_URL:-https://github.com/${repo}.git}"      # REMOTE_URL: tests push to a local bare repository
py="$(command -v python3 || command -v python)"

# Authenticate through the environment, not through argv or the URL: nothing secret shows up in a process list.
auth="$(printf 'x-access-token:%s' "$GH_TOKEN" | base64 -w0)"
echo "::add-mask::${auth}"
export GIT_CONFIG_COUNT=5
export GIT_CONFIG_KEY_0="http.https://github.com/.extraheader"
export GIT_CONFIG_VALUE_0="AUTHORIZATION: basic ${auth}"
# Store the bytes exactly as built, whatever the machine's git config says (autocrlf/eol/attributes must not touch them).
export GIT_CONFIG_KEY_1="core.autocrlf";  export GIT_CONFIG_VALUE_1="false"
export GIT_CONFIG_KEY_2="core.safecrlf";  export GIT_CONFIG_VALUE_2="false"
export GIT_CONFIG_KEY_3="core.eol";       export GIT_CONFIG_VALUE_3="lf"
export GIT_CONFIG_KEY_4="core.attributesFile"; export GIT_CONFIG_VALUE_4="/dev/null"

# Fetch the current heads first, so git knows which objects the remote already has and uploads only what changed.
git fetch --quiet --depth 1 "$url" "+refs/heads/data:refs/pub/data" "+refs/heads/corpus:refs/pub/corpus" || true

export GIT_AUTHOR_NAME="github-actions[bot]" GIT_AUTHOR_EMAIL="41898282+github-actions[bot]@users.noreply.github.com"
export GIT_COMMITTER_NAME="$GIT_AUTHOR_NAME" GIT_COMMITTER_EMAIL="$GIT_AUTHOR_EMAIL"
gitdir="$(git rev-parse --absolute-git-dir)"
seq="$("$py" -c 'import json,sys; print(json.load(open(sys.argv[1]))["seq"])' "$data/manifest.json")"

commit_tree_of() {   # DIR MESSAGE -> id of a parentless commit whose tree is exactly DIR
  local dir="$1" msg="$2" idx tree
  idx="$(mktemp -u)"
  tree="$(cd "$dir" && GIT_INDEX_FILE="$idx" git --git-dir="$gitdir" --work-tree="$dir" add -A -f . \
          && GIT_INDEX_FILE="$idx" git --git-dir="$gitdir" write-tree)"
  rm -f "$idx"
  git --git-dir="$gitdir" commit-tree "$tree" -m "$msg"
}

c_commit="$(commit_tree_of "$corpus" "corpus snapshot seq ${seq}")"
d_commit="$(commit_tree_of "$data"   "data snapshot seq ${seq}")"

git push --atomic \
  --force-with-lease="corpus:${BASE_CORPUS:-}" --force-with-lease="data:${BASE_DATA:-}" \
  "$url" "${c_commit}:refs/heads/corpus" "${d_commit}:refs/heads/data"
echo "published seq ${seq}: corpus ${c_commit:0:9}, data ${d_commit:0:9}"
