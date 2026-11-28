"""Markdown for comments, descriptions and KB articles: raw HTML is never passed through."""

import re

import nh3
from markdown_it import MarkdownIt
from markupsafe import Markup

_md = MarkdownIt("commonmark", {"html": False, "linkify": False, "breaks": True}).enable(["table", "strikethrough"])

_TAGS = {"p", "br", "strong", "em", "del", "s", "code", "pre", "blockquote", "ul", "ol", "li", "a", "h1", "h2",
         "h3", "h4", "h5", "h6", "hr", "table", "thead", "tbody", "tr", "th", "td", "img"}
_ATTRS = {"a": {"href", "title"}, "img": {"src", "alt", "title"}, "th": {"style"}, "td": {"style"},
          "ol": {"start"}}
_URL = re.compile(r"(?<![\]\(<\"'=])\b(https?://[^\s<>()\[\]]+[^\s<>()\[\].,;:!?'\"])")


def render(text: str | None) -> Markup:
    if not text:
        return Markup("")
    # bare links become clickable (markdown-it's linkify needs an extra package)
    src = _URL.sub(r"<\1>", text)
    html = _md.render(src)
    clean = nh3.clean(html, tags=_TAGS, attributes=_ATTRS, url_schemes={"http", "https", "mailto"},
                      link_rel="noopener noreferrer nofollow", filter_style_properties={"text-align"})
    return Markup(clean)


def plain(text: str | None, limit: int = 240) -> str:
    """A short plain-text preview."""
    t = re.sub(r"[`*_#>\[\]()!~|-]+", " ", text or "")
    t = re.sub(r"\s+", " ", t).strip()
    return t if len(t) <= limit else t[: limit - 1].rstrip() + "…"
