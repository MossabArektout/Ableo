"""Read the element axe reported (its outerHTML) into tag, attributes and text."""

from __future__ import annotations

from dataclasses import dataclass, field
from html.parser import HTMLParser


@dataclass
class HtmlElement:
    tag: str
    attrs: dict[str, str]
    texts: list[str] = field(default_factory=list)  # each text node, whitespace-collapsed

    @property
    def classes(self) -> list[str]:
        return self.attrs.get("class", "").split()


class _FirstElementParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)  # turns &copy; into ©
        self.root: tuple[str, dict[str, str]] | None = None
        self.texts: list[str] = []

    def handle_starttag(self, tag, attrs):
        if self.root is None:
            self.root = (tag, {k: (v if v is not None else "") for k, v in attrs})

    handle_startendtag = handle_starttag

    def handle_data(self, data):
        if self.root is not None:
            text = " ".join(data.split())
            if text:
                self.texts.append(text)


def parse_element(html: str) -> HtmlElement | None:
    """'<img src="/a.svg" class="x">' -> HtmlElement('img', {...}, [])."""
    parser = _FirstElementParser()
    try:
        parser.feed(html)
        parser.close()
    except Exception:
        return None
    if parser.root is None:
        return None
    tag, attrs = parser.root
    return HtmlElement(tag=tag.lower(), attrs=attrs, texts=parser.texts)
