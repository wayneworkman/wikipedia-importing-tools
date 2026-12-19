use anyhow::{anyhow, bail, Context, Result};
use indicatif::{MultiProgress, ProgressBar, ProgressStyle};
use regex::Regex;
use reqwest::blocking::Client;
use reqwest::header::{CONTENT_LENGTH, CONTENT_RANGE, RANGE, USER_AGENT};
use reqwest::StatusCode;
use std::fs::{self, OpenOptions};
use std::io::{Read, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Arc;
use std::thread;
use std::time::Duration;

const WIKI_ENWIKI_BASE: &str = "https://dumps.wikimedia.org/enwiki/";
const WIKI_CIRRUS_BASE: &str = "https://dumps.wikimedia.org/other/cirrus_search_index/";
const CLIENT_UA: &str = "wikipedia-importing-tools/0.2 (offline Wikipedia mirror CLI; https://github.com/wayneworkman/wikipedia-importing-tools)";

#[derive(Debug, Clone)]
pub struct ResolvedXmlDump {
    pub date: String,
    pub xml_url: String,
    pub xml_filename: String,
    pub index_url: String,
    pub index_filename: String,
}

#[derive(Debug, Clone)]
pub struct CirrusShard {
    pub filename: String,
    pub url: String,
    pub size_hint: Option<u64>,
}

#[derive(Debug, Clone)]
pub struct ResolvedCirrusDump {
    pub date: String,
    pub dir_url: String,
    pub shards: Vec<CirrusShard>,
}

pub fn build_http_client() -> Result<Client> {
    Client::builder()
        .user_agent(CLIENT_UA)
        .connect_timeout(Duration::from_secs(20))
        .timeout(None)
        .build()
        .context("Failed to build HTTP client")
}

fn fetch_text_with_retry(client: &Client, url: &str) -> Result<String> {
    let mut last_err = None;
    for attempt in 1..=5 {
        match client.get(url).send() {
            Ok(resp) if resp.status().is_success() => {
                return resp.text().with_context(|| format!("Reading body from {url}"));
            }
            Ok(resp) => {
                last_err = Some(anyhow!("HTTP {} for {}", resp.status(), url));
            }
            Err(e) => {
                last_err = Some(anyhow!(e));
            }
        }
        thread::sleep(Duration::from_secs(attempt * 2));
    }
    Err(last_err.unwrap_or_else(|| anyhow!("Failed fetching {url}")))
}

pub fn resolve_latest_xml_dump(client: &Client, requested_date: Option<&str>) -> Result<ResolvedXmlDump> {
    let dates: Vec<String> = if let Some(d) = requested_date {
        vec![d.to_string()]
    } else {
        let index_html = fetch_text_with_retry(client, WIKI_ENWIKI_BASE)?;
        let re = Regex::new(r#"href="(\d{8})/""#)?;
        let mut found: Vec<String> = re
            .captures_iter(&index_html)
            .map(|c| c[1].to_string())
            .collect();
        found.sort();
        found.dedup();
        found.reverse();
        found
    };

    for date in dates {
        let dir_url = format!("{WIKI_ENWIKI_BASE}{date}/");
        let html = match fetch_text_with_retry(client, &dir_url) {
            Ok(h) => h,
            Err(_) => continue,
        };
        let xml_filename = format!("enwiki-{date}-pages-articles-multistream.xml.bz2");
        let index_filename = format!("enwiki-{date}-pages-articles-multistream-index.txt.bz2");
        // Ensure both multistream files exist and are linked (completed, not still in progress)
        if html.contains(&format!("/{xml_filename}\"")) && html.contains(&format!("/{index_filename}\"")) {
            return Ok(ResolvedXmlDump {
                xml_url: format!("{dir_url}{xml_filename}"),
                index_url: format!("{dir_url}{index_filename}"),
                date,
                xml_filename,
                index_filename,
            });
        }
    }

    bail!("No completed enwiki pages-articles-multistream XML dump found")
}

pub fn resolve_latest_cirrus_dump(client: &Client, requested_date: Option<&str>) -> Result<ResolvedCirrusDump> {
    let dates: Vec<String> = if let Some(d) = requested_date {
        vec![d.to_string()]
    } else {
        let index_html = fetch_text_with_retry(client, WIKI_CIRRUS_BASE)?;
        let re = Regex::new(r#"href="(\d{8})/""#)?;
        let mut found: Vec<String> = re
            .captures_iter(&index_html)
            .map(|c| c[1].to_string())
            .collect();
        found.sort();
        found.dedup();
        found.reverse();
        found
    };

    let shard_re = Regex::new(
        r#"href="(enwiki_content-\d{8}-\d+\.json\.bz2)"[^\r\n]*?(\d+)\s*$"#,
    )?;
    let shard_fallback_re = Regex::new(r#"href="(enwiki_content-\d{8}-\d+\.json\.bz2)""#)?;

    for date in dates {
        let dir_url = format!("{WIKI_CIRRUS_BASE}{date}/index_name%3Denwiki_content/");
        let html = match fetch_text_with_retry(client, &dir_url) {
            Ok(h) => h,
            Err(_) => continue,
        };
        if !html.contains("href=\"_SUCCESS\"") {
            continue;
        }
        let mut shards = Vec::new();
        for line in html.lines() {
            if let Some(cap) = shard_re.captures(line.trim()) {
                let filename = cap[1].to_string();
                let size_hint = cap[2].parse::<u64>().ok();
                let url = format!("{dir_url}{filename}");
                shards.push(CirrusShard {
                    filename,
                    url,
                    size_hint,
                });
            } else if let Some(cap) = shard_fallback_re.captures(line) {
                let filename = cap[1].to_string();
                let url = format!("{dir_url}{filename}");
                shards.push(CirrusShard {
                    filename,
                    url,
                    size_hint: None,
                });
            }
        }
        shards.sort_by(|a, b| a.filename.cmp(&b.filename));
        shards.dedup_by(|a, b| a.filename == b.filename);
        if !shards.is_empty() {
            return Ok(ResolvedCirrusDump {
                date,
                dir_url,
                shards,
            });
        }
    }

    bail!("No completed (_SUCCESS) enwiki_content CirrusSearch dump found at {WIKI_CIRRUS_BASE}")
}

pub fn cmd_list_dumps(xml_date: Option<&str>, cirrus_date: Option<&str>) -> Result<()> {
    let client = build_http_client()?;
    let xml = resolve_latest_xml_dump(&client, xml_date)?;
    let cirrus = resolve_latest_cirrus_dump(&client, cirrus_date)?;

    let total_cirrus_bytes: u64 = cirrus.shards.iter().filter_map(|s| s.size_hint).sum();

    println!("=== Latest Completed English Wikipedia XML Dump ({}) ===", xml.date);
    println!("  Multistream XML  : {}", xml.xml_url);
    println!("  Multistream Index: {}", xml.index_url);
    println!();
    println!(
        "=== Latest Completed CirrusSearch OpenSearch Dump ({}) ===",
        cirrus.date
    );
    println!("  Directory        : {}", cirrus.dir_url);
    println!(
        "  Shards           : {} files (~{:.2} GiB compressed)",
        cirrus.shards.len(),
        total_cirrus_bytes as f64 / (1024.0 * 1024.0 * 1024.0)
    );
    if let (Some(first), Some(last)) = (cirrus.shards.first(), cirrus.shards.last()) {
        println!("  Range            : {} .. {}", first.filename, last.filename);
    }
    Ok(())
}

#[derive(Clone)]
struct DownloadTask {
    url: String,
    dest: PathBuf,
    label: String,
    size_hint: Option<u64>,
}

fn probe_remote_length(client: &Client, url: &str) -> Option<u64> {
    let resp = client.head(url).send().ok()?;
    if !resp.status().is_success() {
        return None;
    }
    resp.headers()
        .get(CONTENT_LENGTH)?
        .to_str()
        .ok()?
        .parse::<u64>()
        .ok()
}

fn download_one_resumable(client: &Client, task: &DownloadTask, mp: &MultiProgress) -> Result<()> {
    if let Some(parent) = task.dest.parent() {
        fs::create_dir_all(parent)?;
    }

    let expected_len = task.size_hint.or_else(|| probe_remote_length(client, &task.url));
    if let (Ok(meta), Some(exp)) = (fs::metadata(&task.dest), expected_len) {
        if exp > 0 && meta.len() == exp {
            mp.println(format!("[skip] {} already complete ({:.1} MiB)", task.label, exp as f64 / 1048576.0))?;
            return Ok(());
        }
    }

    let part_path = PathBuf::from(format!("{}.part", task.dest.display()));
    let pb = mp.add(ProgressBar::new(expected_len.unwrap_or(0)));
    pb.set_style(
        ProgressStyle::with_template(
            "{prefix:<36} [{bar:30.cyan/blue}] {bytes}/{total_bytes} ({bytes_per_sec}, ETA {eta})",
        )?
        .progress_chars("=> "),
    );
    pb.set_prefix(task.label.clone());

    for attempt in 1..=8 {
        let existing_len = fs::metadata(&part_path).map(|m| m.len()).unwrap_or(0);
        if let Some(exp) = expected_len {
            if existing_len == exp && exp > 0 {
                fs::rename(&part_path, &task.dest)?;
                pb.finish_and_clear();
                mp.println(format!("[done] {}", task.label))?;
                return Ok(());
            }
        }

        let mut req = client.get(&task.url).header(USER_AGENT, CLIENT_UA);
        if existing_len > 0 {
            req = req.header(RANGE, format!("bytes={existing_len}-"));
        }

        let resp_res = req.send();
        let mut resp = match resp_res {
            Ok(r) => r,
            Err(e) => {
                pb.set_message(format!("retry {attempt} ({e})"));
                thread::sleep(Duration::from_secs(attempt * 3));
                continue;
            }
        };

        let status = resp.status();
        if status == StatusCode::TOO_MANY_REQUESTS || status.is_server_error() {
            thread::sleep(Duration::from_secs(attempt * 5));
            continue;
        }
        if status == StatusCode::RANGE_NOT_SATISFIABLE {
            // Either already complete or stale .part larger than remote
            let _ = fs::remove_file(&part_path);
            continue;
        }
        if !status.is_success() {
            pb.finish_and_clear();
            bail!("HTTP {} downloading {}", status, task.url);
        }

        let append = status == StatusCode::PARTIAL_CONTENT && existing_len > 0;
        let start_offset = if append { existing_len } else { 0 };

        if let Some(total) = expected_len.or_else(|| {
            if append {
                resp.headers()
                    .get(CONTENT_RANGE)
                    .and_then(|v| v.to_str().ok())
                    .and_then(|s| s.rsplit('/').next())
                    .and_then(|n| n.parse::<u64>().ok())
            } else {
                resp.content_length()
            }
        }) {
            pb.set_length(total);
        }
        pb.set_position(start_offset);

        let mut file = OpenOptions::new()
            .create(true)
            .write(true)
            .append(append)
            .truncate(!append)
            .open(&part_path)
            .with_context(|| format!("Opening {}", part_path.display()))?;

        let mut buf = vec![0u8; 1024 * 1024];
        let mut stream_err = None;
        loop {
            match resp.read(&mut buf) {
                Ok(0) => break,
                Ok(n) => {
                    if let Err(e) = file.write_all(&buf[..n]) {
                        stream_err = Some(anyhow!(e));
                        break;
                    }
                    pb.inc(n as u64);
                }
                Err(e) => {
                    stream_err = Some(anyhow!(e));
                    break;
                }
            }
        }
        let _ = file.flush();

        if let Some(e) = stream_err {
            mp.println(format!(
                "[warn] {} interrupted ({e}), resuming (attempt {attempt}/8)...",
                task.label
            ))?;
            thread::sleep(Duration::from_secs(attempt * 3));
            continue;
        }

        let final_len = fs::metadata(&part_path)?.len();
        if let Some(exp) = expected_len {
            if exp > 0 && final_len != exp {
                mp.println(format!(
                    "[warn] {} short read ({final_len}/{exp}), resuming...",
                    task.label
                ))?;
                thread::sleep(Duration::from_secs(2));
                continue;
            }
        }

        fs::rename(&part_path, &task.dest)?;
        pb.finish_and_clear();
        mp.println(format!(
            "[done] {} ({:.1} MiB)",
            task.label,
            final_len as f64 / 1048576.0
        ))?;
        return Ok(());
    }

    pb.finish_and_clear();
    bail!("Exhausted retries downloading {}", task.url)
}

pub fn cmd_download(
    dumps_dir: &Path,
    xml_date: Option<&str>,
    cirrus_date: Option<&str>,
    skip_xml: bool,
    skip_cirrus: bool,
    max_cirrus_shards: Option<usize>,
    concurrency: usize,
) -> Result<(Option<ResolvedXmlDump>, Option<ResolvedCirrusDump>)> {
    let client = build_http_client()?;
    fs::create_dir_all(dumps_dir)?;

    let mut tasks = Vec::new();

    let resolved_xml = if !skip_xml {
        let xml = resolve_latest_xml_dump(&client, xml_date)?;
        let xml_dir = dumps_dir.join(format!("enwiki_{}", xml.date));
        tasks.push(DownloadTask {
            url: xml.index_url.clone(),
            dest: xml_dir.join(&xml.index_filename),
            label: xml.index_filename.clone(),
            size_hint: None,
        });
        tasks.push(DownloadTask {
            url: xml.xml_url.clone(),
            dest: xml_dir.join(&xml.xml_filename),
            label: xml.xml_filename.clone(),
            size_hint: None,
        });
        Some(xml)
    } else {
        None
    };

    let resolved_cirrus = if !skip_cirrus {
        let cirrus = resolve_latest_cirrus_dump(&client, cirrus_date)?;
        let cirrus_dir = dumps_dir.join(format!("cirrus_{}", cirrus.date));
        let limit = max_cirrus_shards.unwrap_or(cirrus.shards.len());
        for shard in cirrus.shards.iter().take(limit) {
            tasks.push(DownloadTask {
                url: shard.url.clone(),
                dest: cirrus_dir.join(&shard.filename),
                label: shard.filename.clone(),
                size_hint: shard.size_hint,
            });
        }
        Some(cirrus)
    } else {
        None
    };

    if tasks.is_empty() {
        println!("Nothing requested to download.");
        return Ok((resolved_xml, resolved_cirrus));
    }

    let workers = concurrency.clamp(1, 4);
    println!(
        "Queued {} file(s) -> {} (concurrency = {} polite Wikimedia streams)",
        tasks.len(),
        dumps_dir.display(),
        workers
    );

    let mp = Arc::new(MultiProgress::new());
    let tasks = Arc::new(tasks);
    let next_idx = Arc::new(AtomicUsize::new(0));
    let mut handles = Vec::with_capacity(workers);

    for _ in 0..workers {
        let client_c = client.clone();
        let tasks_c = Arc::clone(&tasks);
        let idx_c = Arc::clone(&next_idx);
        let mp_c = Arc::clone(&mp);
        handles.push(thread::spawn(move || -> Result<()> {
            loop {
                let i = idx_c.fetch_add(1, Ordering::SeqCst);
                if i >= tasks_c.len() {
                    break;
                }
                download_one_resumable(&client_c, &tasks_c[i], &mp_c)?;
            }
            Ok(())
        }));
    }

    for h in handles {
        h.join().map_err(|_| anyhow!("Download worker thread panicked"))??;
    }

    println!("All requested downloads complete in {}.", dumps_dir.display());
    Ok((resolved_xml, resolved_cirrus))
}
