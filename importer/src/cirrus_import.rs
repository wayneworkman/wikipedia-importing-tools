use anyhow::{anyhow, bail, Context, Result};
use bzip2::read::MultiBzDecoder;
use indicatif::{ProgressBar, ProgressStyle};
use rayon::prelude::*;
use reqwest::blocking::Client;
use reqwest::header::CONTENT_TYPE;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::BTreeSet;
use std::fs::{self, File};
use std::io::{BufRead, BufReader};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::mpsc::sync_channel;
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::Duration;

#[derive(Debug, Default, Serialize, Deserialize)]
struct CirrusCheckpoint {
    completed_shards: BTreeSet<String>,
    indexed_docs: u64,
    skipped_redirects: u64,
}

#[derive(Deserialize)]
struct MetaLine {
    index: Option<MetaIndex>,
}

#[derive(Deserialize)]
struct MetaIndex {
    #[serde(rename = "_id")]
    id: Value,
}

#[derive(Deserialize)]
struct FastPageTypeCheck {
    page_type: Option<String>,
}

fn build_os_client() -> Result<Client> {
    Client::builder()
        .connect_timeout(Duration::from_secs(15))
        .timeout(Duration::from_secs(300))
        .pool_max_idle_per_host(32)
        .build()
        .context("Failed building OpenSearch HTTP client")
}

fn tune_index_for_bulk(client: &Client, os_url: &str, index_name: &str, bulk_mode: bool) -> Result<()> {
    let settings_url = format!("{}/{}/_settings", os_url.trim_end_matches('/'), index_name);
    let body = if bulk_mode {
        serde_json::json!({
            "index": {
                "refresh_interval": "-1",
                "number_of_replicas": 0,
                "translog.durability": "async",
                "blocks.read_only_allow_delete": null
            }
        })
    } else {
        serde_json::json!({
            "index": {
                "refresh_interval": "30s",
                "translog.durability": "request"
            }
        })
    };

    let resp = client.put(&settings_url).json(&body).send()?;
    if !resp.status().is_success() {
        let status = resp.status();
        let txt = resp.text().unwrap_or_default();
        eprintln!("[warn] PUT {settings_url} returned {status}: {txt}");
    }

    if !bulk_mode {
        let refresh_url = format!("{}/{}/_refresh", os_url.trim_end_matches('/'), index_name);
        let _ = client.post(&refresh_url).send();
    }
    Ok(())
}

fn post_bulk_batch(client: &Client, bulk_url: &str, payload: Vec<u8>) -> Result<u64> {
    if payload.is_empty() {
        return Ok(0);
    }

    let mut last_err = None;
    for attempt in 1..=7 {
        match client
            .post(bulk_url)
            .header(CONTENT_TYPE, "application/x-ndjson")
            .body(payload.clone())
            .send()
        {
            Ok(resp) if resp.status().is_success() => {
                let body: Value = resp.json().context("Invalid JSON from OpenSearch _bulk")?;
                let items = body
                    .get("items")
                    .and_then(|v| v.as_array())
                    .map(|a| a.len() as u64)
                    .unwrap_or(0);
                if body.get("errors").and_then(|v| v.as_bool()) == Some(true) {
                    // Find the first error reason for clear diagnostics
                    let mut first_err = String::from("unknown bulk item error");
                    if let Some(arr) = body.get("items").and_then(|v| v.as_array()) {
                        for item in arr {
                            if let Some(err_obj) = item
                                .get("index")
                                .and_then(|ix| ix.get("error"))
                            {
                                first_err = err_obj.to_string();
                                break;
                            }
                        }
                    }
                    bail!("OpenSearch _bulk reported item error(s), first error: {first_err}");
                }
                return Ok(items);
            }
            Ok(resp) if resp.status().as_u16() == 429 || resp.status().is_server_error() => {
                let st = resp.status();
                let txt = resp.text().unwrap_or_default();
                last_err = Some(anyhow!("OpenSearch backpressure HTTP {st}: {txt}"));
                thread::sleep(Duration::from_millis(500 * attempt * attempt));
            }
            Ok(resp) => {
                let st = resp.status();
                let txt = resp.text().unwrap_or_default();
                bail!("OpenSearch _bulk fatal HTTP {st}: {txt}");
            }
            Err(e) => {
                last_err = Some(anyhow!(e));
                thread::sleep(Duration::from_secs(attempt * 2));
            }
        }
    }

    Err(last_err.unwrap_or_else(|| anyhow!("OpenSearch _bulk retries exhausted")))
}

fn collect_input_shards(input: &Path) -> Result<Vec<PathBuf>> {
    if input.is_file() {
        return Ok(vec![input.to_path_buf()]);
    }
    if !input.is_dir() {
        bail!("CirrusSearch input path does not exist: {}", input.display());
    }
    let mut shards: Vec<PathBuf> = fs::read_dir(input)?
        .filter_map(|e| e.ok().map(|e| e.path()))
        .filter(|p| {
            p.is_file() && {
                let name = p.file_name().unwrap_or_default().to_string_lossy();
                name.ends_with(".json.bz2") || name.ends_with(".ndjson") || name.ends_with(".json")
            } && !p
                .file_name()
                .unwrap_or_default()
                .to_string_lossy()
                .starts_with('.')
        })
        .collect();
    shards.sort();
    if shards.is_empty() {
        bail!("No .json.bz2 or .json shards found in {}", input.display());
    }
    Ok(shards)
}

#[allow(clippy::too_many_arguments)]
fn process_one_shard(
    shard_path: &Path,
    client: &Client,
    bulk_url: &str,
    include_redirects: bool,
    strip_source_text: bool,
    batch_bytes: usize,
    limit_docs: Option<u64>,
    global_indexed: &AtomicU64,
    global_skipped: &AtomicU64,
    stop_flag: &AtomicBool,
    pb: &ProgressBar,
) -> Result<(u64, u64)> {
    let file = File::open(shard_path)
        .with_context(|| format!("Opening CirrusSearch shard {}", shard_path.display()))?;
    let is_bz2 = shard_path
        .extension()
        .and_then(|e| e.to_str())
        .map(|e| e.eq_ignore_ascii_case("bz2"))
        .unwrap_or(false);

    let mut reader: Box<dyn BufRead> = if is_bz2 {
        Box::new(BufReader::with_capacity(
            2 * 1024 * 1024,
            MultiBzDecoder::new(BufReader::with_capacity(2 * 1024 * 1024, file)),
        ))
    } else {
        Box::new(BufReader::with_capacity(2 * 1024 * 1024, file))
    };

    let (tx, rx) = sync_channel::<Vec<u8>>(4);
    let rx = Arc::new(Mutex::new(rx));

    // Spawn 2 HTTP _bulk uploader threads per shard so decompression overlaps network/Lucene indexing
    let mut sender_handles = Vec::with_capacity(2);
    for _ in 0..2 {
        let rx_c = Arc::clone(&rx);
        let client_c = client.clone();
        let url_c = bulk_url.to_string();
        sender_handles.push(thread::spawn(move || -> Result<u64> {
            let mut sent = 0u64;
            loop {
                let batch_opt = {
                    let guard = rx_c.lock().unwrap();
                    guard.recv().ok()
                };
                match batch_opt {
                    Some(payload) => {
                        sent += post_bulk_batch(&client_c, &url_c, payload)?;
                    }
                    None => break,
                }
            }
            Ok(sent)
        }));
    }
    // Drop parent's Arc<Mutex<Receiver>> handle so `tx.send()` disconnects immediately if both senders exit on error.
    drop(rx);

    let mut buf = Vec::with_capacity(batch_bytes + 512 * 1024);
    let mut meta_line = String::with_capacity(256);
    let mut doc_line = String::with_capacity(65536);
    let mut shard_queued = 0u64;
    let mut shard_skipped = 0u64;

    let read_result: Result<()> = (|| {
        loop {
            if stop_flag.load(Ordering::Relaxed) {
                break;
            }
            meta_line.clear();
            if reader.read_line(&mut meta_line)? == 0 {
                break;
            }
            if meta_line.trim().is_empty() {
                continue;
            }
            doc_line.clear();
            if reader.read_line(&mut doc_line)? == 0 {
                break;
            }

            // Fast zero-Map rejection for redirect documents (~65% of rows in 2026 CirrusSearch dumps)
            if !include_redirects
                && (doc_line.contains("\"page_type\":\"redirect\"")
                    || doc_line.contains("\"page_type\": \"redirect\""))
            {
                if let Ok(chk) = serde_json::from_str::<FastPageTypeCheck>(&doc_line) {
                    if chk.page_type.as_deref() == Some("redirect") {
                        shard_skipped += 1;
                        global_skipped.fetch_add(1, Ordering::Relaxed);
                        continue;
                    }
                }
            }

            let meta: MetaLine = serde_json::from_str(&meta_line)
                .with_context(|| format!("Invalid bulk action line in {}", shard_path.display()))?;
            let mut doc_val: Value = serde_json::from_str(&doc_line)
                .with_context(|| format!("Invalid document JSON in {}", shard_path.display()))?;

            let doc_obj = match doc_val.as_object_mut() {
                Some(m) => m,
                None => continue,
            };

            if !include_redirects
                && doc_obj.get("page_type").and_then(|v| v.as_str()) == Some("redirect")
            {
                shard_skipped += 1;
                global_skipped.fetch_add(1, Ordering::Relaxed);
                continue;
            }

            // Strip Hive partition metadata not mapped in MediaWiki CirrusSearch
            doc_obj.remove("index_name");
            if strip_source_text {
                doc_obj.remove("source_text");
            }

            let doc_id = meta
                .index
                .map(|ix| ix.id)
                .or_else(|| doc_obj.get("page_id").cloned())
                .ok_or_else(|| anyhow!("Document missing both _id and page_id"))?;

            serde_json::to_writer(&mut buf, &serde_json::json!({ "index": { "_id": doc_id } }))?;
            buf.push(b'\n');
            serde_json::to_writer(&mut buf, &doc_obj)?;
            buf.push(b'\n');

            shard_queued += 1;
            let total_now = global_indexed.fetch_add(1, Ordering::Relaxed) + 1;
            if total_now % 2000 == 0 {
                pb.set_message(format!(
                    "{} articles indexed ({} redirect rows skipped)",
                    total_now,
                    global_skipped.load(Ordering::Relaxed)
                ));
            }

            if let Some(lim) = limit_docs {
                if total_now >= lim {
                    stop_flag.store(true, Ordering::Relaxed);
                    break;
                }
            }

            if buf.len() >= batch_bytes {
                let ready = std::mem::replace(
                    &mut buf,
                    Vec::with_capacity(batch_bytes + 512 * 1024),
                );
                if tx.send(ready).is_err() {
                    bail!("OpenSearch _bulk uploader thread terminated unexpectedly");
                }
            }
        }

        if !buf.is_empty() && tx.send(buf).is_err() {
            bail!("OpenSearch _bulk uploader thread terminated unexpectedly on final flush");
        }
        Ok(())
    })();

    drop(tx);

    let mut confirmed_sent = 0u64;
    for h in sender_handles {
        let n = h
            .join()
            .map_err(|_| anyhow!("OpenSearch uploader thread panicked"))??;
        confirmed_sent += n;
    }
    read_result?;

    let _ = shard_queued;
    Ok((confirmed_sent, shard_skipped))
}

#[allow(clippy::too_many_arguments)]
pub fn cmd_import_cirrus(
    input: &Path,
    os_url: &str,
    index_name: &str,
    shard_workers: usize,
    batch_mb: usize,
    include_redirects: bool,
    strip_source_text: bool,
    limit_docs: Option<u64>,
    reset_checkpoint: bool,
) -> Result<()> {
    let shards = collect_input_shards(input)?;
    let client = build_os_client()?;

    // Verify target OpenSearch index/alias exists
    let check_url = format!("{}/{}", os_url.trim_end_matches('/'), index_name);
    let check_resp = client
        .get(&check_url)
        .send()
        .with_context(|| format!("Connecting to OpenSearch at {check_url}"))?;
    if !check_resp.status().is_success() {
        bail!(
            "Target OpenSearch index/alias `{index_name}` not found at {check_url} (HTTP {}). Start the MediaWiki Docker stack first so UpdateSearchIndexConfig creates the mappings.",
            check_resp.status()
        );
    }

    let ckpt_dir = if input.is_dir() {
        input.to_path_buf()
    } else {
        input.parent().unwrap_or_else(|| Path::new(".")).to_path_buf()
    };
    let ckpt_path = ckpt_dir.join(".import_cirrus_checkpoint.json");
    let ckpt_initial: CirrusCheckpoint = if !reset_checkpoint && ckpt_path.exists() {
        serde_json::from_slice(&fs::read(&ckpt_path)?).unwrap_or_default()
    } else {
        CirrusCheckpoint::default()
    };

    let global_indexed = Arc::new(AtomicU64::new(ckpt_initial.indexed_docs));
    let global_skipped = Arc::new(AtomicU64::new(ckpt_initial.skipped_redirects));
    let stop_flag = Arc::new(AtomicBool::new(false));
    let ckpt_mutex = Arc::new(Mutex::new(ckpt_initial));

    let bulk_url = format!("{}/{}/_bulk", os_url.trim_end_matches('/'), index_name);
    let batch_bytes = batch_mb.clamp(1, 64) * 1024 * 1024;

    println!(
        "Tuning `{index_name}` for bulk ingestion ({} shard file(s), {} parallel shard workers)...",
        shards.len(),
        shard_workers
    );
    tune_index_for_bulk(&client, os_url, index_name, true)?;

    let already_done = shards
        .iter()
        .filter(|p| {
            let name = p
                .file_name()
                .unwrap_or_default()
                .to_string_lossy()
                .to_string();
            ckpt_mutex.lock().unwrap().completed_shards.contains(&name)
        })
        .count() as u64;

    let pb = ProgressBar::new(shards.len() as u64);
    pb.set_style(
        ProgressStyle::with_template(
            "Cirrus Import [{bar:36.cyan/blue}] {pos}/{len} shards (ETA {eta}) | {msg}",
        )?
        .progress_chars("=> "),
    );
    if already_done > 0 {
        pb.set_position(already_done);
        pb.reset_eta();
    }

    let pool = rayon::ThreadPoolBuilder::new()
        .num_threads(shard_workers.clamp(1, 16))
        .build()?;

    let import_res = pool.install(|| -> Result<()> {
        shards.par_iter().try_for_each(|shard_path| -> Result<()> {
            if stop_flag.load(Ordering::Relaxed) {
                return Ok(());
            }
            let shard_name = shard_path
                .file_name()
                .unwrap_or_default()
                .to_string_lossy()
                .to_string();

            {
                let guard = ckpt_mutex.lock().unwrap();
                if guard.completed_shards.contains(&shard_name) {
                    return Ok(());
                }
            }

            let (_sent, _skipped) = process_one_shard(
                shard_path,
                &client,
                &bulk_url,
                include_redirects,
                strip_source_text,
                batch_bytes,
                limit_docs,
                &global_indexed,
                &global_skipped,
                &stop_flag,
                &pb,
            )?;

            // Only mark shard complete in checkpoint if we didn't stop mid-shard due to --limit-docs
            if limit_docs.is_none() || !stop_flag.load(Ordering::Relaxed) {
                let mut guard = ckpt_mutex.lock().unwrap();
                guard.completed_shards.insert(shard_name);
                guard.indexed_docs = global_indexed.load(Ordering::Relaxed);
                guard.skipped_redirects = global_skipped.load(Ordering::Relaxed);
                fs::write(&ckpt_path, serde_json::to_vec_pretty(&*guard)?)?;
            }
            pb.inc(1);
            Ok(())
        })
    });

    println!("Restoring `{index_name}` refresh_interval & refreshing search segments...");
    let _ = tune_index_for_bulk(&client, os_url, index_name, false);

    import_res?;

    pb.finish_with_message(format!(
        "Done! {} primary articles indexed ({} redirect rows skipped).",
        global_indexed.load(Ordering::Relaxed),
        global_skipped.load(Ordering::Relaxed)
    ));
    Ok(())
}
