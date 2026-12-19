#!/usr/bin/env python3
"""Render a Wikipedia article from the local MediaWiki mirror as clean, self-contained markdown.

Generalized from the per-article converters written during the 2026-07
fresh_markdown rerender, then hardened with every defect found by the
per-article review agents (2026-07-18). Uses MediaWiki's rendered HTML
(action=parse) as the source of truth, so every template ({{convert}},
{{lang}}, ship names, quote boxes...) is already expanded to exactly what a
reader sees, then walks the DOM and emits markdown:

  - H1 title (italics preserved from displaytitle), ## / ### / #### sections
  - paragraphs verbatim; bold/italics as **/*; links as their display text
  - citations [1] dropped (incl. legacy {{Ref}}/{{Note}} lettered markers and
    bare autonumbered external links); {{rp}} page pointers dropped;
    maintenance tags ([citation needed] etc.) dropped
  - explanatory footnotes ({{efn}}/{{refn}} groups) -> [note N] markers with
    "[note N]: text" definitions after the block that first uses them
  - tables -> GitHub markdown tables (any data table, not only
    class="wikitable"; rowspan/colspan repeated into every covered cell;
    single-cell colspan title/footer rows lifted out as caption/note lines;
    hidden sort-helper rows skipped; columns empty in every data row dropped;
    <br> in headers joins with a space, in data cells with "; ")
  - lists -> "- " / "1. " with 2-space nesting (including lists wrapped in
    bare divs, {{div col}} columns, and paragraphs embedded in list items);
    definition lists -> **term** + indented text; colon-indented block
    content (tables/lists/quotes) dispatched to the real block renderers
  - {{blockquote}}/{{quote box}} -> "> " blockquotes, walking ALL children in
    document order (paragraphs, lists, nested divs) with "> — Source"
  - infoboxes, navboxes, images/captions, galleries, hatnotes, References/
    See also/External links-type sections excluded — including compound
    headings like "References and notes"

2026-09-30 renderer-fix round (defects from the gold-article review pass,
~/data/topics/ww2_301/review_pass_20260930/reports/converter_defects.md),
each verified with the regression kit in renderer_regression/ (a renderer
change ALWAYS re-runs it; see its CLAUDE.md):
  - [note N] residue: one blank line between consecutive "[note N]:"
    definitions; block content inside a note ({{quote}}, lists, <p>) gets a
    space at each boundary; {{pb}} paragraph breaks become a line break;
    legacy {{Note}} caret backlinks ("^AY4", "^ ") dropped
  - dropped citations leave a CITE sentinel: a space where the citation was
    the only separator ("1943/44.[54]The" -> "1943/44. The"), a doubled
    period across {{citation needed}} collapsed
  - tables: a multi-tier header whose width differs from the data rows is
    aligned instead of lost; a lone rowspan>=2 header cell is not a group
    label; a row-label <th> leading data cells is a DATA row (a table with
    no header row gets the blank header); {{diagonal split header}} ->
    "row label / column label"
  - empty sections (only hatnote/image/gallery content) drop their heading
  - <math>: latex_to_text() maps symbols, \texttt & co, \frac, \binom,
    aligned rows ("; "), sub/superscripts (Unicode digits)
  - blockquote attribution: its own "> — Name" line after a ">" break,
    including ":—Name" lines that came out as "> - —Name"
  - U+2011 non-breaking hyphen -> "-" (deliberate normalisation)
The script's md5 is every new ledger row's converter_md5: this round
changed it on purpose.

The output is a faithful STARTING POINT: anything the script cannot render
deterministically (math, genuinely ambiguous layout) is flagged with a
warning in the report so a human or agent can patch it by hand. A section
audit against the raw wikitext and a forbidden-substring scan are run
automatically and included in the report.

Usage:
  python3 render_article_markdown.py --title "The Blitz" -o The_Blitz.md
  python3 render_article_markdown.py --title "Aktion T4" -o out.md --report out.json
  python3 render_article_markdown.py --api-url http://localhost:8080/w/api.php --title "The Blitz"
  python3 render_article_markdown.py --html saved.html --title "X" -o out.md
"""
import argparse
import json
import os
import re
import sys
import time
import unicodedata
import urllib.parse
import urllib.request

from bs4 import BeautifulSoup, NavigableString, Tag

def _default_api_url():
    if os.environ.get("WIKIPEDIA_API_URL"):
        return os.environ["WIKIPEDIA_API_URL"]
    server = os.environ.get("WIKI_SERVER")
    if server:
        return server.rstrip("/") + "/w/api.php"
    port = os.environ.get("WIKI_HTTP_PORT", "8080")
    return f"http://localhost:{port}/w/api.php"


# Calibrated for the local MediaWiki stack (overridable via --api-url,
# WIKIPEDIA_API_URL, WIKI_SERVER, or WIKI_HTTP_PORT).
API = _default_api_url()
USER_AGENT = os.environ.get(
    "WIKIPEDIA_USER_AGENT",
    "wikipedia-importing-tools/1.0 (local offline MediaWiki renderer)",
)

# bare LaTeX Greek-letter macros inside <math> (no \frac, no subscript --
# just the letter itself, e.g. <math>\chi</math>) render as the literal
# macro name ("\chi") if left alone; map to the Unicode letter so they read
# the same as the &chi;/&psi;-entity spellings used elsewhere in the same
# article (Cryptanalysis of the Lorenz cipher finding: \chi \psi \mu x7)
GREEK_LATEX = {
    "alpha": "α", "beta": "β", "gamma": "γ", "delta": "δ",
    "epsilon": "ε", "zeta": "ζ", "eta": "η", "theta": "θ",
    "iota": "ι", "kappa": "κ", "lambda": "λ", "mu": "μ",
    "nu": "ν", "xi": "ξ", "omicron": "ο", "pi": "π",
    "rho": "ρ", "sigma": "σ", "tau": "τ", "upsilon": "υ",
    "phi": "φ", "chi": "χ", "psi": "ψ", "omega": "ω",
    "Gamma": "Γ", "Delta": "Δ", "Theta": "Θ", "Lambda": "Λ",
    "Xi": "Ξ", "Pi": "Π", "Sigma": "Σ", "Upsilon": "Υ",
    "Phi": "Φ", "Psi": "Ψ", "Omega": "Ω",
}
GREEK_LATEX_RE = re.compile(r"\\(" + "|".join(GREEK_LATEX) + r")\b")

# <math> -> plain text (2026-09-30 review pass: \oplus, \bullet, \texttt,
# \binom/\choose, aligned environments, \rightarrow eaten into "arrow" by the
# \right strip, subscripts as "χ _(1)" -- Colossus computer, Cyclometer,
# Grill, W. T. Tutte, Marian Rejewski, Bombe). Deterministic: known macros
# map to Unicode or plain notation; anything unknown is left as written and
# the per-element "verify by hand" warning stays.
LATEX_SYMBOLS = {
    "oplus": "⊕", "bullet": "•", "cdot": "·", "times": "×",
    "rightarrow": "→", "to": "→", "leftarrow": "←", "gets": "←",
    "leftrightarrow": "↔", "Rightarrow": "⇒", "Leftarrow": "⇐",
    "Leftrightarrow": "⇔", "mapsto": "↦", "ldots": "…", "dots": "…",
    "cdots": "⋯", "prod": "∏", "sum": "∑", "neq": "≠", "ne": "≠",
    "leq": "≤", "le": "≤", "geq": "≥", "ge": "≥", "approx": "≈",
    "equiv": "≡", "infty": "∞", "pm": "±", "circ": "∘", "cap": "∩",
    "cup": "∪", "in": "∈", "notin": "∉", "subset": "⊂", "subseteq": "⊆",
    "prime": "′", "neg": "¬", "lnot": "¬", "wedge": "∧", "land": "∧",
    "vee": "∨", "lor": "∨", "div": "÷", "sqrt": "√", "partial": "∂",
    "forall": "∀", "exists": "∃", "emptyset": "∅", "angle": "∠",
    "degree": "°", "ell": "ℓ",
}
LATEX_UNWRAP = {"texttt", "mathbf", "mathrm", "mathit", "mathsf", "mathtt",
                "text", "textrm", "textbf", "textit", "textsf", "operatorname",
                "boldsymbol", "mbox", "hbox", "mathcal", "mathbb",
                "displaystyle", "textstyle", "scriptstyle"}
LATEX_SPACES = {",": " ", ";": " ", ":": " ", " ": " ", "!": "",
                "quad": " ", "qquad": " "}
SUB_DIGITS = str.maketrans("0123456789+-=()", "₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎")
SUP_DIGITS = str.maketrans("0123456789+-=()", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾")


def _latex_group(t, i):
    """(content, end) of the balanced {...} group starting at t[i]=='{',
    or (t[i], i+1) for a single-token argument; ('', i) at the end."""
    while i < len(t) and t[i] == " ":
        i += 1
    if i >= len(t):
        return "", i
    if t[i] != "{":
        if t[i] == "\\":
            m = re.match(r"\\[A-Za-z]+", t[i:])
            if m:
                return m.group(0), i + m.end()
        return t[i], i + 1
    depth = 0
    for j in range(i, len(t)):
        if t[j] == "{" and (j == 0 or t[j - 1] != "\\"):
            depth += 1
        elif t[j] == "}" and t[j - 1] != "\\":
            depth -= 1
            if depth == 0:
                return t[i + 1:j], j + 1
    return t[i + 1:], len(t)


def _latex_script(arg, table, mark):
    """A sub/superscript: digits (and signs) as Unicode, one other token
    bare ("_i"), anything longer in parentheses ("_(i+1)")."""
    a = arg.strip()
    if a and re.fullmatch(r"[0-9+\-=()]+", a):
        return a.translate(table)
    if len(a) == 1:
        return mark + a
    return f"{mark}({a})"


def latex_to_text(alt):
    t = alt.strip()
    t = re.sub(r"^\{\\displaystyle\s*(.*)\}\s*$", r"\1", t, flags=re.S).strip()
    # environments: rows joined "; ", alignment marks dropped
    t = re.sub(r"\\\\\s*(?=\\end\{)", "", t)   # no row break before \end
    t = re.sub(r"\\begin\{(?:aligned|align\*?|array|matrix|cases|gathered|split)\}"
               r"(?:\{[^{}]*\})?", "", t)
    t = re.sub(r"\\end\{(?:aligned|align\*?|array|matrix|cases|gathered|split)\}",
               "", t)
    t = re.sub(r"(?:\s*\\\\\s*)+$", "", t.strip())
    t = re.sub(r"\s*\\\\\s*", "; ", t)
    t = t.replace("&", "")
    # {a \choose b} -> \binom{a}{b}
    t = re.sub(r"\{([^{}]*?)\\choose([^{}]*?)\}", r"\\binom{\1}{\2}", t)
    out = []
    i = 0
    while i < len(t):
        ch = t[i]
        if ch == "\\":
            m = re.match(r"\\([A-Za-z]+)\s?|\\([,;: !{}|%$#&_])", t[i:])
            if not m:
                out.append(ch)
                i += 1
                continue
            name = m.group(1)
            i += m.end()
            if name is None:                       # \, \; \{ ...
                sym = m.group(2)
                out.append(LATEX_SPACES.get(sym, sym))
                continue
            if name in ("frac", "tfrac", "dfrac", "cfrac", "binom",
                        "tbinom", "dbinom"):
                a, i = _latex_group(t, i)
                b, i = _latex_group(t, i)
                a, b = latex_to_text(a), latex_to_text(b)
                if name.endswith("binom"):
                    # a binomial coefficient C(26, 2) -- but \binom is also
                    # how articles typeset two-line permutation notation
                    # (Grill: \binom{abc...z}{ptk...f}), which is no C(n, k)
                    if len(a) <= 6 and len(b) <= 6:
                        out.append(f"C({a}, {b})")
                    else:
                        out.append(f"({a} over {b})")
                else:
                    wrap = lambda x: x if re.fullmatch(r"[\w!.′]+", x) else f"({x})"
                    out.append(f"{wrap(a)}/{wrap(b)}")
                continue
            if name in LATEX_UNWRAP:
                if name.endswith("style"):
                    continue
                a, i = _latex_group(t, i)
                out.append(latex_to_text(a))
                continue
            if name in ("left", "right", "big", "Big", "bigg", "Bigg",
                        "bigl", "bigr", "Bigl", "Bigr"):
                continue                           # sizing: keep the delimiter
            if name in LATEX_SPACES:
                out.append(LATEX_SPACES[name])
                continue
            if name in GREEK_LATEX:
                out.append(GREEK_LATEX[name])
                continue
            if name in LATEX_SYMBOLS:
                out.append(LATEX_SYMBOLS[name])
                continue
            out.append("\\" + name)               # unknown: leave it visible
            continue
        if ch in "_^":
            a, i = _latex_group(t, i + 1)
            a = latex_to_text(a) if "\\" in a or "{" in a else a
            while out and out[-1].endswith(" "):   # "χ _1" -> "χ₁"
                out[-1] = out[-1].rstrip(" ")
                if not out[-1]:
                    out.pop()
            out.append(_latex_script(a, SUB_DIGITS if ch == "_" else SUP_DIGITS,
                                     ch))
            continue
        if ch == "~":
            out.append(" ")
            i += 1
            continue
        out.append(ch)
        i += 1
    t = "".join(out)
    # leftover grouping braces go; anything else brace-like becomes a paren
    # (braces must not survive: they trip the {{/}} forbidden scan)
    prev = None
    while prev != t:
        prev = t
        t = re.sub(r"\{([^{}]*)\}", r"\1", t)
    t = t.replace("{", "(").replace("}", ")")
    return re.sub(r"[ \t]+", " ", t).strip()


EXCLUDED_SECTIONS = {
    "see also", "notes", "references", "citations", "footnotes",
    "explanatory notes", "informational notes", "bibliography", "works cited",
    "sources", "further reading", "external links", "gallery",
    "primary sources", "secondary sources", "online sources", "endnotes",
    "general references", "general and cited references", "cited references",
    "works consulted", "reference list", "notes and citations",
    "principal sources", "main sources",
}

FORBIDDEN_SUBSTRINGS = [
    "{{", "}}", "[[", "]]", "{|", "|}", "<ref", "</", "&lt;", "&amp;",
    "&nbsp;", "<br", "<div", "<span", "<sup", "<sub", "http://", "https://",
]
MAINTENANCE_TAG_RE = re.compile(
    r"\[(citation needed|page needed|which\?|who\?|when\?|where\?|why\?|"
    r"clarification needed|according to whom\?|not verified in body|"
    r"dead link|verification needed|dubious|better source needed|"
    r"further explanation needed|full citation needed|note)\]", re.I)

SKIP_DIV_CLASSES = {
    "hatnote", "shortdescription", "side-box", "sistersitebox", "toc",
    "navbox", "portalbox", "portal-bar", "reflist", "stack",
    "thumb", "mw-stack", "printfooter",
}
SKIP_TABLE_CLASSES = {"infobox", "sidebar", "ambox", "navbox", "vertical-navbox",
                      "metadata", "mbox-small", "cquote", "toccolours"}

BLOCK_TAGS = {"p", "ul", "ol", "dl", "table", "blockquote", "div", "pre",
              "h2", "h3", "h4", "h5", "h6", "figure", "style", "link",
              "meta", "script"}

# unit exponents (m<sup>2</sup> -> m²) render as real Unicode superscripts;
# plain concatenation ("m2") reads as a different number, not an exponent
# (Leslie Groves finding)
SUPERSCRIPT_DIGITS = str.maketrans("0123456789", "⁰¹²³⁴⁵⁶⁷⁸⁹")

# sentinel for <br> inside inline content; block renderers decide its fate
BR = " "

# sentinel for a DROPPED citation-like superscript (numbered <ref>, {{sfn}},
# {{rp}}, {{citation needed}} and the other inline maintenance templates).
# On the live page the "[54]" itself separates "1943/44.[54]The strategic";
# dropping it silently fused the sentences (Dnieper-Carpathian offensive,
# October Revolution ... 45 entries in the 2026-09-30 review pass), and a
# {{cn}} between two periods left "Moscow.." (Gulag). clean_text() resolves
# it (resolve_dropped_citations) and removes it; it never reaches the output.
CITE = "\x01"
NOTE_RUN = r"(?:\x01|\[note \d+\])+"


def resolve_dropped_citations(t):
    """Turn CITE sentinels into a space or nothing (see CITE above).

    A space is inserted only where the citation (or [note N] marker) run is
    the ONLY thing between sentence punctuation and the next word: after
    . ! ? (optionally closed by a quote or bracket) before an upper-case
    letter, an opening quote/bracket or emphasis; after , ; before any
    letter. A doubled period across a dropped citation collapses to one.
    Everything else just loses the sentinel, exactly as before.
    """
    if "[note " in t or CITE in t:
        t = re.sub(r"([.!?][\"”’)\]]?)(" + NOTE_RUN + r")"
                   r"(?=[A-ZÀ-Þ\"“‘(*])", r"\1\2 ", t)
        t = re.sub(r"([,;])(" + NOTE_RUN + r")(?=[^\W\d_])", r"\1\2 ", t)
    if CITE in t:
        t = re.sub(r"(?<=[^.])\.\x01+\.(?!\.)", ".", t)
        t = t.replace(CITE, "")
    return t


def is_excluded_heading(text):
    """True if a (normalized) heading names only excluded apparatus sections.

    Matches both exact entries ("references") and compound headings whose
    every part is excluded ("references and notes", "notes & citations") —
    review finding: exact-only matching leaked ~12K chars of citation dump
    through "References and notes" on Cryptanalysis of the Enigma.
    """
    k = norm_head(text)
    if k in EXCLUDED_SECTIONS:
        return True
    parts = [p.strip() for p in re.split(r"\band\b|&|,", k) if p.strip()]
    return len(parts) > 1 and all(p in EXCLUDED_SECTIONS for p in parts)


def clean_text(t, br=" "):
    t = resolve_dropped_citations(t)
    t = t.replace("\xa0", " ")
    # other Unicode space-separator widths (en/em/thin/hair/narrow-nbsp/
    # etc.) leak in verbatim from HTML entities like &ensp; in template
    # markup (e.g. {{Cabinet table}}'s "Took office"/"Left office" headers)
    # -- review finding on Hitler cabinet
    t = re.sub("[\\u2000-\\u200a\\u202f\\u205f\\u3000]", " ", t)
    # U+2011 NON-BREAKING HYPHEN ({{nbhyph}}, "800&#x2011;kg") is a layout
    # hint, not a different character: an ordinary hyphen-minus, a
    # deliberate normalisation like the space one above (Attack on Pearl
    # Harbor, Vladimir Lenin "co-operatives", 2026-09-30 review pass)
    t = t.replace("\u2011", "-")
    t = t.replace("﻿", "")  # zero-width no-break space -- {{Coord}}'s
    # geo-multi-punct separator span wraps " / " in BOM chars; invisible on
    # the live page but leaked into text (Death marches during the Holocaust
    # finding)
    t = t.replace("ⓘ", "")  # ⓘ audio-icon glyph next to IPA — chrome
    t = re.sub(r"\] ([;)\],.])", r"]\1", t)  # residue of the ⓘ strip in
    # IPA leads ("...taɪ] ⓘ; or" -> "] ;"; "...laːɡɐ] ⓘ)" -> "] )") — hit as
    # ";" (Zhdanov/Hitler), ")" (Camps Inspectorate/Cipher Bureau). Scoped to
    # the close-bracket form; bare " ;" is left alone (French typographic
    # spacing inside quotes is legitimate).
    t = re.sub(r"[ \t]+", " ", t)
    t = t.replace(BR, br)
    if br == "; ":
        # <br>-join cleanup: doubled separators when source text already ends
        # with punctuation, and trailing separators from cell-final <br>
        # Includes "." (a <br> after a sentence-ending title/label, e.g.
        # {{ordered list}} "Title.<br>Body" — was left as "Title.; Body",
        # gluing two terminal punctuation marks together; Morgenthau Plan
        # finding).
        t = re.sub(r"([,;:.])\s*; ", r"\1 ", t)
        t = re.sub(r"(?:; )+$", "", t.rstrip())
    # commas only: French quoted titles legitimately space before !?;:
    t = re.sub(r" +(,)", r"\1", t)
    # stray space before a period -- but never eat ellipses (tight "..." or
    # spaced ". . . ." in quoted letters) or ".303"-style tokens
    ellipses = []
    def _stash(m):
        ellipses.append(m.group(0))
        return f"\0E{len(ellipses)-1}\0"
    t = re.sub(r"(?:\.\s?){2,}\.", _stash, t)
    t = re.sub(r" \.(?!\.|\d)", ".", t)
    for _i, _e in enumerate(ellipses):
        t = t.replace(f"\0E{_i}\0", _e)
    t = re.sub(r"[ \t]+", " ", t)
    return t.strip()


class Renderer:
    def __init__(self, soup, title_md, report):
        self.soup = soup
        self.title_md = title_md
        self.report = report
        self.out = []
        self.notes_by_id = {}      # cite_note id -> <li>
        self.note_num = {}         # cite_note id -> assigned number
        self.pending_notes = []    # (num, text) awaiting flush after this block
        self._index_notes()

    # ---------- notes ----------
    def _index_notes(self):
        for ol in self.soup.find_all("ol", class_="references"):
            for li in ol.find_all("li", recursive=False):
                if li.get("id"):
                    self.notes_by_id[li["id"]] = li

    def _note_text(self, li):
        li = BeautifulSoup(str(li), "html.parser").find("li")
        for span in li.find_all("span", class_="mw-cite-backlink"):
            span.decompose()
        # only strip citation-marker sups (linking to another footnote) --
        # a blanket sup.decompose() also nukes legitimate sup notation inside
        # note prose, e.g. a {{nuclide}} mass number stacked over <sub> via
        # <sup>14</sup><br/><sub>7</sub>N, silently dropping "14" and leaving
        # only the atomic-number subscript (Manhattan Project note 2, the
        # nitrogen-fusion "ignite the atmosphere" reaction)
        for sup in li.find_all("sup"):
            a = sup.find("a", href=True)
            if a and a["href"].startswith("#cite_note-"):
                sup.decompose()
        # citation templates embedded directly in an {{efn}} (not inside
        # <ref>) render as <cite> and leaked into note prose (Eastern Front)
        for cite in li.find_all("cite"):
            cite.decompose()
        # block content inside a note (a {{quote}} blockquote + its
        # templatequotecite, a <ul>, several <p>) has no separator in the
        # inline walk, so "classes.</p></blockquote><div>— Source" fused into
        # "classes.— Source" and quote after quote ran together (Mao Zedong
        # notes 3/4, 2026-09-30 review pass). The note stays ONE line (the
        # [note N]: convention); a space at every block boundary is enough.
        for blk in li.find_all(["p", "blockquote", "div", "ul", "ol", "li",
                                "dl", "dd", "dt"]):
            blk.insert_after(NavigableString(" "))
        text = clean_text(self.inline(li))
        # a note sentence citing a bare external URL is citation debris, not
        # prose ("See ... Radio Prague International: https://..." — Gestapo
        # finding); drop just the URL-bearing sentence, keep the rest
        if "http://" in text or "https://" in text:
            kept = [s for s in re.split(r"(?<=[.!?])\s+", text)
                    if "http://" not in s and "https://" not in s]
            text = " ".join(kept).strip()
        # a plain <ref> reused as an editorial aside starts with "Note:" --
        # redundant once it is emitted as "[note N]: ..." (Luftwaffe / RAF
        # Fighter Command order-of-battle findings)
        text = re.sub(r"^note\s*:\s*", "", text, flags=re.I)
        return text

    def _register_note(self, href_id):
        if href_id in self.note_num:
            return self.note_num[href_id]
        li = self.notes_by_id.get(href_id)
        if li is None:
            return None
        n = len(self.note_num) + 1
        self.note_num[href_id] = n
        self.pending_notes.append((n, self._note_text(li)))
        return n

    def flush_notes(self):
        # one blank line between consecutive definitions: back-to-back lines
        # are ONE paragraph to any markdown reader or block splitter, so
        # "[note 3]: ...\n[note 4]: ..." merged two notes (Convoy PQ 17,
        # Marian Rejewski, Battle of Berlin: 2026-09-30 review pass)
        for n, text in self.pending_notes:
            self.out.append(f"[note {n}]: {text}")
            self.out.append("")
        self.pending_notes = []

    # ---------- inline ----------
    def inline(self, node, in_i=False, in_b=False):
        if isinstance(node, NavigableString):
            # source-formatting newlines are not real breaks; HTML collapses them
            return re.sub(r"\s*\n\s*", " ", str(node).replace("\xa0", " "))
        if not isinstance(node, Tag):
            return ""
        name = node.name
        cls = node.get("class") or []

        if name in ("style", "link", "meta", "script", "img", "figure",
                    "figcaption"):
            return ""
        # hidden sort-key spans (e.g. {{officeholder table}}'s sort parameter)
        # are invisible on the live page but leaked into cell text
        if "display:none" in re.sub(r"\s", "", node.get("style") or "").lower():
            return ""
        if "mw-editsection" in cls or "mw-cite-backlink" in cls:
            return ""
        if any(c in ("noprint", "Inline-Template", "metadata") for c in cls):
            # an inline maintenance superscript ({{citation needed}} ...)
            # is a dropped citation like any other (see CITE)
            return CITE if name == "sup" else ""
        # Offline text-only MediaWiki mirrors have no Wikimedia Commons audio
        # uploads, so Module:IPA can emit <strong class="error">Audio file
        # "..." not found</strong> where live Wikipedia renders the ⓘ glyph.
        if (name in ("strong", "span") and "error" in cls
                and re.fullmatch(r'Audio file ["“].*["”] not found',
                                 node.get_text(" ", strip=True))):
            return ""
        if name == "sup":
            if "reference" in cls:
                inner = node.get_text().strip()
                body = inner.strip("[]").strip()
                a = node.find("a")
                href_id = (a.get("href", "") if a else "").lstrip("#")
                if body and not re.fullmatch(r"[\d,\s]+", body):
                    n = self._register_note(href_id)
                    return f"[note {n}]" if n else ""
                # a plain NUMBERED <ref> (renders as a digit-body citation
                # sup) can still carry an explanatory "Note: ..." annotation
                # as its actual content rather than a source pointer --
                # regular <ref> reused where {{efn}} was meant. Registering
                # only lettered superscripts silently drops that prose
                # (Luftwaffe order-of-battle finding: flying-school note;
                # RAF Fighter Command finding: shared satellite airfields,
                # squadron-code reuse). Surface those as [note N] markers.
                if href_id:
                    li = self.notes_by_id.get(href_id)
                    if li is not None and re.match(
                            r"^[^\w]*note\s*:", li.get_text(" ", strip=True),
                            re.I):
                        n = self._register_note(href_id)
                        return f"[note {n}]" if n else ""
                return CITE  # plain numbered citation
            if "citation" in cls or "plainlinks" in cls:
                # legacy {{Ref}}/{{Note}} lettered anchors ([a], [i], ...):
                # their definitions live in excluded Notes sections — drop the
                # marker like any citation (leaked as literal text before)
                return CITE
            inner = node.get_text().strip()
            if re.fullmatch(r"\[[a-z]\]|:\s*[\d,.–—\- ]+", inner):
                return CITE  # {{rp}} page pointers / stray bracket letters
            # NOTE: a bare digit sup (no colon) is a genuine exponent — km²,
            # m² — and must fall through to be preserved (Ostland finding)
            # A numeric exponent directly after a numeric base (2<sup>501</sup>,
            # 10<sup>19</sup>) needs a caret: plain concatenation reads as an
            # unrelated 4-5 digit number ("2501") instead of a power. A unit
            # exponent (m<sup>2</sup>, km<sup>2</sup>) follows a letter, not a
            # digit -- render it as a real Unicode superscript ("m²") so it
            # doesn't collapse into a different plain number ("m2") (Leslie
            # Groves finding).
            if re.fullmatch(r"\d+", inner):
                prev = node.previous_sibling
                if isinstance(prev, NavigableString):
                    prev_text = str(prev)
                elif isinstance(prev, Tag):
                    prev_text = prev.get_text()
                else:
                    prev_text = ""
                if prev_text and prev_text.rstrip()[-1:].isdigit():
                    return "^" + self._children(node, in_i, in_b)
                if prev_text and prev_text.rstrip()[-1:].isalpha():
                    return inner.translate(SUPERSCRIPT_DIGITS)
            return self._children(node, in_i, in_b)
        if name == "br":
            return BR
        # {{pb}} paragraph break: an EMPTY div, so the generic walk returned
        # nothing and fused the paragraphs ("on March 7th.The German
        # authorities" -- The Holocaust in Hungary note 4, 2026-09-30 review
        # pass). A line break: a new line in prose/quotes, a space in notes.
        if name == "div" and "paragraphbreak" in cls:
            return BR
        if name in ("b", "strong"):
            # {{lang}} on a bold-italic term ('''''{{lang|de|X}}''''') nests a
            # redundant inner <i lang="de"> inside the outer <i><b>; emitting
            # markers for both produces broken **** runs (Sonderaktion 1005).
            inner = self._children(node, in_i, True).strip()
            if not inner.replace(CITE, "").strip():
                return ""
            if in_b:
                return inner
            # a dropped citation at the edge of the span stays OUTSIDE the
            # markers, so resolve_dropped_citations never puts its space
            # inside them ("**word. **Next")
            core = inner.strip(CITE).strip()
            return (CITE * (len(inner) - len(inner.lstrip(CITE)))
                    + f"**{core}**"
                    + CITE * (len(inner) - len(inner.rstrip(CITE))))
        if name in ("i", "em", "dfn", "var"):
            inner = self._children(node, True, in_b).strip()
            if not inner.replace(CITE, "").strip():
                return ""
            if in_i:
                return inner
            core = inner.strip(CITE).strip()  # see the bold branch
            return (CITE * (len(inner) - len(inner.lstrip(CITE)))
                    + f"*{core}*"
                    + CITE * (len(inner) - len(inner.rstrip(CITE))))
        # legacy {{Note|X}} endnote BACKLINK: <span class="citation wikicite"
        # id="endnote_X"><b><a href="#ref_X">^AY4</a></b>[ text]</span>. The
        # caret link points back at its {{Ref}} marker; it leaked as "^AY4" /
        # "^S2" fused into bold runs ("dead****^AY4**" -- World War II
        # casualties) and as a "^ " prefix on table-footnote lines (World War
        # II casualties in Yugoslavia, Tito awards table) -- 2026-09-30 review
        # pass. Drop the link only: any note text in the span is kept.
        if (name == "a" and (node.get("href") or "").startswith("#ref_")
                and node.get_text().strip().startswith("^")):
            return CITE
        if name == "a":
            if "external" in cls and re.fullmatch(r"\[\d+\]",
                                                  node.get_text().strip()):
                return CITE  # bare autonumbered external link rendered as [N]
            return self._children(node, in_i, in_b)
        if name == "span" and "mwe-math-element" in cls:
            img = node.find("img")
            alt = (img.get("alt", "").strip() if img else "") or node.get_text(" ", strip=True)
            alt = latex_to_text(alt)
            self.report["warnings"].append(
                f"math element rendered as plain text: {alt[:60]!r} -- verify by hand")
            return alt
        if name == "span" and node.get("title", "").startswith("ctx_ver"):
            return ""  # COinS citation metadata
        # CS1 citation-maintenance annotations. MediaWiki renders these as
        # VISIBLE text carrying the template name in braces --
        # "{{cite book}}: CS1 maint: location missing publisher (link)" -- and
        # they survive into any section we legitimately keep, which in practice
        # means a person's "Works"/"Publications" list (an apparatus section
        # would already have been excluded). They are Wikipedia's notes to its
        # own editors about malformed citations, not article content, and they
        # were the only forbidden-substring hits across 514 rendered articles
        # (8 of them, 2026-08-24).
        # ONLY the maintenance/error classes. A blanket cs1-* match also ate
        # `cs1-format`, which renders the useful "(PDF)" marker on a citation
        # -- caught by A/B diffing before and after on the affected articles.
        if name == "span" and any(
                c in ("cs1-maint", "cs1-visible-error", "cs1-hidden-error")
                for c in cls):
            return ""
        # a, span, small, abbr, cite, bdi, time, q, font, code, wbr, u, s...
        return self._children(node, in_i, in_b)

    def _children(self, node, in_i=False, in_b=False):
        parts = [self.inline(c, in_i, in_b) for c in node.children]
        # merge adjacent single-italic runs: *a* directly followed by *b*
        # would read as a broken ** run (*a**b*); the page shows them abutting
        merged = []
        for p in parts:
            if (merged and p.startswith("*") and not p.startswith("**")
                    and merged[-1].endswith("*") and not merged[-1].endswith("**")
                    and len(merged[-1]) > 1 and len(p) > 1):
                merged[-1] = merged[-1][:-1] + p[1:]
            else:
                merged.append(p)
        return "".join(merged)

    # ---------- capture helper ----------
    def _captured(self, fn, *args, **kwargs):
        """Run a block renderer, returning the lines it would have emitted."""
        saved, self.out = self.out, []
        try:
            fn(*args, **kwargs)
            return self.out
        finally:
            self.out = saved

    # ---------- blocks ----------
    def paragraph(self, p):
        text = clean_text(self._children(p), br="\n")
        if text:
            for line in text.split("\n"):
                line = line.strip()
                if line:
                    if re.match(r"[*+-](?:\s|$)|#{1,6}\s", line):
                        line = "\\" + line  # literal marker, not list/heading
                    self.out.append(line)
            self.out.append("")
            self.flush_notes()
        else:
            self.pending_notes = []

    def list_block(self, node, level=0):
        lines = []
        ordered = node.name == "ol"
        idx = 0
        for li in node.find_all("li", recursive=False):
            idx += 1
            text_parts = []       # inline content forming the item text
            trailing = []         # lines emitted after the item text
            seen_block = False
            post_parts = []       # bare inline content AFTER a nested block,
                                  # same <li> (e.g. {{ordered list}} prose
                                  # continuing past a sub-list — Morgenthau
                                  # Plan finding: it was silently pulled
                                  # forward into text_parts, reordering it
                                  # ahead of the sub-list it follows)
            for c in li.children:
                if isinstance(c, Tag) and c.name in ("ul", "ol"):
                    trailing.extend(self.list_block(c, level + 1))
                    seen_block = True
                elif isinstance(c, Tag) and c.name == "div":
                    # {{ordered list}} and friends wrap nested lists in bare
                    # divs; unwrap rather than dropping (Hossbach finding)
                    inner_lists = c.find_all(["ul", "ol"], recursive=False)
                    if inner_lists:
                        for sub in inner_lists:
                            trailing.extend(self.list_block(sub, level + 1))
                        seen_block = True
                    else:
                        (post_parts if seen_block else text_parts).append(
                            self.inline(c))
                elif isinstance(c, Tag) and c.name == "p":
                    ptxt = clean_text(self.inline(c), br=" ")
                    if not ptxt:
                        continue
                    if seen_block:
                        trailing.append(f"{'  ' * (level + 1)}{ptxt}")
                    else:
                        text_parts.append((" " if text_parts else "") + ptxt)
                elif isinstance(c, Tag) and c.name == "table":
                    trailing.extend(self._captured(self.table, c))
                    seen_block = True
                else:
                    (post_parts if seen_block else text_parts).append(
                        self.inline(c))
            text = clean_text("".join(text_parts), br="; ")
            marker = f"{idx}." if ordered else "-"
            if text:
                lines.append(f"{'  ' * level}{marker} {text}")
            elif trailing:
                lines.append(f"{'  ' * level}{marker}")
            lines.extend(trailing)
            post_text = clean_text("".join(post_parts), br=" ")
            if post_text:
                lines.append(f"{'  ' * (level + 1)}{post_text}")
        return lines

    def definition_list(self, dl, level=0):
        has_dt = dl.find("dt", recursive=False) is not None
        for child in dl.find_all(["dt", "dd"], recursive=False):
            # colon-indented block content (":{|" tables, ":*" lists, quotes)
            # parses to <dl><dd><block>; dispatch to the real renderers
            # instead of flattening (Red Orchestra finding: a 7x4 table was
            # destroyed here with no warning)
            blocks = [c for c in child.children
                      if isinstance(c, Tag)
                      and c.name in ("table", "ul", "ol", "blockquote", "dl", "div")]
            if blocks:
                # walk in document order so a group label ("British officers:")
                # is emitted BEFORE the nested roster it introduces — the old
                # blocks-then-residue order put every label after its members
                # (Arcadia Conference finding)
                buf = []

                def flush_label():
                    text = clean_text("".join(buf))
                    buf.clear()
                    if text:
                        if has_dt:
                            self.out.append(f"**{text}**")
                            self.out.append("")
                        else:
                            # bare colon-indent label introducing a nested
                            # roster (corps -> division -> regiment order-of-
                            # battle listings): a list item, not a quote
                            # (German occupation of Rome finding)
                            self.out.append(f"{'  ' * level}- {text}")

                for c in child.children:
                    if isinstance(c, Tag) and c in blocks:
                        flush_label()
                        if c.name == "dl" and not has_dt:
                            self.definition_list(c, level=level + 1)
                        elif c.name in ("ul", "ol") and not has_dt:
                            # a bare colon-indent label ("Landed X Beach:")
                            # immediately followed by a <ul> roster is the
                            # SAME hierarchical pattern as the dl case above:
                            # the roster is a CHILD of the label, not a
                            # sibling — dispatch_block flattened it to
                            # level 0 (Battle of Anzio finding)
                            self.out.extend(self.list_block(c, level=level + 1))
                        else:
                            self.dispatch_block(c)
                    else:
                        buf.append(self.inline(c))
                flush_label()
                continue
            text = clean_text(self.inline(child), br="\n")
            if not text:
                continue
            if has_dt:
                if child.name == "dt":
                    self.out.append(f"**{text}**")
                else:
                    for line in text.split("\n"):
                        self.out.append(f"  {line.strip()}")
            else:
                # bare colon-indent (MediaWiki ":text") is most often a
                # structural/hierarchical list (order-of-battle rosters,
                # organization charts), not a genuine quotation -- render as
                # a markdown list so the nesting depth survives instead of
                # flattening everything into one undifferentiated blockquote
                # (German occupation of Rome finding: corps/division/regiment
                # hierarchy was collapsed into a single ">" block)
                for line in text.split("\n"):
                    self.out.append(f"{'  ' * level}- {line.strip()}")
        if level == 0:
            self.out.append("")
            self.flush_notes()

    def blockquote(self, bq, attribution=None):
        # Walk ALL direct children in document order. The old <p>-only walk
        # silently dropped lists/divs nested in quotes — cost the Hossbach
        # Memorandum ~25% of its text and the Soviet–Japanese pact its
        # treaty articles.
        qlines = []
        buf = []

        def flush_buf():
            raw = "".join(buf)
            buf.clear()
            for line in raw.replace(BR, "\n").split("\n"):
                line = clean_text(line)
                if line:
                    if qlines:
                        qlines.append(">")
                    qlines.append("> " + line)

        for c in bq.children:
            if isinstance(c, Tag) and c.name == "p":
                flush_buf()
                buf.append(self._children(c))
                flush_buf()
            elif isinstance(c, Tag) and c.name in ("ul", "ol"):
                flush_buf()
                for ln in self.list_block(c):
                    qlines.append("> " + ln)
            elif isinstance(c, Tag) and c.name == "dl":
                flush_buf()
                for ln in self._captured(self.definition_list, c):
                    if not ln:
                        continue
                    # ":—Name" under the quoted text is the quote's
                    # ATTRIBUTION, not a one-item list: it came out as
                    # "> - —Name" (Guadalcanal campaign, Be ye men of valour,
                    # 2026-09-30 review pass). Same form as an attribution
                    # parameter: its own "> — Name" line after a ">" break.
                    m = re.match(r"- [—–]\s*(\S.*)$", ln)
                    if m:
                        if qlines and qlines[-1] != ">":
                            qlines.append(">")
                        qlines.append("> — " + m.group(1))
                        continue
                    qlines.append("> " + ln.lstrip("> "))
            elif isinstance(c, Tag) and c.name == "div":
                flush_buf()
                # generic/unhandled divs nested in a quote (e.g. {{center|...}}
                # legal-document transition words: "proclaims"/"affirms"/
                # "declares"/"invites" in a Quote box) are a standalone
                # paragraph in the source, set off by blank lines on BOTH
                # sides -- but process_div()'s own leading blank line got
                # dropped by the "if ln" filter here, leaving only the
                # trailing separator and gluing the marker onto the prior
                # sentence (Fall of the Fascist regime in Italy finding).
                div_lines = [ln for ln in self._captured(self.process_div, c) if ln]
                if div_lines:
                    if qlines and qlines[-1] != ">":
                        qlines.append(">")
                    for ln in div_lines:
                        qlines.append("> " + ln)
            elif isinstance(c, Tag) and c.name == "table":
                flush_buf()
                for ln in self._captured(self.table, c):
                    if ln:
                        qlines.append("> " + ln)
            else:
                buf.append(self.inline(c))
        flush_buf()

        self.out.extend(qlines)
        if attribution:
            # a ">" break first: directly under the last quoted line the
            # attribution is the SAME markdown paragraph, read as part of the
            # quotation (Kamikaze, Four Freedoms, Dilly Knox ... 2026-09-30
            # review pass)
            if qlines:
                self.out.append(">")
            self.out.append("> — " + attribution.lstrip("—–- ").strip().rstrip(",").strip())
        self.out.append("")
        self.flush_notes()

    def quotebox(self, div):
        # {{quote box}} title lives in a sibling div (quotebox-title), and its
        # quote content is walked by the SAME real block renderers as a plain
        # blockquote (a bare <ol> of items directly inside <blockquote>, not
        # wrapped in <p>, was previously flattened to one run-on line via
        # generic inline() -- Combined Bomber Offensive finding: 19 target-
        # type list items and the title both lost).
        title_div = div.find("div", class_="quotebox-title")
        if title_div is not None:
            t = clean_text(self._children(title_div), br=" ")
            t = t.replace("**", "")
            if t:
                self.out.append(f"**{t}**")
                self.out.append("")
        bq = div.find("blockquote") or div
        cite = div.find("cite")
        attribution = clean_text(self.inline(cite)) if cite else None
        self.blockquote(bq, attribution)

    # ---------- colon-indent quote runs (Buchenwald Resistance finding) ----------
    # A run of bare MediaWiki ":text" lines with no blank-line breaks parses
    # to one <dl> with several <dd>; blank-line-separated ":text" blocks each
    # parse to their OWN sibling <dl>. The generic definition_list() heuristic
    # (colon-indent = hierarchical roster, e.g. corps/division/regiment lists)
    # is right for short label runs, but wrong when the colon-indented content
    # is actually a long prose excerpt of a quoted document (the Buchenwald
    # Manifesto, a resolution, a declaration) -- that reads as a wall of
    # disconnected bullet points instead of the continuous quotation it is.
    # Detect a contiguous run of bare (no-<dt>) simple <dl>s -- optionally
    # interleaved with an <ol>/<ul> that is itself part of the same quoted
    # document (a numbered list of demands, etc.) -- and if the run carries
    # substantial prose (not just short labels), render the WHOLE run as one
    # blockquote instead of one bullet per line.
    def _dl_is_bare_simple(self, node):
        if not (isinstance(node, Tag) and node.name == "dl"):
            return False
        if node.find("dt", recursive=False) is not None:
            return False
        for c in node.children:
            if isinstance(c, Tag) and c.name != "dd":
                return False  # e.g. a roster <ul> as a direct dl child (Anzio shape)
        for dd in node.find_all("dd", recursive=False):
            if dd.find(["table", "ul", "ol", "blockquote", "dl", "div"]):
                return False  # needs real block dispatch, not a quote line
        return True

    def _quote_run_score(self, dl):
        return len(dl.get_text(" ", strip=True).split())

    def _quote_run(self, children, start):
        """Maximal contiguous run of bare dl / ol / ul from `start`."""
        j = start
        nodes = []
        while j < len(children):
            c = children[j]
            if not isinstance(c, Tag) or c.get("data-consumed"):
                break
            if self._dl_is_bare_simple(c) or c.name in ("ul", "ol"):
                nodes.append(c)
                j += 1
            else:
                break
        return j, nodes

    def render_quote_run(self, nodes):
        qlines = []
        for node in nodes:
            if node.name == "dl":
                lines = []
                for dd in node.find_all("dd", recursive=False):
                    t = clean_text(self.inline(dd), br=" ")
                    if t:
                        lines.append(t)
                if not lines:
                    continue
                if qlines:
                    qlines.append(">")
                # dd's within the SAME dl had no blank line between them in
                # the source (that is why they parsed into one dl) -- keep
                # them tight, no blank separator, to preserve that grouping
                for ln in lines:
                    qlines.append("> " + ln)
            else:  # ul / ol -- a list embedded in the quoted document
                sub = self.list_block(node)
                if not sub:
                    continue
                if qlines:
                    qlines.append(">")
                for ln in sub:
                    qlines.append("> " + ln)
        self.out.extend(qlines)
        self.out.append("")
        self.flush_notes()

    def _treelist_items(self, ul, depth=0):
        """Flatten a (possibly multi-level) {{Tree list}} <ul> into a list of
        strings, one per <li>, prefixing nested items with '>' * depth so the
        hierarchy survives being joined into a single table-cell line (Order
        of battle finding: {{Tree list}} renders as <ul> nested inside <li>,
        wrapped in a <div class="treelist"> that is NOT a direct child of the
        <td>, so the existing direct-child ul/ol scan below never sees it and
        the whole subtree fell through to the generic inline() walk, which
        has no per-<li> separator and glued every unit name into one run-on
        blob with no way to tell "sibling" from "sub-unit of the previous
        line". Depth-prefixing keeps it unambiguous without introducing a
        literal '|' that would split the GFM table cell)."""
        items = []
        for li in ul.find_all("li", recursive=False):
            sublists = li.find_all(["ul", "ol"], recursive=False)
            buf = []
            for c in li.children:
                if isinstance(c, Tag) and c.name in ("ul", "ol"):
                    continue
                buf.append(self.inline(c))
            label = clean_text("".join(buf), br=" ")
            if label:
                prefix = ">" * depth + " " if depth else ""
                items.append(prefix + label)
            for sub in sublists:
                items.extend(self._treelist_items(sub, depth + 1))
        return items

    def _cell_text(self, cell):
        """Text for a single table cell. A <ul>/<ol> directly inside a cell
        (e.g. an award's row citing two separate divisions -- "Military
        Division 1945" / "Civil Division 1957" -- as list items) represents
        multiple distinct facts. The generic inline() walk has no separator
        for <li> and glues the items together with only incidental
        whitespace from the source HTML (Dwight D. Eisenhower finding: two
        distinct award notes read as one run-on phrase). Render any such
        list's items joined by "; ", after any leading prose, matching the
        "; " convention list_block() already uses for mixed inline content
        within one list item.

        A <dl> directly inside a cell (e.g. {{Emblem table}}'s Crest/
        Escutcheon/Motto/Other-versions field list for a coat of arms) is the
        same problem one level worse: the generic walk has no separator for
        <dt>/<dd> at all, so an entire field list collapses into one run-on
        wall of text with the field labels lost (Neville Chamberlain Arms
        finding). Render each dt/dd pair as "**term**: definition", joined
        "; " like the list case.

        A literal "|" in cell text (e.g. a wikitext header cell whose source
        spans two lines like "Annual Pay{{sfn|...}}\\nLand|Sea") would
        otherwise be read as a GFM column separator, desyncing the row from
        the header/separator column count (Royal Navy during the Second
        World War finding: WRNS Officers pay table) -- escape it on every
        return path."""
        # {{diagonal split header|row label|column label}}: a corner th
        # drawn with a linear-gradient diagonal holding two divs, the column
        # label first (upper right) and the row label second (lower left).
        # The inline walk fused them ("CountyYear", "DayBeach/Port" --
        # Polish Corridor, Mulberry harbours, 2026-09-30 review pass). Emit
        # "row label / column label": column 0 holds the row labels.
        if "linear-gradient" in (cell.get("style") or ""):
            halves = cell.find_all("div", recursive=False)
            if len(halves) == 2:
                col_l = clean_text(self.inline(halves[0]), br=" ")
                row_l = clean_text(self.inline(halves[1]), br=" ")
                if col_l and row_l:
                    return f"{row_l} / {col_l}".replace("|", "\\|")
        treediv = cell.find("div", class_="treelist")
        if treediv is not None:
            items = []
            for c in treediv.children:
                if isinstance(c, Tag) and c.name in ("ul", "ol"):
                    items.extend(self._treelist_items(c))
            if items:
                return clean_text("; ".join(items), br=" ").replace("|", "\\|")
        blocks = cell.find_all(["ul", "ol", "dl"], recursive=False)
        if not blocks:
            # <br> in a cell is usually visual wrapping of one value (join
            # with a space) -- EXCEPT a cell that is purely 2+ wikilinked
            # entities split by <br> (multi-operator ships), where a space
            # fuses two proper nouns into a nonsense compound: see
            # _br_join_is_multi_entity.
            br_mode = "; " if self._br_join_is_multi_entity(cell) else " "
            return clean_text(self.inline(cell), br=br_mode).replace("|", "\\|")
        parts = []
        buf = []
        for c in cell.children:
            if isinstance(c, Tag) and c.name in ("ul", "ol"):
                prefix = clean_text("".join(buf), br=" ")
                buf = []
                if prefix:
                    parts.append(prefix)
                items = [clean_text(self.inline(li), br=" ")
                         for li in c.find_all("li", recursive=False)]
                items = [i for i in items if i]
                if items:
                    parts.append("; ".join(items))
            elif isinstance(c, Tag) and c.name == "dl":
                prefix = clean_text("".join(buf), br=" ")
                buf = []
                if prefix:
                    parts.append(prefix)
                pairs = []
                last_was_dt = False
                for child in c.find_all(["dt", "dd"], recursive=False):
                    text = clean_text(self.inline(child), br=" ")
                    if not text:
                        continue
                    if child.name == "dt":
                        pairs.append(f"**{text}**")
                        last_was_dt = True
                    elif last_was_dt:
                        # a dd directly under its dt is that term's definition
                        pairs[-1] = f"{pairs[-1]}: {text}"
                        last_was_dt = False
                    else:
                        # dt-less dds are SIBLING values, not definitions --
                        # colon-gluing them fabricates relationships (Josip
                        # Broz Tito renamed-cities cell)
                        pairs.append(text)
                if pairs:
                    parts.append("; ".join(pairs))
            else:
                buf.append(self.inline(c))
        tail = clean_text("".join(buf), br=" ")
        if tail:
            parts.append(tail)
        return clean_text(" ".join(p for p in parts if p), br=" ").replace("|", "\\|")

    @staticmethod
    def _br_join_is_multi_entity(cell):
        """True if a <br>-separated table cell holds 2+ distinct wikilinked
        entities (e.g. two {{navy}} templates for a ship that changed hands:
        "Kriegsmarine<br/>Royal Canadian Navy") rather than one value wrapped
        across lines ("US Army<br>Air Forces"). Space-joining the former
        fuses two proper nouns into a nonsense compound (List of submarines
        of World War II Operator column: "Kriegsmarine Royal Canadian Navy"
        reads as one bogus navy). Signal: every <br>-delimited segment
        reduces, after stripping flag-icon spans and whitespace/nbsp, to
        exactly one <a> tag and nothing else -- a single linked name, not
        wrapped prose.
        """
        segments = [[]]
        for child in cell.children:
            if isinstance(child, Tag) and child.name == "br":
                segments.append([])
            else:
                segments[-1].append(child)
        if len(segments) < 2:
            return False
        for seg in segments:
            links = 0
            for node in seg:
                if isinstance(node, NavigableString):
                    if str(node).replace("\xa0", "").strip():
                        return False
                elif isinstance(node, Tag):
                    if "flagicon" in (node.get("class") or []):
                        continue
                    if node.name == "a":
                        links += 1
                    else:
                        return False
            if links != 1:
                return False
        return True

    def _grid_rows(self, trs):
        """Occupancy grid (rowspan/colspan honored) for a run of DATA <tr>s."""
        grid = {}
        headers = {}       # row index -> True if row is header-ish: it has a
                           # th and NO non-empty td. A row-label th leading
                           # data cells ("! Midshipman | 7 August 1901") is a
                           # DATA row: counting it as a header meant a table
                           # labelled that way with no header row at all got
                           # no blank header, so its first data row was
                           # promoted to the header (Francois Darlan ranks
                           # table, 2026-09-30 review pass)
        full_header = {}   # row index -> True only if EVERY cell is th
        r = 0
        for tr in trs:
            cells = tr.find_all(["th", "td"], recursive=False)
            c = 0
            any_th = False
            any_td_text = False
            all_th = bool(cells)
            for cell in cells:
                while (r, c) in grid:
                    c += 1
                is_th = cell.name == "th"
                any_th = any_th or is_th
                all_th = all_th and is_th
                # <br> in a table cell is virtually always visual wrapping of
                # one value ("US Army<br>Air Forces", "name<br>(note)") — a
                # space never fabricates meaning, whereas "; " created false
                # compound values in every reviewed article that had them
                text = self._cell_text(cell)
                any_td_text = any_td_text or (not is_th and bool(text.strip()))
                try:
                    rs = max(1, int(cell.get("rowspan", 1)))
                except (TypeError, ValueError):
                    rs = 1
                try:
                    cs = max(1, int(cell.get("colspan", 1)))
                except (TypeError, ValueError):
                    cs = 1
                for dr in range(rs):
                    for dc in range(cs):
                        grid[(r + dr, c + dc)] = text
                c += cs
            headers[r] = any_th and not any_td_text
            full_header[r] = all_th
            r += 1
        return grid, headers, full_header, r

    def _render_group_table(self, trs, forced_header_cells=None):
        """Render one contiguous run of data <tr>s as GFM table lines.

        `forced_header_cells`, when given, is the REAL shared column-header
        row that lived above every divider in the source table (see the
        call site in `table()` for the "Commissioning of aircraft carriers"
        finding: a master header row followed by colspan divider rows --
        "Fleet carriers", "Light carriers", etc. -- each starting its own
        group of row-labelled data rows). Without this, each group's own
        first data row gets promoted to a bogus header because it happens
        to carry one row-label <th>, silently discarding the real column
        headers for every group after the first.
        """
        grid, headers, full_header, nrows = self._grid_rows(trs)
        if not grid:
            return []
        # Some wikitables carry TWO+ leading all-<th> rows before any data
        # row: a colspan group/category label row, or (from malformed
        # 'row span="2"' wikitext MediaWiki ignores) a near-blank label row,
        # sitting above the REAL per-column header. GFM supports one header
        # row; treating row 0 as it demotes the real column names to data
        # and emits a near-empty header — and the degenerate-row guard can
        # then eat the label row outright, orphaning any [note N] marker in
        # it (Battle of the Atlantic finding: both loss tables). Peel every
        # leading all-th row except the last into bold caption lines.
        header_run = 0
        for i in range(nrows):
            if full_header.get(i):
                header_run += 1
            else:
                break
        cap_lines = []
        if header_run >= 2:
            ncols_pre = max(cc for _, cc in grid) + 1
            # The bottom-most header row, read straight from THIS grid (which
            # has already resolved every rowspan/colspan across the whole
            # header_run block), is the correct composite column header:
            # cells it doesn't define itself (e.g. "Portrait"/"Name"/"Party"
            # spanning two header rows via rowspan=2) still show through from
            # the row(s) above, while cells it DOES define (e.g. "Start"/
            # "End" under a colspan=2 "Term of office") correctly override
            # the coarser label above them. Discarding every row but the
            # last and recomputing a FRESH grid from just the remaining
            # <tr>s (the old approach) loses that rowspan context the moment
            # the covering row is sliced off, so a bottom header row with no
            # rowspan/colspan of its own lands at columns 0.. instead of its
            # true position and gets misread as a bogus data row (Yugoslav
            # government-in-exile "Prime Ministers" finding).
            composite_header = [grid.get((header_run - 1, cc), "")
                                for cc in range(ncols_pre)]

            def _rowspan_ge2(c):
                try:
                    return max(1, int(c.get("rowspan", 1))) >= 2
                except (TypeError, ValueError):
                    return False

            for i in range(header_run - 1):
                # A row only needs to survive as a caption line if its own
                # cells don't carry (via rowspan) into the composite header
                # above -- i.e. it's a genuine standalone label/near-blank
                # row sitting above the real per-column header (Battle of
                # the Atlantic finding), not one tier of a real multi-row
                # column header (this finding).
                if any(_rowspan_ge2(c) for c in
                       trs[i].find_all(["th", "td"], recursive=False)):
                    continue
                vals, prev = [], None
                for cc in range(ncols_pre):
                    v = grid.get((i, cc), "")
                    if v and v != prev:
                        vals.append(v)
                    prev = v if v else prev
                if vals:
                    cap_lines.append(f"**{'; '.join(vals)}**")
            if forced_header_cells is None and any(composite_header):
                forced_header_cells = composite_header
            new_grid = {}
            for (rr, cc), v in grid.items():
                if rr >= header_run:
                    new_grid[(rr - header_run, cc)] = v
            grid = new_grid
            headers = {i - header_run: v for i, v in headers.items()
                       if i >= header_run}
            full_header = {i - header_run: v for i, v in full_header.items()
                           if i >= header_run}
            nrows = nrows - header_run
            trs = trs[header_run:]
            if not grid:
                if forced_header_cells:
                    return cap_lines + [
                        "| " + " | ".join(forced_header_cells) + " |",
                        "|" + "|".join(["---"] * len(forced_header_cells)) + "|",
                        ""]
                return cap_lines
        # Tree/chart-style layouts (genealogy charts etc.) abuse huge rowspan/
        # colspan runs; expanding them repeats every value many times over and
        # produces a degenerate monster table (Chiang Kai-shek family tree:
        # each name x6 per row). When the expanded grid dwarfs the real cell
        # count, skip the group with a warning instead of emitting garbage —
        # per the documented design: charts are flagged for review, not
        # rendered wrong.
        src_cells = sum(len(tr.find_all(["th", "td"], recursive=False))
                        for tr in trs)
        if src_cells >= 8 and len(grid) / src_cells > 4:
            self.report["warnings"].append(
                f"tree/chart-style table skipped (grid {len(grid)} cells from "
                f"{src_cells} source cells — rowspan/colspan chart layout); "
                "verify by hand")
            return []
        ncols = max(cc for _, cc in grid) + 1
        rows = [[grid.get((rr, cc), "") for cc in range(ncols)]
                for rr in range(nrows)]
        # `! rowspan="2" | label` row-group headers (medal/award ribbon
        # tables: an image-only row, then a text row, both "labelled" by one
        # TH spanning both) expand into TWO physical rows that both carry
        # the same column-0 label -- the first has nothing else (the ribbon
        # images render empty), the second has the real values. Left alone,
        # both rows survive and the label row is mistaken for the table's
        # header (Josip Broz Tito "Domestic awards" finding: "2nd row" /
        # "3rd row" / "4th row" each appeared twice, once as a spurious
        # all-blank header/row and once duplicated onto the real data row).
        # Merge each such pair into the single real data row.
        if len(rows) >= 2:
            merged_rows, merged_headers, merged_full = [], [], []
            i = 0
            while i < len(rows):
                row = rows[i]
                if (i + 1 < len(rows) and row[0] and not any(row[1:])
                        and rows[i + 1][0] == row[0] and any(rows[i + 1][1:])):
                    merged_rows.append(rows[i + 1])
                    merged_headers.append(headers.get(i) or headers.get(i + 1, False))
                    merged_full.append(False)
                    i += 2
                else:
                    merged_rows.append(row)
                    merged_headers.append(headers.get(i, False))
                    merged_full.append(full_header.get(i, False))
                    i += 1
            rows = merged_rows
            nrows = len(rows)
            headers = dict(enumerate(merged_headers))
            full_header = dict(enumerate(merged_full))
        # drop columns that are empty in every DATA row (image-only or
        # citation-only columns; header text alone doesn't keep a column).
        # "data row" means NOT a full header row (every cell th) -- a row
        # whose only th is a row-label ("! scope=row | USA" leading a data
        # row) must still count as data, or a table where MOST data rows use
        # row-label th cells loses every column the moment it also has one
        # blank spacer row (that lone spacer becomes the sole "data" row and
        # evicts every column): the Aircraft-carriers-operated-and-sunk /
        # CVs-CVLs-CVEs-MACs / Number-of-carriers-sunk findings.
        data_rows = [rows[i] for i in range(nrows) if not full_header.get(i)] or rows
        keep_cols = [cc for cc in range(ncols)
                     if any(row[cc] for row in data_rows)]
        rows = [[row[cc] for cc in keep_cols] for row in rows]
        rows = [row for row in rows if any(cell for cell in row)]
        # Per-row chart-expansion guard: a row where the same few LONG values
        # repeat 4x+ over is colspan chart layout (family trees, smeared
        # captions), not data — the group-level ratio check misses these when
        # chart rows interleave with normal connector rows (Chiang Kai-shek /
        # Enigma / Battle of the Atlantic findings). Only values >= 12 chars
        # count: short repeats are legitimate table furniture (ditto marks,
        # "Year" header expansions, "$666" pay columns — US Army pay tables,
        # Home front year headers, Lorenz Char./Count pair layouts).
        kept_rows = []
        dropped_degenerate = 0
        for row in rows:
            long_vals = [c for c in row if c and len(c) >= 12]
            if len(long_vals) >= 6 and len(set(long_vals)) * 4 <= len(long_vals):
                dropped_degenerate += 1
                continue
            kept_rows.append(row)
        if dropped_degenerate:
            self.report["warnings"].append(
                f"dropped {dropped_degenerate} degenerate chart-expansion "
                "row(s) (values repeated 4x+ across the row); verify by hand")
        rows = kept_rows
        if not rows or not keep_cols:
            return []
        # if the table has no genuine header row (all th rows were lifted as
        # titles, or it never had any), synthesize a blank one so the first
        # DATA row doesn't masquerade as a header. Skip this when a shared
        # header was carried forward from a sibling colspan-divider group
        # (forced_header_cells) -- that header already covers row 0, so the
        # synthetic blank row is a spurious empty data row instead (British
        # output index / Blitz finding: "Month | Output" header, then a
        # blank "|  |  |" row before September's real data).
        if forced_header_cells is None and not any(
                headers.get(i) for i in range(nrows)):
            # a first row styled with a background color is a visual header
            # (509th Composite Group finding) — promote it rather than
            # inserting a spurious blank header above it
            first_tr = trs[0] if trs else None
            styled = bool(first_tr is not None and (
                "background" in (first_tr.get("style") or "").lower()
                or any("background" in (c.get("style") or "").lower()
                       for c in first_tr.find_all(["td", "th"],
                                                  recursive=False))))
            if not styled:
                rows.insert(0, [""] * len(keep_cols))
        # A multi-tier header can be WIDER or NARROWER than the data rows
        # ("! colspan=11 | Penetration" over only ten per-distance header
        # cells, so the composite header has 13 columns and the rows 12). The
        # width test below then failed and, the blank-header synthesis being
        # skipped for a forced header, the FIRST DATA ROW became the header
        # and the real one was lost (8.8 cm KwK 36, 7.5 cm KwK 40, 5 cm KwK
        # 38 ... 2026-09-30 review pass). Align it to the data width: the
        # extra trailing header columns cover no data cell (truncate), a
        # missing one gets an empty label (pad). Only for a header peeled from
        # THIS group's own rows (header_run >= 2); a shared header carried
        # across groups is width-checked at its call site.
        if (forced_header_cells is not None and header_run >= 2
                and len(forced_header_cells) != ncols):
            forced_header_cells = (list(forced_header_cells[:ncols])
                                   + [""] * (ncols - len(forced_header_cells)))
        if forced_header_cells is not None and len(forced_header_cells) == ncols:
            header_row = [forced_header_cells[cc] for cc in keep_cols]
            lines = cap_lines + ["| " + " | ".join(header_row) + " |",
                     "|" + "|".join(["---"] * len(keep_cols)) + "|"]
            for row in rows:
                lines.append("| " + " | ".join(row) + " |")
            lines.append("")
            return lines
        lines = cap_lines + ["| " + " | ".join(rows[0]) + " |",
                 "|" + "|".join(["---"] * len(keep_cols)) + "|"]
        for row in rows[1:]:
            lines.append("| " + " | ".join(row) + " |")
        lines.append("")
        return lines

    def pre_block(self, node):
        # <pre> holds preformatted monospace text (alignment-table letter
        # substitutions, cipher worksheets) whose meaning depends on exact
        # column spacing -- clean_text()'s whitespace collapsing would
        # destroy it, so render verbatim inside a fenced code block instead
        # of falling through to the generic-div/warning path (Enigma
        # machine finding: 5 <pre> blocks -- the entire "Example enciphering
        # process" worked example -- were silently dropped with only a
        # 60-char warning each).
        text = node.get_text().replace("\xa0", " ").rstrip("\n")
        if not text.strip():
            return
        self.out.append("```")
        self.out.extend(line.rstrip() for line in text.split("\n"))
        self.out.append("```")
        self.out.append("")
        self.flush_notes()

    def table(self, tbl):
        # nested-table layout shells: render each inner table in sequence
        inner = tbl.find_all("table")
        if inner:
            self.report["warnings"].append(
                "layout table wrapping nested tables: rendered inner tables "
                "sequentially; verify ordering by hand")
            for t in inner:
                if not t.find("table"):
                    self.table(t)
            return

        # {{col-begin}}/{{multicol}} layout tables hold real lists in their
        # cells; flattening them destroys the lists (Channel Islands finding)
        cls_l = [c.lower() for c in (tbl.get("class") or [])]
        if any(c in ("col-begin", "multicol", "columns") for c in cls_l):
            for cell in tbl.find_all("td"):
                for c in cell.children:
                    if isinstance(c, Tag):
                        self.dispatch_block(c)
            return

        # unclassed single-row layout tables that place parallel lists side
        # by side purely for column formatting (e.g. "Foreign volunteers and
        # supporters" roster: {| style="width:100%;" |- | <list> | <list> |
        # <list> |}). The grid renderer below flattens each cell's <ul> to
        # one space-joined inline blob, gluing list items together with no
        # separator (two-word names run into the next name -- unreadable and
        # ambiguous). Detected shape: exactly one data row, every cell's
        # content is a list. Render like the col-begin/multicol case instead.
        # (Collaboration with Imperial Japan finding)
        top_trs = [tr for tr in tbl.find_all("tr", recursive=False)] or tbl.find_all("tr")
        data_trs = [tr for tr in top_trs if tr.find_all(["td", "th"], recursive=False)]
        if len(data_trs) == 1:
            layout_cells = data_trs[0].find_all(["td", "th"], recursive=False)
            if layout_cells and all(cell.find(["ul", "ol"]) for cell in layout_cells):
                self.report["warnings"].append(
                    "unclassed layout table with lists in every cell "
                    "(1 data row): rendered cells as sequential lists "
                    "instead of a GFM table")
                for cell in layout_cells:
                    for c in cell.children:
                        if isinstance(c, Tag):
                            self.dispatch_block(c)
                return

        caption = tbl.find("caption")
        if caption:
            cap = clean_text(self._children(caption), br=" ")
            cap = cap.replace("**", "")  # caption line is already bold
            if cap:
                self.out.append(f"**{cap}**")
                self.out.append("")

        trs = [tr for tr in tbl.find_all("tr")
               if "display:none" not in re.sub(r"\s", "", tr.get("style") or "")]

        def divider_text(tr, lenient=False):
            """Text of a single-cell colspan>=2 row, else None (not a divider).

            In `lenient` mode (only used once this table has already shown
            it follows the colspan-divider convention elsewhere) a lone TH
            cell with no sibling cells is ALSO treated as a divider even
            without colspan set -- editors are inconsistent about adding
            colspan="N" to every category-label row ("All carriers" lacked
            it while its siblings had it, so it fell through as a bogus
            1-cell data row instead of a group label).
            """
            cells = tr.find_all(["th", "td"], recursive=False)
            if len(cells) == 2:
                # a footer row shaped <th></th><td colspan=N>text</td> (an
                # empty row-label th + one wide cell) is a divider/footer in
                # disguise: it evaded the single-cell test, grid-expanded
                # into N duplicate cells, and the degenerate-row guard then
                # ate it outright (Cryptanalysis of the Enigma finding:
                # bombe-table footer rows).
                if not cells[0].get_text(strip=True):
                    try:
                        cs2 = int(cells[1].get("colspan", 1))
                    except (TypeError, ValueError):
                        cs2 = 1
                    if cs2 >= 2:
                        return clean_text(
                            self.inline(cells[1]), br=" ").replace("**", "")
                return None
            if len(cells) != 1:
                return None
            # a lone cell spanning ROWS is the first tier of a multi-row
            # column header ("! rowspan=2 | Federal subject" above the row of
            # per-column headers), never a group label: lifting it out as a
            # "**Federal subject**" line shifted every header one column left
            # (World War II casualties in Yugoslavia, 2026-09-30 review pass)
            try:
                if int(cells[0].get("rowspan", 1)) >= 2:
                    return None
            except (TypeError, ValueError):
                pass
            try:
                cs = int(cells[0].get("colspan", 1))
            except (TypeError, ValueError):
                cs = 1
            if cs < 2 and not (lenient and cells[0].name == "th"):
                return None
            return clean_text(self.inline(cells[0]), br=" ").replace("**", "")

        # Row 0, if a single-cell colspan row, is the table's overall title
        # (unchanged design: Hitler cabinet / War crimes / Cryptanalysis
        # findings). Every OTHER single-cell colspan row starts a new GROUP:
        # the data rows that follow it render as their OWN mini-table under
        # a bold group-label line, instead of being flattened into the main
        # table with the label discarded. A group that collects zero data
        # rows (colspan row immediately followed by another colspan row, or
        # by the end of the table) demotes to a plain trailing footer line
        # -- generalizing the original lone-footnote-row behavior to
        # mid-table category dividers (Allied landing craft in World War II
        # finding: "Assault vehicles" / "Landing ships" / "Second-line and
        # support vehicles" were being silently dropped from their rows and
        # dumped as three orphan paragraphs after one flattened 14-row table).
        title_line = None
        start = 0
        if trs and divider_text(trs[0]) is not None:
            title_line = divider_text(trs[0])
            start = 1
        groups = []          # [(label_or_None, [trs...]), ...]
        trailing = []        # plain footer lines (label with no data)
        cur_label = None
        cur_trs = []
        # Once ANY row in the remainder uses the strict (colspan>=2)
        # divider convention, treat lone bare-TH rows leniently too.
        lenient = any(divider_text(tr) is not None for tr in trs[start:])
        for tr in trs[start:]:
            dtext = divider_text(tr, lenient=lenient)
            if dtext is not None:
                if cur_trs:
                    groups.append((cur_label, cur_trs))
                elif cur_label:
                    trailing.append(cur_label)
                cur_label, cur_trs = dtext, []
            else:
                cur_trs.append(tr)
        if cur_trs:
            groups.append((cur_label, cur_trs))
        elif cur_label:
            trailing.append(cur_label)

        # A leading UNLABELED group that is itself one true multi-column
        # header row (every cell <th>, spanning >=2 columns) is the table's
        # REAL shared header, sitting above the first colspan divider in the
        # source rather than inside a normal <thead>. If every later labeled
        # group's row-width matches it, carry it forward as the header for
        # EACH group instead of rendering it as a header-only mini-table.
        shared_header_cells = None
        if len(groups) >= 2 and groups[0][0] is None:
            g0_grid, _, g0_full_header, g0_nrows = self._grid_rows(groups[0][1])
            if g0_grid and g0_nrows == 1 and g0_full_header.get(0):
                g0_ncols = max(cc for _, cc in g0_grid) + 1
                if g0_ncols >= 2 and all(lbl for lbl, _ in groups[1:]):
                    match = True
                    for _, gtrs in groups[1:]:
                        g_grid, _, _, _ = self._grid_rows(gtrs)
                        if g_grid and max(cc for _, cc in g_grid) + 1 != g0_ncols:
                            match = False
                            break
                    if match:
                        shared_header_cells = [g0_grid.get((0, cc), "")
                                                for cc in range(g0_ncols)]
                        groups = groups[1:]

        if title_line:
            self.out.append(f"**{title_line}**")
            self.out.append("")
        for label, group_trs in groups:
            if label:
                self.out.append(f"**{label}**")
                self.out.append("")
            self.out.extend(self._render_group_table(
                group_trs, forced_header_cells=shared_header_cells))
        for t in trailing:
            self.out.append(t)
            self.out.append("")
        self.flush_notes()

    def process_div(self, div):
        cls = div.get("class") or []
        if any(c in SKIP_DIV_CLASSES for c in cls):
            return
        if "quotebox" in cls:
            self.quotebox(div)
            return
        if "templatequotecite" in cls:
            return  # consumed by the preceding blockquote
        if "poem" in cls:
            for p in div.find_all("p"):
                self.paragraph(p)
            return
        if div.find("ol", class_="references") is not None:
            return  # a reflist wrapper that escaped section exclusion
        # generic wrapper divs ({{div col}}, overflow:scroll shells, bare
        # divs): dispatch real block children instead of flattening to a
        # run-on paragraph (Danish resistance / Red Orchestra / Military
        # production findings — the old fallback destroyed lists and tables)
        block_children = [c for c in div.children
                          if isinstance(c, Tag) and c.name in BLOCK_TAGS]
        if block_children:
            for c in div.children:
                if isinstance(c, Tag):
                    self.dispatch_block(c)
            return
        text = clean_text(self._children(div), br="\n")
        if text:
            self.report["warnings"].append(
                f"unhandled div (classes={cls}) rendered generically: "
                f"{text[:60]!r}")
            for line in text.split("\n"):
                if line.strip():
                    self.out.append(line.strip())
            self.out.append("")
            self.flush_notes()

    def dispatch_block(self, node, siblings=None, index=None):
        """Render one block-level node (used by run() and all recursions)."""
        if not isinstance(node, Tag):
            return
        cls = node.get("class") or []
        name = node.name
        if name in ("style", "link", "meta", "figure", "script"):
            return
        # headings reached through a wrapper div (e.g. an unclosed
        # overflow:scroll shell in the source wikitext swallowing the next
        # section — Military production's "Wartime Production: Canada"):
        # emit them here since run() never sees them at the top level
        level, htext = self.heading_of(node)
        if level:
            if is_excluded_heading(htext):
                self.report["sections_excluded"].append(htext)
                self.report["warnings"].append(
                    f"excluded heading {htext!r} found INSIDE a wrapper div; "
                    "its section content may leak — verify by hand")
            else:
                self.out.append("")
                self.out.append("#" * level + " " + htext)
                self.out.append("")
                self.report["sections_included"].append(htext)
                self.pending_notes = []
            return
        if name == "p":
            if "mw-empty-elt" in cls:
                return
            self.paragraph(node)
        elif name in ("ul", "ol"):
            if "gallery" in cls or any("gallery" in c for c in cls):
                return
            lines = self.list_block(node)
            if lines:
                self.out.extend(lines)
                self.out.append("")
                self.flush_notes()
        elif name == "dl":
            # MediaWiki "* label \n : detail" pattern parses to a <ul> (the
            # label, one <li>) immediately followed by a SIBLING <dl> (no
            # <dt>, just <dd>s) for the details -- visually indented under
            # the label on the live page via CSS, but NOT nested in the DOM.
            # The generic dt-less branch below renders such a dl at level 0,
            # flattening it back out to the same list level as the label it
            # belongs under (Destroyers-for-bases deal "British West Indies"
            # roster finding: 7 countries, same shape, each label and its
            # detail lines came out as unrelated top-level bullets). Detect
            # the adjacency and nest the detail one level under the label
            # instead.
            has_dt = node.find("dt", recursive=False) is not None
            prev = None
            if siblings is not None and index is not None:
                j = index - 1
                while j >= 0 and not isinstance(siblings[j], Tag):
                    j -= 1
                prev = siblings[j] if j >= 0 else None
            if not has_dt and isinstance(prev, Tag) and prev.name in ("ul", "ol"):
                if self.out and self.out[-1] == "":
                    self.out.pop()
                self.definition_list(node, level=1)
                self.out.append("")
                self.flush_notes()
            else:
                self.definition_list(node)
        elif name == "blockquote":
            attribution = None
            nxt = None
            if siblings is not None and index is not None:
                j = index + 1
                while j < len(siblings) and not isinstance(siblings[j], Tag):
                    j += 1
                nxt = siblings[j] if j < len(siblings) else None
            if (isinstance(nxt, Tag) and nxt.name == "div"
                    and "templatequotecite" in (nxt.get("class") or [])):
                attribution = clean_text(self.inline(nxt))
            elif isinstance(nxt, Tag) and nxt.name == "p":
                # Speculative peek: self.inline() has side effects (note
                # registration, report warnings) that must not leak if this
                # paragraph turns out NOT to be an attribution line. Without
                # the rollback, a footnote referenced in the (non-attribution)
                # next paragraph gets registered and flushed here -- printing
                # "[note N]: ..." BEFORE the block that actually first uses
                # the marker (Combined Bomber Offensive finding: notes 1/2
                # rendered above the Casablanca-directive quote; Joseph
                # Goebbels finding: note 5 "will and marriage" appeared above
                # the paragraph containing its only two [note 5] markers).
                note_num_before = dict(self.note_num)
                pending_before = list(self.pending_notes)
                warnings_before = len(self.report["warnings"])
                nxt_text = clean_text(self.inline(nxt))
                if nxt_text.startswith(("—", "–-", "- ")):
                    attribution = nxt_text
                    nxt["data-consumed"] = "1"
                else:
                    self.note_num = note_num_before
                    self.pending_notes = pending_before
                    del self.report["warnings"][warnings_before:]
            self.blockquote(node, attribution)
        elif name == "table":
            if any(c in SKIP_TABLE_CLASSES for c in cls):
                return
            # render ANY data table, not only class="wikitable" — classless
            # raw {| tables were silently skipped (War crimes / General
            # Government findings: whole district and massacre tables lost)
            self.table(node)
        elif name == "div":
            self.process_div(node)
        elif name == "pre":
            self.pre_block(node)
        elif name in ("h2", "h3", "h4", "h5", "h6"):
            pass  # headings are handled by run()
        else:
            self.report["warnings"].append(
                f"unhandled <{name}> (classes={cls}): "
                f"{node.get_text(' ', strip=True)[:60]!r}")

    # ---------- main walk ----------
    def heading_of(self, node):
        """Return (level, text) if node is a heading, else (None, None)."""
        if node.name == "div" and "mw-heading" in (node.get("class") or []):
            h = node.find(re.compile(r"^h[2-6]$"))
        elif re.fullmatch(r"h[2-6]", node.name or ""):
            h = node
        else:
            return None, None
        if h is None:
            return None, None
        h = BeautifulSoup(str(h), "html.parser").find(re.compile(r"^h[2-6]$"))
        for span in h.find_all("span", class_="mw-editsection"):
            span.decompose()
        return int(h.name[1]), clean_text(self.inline(h))

    def _drop_empty_headings(self):
        """Drop a ## / ### ... heading whose section rendered NOTHING.

        A section whose only content is excluded material -- a {{Main}} /
        {{Further}} hatnote, an image, a gallery, an {{Empty section}} tag,
        an infobox -- left a bare heading followed directly by the next
        heading of the same or a higher level (Vladimir Lenin "Works",
        Internment camps in France, Battle of Sidi Barrani "Orders of
        battle", galleries ... ~100 entries, 2026-09-30 review pass). The
        corpus convention excludes hatnotes and images entirely, so the empty
        heading is their residue and goes too (no "Main article:" pointer is
        invented). Walked from the end, so a parent whose only children were
        empty subsections goes as well. Each one is reported as an excluded
        section with a warning, which keeps the wikitext audit quiet.
        """
        out = self.out
        dropped = []
        next_level = 0          # level of the next non-blank line if heading
        next_is_content = False  # end of file counts as "no content"
        for i in range(len(out) - 1, -1, -1):
            line = out[i]
            if not line.strip():
                continue
            m = re.match(r"(#{2,6}) ", line)
            if m:
                lvl = len(m.group(1))
                if not next_is_content and (next_level == 0 or next_level <= lvl):
                    dropped.append((i, line[lvl + 1:]))
                    out[i] = None
                    continue          # the following state is unchanged
                next_level, next_is_content = lvl, False
            elif line.startswith("# "):
                next_level, next_is_content = 1, False
            else:
                next_level, next_is_content = 0, True
        if not dropped:
            return
        self.out = [ln for ln in out if ln is not None]
        for _, htext in reversed(dropped):
            if htext in self.report["sections_included"]:
                self.report["sections_included"].remove(htext)
            self.report["sections_excluded"].append(htext)
            self.report["warnings"].append(
                f"empty section {htext!r} dropped (its content was excluded "
                "material only)")

    def run(self):
        root = self.soup.find("div", class_="mw-parser-output")
        if root is None:
            raise SystemExit("no mw-parser-output div found in HTML")
        children = [c for c in root.find_all(recursive=False)]
        self.out.append(f"# {self.title_md}")
        self.out.append("")

        skipping = False  # inside an excluded H2 section
        for i, node in enumerate(children):
            if not isinstance(node, Tag):
                continue
            if node.get("data-consumed"):
                continue
            level, htext = self.heading_of(node)
            if level:
                if level == 2:
                    skipping = is_excluded_heading(htext)
                    if skipping:
                        self.report["sections_excluded"].append(htext)
                        continue
                if skipping:
                    self.report["sections_excluded"].append(htext)
                    continue
                self.out.append("")
                self.out.append("#" * level + " " + htext)
                self.out.append("")
                self.report["sections_included"].append(htext)
                self.pending_notes = []
                continue
            if skipping:
                continue
            if self._dl_is_bare_simple(node):
                # never START a quote run at a dl that directly follows a
                # ul/ol: that adjacency is the MediaWiki "* label / : detail"
                # pattern owned by dispatch_block's dl-nesting rule
                # (Destroyers-for-bases finding) -- without this guard the
                # quote run swallowed the whole label/detail roster into one
                # blockquote.
                j = i - 1
                while j >= 0 and not isinstance(children[j], Tag):
                    j -= 1
                prev = children[j] if j >= 0 else None
                follows_list = isinstance(prev, Tag) and prev.name in ("ul", "ol")
                if not follows_list:
                    end, run_nodes = self._quote_run(children, i)
                    dl_scores = [self._quote_run_score(d) for d in run_nodes
                                 if d.name == "dl"]
                    if dl_scores and max(dl_scores) >= 10:
                        self.render_quote_run(run_nodes)
                        for rn in run_nodes:
                            rn["data-consumed"] = "1"
                        continue
            self.dispatch_block(node, siblings=children, index=i)

        self._drop_empty_headings()
        body = "\n".join(self.out).replace(CITE, "")  # never in output
        body = re.sub(r"\n{3,}", "\n\n", body).strip() + "\n"
        body = MAINTENANCE_TAG_RE.sub("", body)
        self.report["notes_count"] = len(self.note_num)
        return body


# ---------- fetch + audit ----------

def api_get(params, retries=6):
    url = API + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < retries - 1:
                wait = int(e.headers.get("Retry-After", "5") or 5)
                time.sleep(min(max(wait, 3) * (attempt + 1), 60))
                continue
            raise


def fetch_parse(title, retries=6):
    data = api_get({
        # `revid` (#184, 2026-09-30): the revision this render used, for the
        # provenance ledger; same call, no second fetch, output unchanged.
        "action": "parse", "page": title, "prop": "text|displaytitle|revid",
        "redirects": 1, "format": "json", "formatversion": "2",
    }, retries=retries)
    if "error" in data:
        raise SystemExit(f"API error: {data['error']}")
    return data["parse"]


def fetch_wikitext(title, retries=6):
    data = api_get({
        "action": "parse", "page": title, "prop": "wikitext",
        "redirects": 1, "format": "json", "formatversion": "2",
    }, retries=retries)
    return data["parse"]["wikitext"]


def fetch_rev_timestamp(revid, retries=6):
    """The ISO timestamp of revision `revid` (#184 provenance ledger).
    action=parse does not return it, so this is one small query by revid,
    exact whenever it runs because a revision's timestamp never changes."""
    data = api_get({
        "action": "query", "revids": revid, "prop": "revisions",
        "rvprop": "ids|timestamp", "format": "json", "formatversion": "2",
    }, retries=retries)
    return data["query"]["pages"][0]["revisions"][0]["timestamp"]


def _now_iso():
    import datetime
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def _converter_md5():
    import hashlib
    with open(os.path.abspath(__file__), "rb") as f:
        return hashlib.md5(f.read()).hexdigest()


def displaytitle_to_md(display_html, fallback):
    if not display_html:
        return fallback
    frag = BeautifulSoup(display_html, "html.parser")
    def walk(n):
        if isinstance(n, NavigableString):
            return str(n)
        if isinstance(n, Tag):
            inner = "".join(walk(c) for c in n.children)
            if n.name in ("i", "em"):
                return f"*{inner}*"
            if n.name in ("b", "strong"):
                return f"**{inner}**"
            return inner
        return ""
    md = "".join(walk(c) for c in frag.children).strip()
    return md or fallback


def wikitext_headings(wikitext):
    import html as _html
    heads = []
    for m in re.finditer(r"^(={2,6})\s*(.+?)\s*\1\s*$", wikitext, re.M):
        text = _html.unescape(m.group(2))  # &nbsp; etc. -> real characters
        text = re.sub(r"<!--.*?-->", "", text)
        # strip {{anchor|...}} and inline HTML before comparing — the audit
        # reported phantom missing headings otherwise (Italian resistance /
        # Strategic bombing findings)
        text = re.sub(r"\{\{\s*[Aa]nchor\s*\|[^{}]*\}\}", "", text)
        text = re.sub(r"<[^>]+>", "", text)
        text = re.sub(r"\[\[(?:[^\[\]|]*\|)?([^\[\]|]*)\]\]", r"\1", text)
        # render simple templates to their display arg: {{lang|de|X}} -> X
        text = re.sub(r"\{\{[^{}|]*\|(?:[^{}|]*\|)*([^{}|]*)\}\}", r"\1", text)
        text = text.replace("''", "").strip()
        heads.append((len(m.group(1)), text))
    return heads


def norm_head(s):
    s = unicodedata.normalize("NFKC", s)
    s = s.replace("*", "").replace("_", "")  # markdown emphasis vs wikitext ''
    return re.sub(r"\s+", " ", s).strip().lower()


def audit_sections(wikitext, report):
    included = {norm_head(t) for t in report["sections_included"]}
    excluded = {norm_head(t) for t in report["sections_excluded"]}
    missing = []
    in_excluded_h2 = False
    for level, text in wikitext_headings(wikitext):
        k = norm_head(text)
        if level == 2:
            in_excluded_h2 = k in excluded or is_excluded_heading(text)
        if k in included or k in excluded:
            continue
        if in_excluded_h2 or is_excluded_heading(text):
            continue
        missing.append(text)
    report["headings_missing_from_output"] = missing


def scan_forbidden(body, report):
    hits = [s for s in FORBIDDEN_SUBSTRINGS if s in body]
    hits += sorted({m.group(0) for m in MAINTENANCE_TAG_RE.finditer(body)})
    report["forbidden_hits"] = hits


def render_title(title, audit=False, retries=6):
    """LIBRARY ENTRY POINT: live Wikipedia title -> (markdown, report).

    Same pipeline `main()` runs, callable in-process. Added 2026-08-24 so the
    inference framework's `web_fetch` tool can hand a model this renderer's
    output instead of a crude tag-strip whenever it fetches a Wikipedia URL
    (Wayne's call): the reader gets real markdown — headings, paragraphs,
    GitHub tables, blockquotes, footnotes — with citation markers, navboxes,
    infoboxes, image captions and reference sections already gone.

    `audit=False` skips the wikitext section audit (a second API round trip
    that matters when building the gold corpus, not when reading a page).
    """
    report = {"title": title, "sections_included": [],
              "sections_excluded": [], "warnings": []}
    # retries=1 lets a CALLER own the backoff. api_get sleeps INSIDE this
    # call, and the inference tools hold a MediaWiki concurrency slot across
    # it -- so an internal sleep there blocks every other worker thread's
    # Wikipedia access, which is precisely the wrong behavior while being
    # rate-limited (found 2026-08-24).
    # provenance (#184, 2026-09-30): additive report fields, no extra fetch
    report["fetched_at"] = _now_iso()
    report["converter_md5"] = _converter_md5()
    parsed = fetch_parse(title, retries=retries)
    report["revid"] = parsed.get("revid")
    if parsed.get("title") and parsed["title"] != title:
        report["warnings"].append(
            f"redirect followed: {title!r} -> {parsed['title']!r}")
        report["resolved_title"] = parsed["title"]
    title_md = displaytitle_to_md(parsed.get("displaytitle", ""),
                                  parsed.get("title", title))
    soup = BeautifulSoup(parsed["text"], "html.parser")
    body = Renderer(soup, title_md, report).run()
    scan_forbidden(body, report)
    if audit:
        try:
            audit_sections(fetch_wikitext(title, retries=retries), report)
        except Exception as e:            # audit is best-effort
            report["warnings"].append(f"wikitext audit failed: {e}")
    report["chars"] = len(body)
    return body, report


def main():
    global API
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--title", required=True, help="Wikipedia article title")
    ap.add_argument("--html", help="use a saved action=parse HTML file instead of fetching")
    ap.add_argument("-o", "--out", help="output .md path (default: stdout)")
    ap.add_argument("--report", help="write the JSON report here")
    ap.add_argument("--api-url", default=API,
                    help="MediaWiki Action API URL (default: %(default)s)")
    ap.add_argument("--no-audit", action="store_true",
                    help="skip the wikitext section audit")
    args = ap.parse_args()
    API = args.api_url

    report = {"title": args.title, "sections_included": [],
              "sections_excluded": [], "warnings": []}

    if args.html:
        html = open(args.html, encoding="utf-8").read()
        title_md = args.title
    else:
        # provenance (#184, 2026-09-30): what promote_article.py records in
        # the ledger. Additive report fields; the rendered body is unchanged.
        report["fetched_at"] = _now_iso()
        report["converter_md5"] = _converter_md5()
        parsed = fetch_parse(args.title)
        report["revid"] = parsed.get("revid")
        try:
            report["rev_timestamp"] = fetch_rev_timestamp(report["revid"])
        except Exception as e:  # best-effort; promote_article.py refuses without it
            report["warnings"].append(f"revision timestamp lookup failed: {e}")
        html = parsed["text"]
        if parsed.get("title") and parsed["title"] != args.title:
            report["warnings"].append(
                f"redirect followed: {args.title!r} -> {parsed['title']!r}")
            report["resolved_title"] = parsed["title"]
        title_md = displaytitle_to_md(parsed.get("displaytitle", ""),
                                      parsed.get("title", args.title))

    soup = BeautifulSoup(html, "html.parser")
    body = Renderer(soup, title_md, report).run()

    scan_forbidden(body, report)
    if not args.no_audit and not args.html:
        try:
            audit_sections(fetch_wikitext(args.title), report)
        except Exception as e:  # audit is best-effort
            report["warnings"].append(f"wikitext audit failed: {e}")
    report["chars"] = len(body)

    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(body)
    else:
        sys.stdout.write(body)
    if args.report:
        with open(args.report, "w", encoding="utf-8") as f:
            json.dump(report, f, indent=1, ensure_ascii=False)

    status = "OK" if not report["forbidden_hits"] and \
        not report.get("headings_missing_from_output") else "NEEDS REVIEW"
    print(f"[{status}] {title_md}: {report['chars']:,} chars, "
          f"{len(report['sections_included'])} sections included, "
          f"{len(report['sections_excluded'])} excluded, "
          f"{report['notes_count']} notes, {len(report['warnings'])} warnings",
          file=sys.stderr)
    if report["forbidden_hits"]:
        print("  forbidden substrings:", report["forbidden_hits"], file=sys.stderr)
    if report.get("headings_missing_from_output"):
        print("  headings missing:", report["headings_missing_from_output"],
              file=sys.stderr)
    for w in report["warnings"]:
        print("  warn:", w[:160], file=sys.stderr)


if __name__ == "__main__":
    main()
