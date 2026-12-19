#!/usr/bin/env bash
set -euo pipefail

MW_DIR="/var/www/html/w"
DB_HOST="${MW_DB_HOST:-mariadb}"
DB_NAME="${MYSQL_DATABASE:-wikipedia}"
DB_USER="${MYSQL_USER:-wiki}"
DB_PASS="${MYSQL_PASSWORD:-wiki_local_pass}"
OS_HOST="${OPENSEARCH_HOST:-opensearch}"
OS_PORT="${OPENSEARCH_INTERNAL_PORT:-9200}"
SERVER_URL="${WIKI_SERVER:-http://localhost:8080}"

export PHP_FPM_MAX_CHILDREN="${PHP_FPM_MAX_CHILDREN:-32}"

mkdir -p /run/php
chown www-data:www-data /run/php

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

echo "[entrypoint] Starting PHP-FPM (${PHP_FPM_MAX_CHILDREN} max workers) and Nginx..."
php-fpm -D
exec nginx -g 'daemon off;'
