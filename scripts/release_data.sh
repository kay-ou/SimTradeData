#!/usr/bin/env bash
# Export data from DuckDB and release locally or to GitHub.
# Usage: bash scripts/release_data.sh [options]
#
# This script:
# 1. Runs export_parquet.py → data/export/{market}/
# 2. Packages into a single tar.gz
# 3. Publishes locally or to GitHub Release
#
# Prerequisites:
#   Local:   no external dependencies
#   GitHub:  uv sync, gh auth login

set -euo pipefail
export SIMTRADE_GITHUB_EXPORT=1

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
PYTHON="${PYTHON:-$PROJECT_ROOT/.venv/bin/python}"
export SIMTRADE_DATA_DIR="${SIMTRADE_DATA_DIR:-$PROJECT_ROOT}"
SOURCE_DATA_DIR="${SIMTRADE_DATABASE_DIR:-$SIMTRADE_DATA_DIR/data}"

# ── Defaults ────────────────────────────────────────────────────────
MARKET="cn"
PUBLISH_TARGETS="github"          # local | github | all (GitHub + local)
LOCAL_RELEASE_DIR="${LOCAL_RELEASE_DIR:-$PROJECT_ROOT/data/releases}"
LOCAL_RELEASE_KEEP="${LOCAL_RELEASE_KEEP:-3}"
GITHUB_RELEASE_KEEP="${GITHUB_RELEASE_KEEP:-3}"  # GitHub 只保留近 N 个全量 data release，控制仓库空间

# ── Parse arguments ─────────────────────────────────────────────────
while [[ $# -gt 0 ]]; do
  case "$1" in
    -h|--help)
      sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    --market)          MARKET="$2"; shift 2 ;;
    --publish-targets) PUBLISH_TARGETS="$2"; shift 2 ;;
    --local-release-dir) LOCAL_RELEASE_DIR="$2"; shift 2 ;;
    *) echo "Unknown argument: $1"; exit 1 ;;
  esac
done

MARKET=$(echo "$MARKET" | tr '[:upper:]' '[:lower:]')
if [[ "$MARKET" != "cn" && "$MARKET" != "us" && "$MARKET" != "hk" && "$MARKET" != "tw" && "$MARKET" != "de" && "$MARKET" != "all" ]]; then
  echo "ERROR: --market must be cn, us, hk, tw, de, or all"
  exit 1
fi

if [[ "$PUBLISH_TARGETS" != "local" && "$PUBLISH_TARGETS" != "github" && "$PUBLISH_TARGETS" != "all" ]]; then
  echo "ERROR: --publish-targets must be local, github, or all"
  exit 1
fi

run_python() {
  "$PYTHON" "$@"
}

is_exact_iso_date() {
  run_python -c 'import datetime as d, sys
value = sys.argv[1]
try:
    parsed = d.date.fromisoformat(value)
except (IndexError, ValueError):
    raise SystemExit(2)
raise SystemExit(0 if parsed.isoformat() == value else 2)' "$1" 2>/dev/null
}

prune_local_archives() {
  # Keep the most recent local baselines; preserve manual floor and delta archives.
  find "$LOCAL_RELEASE_DIR" -maxdepth 1 -name "data-${market}-*.tar.gz" \
    ! -name "data-${market}-*-floor-*" \
    ! -name "data-${market}-*-to-*-delta.tar.gz" \
    | sort -r | tail -n +"$((LOCAL_RELEASE_KEEP + 1))" | while IFS= read -r path; do
    rm -f "$path"
    echo "  Pruned old local archive: $(basename "$path")"
  done
}

prune_github_releases() {
  # 只保留近 GITHUB_RELEASE_KEEP 个 GitHub 全量 data release，控制仓库空间；
  # lite tag（cn-lite 等）前缀不匹配不受影响；tag 为 ISO 日期后缀，字典序即时间序。
  gh release list --json tagName --limit 100 --jq '.[].tagName' \
    | grep "^data-${market}-" \
    | sort -r | tail -n +"$((GITHUB_RELEASE_KEEP + 1))" \
    | while IFS= read -r tag; do
      echo "  Pruning old GitHub release: $tag"
      gh release delete "$tag" --yes || true
    done
}

# ── Publish single market ───────────────────────────────────────────
release_market() {
  local market="$1"
  local export_dir="$PROJECT_ROOT/data/export/$market"
  # 1. Export
  echo "=== Exporting $market data ==="
  cd "$PROJECT_ROOT"
  "$PYTHON" scripts/export_parquet.py --market "$market" --github

  # Data manifest produced by export_parquet.py
  local data_manifest="$export_dir/manifest.json"
  if [ ! -f "$data_manifest" ]; then
    echo "ERROR: Export did not produce manifest.json"
    return 1
  fi
  if [[ "${SIMTRADE_DATA_INCLUDE_FUNDAMENTALS:-1}" == "0" ]]; then
    "$PYTHON" scripts/check_integrity.py --market "$market" --export-dir "$export_dir" --strict
  fi
  "$PYTHON" -m simtradedata.update_validation --data-dir "$SOURCE_DATA_DIR" --market "$market" --export-dir "$export_dir"

  local version
  version=$(run_python -c "import json; print(json.load(open('$data_manifest'))['version'])")
  if ! is_exact_iso_date "$version"; then
    echo "ERROR: local manifest version is not an ISO date (YYYY-MM-DD): $version"
    return 1
  fi
  local tag="data-${market}-${version}"
  local archive_name="${tag}.tar.gz"
  local archive_dir
  archive_dir=$(mktemp -d "/tmp/${tag}.XXXXXX")
  trap 'rm -rf "$archive_dir"' RETURN EXIT
  local archive="$archive_dir/$archive_name"
  local checksum="$archive_dir/${tag}.sha256"
  local local_archive="$LOCAL_RELEASE_DIR/$archive_name"

  # 2. Package
  echo ""
  echo "=== Packaging ${market} ${version} ==="
  tar -czf "$archive" -C "$export_dir" .
  run_python -c 'import hashlib, pathlib, sys
path = pathlib.Path(sys.argv[1])
digest = hashlib.sha256()
with path.open("rb") as source:
    for chunk in iter(lambda: source.read(1024 * 1024), b""):
        digest.update(chunk)
print(f"{digest.hexdigest()}  {sys.argv[2]}")' "$archive" "$archive_name" > "$checksum"

  local size
  size=$(du -h "$archive" | cut -f1)
  echo "  -> $archive ($size)"

  local local_ok=true
  local github_ok=true

  # 3b. GitHub Release
  if [[ "$PUBLISH_TARGETS" == "github" || "$PUBLISH_TARGETS" == "all" ]]; then
    echo ""
    echo "=== Publishing to GitHub ==="
    if gh release view "$tag" >/dev/null 2>&1; then
      echo "  Release $tag exists, updating..."
      gh release upload "$tag" "$archive" "$checksum" --clobber || github_ok=false
    else
      gh release create "$tag" \
        --title "SimTradeData ${market} ${version}" \
        --notes "Data date: ${version} (${market})" \
        "$archive" "$checksum" || github_ok=false
    fi
    if $github_ok; then
      echo "  -> $(gh release view "$tag" --json url -q .url 2>/dev/null || echo "uploaded")"
      prune_github_releases "$market"
    else
      echo "  ERROR: GitHub release failed"
    fi
  fi

  # Local artifact
  if [[ "$PUBLISH_TARGETS" == "local" || "$PUBLISH_TARGETS" == "all" ]]; then
    if ! $github_ok; then
      echo "ERROR: remote publish failed; local baseline is not recorded"
      return 1
    fi
    echo ""
    echo "=== Publishing locally ==="
    mkdir -p "$LOCAL_RELEASE_DIR"
    cp "$archive" "$local_archive" || local_ok=false
    if $local_ok; then
      echo "  -> $local_archive"
      # Keep the most recent local baselines; preserve manual floor and delta archives.
      prune_local_archives
    else
      echo "  ERROR: local publish failed"
    fi
  fi

  # 4. Cleanup
  rm -rf "$archive_dir"
  trap - RETURN EXIT

  # 5. Summary
  echo ""
  echo "=== Release Summary for $market ==="
  if [[ "$PUBLISH_TARGETS" == "local" ]]; then
    echo "  Local:  $($local_ok && echo 'OK' || echo 'FAILED')"
  fi
  if [[ "$PUBLISH_TARGETS" == "github" || "$PUBLISH_TARGETS" == "all" ]]; then
    echo "  GitHub: $($github_ok && echo 'OK' || echo 'FAILED')"
  fi

  # Fail if any requested target failed
  if ! $local_ok || ! $github_ok; then
    return 1
  fi
  echo ""
}

# ── Main ─────────────────────────────────────────────────────────────
cd "$PROJECT_ROOT"
if [[ "$MARKET" == "all" ]]; then
  for validation_market in cn us hk tw de; do
    "$PYTHON" -m simtradedata.update_validation --data-dir "$SOURCE_DATA_DIR" --market "$validation_market"
  done
else
  "$PYTHON" -m simtradedata.update_validation --data-dir "$SOURCE_DATA_DIR" --market "$MARKET"
fi
if [ "$MARKET" = "all" ]; then
  for market in cn us hk tw de; do
    release_market "$market"
  done
else
  release_market "$MARKET"
fi
