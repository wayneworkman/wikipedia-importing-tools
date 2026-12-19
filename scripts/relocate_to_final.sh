#!/usr/bin/env bash
# Relocates finished MariaDB and/or OpenSearch data directories from fast
# temporary NVMe/SSD build paths (WIKI_MARIADB_DIR / WIKI_OPENSEARCH_DIR)
# onto final storage (${WIKI_DATA_DIR}/{mariadb,opensearch}), updates .env,
# and restarts the Docker Compose stack.
#
# Uses the already-pulled mariadb:11.4 image (GNU coreutils) so `cp -a --sparse=always`
# preserves InnoDB PAGE_COMPRESSED=1 sparse file holes without requiring host sudo.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${REPO_DIR}"

if [[ ! -f .env ]]; then
    echo "Error: .env not found in ${REPO_DIR}" >&2
    exit 1
fi

set -a
# shellcheck disable=SC1091
source .env
set +a

FINAL_BASE="${WIKI_DATA_DIR:?WIKI_DATA_DIR must be set in .env}"
FINAL_MARIADB="${FINAL_BASE}/mariadb"
FINAL_OPENSEARCH="${FINAL_BASE}/opensearch"
FINAL_TSV="${FINAL_BASE}/tsv"

CUR_MARIADB="${WIKI_MARIADB_DIR:-${FINAL_MARIADB}}"
CUR_OPENSEARCH="${WIKI_OPENSEARCH_DIR:-${FINAL_OPENSEARCH}}"
CUR_TSV="${WIKI_TSV_DIR:-${FINAL_TSV}}"

echo "Stopping Docker Compose stack cleanly before relocating DB files..."
docker compose down

mkdir -p "${FINAL_MARIADB}" "${FINAL_OPENSEARCH}" "${FINAL_TSV}"

relocate_dir() {
    local label="$1"
    local src dst
    src="$(realpath -m "$2")"
    dst="$(realpath -m "$3")"
    if [[ "${src}" == "${dst}" ]]; then
        echo "[skip] ${label} is already at ${dst}"
        return 0
    fi
    echo "[copy] Copying ${label} (preserving sparse extents): ${src} -> ${dst} ..."
    docker run --rm --entrypoint sh \
        -v "${src}:/src:ro" \
        -v "${dst}:/dst" \
        mariadb:11.4 -c 'rm -rf /dst/* /dst/.[!.]* 2>/dev/null || true; cp -a --sparse=always /src/. /dst/'

    echo "[clean] Removing temporary build directory ${src} ..."
    local src_parent src_base
    src_parent="$(dirname "${src}")"
    src_base="$(basename "${src}")"
    docker run --rm --entrypoint rm \
        -v "${src_parent}:/parent" \
        mariadb:11.4 -rf "/parent/${src_base}"
    rmdir "${src_parent}" 2>/dev/null || true
}

relocate_dir "MariaDB" "${CUR_MARIADB}" "${FINAL_MARIADB}"
relocate_dir "OpenSearch" "${CUR_OPENSEARCH}" "${FINAL_OPENSEARCH}"

if [[ "$(realpath -m "${CUR_TSV}")" != "$(realpath -m "${FINAL_TSV}")" && -d "${CUR_TSV}" ]]; then
    echo "[clean] Removing temporary TSV staging directory ${CUR_TSV} ..."
    docker run --rm --entrypoint rm \
        -v "$(dirname "${CUR_TSV}"):/parent" \
        mariadb:11.4 -rf "/parent/$(basename "${CUR_TSV}")"
    rmdir "$(dirname "${CUR_TSV}")" 2>/dev/null || true
fi

echo "Updating .env paths to ${FINAL_BASE}/{mariadb,opensearch,tsv} ..."
sed -i \
    -e "s|^WIKI_MARIADB_DIR=.*|WIKI_MARIADB_DIR=${FINAL_MARIADB}|" \
    -e "s|^WIKI_OPENSEARCH_DIR=.*|WIKI_OPENSEARCH_DIR=${FINAL_OPENSEARCH}|" \
    -e "s|^WIKI_TSV_DIR=.*|WIKI_TSV_DIR=${FINAL_TSV}|" \
    .env

# Re-export updated .env so docker compose does not inherit the pre-relocation exported vars
set -a
# shellcheck disable=SC1091
source .env
set +a

echo "Starting Docker Compose stack from final storage (${FINAL_BASE})..."
docker compose up -d
echo "Relocation complete."
