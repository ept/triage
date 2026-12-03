"""What an attachment says: its text, for the assistant and for the user.

An attachment is a file from a stranger. Reading one means running a parser over hostile
input, and parsers for document formats are large and have a history of hanging, exhausting
memory, or worse. So:

* All of it happens here, in the email sandbox, which has no network and nothing to write to.
* A file is read in a process of its own (this module, run as a program), which first of all
  limits its own processor time, memory, output and number of open files. A file that makes
  a parser hang or grow costs that process and nothing else; the app says that the attachment
  could not be read.
* Only text comes back, cut to a fixed length. It is untrusted like the text of the message
  itself, and is treated the same way by whoever uses it.
* Nothing is executed, rendered or fetched: no macros, no scripts in a PDF, no remote
  resources, no fonts. Pictures are not read at all (there is no text recognition).

The formats: plain text of all kinds, HTML, PDF (with `pypdf`, which is written in Python),
the Office formats of Microsoft (docx, xlsx, pptx) and of OpenDocument (odt, ods, odp), which
are ZIP archives of XML and are read with the standard library, and attached messages.

Text that a document hides from a human reader is still text to these readers, with one
exception (text marked as hidden in a docx is skipped). The same holds for the body of a
message; see the README.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import zipfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

from triage.mime import clean_text, html_to_text, parse_message

DEFAULT_CACHE_DIR = "/data/cache"
TEXTS_FILE = "attachments.sqlite3"

#: Larger files are not read.
MAX_INPUT_BYTES = 30 * 1024 * 1024
#: The text of one attachment is cut to this.
MAX_TEXT_CHARS = 400_000
MAX_PDF_PAGES = 300
MAX_SLIDES = 300
MAX_SHEETS = 30
MAX_ROWS = 5_000
MAX_COLUMNS = 100
#: One file inside an Office document, unpacked. An archive can claim any size it likes.
MAX_MEMBER_BYTES = 40 * 1024 * 1024
#: What the reading process may use before the system ends it.
TIME_LIMIT_SECONDS = 30
MEMORY_LIMIT_BYTES = 1024 * 1024 * 1024
OUTPUT_LIMIT_BYTES = 8 * 1024 * 1024
#: How many texts are kept; the oldest go first.
MAX_KEPT = 2_000
#: Changed when the readers change, so that what older ones made is read again.
VERSION = 1

_BY_TYPE = {
    "application/pdf": "pdf",
    "application/x-pdf": "pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": "pptx",
    "application/vnd.oasis.opendocument.text": "odf",
    "application/vnd.oasis.opendocument.spreadsheet": "odf",
    "application/vnd.oasis.opendocument.presentation": "odf",
    "message/rfc822": "message",
    "text/html": "html",
    "application/xhtml+xml": "html",
    "application/json": "text",
    "application/xml": "text",
    "application/csv": "text",
    "application/x-yaml": "text",
}
_BY_ENDING = {
    "pdf": "pdf",
    "docx": "docx",
    "xlsx": "xlsx",
    "pptx": "pptx",
    "odt": "odf",
    "ods": "odf",
    "odp": "odf",
    "eml": "message",
    "html": "html",
    "htm": "html",
    **dict.fromkeys(
        ("txt", "text", "md", "csv", "tsv", "json", "xml", "ics", "vcf", "log", "yaml", "yml",
         "tex", "bib", "diff", "patch", "ini", "toml", "srt"),
        "text",
    ),
}  # fmt: skip
#: Text of a kind that is markup for a program rather than something to read.
_NOT_FOR_READING = {"text/rtf", "text/enriched", "text/x-vcard"}


def kind_of(content_type: str, filename: str | None) -> str | None:
    """Which reader an attachment is given to, or None if there is none for it.

    The sender chooses both the type and the name, so this decides nothing about safety: each
    reader has to cope with any bytes at all.
    """
    content_type = content_type.lower().strip()
    ending = filename.rsplit(".", 1)[-1].lower() if filename and "." in filename else ""
    if content_type in _BY_TYPE:
        return _BY_TYPE[content_type]
    if ending in _BY_ENDING:
        return _BY_ENDING[ending]
    if content_type.startswith("text/") and content_type not in _NOT_FOR_READING:
        return "text"
    return None


@dataclass(frozen=True, slots=True)
class Extracted:
    """The text of an attachment, or why there is none."""

    text: str
    #: Something the reader should know: that only a part was read, or why nothing was.
    note: str
    ok: bool


# --------------------------------------------------------------------------------------------
# The readers. They run in the process that `extract` starts, and nowhere else.


class _Unreadable(Exception):
    """The file is not what it claims to be, or is beyond what is read. The text is shown."""


def _decode(data: bytes) -> str:
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", "replace")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252", "replace")


def _text(data: bytes) -> tuple[str, str]:
    return _decode(data), ""


def _html(data: bytes) -> tuple[str, str]:
    return html_to_text(_decode(data)), ""


def _message(data: bytes) -> tuple[str, str]:
    parsed = parse_message(data)
    lines = [
        f"From: {', '.join(str(a) for a in parsed.from_)}",
        f"To: {', '.join(str(a) for a in parsed.to)}",
        f"Date: {parsed.date.isoformat() if parsed.date else ''}",
        f"Subject: {parsed.subject}",
    ]
    names = ", ".join(a.filename or "unnamed" for a in parsed.attachments[:20])
    if names:
        lines.append(f"Attachments (not read): {names}")
    return "\n".join(lines) + "\n\n" + parsed.text, ""


def _pdf(data: bytes) -> tuple[str, str]:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data), strict=False)
    if reader.is_encrypted:
        try:
            opened = bool(reader.decrypt(""))
        except Exception:
            opened = False
        if not opened:
            raise _Unreadable("it is protected by a password")
    total = len(reader.pages)
    parts: list[str] = []
    size = read = 0
    for number in range(min(total, MAX_PDF_PAGES)):
        try:
            text = (reader.pages[number].extract_text() or "").strip()
        except Exception:
            text = ""
        read += 1
        if text:
            parts.append(f"[page {number + 1}]\n{text}")
            size += len(text)
        if size >= MAX_TEXT_CHARS:
            break
    if not parts:
        raise _Unreadable("there is no text in it (it may be a scan, or pictures only)")
    return "\n\n".join(parts), "" if read == total else f"pages 1 to {read} of {total}"


@contextlib.contextmanager
def _archive(data: bytes) -> Iterator[zipfile.ZipFile]:
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise _Unreadable("it is not the kind of file that its name says") from None
    with archive:
        yield archive


def _member(archive: zipfile.ZipFile, name: str) -> bytes:
    try:
        info = archive.getinfo(name)
    except KeyError:
        raise _Unreadable("it is not the kind of file that its name says") from None
    if info.file_size > MAX_MEMBER_BYTES:
        raise _Unreadable("it is too large to read")
    with archive.open(info) as member:
        # The size in the archive's directory is the sender's word; this is the limit.
        content = member.read(MAX_MEMBER_BYTES + 1)
    if len(content) > MAX_MEMBER_BYTES:
        raise _Unreadable("it is too large to read")
    return content


def _numbered(archive: zipfile.ZipFile, pattern: str, limit: int) -> list[tuple[int, str]]:
    """The members whose names match ``pattern`` (with one number in it), in order."""
    found = []
    for name in archive.namelist()[:10_000]:
        match = re.fullmatch(pattern, name)
        if match:
            found.append((int(match.group(1)[:6]), name))
    return sorted(found)[:limit]


def _xml(data: bytes) -> ElementTree.Element:
    # Office documents declare no document type and no entities of their own. One that does
    # is trying something (entities that expand without end, or that name files); the limits
    # of this process and of the XML library are the second line of defence.
    if b"<!DOCTYPE" in data or b"<!ENTITY" in data:
        raise _Unreadable("it is not the kind of file that its name says")
    try:
        return ElementTree.fromstring(data)  # noqa: S314 - see above, and the module's docstring
    except ElementTree.ParseError:
        raise _Unreadable("it is damaged") from None


_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_ODF_TEXT = "{urn:oasis:names:tc:opendocument:xmlns:text:1.0}"
_ODF_TABLE = "{urn:oasis:names:tc:opendocument:xmlns:table:1.0}"


def _docx(data: bytes) -> tuple[str, str]:
    with _archive(data) as archive:
        root = _xml(_member(archive, "word/document.xml"))
    lines = []
    for paragraph in root.iter(f"{_W}p"):
        pieces: list[str] = []
        for run in paragraph.iter(f"{_W}r"):
            properties = run.find(f"{_W}rPr")
            if properties is not None and properties.find(f"{_W}vanish") is not None:
                # Marked as hidden: a reader of the document does not see it.
                continue
            for node in run:
                if node.tag == f"{_W}t":
                    pieces.append(node.text or "")
                elif node.tag == f"{_W}tab":
                    pieces.append("\t")
                elif node.tag in (f"{_W}br", f"{_W}cr"):
                    pieces.append("\n")
        lines.append("".join(pieces))
    return "\n".join(lines), ""


def _pptx(data: bytes) -> tuple[str, str]:
    parts = []
    with _archive(data) as archive:
        slides = _numbered(archive, r"ppt/slides/slide(\d+)\.xml", MAX_SLIDES)
        if not slides:
            raise _Unreadable("it is not the kind of file that its name says")
        for number, name in slides:
            root = _xml(_member(archive, name))
            lines = [
                "".join(node.text or "" for node in paragraph.iter(f"{_A}t"))
                for paragraph in root.iter(f"{_A}p")
            ]
            parts.append(f"[slide {number}]\n" + "\n".join(line for line in lines if line))
    return "\n\n".join(parts), ""


def _column(reference: str) -> int | None:
    """The column of a cell reference such as ``C12``, counted from zero."""
    letters = re.match(r"[A-Z]{1,3}", reference)
    if not letters:
        return None
    column = 0
    for letter in letters.group():
        column = column * 26 + ord(letter) - ord("A") + 1
    return column - 1


def _xlsx(data: bytes) -> tuple[str, str]:
    parts = []
    rows_read = 0
    with _archive(data) as archive:
        shared: list[str] = []
        if "xl/sharedStrings.xml" in archive.namelist():
            strings = _xml(_member(archive, "xl/sharedStrings.xml"))
            shared = [
                "".join(node.text or "" for node in item.iter(f"{_S}t"))
                for item in strings.iter(f"{_S}si")
            ]
        sheets = _numbered(archive, r"xl/worksheets/sheet(\d+)\.xml", MAX_SHEETS)
        if not sheets:
            raise _Unreadable("it is not the kind of file that its name says")
        for number, name in sheets:
            root = _xml(_member(archive, name))
            lines = []
            for row in root.iter(f"{_S}row"):
                if rows_read >= MAX_ROWS:
                    break
                cells: list[str] = []
                for cell in row.iter(f"{_S}c"):
                    column = _column(cell.get("r", ""))
                    if column is None:
                        column = len(cells)
                    if column >= MAX_COLUMNS:
                        continue
                    cells.extend([""] * (column - len(cells)))
                    value = cell.findtext(f"{_S}v") or ""
                    kind = cell.get("t")
                    if kind == "s":
                        value = (
                            shared[int(value)]
                            if value.isdigit() and int(value) < len(shared)
                            else ""
                        )
                    elif kind == "inlineStr":
                        value = "".join(node.text or "" for node in cell.iter(f"{_S}t"))
                    elif kind == "b":
                        value = "TRUE" if value == "1" else "FALSE"
                    cells.append(value.replace("\t", " ").replace("\n", " "))
                if any(cells):
                    lines.append("\t".join(cells))
                    rows_read += 1
            parts.append(f"[sheet {number}]\n" + "\n".join(lines))
    note = f"the first {MAX_ROWS} rows" if rows_read >= MAX_ROWS else ""
    return "\n\n".join(parts), note


def _odf(data: bytes) -> tuple[str, str]:
    with _archive(data) as archive:
        root = _xml(_member(archive, "content.xml"))
    lines: list[str] = []

    def walk(node: ElementTree.Element, depth: int) -> None:
        if depth > 200:
            return
        if node.tag == f"{_ODF_TABLE}table-row":
            cells: list[str] = []
            for cell in node:
                if cell.tag == f"{_ODF_TABLE}table-cell" and len(cells) < MAX_COLUMNS:
                    text = "".join(cell.itertext()).replace("\t", " ").replace("\n", " ")
                    repeated = cell.get(f"{_ODF_TABLE}number-columns-repeated", "1")
                    # Empty cells are written once with a count, which can be in the millions.
                    times = min(int(repeated), 30) if repeated.isdigit() and not text else 1
                    cells.extend([text] * times)
            if any(cells) and len(lines) < MAX_ROWS * 4:
                lines.append("\t".join(cells).rstrip("\t"))
            return
        if node.tag in (f"{_ODF_TEXT}p", f"{_ODF_TEXT}h"):
            lines.append("".join(node.itertext()))
            return
        for child in node:
            walk(child, depth + 1)

    walk(root, 0)
    return "\n".join(lines), ""


_READERS: dict[str, Callable[[bytes], tuple[str, str]]] = {
    "text": _text,
    "html": _html,
    "message": _message,
    "pdf": _pdf,
    "docx": _docx,
    "xlsx": _xlsx,
    "pptx": _pptx,
    "odf": _odf,
}


def _tidy(text: str) -> str:
    text = clean_text(text).replace("\r\n", "\n").replace("\r", "\n")
    text = "\n".join(line.rstrip() for line in text.split("\n"))
    return re.sub(r"\n{4,}", "\n\n\n", text).strip("\n")


def _limit_this_process() -> None:
    """Limits on the process that reads a file, set before it has seen a byte of it."""
    import resource

    limits = [
        (resource.RLIMIT_CPU, TIME_LIMIT_SECONDS),
        (resource.RLIMIT_AS, MEMORY_LIMIT_BYTES),
        (resource.RLIMIT_FSIZE, OUTPUT_LIMIT_BYTES),
        (resource.RLIMIT_NOFILE, 32),
        (resource.RLIMIT_CORE, 0),
    ]
    for which, value in limits:
        # A system that does not have one of the limits still has the others.
        with contextlib.suppress(ValueError, OSError):
            resource.setrlimit(which, (value, value))


def _read_in_this_process(kind: str) -> int:
    """What the reading process does: a file on its input, JSON with the text on its output."""
    _limit_this_process()
    data = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
    answer: dict[str, Any]
    try:
        if len(data) > MAX_INPUT_BYTES:
            raise _Unreadable("it is too large to read")
        text, note = _READERS[kind](data)
        text = _tidy(text)
        if not text.strip():
            raise _Unreadable("there is no text in it")
        if len(text) > MAX_TEXT_CHARS:
            text = text[:MAX_TEXT_CHARS]
            note = "; ".join(filter(None, [note, "the text is cut off here"]))
        answer = {"ok": True, "text": text, "note": note}
    except _Unreadable as reason:
        answer = {"ok": False, "text": "", "note": str(reason)}
    except RecursionError:
        answer = {"ok": False, "text": "", "note": "it is nested too deeply to read"}
    except MemoryError:
        answer = {"ok": False, "text": "", "note": "it needs too much memory to read"}
    except Exception:
        # What went wrong is in the words of a parser that was fed by a stranger: not passed on.
        answer = {"ok": False, "text": "", "note": "it is damaged, or not what its name says"}
    sys.stdout.write(json.dumps(answer))
    return 0


# --------------------------------------------------------------------------------------------
# Reading a file, from the app's side


def extract(kind: str, data: bytes) -> Extracted:
    """The text of a file of the given kind (see `kind_of`), read in a process of its own."""
    if kind not in _READERS:
        return Extracted("", "files of this kind cannot be read", False)
    if len(data) > MAX_INPUT_BYTES:
        return Extracted("", "it is too large to read", False)
    failed = Extracted("", "it could not be read", False)
    # -I: nothing from the environment or the current directory gets into the process.
    command = [sys.executable, "-I", "-m", "triage.attachments", kind]
    try:
        with tempfile.TemporaryFile() as output:
            # The output goes to a file, whose size the process has limited for itself;
            # what it writes to its error output is a parser's words, and is dropped.
            done = subprocess.run(  # noqa: S603 - a fixed command; the file goes to its input
                command,
                input=data,
                stdout=output,
                stderr=subprocess.DEVNULL,
                timeout=TIME_LIMIT_SECONDS + 10,
                check=False,
                cwd=tempfile.gettempdir(),
                env={"PATH": os.environ.get("PATH", ""), "PYTHONDONTWRITEBYTECODE": "1"},
            )
            output.seek(0)
            written = output.read(OUTPUT_LIMIT_BYTES + 1)
    except subprocess.TimeoutExpired:
        return Extracted("", "it took too long to read", False)
    except OSError:
        return failed
    if done.returncode != 0:
        # Ended by one of its limits, most likely.
        return Extracted("", "it took too long or too much memory to read", False)
    try:
        answer = json.loads(written)
        text, note, ok = answer["text"], answer["note"], answer["ok"]
    except (ValueError, KeyError, TypeError):
        return failed
    if not (isinstance(text, str) and isinstance(note, str) and isinstance(ok, bool)):
        return failed
    return Extracted(text[:MAX_TEXT_CHARS], note[:200], ok)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS texts (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    digest  BLOB NOT NULL,
    kind    TEXT NOT NULL,
    version INTEGER NOT NULL,
    ok      INTEGER NOT NULL,
    note    TEXT NOT NULL,
    text    TEXT NOT NULL,
    UNIQUE (digest, kind)
);
"""


class AttachmentTexts:
    """Reads attachments, and keeps what it has read.

    The texts are kept by the hash of the file, so a file that is attached to several
    messages, or looked at several times, is read once.
    """

    def __init__(
        self,
        cache_dir: str | os.PathLike[str] | None = None,
        *,
        reader: Callable[[str, bytes], Extracted] = extract,
    ):
        if cache_dir is None:
            cache_dir = os.environ.get("TRIAGE_CACHE_DIR", DEFAULT_CACHE_DIR)
        directory = Path(cache_dir)
        directory.mkdir(parents=True, exist_ok=True)
        self._reader = reader
        self._lock = threading.RLock()
        self._db = sqlite3.connect(
            directory / TEXTS_FILE, timeout=60.0, isolation_level=None, check_same_thread=False
        )
        self._db.execute("PRAGMA journal_mode = WAL")
        self._db.executescript(_SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def read(self, content_type: str, filename: str | None, data: bytes) -> Extracted:
        """The text of an attachment, or why there is none."""
        kind = kind_of(content_type, filename)
        if kind is None:
            return Extracted("", "files of this kind cannot be read", False)
        digest = hashlib.sha256(data).digest()
        with self._lock:
            row = self._db.execute(
                "SELECT text, note, ok FROM texts WHERE digest = ? AND kind = ? AND version = ?",
                (digest, kind, VERSION),
            ).fetchone()
        if row is not None:
            return Extracted(row[0], row[1], bool(row[2]))
        # Not under the lock: reading can take half a minute, and others need not wait.
        extracted = self._reader(kind, data)
        with self._lock:
            self._db.execute(
                "INSERT OR REPLACE INTO texts (digest, kind, version, ok, note, text) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (digest, kind, VERSION, int(extracted.ok), extracted.note, extracted.text),
            )
            self._db.execute(
                "DELETE FROM texts WHERE id <= (SELECT MAX(id) FROM texts) - ?", (MAX_KEPT,)
            )
        return extracted


if __name__ == "__main__":
    sys.exit(_read_in_this_process(sys.argv[1]))
