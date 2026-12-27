"""Which parts of a nested ``multipart/related`` the parser must also store (#484)."""

from __future__ import annotations

import email
import email.policy
from email.message import EmailMessage, MIMEPart

from localmail.related_parts import nested_related_parts

_HTML = '<p>Hi</p><img src="cid:logo@x">'


def _parse(msg: EmailMessage) -> EmailMessage:
    """Round-trip through bytes, so the tree is what a synced mail gives."""
    parsed = email.message_from_bytes(
        msg.as_bytes(), _class=EmailMessage, policy=email.policy.default)
    assert isinstance(parsed, EmailMessage)
    return parsed


def _html_part(msg: EmailMessage) -> MIMEPart | None:
    return msg.get_body(preferencelist=("html",))


def _names(msg: EmailMessage) -> list[str | None]:
    return [p.get_filename() for p in nested_related_parts(msg, _html_part(msg))]


def _leaf(content: bytes | str, *, subtype: str, filename: str | None = None) -> EmailMessage:
    part = EmailMessage()
    if isinstance(content, str):
        part.set_content(content, subtype=subtype)
    else:
        maintype = "image" if subtype == "png" else "application"
        part.set_content(content, maintype=maintype, subtype=subtype, filename=filename)
    return part


def _container(subtype: str, *parts: EmailMessage) -> EmailMessage:
    """A ``multipart/<subtype>`` of ``parts``, for the shapes the stdlib's
    ``add_*`` helpers refuse to build."""
    out = EmailMessage()
    out["Content-Type"] = f"multipart/{subtype}"
    out.set_payload(list(parts))
    return out


def _alternative_with_related() -> EmailMessage:
    """``alternative[text, related[html, logo.png]]``."""
    msg = EmailMessage()
    msg["Subject"] = "nested"
    msg.set_content("plain")
    msg.add_alternative(_HTML, subtype="html")
    html = msg.get_payload()[1]
    html.add_related(b"logo", maintype="image", subtype="png",
                     filename="logo.png", cid="<logo@x>")
    return msg


def test_an_image_beside_the_html_in_a_nested_related_is_found() -> None:
    msg = _parse(_alternative_with_related())
    assert msg.get_content_type() == "multipart/alternative"
    assert list(msg.iter_attachments()) == []  # what the parser saw before #484
    assert _names(msg) == ["logo.png"]


def test_it_is_found_under_a_mixed_root_beside_a_real_attachment() -> None:
    """``mixed[alternative[text, related[html, logo]], pdf]``: the stdlib
    yields the PDF, this yields the logo, and neither yields the other's."""
    msg = _alternative_with_related()
    msg.add_attachment(b"%PDF-1.4", maintype="application", subtype="pdf",
                       filename="invoice.pdf")
    msg = _parse(msg)
    assert msg.get_content_type() == "multipart/mixed"
    assert [p.get_filename() for p in msg.iter_attachments()] == ["invoice.pdf"]
    assert _names(msg) == ["logo.png"]


def test_a_related_holding_the_alternative_is_followed_too() -> None:
    """``mixed[related[alternative[text, html], logo], pdf]`` (Outlook)."""
    msg = _parse(_container(
        "mixed",
        _container(
            "related",
            _container("alternative", _leaf("plain", subtype="plain"),
                       _leaf(_HTML, subtype="html")),
            _leaf(b"logo", subtype="png", filename="logo.png")),
        _leaf(b"%PDF-1.4", subtype="pdf", filename="invoice.pdf")))
    assert [p.get_content_type() for p in msg.iter_parts()] == [
        "multipart/related", "application/pdf"]
    assert _names(msg) == ["logo.png"]


def test_a_top_level_related_yields_nothing() -> None:
    """Its parts are the stdlib's ``iter_attachments()`` already; returning
    them here would store each twice."""
    msg = EmailMessage()
    msg.set_content(_HTML, subtype="html")
    msg.add_related(b"logo", maintype="image", subtype="png",
                    filename="logo.png", cid="<logo@x>")
    msg = _parse(msg)
    assert [p.get_filename() for p in msg.iter_attachments()] == ["logo.png"]
    assert _names(msg) == []


def test_every_related_on_the_way_down_is_read_innermost_first() -> None:
    """``mixed[related[related[html, inner], outer], pdf]``."""
    msg = _parse(_container(
        "mixed",
        _container(
            "related",
            _container("related", _leaf(_HTML, subtype="html"),
                       _leaf(b"inner", subtype="png", filename="inner.png")),
            _leaf(b"outer", subtype="png", filename="outer.png")),
        _leaf(b"%PDF-1.4", subtype="pdf", filename="invoice.pdf")))
    assert _names(msg) == ["inner.png", "outer.png"]


def test_a_message_without_an_html_body_yields_nothing() -> None:
    msg = EmailMessage()
    msg.set_content("plain")
    msg.add_attachment(b"%PDF-1.4", maintype="application", subtype="pdf",
                       filename="invoice.pdf")
    msg = _parse(msg)
    assert nested_related_parts(msg, _html_part(msg)) == []
    assert nested_related_parts(msg, None) == []


def test_a_body_that_is_not_in_the_message_yields_nothing() -> None:
    msg = _parse(_alternative_with_related())
    stranger = _html_part(_parse(_alternative_with_related()))
    assert nested_related_parts(msg, stranger) == []


def test_only_leaves_are_returned() -> None:
    """A multipart beside the HTML has no bytes of its own to store."""
    msg = _alternative_with_related()
    related = msg.get_payload()[1]
    inner = EmailMessage()
    inner.set_content("a")
    inner.add_attachment(b"b", maintype="application", subtype="pdf", filename="b.pdf")
    related.attach(inner)
    msg = _parse(msg)
    kinds = [p.get_content_type() for p in msg.get_payload()[1].iter_parts()]
    assert kinds == ["text/html", "image/png", "multipart/mixed"]
    assert _names(msg) == ["logo.png"]


def test_the_start_parameter_names_the_root() -> None:
    """RFC 2387: with ``start`` the root need not come first, and the part
    that does come first is then one of the others."""
    raw = (
        b"MIME-Version: 1.0\r\n"
        b'Content-Type: multipart/alternative; boundary="A"\r\n\r\n'
        b"--A\r\nContent-Type: text/plain\r\n\r\nplain\r\n"
        b'--A\r\nContent-Type: multipart/related; boundary="R"; start="<root@x>"\r\n\r\n'
        b'--R\r\nContent-Type: image/png\r\nContent-ID: <logo@x>\r\n'
        b'Content-Disposition: inline; filename="first.png"\r\n\r\nlogo\r\n'
        b"--R\r\nContent-Type: text/html\r\nContent-ID: <root@x>\r\n\r\n"
        b'<img src="cid:logo@x">\r\n'
        b"--R--\r\n--A--\r\n"
    )
    msg = email.message_from_bytes(raw, _class=EmailMessage, policy=email.policy.default)
    assert isinstance(msg, EmailMessage)
    body = _html_part(msg)
    assert body is not None and body.get_content_type() == "text/html"
    assert _names(msg) == ["first.png"]


def test_a_forwarded_message_is_not_searched() -> None:
    """The body is the outer message's; an attached mail's own related parts
    belong to that mail."""
    inner = _alternative_with_related()
    msg = EmailMessage()
    msg.set_content("see attached")
    msg.add_alternative("<p>see attached</p>", subtype="html")
    msg.add_attachment(inner)
    msg = _parse(msg)
    assert "message/rfc822" in [p.get_content_type() for p in msg.iter_parts()]
    assert _names(msg) == []
    # Nor when handed the attached mail's own body: its parts are not this
    # message's, whatever the caller asks.
    attached = next(p for p in msg.walk() if p.get_content_type() == "text/html"
                    and "cid:logo@x" in p.get_content())
    assert nested_related_parts(msg, attached) == []


def test_a_nested_container_that_is_not_a_related_is_left_alone() -> None:
    """``mixed[mixed[alternative[text, related[html, logo]], inner.pdf], pdf]``:
    only a ``related`` says "these belong to the body". The inner PDF is not
    this rule's to find."""
    inner = _alternative_with_related()
    inner.add_attachment(b"%PDF-1.4", maintype="application", subtype="pdf",
                         filename="inner.pdf")
    msg = _parse(_container(
        "mixed", inner, _leaf(b"%PDF-1.4", subtype="pdf", filename="invoice.pdf")))
    assert [p.get_content_type() for p in msg.iter_parts()] == [
        "multipart/mixed", "application/pdf"]
    assert _names(msg) == ["logo.png"]


def test_a_deep_tree_is_walked_without_recursion() -> None:
    """The walk visits branches the stdlib's body search never enters, so it
    must not be bounded by the interpreter's recursion limit."""
    depth = 5_000
    leaf = EmailMessage()
    leaf.set_content(_HTML, subtype="html")
    leaf.add_related(b"logo", maintype="image", subtype="png", filename="logo.png")
    body = leaf.get_payload()[0]
    node: EmailMessage = leaf
    for _ in range(depth):
        outer = EmailMessage()
        outer["Content-Type"] = "multipart/mixed"
        outer.set_payload([node])
        node = outer
    assert [p.get_filename() for p in nested_related_parts(node, body)] == ["logo.png"]
