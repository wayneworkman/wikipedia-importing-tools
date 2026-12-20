#!/usr/bin/env bash
set -euo pipefail

MW_DIR="/var/www/html/w"
DB_HOST="${MW_DB_HOST:-mariadb}"
DB_NAME="${MYSQL_DATABASE:-wikipedia}"
DB_USER="${MYSQL_USER:-wiki}"
DB_PASS="${MYSQL_PASSWORD:-wiki_local_pass}"
OS_HOST="${OPENSEARCH_HOST:-opensearch}"
OS_PORT="${OPENSEARCH_INTERNAL_PORT:-9200}"

TLS_RAW="${WIKI_TLS_ENABLED:-false}"
TLS_ENABLED=0
case "${TLS_RAW,,}" in
    1|true|yes|on) TLS_ENABLED=1 ;;
esac

DEFAULT_PORT="${WIKI_PORT:-${WIKI_HTTP_PORT:-$([[ "${TLS_ENABLED}" -eq 1 ]] && echo 8443 || echo 8080)}}"
DEFAULT_SCHEME="$([[ "${TLS_ENABLED}" -eq 1 ]] && echo https || echo http)"
SERVER_URL="${WIKI_SERVER:-${DEFAULT_SCHEME}://localhost:${DEFAULT_PORT}}"

export PHP_FPM_MAX_CHILDREN="${PHP_FPM_MAX_CHILDREN:-32}"

mkdir -p /run/php
chown www-data:www-data /run/php

# Configure Nginx listener (HTTPS-only with TLS 1.2/1.3 or plain HTTP)
rm -f /run/wiki-active-tls-cert
if [[ "${TLS_ENABLED}" -eq 1 ]]; then
    MOUNTED_CERT="/etc/mediawiki/tls/wiki.crt"
    MOUNTED_KEY="/etc/mediawiki/tls/wiki.key"
    if [[ -f "${MOUNTED_CERT}" && -f "${MOUNTED_KEY}" ]]; then
        TLS_CERT="${MOUNTED_CERT}"
        TLS_KEY="${MOUNTED_KEY}"
        echo "[entrypoint] Enabling HTTPS using host certificate ${TLS_CERT}"
    else
        mkdir -p /etc/nginx/ssl
        chmod 0700 /etc/nginx/ssl
        TLS_CERT="/etc/nginx/ssl/wiki.crt"
        TLS_KEY="/etc/nginx/ssl/wiki.key"
        if [[ ! -f "${TLS_CERT}" || ! -f "${TLS_KEY}" ]]; then
            echo "[entrypoint] No cert found in /etc/mediawiki/tls; generating ephemeral ECDSA P-384 self-signed cert..."
            echo "[entrypoint] Tip: run ./scripts/generate_tls_cert.sh on the host to persist a cert with host/LAN SANs in ./certs/"
            FALLBACK_SANS="DNS:localhost,IP:127.0.0.1,IP:::1"
            openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-384 -sha384 -nodes -days "${WIKI_TLS_DAYS:-825}" \
                -keyout "${TLS_KEY}" \
                -out "${TLS_CERT}" \
                -subj "/CN=localhost/O=Offline Wikipedia Mirror" \
                -addext "subjectAltName=${FALLBACK_SANS}" \
                -addext "basicConstraints=critical,CA:FALSE" \
                -addext "keyUsage=critical,digitalSignature" \
                -addext "extendedKeyUsage=serverAuth" \
                -addext "subjectKeyIdentifier=hash" \
                -addext "authorityKeyIdentifier=keyid:always" \
                2>/dev/null
            chmod 0600 "${TLS_KEY}"
            chmod 0644 "${TLS_CERT}"
        fi
    fi

    ln -sf "${TLS_CERT}" /run/wiki-active-tls-cert
    cat > /etc/nginx/conf.d/default.conf <<EOF
server {
    listen 8080 ssl http2 default_server;
    server_name _;

    ssl_certificate     ${TLS_CERT};
    ssl_certificate_key ${TLS_KEY};

    ssl_protocols TLSv1.2 TLSv1.3;
    ssl_ecdh_curve X25519:secp384r1:prime256v1;
    ssl_ciphers ECDHE-ECDSA-AES256-GCM-SHA384:ECDHE-RSA-AES256-GCM-SHA384:ECDHE-ECDSA-CHACHA20-POLY1305:ECDHE-RSA-CHACHA20-POLY1305:ECDHE-ECDSA-AES128-GCM-SHA256:ECDHE-RSA-AES128-GCM-SHA256;
    ssl_prefer_server_ciphers off;

    ssl_session_cache shared:SSL:10m;
    ssl_session_timeout 1d;
    ssl_session_tickets off;

    include /etc/nginx/snippets/mediawiki-routes.conf;
}
EOF
else
    echo "[entrypoint] Enabling plain HTTP (WIKI_TLS_ENABLED=false)"
    cat > /etc/nginx/conf.d/default.conf <<'EOF'
server {
    listen 8080 default_server;
    server_name _;

    include /etc/nginx/snippets/mediawiki-routes.conf;
}
EOF
fi

echo "[entrypoint] Waiting for MariaDB at ${DB_HOST}:3306..."
php -r '
$host = getenv("MW_DB_HOST") ?: "mariadb";
$user = getenv("MYSQL_USER") ?: "wiki";
$pass = getenv("MYSQL_PASSWORD") ?: "wiki_local_pass";
$db   = getenv("MYSQL_DATABASE") ?: "wikipedia";
for ($i = 0; $i < 90; $i++) {
    mysqli_report(MYSQLI_REPORT_OFF);
    $conn = @new mysqli($host, $user, $pass, $db, 3306);
    if ($conn && !$conn->connect_errno) {
        $conn->close();
        exit(0);
    }
    sleep(1);
}
fwrite(STDERR, "Timed out waiting for MariaDB\n");
exit(1);
'

HAS_PAGE_TABLE=$(php -r '
$conn = new mysqli(
    getenv("MW_DB_HOST") ?: "mariadb",
    getenv("MYSQL_USER") ?: "wiki",
    getenv("MYSQL_PASSWORD") ?: "wiki_local_pass",
    getenv("MYSQL_DATABASE") ?: "wikipedia",
    3306
);
$res = $conn->query("SHOW TABLES LIKE '\''page'\''");
echo ($res && $res->num_rows > 0) ? "1" : "0";
')

if [[ "${HAS_PAGE_TABLE}" == "0" ]]; then
    echo "[entrypoint] Bootstrapping fresh MediaWiki schema in ${DB_NAME}..."
    rm -f "${MW_DIR}/LocalSettings.php"
    php "${MW_DIR}/maintenance/run.php" install \
        --dbname="${DB_NAME}" \
        --dbserver="${DB_HOST}" \
        --dbuser="${DB_USER}" \
        --dbpass="${DB_PASS}" \
        --server="${SERVER_URL}" \
        --scriptpath="/w" \
        --lang="en" \
        --pass="AdminOfflineWiki123!" \
        "Wikipedia" "WikiAdmin"

    ln -sf /etc/mediawiki/LocalSettings.docker.php "${MW_DIR}/LocalSettings.php"
    php "${MW_DIR}/maintenance/run.php" update --quick --skip-external-dependencies
else
    ln -sf /etc/mediawiki/LocalSettings.docker.php "${MW_DIR}/LocalSettings.php"
    php "${MW_DIR}/maintenance/run.php" update --quick --skip-external-dependencies
fi

echo "[entrypoint] Ensuring InnoDB PAGE_COMPRESSED=1 on empty core tables & seeding MCR models..."
php -r '
$conn = new mysqli(
    getenv("MW_DB_HOST") ?: "mariadb",
    getenv("MYSQL_USER") ?: "wiki",
    getenv("MYSQL_PASSWORD") ?: "wiki_local_pass",
    getenv("MYSQL_DATABASE") ?: "wikipedia",
    3306
);
$cntRes = $conn->query("SELECT COUNT(*) AS c FROM page");
$rowCnt = $cntRes ? (int)$cntRes->fetch_assoc()["c"] : 0;
if ($rowCnt <= 5) {
    $tables = ["text", "page", "revision", "slots", "content", "actor", "comment", "redirect"];
    foreach ($tables as $tbl) {
        $res = $conn->query("SHOW TABLES LIKE '\''{$tbl}'\''");
        if ($res && $res->num_rows > 0) {
            $conn->query("ALTER TABLE `{$tbl}` PAGE_COMPRESSED=1");
        }
    }
}
$conn->query("INSERT IGNORE INTO slot_roles (role_id, role_name) VALUES (1, '\''main'\'')");
$models = ["wikitext", "Scribunto", "sanitized-css", "json", "text", "javascript", "css"];
foreach ($models as $m) {
    $stmt = $conn->prepare("INSERT IGNORE INTO content_models (model_name) VALUES (?)");
    $stmt->bind_param("s", $m);
    $stmt->execute();
}
'

echo "[entrypoint] Waiting for OpenSearch cluster state at http://${OS_HOST}:${OS_PORT}..."
for _ in $(seq 1 180); do
    if curl -sf "http://${OS_HOST}:${OS_PORT}/_cluster/health?wait_for_status=yellow&timeout=5s" >/dev/null 2>&1; then
        break
    fi
    sleep 2
done

OS_INDEX_HTTP=$(curl -s -o /dev/null -w "%{http_code}" "http://${OS_HOST}:${OS_PORT}/${DB_NAME}_content" || echo "000")
if [[ "${OS_INDEX_HTTP}" == "404" ]]; then
    echo "[entrypoint] Initializing CirrusSearch OpenSearch index & mappings..."
    php "${MW_DIR}/maintenance/run.php" CirrusSearch:UpdateSearchIndexConfig
else
    echo "[entrypoint] CirrusSearch index '${DB_NAME}_content' already present (HTTP ${OS_INDEX_HTTP}); skipping re-init."
fi

nginx -t
echo "[entrypoint] Starting PHP-FPM (${PHP_FPM_MAX_CHILDREN} max workers) and Nginx..."
php-fpm -D
exec nginx -g 'daemon off;'
