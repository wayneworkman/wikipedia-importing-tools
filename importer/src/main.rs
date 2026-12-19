mod cirrus_import;
mod dumps;
mod xml_import;

use anyhow::Result;
use clap::{Parser, Subcommand};
use std::path::PathBuf;

#[derive(Parser)]
#[command(
    name = "wiki-import",
    version,
    about = "High-throughput multi-core English Wikipedia XML (MediaWiki 1.47 MCR) & CirrusSearch (OpenSearch) importer"
)]
struct Cli {
    #[command(subcommand)]
    command: Commands,
}

#[derive(Subcommand)]
enum Commands {
    /// Discover and print the latest completed English Wikipedia XML & CirrusSearch OpenSearch dump URLs
    ListDumps {
        /// Optional specific XML dump date (YYYYMMDD)
        #[arg(long)]
        xml_date: Option<String>,
        /// Optional specific CirrusSearch dump date (YYYYMMDD)
        #[arg(long)]
        cirrus_date: Option<String>,
    },

    /// Download (with HTTP Range resume) the latest English Wikipedia XML multistream & CirrusSearch dumps
    Download {
        /// Destination directory for downloaded dump files
        #[arg(long, env = "WIKI_DUMPS_DIR", default_value = "/srv/wikipedia/dumps")]
        dumps_dir: PathBuf,
        /// Optional specific XML dump date (YYYYMMDD)
        #[arg(long)]
        xml_date: Option<String>,
        /// Optional specific CirrusSearch dump date (YYYYMMDD)
        #[arg(long)]
        cirrus_date: Option<String>,
        /// Skip downloading the XML multistream dump
        #[arg(long)]
        skip_xml: bool,
        /// Skip downloading the CirrusSearch OpenSearch shards
        #[arg(long)]
        skip_cirrus: bool,
        /// Download only the first N CirrusSearch shards (useful for quick smoke testing)
        #[arg(long)]
        max_cirrus_shards: Option<usize>,
        /// Concurrent Wikimedia download streams (1..=3 recommended to avoid Wikimedia HTTP 503 throttling)
        #[arg(long, default_value_t = 2)]
        concurrency: usize,
    },

    /// Multi-core bulk import of pages-articles-multistream.xml.bz2 into MariaDB (MediaWiki 1.47 MCR schema)
    ImportXml {
        /// Path to enwiki-YYYYMMDD-pages-articles-multistream.xml.bz2 (or plain .xml)
        #[arg(long)]
        xml: PathBuf,
        /// Optional path to enwiki-YYYYMMDD-pages-articles-multistream-index.txt.bz2 (auto-detected if next to --xml)
        #[arg(long)]
        index: Option<PathBuf>,
        /// MariaDB connection URL
        #[arg(
            long,
            env = "WIKI_MYSQL_DSN",
            default_value = "mysql://wiki:wiki_local_pass@127.0.0.1:3307/wikipedia"
        )]
        dsn: String,
        /// Host staging directory bind-mounted into MariaDB at --mariadb-import-dir
        #[arg(long, env = "WIKI_TSV_DIR", default_value = "/srv/wikipedia/tsv")]
        tsv_dir: PathBuf,
        /// Path inside the MariaDB container corresponding to --tsv-dir (secure_file_priv)
        #[arg(long, default_value = "/import")]
        mariadb_import_dir: String,
        /// Number of CPU worker threads for bzip2 decompression & TSV encoding (default conservative to leave headroom)
        #[arg(long, default_value_t = 4)]
        threads: usize,
        /// Number of multistream bzip2 streams (~100 pages each) per MariaDB bulk transaction
        #[arg(long, default_value_t = 1000)]
        batch_streams: usize,
        /// Optional cap on number of multistream blocks to import (for testing)
        #[arg(long)]
        limit_streams: Option<usize>,
        /// Ignore existing checkpoint and re-import from batch 0
        #[arg(long)]
        reset_checkpoint: bool,
    },

    /// Multi-core bulk import of CirrusSearch .json.bz2 shards into OpenSearch
    ImportCirrus {
        /// Directory of enwiki_content-*.json.bz2 shards or path to a single .json.bz2/.json file
        #[arg(long)]
        input: PathBuf,
        /// Local OpenSearch HTTP base URL
        #[arg(
            long,
            env = "WIKI_OPENSEARCH_URL",
            default_value = "http://127.0.0.1:9201"
        )]
        opensearch_url: String,
        /// Target CirrusSearch content index/alias name
        #[arg(long, default_value = "wikipedia_content")]
        index_name: String,
        /// Number of shards to decompress & index in parallel (default conservative to leave headroom)
        #[arg(long, default_value_t = 2)]
        shard_workers: usize,
        /// Target uncompressed NDJSON size (MiB) per OpenSearch _bulk HTTP request
        #[arg(long, default_value_t = 10)]
        batch_mb: usize,
        /// Also index standalone page_type="redirect" documents (skipped by default since primary docs embed redirect aliases)
        #[arg(long)]
        include_redirects: bool,
        /// Strip raw wikitext `source_text` field before indexing to save ~40% OpenSearch disk space (disables `insource:` regex search)
        #[arg(long)]
        strip_source_text: bool,
        /// Optional cap on total indexed documents (for smoke testing)
        #[arg(long)]
        limit_docs: Option<u64>,
        /// Ignore existing shard checkpoint and re-index all shards
        #[arg(long)]
        reset_checkpoint: bool,
    },
}

fn main() -> Result<()> {
    let cli = Cli::parse();
    match cli.command {
        Commands::ListDumps {
            xml_date,
            cirrus_date,
        } => dumps::cmd_list_dumps(xml_date.as_deref(), cirrus_date.as_deref()),

        Commands::Download {
            dumps_dir,
            xml_date,
            cirrus_date,
            skip_xml,
            skip_cirrus,
            max_cirrus_shards,
            concurrency,
        } => {
            dumps::cmd_download(
                &dumps_dir,
                xml_date.as_deref(),
                cirrus_date.as_deref(),
                skip_xml,
                skip_cirrus,
                max_cirrus_shards,
                concurrency,
            )?;
            Ok(())
        }

        Commands::ImportXml {
            xml,
            index,
            dsn,
            tsv_dir,
            mariadb_import_dir,
            threads,
            batch_streams,
            limit_streams,
            reset_checkpoint,
        } => xml_import::cmd_import_xml(
            &xml,
            index.as_deref(),
            &dsn,
            &tsv_dir,
            &mariadb_import_dir,
            threads,
            batch_streams,
            limit_streams,
            reset_checkpoint,
        ),

        Commands::ImportCirrus {
            input,
            opensearch_url,
            index_name,
            shard_workers,
            batch_mb,
            include_redirects,
            strip_source_text,
            limit_docs,
            reset_checkpoint,
        } => cirrus_import::cmd_import_cirrus(
            &input,
            &opensearch_url,
            &index_name,
            shard_workers,
            batch_mb,
            include_redirects,
            strip_source_text,
            limit_docs,
            reset_checkpoint,
        ),
    }
}
