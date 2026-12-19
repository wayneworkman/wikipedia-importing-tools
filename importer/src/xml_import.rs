use anyhow::{anyhow, bail, Context, Result};
use bzip2::read::{BzDecoder, MultiBzDecoder};
use indicatif::{ProgressBar, ProgressStyle};
use mysql::prelude::*;
use mysql::{Opts, Pool};
use quick_xml::events::Event;
use quick_xml::Reader;
use rayon::prelude::*;
use serde::{Deserialize, Serialize};
use std::collections::{BTreeSet, HashMap, HashSet};
use std::fs::{self, File};
use std::io::{BufRead, BufReader, BufWriter, Read, Write};
use std::os::unix::fs::FileExt;
use std::path::{Path, PathBuf};
use std::thread;

#[derive(Debug, Clone)]
pub struct NamespaceMap {
    pub id_to_name: HashMap<i32, String>,
    pub lower_to_id: HashMap<String, i32>,
}

impl Default for NamespaceMap {
    fn default() -> Self {
        let mut map = Self {
            id_to_name: HashMap::new(),
            lower_to_id: HashMap::new(),
        };
        // Standard English Wikipedia defaults in case a fragment lacks <siteinfo>
        let defaults = [
            (-2, "Media"),
            (-1, "Special"),
            (0, ""),
            (1, "Talk"),
            (2, "User"),
            (3, "User talk"),
            (4, "Wikipedia"),
            (5, "Wikipedia talk"),
            (6, "File"),
            (7, "File talk"),
            (8, "MediaWiki"),
            (9, "MediaWiki talk"),
            (10, "Template"),
            (11, "Template talk"),
            (12, "Help"),
            (13, "Help talk"),
            (14, "Category"),
            (15, "Category talk"),
            (100, "Portal"),
            (101, "Portal talk"),
            (118, "Draft"),
            (119, "Draft talk"),
            (126, "MOS"),
            (127, "MOS talk"),
            (710, "TimedText"),
            (711, "TimedText talk"),
            (828, "Module"),
            (829, "Module talk"),
            (1728, "Event"),
            (1729, "Event talk"),
        ];
        for (id, name) in defaults {
            map.insert(id, name);
        }
        for (alias, id) in [
            ("wp", 4),
            ("wt", 5),
            ("project", 4),
            ("project_talk", 5),
            ("image", 6),
            ("image_talk", 7),
        ] {
            map.lower_to_id.insert(alias.to_string(), id);
        }
        map
    }
}

impl NamespaceMap {
    pub fn insert(&mut self, id: i32, name: &str) {
        self.id_to_name.insert(id, name.to_string());
        if !name.is_empty() {
            let norm = name.to_lowercase().replace(' ', "_");
            self.lower_to_id.insert(norm, id);
            self.lower_to_id.insert(name.to_lowercase(), id);
        }
    }

    /// Convert full XML `<title>` into MediaWiki DB key (`page_title`) without namespace prefix.
    pub fn to_db_title(&self, ns: i32, full_title: &str) -> String {
        let stripped = if ns != 0 {
            if let Some(ns_name) = self.id_to_name.get(&ns) {
                let prefix_space = format!("{ns_name}:");
                let prefix_under = format!("{}:", ns_name.replace(' ', "_"));
                if let Some(rest) = full_title.strip_prefix(&prefix_space) {
                    rest
                } else if let Some(rest) = full_title.strip_prefix(&prefix_under) {
                    rest
                } else if let Some((head, rest)) = full_title.split_once(':') {
                    let head_norm = head.trim().to_lowercase().replace(' ', "_");
                    if self.lower_to_id.get(&head_norm).copied() == Some(ns) {
                        rest
                    } else {
                        full_title
                    }
                } else {
                    full_title
                }
            } else {
                full_title
            }
        } else {
            full_title
        };
        stripped.trim().replace(' ', "_")
    }

    /// Parse `<redirect title="..." />` target into `(rd_namespace, rd_title, rd_fragment)`.
    pub fn parse_redirect_target(&self, raw_target: &str) -> (i32, String, String) {
        let trimmed = raw_target.trim().trim_start_matches(':').trim();
        let (before_hash, fragment) = match trimmed.split_once('#') {
            Some((t, f)) => (t.trim(), f.trim().to_string()),
            None => (trimmed, String::new()),
        };

        if let Some((prefix, rest)) = before_hash.split_once(':') {
            let p_norm = prefix.trim().to_lowercase().replace(' ', "_");
            if let Some(&ns_id) = self.lower_to_id.get(&p_norm) {
                let db_key = rest.trim().replace(' ', "_");
                if !db_key.is_empty() {
                    return (ns_id, db_key, fragment);
                }
            }
        }
        (0, before_hash.replace(' ', "_"), fragment)
    }
}

#[derive(Debug, Clone)]
pub struct ParsedPage {
    pub page_id: u64,
    pub ns: i32,
    pub db_title: String,
    pub redirect_target: Option<(i32, String, String)>,
    pub rev_id: u64,
    pub parent_id: u64,
    pub timestamp_mw14: [u8; 14],
    pub minor: u8,
    pub model: String,
    pub sha1: String,
    pub text: Vec<u8>,
}

impl ParsedPage {
    pub fn page_random(&self) -> f64 {
        // Deterministic pseudo-random [0, 1) value derived from page_id (SplitMix64)
        let mut z = self.page_id.wrapping_add(0x9e3779b97f4a7c15);
        z = (z ^ (z >> 30)).wrapping_mul(0xbf58476d1ce4e5b9);
        z = (z ^ (z >> 27)).wrapping_mul(0x94d049bb133111eb);
        z = z ^ (z >> 31);
        (z >> 11) as f64 * (1.0 / ((1u64 << 53) as f64))
    }
}

/// Format ISO-8601 `2026-11-22T19:12:54Z` -> 14-byte MediaWiki binary timestamp `20261122191254`.
pub fn iso_to_mw14(iso: &str) -> [u8; 14] {
    let mut out = *b"20260101000000";
    let mut idx = 0;
    for b in iso.bytes() {
        if b.is_ascii_digit() {
            out[idx] = b;
            idx += 1;
            if idx == 14 {
                break;
            }
        }
    }
    out
}

/// Escape arbitrary bytes for MariaDB `LOAD DATA INFILE ... CHARACTER SET binary FIELDS TERMINATED BY '\t' ESCAPED BY '\\' LINES TERMINATED BY '\n'`.
pub fn write_escaped_tsv_bytes(bytes: &[u8], out: &mut Vec<u8>) {
    for &b in bytes {
        match b {
            0 => out.extend_from_slice(b"\\0"),
            b'\t' => out.extend_from_slice(b"\\t"),
            b'\n' => out.extend_from_slice(b"\\n"),
            b'\r' => out.extend_from_slice(b"\\r"),
            b'\\' => out.extend_from_slice(b"\\\\"),
            other => out.push(other),
        }
    }
}

/// Parse `<siteinfo><namespaces>...</namespaces></siteinfo>` from XML bytes.
pub fn parse_siteinfo_namespaces(xml_bytes: &[u8]) -> NamespaceMap {
    let mut ns_map = NamespaceMap::default();
    let mut reader = Reader::from_reader(xml_bytes);
    reader.config_mut().check_end_names = false;

    let mut buf = Vec::new();
    let mut in_ns = false;
    let mut cur_key: Option<i32> = None;
    let mut cur_name = String::new();

    loop {
        match reader.read_event_into(&mut buf) {
            Ok(Event::Start(e)) if e.name().as_ref() == b"namespace" => {
                in_ns = true;
                cur_name.clear();
                cur_key = None;
                for attr in e.attributes().flatten() {
                    if attr.key.as_ref() == b"key" {
                        if let Ok(s) = std::str::from_utf8(&attr.value) {
                            cur_key = s.trim().parse::<i32>().ok();
                        }
                    }
                }
            }
            Ok(Event::Empty(e)) if e.name().as_ref() == b"namespace" => {
                for attr in e.attributes().flatten() {
                    if attr.key.as_ref() == b"key" {
                        if let Ok(s) = std::str::from_utf8(&attr.value) {
                            if let Ok(k) = s.trim().parse::<i32>() {
                                ns_map.insert(k, "");
                            }
                        }
                    }
                }
            }
            Ok(Event::Text(e)) if in_ns => {
                if let Ok(s) = e.unescape() {
                    cur_name.push_str(&s);
                }
            }
            Ok(Event::End(e)) if e.name().as_ref() == b"namespace" => {
                if let Some(k) = cur_key.take() {
                    ns_map.insert(k, cur_name.trim());
                }
                in_ns = false;
            }
            Ok(Event::End(e)) if e.name().as_ref() == b"siteinfo" => break,
            Ok(Event::Eof) | Err(_) => break,
            _ => {}
        }
        buf.clear();
    }
    ns_map
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum XmlField {
    None,
    PageTitle,
    PageNs,
    PageId,
    RevId,
    RevParentId,
    RevTimestamp,
    RevModel,
    RevSha1,
    RevText,
}

/// Parse all `<page>...</page>` records from a decompressed XML chunk (works on both full XML and rootless multistream blocks).
pub fn parse_pages_from_xml_chunk(xml_bytes: &[u8], ns_map: &NamespaceMap) -> Result<Vec<ParsedPage>> {
    let mut reader = Reader::from_reader(xml_bytes);
    reader.config_mut().check_end_names = false;

    let mut pages = Vec::with_capacity(128);
    let mut buf = Vec::with_capacity(8192);

    let mut in_page = false;
    let mut in_rev = false;
    let mut in_contributor = false;
    let mut field = XmlField::None;

    let mut title = String::new();
    let mut ns_str = String::new();
    let mut page_id_str = String::new();
    let mut redirect_raw: Option<String> = None;
    let mut rev_id_str = String::new();
    let mut parent_id_str = String::new();
    let mut ts_str = String::new();
    let mut minor = 0u8;
    let mut model = String::new();
    let mut sha1 = String::new();
    let mut text = String::new();

    loop {
        match reader.read_event_into(&mut buf) {
            Ok(Event::Start(e)) => {
                let name = e.name();
                match name.as_ref() {
                    b"page" => {
                        in_page = true;
                        in_rev = false;
                        in_contributor = false;
                        field = XmlField::None;
                        title.clear();
                        ns_str.clear();
                        page_id_str.clear();
                        redirect_raw = None;
                        rev_id_str.clear();
                        parent_id_str.clear();
                        ts_str.clear();
                        minor = 0;
                        model.clear();
                        sha1.clear();
                        text.clear();
                    }
                    b"revision" if in_page => {
                        in_rev = true;
                        field = XmlField::None;
                    }
                    b"contributor" if in_rev => {
                        in_contributor = true;
                        field = XmlField::None;
                    }
                    b"title" if in_page && !in_rev => field = XmlField::PageTitle,
                    b"ns" if in_page && !in_rev => field = XmlField::PageNs,
                    b"id" if in_page && !in_rev => field = XmlField::PageId,
                    b"id" if in_rev && !in_contributor => field = XmlField::RevId,
                    b"parentid" if in_rev => field = XmlField::RevParentId,
                    b"timestamp" if in_rev => field = XmlField::RevTimestamp,
                    b"model" if in_rev => field = XmlField::RevModel,
                    b"sha1" if in_rev => field = XmlField::RevSha1,
                    b"text" if in_rev => {
                        text.clear();
                        field = XmlField::RevText;
                    }
                    b"redirect" if in_page && !in_rev => {
                        for attr in e.attributes().flatten() {
                            if attr.key.as_ref() == b"title" {
                                if let Ok(v) = attr.unescape_value() {
                                    redirect_raw = Some(v.into_owned());
                                }
                            }
                        }
                    }
                    b"minor" if in_rev => {
                        minor = 1;
                    }
                    _ => {
                        field = XmlField::None;
                    }
                }
            }
            Ok(Event::Empty(e)) => {
                let name = e.name();
                match name.as_ref() {
                    b"redirect" if in_page && !in_rev => {
                        for attr in e.attributes().flatten() {
                            if attr.key.as_ref() == b"title" {
                                if let Ok(v) = attr.unescape_value() {
                                    redirect_raw = Some(v.into_owned());
                                }
                            }
                        }
                    }
                    b"minor" if in_rev => {
                        minor = 1;
                    }
                    b"text" if in_rev => {
                        text.clear();
                    }
                    _ => {}
                }
            }
            Ok(Event::Text(e)) => {
                let target = match field {
                    XmlField::PageTitle => Some(&mut title),
                    XmlField::PageNs => Some(&mut ns_str),
                    XmlField::PageId => Some(&mut page_id_str),
                    XmlField::RevId => Some(&mut rev_id_str),
                    XmlField::RevParentId => Some(&mut parent_id_str),
                    XmlField::RevTimestamp => Some(&mut ts_str),
                    XmlField::RevModel => Some(&mut model),
                    XmlField::RevSha1 => Some(&mut sha1),
                    XmlField::RevText => Some(&mut text),
                    XmlField::None => None,
                };
                if let Some(t) = target {
                    t.push_str(&e.unescape().context("Invalid XML text/entity in page")?);
                }
            }
            Ok(Event::CData(e)) => {
                if field == XmlField::RevText {
                    text.push_str(std::str::from_utf8(e.as_ref()).context("Invalid UTF-8 in CDATA")?);
                }
            }
            Ok(Event::End(e)) => {
                let name = e.name();
                match name.as_ref() {
                    b"contributor" => in_contributor = false,
                    b"revision" => {
                        in_rev = false;
                        field = XmlField::None;
                    }
                    b"page" if in_page => {
                        in_page = false;
                        field = XmlField::None;
                        if let (Ok(page_id), Ok(rev_id)) = (
                            page_id_str.trim().parse::<u64>(),
                            rev_id_str.trim().parse::<u64>(),
                        ) {
                            let ns = ns_str.trim().parse::<i32>().unwrap_or(0);
                            let db_title = ns_map.to_db_title(ns, &title);
                            let parent_id = parent_id_str.trim().parse::<u64>().unwrap_or(0);
                            let timestamp_mw14 = iso_to_mw14(ts_str.trim());
                            let model_clean = if model.trim().is_empty() {
                                "wikitext".to_string()
                            } else {
                                model.trim().to_string()
                            };
                            let redirect_target = redirect_raw
                                .as_deref()
                                .map(|rt| ns_map.parse_redirect_target(rt));
                            pages.push(ParsedPage {
                                page_id,
                                ns,
                                db_title,
                                redirect_target,
                                rev_id,
                                parent_id,
                                timestamp_mw14,
                                minor,
                                model: model_clean,
                                sha1: sha1.trim().to_string(),
                                text: std::mem::take(&mut text).into_bytes(),
                            });
                        }
                    }
                    _ => {
                        field = XmlField::None;
                    }
                }
            }
            Ok(Event::Eof) => break,
            Err(e) => bail!("XML parse error at pos {}: {}", reader.error_position(), e),
            _ => {}
        }
        buf.clear();
    }

    Ok(pages)
}

#[derive(Default)]
struct EncodedBatchBuffers {
    page_tsv: Vec<u8>,
    rev_tsv: Vec<u8>,
    slots_tsv: Vec<u8>,
    content_tsv: Vec<u8>,
    text_tsv: Vec<u8>,
    redirect_tsv: Vec<u8>,
}

fn encode_pages_to_tsv(
    pages: &[ParsedPage],
    model_ids: &HashMap<String, u16>,
    main_role_id: u16,
    default_actor_id: u64,
    default_comment_id: u64,
) -> EncodedBatchBuffers {
    let mut b = EncodedBatchBuffers {
        page_tsv: Vec::with_capacity(pages.len() * 96),
        rev_tsv: Vec::with_capacity(pages.len() * 64),
        slots_tsv: Vec::with_capacity(pages.len() * 40),
        content_tsv: Vec::with_capacity(pages.len() * 80),
        text_tsv: Vec::with_capacity(pages.len() * 4096),
        redirect_tsv: Vec::with_capacity(pages.len() * 24),
    };

    let default_wikitext_id = model_ids.get("wikitext").copied().unwrap_or(1);

    for p in pages {
        let model_id = model_ids
            .get(&p.model)
            .copied()
            .unwrap_or(default_wikitext_id);
        let is_redir = u8::from(p.redirect_target.is_some());
        let text_len = p.text.len();

        // 1. text: (old_id, old_text, old_flags)
        let _ = write!(b.text_tsv, "{}\t", p.rev_id);
        write_escaped_tsv_bytes(&p.text, &mut b.text_tsv);
        b.text_tsv.extend_from_slice(b"\tutf-8\n");

        // 2. content: (content_id, content_size, content_sha1, content_model, content_address)
        let _ = write!(b.content_tsv, "{}\t{}\t", p.rev_id, text_len);
        write_escaped_tsv_bytes(p.sha1.as_bytes(), &mut b.content_tsv);
        let _ = writeln!(b.content_tsv, "\t{}\ttt:{}", model_id, p.rev_id);

        // 3. slots: (slot_revision_id, slot_role_id, slot_content_id, slot_origin)
        let _ = writeln!(
            b.slots_tsv,
            "{}\t{}\t{}\t{}",
            p.rev_id, main_role_id, p.rev_id, p.rev_id
        );

        // 4. revision: (rev_id, rev_page, rev_comment_id, rev_actor, rev_timestamp, rev_minor_edit, rev_deleted, rev_len, rev_parent_id, rev_sha1)
        let _ = write!(
            b.rev_tsv,
            "{}\t{}\t{}\t{}\t",
            p.rev_id, p.page_id, default_comment_id, default_actor_id
        );
        b.rev_tsv.extend_from_slice(&p.timestamp_mw14);
        let _ = writeln!(
            b.rev_tsv,
            "\t{}\t0\t{}\t{}",
            p.minor, text_len, p.parent_id
        );

        // 5. page: (page_id, page_namespace, page_title, page_is_redirect, page_is_new, page_random, page_touched, page_latest, page_len, page_content_model)
        let _ = write!(b.page_tsv, "{}\t{}\t", p.page_id, p.ns);
        write_escaped_tsv_bytes(p.db_title.as_bytes(), &mut b.page_tsv);
        let _ = write!(
            b.page_tsv,
            "\t{}\t0\t{:.12}\t",
            is_redir,
            p.page_random()
        );
        b.page_tsv.extend_from_slice(&p.timestamp_mw14);
        let _ = writeln!(
            b.page_tsv,
            "\t{}\t{}\t{}",
            p.rev_id, text_len, p.model
        );

        // 6. redirect: (rd_from, rd_namespace, rd_title, rd_interwiki, rd_fragment)
        if let Some((rd_ns, ref rd_title, ref rd_frag)) = p.redirect_target {
            let _ = write!(b.redirect_tsv, "{}\t{}\t", p.page_id, rd_ns);
            write_escaped_tsv_bytes(rd_title.as_bytes(), &mut b.redirect_tsv);
            b.redirect_tsv.extend_from_slice(b"\t\t");
            write_escaped_tsv_bytes(rd_frag.as_bytes(), &mut b.redirect_tsv);
            b.redirect_tsv.push(b'\n');
        }
    }

    b
}

#[derive(Debug, Default, Serialize, Deserialize)]
struct XmlImportCheckpoint {
    xml_filename: String,
    completed_batches: BTreeSet<usize>,
    total_pages_imported: u64,
}

struct DbImportContext {
    pool: Pool,
    main_role_id: u16,
    default_actor_id: u64,
    default_comment_id: u64,
    rev_has_sha1: bool,
    model_ids: HashMap<String, u16>,
}

impl DbImportContext {
    fn connect(dsn: &str) -> Result<Self> {
        let opts = Opts::from_url(dsn).context("Invalid MariaDB DSN URL")?;
        let pool = Pool::new(opts).context("Failed to create MariaDB connection pool")?;
        let mut conn = pool.get_conn().context("Failed connecting to MariaDB")?;

        conn.query_drop("INSERT IGNORE INTO slot_roles (role_name) VALUES ('main')")?;
        let main_role_id: u16 = conn
            .query_first("SELECT role_id FROM slot_roles WHERE role_name = 'main'")?
            .ok_or_else(|| anyhow!("Missing 'main' slot_role"))?;

        conn.query_drop(
            "INSERT IGNORE INTO actor (actor_user, actor_name) VALUES (NULL, 'WikipediaOfflineDump')",
        )?;
        let default_actor_id: u64 = conn
            .query_first("SELECT actor_id FROM actor WHERE actor_name = 'WikipediaOfflineDump'")?
            .ok_or_else(|| anyhow!("Failed looking up WikipediaOfflineDump actor"))?;

        let existing_comment: Option<u64> =
            conn.query_first("SELECT comment_id FROM comment WHERE comment_hash = 0 AND comment_text = '' LIMIT 1")?;
        let default_comment_id = match existing_comment {
            Some(id) => id,
            None => {
                conn.query_drop(
                    "INSERT INTO comment (comment_hash, comment_text, comment_data) VALUES (0, '', NULL)",
                )?;
                conn.last_insert_id()
            }
        };

        // Check whether MediaWiki 1.47's `revision` table still has `rev_sha1` (dropped in recent MW schemas)
        let rev_cols: Vec<String> = conn
            .query_map("SHOW COLUMNS FROM revision", |row: mysql::Row| {
                row.get::<String, _>(0).unwrap_or_default()
            })?;
        let rev_has_sha1 = rev_cols.iter().any(|c| c == "rev_sha1");

        let mut ctx = Self {
            pool,
            main_role_id,
            default_actor_id,
            default_comment_id,
            rev_has_sha1,
            model_ids: HashMap::new(),
        };
        ctx.refresh_models()?;
        Ok(ctx)
    }

    fn refresh_models(&mut self) -> Result<()> {
        let mut conn = self.pool.get_conn()?;
        let rows: Vec<(u16, Vec<u8>)> =
            conn.query("SELECT model_id, model_name FROM content_models")?;
        for (id, name_bytes) in rows {
            if let Ok(name) = String::from_utf8(name_bytes) {
                self.model_ids.insert(name, id);
            }
        }
        Ok(())
    }

    fn ensure_models<'a, I>(&mut self, models: I) -> Result<()>
    where
        I: IntoIterator<Item = &'a str>,
    {
        let missing: Vec<String> = models
            .into_iter()
            .filter(|m| !self.model_ids.contains_key(*m))
            .map(|m| m.to_string())
            .collect::<HashSet<_>>()
            .into_iter()
            .collect();
        if missing.is_empty() {
            return Ok(());
        }
        let mut conn = self.pool.get_conn()?;
        for m in &missing {
            conn.exec_drop(
                "INSERT IGNORE INTO content_models (model_name) VALUES (?)",
                (m.as_str(),),
            )?;
        }
        drop(conn);
        self.refresh_models()
    }
}

fn write_and_load_batch(
    ctx: &mut DbImportContext,
    batch_idx: usize,
    pages: &[ParsedPage],
    host_tsv_dir: &Path,
    container_import_dir: &str,
) -> Result<()> {
    if pages.is_empty() {
        return Ok(());
    }
    ctx.ensure_models(pages.iter().map(|p| p.model.as_str()))?;

    // Encode TSV buffers in parallel across sub-slices, then write 6 files and bulk-load in parallel
    let chunk_size = (pages.len() / rayon::current_num_threads().max(1)).max(1024);
    let model_ids = &ctx.model_ids;
    let main_role_id = ctx.main_role_id;
    let actor_id = ctx.default_actor_id;
    let comment_id = ctx.default_comment_id;
    let rev_has_sha1 = ctx.rev_has_sha1;

    let encoded_parts: Vec<EncodedBatchBuffers> = pages
        .par_chunks(chunk_size)
        .map(|slice| {
            let mut part = encode_pages_to_tsv(slice, model_ids, main_role_id, actor_id, comment_id);
            if rev_has_sha1 {
                // Rebuild rev_tsv with rev_sha1 appended if running against an older MW schema
                part.rev_tsv.clear();
                for p in slice {
                    let _ = write!(
                        part.rev_tsv,
                        "{}\t{}\t{}\t{}\t",
                        p.rev_id, p.page_id, comment_id, actor_id
                    );
                    part.rev_tsv.extend_from_slice(&p.timestamp_mw14);
                    let _ = write!(
                        part.rev_tsv,
                        "\t{}\t0\t{}\t{}\t",
                        p.minor,
                        p.text.len(),
                        p.parent_id
                    );
                    write_escaped_tsv_bytes(p.sha1.as_bytes(), &mut part.rev_tsv);
                    part.rev_tsv.push(b'\n');
                }
            }
            part
        })
        .collect();

    let rev_cols = if rev_has_sha1 {
        "(`rev_id`, `rev_page`, `rev_comment_id`, `rev_actor`, `rev_timestamp`, `rev_minor_edit`, `rev_deleted`, `rev_len`, `rev_parent_id`, `rev_sha1`)"
    } else {
        "(`rev_id`, `rev_page`, `rev_comment_id`, `rev_actor`, `rev_timestamp`, `rev_minor_edit`, `rev_deleted`, `rev_len`, `rev_parent_id`)"
    };

    let table_specs: [(&str, &str, Box<dyn Fn(&EncodedBatchBuffers) -> &[u8] + Sync>); 6] = [
        (
            "text",
            "(`old_id`, `old_text`, `old_flags`)",
            Box::new(|b| &b.text_tsv),
        ),
        (
            "content",
            "(`content_id`, `content_size`, `content_sha1`, `content_model`, `content_address`)",
            Box::new(|b| &b.content_tsv),
        ),
        (
            "slots",
            "(`slot_revision_id`, `slot_role_id`, `slot_content_id`, `slot_origin`)",
            Box::new(|b| &b.slots_tsv),
        ),
        ("revision", rev_cols, Box::new(|b| &b.rev_tsv)),
        (
            "page",
            "(`page_id`, `page_namespace`, `page_title`, `page_is_redirect`, `page_is_new`, `page_random`, `page_touched`, `page_latest`, `page_len`, `page_content_model`)",
            Box::new(|b| &b.page_tsv),
        ),
        (
            "redirect",
            "(`rd_from`, `rd_namespace`, `rd_title`, `rd_interwiki`, `rd_fragment`)",
            Box::new(|b| &b.redirect_tsv),
        ),
    ];

    fs::create_dir_all(host_tsv_dir)?;
    let mut written_files: Vec<(String, String, PathBuf, String)> = Vec::new();

    for (table, cols, getter) in &table_specs {
        let total_bytes: usize = encoded_parts.iter().map(|p| getter(p).len()).sum();
        if total_bytes == 0 {
            continue;
        }
        let fname = format!("batch_{batch_idx:05}_{table}.tsv");
        let host_path = host_tsv_dir.join(&fname);
        let mut writer = BufWriter::with_capacity(4 * 1024 * 1024, File::create(&host_path)?);
        for part in &encoded_parts {
            writer.write_all(getter(part))?;
        }
        writer.flush()?;
        drop(writer);

        let container_path = format!("{}/{}", container_import_dir.trim_end_matches('/'), fname);
        written_files.push((table.to_string(), cols.to_string(), host_path, container_path));
    }

    // Load all 6 tables concurrently across MariaDB worker connections
    thread::scope(|s| -> Result<()> {
        let mut handles = Vec::with_capacity(written_files.len());
        for (table, cols, _host_path, container_path) in &written_files {
            let pool = ctx.pool.clone();
            handles.push(s.spawn(move || -> Result<()> {
                let mut conn = pool.get_conn()?;
                conn.query_drop("SET SESSION autocommit=0")?;
                conn.query_drop("SET SESSION unique_checks=0")?;
                conn.query_drop("SET SESSION foreign_key_checks=0")?;
                let sql = format!(
                    "LOAD DATA INFILE '{container_path}' REPLACE INTO TABLE `{table}` \
                     CHARACTER SET binary \
                     FIELDS TERMINATED BY '\\t' ESCAPED BY '\\\\' \
                     LINES TERMINATED BY '\\n' \
                     {cols}"
                );
                conn.query_drop(&sql)
                    .with_context(|| format!("LOAD DATA INFILE failed on table `{table}`"))?;
                conn.query_drop("COMMIT")?;
                Ok(())
            }));
        }
        for h in handles {
            h.join().map_err(|_| anyhow!("MariaDB loader thread panicked"))??;
        }
        Ok(())
    })?;

    for (_, _, host_path, _) in written_files {
        let _ = fs::remove_file(host_path);
    }

    Ok(())
}

/// Extract sorted unique bzip2 stream byte offsets from `*-pages-articles-multistream-index.txt.bz2`.
pub fn parse_multistream_offsets(index_path: &Path, xml_file_len: u64) -> Result<Vec<(u64, u64)>> {
    println!("Reading multistream index {}...", index_path.display());
    let file = File::open(index_path)
        .with_context(|| format!("Failed opening index {}", index_path.display()))?;
    let is_bz2 = index_path
        .extension()
        .and_then(|e| e.to_str())
        .map(|e| e.eq_ignore_ascii_case("bz2"))
        .unwrap_or(false);

    let reader: Box<dyn BufRead> = if is_bz2 {
        Box::new(BufReader::with_capacity(
            1024 * 1024,
            MultiBzDecoder::new(BufReader::with_capacity(1024 * 1024, file)),
        ))
    } else {
        Box::new(BufReader::with_capacity(1024 * 1024, file))
    };

    let mut offsets = Vec::with_capacity(260_000);
    let mut last_off: Option<u64> = None;

    for line_res in reader.lines() {
        let line = line_res?;
        if let Some((off_str, _)) = line.split_once(':') {
            if let Ok(off) = off_str.trim().parse::<u64>() {
                if last_off != Some(off) && off < xml_file_len {
                    offsets.push(off);
                    last_off = Some(off);
                }
            }
        }
    }

    offsets.sort_unstable();
    offsets.dedup();
    if offsets.is_empty() {
        bail!("No valid byte offsets parsed from {}", index_path.display());
    }

    let mut ranges = Vec::with_capacity(offsets.len());
    for i in 0..offsets.len() {
        let start = offsets[i];
        let end = if i + 1 < offsets.len() {
            offsets[i + 1]
        } else {
            xml_file_len
        };
        if end > start {
            ranges.push((start, end));
        }
    }
    println!(
        "Found {} independent bzip2 streams in multistream index.",
        ranges.len()
    );
    Ok(ranges)
}

fn auto_detect_index_path(xml_path: &Path) -> Option<PathBuf> {
    let s = xml_path.to_string_lossy();
    if let Some(prefix) = s.strip_suffix(".xml.bz2") {
        let candidate = PathBuf::from(format!("{prefix}-index.txt.bz2"));
        if candidate.exists() {
            return Some(candidate);
        }
    }
    None
}

fn update_site_stats(pool: &Pool) -> Result<()> {
    println!("Updating MediaWiki site_stats...");
    let mut conn = pool.get_conn()?;
    let total_pages: u64 = conn
        .query_first("SELECT COUNT(*) FROM page")?
        .unwrap_or(0);
    let good_articles: u64 = conn
        .query_first("SELECT COUNT(*) FROM page WHERE page_namespace = 0 AND page_is_redirect = 0")?
        .unwrap_or(0);
    let total_revs: u64 = conn
        .query_first("SELECT COUNT(*) FROM revision")?
        .unwrap_or(0);
    conn.exec_drop(
        "REPLACE INTO site_stats (ss_row_id, ss_total_edits, ss_good_articles, ss_total_pages, ss_users, ss_active_users, ss_images) \
         VALUES (1, ?, ?, ?, 1, 1, 0)",
        (total_revs, good_articles, total_pages),
    )?;
    println!(
        "site_stats updated: {total_pages} total pages ({good_articles} non-redirect mainspace articles)."
    );
    Ok(())
}

#[allow(clippy::too_many_arguments)]
pub fn cmd_import_xml(
    xml_path: &Path,
    index_path_opt: Option<&Path>,
    dsn: &str,
    host_tsv_dir: &Path,
    container_import_dir: &str,
    threads: usize,
    batch_streams: usize,
    limit_streams: Option<usize>,
    reset_checkpoint: bool,
) -> Result<()> {
    let worker_pool = rayon::ThreadPoolBuilder::new()
        .num_threads(threads.max(1))
        .build()
        .context("Failed building rayon thread pool")?;
    worker_pool.install(|| {
        cmd_import_xml_inner(
            xml_path,
            index_path_opt,
            dsn,
            host_tsv_dir,
            container_import_dir,
            batch_streams,
            limit_streams,
            reset_checkpoint,
        )
    })
}

#[allow(clippy::too_many_arguments)]
fn cmd_import_xml_inner(
    xml_path: &Path,
    index_path_opt: Option<&Path>,
    dsn: &str,
    host_tsv_dir: &Path,
    container_import_dir: &str,
    batch_streams: usize,
    limit_streams: Option<usize>,
    reset_checkpoint: bool,
) -> Result<()> {
    let mut ctx = DbImportContext::connect(dsn)?;
    fs::create_dir_all(host_tsv_dir)?;

    let resolved_index = index_path_opt
        .map(Path::to_path_buf)
        .or_else(|| auto_detect_index_path(xml_path));

    let xml_filename = xml_path
        .file_name()
        .unwrap_or_default()
        .to_string_lossy()
        .to_string();
    let ckpt_path = host_tsv_dir.join(".import_xml_checkpoint.json");
    let mut ckpt: XmlImportCheckpoint = if !reset_checkpoint && ckpt_path.exists() {
        serde_json::from_slice(&fs::read(&ckpt_path)?)
            .ok()
            .filter(|c: &XmlImportCheckpoint| c.xml_filename == xml_filename)
            .unwrap_or_else(|| XmlImportCheckpoint {
                xml_filename: xml_filename.clone(),
                ..Default::default()
            })
    } else {
        XmlImportCheckpoint {
            xml_filename: xml_filename.clone(),
            ..Default::default()
        }
    };

    if let Some(idx_path) = resolved_index {
        let xml_file = File::open(xml_path)
            .with_context(|| format!("Failed opening {}", xml_path.display()))?;
        let xml_len = xml_file.metadata()?.len();
        let mut ranges = parse_multistream_offsets(&idx_path, xml_len)?;
        let first_page_offset = ranges[0].0;

        // Decompress Stream 0 [0 .. first_page_offset] to extract <siteinfo><namespaces>
        let ns_map = if first_page_offset > 0 && first_page_offset < 16 * 1024 * 1024 {
            let mut header_comp = vec![0u8; first_page_offset as usize];
            xml_file.read_exact_at(&mut header_comp, 0)?;
            let mut header_xml = Vec::new();
            let _ = BzDecoder::new(&header_comp[..]).read_to_end(&mut header_xml);
            parse_siteinfo_namespaces(&header_xml)
        } else {
            NamespaceMap::default()
        };

        if let Some(lim) = limit_streams {
            ranges.truncate(lim);
        }

        let batch_sz = batch_streams.max(1);
        let num_batches = (ranges.len() + batch_sz - 1) / batch_sz;
        let already_done_streams: u64 = ranges
            .chunks(batch_sz)
            .enumerate()
            .filter(|(idx, _)| ckpt.completed_batches.contains(idx))
            .map(|(_, b)| b.len() as u64)
            .sum();

        let pb = ProgressBar::new(ranges.len() as u64);
        pb.set_style(
            ProgressStyle::with_template(
                "XML Import [{bar:36.green/white}] {pos}/{len} streams ({per_sec}, ETA {eta}) | {msg}",
            )?
            .progress_chars("=> "),
        );
        if already_done_streams > 0 {
            pb.set_position(already_done_streams);
            pb.reset_eta();
        }

        for (batch_idx, batch_ranges) in ranges.chunks(batch_sz).enumerate() {
            if ckpt.completed_batches.contains(&batch_idx) {
                continue;
            }

            let pages_nested: Result<Vec<Vec<ParsedPage>>> = batch_ranges
                .par_iter()
                .map(|&(start, end)| -> Result<Vec<ParsedPage>> {
                    let len = (end - start) as usize;
                    let mut comp = vec![0u8; len];
                    xml_file.read_exact_at(&mut comp, start)?;
                    let mut decomp = Vec::with_capacity(len * 4);
                    BzDecoder::new(&comp[..])
                        .read_to_end(&mut decomp)
                        .with_context(|| format!("bzip2 decode failed at offset {start}"))?;
                    parse_pages_from_xml_chunk(&decomp, &ns_map)
                })
                .collect();

            let pages: Vec<ParsedPage> = pages_nested?.into_iter().flatten().collect();
            let batch_pages = pages.len() as u64;
            pb.set_message(format!(
                "batch {}/{} loading {} pages into MariaDB...",
                batch_idx + 1,
                num_batches,
                batch_pages
            ));

            write_and_load_batch(
                &mut ctx,
                batch_idx,
                &pages,
                host_tsv_dir,
                container_import_dir,
            )?;

            ckpt.completed_batches.insert(batch_idx);
            ckpt.total_pages_imported += batch_pages;
            fs::write(&ckpt_path, serde_json::to_vec_pretty(&ckpt)?)?;

            pb.inc(batch_ranges.len() as u64);
            pb.set_message(format!("{} total pages loaded", ckpt.total_pages_imported));
        }

        pb.finish_with_message(format!(
            "Completed! {} pages imported.",
            ckpt.total_pages_imported
        ));
    } else {
        // Single-file streaming mode (.xml or single/multi-stream .xml.bz2 without index)
        println!(
            "Importing {} in streaming mode (no multistream index provided)...",
            xml_path.display()
        );
        let file = File::open(xml_path)?;
        let is_bz2 = xml_path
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

        // Stream line-by-line, capturing <siteinfo>...</siteinfo> first and then batches of <page>...</page>
        let mut ns_map = NamespaceMap::default();
        let mut siteinfo_buf = Vec::new();
        let mut in_siteinfo = false;

        let mut page_chunk_buf = Vec::with_capacity(16 * 1024 * 1024);
        let mut pages_in_buf = 0usize;
        let mut batch_idx = 0usize;
        let mut line = Vec::with_capacity(4096);
        let mut total_pages = 0u64;

        loop {
            line.clear();
            let n = reader.read_until(b'\n', &mut line)?;
            if n == 0 {
                break;
            }
            if !in_siteinfo && contains_subslice(&line, b"<siteinfo") {
                in_siteinfo = true;
            }
            if in_siteinfo {
                siteinfo_buf.extend_from_slice(&line);
                if contains_subslice(&line, b"</siteinfo>") {
                    ns_map = parse_siteinfo_namespaces(&siteinfo_buf);
                    siteinfo_buf.clear();
                    in_siteinfo = false;
                }
                continue;
            }

            page_chunk_buf.extend_from_slice(&line);
            if contains_subslice(&line, b"</page>") {
                pages_in_buf += 1;
                if pages_in_buf >= 25_000 {
                    let parsed = parse_pages_from_xml_chunk(&page_chunk_buf, &ns_map)?;
                    total_pages += parsed.len() as u64;
                    write_and_load_batch(
                        &mut ctx,
                        batch_idx,
                        &parsed,
                        host_tsv_dir,
                        container_import_dir,
                    )?;
                    println!("  Batch {}: {} pages loaded", batch_idx + 1, total_pages);
                    batch_idx += 1;
                    page_chunk_buf.clear();
                    pages_in_buf = 0;
                }
            }
        }

        if pages_in_buf > 0 {
            let parsed = parse_pages_from_xml_chunk(&page_chunk_buf, &ns_map)?;
            total_pages += parsed.len() as u64;
            write_and_load_batch(
                &mut ctx,
                batch_idx,
                &parsed,
                host_tsv_dir,
                container_import_dir,
            )?;
        }
        println!("Streaming import complete: {total_pages} pages loaded.");
    }

    update_site_stats(&ctx.pool)?;
    Ok(())
}

fn contains_subslice(haystack: &[u8], needle: &[u8]) -> bool {
    haystack.windows(needle.len()).any(|w| w == needle)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_xml_entity_preservation_and_namespaces() {
        let sample = br#"
<mediawiki>
  <siteinfo>
    <namespaces>
      <namespace key="0" case="first-letter" />
      <namespace key="10" case="first-letter">Template</namespace>
      <namespace key="100" case="first-letter">Portal</namespace>
      <namespace key="828" case="first-letter">Module</namespace>
    </namespaces>
  </siteinfo>
  <page>
    <title>Terminator 2: Judgment Day</title>
    <ns>0</ns>
    <id>42</id>
    <revision>
      <id>1001</id>
      <parentid>1000</parentid>
      <timestamp>2026-11-22T19:12:54Z</timestamp>
      <model>wikitext</model>
      <sha1>abc123base36</sha1>
      <text xml:space="preserve">'''T2''' &amp; Co.&lt;ref name=&quot;x&quot;&gt;A &#8212; &#x2014; B&lt;/ref&gt;\nBackslash: \%d+</text>
    </revision>
  </page>
  <page>
    <title>Module:Convert/data</title>
    <ns>828</ns>
    <id>99</id>
    <revision>
      <id>2002</id>
      <timestamp>2026-12-01T01:02:03Z</timestamp>
      <model>Scribunto</model>
      <sha1>def456base36</sha1>
      <text xml:space="preserve">return { [&quot;km&quot;] = 1000 }</text>
    </revision>
  </page>
  <page>
    <title>T2 film</title>
    <ns>0</ns>
    <id>105</id>
    <redirect title="Terminator 2: Judgment Day#Plot" />
    <revision>
      <id>3003</id>
      <timestamp>2026-12-01T05:06:07Z</timestamp>
      <model>wikitext</model>
      <sha1>ghi789base36</sha1>
      <text xml:space="preserve">#REDIRECT [[Terminator 2: Judgment Day#Plot]]</text>
    </revision>
  </page>
</mediawiki>
"#;
        let ns_map = parse_siteinfo_namespaces(sample);
        let pages = parse_pages_from_xml_chunk(sample, &ns_map).unwrap();
        assert_eq!(pages.len(), 3);

        // Mainspace title with ':' must NOT lose "Terminator 2:"
        assert_eq!(pages[0].ns, 0);
        assert_eq!(pages[0].db_title, "Terminator_2:_Judgment_Day");
        assert_eq!(&pages[0].timestamp_mw14, b"20261122191254");
        assert_eq!(
            String::from_utf8(pages[0].text.clone()).unwrap(),
            "'''T2''' & Co.<ref name=\"x\">A — — B</ref>\\nBackslash: \\%d+"
        );

        // Module: namespace prefix MUST be stripped from page_title and model preserved
        assert_eq!(pages[1].ns, 828);
        assert_eq!(pages[1].db_title, "Convert/data");
        assert_eq!(pages[1].model, "Scribunto");
        assert_eq!(
            String::from_utf8(pages[1].text.clone()).unwrap(),
            "return { [\"km\"] = 1000 }"
        );

        // Redirect parsing preserves mainspace colon title and splits #fragment
        assert_eq!(
            pages[2].redirect_target,
            Some((0, "Terminator_2:_Judgment_Day".to_string(), "Plot".to_string()))
        );
    }
}
