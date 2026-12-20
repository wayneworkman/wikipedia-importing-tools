#!/usr/bin/env bash
# Generates a name-constrained local Root CA (certs/wiki-ca.{crt,key}) and a
# signed TLS server certificate chain (certs/wiki.{crt,key}) using ECDSA P-384
# + SHA-384 by default (or RSA-4096 with --rsa-4096).
#
# Why a name-constrained local CA + leaf cert instead of a bare CA:FALSE leaf:
#   1. OS CA stores, Chrome, Firefox, Go, Java, and Rust `rustls` require trust
#      anchors in the system CA store to have `basicConstraints = CA:TRUE`,
#      while browsers require server leaf certs to have `CA:FALSE`.
#   2. Baking critical X.509 `nameConstraints` into `wiki-ca.crt` cryptographically
#      restricts the local CA so it can ONLY ever validate the exact permitted
#      local/LAN hostnames and IPs — never any external internet domain.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${REPO_DIR}"

if [[ -f .env ]]; then
    while IFS='=' read -r raw_key raw_val; do
        key="${raw_key#"${raw_key%%[![:space:]]*}"}"
        [[ -z "${key}" || "${key}" == \#* ]] && continue
        if [[ "${key}" =~ ^[A-Za-z_][A-Za-z0-9_]*$ && -z "${!key+x}" ]]; then
            val="${raw_val%$'\r'}"
            export "${key}=${val}"
        fi
    done < .env
fi

FORCE=0
KEY_TYPE="ecdsa-p384"
DAYS="${WIKI_TLS_DAYS:-825}"
CA_DAYS="${WIKI_TLS_CA_DAYS:-3650}"
OUT_DIR="${WIKI_TLS_DIR:-${REPO_DIR}/certs}"
EXTRA_ARGS=()

usage() {
    cat <<EOF
Usage: $(basename "$0") [OPTIONS] [EXTRA_HOSTNAME_OR_IP ...]

Options:
  -f, --force         Overwrite existing wiki-ca.{crt,key} and wiki.{crt,key}
      --rsa-4096      Use RSA-4096 instead of ECDSA P-384 (secp384r1)
      --days DAYS     Server leaf certificate validity in days (default: ${DAYS})
      --out-dir DIR   Output directory (default: ${OUT_DIR})
  -h, --help          Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        -f|--force)
            FORCE=1
            shift
            ;;
        --rsa-4096)
            KEY_TYPE="rsa-4096"
            shift
            ;;
        --days)
            DAYS="${2:?--days requires a number}"
            shift 2
            ;;
        --out-dir)
            OUT_DIR="${2:?--out-dir requires a path}"
            shift 2
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        -*)
            echo "Unknown option: $1" >&2
            usage >&2
            exit 1
            ;;
        *)
            EXTRA_ARGS+=("$1")
            shift
            ;;
    esac
done

CA_CERT_FILE="${OUT_DIR}/wiki-ca.crt"
CA_KEY_FILE="${OUT_DIR}/wiki-ca.key"
CERT_FILE="${OUT_DIR}/wiki.crt"
KEY_FILE="${OUT_DIR}/wiki.key"

if [[ -f "${CERT_FILE}" && -f "${KEY_FILE}" && -f "${CA_CERT_FILE}" && "${FORCE}" -ne 1 ]]; then
    echo "TLS certificates already exist at ${OUT_DIR}"
    echo "Pass --force to regenerate."
    exit 0
fi

SANS=()
NC_PERMITTED=()

add_san() {
    local entry="${1:-}"
    entry="${entry#"${entry%%[![:space:]]*}"}"
    entry="${entry%"${entry##*[![:space:]]}"}"
    [[ -z "${entry}" ]] && return 0

    local kind="" val=""
    if [[ "${entry}" == DNS:* ]]; then
        kind="DNS"
        val="${entry#DNS:}"
    elif [[ "${entry}" == IP:* ]]; then
        kind="IP"
        val="${entry#IP:}"
    else
        val="${entry#\[}"
        val="${val%\]}"
        if [[ "${val}" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ || "${val}" == *:* ]]; then
            kind="IP"
        else
            kind="DNS"
        fi
    fi

    local formatted="${kind}:${val}"
    local existing
    for existing in "${SANS[@]+"${SANS[@]}"}"; do
        [[ "${existing}" == "${formatted}" ]] && return 0
    done
    SANS+=("${formatted}")

    if [[ "${kind}" == "DNS" ]]; then
        NC_PERMITTED+=("permitted;DNS:${val}")
    elif [[ "${val}" == *:* ]]; then
        NC_PERMITTED+=("permitted;IP:${val}/ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff")
    else
        NC_PERMITTED+=("permitted;IP:${val}/255.255.255.255")
    fi
}

# 1. Loopback names
add_san "DNS:localhost"

# 2. Machine hostnames
SHORT_HOST="$(hostname -s 2>/dev/null || hostname 2>/dev/null || true)"
FQDN_HOST="$(hostname -f 2>/dev/null || true)"
if [[ -n "${SHORT_HOST}" && "${SHORT_HOST}" != "localhost" ]]; then
    add_san "DNS:${SHORT_HOST}"
    add_san "DNS:${SHORT_HOST}.local"
fi
if [[ -n "${FQDN_HOST}" && "${FQDN_HOST}" != "localhost" ]]; then
    add_san "DNS:${FQDN_HOST}"
fi

# 3. Hostname/IP from WIKI_SERVER if configured
if [[ -n "${WIKI_SERVER:-}" ]]; then
    srv_host="${WIKI_SERVER#*://}"
    srv_host="${srv_host%%/*}"
    if [[ "${srv_host}" == \[*\]* ]]; then
        srv_host="${srv_host%%\]*}]"
    else
        srv_host="${srv_host%%:*}"
    fi
    add_san "${srv_host}"
fi

# 4. Loopback & active non-bridge host network interface IPs
add_san "IP:127.0.0.1"
add_san "IP:::1"

if command -v ip >/dev/null 2>&1; then
    while read -r _ ifname fam cidr _; do
        [[ "${ifname}" =~ ^(lo|docker|br-|virbr|veth|cni|flannel|cali) ]] && continue
        [[ "${fam}" != "inet" && "${fam}" != "inet6" ]] && continue
        ip_addr="${cidr%%/*}"
        [[ "${ip_addr}" == fe80:* ]] && continue
        add_san "IP:${ip_addr}"
    done < <(ip -o addr show scope global 2>/dev/null || true)
fi

# 5. Extra SANs from WIKI_TLS_EXTRA_SANS and CLI args
if [[ -n "${WIKI_TLS_EXTRA_SANS:-}" ]]; then
    IFS=', ' read -r -a env_sans <<< "${WIKI_TLS_EXTRA_SANS}"
    for item in "${env_sans[@]+"${env_sans[@]}"}"; do
        add_san "${item}"
    done
fi
for item in "${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"}"; do
    add_san "${item}"
done

SAN_CSV="$(IFS=,; echo "${SANS[*]}")"
NC_CSV="$(IFS=,; echo "${NC_PERMITTED[*]}")"
CN_HOST="${SHORT_HOST:-localhost}"

mkdir -p "${OUT_DIR}"
WORK_DIR="$(mktemp -d "${OUT_DIR}/.gen.XXXXXX")"
trap 'rm -rf "${WORK_DIR}"' EXIT
chmod 0700 "${WORK_DIR}"

if [[ "${KEY_TYPE}" == "rsa-4096" ]]; then
    KEY_ARGS=(-newkey rsa:4096)
    LEAF_KEY_USAGE="critical,digitalSignature,keyEncipherment"
else
    KEY_ARGS=(-newkey ec -pkeyopt ec_paramgen_curve:P-384)
    LEAF_KEY_USAGE="critical,digitalSignature"
fi

# 1. Generate name-constrained local Root CA
openssl req -x509 "${KEY_ARGS[@]}" -sha384 -nodes -days "${CA_DAYS}" \
    -keyout "${WORK_DIR}/wiki-ca.key" \
    -out "${WORK_DIR}/wiki-ca.crt" \
    -subj "/CN=Offline Wikipedia Local CA (${CN_HOST})/O=Offline Wikipedia Mirror" \
    -addext "basicConstraints=critical,CA:TRUE,pathlen:0" \
    -addext "keyUsage=critical,keyCertSign,cRLSign" \
    -addext "subjectKeyIdentifier=hash" \
    -addext "authorityKeyIdentifier=keyid:always" \
    -addext "nameConstraints=critical,${NC_CSV}" \
    2>/dev/null

# 2. Generate server leaf key + CSR and sign with the local Root CA
openssl req -new "${KEY_ARGS[@]}" -nodes \
    -keyout "${WORK_DIR}/wiki.key" \
    -out "${WORK_DIR}/wiki.csr" \
    -subj "/CN=${CN_HOST}/O=Offline Wikipedia Mirror" \
    2>/dev/null

cat > "${WORK_DIR}/leaf.ext" <<EOF
basicConstraints = critical, CA:FALSE
keyUsage = ${LEAF_KEY_USAGE}
extendedKeyUsage = serverAuth
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid,issuer
subjectAltName = ${SAN_CSV}
EOF

openssl x509 -req \
    -in "${WORK_DIR}/wiki.csr" \
    -CA "${WORK_DIR}/wiki-ca.crt" \
    -CAkey "${WORK_DIR}/wiki-ca.key" \
    -CAcreateserial \
    -days "${DAYS}" \
    -sha384 \
    -extfile "${WORK_DIR}/leaf.ext" \
    -out "${WORK_DIR}/leaf.crt" \
    2>/dev/null

# Write fullchain (leaf + CA) to wiki.crt for Nginx & standalone --cacert usage
cat "${WORK_DIR}/leaf.crt" "${WORK_DIR}/wiki-ca.crt" > "${WORK_DIR}/wiki.crt"

# Verify strict X.509 chain before installing
openssl verify -x509_strict -CAfile "${WORK_DIR}/wiki-ca.crt" "${WORK_DIR}/leaf.crt" >/dev/null

chmod 0600 "${WORK_DIR}/wiki-ca.key" "${WORK_DIR}/wiki.key"
chmod 0644 "${WORK_DIR}/wiki-ca.crt" "${WORK_DIR}/wiki.crt"

mv -f "${WORK_DIR}/wiki-ca.key" "${CA_KEY_FILE}"
mv -f "${WORK_DIR}/wiki-ca.crt" "${CA_CERT_FILE}"
mv -f "${WORK_DIR}/wiki.key" "${KEY_FILE}"
mv -f "${WORK_DIR}/wiki.crt" "${CERT_FILE}"

echo "Generated name-constrained local CA & server TLS chain (${KEY_TYPE}):"
echo "  Root CA (for OS trust): ${CA_CERT_FILE}"
echo "  Server fullchain:       ${CERT_FILE}"
echo "  Server private key:     ${KEY_FILE}"
echo "  Permitted SANs / scope: ${SAN_CSV}"
openssl x509 -in "${CA_CERT_FILE}" -noout -fingerprint -sha256 -dates | sed 's/^/  CA   /'
openssl x509 -in "${CERT_FILE}" -noout -fingerprint -sha256 -dates | sed 's/^/  Leaf /'
