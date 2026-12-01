"""Safe display of shared-template content in report files."""

from html import escape
from html.parser import HTMLParser

import nh3


_BLOCK_TAGS = {
    "p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "pre", "blockquote",
    "li", "ul", "ol", "table", "thead", "tbody", "tfoot", "tr",
}
_DOCUMENT_HTML = nh3.Cleaner(
    tags=_BLOCK_TAGS | {"b", "strong", "i", "em", "u", "s", "sub", "sup", "code",
                        "br", "hr", "th", "td", "span"},
    attributes={"*": set()},
    link_rel=None,
)


def markup_text(value: object) -> str:
    """Escape a literal value for HTML and ReportLab paragraph text."""
    return escape(str(value))


def shared_document_html(rendered: str) -> str:
    """Keep document formatting and strip active content and resource references."""
    return _DOCUMENT_HTML.clean(rendered)


class _DocumentText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in {"br", "hr"}:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in _BLOCK_TAGS:
            self.parts.append("\n")
        elif tag in {"th", "td"}:
            self.parts.append("\t")

    def handle_data(self, data):
        self.parts.append(data)


def shared_document_text(rendered: str) -> str:
    """Extract display text from the same safe document fragment for plain-text consumers."""
    parser = _DocumentText()
    parser.feed(shared_document_html(rendered))
    parser.close()
    return "".join(parser.parts).rstrip("\n\t")
