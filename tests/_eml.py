# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""Helpers that build RFC822 byte streams for tests, so fixtures are self-contained."""

from __future__ import annotations

from email.message import EmailMessage


def plain() -> bytes:
    msg = EmailMessage()
    msg["From"] = "Alice <alice@example.com>"
    msg["To"] = "bob@example.com"
    msg["Subject"] = "Hello"
    msg["Date"] = "Wed, 01 Jan 2025 12:00:00 +0000"
    msg["Message-Id"] = "<plain-123@example.com>"
    msg.set_content("Hello Bob\n")
    return msg.as_bytes()


def multipart_alt() -> bytes:
    msg = EmailMessage()
    msg["From"] = "Alice <alice@example.com>"
    msg["To"] = "Bob <bob@example.com>, Carol <carol@example.com>"
    msg["Cc"] = "watch@example.com"
    msg["Subject"] = "Pretty hello"
    msg["Date"] = "Wed, 01 Jan 2025 12:00:00 +0000"
    msg["Message-Id"] = "<alt-456@example.com>"
    msg["In-Reply-To"] = "<earlier@example.com>"
    msg["References"] = "<root@example.com> <earlier@example.com>"
    msg.set_content("Hello (text)")
    msg.add_alternative("<p>Hello (html)</p>", subtype="html")
    return msg.as_bytes()


def with_attachment() -> bytes:
    # 1x1 transparent PNG.
    png_bytes = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\rIDATx\x9cc\x00\x01"
        b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    msg = EmailMessage()
    msg["From"] = "alice@example.com"
    msg["To"] = "bob@example.com"
    msg["Subject"] = "Photo"
    msg["Date"] = "Wed, 15 Jan 2025 09:30:00 +0000"
    msg["Message-Id"] = "<att-789@example.com>"
    msg.set_content("See attached.")
    msg.add_attachment(png_bytes, maintype="image", subtype="png", filename="pixel.png")
    return msg.as_bytes()


def utf8_subject() -> bytes:
    msg = EmailMessage()
    msg["From"] = "alice@example.com"
    msg["To"] = "bob@example.com"
    msg["Subject"] = "Tést héllo"
    msg["Date"] = "Wed, 01 Jan 2025 12:00:00 +0000"
    msg["Message-Id"] = "<u8@example.com>"
    msg.set_content("Hello")
    return msg.as_bytes()


def no_message_id() -> bytes:
    msg = EmailMessage()
    msg["From"] = "alice@example.com"
    msg["To"] = "bob@example.com"
    msg["Subject"] = "no msgid"
    msg["Date"] = "Wed, 01 Jan 2025 12:00:00 +0000"
    msg.set_content("Hello")
    return msg.as_bytes()


def degenerate_message_id(body: str, *, header_value: str = "<>") -> bytes:
    """A message whose Message-Id header is present but carries no identity (#222B).

    Built by hand: `EmailMessage.__setitem__` would not emit these forms.

    The default is an **empty angle-addr**, which is the form that actually
    reaches the parser intact -- `email.policy.default` already collapses a
    whitespace-only header body to `""` (so the pre-fix `if message_id` guard
    caught those), but `<>` survives as a truthy, non-unique string.
    """
    return (
        b"From: alice@example.com\r\n"
        b"To: bob@example.com\r\n"
        b"Subject: degenerate\r\n"
        b"Date: Wed, 01 Jan 2025 12:00:00 +0000\r\n"
        b"Message-Id: " + header_value.encode() + b"\r\n"
        b"\r\n" + body.encode() + b"\r\n"
    )


def two_attachments_same_name() -> bytes:
    msg = EmailMessage()
    msg["From"] = "alice@example.com"
    msg["To"] = "bob@example.com"
    msg["Subject"] = "Two files, same name"
    msg["Date"] = "Wed, 15 Jan 2025 09:30:00 +0000"
    msg["Message-Id"] = "<dup-001@example.com>"
    msg.set_content("Body")
    msg.add_attachment(b"file-one", maintype="text", subtype="plain", filename="note.txt")
    msg.add_attachment(b"file-two", maintype="text", subtype="plain", filename="note.txt")
    return msg.as_bytes()


def html_with_inline_image() -> bytes:
    """HTML message with an inline image referenced by Content-Id."""
    png_bytes = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\rIDATx\x9cc\x00\x01"
        b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    msg = EmailMessage()
    msg["From"] = "alice@example.com"
    msg["To"] = "bob@example.com"
    msg["Subject"] = "Inline image"
    msg["Date"] = "Wed, 15 Jan 2025 09:30:00 +0000"
    msg["Message-Id"] = "<inline-1@example.com>"
    msg.set_content("plain text fallback")
    msg.add_alternative(
        '<html><body><img src="cid:inline-pixel@example"></body></html>',
        subtype="html",
    )
    msg.add_attachment(
        png_bytes,
        maintype="image",
        subtype="png",
        filename="inline.png",
        cid="<inline-pixel@example>",
        disposition="inline",
    )
    return msg.as_bytes()


def html_with_mixed_parts() -> bytes:
    """An Outlook-style mail (#365): a logo sent as ``attachment`` that the
    body shows, a background image it names only in CSS, and a PDF whose
    Content-ID nothing refers to."""
    msg = EmailMessage()
    msg["From"] = "alice@example.com"
    msg["To"] = "bob@example.com"
    msg["Subject"] = "Report"
    msg["Date"] = "Wed, 15 Jan 2025 09:30:00 +0000"
    msg["Message-Id"] = "<mixed-parts@example.com>"
    msg.set_content("plain text fallback")
    msg.add_alternative(
        '<html><body style="background:url(cid:paper@x)">'
        '<img src="cid:logo@x"></body></html>',
        subtype="html",
    )
    for name, subtype, cid in (("logo.png", "png", "logo@x"),
                               ("paper.png", "png", "paper@x")):
        msg.add_attachment(name.encode(), maintype="image", subtype=subtype,
                           filename=name, cid=f"<{cid}>")
    msg.add_attachment(b"%PDF-1.4", maintype="application", subtype="pdf",
                       filename="report.pdf", cid="<pdf@x>")
    return msg.as_bytes()


def html_related_logo_only() -> bytes:
    """The usual shape of a mail with nothing but a logo: a top-level
    ``multipart/related`` holding the HTML and the image."""
    msg = EmailMessage()
    msg["From"] = "alice@example.com"
    msg["To"] = "bob@example.com"
    msg["Subject"] = "Hello"
    msg["Date"] = "Wed, 15 Jan 2025 09:30:00 +0000"
    msg["Message-Id"] = "<logo-only@example.com>"
    msg.set_content('<p>Hi</p><img src="cid:logo@x">', subtype="html")
    msg.add_related(b"logo", maintype="image", subtype="png",
                    filename="logo.png", cid="<logo@x>")
    return msg.as_bytes()


#: Not the bytes of `html_related_logo_only`'s logo, so a test can tell
#: whether this one is stored.
NESTED_LOGO_BYTES = b"nested-logo"


def html_nested_related(
    *, with_pdf: bool = False, with_text: bool = True,
    logo_name: str | None = "logo.png", second_logo: bool = False,
    also_top_level: bool = False,
) -> bytes:
    """A logo in a ``multipart/related`` *below* the top level (#484), the
    shape most mail clients send:

    - default: ``alternative[text, related[html, logo.png]]``
    - ``with_pdf``: ``mixed[alternative[text, related[html, logo.png]], pdf]``
    - ``with_text=False``: the ``alternative`` and its plain part are left
      out, so the HTML is the only body.
    - ``logo_name=None``: the logo has no file name, only its type and
      Content-ID, as most inline images do.
    - ``second_logo``: a second image, ``second.png``, follows the logo in
      the ``related`` and in the body.
    - ``also_top_level``: the logo is attached once more at the top level,
      with the same bytes, name and Content-ID.

    The stdlib's ``iter_attachments()`` yields the PDF and never the logo.
    """
    msg = EmailMessage()
    msg["From"] = "alice@example.com"
    msg["To"] = "bob@example.com"
    msg["Subject"] = "Nested"
    msg["Date"] = "Wed, 15 Jan 2025 09:30:00 +0000"
    msg["Message-Id"] = (
        f"<nested-{int(with_pdf)}{int(with_text)}{int(logo_name is None)}"
        f"{int(second_logo)}{int(also_top_level)}@example.com>")
    html = '<p>Hi</p><img src="cid:logo@x">'
    if second_logo:
        html += '<img src="cid:second@x">'
    if with_text:
        msg.set_content("plain text fallback")
        msg.add_alternative(html, subtype="html")
        related = msg.get_payload()[1]
    else:
        msg.make_mixed()
        related = EmailMessage()
        related.set_content(html, subtype="html")
        msg.attach(related)
    related.add_related(NESTED_LOGO_BYTES, maintype="image", subtype="png",
                        filename=logo_name, cid="<logo@x>")
    if second_logo:
        related.add_related(b"second-logo", maintype="image", subtype="png",
                            filename="second.png", cid="<second@x>")
    if also_top_level:
        msg.add_attachment(NESTED_LOGO_BYTES, maintype="image", subtype="png",
                           filename=logo_name, cid="<logo@x>")
    if with_pdf:
        msg.add_attachment(b"%PDF-1.4", maintype="application", subtype="pdf",
                           filename="invoice.pdf")
    return msg.as_bytes()
