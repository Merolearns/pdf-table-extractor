"""PDF Table Extractor: upload a PDF, preview extracted tables side-by-side
with the original, and download clean CSVs.

Fully local (pdfplumber). Uploaded files live in memory only and are never
written to disk or sent anywhere.
"""

import io
import os
import uuid
import zipfile
from collections import OrderedDict

from flask import Flask, abort, jsonify, render_template, request, send_file

from extractor import extract_tables, render_page, table_to_csv

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 10 * 1024 * 1024  # 10 MB uploads

# Resolve relative to this file so the app works from any working directory.
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SAMPLE_PATH = os.path.join(BASE_DIR, "samples", "sample_report.pdf")

# file_id -> {"name": str, "data": bytes, "tables": [extracted table dicts]}.
# The tables are stored with the file so CSV downloads serve exactly the
# tables the results page showed: re-extracting at download time with
# method="auto" used to serve a different table set than a lattice/stream
# extraction had displayed. Bounded so the process can't grow
# without limit while the dev server runs.
FILE_STORE = OrderedDict()
MAX_STORED_FILES = 10

PREVIEW_ROWS = 12
PREVIEW_COLS = 8

# extract_tables only scans the first 20 pages of a PDF by default; the
# results page and the API say so explicitly instead of implying every
# page was scanned.
MAX_SCAN_PAGES = 20


def store_file(name, data, tables=None):
    # A crafted multipart filename ("../../evil.pdf") would otherwise flow
    # into download names and ZIP entry paths verbatim.
    name = os.path.basename(name.replace("\\", "/")) or "upload.pdf"
    file_id = uuid.uuid4().hex
    FILE_STORE[file_id] = {"name": name, "data": data, "tables": tables or []}
    while len(FILE_STORE) > MAX_STORED_FILES:
        FILE_STORE.popitem(last=False)
    return file_id


def load_sample():
    with open(SAMPLE_PATH, "rb") as f:
        return f.read()


def get_file(file_id):
    entry = FILE_STORE.get(file_id)
    if entry is None:
        abort(404)
    return entry


def preview_table(table):
    rows = table["rows"][:PREVIEW_ROWS]
    truncated_rows = table["nrows"] > PREVIEW_ROWS
    cols = [row[:PREVIEW_COLS] for row in rows]
    truncated_cols = table["ncols"] > PREVIEW_COLS
    return {
        "page": table["page"],
        "index": table["index"],
        "method": table["method"],
        "nrows": table["nrows"],
        "ncols": table["ncols"],
        "header": cols[0],
        "body": cols[1:],
        "truncated_rows": truncated_rows,
        "truncated_cols": truncated_cols,
    }


@app.errorhandler(413)
def file_too_large(error):
    # MAX_CONTENT_LENGTH fires before the route runs, so an oversized
    # upload would otherwise land on Werkzeug's bare error page with no
    # way back to the extractor.
    if request.path.startswith("/api/"):
        # The API speaks JSON everywhere else, so its errors do too —
        # an HTML error page would leave a client with nothing to parse.
        return jsonify({"error": "That file is over the 10 MB limit — try a smaller PDF."}), 413
    return render_template(
        "index.html",
        error="That file is over the 10 MB limit — try a smaller PDF.",
    ), 413


@app.route("/", methods=["GET"])
def index():
    return render_template("index.html")


@app.route("/extract", methods=["POST"])
def extract():
    method = request.form.get("method", "auto")
    if method not in ("auto", "lattice", "stream"):
        method = "auto"

    if request.form.get("use_sample"):
        filename = "sample_report.pdf"
        pdf_bytes = load_sample()
    else:
        upload = request.files.get("pdf")
        if upload is None or not upload.filename:
            return render_template("index.html", error="Choose a PDF file first."), 400
        filename = upload.filename
        if not filename.lower().endswith(".pdf"):
            return render_template("index.html", error="That file is not a PDF."), 400
        pdf_bytes = upload.read()
    if not pdf_bytes:
        return render_template("index.html", error="The uploaded file is empty."), 400

    try:
        tables, page_count = extract_tables(pdf_bytes, method=method)
    except Exception as exc:
        return render_template("index.html", error=f"Could not read that PDF: {exc}"), 400

    file_id = store_file(filename, pdf_bytes, tables)
    return render_template(
        "results.html",
        filename=filename,
        file_id=file_id,
        method=method,
        page_count=page_count,
        pages_scanned=min(page_count, MAX_SCAN_PAGES),
        truncated=page_count > MAX_SCAN_PAGES,
        table_count=len(tables),
        tables=[preview_table(t) for t in tables],
        full_tables=tables,
    )


@app.route("/pdf/<file_id>")
def serve_pdf(file_id):
    entry = get_file(file_id)
    return send_file(
        io.BytesIO(entry["data"]),
        mimetype="application/pdf",
        as_attachment=False,
        download_name=entry["name"],
    )


@app.route("/page-img/<file_id>/<int:page>")
def serve_page_image(file_id, page):
    """Server-rendered page preview: works in any browser, no PDF plugin needed."""
    entry = get_file(file_id)
    try:
        png = render_page(entry["data"], page)
    except (ValueError, Exception):
        abort(404)
    return send_file(
        io.BytesIO(png),
        mimetype="image/png",
        as_attachment=False,
        download_name=f"page{page}.png",
    )


def _stored_tables(entry):
    """Tables shown on the results page for this upload.

    Falls back to a fresh auto extraction for entries stored without
    tables (none are created that way today, but a download must not
    404 just because the stored copy is missing).
    """
    tables = entry.get("tables")
    if tables is None:
        tables, _ = extract_tables(entry["data"], method="auto")
    return tables


@app.route("/csv/<file_id>/<int:table_index>")
def download_csv(file_id, table_index):
    entry = get_file(file_id)
    if table_index < 0:
        # Flask's <int:> converter accepts negatives, and tables[-1] would
        # silently serve the last table instead of a 404.
        abort(404)
    try:
        tables = _stored_tables(entry)
        rows = tables[table_index]["rows"]
    except (IndexError, Exception):
        abort(404)
    name = f"{entry['name'].rsplit('.', 1)[0]}_table{table_index + 1}.csv"
    # send_file quotes the name and adds the RFC 5987 filename* form, so
    # an upload like "my résumé.pdf" downloads with its name intact; the
    # hand-rolled header this replaced sent it unquoted and raw.
    return send_file(
        io.BytesIO(table_to_csv(rows).encode("utf-8")),
        mimetype="text/csv",
        as_attachment=True,
        download_name=name,
    )


@app.route("/csv-all/<file_id>")
def download_all(file_id):
    entry = get_file(file_id)
    try:
        tables = _stored_tables(entry)
    except Exception:
        abort(404)
    buf = io.BytesIO()
    base = entry["name"].rsplit(".", 1)[0]
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for i, table in enumerate(tables):
            zf.writestr(
                f"{base}_table{i + 1}_p{table['page']}.csv",
                table_to_csv(table["rows"]),
            )
    buf.seek(0)
    return send_file(
        buf,
        mimetype="application/zip",
        as_attachment=True,
        download_name=f"{base}_tables.zip",
    )


@app.route("/api/extract", methods=["POST"])
def api_extract():
    upload = request.files.get("pdf")
    if upload is None or not upload.filename:
        return jsonify({"error": "multipart field 'pdf' is required"}), 400
    if not upload.filename.lower().endswith(".pdf"):
        return jsonify({"error": "file must be a PDF"}), 400
    # Same method picker as the web form: auto/lattice/stream. Anything
    # else falls back to auto instead of erroring, like the form does.
    method = request.form.get("method", "auto")
    if method not in ("auto", "lattice", "stream"):
        method = "auto"
    try:
        tables, page_count = extract_tables(upload.read(), method=method)
    except Exception as exc:
        return jsonify({"error": f"could not read PDF: {exc}"}), 400
    return jsonify({
        "filename": upload.filename,
        "method": method,
        "pages": page_count,
        "pages_scanned": min(page_count, MAX_SCAN_PAGES),
        "table_count": len(tables),
        "tables": [
            {"page": t["page"], "method": t["method"],
             "nrows": t["nrows"], "ncols": t["ncols"], "rows": t["rows"]}
            for t in tables
        ],
    })


if __name__ == "__main__":
    app.run(debug=True)
