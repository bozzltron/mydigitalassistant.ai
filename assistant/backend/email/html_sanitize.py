"""Allowlist HTML sanitizer for outbound email.

The tool may send an HTML version when the user asks for formatting. It is
plain text that happens to contain markup, so it is parsed and rebuilt from an
allowlist: no scripts, no styles, no event handlers, no remote images. A mail
client must not phone home because of something a model wrote.
"""

from __future__ import annotations

from html import escape
from html.parser import HTMLParser

_ALLOWED_TAGS = frozenset(
    {
        "p", "br", "hr",
        "h1", "h2", "h3",
        "strong", "b", "em", "i", "u",
        "ul", "ol", "li",
        "table", "thead", "tbody", "tr", "th", "td",
        "a", "code", "pre", "blockquote",
    }
)
_VOID_TAGS = frozenset({"br", "hr"})
_SKIP_CONTENT = frozenset({"script", "style"})
_ALLOWED_HREF_PREFIXES = ("http://", "https://", "mailto:")


class _Sanitizer(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skipping = 0

    def handle_starttag(self, tag: str, attrs) -> None:
        tag = tag.lower()
        if tag in _SKIP_CONTENT:
            self._skipping += 1
            return
        if tag not in _ALLOWED_TAGS:
            return  # includes img: no remote content, no tracking pixel
        if tag == "a":
            href = next(
                (value for key, value in attrs if key.lower() == "href"), None
            )
            if href and href.strip().lower().startswith(_ALLOWED_HREF_PREFIXES):
                self.parts.append(f'<a href="{escape(href.strip(), quote=True)}">')
            else:
                self.parts.append("<a>")
            return
        self.parts.append(f"<{tag}>")

    def handle_startendtag(self, tag: str, attrs) -> None:
        if tag.lower() in _VOID_TAGS:
            self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in _SKIP_CONTENT:
            self._skipping = max(0, self._skipping - 1)
            return
        if tag in _ALLOWED_TAGS and tag not in _VOID_TAGS:
            self.parts.append(f"</{tag}>")

    def handle_data(self, data: str) -> None:
        if not self._skipping:
            self.parts.append(escape(data, quote=False))


def sanitize_html(raw: str) -> str:
    """Return only the allowed subset of `raw`, rebuilt from scratch."""
    parser = _Sanitizer()
    parser.feed(raw)
    parser.close()
    return "".join(parser.parts)
