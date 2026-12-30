"""Reads a community's description from its actor document: for the row (app.activitypub.util, on a refresh) and for
showing its rules as its server has them now (app.community_rules), so the two clean it alike."""
from app.ap_values import _as_text
from app.models import markdown_source
from app.utils import allowlist_html, html_to_text, markdown_to_html


def description_from_ap(document: dict) -> tuple[str, str] | None:
    """The description in actor `document` as (markdown or plain text, cleaned HTML), or None when it has none. The
    first of `summary` and `content` that is a string says whether there is one, so an unusable `summary` does not
    shadow `content`; the Markdown `source`, when offered, is then what is used."""
    html = _as_text(document.get('summary')) or _as_text(document.get('content'))
    if not html:
        return None
    markdown = markdown_source(document)
    if markdown is not None:
        return markdown, markdown_to_html(markdown)
    if not html.startswith('<'):   # PeerTube
        html = f'<p>{html}</p>'
    html = allowlist_html(html)
    return html_to_text(html), html
