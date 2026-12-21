#!/usr/bin/env bash
# The joint check of a pipeline commit against the backend seam (W4-V04; v2-8 AC13, T20):
#   scripts/ci/pipeline_joint.sh <sha> --from <local checkout>     (make pipeline-joint SHA= FROM=)
# 1. Exit 2, before anything is made, for a sha that is not 40 lower-case hex, a checkout whose
#    HEAD is not that sha, or a checkout with uncommitted changes.
# 2. A throwaway venv from uv.lock (`uv sync --frozen --offline`), the stub swapped for the
#    checkout as apps/api/Dockerfile does (`uv pip uninstall mkos-pipeline-stub`, `uv pip install
#    --no-deps --build-constraints build-constraints.txt`), then the Dockerfile's own check.
# 3. `mkos_pipeline` must resolve inside the venv, never packages/pipeline-stub; then `pytest -m
#    pipeline_joint` (apps/api/tests/unit/test_pipeline_joint.py) reports each entry point.
# The temp dir is removed on success and failure. No network, no deploy key, nothing pushed.
set -euo pipefail
caller="$(pwd -P)" # a relative --from is read from where the script was called
cd "$(dirname "$0")/../.."

usage() {
  echo "usage: pipeline_joint.sh <40-hex sha> --from <local checkout>" >&2
  exit 2
}
refuse() {
  echo "pipeline_joint: $1" >&2
  exit 2
}

sha="${1:-}"
[ "${2:-}" = --from ] && [ -n "${3:-}" ] && [ $# -eq 3 ] || usage
from="$3"
case "$from" in /*) ;; *) from="$caller/$from" ;; esac
[[ "$sha" =~ ^[0-9a-f]{40}$ ]] || refuse "the sha must be 40 lower-case hex characters"
[ -d "$from" ] || refuse "no checkout at $from"
head="$(git -C "$from" rev-parse HEAD 2>/dev/null)" || refuse "$from is not a git checkout"
[ "$head" = "$sha" ] || refuse "the checkout's HEAD is $head, not $sha"
[ -z "$(git -C "$from" status --porcelain)" ] || refuse "the checkout has uncommitted changes"
from="$(cd "$from" && pwd -P)"
stub="$(pwd -P)/packages/pipeline-stub"

work="$(mktemp -d "${TMPDIR:-/tmp}/mkos-pipeline-joint.XXXXXX")"
cleanup() {
  case "$work" in */mkos-pipeline-joint.*) rm -rf "$work" ;; esac
}
trap cleanup EXIT
venv="$work/venv"
python="$venv/bin/python"

echo "pipeline_joint: venv from uv.lock"
UV_PROJECT_ENVIRONMENT="$venv" uv sync --frozen --offline --all-packages --quiet
echo "pipeline_joint: the stub out, $sha in"
uv pip uninstall --python "$python" --quiet mkos-pipeline-stub
uv pip install --python "$python" --offline --quiet --no-deps \
  --build-constraints build-constraints.txt "$from"
# the Dockerfile's own check (apps/api/Dockerfile, builder-pipeline)
"$python" -c "import importlib.metadata as m, sys; from mkos_pipeline import run_listing_pipeline; names = {d.metadata['Name'] for d in m.distributions()}; sys.exit(0 if 'mkos-pipeline' in names and 'mkos-pipeline-stub' not in names else 'mkos-pipeline check failed')"
resolved="$("$python" -c 'import mkos_pipeline, os; print(os.path.realpath(mkos_pipeline.__file__))')"
venv_real="$(cd "$venv" && pwd -P)"
case "$resolved" in
  "$stub"/*) echo "pipeline_joint: mkos_pipeline still resolves to the stub ($resolved)" >&2; exit 1 ;;
  "$venv_real"/*) ;;
  *) echo "pipeline_joint: mkos_pipeline resolves outside the venv ($resolved)" >&2; exit 1 ;;
esac
echo "pipeline_joint: mkos_pipeline resolves to $resolved"
"$python" -m pytest -q -s -p no:cacheprovider -m pipeline_joint \
  apps/api/tests/unit/test_pipeline_joint.py
echo "pipeline_joint: OK ($sha)"
