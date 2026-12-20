#!/usr/bin/env bash
# Additively installs (or cleanly removes with --remove) certs/wiki-ca.crt in:
#   1. Ubuntu/Debian OS CA store (/usr/local/share/ca-certificates/offline-wikipedia-ca.crt)
#      via `update-ca-certificates` — never modifies existing /usr/share/ca-certificates roots.
#   2. User NSS database (~/.pki/nssdb) via `certutil` (if available) for Chrome/Chromium/Brave.
#   3. Firefox (including Ubuntu Firefox Snap) via /etc/firefox/policies/policies.json
#      + /etc/firefox/policies/offline-wikipedia-ca.crt (host /etc/firefox is visible and
#      AppArmor-permitted inside the Firefox Snap sandbox, whereas /usr/local/share is not).
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${REPO_DIR}"

CA_SRC="${WIKI_TLS_DIR:-${REPO_DIR}/certs}/wiki-ca.crt"
SYS_CA_DEST="/usr/local/share/ca-certificates/offline-wikipedia-ca.crt"
NSS_NICKNAME="Offline Wikipedia Local CA"
NSS_DIR="${HOME}/.pki/nssdb"
FF_POLICY_DIR="/etc/firefox/policies"
FF_CA_DEST="${FF_POLICY_DIR}/offline-wikipedia-ca.crt"
FF_POLICY_JSON="${FF_POLICY_DIR}/policies.json"

ACTION="install"
if [[ "${1:-}" == "--remove" || "${1:-}" == "remove" ]]; then
    ACTION="remove"
elif [[ "${1:-}" == "-h" || "${1:-}" == "--help" ]]; then
    echo "Usage: $(basename "$0") [--remove]"
    exit 0
fi

update_firefox_policy() {
    local mode="$1"
    sudo python3 - "${mode}" "${FF_POLICY_JSON}" "${FF_CA_DEST}" <<'PY'
import json, os, sys

mode, policy_path, cert_path = sys.argv[1], sys.argv[2], sys.argv[3]
data = {}
if os.path.exists(policy_path):
    with open(policy_path, "r", encoding="utf-8") as f:
        content = f.read().strip()
        if content:
            data = json.loads(content)

policies = data.setdefault("policies", {})
certs = policies.setdefault("Certificates", {})
install_list = certs.setdefault("Install", [])

if mode == "install":
    if cert_path not in install_list:
        install_list.append(cert_path)
    os.makedirs(os.path.dirname(policy_path), exist_ok=True)
    with open(policy_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    os.chmod(policy_path, 0o644)
elif mode == "remove":
    if cert_path in install_list:
        install_list.remove(cert_path)
    if not install_list:
        certs.pop("Install", None)
    if not certs:
        policies.pop("Certificates", None)
    if not policies and set(data.keys()) <= {"policies"}:
        if os.path.exists(policy_path):
            os.remove(policy_path)
    elif os.path.exists(policy_path):
        with open(policy_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
PY
}

if [[ "${ACTION}" == "remove" ]]; then
    if [[ -f "${SYS_CA_DEST}" ]]; then
        sudo rm -f "${SYS_CA_DEST}"
        sudo update-ca-certificates --fresh
        echo "Removed ${SYS_CA_DEST} and refreshed OS CA bundle."
    else
        echo "${SYS_CA_DEST} is not installed."
    fi
    if command -v certutil >/dev/null 2>&1 && [[ -d "${NSS_DIR}" ]]; then
        certutil -d "sql:${NSS_DIR}" -D -n "${NSS_NICKNAME}" 2>/dev/null && \
            echo "Removed '${NSS_NICKNAME}' from ${NSS_DIR}." || true
    fi
    if [[ -f "${FF_CA_DEST}" || -f "${FF_POLICY_JSON}" ]]; then
        update_firefox_policy remove
        sudo rm -f "${FF_CA_DEST}"
        sudo rmdir "${FF_POLICY_DIR}" /etc/firefox 2>/dev/null || true
        echo "Removed Firefox CA policy (${FF_CA_DEST})."
    fi
    exit 0
fi

if [[ ! -f "${CA_SRC}" ]]; then
    echo "Error: ${CA_SRC} not found. Run ./scripts/generate_tls_cert.sh first." >&2
    exit 1
fi

sudo install -m 0644 "${CA_SRC}" "${SYS_CA_DEST}"
sudo update-ca-certificates

if command -v certutil >/dev/null 2>&1 && [[ -d "${NSS_DIR}" ]]; then
    certutil -d "sql:${NSS_DIR}" -D -n "${NSS_NICKNAME}" 2>/dev/null || true
    certutil -d "sql:${NSS_DIR}" -A -t "C,," -n "${NSS_NICKNAME}" -i "${CA_SRC}"
    echo "Installed '${NSS_NICKNAME}' into ${NSS_DIR} (Chrome/Chromium NSS trust)."
fi

sudo install -d -m 0755 "${FF_POLICY_DIR}"
sudo install -m 0644 "${CA_SRC}" "${FF_CA_DEST}"
update_firefox_policy install
echo "Installed Firefox Enterprise CA policy at ${FF_POLICY_JSON}."
echo "Installed ${SYS_CA_DEST} into Ubuntu OS trust store."
