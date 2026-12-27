"""Warnings about branding: addresses on other hosts, and fields left unfinished."""
from flask import flash
from flask_babel import _

from app.branding import ends_inside_markup, offsite_references


def offsite_by_field(own_host: str, css: str = '', sidebar_html: str = '', about_html: str = '',
                     logos: list[str] = (), description: str = '', dark_logos: list[str] = ()) -> dict[str, list[str]]:
    """Each branding form field with an off-site reference (spec §3.4), and its references. The sidebar and About are
    checked as the HTML made from their Markdown: a Markdown image is not HTML, the HTML it becomes loads. The tagline
    is checked as HTML: pages write it as it is stored. CSS is checked as HTML too, for markup that would load were its
    style element ever closed (app/branding.py)."""
    found = {'description': offsite_references(html=description, own_host=own_host),
             'additional_css': offsite_references(css=css, html=css, own_host=own_host),
             'sidebar': offsite_references(html=sidebar_html, own_host=own_host),
             'about': offsite_references(html=about_html, own_host=own_host),
             'logo': offsite_references(urls=logos, own_host=own_host),
             'logo_dark': offsite_references(urls=dark_logos, own_host=own_host)}
    return {field: references for field, references in found.items() if references}


def flash_offsite_warning(found: dict[str, list[str]]) -> None:
    """Advise, off the onion, that a saved branding loads from another site (spec §3.4): nothing is refused."""
    if found:
        references = list(dict.fromkeys(reference for field in found.values() for reference in field))
        flash(_("Saved, but visitors' browsers will load these from another site: %(references)s",
                references=', '.join(references)), 'warning')


def unfinished_fields(texts: dict[str, str], found: dict[str, list[str]]) -> list[str]:
    """The fields of `texts` (form field to the HTML pages write for it) that end inside markup
    (`ends_inside_markup`), other than those `found` already names."""
    return [field for field, text in texts.items() if field not in found and ends_inside_markup(text)]


def flash_unfinished_warning(fields: list[str]) -> None:
    """Advise, off the onion, that a saved field ends inside markup, which takes in the page's markup after it."""
    if fields:
        flash(_('Saved, but these end inside an unfinished tag or other markup, which takes in the rest of the page: '
                '%(fields)s', fields=', '.join(fields)), 'warning')
