"""Table extraction from PDFs.

Two detection strategies (via pdfplumber):
- lattice: finds tables drawn with explicit lines (typical of exported reports)
- stream: finds tables from aligned text columns (line-less tables)

"auto" runs both and keeps the best tables per page. Everything is then
cleaned up: cells are stripped, fully-empty rows and columns are dropped.
"""

import io

import pdfplumber

LATTICE_SETTINGS = {"vertical_strategy": "lines", "horizontal_strategy": "lines"}
STREAM_SETTINGS = {"vertical_strategy": "text", "horizontal_strategy": "text"}

# Stream detection needs at least this many cleaned rows to count as a table.
# It keeps short wrapped prose (which the text strategy often mistakes for
# rows) out of the results; longer paragraphs are caught by the
# word-crossing check in _split_stream_table.
MIN_STREAM_ROWS = 3

# A stream group is prose, not a table, when words routinely straddle the
# column boundaries — that straddling is what chops "by" into "b" | "y".
# Words in a real table sit inside their columns. Reject a group when
# more than this share of its word-bearing rows contain a crossing word,
# provided at least MIN_CROSSING_WORDS words cross in total (so one long
# word in a tight column, or a lone spanning header row, can't sink a
# small table).
MAX_CROSSING_ROW_SHARE = 0.25
MIN_CROSSING_WORDS = 3


def clean_table(rows):
    """Strip cells, drop fully-empty rows, then fully-empty columns."""
    if not rows:
        return []
    cleaned = [[(c or "").strip() for c in row] for row in rows]
    cleaned = [row for row in cleaned if any(cell for cell in row)]
    if not cleaned:
        return []
    width = max(len(row) for row in cleaned)
    padded = [row + [""] * (width - len(row)) for row in cleaned]
    keep = [i for i in range(width) if any(row[i] for row in padded)]
    return [[row[i] for i in keep] for row in padded]


def _column_boundaries(table):
    """Interior column x-boundaries of a stream-detected table."""
    edges = sorted({
        round(x, 1)
        for row in table.rows for cell in row.cells if cell
        for x in (cell[0], cell[2])
    })
    return edges[1:-1] if len(edges) > 2 else []


def _looks_like_prose(table, row_indexes, boundaries, words):
    """True when a group's words routinely straddle column boundaries.

    See MAX_CROSSING_ROW_SHARE. Rows with no words (spacer bands) don't
    count either way.
    """
    if not boundaries or not words:
        return False
    word_rows = 0
    crossing_rows = 0
    crossing_words = 0
    for i in row_indexes:
        _x0, top, _x1, bottom = table.rows[i].bbox
        row_words = [w for w in words
                     if top <= (w["top"] + w["bottom"]) / 2 <= bottom]
        if not row_words:
            continue
        word_rows += 1
        crossed = [w for w in row_words
                   if any(w["x0"] < b - 0.5 and w["x1"] > b + 0.5
                          for b in boundaries)]
        crossing_words += len(crossed)
        if crossed:
            crossing_rows += 1
    return (word_rows > 0
            and crossing_words >= MIN_CROSSING_WORDS
            and crossing_rows / word_rows > MAX_CROSSING_ROW_SHARE)


def _split_stream_table(table, words=None):
    """Split one stream-detected table into real tables.

    The text strategy tiles the whole text region into row bands, so wrapped
    prose lines become abnormally tall bands mixed in with the table rows.
    Tall bands are split points; only groups with at least MIN_STREAM_ROWS
    cleaned rows are kept as tables. Row count alone can't keep prose
    out — an ordinary paragraph has 3-6 lines — so a group whose words
    routinely straddle the column boundaries is also rejected as prose
    (see _looks_like_prose).
    """
    raw = table.extract()
    heights = [row.bbox[3] - row.bbox[1] for row in table.rows]
    if not heights:
        # A stream-detected table with no rows has no median height to
        # split on; there is nothing to extract from it.
        return []
    if words is None:
        page = getattr(table, "page", None)
        words = page.extract_words() if page is not None else []
    boundaries = _column_boundaries(table)
    median = sorted(heights)[len(heights) // 2]
    groups, current = [], []
    for i, height in enumerate(heights):
        if current and height > 1.6 * median:
            groups.append(current)
            current = []
        current.append(i)
    if current:
        groups.append(current)
    tables = []
    for group in groups:
        cleaned = clean_table([raw[i] for i in group])
        if len(cleaned) < MIN_STREAM_ROWS:
            continue
        if _looks_like_prose(table, group, boundaries, words):
            continue
        tables.append(cleaned)
    return tables


def _extract_stream(page):
    """Stream extraction with prose filtering (see _split_stream_table)."""
    tables = []
    words = page.extract_words()
    for table in page.find_tables(STREAM_SETTINGS):
        for rows in _split_stream_table(table, words):
            tables.append(rows)
    return tables


def _same_table(a, b):
    if len(a) != len(b):
        return False
    return all(
        len(ra) == len(rb) and all(ca == cb for ca, cb in zip(ra, rb))
        for ra, rb in zip(a, b)
    )


def _cells_equal_modulo_splits(cells_a, cells_b):
    """True when one cell list is the other with some cells split in two.

    Same joined text, and one list's cell boundaries are a subset of the
    other's — so ["Po", "p"] matches ["Pop"], but ["ab", "c"] does not
    match ["a", "bc"]: their boundaries (2 vs 1) are unrelated, so the
    rows are genuinely different, not one table split two ways.
    """
    if "".join(cells_a) != "".join(cells_b):
        return False

    def boundaries(cells):
        pos, cuts = 0, set()
        for cell in cells[:-1]:
            pos += len(cell)
            cuts.add(pos)
        return cuts

    cuts_a, cuts_b = boundaries(cells_a), boundaries(cells_b)
    return cuts_a <= cuts_b or cuts_b <= cuts_a


def _rows_equal_modulo_splits(a, b):
    """True when both tables hold the same rows, but one splits cells further.

    Stream detection sometimes chops a narrow column in two ("Pop" -> "P",
    "op") while lattice gets it right. Joining the cells back up exposes
    that the two tables are the same table.
    """
    if len(a) != len(b):
        return False
    return all(_cells_equal_modulo_splits(ra, rb) for ra, rb in zip(a, b))


def _dedupe(tables):
    """Drop duplicate tables, keeping the one found first (lattice wins)."""
    unique = []
    for table in tables:
        dup = False
        for u in unique:
            if table["page"] != u["page"]:
                continue
            if _same_table(table["rows"], u["rows"]) or _rows_equal_modulo_splits(table["rows"], u["rows"]):
                dup = True
                break
        if not dup:
            unique.append(table)
    return unique


def extract_tables(pdf_bytes, method="auto", max_pages=20):
    """Extract tables from PDF bytes.

    Returns (tables, page_count) where tables is a list of dicts:
    {"page": 1-based page number, "index": index on that page,
     "method": "lattice"|"stream", "rows": list of row lists,
     "nrows": int, "ncols": int}.

    Stream detection keeps only tables with 3+ rows (see MIN_STREAM_ROWS)
    and rejects prose paragraphs beside a line-less table (their words
    straddle the column boundaries; see _looks_like_prose). Tiny line-less
    tables may be missed. Scanned/image PDFs have no text to extract and
    return nothing.
    """
    if method not in ("auto", "lattice", "stream"):
        raise ValueError("method must be 'auto', 'lattice' or 'stream'")
    if max_pages < 1:
        # pdf.pages[:-5] would silently drop the last five pages, so a bad
        # limit fails loudly instead of returning partial results.
        raise ValueError("max_pages must be at least 1")

    tables = []
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        page_count = len(pdf.pages)
        pages = pdf.pages[:max_pages]
        for page in pages:
            found = []
            if method in ("auto", "lattice"):
                raw = page.extract_tables(LATTICE_SETTINGS) or []
                for rows in raw:
                    rows = clean_table(rows)
                    if rows:
                        found.append({"method": "lattice", "rows": rows})
            if method in ("auto", "stream"):
                for rows in _extract_stream(page):
                    found.append({"method": "stream", "rows": rows})
            found = _dedupe([{
                "page": page.page_number,
                "index": i,
                "method": t["method"],
                "rows": t["rows"],
                "nrows": len(t["rows"]),
                "ncols": len(t["rows"][0]),
            } for i, t in enumerate(found)])
            for i, table in enumerate(found):
                table["index"] = i
                tables.append(table)
    return tables, page_count


def render_page(pdf_bytes, page_number, resolution=110):
    """Render one PDF page (1-based) to PNG bytes for the side-by-side preview."""
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        if page_number < 1 or page_number > len(pdf.pages):
            raise ValueError(f"page {page_number} out of range (1-{len(pdf.pages)})")
        img = pdf.pages[page_number - 1].to_image(resolution=resolution)
        buf = io.BytesIO()
        img.original.save(buf, format="PNG")
        return buf.getvalue()


def _csv_safe(cell):
    """Neutralize spreadsheet formulas hiding in extracted cell text.

    A cell like "=2+2" or "@SUM(A1:A2)" from a PDF would run as a formula
    when the CSV is opened in a spreadsheet, so it gets a leading
    apostrophe (shown as text, not evaluated). Plain signed numbers
    ("-5", "+5") are data, not formulas, and pass through untouched.
    """
    text = cell.strip()
    if not text:
        return cell
    if text[0] in ("=", "@"):
        return "'" + cell
    if text[0] in ("+", "-"):
        try:
            float(text)
        except ValueError:
            return "'" + cell
    return cell


def table_to_csv(rows):
    """Render cleaned table rows as a CSV string (fields quoted only when needed)."""
    import csv

    buf = io.StringIO()
    writer = csv.writer(buf, quoting=csv.QUOTE_MINIMAL)
    writer.writerows([[_csv_safe(cell) for cell in row] for row in rows])
    return buf.getvalue()
