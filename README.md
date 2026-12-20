# wikipedia-importing-tools

Self-hosted, text-complete offline **English Wikipedia** mirror with **live-Wikipedia-quality search** (CirrusSearch + OpenSearch + real pageview popularity & incoming-link scoring) and **full template / Lua / `<math>` rendering** via MediaWiki's `/w/api.php` (`action=parse`).

> Looking for the original 2017–2018 Debian 8/9 + `mwdumper-1.26.jar` guide and scripts? They are preserved in [`archive/2017-debian-mwdumper/`](archive/2017-debian-mwdumper/).

---

## Why This Architecture?

1. **Search as good as live `en.wikipedia.org`:**
   Stock MediaWiki MySQL `FULLTEXT` search is nearly unusable at Wikipedia scale, and cold-indexing locally misses traffic signals. Instead, this stack pairs Wikimedia's official **`cirrussearch-opensearch-image`** (with `analysis-icu`, `opensearch-extra`, `homoglyph`, and `textify` pre-installed) with Wikimedia's weekly pre-built **CirrusSearch OpenSearch dumps** (`dumps.wikimedia.org/other/cirrus_search_index/`), enabling the `wsum_inclinks_pv` rescore profile (`incoming_links` + `popularity_score` + redirect aliases + `weighted_tags`).
2. **Accurate `action=parse` DOM (Lua + Templates + `<math>`):**
   Runs **MediaWiki 1.47** (`$wgUseParsoidParser = false`, classic PHP parser DOM) on **PHP 8.3-FPM + `luasandbox`** with `Scribunto`, `Cite`, `ParserFunctions`, `TemplateStyles`, `TemplateData`, `LabeledSectionTransclusion`, and a bundled **`OfflineWikipediaCompat`** extension providing:
   - Graceful `mw.wikibase` Lua & `{{#property:}}` / `{{#statements:}}` fallbacks (preventing `Lua error` crashes when offline without a full Wikidata cluster).
   - Zero-network `<math>` / `<chem>` rendering emitting `<span class="mwe-math-element"><img alt="{\displaystyle ...}"/></span>`.
   - Zero API rate limits (`$wgRateLimits = []`) across configurable PHP-FPM workers backed by Redis + APCu caching.
3. **Multi-Core Rust Bulk Importer (`wiki-import`):**
   MediaWiki 1.35+ replaced the legacy `revision` schema with Multi-Content Revisions (`slots`, `content`, `content_models`, `actor`, `comment`), breaking `mwdumper`, while `importDump.php` takes days. `wiki-import` decompresses `pages-articles-multistream.xml.bz2` byte ranges across multiple CPU cores and streams parallel `LOAD DATA INFILE` transactions into `zlib`-page-compressed MariaDB 11.4 tables, alongside a parallel multi-shard OpenSearch `_bulk` loader.

---

## Disk & Hardware Requirements (English Wikipedia)

| Component | Measured Size | Notes |
|---|---|---|
| Raw downloads (`dumps/`) | **64.9 GiB** *(69.7 GB)* | `pages-articles-multistream.xml.bz2` + index (~25.5 GiB) + 67 `enwiki_content-*.json.bz2` shards (~39.3 GiB). Can be deleted after import. |
| MariaDB (`mariadb/`) | **62.1 GiB** *(66.7 GB)* | `PAGE_COMPRESSED=1` (`zlib`) sparse InnoDB tables holding all ~26.0M pages (~7.27M articles, redirects, `Template:*`, and `Module:*`). Requires a sparse-capable filesystem (`ext4` / `xfs` / `btrfs`). |
| OpenSearch (`opensearch/`) | **320.6 GiB** *(344.2 GB)* | All ~7.28M primary articles with `--strip-source-text` (~345 GiB segment-merge peak). Keeping duplicate `source_text` adds ~75–90 GiB and is only needed for the `insource:` raw-wikitext regex search operator. |
| **Combined runtime DBs** | **382.7 GiB** *(410.9 GB)* | Persistent `mariadb/` + `opensearch/` footprint (plus ~3 GiB for Docker container images). |
| **Recommended host** | **1 TB+ SSD/NVMe, 8–64 GiB RAM** | A 500 GB SSD (~457 GiB usable `ext4`) reaches ~85% capacity immediately (near OpenSearch's disk watermark); **1 TB or 2 TB** is recommended. All paths, RAM budgets, and CPU limits are configurable in `.env`. |

---

## Quickstart

### 1. Configure Storage, TLS, RAM, & CPU Limits in `.env`

```bash
cp .env.example .env
# Edit .env to set WIKI_DATA_DIR (e.g. /srv/wikipedia), database passwords,
# RAM budgets (MARIADB_BUFFER_POOL, OPENSEARCH_HEAP, REDIS_MAXMEMORY), and CPU caps.

# Generate a name-constrained local Root CA (./certs/wiki-ca.crt) and server TLS
# chain (./certs/wiki.{crt,key}, ECDSA P-384 + SHA-384 with localhost, machine
# hostname, and active LAN IP SANs), and optionally trust it in your OS CA store:
./scripts/generate_tls_cert.sh
./scripts/trust_tls_cert.sh

docker compose up -d --build
```

On first boot, `wiki_mediawiki` automatically installs the MediaWiki 1.47 database schema, enables `PAGE_COMPRESSED=1` on core content tables, seeds MCR `slot_roles` / `content_models`, and initializes the `wikipedia_content` OpenSearch index & mappings via `CirrusSearch:UpdateSearchIndexConfig`.

By default:
* **HTTPS-only exposed endpoint:** Nginx serves the Web UI and Action API over TLS 1.2/1.3 + HTTP/2 on `https://localhost:8443` (and LAN IPs when `WIKI_BIND_ADDR=0.0.0.0`), with no plain HTTP port exposed. Set `WIKI_TLS_ENABLED=false` (and e.g. `WIKI_PORT=8080`, `WIKI_SERVER=http://localhost:8080`) in `.env` if you ever want plain HTTP instead.
* **Isolated internal data stores:** `mariadb`, `opensearch`, and `redis` each sit on their own dedicated `internal: true` Docker bridge (`db_net`, `search_net`, `cache_net`) shared solely with `mediawiki`, with zero host ports published during normal operation.
* All four services use `restart: unless-stopped` (run `docker compose stop` anytime to drop idle CPU/RAM usage to zero across reboots until `docker compose start`).

> **Multi-disk NVMe/SSD → HDD build workflow (avoiding mechanical HDD random-write bottlenecks):**
> Mechanical hard drives handle sequential `.bz2` reads well, but bottleneck severely on random MariaDB B-tree splits and OpenSearch Lucene segment merges. If your long-term `WIKI_DATA_DIR` is a spinning HDD:
> 1. Set `WIKI_DUMPS_DIR` on the HDD, and point `WIKI_MARIADB_DIR`, `WIKI_TSV_DIR`, and `WIKI_OPENSEARCH_DIR` in `.env` to fast NVMe/SSD paths during the initial import.
> 2. After Step 4 finishes, run `./scripts/relocate_to_final.sh` to stop the stack, copy the compacted databases onto `${WIKI_DATA_DIR}/{mariadb,opensearch}`, clean up the temporary SSD directories, update `.env`, and restart.

### 2. Build the Rust Importer (`wiki-import`)

Requires Rust 1.80+ (`cargo`):

```bash
cargo build --release --manifest-path importer/Cargo.toml
./importer/target/release/wiki-import list-dumps
```

### 3. Download Latest English Wikipedia Dumps

Downloads both the latest completed `enwiki` multistream XML dump (with index) and all `enwiki_content` CirrusSearch shards with automatic HTTP `Range` resume:

```bash
set -a && source .env && set +a
./importer/target/release/wiki-import download --concurrency 3
```

### 4. Bulk-Import XML into MariaDB & CirrusSearch into OpenSearch

Both subcommands maintain crash-safe checkpoints and can be safely interrupted and resumed. Temporarily enable `127.0.0.1` loopback ports for the host-side `wiki-import` binary using `docker-compose.import.yml`, then return to locked-down runtime mode afterward:

```bash
set -a && source .env && set +a
docker compose -f docker-compose.yml -f docker-compose.import.yml up -d mariadb opensearch

# 1. Load articles, redirects, templates, and Lua modules into MariaDB
./importer/target/release/wiki-import import-xml \
  --xml "${WIKI_DUMPS_DIR}/enwiki_<YYYYMMDD>/enwiki-<YYYYMMDD>-pages-articles-multistream.xml.bz2" \
  --dsn "mysql://${MYSQL_USER}:${MYSQL_PASSWORD}@127.0.0.1:${MARIADB_PORT}/${MYSQL_DATABASE}" \
  --threads "${IMPORT_XML_THREADS:-8}"

# 2. Load pre-built CirrusSearch index shards into OpenSearch
#    (--strip-source-text saves ~70 GiB by omitting duplicate raw wikitext only used by `insource:`)
./importer/target/release/wiki-import import-cirrus \
  --input "${WIKI_DUMPS_DIR}/cirrus_<YYYYMMDD>" \
  --opensearch-url "http://127.0.0.1:${OPENSEARCH_PORT}" \
  --strip-source-text \
  --shard-workers "${IMPORT_CIRRUS_SHARD_WORKERS:-4}"

# 3. Close host DB/OpenSearch ports and return to isolated runtime mode
docker compose up -d
```

---

## Fast Backup & Cold Restoration

Only two directories hold persistent state (`redis` is ephemeral cache and `mediawiki` is stateless):
* `${WIKI_DATA_DIR}/mariadb/`
* `${WIKI_DATA_DIR}/opensearch/`

Avoid `mysqldump` for backups (restoring SQL rebuilds B-trees from scratch and takes hours). Instead, take a cold binary snapshot:

```bash
docker compose stop mariadb opensearch
# Pass -S (--sparse) for mariadb so PAGE_COMPRESSED=1 sparse extents stay ~62 GiB instead of expanding to ~151 GiB
tar -S -I 'zstd -1 -T4' -cf wikipedia_mariadb.tar.zst -C "${WIKI_DATA_DIR}" mariadb
tar -I 'zstd -1 -T4' -cf wikipedia_opensearch.tar.zst -C "${WIKI_DATA_DIR}" opensearch
docker compose start mariadb opensearch
```

Restoring on any 64-bit Linux host (with matching container versions and a sparse-capable `ext4`/`xfs`/`btrfs` filesystem) is simply extracting both archives (`tar -S -I zstd -xf ...`) into `WIKI_DATA_DIR` and running `docker compose up -d` — the mirror boots ready to query in ~15 seconds with zero re-indexing.

---

## Endpoints & Programmatic Integration

* **Web UI:** `https://localhost:8443/wiki/Main_Page` (also reachable via `<hostname>:8443` / `<LAN-IP>:8443`)
* **MediaWiki Action API:** `https://localhost:8443/w/api.php`
  * Full-text search (`CirrusSearch` + popularity/link ranking):
    `curl --cacert certs/wiki.crt 'https://localhost:8443/w/api.php?action=query&list=search&srsearch=The+Blitz&format=json'`
  * Prefix / OpenSearch autocomplete:
    `curl --cacert certs/wiki.crt 'https://localhost:8443/w/api.php?action=opensearch&search=Operation+Barb&format=json'`
  * Full template/Lua HTML parse (ideal for Wikipedia-to-Markdown / LLM data pipelines):
    `curl --cacert certs/wiki.crt 'https://localhost:8443/w/api.php?action=parse&page=The_Blitz&prop=text|displaytitle|revid&redirects=1&format=json&formatversion=2'`

Any tool or library targeting `https://en.wikipedia.org/w/api.php` can point its base API URL at `https://localhost:8443/w/api.php` (trusted system-wide after `./scripts/trust_tls_cert.sh`, or per-process via `SSL_CERT_FILE=$PWD/certs/wiki-ca.crt` / `curl --cacert certs/wiki-ca.crt`) to run completely offline with zero HTTP 429 rate limits.

### Render Articles to Clean Markdown (`render_article_markdown.py`)

[`render_article_markdown.py`](render_article_markdown.py) (requires `beautifulsoup4`) fetches rendered HTML (`action=parse`) from the local MediaWiki API (`WIKIPEDIA_API_URL` / `WIKI_SERVER` / `--api-url`) and converts articles into self-contained GitHub-flavored Markdown (headings, paragraphs, tables, lists, blockquotes, `[note N]` explanatory footnotes, and plain-text `<math>`, with citations, infoboxes, navboxes, and reference sections stripped):

```bash
WIKI_SERVER=https://localhost:8443 python3 render_article_markdown.py --title "The Blitz" -o The_Blitz.md
WIKI_SERVER=https://localhost:8443 python3 render_article_markdown.py --title "Aktion T4" -o out.md --report out.json
```

---

## Repository Layout

* [`docker-compose.yml`](docker-compose.yml) — MariaDB 11.4, Wikimedia `cirrussearch-opensearch-image:v2.19.5-4`, Redis 7, and MediaWiki 1.47.1 (PHP 8.3-FPM + `luasandbox` + Nginx TLS 1.2/1.3) on segmented internal networks.
* [`docker-compose.import.yml`](docker-compose.import.yml) — Temporary `127.0.0.1` port overlay for initial `wiki-import` bulk loading.
* [`scripts/generate_tls_cert.sh`](scripts/generate_tls_cert.sh) — Generates a `nameConstraints`-scoped local Root CA (`certs/wiki-ca.crt`) and signed ECDSA P-384 server certificate chain (`certs/wiki.crt`).
* [`scripts/trust_tls_cert.sh`](scripts/trust_tls_cert.sh) — Additively installs (or removes with `--remove`) `certs/wiki-ca.crt` in the Ubuntu OS CA store, Chrome NSS DB, and Firefox Enterprise policy.
* [`.env.example`](.env.example) — Configurable storage paths, RAM budgets, CPU limits, ports, and credentials.
* [`docker/mediawiki/OfflineWikipediaCompat/`](docker/mediawiki/OfflineWikipediaCompat/) — Custom MediaWiki extension providing offline `<math>`/`<chem>` TeX spans, `mw.wikibase` Lua & `{{#property:}}` fallbacks, and CirrusSearch `popularity_score` / `wikibase_item` field mappings.
* [`importer/`](importer/) — Multi-core Rust `wiki-import` CLI (`list-dumps`, `download`, `import-xml`, `import-cirrus`).
* [`render_article_markdown.py`](render_article_markdown.py) — Local-wiki-calibrated article-to-Markdown renderer (`action=parse` DOM → clean GitHub-flavored Markdown + JSON self-audit report).
* [`scripts/relocate_to_final.sh`](scripts/relocate_to_final.sh) — Helper to move finished NVMe/SSD build databases onto long-term storage without requiring host `sudo`.
* [`archive/2017-debian-mwdumper/`](archive/2017-debian-mwdumper/) — Archived 2017–2018 Debian 8/9 manual guide, shell scripts, and `mwdumper-1.26.jar`.

## License

The WCPULT License — see [`LICENSE`](LICENSE).
