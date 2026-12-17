#!/usr/bin/env python3
"""Clean the pdftotext -layout extraction of arXiv:2607.26637v1 into a
ground-truth markdown doc for the Shards bench.

- Strip form feeds, the arXiv page header line, lone-digit page numbers.
- De-hyphenate line-break hyphenation (158 cases).
- De-letter-space section headers (pdftotext -layout splits "INTRODUCTION"
  into "I NTRODUCTION") and emit them as `## ` headers (the runner splits
  on those).
- Reflow wrapped body lines into paragraphs in the main sections;
  keep References and Appendix lines verbatim (prompt listings, tables).
- Chunk any section over 5800 chars at block boundaries into
  "Title — i/N" chunks, so the NGS driver's 6000-byte body cap never
  silently truncates a section's tail.
- Never let a paper line starting with "## " (prompt listings in
  Appendix A) reach the output at line start: appendix lines starting
  with '#' get a leading space.
No summarising: the output is the paper's own text, cleaned.
"""
import os, re, sys

SRC = os.path.expanduser("~/workspace/research-lab/bench/arxiv-2607.26637-filesystem-memory.txt")
DST = os.path.expanduser("~/workspace/research-lab/bench/arxiv-2607.26637-filesystem-memory.md")
MAX_CHUNK = 5800

def deletter(s):
    """Undo pdftotext -layout letter-spacing in headers.

    - A lone single letter + a >=2-char uppercase word merges:
      'F ILESYSTEM' -> 'FILESYSTEM', 'M EMORY' -> 'MEMORY'.
    - A run of >=3 single letters joins into one word (spelled-out
      acronym): 'L O C O M O GOLD' -> 'LOCOMO GOLD'.
    - A run of exactly 2 singles keeps the first as its own word and
      merges the second with the following word: 'E U SE' -> 'E USE'
      (appendix letter + word), 'A P ROMPTS' -> 'A PROMPTS'.
    - A single letter glued to a leading '(' or '-' merges the same way:
      '(R EORGANIZED' -> '(REORGANIZED', '-S ETTING' -> '-SETTING'."""
    toks = s.split()
    out, i = [], 0
    def single(tok):
        # Returns the token if tok is a lone letter (optionally after
        # '(' or '-'), else None.
        if len(tok) == 1 and tok.isupper():
            return tok
        if len(tok) == 2 and tok[0] in "(-" and tok[1].isupper():
            return tok
        return None
    while i < len(toks):
        s1 = single(toks[i])
        if s1 is None:
            out.append(toks[i])
            i += 1
            continue
        # Measure the run of single letters starting here.
        j = i
        while j < len(toks) and single(toks[j]) is not None:
            j += 1
        run = toks[i:j]
        if len(run) >= 3:
            out.append("".join(t[1] if len(t) == 2 else t for t in run))
            i = j
            continue
        if len(run) == 2:
            # Keep the first single as its own word; merge the second
            # with the following word if it qualifies.
            out.append(run[0])
            i += 1
            if i < len(toks):
                s2 = single(toks[i])
                if s2 is not None and i + 1 < len(toks) and len(toks[i + 1]) >= 2 \
                        and toks[i + 1][0].isupper():
                    prefix = s2[0] if len(s2) == 2 else ""
                    out.append(prefix + s2[-1] + toks[i + 1])
                    i += 2
                    continue
                out.append(toks[i])
                i += 1
            continue
        # Run of exactly 1: merge with the following word if it qualifies.
        if i + 1 < len(toks) and len(toks[i + 1]) >= 2 and toks[i + 1][0].isupper():
            prefix = s1[0] if len(s1) == 2 else ""
            out.append(prefix + s1[-1] + toks[i + 1])
            i += 2
        else:
            out.append(toks[i])
            i += 1
    return " ".join(out)

def clean_header(h):
    # NOTE: do NOT call deletter again here — header_title already did.
    # A second pass would merge the appendix letter into the next word
    # ('B EXAMPLE' -> 'BEXAMPLE').
    h = re.sub(r"\(\s+", "(", h)
    h = re.sub(r"\s+\)", ")", h)
    h = re.sub(r"\s+,", ",", h)
    h = re.sub(r"\s+:", ":", h)
    h = re.sub(r" - ", "-", h)
    h = re.sub(r" -([A-Za-z])", r"-\1", h)
    h = re.sub(r"-\s+", "-", h)
    h = re.sub(r"(\d)\s+([A-Z])$", r"\1\2", h)
    h = re.sub(r"\s+", " ", h).strip()
    return h

HEADER_PATTERNS = [
    # (regex on the de-lettered line, group that is the full title)
    (re.compile(r"^(ABSTRACT|REFERENCES|APPENDIX|ACKNOWLEDGEMENTS)$"), 1),
    (re.compile(r"^(\d+(?:\.\d+)?)\s+([A-Z][A-Z0-9 ,()\-—.&'/:\"]+)$"), 0),
    (re.compile(r"^([A-E](?:\.\d+)?)\s+([A-Z][A-Z0-9 ,()\-—.&'/:\"]+)$"), 0),
]

def header_title(line):
    """Return the section title if the de-lettered line is a header, else None."""
    d = deletter(line.strip())
    for pat, _ in HEADER_PATTERNS:
        m = pat.match(d)
        if m:
            return clean_header(d)
    return None

def is_appendix_section(title):
    return bool(re.match(r"^[A-E](\.\d+)?\b", title)) or title == "APPENDIX"

def main():
    raw = open(SRC, encoding="utf-8", errors="replace").read()
    lines = raw.split("\n")
    # 1. Drop form feeds, arXiv page header, lone-digit page numbers.
    kept = []
    dropped_header = dropped_digit = 0
    for ln in lines:
        ln = ln.replace("\f", "")
        s = ln.strip()
        if re.match(r"^arXiv:2607\.26637v1", s):
            dropped_header += 1
            continue
        if re.fullmatch(r"\d+", s):
            dropped_digit += 1
            continue
        kept.append(ln)
    lines = kept
    # 2. De-hyphenate: line ends with '-' and the next NON-BLANK line
    # starts lowercase. Two guards: (a) skip lines with wide interior
    # gaps — those are two-column table rows, where the line's end is
    # one column and the next line's start is the OTHER column, so
    # joining fabricates words ('mem-' + 'start' -> 'memstart');
    # (b) skip over whitespace-only lines between the hyphen and its
    # continuation (pdftotext inserts them).
    # Repeat to a fixpoint: a join can produce a line that itself ends
    # with '-' ('man-' + 'agement ... as mem-' leaves '... as mem-'),
    # and that joined line is only re-checked on the next pass.
    joined_total = 0
    for _pass in range(5):
        joined = 0
        out = []
        i = 0
        while i < len(lines):
            ln = lines[i]
            if ln.rstrip().endswith("-"):
                tableish = bool(re.search(r" {3,}", ln.strip()))
                j = i + 1
                while j < len(lines) and not lines[j].strip():
                    j += 1
                if (not tableish and j < len(lines)):
                    nxt = lines[j].lstrip()
                    if nxt and nxt[0].islower():
                        out.append(ln.rstrip()[:-1] + nxt)
                        joined += 1
                        i = j + 1
                        continue
            out.append(ln)
            i += 1
        lines = out
        joined_total += joined
        if joined == 0:
            break
    joined = joined_total
    # 3. Split into sections on headers.
    sections = []  # (title, [lines])
    cur_title, cur_lines = "Intro", []
    for ln in lines:
        t = header_title(ln)
        if t is not None:
            sections.append((cur_title, cur_lines))
            cur_title, cur_lines = t, []
        else:
            cur_lines.append(ln)
    sections.append((cur_title, cur_lines))
    # 4. Build blocks per section.
    doc_sections = []  # (title, [block strings])
    for title, slines in sections:
        blocks = []
        if title == "Intro":
            # Title + authors + affiliations: keep lines as-is (de-letter title line).
            for ln in slines:
                s = ln.strip()
                if not s:
                    continue
                blocks.append(deletter(s) if s.isupper() or s.startswith("F ") else s)
            # Fix the title line specifically.
            if blocks:
                blocks[0] = clean_header(blocks[0])
            doc_sections.append((title, blocks))
            continue
        if title == "REFERENCES" or is_appendix_section(title):
            # Verbatim lines; protect '## ' at line start.
            for ln in slines:
                s = ln.rstrip()
                if not s.strip():
                    continue
                ls = s.lstrip()
                if ls.startswith("#"):
                    blocks.append(" " + ls)
                else:
                    blocks.append(ls)
            doc_sections.append((title, blocks))
            continue
        # Main sections: reflow body lines into paragraphs.
        para, buf = [], []
        def flush():
            if buf:
                para.append(" ".join(buf))
                buf.clear()
        for ln in slines:
            s = ln.strip()
            if not s:
                flush()
                continue
            if re.match(r"^(Figure|Table)\s+\d+[.:]", s):
                flush()
                para.append(s)
                continue
            if re.match(r"^[-•·]\s", s) or re.match(r"^\(\w\)\s", s):
                flush()
                para.append(s)
                continue
            if re.search(r" {3,}", s):
                # Table-ish row: keep as its own line.
                flush()
                para.append(s)
                continue
            buf.append(s)
        flush()
        doc_sections.append((title, para))
    # 5. Chunk and emit.
    md = []
    n_chunks = 0
    report = []
    for title, blocks in doc_sections:
        # Split blocks into chunks of <= MAX_CHUNK chars (header included approx).
        chunks, cur, cur_len = [], [], 0
        for b in blocks:
            blen = len(b) + 2  # + blank line
            if cur and cur_len + blen > MAX_CHUNK:
                chunks.append(cur)
                cur, cur_len = [], 0
            if blen > MAX_CHUNK:
                # Single over-long block: split on sentence boundaries.
                parts, rest = [], b
                while len(rest) > MAX_CHUNK:
                    cut = rest.rfind(". ", 0, MAX_CHUNK)
                    cut = cut + 1 if cut > 1000 else MAX_CHUNK
                    parts.append(rest[:cut].strip())
                    rest = rest[cut:].strip()
                if rest:
                    parts.append(rest)
                for p in parts:
                    if cur and cur_len + len(p) + 2 > MAX_CHUNK:
                        chunks.append(cur)
                        cur, cur_len = [], 0
                    cur.append(p)
                    cur_len += len(p) + 2
            else:
                cur.append(b)
                cur_len += blen
        if cur:
            chunks.append(cur)
        if not chunks:
            continue
        n = len(chunks)
        for idx, ch in enumerate(chunks):
            h = title if n == 1 else f"{title} — {idx + 1}/{n}"
            body = "\n\n".join(ch)
            md.append(f"## {h}\n\n{body}\n")
            n_chunks += 1
        report.append((title, len(blocks), n, sum(len(b) for b in blocks)))
    text = "\n".join(md)
    # The Intro section must come before the first ## header: the driver
    # treats pre-first-header text as "Intro". Our emit above put a
    # "## Intro" header on it; strip that one header line.
    text = text.replace("## Intro\n\n", "", 1)
    # Mid-line split compounds: pdftotext sometimes keeps a line-break
    # hyphenation on one line ('does-not- amortize'). Join word- word
    # into word-word, EXCEPT before 'and'/'or', where the hyphen is a
    # legitimate suspended hyphen ('provider- and price-independent').
    def _join_split(m):
        if m.group(2).lower() in ("and", "or"):
            return m.group(0)
        return m.group(1) + "-" + m.group(2)
    text = re.sub(r"([a-z])- ([a-z]+)", _join_split, text)
    open(DST, "w").write(text)
    print(f"dropped arXiv headers: {dropped_header}, lone digits: {dropped_digit}, hyphen joins: {joined}")
    print(f"sections: {len(report)}, chunks: {n_chunks}, total chars: {len(text)}")
    for title, nblocks, nch, chars in report:
        print(f"  {title!r}: {nblocks} blocks, {nch} chunk(s), {chars} chars")

if __name__ == "__main__":
    main()
