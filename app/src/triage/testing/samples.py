"""Synthetic email messages for tests and demos.

All names and addresses are fictional and use the reserved ``example`` domains.
"""

from __future__ import annotations

import io
import zipfile
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from email.policy import SMTP
from email.utils import format_datetime, formataddr
from html import escape

from triage.testing.fake_gateway import FakeGateway

Person = tuple[str, str]

USER: Person = ("Robin Tester", "robin@example.org")
ALEX: Person = ("Alex Sample", "alex@example.com")
KIM: Person = ("Kim Placeholder", "kim@example.net")
NEWSLETTER: Person = ("Example Weekly", "news@newsletter.example")


def make_message(
    *,
    sender: Person = ALEX,
    to: Sequence[Person] = (USER,),
    cc: Sequence[Person] = (),
    subject: str = "Hello",
    text: str | None = "Hello,\n\nthis is a test message.\n",
    html: str | None = None,
    date: datetime | None = None,
    message_id: str | None = None,
    in_reply_to: str | None = None,
    references: Iterable[str] = (),
    attachments: Sequence[tuple[str, str, bytes]] = (),
    headers: Sequence[tuple[str, str]] = (),
) -> bytes:
    """Build a well-formed message. ``attachments`` are (filename, content type, data)."""
    message = EmailMessage()
    message["From"] = formataddr(sender)
    if to:
        message["To"] = ", ".join(formataddr(p) for p in to)
    if cc:
        message["Cc"] = ", ".join(formataddr(p) for p in cc)
    message["Subject"] = subject
    message["Date"] = format_datetime(date or datetime(2026, 11, 2, 9, 30, tzinfo=UTC))
    if message_id is not None:
        message["Message-ID"] = message_id
    if in_reply_to is not None:
        message["In-Reply-To"] = in_reply_to
    references = list(references)
    if references:
        message["References"] = " ".join(references)
    for name, value in headers:
        message[name] = value
    if text is not None:
        message.set_content(text)
        if html is not None:
            message.add_alternative(html, subtype="html")
    elif html is not None:
        message.set_content(html, subtype="html")
    for filename, content_type, data in attachments:
        maintype, _, subtype = content_type.partition("/")
        message.add_attachment(data, maintype=maintype, subtype=subtype, filename=filename)
    return message.as_bytes(policy=SMTP)


def make_pdf(pages: Sequence[str]) -> bytes:
    """A small, well-formed PDF with the given text, one string (of lines) for each page."""
    objects: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"",  # the list of pages, once their numbers are known
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    kids = []
    for page in pages:
        lines = [
            line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
            for line in page.split("\n")
        ]
        text = " T* ".join(f"({line}) Tj" for line in lines)
        stream = f"BT /F1 12 Tf 14 TL 72 720 Td {text} ET".encode("latin-1")
        kids.append(len(objects) + 1)
        objects.append(
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 3 0 R >> >> "
            + f"/Contents {len(objects) + 2} 0 R >>".encode()
        )
        objects.append(f"<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"\nendstream")
    refs = " ".join(f"{kid} 0 R" for kid in kids)
    objects[1] = f"<< /Type /Pages /Kids [{refs}] /Count {len(kids)} >>".encode()
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    start = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n".encode()
    out += f"startxref\n{start}\n%%EOF\n".encode()
    return bytes(out)


def make_zip(members: dict[str, str]) -> bytes:
    """A ZIP archive, which is what the documents of office programs are."""
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in members.items():
            archive.writestr(name, content)
    return data.getvalue()


def make_docx(paragraphs: Sequence[str]) -> bytes:
    """A word-processor document with these paragraphs (text only)."""
    namespace = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    body = "".join(
        f"<w:p><w:r><w:t>{escape(paragraph)}</w:t></w:r></w:p>" for paragraph in paragraphs
    )
    return make_zip(
        {
            "word/document.xml": f'<?xml version="1.0"?><w:document xmlns:w="{namespace}">'
            f"<w:body>{body}</w:body></w:document>"
        }
    )


def demo_gateway(now: datetime | None = None) -> FakeGateway:
    """A fake gateway with one account and a handful of synthetic messages."""
    now = now or datetime.now(UTC)
    fake = FakeGateway()
    fake.add_account("demo", USER[1], USER[0])
    fake.add_folder("demo", "Projects/Lighthouse")

    def deliver(folder: str, age: timedelta, flags: Iterable[str] = (), **kwargs: object) -> int:
        when = now - age
        raw = make_message(date=when, **kwargs)  # type: ignore[arg-type]
        return fake.add_message("demo", folder, raw, flags=flags, internal_date=when)

    deliver(
        "INBOX",
        timedelta(days=6),
        flags={"\\Seen"},
        sender=KIM,
        subject="Lighthouse project: draft schedule",
        message_id="<lighthouse-1@example.net>",
        text="Hi Robin,\n\nattached is the draft schedule. Could you check the dates?\n\nKim\n",
        attachments=[("schedule.txt", "text/plain", b"Week 1: planning\nWeek 2: building\n")],
    )
    deliver(
        "Sent",
        timedelta(days=5, hours=20),
        flags={"\\Seen"},
        sender=USER,
        to=[KIM],
        subject="Re: Lighthouse project: draft schedule",
        message_id="<lighthouse-2@example.org>",
        in_reply_to="<lighthouse-1@example.net>",
        references=["<lighthouse-1@example.net>"],
        text=(
            "Hi Kim,\n\nlooks good, but week 2 clashes with the workshop.\n\nRobin\n\n"
            "On Mon, 2 Nov 2026 at 09:30, Kim Placeholder <kim@example.net> wrote:\n"
            "> Hi Robin,\n>\n> attached is the draft schedule. Could you check the dates?\n"
        ),
    )
    deliver(
        "INBOX",
        timedelta(days=2),
        sender=KIM,
        subject="Re: Lighthouse project: draft schedule",
        message_id="<lighthouse-3@example.net>",
        in_reply_to="<lighthouse-2@example.org>",
        references=["<lighthouse-1@example.net>", "<lighthouse-2@example.org>"],
        text=(
            "Good point. Can you confirm by Friday whether week 3 works instead?\n\nKim\n\n"
            "On Tue, 3 Nov 2026 at 13:10, Robin Tester <robin@example.org> wrote:\n"
            "> looks good, but week 2 clashes with the workshop.\n"
        ),
    )
    deliver(
        "INBOX",
        timedelta(days=1),
        sender=NEWSLETTER,
        subject="This week in examples",
        message_id="<weekly-42@newsletter.example>",
        text="This week: ten new examples.\n\nRead more at https://newsletter.example/42\n",
        html=(
            "<html><body><h1>This week in examples</h1>"
            '<p>Ten new <a href="https://newsletter.example/42">examples</a>.</p>'
            '<img src="https://newsletter.example/pixel.gif" width="1" height="1">'
            "</body></html>"
        ),
        headers=[("List-Unsubscribe", "<https://newsletter.example/unsubscribe>")],
    )
    deliver(
        "INBOX",
        timedelta(hours=3),
        sender=ALEX,
        cc=[KIM],
        subject="Invoice 2026-117 due next week",
        message_id="<invoice-117@example.com>",
        text=(
            "Dear Robin,\n\nplease find our invoice 2026-117 attached. Payment is due by "
            "the end of next week.\n\nBest regards,\nAlex\n\n-- \nAlex Sample\nExample Ltd\n"
        ),
        attachments=[
            (
                "invoice-2026-117.pdf",
                "application/pdf",
                make_pdf(
                    [
                        "Example Ltd\nInvoice 2026-117\n\nConsulting, 4 days at 310.00: 1,240.00"
                        "\nTotal due: 1,240.00 EUR\nPlease pay within 14 days."
                    ]
                ),
            )
        ],
    )
    deliver(
        "Projects/Lighthouse",
        timedelta(days=40),
        flags={"\\Seen"},
        sender=KIM,
        subject="Lighthouse kick-off notes",
        message_id="<lighthouse-0@example.net>",
        text="Notes from the kick-off meeting.\n",
    )
    return fake
