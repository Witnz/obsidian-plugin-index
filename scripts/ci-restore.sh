#!/usr/bin/env bash
# Restore the last published snapshot from the two data branches (the repository is public: anonymous read is enough).
#
#   usage: ci-restore.sh STATE_DIR CORPUS_DIR DATA_DIR
#     STATE_DIR   working copy of the `data` branch that the pipeline runs on (PLUGINS_DATA)
#     DATA_DIR    second copy of it: the tree that is rebuilt and published (files that did not change keep their bytes)
#     CORPUS_DIR  the `corpus` branch
#
# Writes base_data / base_corpus (the heads this run started from) to $GITHUB_OUTPUT; the publish job refuses to
# overwrite a branch that moved in the meantime.
set -euo pipefail
state="${1:?state dir}"; corpus="${2:?corpus dir}"; data="${3:?data dir}"
repo="${GITHUB_REPOSITORY:?GITHUB_REPOSITORY is not set}"
url="${REMOTE_URL:-https://github.com/${repo}.git}"      # REMOTE_URL: tests use a local bare repository

for b in data corpus; do
  if ! git fetch --quiet --depth 1 "$url" "+refs/heads/${b}:refs/pub/${b}"; then
    echo "GUARD: branch '${b}' of ${repo} is missing or unreachable. Seed the data branches first; refusing to start" \
         "from nothing, because that would re-fetch and re-profile the whole catalog." >&2
    exit 2
  fi
done

mkdir -p "$state" "$corpus" "$data"
# Exact bytes, whatever the machine's git config says (core.autocrlf would add CRs on export and break every hash).
export_tree() { git -c core.autocrlf=false -c core.eol=lf -c core.safecrlf=false -c core.attributesFile=/dev/null archive "$1" | tar -x --no-same-owner -C "$2"; }
export_tree refs/pub/data   "$state"
export_tree refs/pub/data   "$data"
export_tree refs/pub/corpus "$corpus"

base_data="$(git rev-parse refs/pub/data)"; base_corpus="$(git rev-parse refs/pub/corpus)"
echo "restored: data ${base_data:0:9}, corpus ${base_corpus:0:9}"
if [ -n "${GITHUB_OUTPUT:-}" ]; then
  { echo "base_data=${base_data}"; echo "base_corpus=${base_corpus}"; } >> "$GITHUB_OUTPUT"
fi
