#!/usr/bin/env python3
"""Mirror the PDFs linked from the SII yearly circulares / resoluciones indexes.

Check mode (default) prints, per year and document type, how many documents SII
publishes, how many are already downloaded, how many are already converted to
`.md`, and which files are missing. Exits 1 when anything is missing, so it
doubles as the verification gate before and after a download.

Download mode fetches only the missing files. Each one is written to a `.part`
file and renamed only after the bytes look complete, so an interrupted run never
leaves a truncated file that later looks done.

Oficios (2019 onward) ride the same flow with a different index: their yearly page
is a shell that posts to an API, and the file arrives from a blob endpoint, so the
listing is built from JSON instead of anchors. They are identified by materia,
number and publication date, because the number alone repeats.

Oficios before 2019 are the other half of the same family: SII published no PDF,
only an HTML page plus a Word copy of the same text. Their listing is three static
pages per year, each document is a `.htm`, and the HTML is the only publication of
the text, so it is published into `SRC_OFICIOS/` instead of `PDF_OFICIOS/`.

*Suplementos Tributarios* are the odd member: SII shipped them inside the
circulares `.zip`, next to the circular, and they have no number of their own.
Those archives were unpacked, verified byte for byte and removed, so their
members now live in `SIN_PROCESAR/SUPLEMENTOS/<year>-CIRCULAR/`. Their identity is
`circu<N>_suplemento`, naming the circular they belong to without colliding with
it.

*Formularios* are the fourth family and are indexed by *año tributario*, not by
calendar year: one page per AT lists every declaración jurada with its layout and
its instructions, and SII re-roots the document paths between ATs, so the URL is
read from the page and never built from the number. A DJ is therefore two
documents under one number, `dj<N>` (the layout) and `dj<N>_instrucciones`, and
both carry their own `source_url` plus the `source_at` they belong to.

The plain forms (F22, F29, F50, F129 and the rest of the catalogue) are the same
family with the opposite shape: their index is not yearly at all. It is eleven
category pages under `/ayudas/formularios/` (`3094-3095.html` … `3094-3105.html`,
including `3094-3104.html`), whose menu is built from `js/funciones.js`. A row
carries its number in the table, never in the URL, and three kinds of row share
the page: one with a direct link, one whose PDF exists only inside the inline
`modal(n)` map (`url_aux`), and one with no document at all. A form with no year
of its own therefore lands in the `actual-FORMULARIO` folder with
`source_at: "actual"`, never in an invented year, and a form that states a year
(the F22 the catalogue points at, whose link is a second-level page carrying
`f22_at<AT>.pdf`) keeps the `<AT>-FORMULARIO` folder it already uses.

Rows that name no document are recorded, not dropped: `<stem>.nodoc.txt` says
which row of which page produced nothing. Rows that do serve a document but
carry no number are recorded as `<stem>.sin-numero.txt` and get no concept,
because a document without a number has no identity here and a filename is not
one.

Downloads land in the gitignored `SIN_PROCESAR/` inbox. `--publish` moves the
already converted ones into the versioned `PDF_<TYPE>/` mirror, or into
`SRC_OFICIOS/` for the HTML branch.

Usage:
    python scripts/sii_pdfs.py --check
    python scripts/sii_pdfs.py --check --list-missing
    python scripts/sii_pdfs.py --list
    python scripts/sii_pdfs.py --download
    python scripts/sii_pdfs.py --download --years 2024 2025
    python scripts/sii_pdfs.py --pending
    python scripts/sii_pdfs.py --unpack
    python scripts/sii_pdfs.py --publish
"""

from __future__ import annotations

import argparse
import html
import re
import shutil
import sys
import time
import unicodedata
import zipfile
from datetime import date
from pathlib import Path
from urllib.parse import unquote, urlencode, urljoin, urlsplit

import requests

ROOT = Path(__file__).resolve().parents[1]
RAW = ROOT / "SIN_PROCESAR"
SUPLEMENTOS = RAW / "SUPLEMENTOS"
MD = {
    "CIRCULAR": ROOT / "MD_CIRCULARES",
    "RESOLUCION": ROOT / "MD_RESOLUCIONES",
    "OFICIO": ROOT / "MD_OFICIOS",
    "FORMULARIO": ROOT / "MD_FORMULARIOS",
}
MIRROR = {
    "CIRCULAR": ROOT / "PDF_CIRCULARES",
    "RESOLUCION": ROOT / "PDF_RESOLUCIONES",
    "OFICIO": ROOT / "PDF_OFICIOS",
    "FORMULARIO": ROOT / "PDF_FORMULARIOS",
}
# The pre-2019 oficios publish no PDF, so their provenance cannot live in a `PDF_`
# folder: SII served an HTML page plus a Word twin of the same text. The page is
# the only publication of the text, so it is the source and is kept here.
SRC_OFICIOS = ROOT / "SRC_OFICIOS"
# Manifest written next to a published source: what it was fetched from and when.
SOURCE_RECORD_SUFFIX = ".source.txt"
BASE = "https://www.sii.cl/normativa_legislacion"
INDEX = {
    "CIRCULAR": BASE + "/circulares/{year}/indcir{year}.htm",
    "RESOLUCION": BASE + "/resoluciones/{year}/res_ind{year}.htm",
}
PREFIX = {
    "CIRCULAR": "circu",
    "RESOLUCION": "reso",
    "OFICIO": "oficio",
}
NOUN = {
    "CIRCULAR": "Circulares",
    "RESOLUCION": "Resoluciones",
    "OFICIO": "Oficios",
    "FORMULARIO": "Formularios",
}
KINDS = tuple(MD)
CIRCULAR_MEMBER_RE = re.compile(r"^(?:circu|cir_|circular|reso)", re.IGNORECASE)
FIRST_YEAR = 2013
LINK_RE = re.compile(r"""href=["']([^"']+\.(?:pdf|zip))["']""", re.IGNORECASE)
NUMBER_RE = re.compile(r"(?:circu|reso)\w*?(\d+)", re.IGNORECASE)
# A *Suplemento Tributario* travels inside the circular `.zip` and has no number of
# its own, so it is named after the circular that carried it. The `_suplemento`
# suffix is what keeps it apart from `circu<N>`: the key every command compares
# must name one document, never two.
SUPLEMENTO_KEY_RE = re.compile(r"(?:^|_)circu(\d+)_suplemento$", re.IGNORECASE)

# Formularios are a fourth family with a fifth index shape: one page per *año
# tributario* that lists every declaración jurada of that year, its layout and its
# instructions. The page id carries the AT in its slug, but the document paths do
# not survive a year change (AT2025 served `/declaraciones_juradas/suplemento/2025/`,
# AT2026 serves `/ayudas/ayudas_por_servicios/renta/2026/`), so the page is parsed
# and the URL is never built from the number.
DJ_INDEX = (
    "https://www.sii.cl/ayudas/ayudas_por_servicios/"
    "2120-formularios_y_plazos_{at}-2171.html"
)
DJ_LINK_RE = re.compile(
    r"""href=["']([^"']*?(layout_f|instrucciones_dj)(\d+)\.pdf)["']""", re.IGNORECASE
)
# The DJ slice starts at AT2026: earlier ATs published a different tree, and asking
# for one would be inventing a page this corpus has never seen.
FORMULARIO_FIRST_AT = 2026
# One DJ is two documents under one number: the layout and its instructions. The
# suffix is what keeps them apart, exactly like `circu<N>_suplemento`.
DJ_KEY_RE = re.compile(r"(?:^|_)formulario-dj(\d+)(-instrucciones)?$", re.IGNORECASE)

# The plain forms have no yearly index: SII publishes them as eleven category pages
# whose menu is built by `menu3094` from `js/funciones.js`. `3094-3104.html` is a
# real page (three rows about notifications), not a hole in the range.
FORMULARIO_CATALOGO = "actual"
FORMULARIO_CATALOGO_PAGES = (
    3095,
    3096,
    3097,
    3098,
    3099,
    3100,
    3101,
    3102,
    3103,
    3104,
    3105,
)
FORMULARIO_CATALOGO_PAGE = "https://www.sii.cl/ayudas/formularios/3094-{page}.html"
# The only row of the catalogue that links a page instead of a document is F22, whose
# page carries one PDF per *año tributario* (`f22_at<AT>.pdf`). It is a sample: the
# page itself says so, and the caveat is carried into the manifest verbatim.
FORMULARIO_SECTION_PAGE = "https://www.sii.cl/ayudas/formularios/3094-form22-3097.html"
ROW_RE = re.compile(r"<tr[^>]*>(.*?)</tr>", re.S | re.I)
CELL_RE = re.compile(r"<td[^>]*>(.*?)</td>", re.S | re.I)
HREF_RE = re.compile(r"""href\s*=\s*["']([^"']*)["']""", re.I)
ANCHOR_RE = re.compile(r"""<a\b[^>]*href\s*=\s*["']([^"']+)["']""", re.I)
PARAGRAPH_RE = re.compile(r"(?is)<p[^>]*>(.*?)</p>")
TAG_RE = re.compile(r"<[^>]+>")
MODAL_CALL_RE = re.compile(r"modal\((\d+)\)", re.I)
MODAL_MAP_RE = re.compile(
    r'if\s*\(\s*par\s*==\s*(\d+)\s*\)\s*\{[^}]*?url_aux\s*=\s*"([^"]+)"', re.I
)
# The number cell is the identity and the URL is not: `F29.pdf`, `3230.pdf`,
# `F3254.1.pdf`, `F3248_1.pdf`, `F4415_PN.pdf` and `F2803b.pdf` are all forms whose
# filename says nothing usable. The cell says `29`, `3230`, `3254.1`, `3248.1`,
# `4415`, `2803 B`.
CATALOGO_CELL_NC_RE = re.compile(r"^F?NC\s*(\d+)$", re.I)
CATALOGO_CELL_CERT_RE = re.compile(r"^F?(\d+)\s+[Cc]ertificado$")
CATALOGO_CELL_NUMBER_RE = re.compile(r"^F?(\d+(?:\.\d+)?)\s*([A-Za-z])?$")
# `formulario-f<number>`, plus the suffix that says which of two or more documents
# a row yields (`_certificado`, `_seccion2`, `_pn`, `_pj`) and the `-preliminar`
# marker of the sample F22. A dot inside a number becomes a dash (`3113-1`), because
# a dot in a concept stem collides with the extension split every reader relies on.
CATALOGO_KEY_RE = re.compile(
    r"(?:^|_)formulario-f([a-z0-9]+(?:-[0-9]+)*)(-preliminar)?"
    r"(?:_(certificado|seccion[0-9]+|pn|pj))?$",
    re.IGNORECASE,
)
CATALOGO_KIND_LABELS = {
    "certificado": "certificado",
    "seccion2": "sección 2",
    "seccion3": "sección 3",
    "pn": "persona natural",
    "pj": "persona jurídica",
}
NODOC_RECORD_SUFFIX = ".nodoc.txt"
SIN_NUMERO_RECORD_SUFFIX = ".sin-numero.txt"

# Oficios do not follow the yearly-index shape. The page is a shell that posts to
# an API, the "download" is a GET to a blob rather than a link to a `.pdf`, and a
# number is not unique: it repeats inside a materia (a second publication of the
# same oficio) and across materias. Identity is (materia, number, published date).
OFICIO_API = "https://www3.sii.cl/getPublicacionesCTByMateria"
OFICIO_BLOB = "https://www4.sii.cl/gabineteAdmInternet/descargaArchivo"
OFICIO_MATERIAS = {"renta": "RENTA", "iva": "IVA", "otros": "OTROS"}
OFICIO_FIRST_YEAR = 2019
# One identity for both branches. The date is optional because it is derived from
# the document header, not from the listing, so the HTML branch cannot carry it in
# the filename before the document is fetched: there, (materia, number) is enough.
OFICIO_KEY_RE = re.compile(
    r"(?:^|_)oficio-(renta|iva|otros)-(\d+)(?:-(\d{4}-\d{2}-\d{2}))?$", re.IGNORECASE
)
HEADERS = {
    # Without a normal browser UA the SII front end answers 403 to requests.
    "User-Agent": "Mozilla/5.0 (compatible; WhyGloria/1.0)",
}

# The indexes mix absolute and relative hrefs, and a few documents are shipped
# as .zip instead of .pdf (e.g. circulares 2013).
def index_links(session: requests.Session, kind: str, year: int) -> dict[str, str]:
    if kind == "FORMULARIO":
        return formulario_links(session, year)
    if kind == "OFICIO" and oficio_branch(year) == "html":
        return oficio_html_links(oficio_html_records(session, year))
    if kind == "OFICIO":
        return oficio_links(session, year)
    url = INDEX[kind].format(year=year)
    response = session.get(url, timeout=30)
    response.raise_for_status()
    links: dict[str, str] = {}
    for href in LINK_RE.findall(response.text):
        full = urljoin(url, href)
        links[unquote(Path(urlsplit(full).path).name)] = full
    return dict(sorted(links.items()))


def publishes(kind: str, year) -> bool:
    """Whether a family publishes anything in that year at all.

    A formulario is indexed by *año tributario*, not by calendar year, and the DJ
    slice starts at AT2026, so asking SII for an earlier formulario year would be a
    fabricated URL instead of a listing. The plain-form catalogue has no year at all,
    so it is addressed by a token instead: one listing for the whole catalogue, and
    no year for the other families, which would be the same fabricated request.
    """
    if kind != "FORMULARIO":
        return isinstance(year, int)
    if year == FORMULARIO_CATALOGO:
        return True
    return isinstance(year, int) and year >= FORMULARIO_FIRST_AT


def formulario_source_name(number: str | int, instructions: bool = False) -> str:
    """`formulario-dj<N>.pdf`, plus `-instrucciones` for the instructions."""
    return f"formulario-dj{int(number)}" + ("-instrucciones" if instructions else "") + ".pdf"


def formulario_links(session: requests.Session, at) -> dict[str, str]:
    """Every formulario source of one index: `{source name: url}`."""
    return {
        name: record["url"] for name, record in formulario_records(session, at).items()
    }


def formulario_records(session: requests.Session, at) -> dict[str, dict]:
    """The declaraciones juradas and the AT-versioned plain forms of one index.

    An *año tributario* index lists the DJs of that year. The plain-form catalogue is
    a different index (`FORMULARIO_CATALOGO`) with no year, and the one form it lists
    that does name a year is fetched separately and filed under that AT, so the two
    shapes never land in the same folder by accident.
    """
    if at == FORMULARIO_CATALOGO:
        return catalogo_documents(session)
    records = {
        name: {"url": url, "at": str(at)}
        for name, url in dj_links(session, int(at)).items()
    }
    for record in catalogo_at_forms(session).values():
        if record["at"] == str(at):
            records[record["name"]] = record
    return dict(sorted(records.items()))


def dj_links(session: requests.Session, at: int) -> dict[str, str]:
    """The declaraciones juradas of one *año tributario*, layout and instructions.

    The page lists each DJ twice: `layout_f<N>.pdf` under LAYOUT FORM. N° and
    `instrucciones_dj<N>.pdf` under INSTRUCCIONES, with the certificate layouts and
    the exempt resolutions in their own columns. Only the two DJ documents are
    mirrored here; a certificate layout belongs to the certificate, not to the
    declaración jurada.
    """
    url = DJ_INDEX.format(at=at)
    response = session.get(url, timeout=60)
    response.raise_for_status()
    # The page is UTF-8 with a BOM, and the BOM would end up inside the first href.
    page = response.content.decode("utf-8-sig", "replace")
    links: dict[str, str] = {}
    for href, kind, number in DJ_LINK_RE.findall(page):
        name = formulario_source_name(number, kind.lower() == "instrucciones_dj")
        links[name] = urljoin(url, href)
    return dict(sorted(links.items()))


def catalogo_key(name: str) -> str:
    """`formulario-f<N>` for a plain-form source or concept, or the empty string.

    The declraciones juradas key as `dj<N>`, so the two index shapes of the same
    family never collide and the existing keys do not move.
    """
    match = CATALOGO_KEY_RE.search(Path(name).stem)
    if not match:
        return ""
    number, preliminar, kind = match.groups()
    key = f"formulario-f{number.lower()}"
    if preliminar:
        key += "-preliminar"
    if kind:
        key += f"_{kind.lower()}"
    return key


def catalogo_number(key: str) -> str:
    """The number part of a catalogue key: `29`, `3113-1`, `nc7`, `2803b`."""
    match = re.fullmatch(
        r"formulario-f([a-z0-9]+(?:-[0-9]+)*)(?:-preliminar)?"
        r"(?:_(?:certificado|seccion[0-9]+|pn|pj))?",
        key,
        re.IGNORECASE,
    )
    return match.group(1).lower() if match else ""


def catalogo_kind(key: str) -> str:
    """Which document of a two-or-more-document row the key names, if any."""
    match = re.search(
        r"formulario-f[a-z0-9]+(?:-[0-9]+)*(?:-preliminar)?_([a-z0-9]+)$",
        key,
        re.IGNORECASE,
    )
    return match.group(1).lower() if match else ""


def catalogo_preliminar(key: str) -> bool:
    """Whether the key names the `preliminar` sample SII publishes before the form."""
    return bool(re.search(r"formulario-f[a-z0-9]+(?:-[0-9]+)*-preliminar", key, re.I))


def catalogo_cell_number(cell: str) -> str:
    """The identity number a catalogue row's first cell names, or the empty string.

    Read from the cell, never from the URL: SII's filenames are not the number
    (`F29.pdf`, `3230.pdf`, `F3254.1.pdf`, `F3248_1.pdf`, `F4415_PN.pdf`,
    `F2803b.pdf`). A cell that names no number (`S/N`, a prose description) has no
    identity here.
    """
    value = cell_text(cell)
    match = CATALOGO_CELL_NC_RE.match(value)
    if match:
        return f"nc{match.group(1)}"
    match = CATALOGO_CELL_CERT_RE.match(value)
    if match:
        return match.group(1)
    match = CATALOGO_CELL_NUMBER_RE.match(value)
    if match:
        digits, letter = match.groups()
        # A dot belongs to the number cell, not to the concept stem.
        return (digits + (letter or "")).lower().replace(".", "-")
    return ""


def cell_text(fragment: str) -> str:
    """Visible text of one HTML fragment, entities and runs of spaces resolved."""
    text = TAG_RE.sub(" ", fragment)
    text = html.unescape(text).replace("\xa0", " ")
    return re.sub(r"\s+", " ", text).strip()


def catalogo_row(page: str, row: str, modal_map: dict[str, str]) -> dict:
    """One `<tr>` of a category page, with the document links it actually yields."""
    cells = [cell_text(cell) for cell in CELL_RE.findall(row)]
    hrefs = [urljoin(page, href) for href in HREF_RE.findall(row)]
    calls = MODAL_CALL_RE.findall(row)
    for call in calls:
        # The IVA page keeps its 19 PDFs in the inline `modal(n)` map, with the
        # anchor pointing at `#myModal` and the URL only reachable through `url_aux`.
        target = modal_map.get(call)
        if target:
            hrefs.append(urljoin(page, target))
    number = catalogo_cell_number(cells[0]) if cells else ""
    documents = [
        href
        for href in hrefs
        if urlsplit(href).path.lower().endswith((".pdf", ".doc", ".docx"))
    ]
    # The columns are not the same on every page: most print Número | Clasificación |
    # Título, while 3094-3103.html prints Número | Título | Descripción | Uso.
    if not number and cells:
        label, classification = cells[0], ""
    elif len(cells) >= 4:
        label, classification = cells[1], ""
    else:
        label = cells[-1] if cells else ""
        classification = cells[1] if number and len(cells) >= 3 else ""
    # A row whose only link is a page is not a document of this family, except the
    # F22 page, which is a second-level index of the AT-versioned form.
    section = next(
        (href for href in hrefs if re.search(r"3094-form22-\d+\.html?$", href, re.I)), ""
    )
    return {
        "page": page,
        "number": number,
        "label": label,
        "classification": classification,
        "hrefs": hrefs,
        "documents": documents,
        "modal": bool(calls),
        "section": section,
    }


def catalogo_rows(session: requests.Session) -> list[dict]:
    """Every data row of the eleven category pages, in page order."""
    rows: list[dict] = []
    for number in FORMULARIO_CATALOGO_PAGES:
        page = FORMULARIO_CATALOGO_PAGE.format(page=number)
        response = session.get(page, timeout=60)
        response.raise_for_status()
        text = response.content.decode("utf-8-sig", "replace")
        modal_map = {
            par: target for par, target in MODAL_MAP_RE.findall(text)
        }
        for raw in ROW_RE.findall(text):
            # A `<tr>` with no cell is the header row.
            if "<td" not in raw.lower():
                continue
            rows.append(catalogo_row(page, raw, modal_map))
    return rows


def extra_document_suffix(url: str, base_url: str, index: int) -> str:
    """The suffix that tells an extra document of one row from its main one.

    `F3210.pdf` ships next to `certificadoF3210.pdf` and `F3500.pdf` next to
    `F3500_seccion2.pdf` and `F3500_seccion3.pdf`. They are distinct files, so they
    are distinct keys: `formulario-f3210_certificado`, `formulario-f3500_seccion2`.
    """
    stem = Path(urlsplit(url).path).stem.lower()
    base = Path(urlsplit(base_url).path).stem.lower()
    if stem.startswith(base):
        tail = stem[len(base) :]
    else:
        tail = re.sub(r"\d+", "", stem)
        residue = re.sub(r"\d+", "", base)
        if residue and tail.endswith(residue):
            tail = tail[: -len(residue)]
    suffix = re.sub(r"[^a-z0-9]+", "", tail)
    return suffix or f"anexo{index}"


def catalogo_at_forms(session: requests.Session) -> dict[str, dict]:
    """The AT-versioned forms the catalogue points at, through their own page.

    Only F22 has one, and its page carries a single PDF named `f22_at<AT>.pdf`. The
    page calls it what it is — a preliminary sample — so the sample is keyed
    `formulario-f22-preliminar` and carries the caveat, and the valid form published
    later lands as `formulario-f22` without anyone mistaking one for the other.
    """
    response = session.get(FORMULARIO_SECTION_PAGE, timeout=60)
    response.raise_for_status()
    page = response.content.decode("utf-8-sig", "replace")
    forms: dict[str, dict] = {}
    for match in ANCHOR_RE.finditer(page):
        href = match.group(1)
        found = re.search(r"f22_at(\d{4})\.pdf$", urlsplit(href).path, re.I)
        if not found:
            continue
        at = found.group(1)
        paragraphs = PARAGRAPH_RE.findall(page[: match.start()])
        caveat = cell_text(paragraphs[-1]) if paragraphs else ""
        preliminar = "preliminar" in caveat.lower() or "no v\u00e1lido" in caveat.lower()
        name = "formulario-f22" + ("-preliminar" if preliminar else "") + ".pdf"
        forms[at] = {
            "name": name,
            "url": urljoin(FORMULARIO_SECTION_PAGE, href),
            "at": at,
            "label": caveat or "Formulario 22",
            "page": FORMULARIO_SECTION_PAGE,
            "caveat": caveat,
        }
    return forms


def document_variant(url: str, index: int = 1) -> str:
    """The letters SII's own filename uses to tell two documents of one number apart.

    `F4415_PN.pdf` and `F4415_PJ.pdf` are one form for a natural person and one for a
    legal person, listed as two rows with the same number: the suffix keeps them
    apart (`formulario-f4415_pn`, `formulario-f4415_pj`) instead of collapsing one
    into the other.
    """
    stem = Path(urlsplit(url).path).stem.lower()
    tail = re.sub(r"[^a-z]", "", re.sub(r"\d+", "", stem))
    if tail.startswith("f"):
        tail = tail[1:]
    return tail or f"anexo{index}"


def catalogo_documents(
    session: requests.Session, rows: list[dict] | None = None
) -> dict[str, dict]:
    """`{source name: record}` for the catalogue rows that name a document.

    A row yields one document, or several when it lists extra files of the same form;
    two rows that share a number keep both documents through the filename suffix SII
    itself uses. A document already claimed by an earlier row stays with the page
    that listed it first. A row without a number yields no document at all, whatever
    it links: the corpus identifies a document by its number, and a filename is not
    one.
    """
    rows = catalogo_rows(session) if rows is None else rows
    shared: dict[str, int] = {}
    for row in rows:
        if row["documents"] and row["number"]:
            shared[row["number"]] = shared.get(row["number"], 0) + 1
    documents: dict[str, dict] = {}
    seen: dict[str, str] = {}
    for row in rows:
        if not row["documents"] or not row["number"]:
            continue
        for index, url in enumerate(row["documents"]):
            if url in seen:
                continue
            key = f"formulario-f{row['number']}"
            if index:
                key += "_" + extra_document_suffix(url, row["documents"][0], index)
            elif shared[row["number"]] > 1:
                key += "_" + document_variant(url)
            seen[url] = key
            suffix = Path(urlsplit(url).path).suffix.lower() or ".pdf"
            documents[key + suffix] = {
                "url": url,
                "at": FORMULARIO_CATALOGO,
                "label": row["label"],
                "page": row["page"],
            }
    return dict(sorted(documents.items()))


def catalogo_summary(rows: list[dict], documents: dict[str, dict]) -> str:
    """The row bookkeeping a count alone hides: where each row's document came from."""
    direct = sum(1 for row in rows if row["hrefs"] and not row["modal"])
    modal = sum(1 for row in rows if row["modal"])
    nodoc = len(rows) - direct - modal
    paged = sum(
        1 for row in rows if row["hrefs"] and not row["modal"] and not row["documents"]
    )
    links = sum(len(row["documents"]) for row in rows)
    unnumbered = sum(1 for row in rows if row["documents"] and not row["number"])
    return (
        f"{FORMULARIO_CATALOGO}-FORMULARIO: pages={len(FORMULARIO_CATALOGO_PAGES)}"
        f" rows={len(rows)} direct_href={direct} modal={modal} nodoc={nodoc}"
        f" document_links={links} documents={len(documents)}"
        f" unnumbered_rows={unnumbered} direct_without_document={paged}"
    )


def formulario_key(name: str) -> str:
    """`dj<N>` / `dj<N>_instrucciones`, or `formulario-f<N>` for a plain form."""
    match = DJ_KEY_RE.search(Path(name).stem)
    if match:
        number, instructions = match.groups()
        return f"dj{number}" + ("_instrucciones" if instructions else "")
    return catalogo_key(name)

def oficio_records(session: requests.Session, year: int) -> dict[str, dict]:
    """The oficio register for one year, keyed by published file name.

    The yearly page carries no links: it posts to an API. SII cross-lists one
    oficio under several materias with the same published name and identical
    bytes, so the first materia keeps it. A repeat inside one materia is a
    different blob and is kept, with the `pubKey` suffix in the name.
    """
    records: dict[str, dict] = {}
    seen_blobs: set[str] = set()
    for materia, key in OFICIO_MATERIAS.items():
        response = session.post(
            OFICIO_API, json={"key": key, "year": str(year)}, timeout=60
        )
        response.raise_for_status()
        for record in response.json():
            name = oficio_name(materia, record)
            # One document per materia, number and published date. The register
            # re-lists the same oficio under a second `pubKey`, sometimes with the
            # same blob and sometimes re-uploaded, so the name is the identity.
            if name in records:
                continue
            # SII also cross-lists one oficio under several materias, pointing at
            # the same blob: the first materia keeps it.
            blob = str(record.get("idBlobArchPublica") or "")
            if blob and blob in seen_blobs:
                continue
            if blob:
                seen_blobs.add(blob)
            records[name] = record
    return records


def oficio_links(session: requests.Session, year: int) -> dict[str, str]:
    return dict(
        sorted(
            (name, oficio_url(record))
            for name, record in oficio_records(session, year).items()
        )
    )


def oficio_name(materia: str, record: dict) -> str:
    """`oficio-<materia>-<number>-<published date>`, the identity the corpus needs."""
    raw = str(record.get("pubNumOficio") or "").strip()
    number = str(int(raw)) if raw.isdigit() else raw
    match = re.match(r"(\d{2})/(\d{2})/(\d{4})", str(record.get("pubFechaPubli") or ""))
    if match:
        day, month, year = match.groups()
    else:
        day, month, year = "00", "00", str(record.get("pubYear") or "")
    return f"oficio-{materia}-{number}-{year}-{month}-{day}.pdf"


def oficio_url(record: dict) -> str:
    params = {
        "nombreDocumento": record["nombreArchPublica"],
        "extension": record["extensionArchPublica"],
        "acc": "download",
        "id": record["idBlobArchPublica"],
        "mediaType": record["mTypeArchPublica"],
    }
    return OFICIO_BLOB + "?" + urlencode(params)


MATERIA_SLUGS = {
    "renta": "ley_impuesto_renta",
    "iva": "ley_impuesto_ventas",
    "otros": "otras_normas",
}

# The pre-2019 half of the family: one static index page per materia and year, one
# `ja<N>.htm` per document, and a `ja<N>.doc` twin holding the same text.
OFICIO_HTML_INDEX = (
    BASE + "/jurisprudencia_administrativa/{slug}/{year}/{slug}_jadm{year}.htm"
)
OFICIO_HTML_LINK_RE = re.compile(
    r"""href=["']([^"']*?ja(\d+)\.(htm|doc))["']""", re.IGNORECASE
)


def oficio_branch(year: int) -> str:
    """`html` up to 2018, `pdf` from 2019: the two halves of one family."""
    return "html" if year < OFICIO_FIRST_YEAR else "pdf"


def oficio_source_name(materia: str, number: str | int) -> str:
    """`oficio-<materia>-<N>.html`, the source name the HTML branch uses."""
    return f"oficio-{materia}-{int(number)}.html"


def oficio_html_pairs(page: str) -> dict[str, dict[str, str]]:
    """`{number: {"htm": href, "doc": href}}` out of one materia index page."""
    pairs: dict[str, dict[str, str]] = {}
    for href, number, extension in OFICIO_HTML_LINK_RE.findall(page):
        pairs.setdefault(number, {})[extension.lower()] = href
    return pairs


def oficio_html_records(session: requests.Session, year: int) -> dict[str, dict]:
    """The three materia index pages of one year, keyed by source name.

    Every `.htm` has a `.doc` twin carrying the same text. The twin is recorded in
    the manifest and never downloaded: the concept is generated from the HTML.
    """
    records: dict[str, dict] = {}
    for materia, slug in MATERIA_SLUGS.items():
        url = OFICIO_HTML_INDEX.format(slug=slug, year=year)
        response = session.get(url, timeout=30)
        response.raise_for_status()
        # These pages exist with and without a BOM, and are UTF-8 either way.
        page = response.content.decode("utf-8-sig", "replace")
        for number, links in oficio_html_pairs(page).items():
            if "htm" not in links:
                continue
            name = oficio_source_name(materia, number)
            # A name repeats when the page lists the same oficio twice: one file.
            if name in records:
                continue
            records[name] = {
                "materia": materia,
                "number": int(number),
                "url": urljoin(url, links["htm"]),
                "doc_url": urljoin(url, links["doc"]) if links.get("doc") else "",
            }
    return dict(sorted(records.items()))


def oficio_html_links(records: dict[str, dict]) -> dict[str, str]:
    """The `.html` downloads out of the listing records."""
    return {name: record["url"] for name, record in records.items()}


def source_record_path(source: Path) -> Path:
    """Where the manifest of a source lives: next to it, `<stem>.source.txt`.

    Same convention as the unpacked `.zip` archives, so a reader that finds a
    source also finds what it was fetched from and when.
    """
    return source.with_name(source.stem + SOURCE_RECORD_SUFFIX)


def write_source_record(source: Path, record: dict) -> Path:
    """Record where a downloaded source came from, so the concept can say why.

    A formulario records the *año tributario* it belongs to instead of a materia:
    the same DJ number is a different document every AT, and the number alone does
    not say which year the layout serves. A plain form has no year at all, so it
    records `at: actual` and the row it came from: which category page listed it and
    what that page called it are not derivable from the source name either. A form
    whose page prints a caveat (the F22 sample) carries it verbatim.
    """
    path = source_record_path(source)
    lines = [f"source: {source.name}", f"url: {record['url']}"]
    if record.get("at"):
        lines.append(f"at: {record['at']}")
    else:
        lines += [
            f"doc_url: {record.get('doc_url', '')}",
            f"materia: {record.get('materia', '')}",
        ]
    if record.get("label"):
        lines.append(f"label: {record['label']}")
    if record.get("page"):
        lines.append(f"page: {record['page']}")
    lines.append(f"retrieved: {date.today().isoformat()}")
    if record.get("caveat"):
        lines.append(f"caveat: {record['caveat']}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return path


def read_source_record(source: Path) -> dict[str, str]:
    """The manifest of a source, or an empty mapping when it has none."""
    path = source_record_path(source)
    if not path.exists():
        return {}
    record: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        key, _, value = line.partition(":")
        if key.strip() and value.strip():
            record[key.strip()] = value.strip()
    return record


def suplemento_number(name: str) -> int | None:
    """The circular number a *Suplemento Tributario* belongs to, or None."""
    match = SUPLEMENTO_KEY_RE.search(Path(name).stem)
    return int(match.group(1)) if match else None


def suplemento_key(name: str) -> str:
    """`circu<N>_suplemento`, or the empty string when the name is not one."""
    number = suplemento_number(name)
    return f"circu{number}_suplemento" if number is not None else ""


def suplemento_sources(folder: Path) -> list[Path]:
    """The staged *Suplemento* sources inside a `SIN_PROCESAR/SUPLEMENTOS/` folder.

    An unpacked archive keeps the member names SII wrote, and those carry no
    identity; only the canonical `circu<N>_suplemento.<ext>` name does, so only that
    name is a document of the corpus.
    """
    return sorted(p for p in folder.iterdir() if p.is_file() and suplemento_key(p.name))


def document_url(kind: str, year: int, name: str) -> str:
    """The SII page a source file came from, for the attribution every concept carries.

    Circulares and resoluciones have a stable per-document URL. An oficio is served
    from a blob endpoint that is not citable, so the materia index that lists it is
    what the corpus records.
    """
    number = suplemento_number(name)
    if kind == "CIRCULAR" and number is not None:
        # A *Suplemento* has no page of its own: it is one member of the circular's
        # `.zip`, so that archive is the page it came from.
        return f"{BASE}/circulares/{year}/circu{number}.zip"
    if kind == "FORMULARIO":
        # The declaración jurada index moves every AT, so the URL cannot be derived
        # from (year, name): it is the one the manifest recorded at download time.
        for folder in source_dirs(kind, year):
            url = read_source_record(folder / name).get("url")
            if url:
                return url
        return ""
    if kind == "OFICIO":
        match = OFICIO_KEY_RE.search(Path(name).stem)
        if not match:
            return ""
        slug = MATERIA_SLUGS[match.group(1).lower()]
        if oficio_branch(year) == "html":
            # Pre-2019 the document itself is the page, so it is citable.
            number = int(match.group(2))
            return f"{BASE}/jurisprudencia_administrativa/{slug}/{year}/ja{number}.htm"
        return (
            f"{BASE}/jurisprudencia_administrativa/{slug}/{year}/{slug}_jadm{year}.htm"
        )
    folder = "circulares" if kind == "CIRCULAR" else "resoluciones"
    return f"{BASE}/{folder}/{year}/{name}"


def already_processed(kind: str, year: int) -> int:
    folder = MD[kind] / f"{year}-{kind}"
    return len([p for p in folder.glob("*.md") if p.name != "index.md"])


def inbox_dirs(kind: str, year: int) -> list[Path]:
    """Where an unpublished source can sit.

    The download inbox, plus `SIN_PROCESAR/SUPLEMENTOS/` for a circulares year: the
    *Suplemento Tributario* was published inside the circular `.zip`, so it never
    arrives through the yearly index and its archive is no longer there.
    """
    folders = [RAW / f"{year}-{kind}"]
    if kind == "CIRCULAR":
        folders.append(SUPLEMENTOS / f"{year}-{kind}")
    return folders


def source_dirs(kind: str, year: int) -> list[Path]:
    """A source can sit in the local inbox or in the published mirror.

    The pre-2019 oficios publish HTML, so their published source is `SRC_OFICIOS/`
    and not `PDF_OFICIOS/`.
    """
    if kind == "OFICIO" and oficio_branch(year) == "html":
        return inbox_dirs(kind, year) + [SRC_OFICIOS / f"{year}-{kind}"]
    return inbox_dirs(kind, year) + [MIRROR[kind] / f"{year}-{kind}"]


def mirror_dir(kind: str, year: int) -> Path:
    """Where a published source belongs: `PDF_` for a PDF, `SRC_` for HTML."""
    if kind == "OFICIO" and oficio_branch(year) == "html":
        return SRC_OFICIOS / f"{year}-{kind}"
    return MIRROR[kind] / f"{year}-{kind}"


def source_keys(kind: str, year: int) -> set:
    found: set = set()
    for folder in source_dirs(kind, year):
        if folder.exists():
            found |= keys(p.name for p in folder.iterdir())
    return found


def has_source(kind: str, year: int, name: str) -> bool:
    if any((folder / name).exists() for folder in source_dirs(kind, year)):
        return True
    # A `.zip` that was unpacked, verified byte for byte and removed keeps its
    # manifest, because its contents are still in the corpus.
    if name.lower().endswith(".zip") and extracted_archive(kind, year, name).exists():
        return True
    # A link SII itself publishes but does not serve is not a gap in this mirror.
    # The `.broken.txt` records the URL, the status and the date it was observed.
    return broken_link(kind, year, name).exists()


def broken_link(kind: str, year: int, name: str) -> Path:
    return mirror_dir(kind, year) / (Path(name).stem + ".broken.txt")


def extracted_archive(kind: str, year: int, name: str) -> Path:
    """Manifest of an archive that was unpacked, verified and removed.

    It sits next to the mirror because it is provenance: the inbox is not
    versioned, and losing the manifest would make `--check` report a missing
    source that is actually in the corpus.
    """
    return MIRROR[kind] / f"{year}-{kind}" / (Path(name).stem + ".source.txt")


def keys(names) -> set:
    """Document identity, because source and concept filenames differ.

    A circular or a resolucion is unique by number, so the number is the key. An
    oficio is not: the same number can name two documents in one year, so the key
    carries materia and, from 2019 on, publication date too. The pre-2019 branch has
    no date in the listing, so its key leaves that part empty. A *Suplemento
    Tributario* shares the circular's number and is a different document, so its key
    is the circular's plus the suffix that says which of the two it is. A
    declaración jurada also ships two documents under one number, so `dj<N>` is the
    layout and `dj<N>_instrucciones` the instructions. A plain form is keyed
    `formulario-f<N>`, which is a different shape from the DJ keys of the same
    family, so neither moves.
    """
    found: set = set()
    for name in names:
        suplemento = suplemento_key(name)
        if suplemento:
            found.add(suplemento)
            continue
        formulario = formulario_key(name)
        if formulario:
            found.add(formulario)
            continue
        # A concept is prefixed with `<year>_OFICIO_`, a source is not.
        match = OFICIO_KEY_RE.search(Path(name).stem)
        if match:
            materia, number, published = match.groups()
            found.add((materia.lower(), int(number), published or ""))
            continue
        match = NUMBER_RE.search(name)
        if match:
            found.add(int(match.group(1)))
    return found


def format_keys(items: set, limit: int = 15) -> str:
    if not items:
        return ""
    if all(isinstance(item, int) for item in items):
        return summarize(sorted(items), limit)
    if all(isinstance(item, tuple) for item in items):
        oficios = sorted(items, key=lambda key: (key[2], key[0], key[1]))
        shown = [
            "-".join(str(part) for part in key if str(part)) for key in oficios[:limit]
        ]
        return " ".join(shown) + (" ..." if len(oficios) > limit else "")
    names = sorted(str(item) for item in items)
    return " ".join(names[:limit]) + (" ..." if len(names) > limit else "")


def summarize(values: list[int], limit: int = 15) -> str:
    """`1-3 7 9-11` instead of a 209-number line."""
    if len(values) <= limit:
        return " ".join(map(str, values))
    spans: list[str] = []
    start = prev = values[0]
    for value in values[1:]:
        if value == prev + 1:
            prev = value
            continue
        spans.append(str(start) if start == prev else f"{start}-{prev}")
        start = prev = value
    spans.append(str(start) if start == prev else f"{start}-{prev}")
    return " ".join(spans)


def zip_name(info: zipfile.ZipInfo) -> str:
    """Member name from an archive written before the UTF-8 flag existed.

    `zipfile` already decodes an unflagged name as cp437, which is correct for
    archives written on Windows. A few SII archives instead stored UTF-8 bytes in
    that field, so the cp437 reading is mojibake and only then is the name worth
    re-decoding. Falling back to latin-1 used to corrupt correct names
    (`AÑO` became `A¥O`, `N°18` became `Nø18`).
    """
    try:
        return info.filename.encode("cp437").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return info.filename


def unpack(years: list[int]) -> int:
    """Extract the circular out of the .zip archives SII ships instead of a PDF.

    Each archive bundles the circular with a *Suplemento Tributario*. Only the
    circular is extracted here, under the plain `<circu|reso><N>.pdf` name the rest
    of the mirror uses; the *Suplemento* was unpacked separately into
    `SIN_PROCESAR/SUPLEMENTOS/<year>-CIRCULAR/`, because it is its own document
    with its own concept. The nine archives that shipped one are gone, so this
    stays for whatever SII publishes as a `.zip` next.
    """
    extracted = 0
    for year in years:
        for kind in INDEX:
            raw_dir = RAW / f"{year}-{kind}"
            for archive in sorted(raw_dir.glob("*.zip")):
                match = NUMBER_RE.search(archive.stem)
                if not match:
                    print(f"{archive.relative_to(ROOT)}: no document number", file=sys.stderr)
                    continue
                with zipfile.ZipFile(archive) as bundle:
                    members = [
                        (info, zip_name(info)) for info in bundle.infolist() if not info.is_dir()
                    ]
                    primary = next(
                        (m for m in members if CIRCULAR_MEMBER_RE.match(Path(m[1]).name)), None
                    )
                    if primary is None:
                        print(f"{archive.relative_to(ROOT)}: no circular inside", file=sys.stderr)
                        continue
                    destination = raw_dir / f"{PREFIX[kind]}{int(match.group(1))}.pdf"
                    if destination.exists():
                        continue
                    with bundle.open(primary[0]) as source, destination.open("wb") as target:
                        shutil.copyfileobj(source, target)
                extracted += 1
                print(f"{destination.relative_to(ROOT)}  <- {archive.name}")
    print(f"\nextracted {extracted}")
    return 0


def pending(years: list[int], kinds: tuple = KINDS) -> int:
    total = 0
    for year in years:
        for kind in kinds:
            if not publishes(kind, year):
                continue
            doc_dir = MD[kind] / f"{year}-{kind}"
            done = keys(p.name for p in doc_dir.glob("*.md") if p.name != "index.md")
            expected = source_keys(kind, year)
            if not expected and not done:
                continue
            absent = expected - done
            extra = done - expected
            total += len(absent)
            label = "html" if kind == "OFICIO" and oficio_branch(year) == "html" else "pdf"
            print(
                f"{year}-{kind:<12} {label}={len(expected):>4} "
                f"md={len(done):>4} todo={len(absent):>4}"
            )
            if absent:
                print(f"  {format_keys(absent)}")
            if extra:
                print(f"  md without pdf: {format_keys(extra)}")
    print(f"\npending conversion: {total}")
    return 1 if total else 0


def number_key(path: Path) -> tuple[int, str]:
    formulario = formulario_key(path.name)
    if formulario:
        number = re.search(r"\d+", formulario)
        # Two documents of one number (a DJ and its instructions, a form and its
        # certificate) keep their order through the key itself, so the layout still
        # sorts before its instructions and a plain form after nothing.
        rank = "1" if formulario.endswith("_instrucciones") else "0"
        return (int(number.group()) if number else 10**6, rank + formulario)
    match = OFICIO_KEY_RE.search(path.stem)
    if match:
        return (int(match.group(2)), f"{match.group(3)}-{match.group(1)}")
    match = NUMBER_RE.search(path.name)
    return (int(match.group(1)) if match else 10**6, path.name)


def write_if_changed(path: Path, text: str) -> None:
    if path.exists() and path.read_text(encoding="utf-8") == text:
        return
    path.write_text(text, encoding="utf-8", newline="\n")


def reindex_files(folder: Path) -> None:
    entries = sorted(
        (p for p in folder.iterdir() if p.is_file() and p.name != "index.md"), key=number_key
    )
    lines = [f"# {folder.name}", ""] + [f"* [{p.name}](./{p.name})" for p in entries]
    write_if_changed(folder / "index.md", "\n".join(lines) + "\n")


def reindex_mirror(kind: str) -> None:
    root = MIRROR[kind]
    if not root.exists():
        return
    lines = [f"# {root.name}", ""]
    for child in sorted(d for d in root.iterdir() if d.is_dir()):
        year, label = child.name.split("-", 1)
        lines.append(
            f"* [{child.name}]({child.name}/) - {NOUN.get(label, label)} SII {year_label(year)}"
        )
    write_if_changed(root / "index.md", "\n".join(lines) + "\n")


def year_label(year) -> str:
    """The year as a folder name says it: `2026`, or `actual` for the plain forms."""
    return "actual" if year == FORMULARIO_CATALOGO else str(year)


def record_slug(text: str, limit: int = 60) -> str:
    """A filename-safe form of a row label, for rows that name no identity."""
    folded = unicodedata.normalize("NFKD", text.lower())
    folded = "".join(char for char in folded if not unicodedata.combining(char))
    slug = re.sub(r"[^a-z0-9]+", "-", folded).strip("-")
    return slug[:limit].rstrip("-") or "fila"


def catalogo_record_text(
    row: dict, reason: str, owner: str = "", form_named: str = ""
) -> str:
    """The provenance of a catalogue row that lands no concept.

    A row without a document and a row whose document has no number are both facts
    about the catalogue that a count alone hides: without this, a later reader
    cannot tell a row SII never filled in from a document this mirror missed.
    """
    lines = []
    if row["number"]:
        lines.append(f"number: {row['number']}")
    lines.append(f"row: {row['label']}")
    lines.append(f"page: {row['page']}")
    if row["classification"]:
        lines.append(f"classification: {row['classification']}")
    if form_named:
        lines.append(f"form_named: {form_named}")
    if owner:
        lines.append(f"owner: {owner}")
    lines.append(f"reason: {reason}")
    lines.append(f"retrieved: {date.today().isoformat()}")
    return "\n".join(lines) + "\n"


def write_catalogo_records(session: requests.Session, rows: list[dict] | None = None) -> int:
    """Record the catalogue rows that land no concept, next to the mirror.

    Rows are recorded, never dropped: `<stem>.nodoc.txt` for a row with no document,
    `<stem>.sin-numero.txt` for a document whose row prints no number. Both live in
    the published folder so the count of catalogue rows stays auditable.
    """
    rows = catalogo_rows(session) if rows is None else rows
    folder = MIRROR["FORMULARIO"] / f"{FORMULARIO_CATALOGO}-FORMULARIO"
    # Which page owns each document, so a repeated row can say where it went.
    owners: dict[str, str] = {}
    by_number: dict[str, str] = {}
    for row in rows:
        for url in row["documents"]:
            owners.setdefault(url, row["page"])
        if row["number"] and row["documents"]:
            by_number.setdefault(row["number"], row["page"])

    written = 0
    for row in rows:
        repeated = [url for url in row["documents"] if owners[url] != row["page"]]
        if repeated:
            # The same file listed twice: the page that listed it first owns it.
            owner = owners[repeated[0]]
            path = folder / f"{record_slug(row['label'])}{NODOC_RECORD_SUFFIX}"
            write_if_changed(
                path,
                catalogo_record_text(
                    row,
                    "the document is listed first by another category page",
                    owner=owner,
                ),
            )
            written += 1
            continue
        if row["documents"] and not row["number"]:
            # A document with no number has no identity in this corpus, and a
            # filename is not one: it is recorded instead of being landed.
            for url in row["documents"]:
                stem = Path(urlsplit(url).path).stem
                path = folder / f"{stem}{SIN_NUMERO_RECORD_SUFFIX}"
                write_if_changed(
                    path,
                    catalogo_record_text(
                        row,
                        "the row prints no number, so the document has no identity",
                    ),
                )
                written += 1
            continue
        if row["documents"]:
            continue
        if row["section"]:
            # The F22 row links a page of its own, and that page yields the document.
            continue
        named = re.search(r"form\.?\s*(\d+)", row["label"], re.I)
        form_named = named.group(1) if named else ""
        path = folder / (
            f"formulario-f{row['number']}{NODOC_RECORD_SUFFIX}"
            if row["number"]
            else f"{record_slug(row['label'])}{NODOC_RECORD_SUFFIX}"
        )
        if row["hrefs"]:
            reason = "the row links a page or application, not a document"
        else:
            reason = "the row links no document"
        write_if_changed(
            path,
            catalogo_record_text(
                row,
                reason,
                owner=by_number.get(form_named, "") if form_named else "",
                form_named=form_named,
            ),
        )
        written += 1
    print(f"catalogue records: {written} in {folder.relative_to(ROOT)}")
    return written


def publish(years: list[int], kinds: tuple = KINDS) -> int:
    """Move converted sources from the local inbox into the versioned PDF mirror."""
    moved = 0
    for year in years:
        for kind in kinds:
            if not publishes(kind, year):
                continue
            inboxes = [folder for folder in inbox_dirs(kind, year) if folder.exists()]
            if not inboxes:
                continue
            doc_dir = MD[kind] / f"{year}-{kind}"
            done = keys(p.name for p in doc_dir.glob("*.md") if p.name != "index.md")
            target = mirror_dir(kind, year)
            for inbox in inboxes:
                for source in sorted(inbox.iterdir()):
                    if not source.is_file() or source.suffix == ".part":
                        continue
                    # A manifest travels with the document it describes, not alone.
                    if source.name.endswith(SOURCE_RECORD_SUFFIX):
                        continue
                    found = keys([source.name])
                    if not found or not found <= done:
                        continue
                    target.mkdir(parents=True, exist_ok=True)
                    for path in (source, source_record_path(source)):
                        if not path.exists():
                            continue
                        destination = target / path.name
                        destination.unlink(missing_ok=True)
                        shutil.move(str(path), str(destination))
                    moved += 1
            if target.exists():
                reindex_files(target)
    if "FORMULARIO" in kinds and FORMULARIO_CATALOGO in years:
        # The catalogue rows that land no concept are recorded where a reader of the
        # mirror will look for them, next to the sources of the same folder.
        session = requests.Session()
        session.headers.update(HEADERS)
        write_catalogo_records(session)
    for kind in kinds:
        reindex_mirror(kind)
    print(f"\npublished {moved}")
    return 0


def download(session: requests.Session, url: str, dest: Path, attempts: int = 3) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    for attempt in range(1, attempts + 1):
        try:
            with session.get(url, stream=True, timeout=60) as response:
                response.raise_for_status()
                with part.open("wb") as handle:
                    for chunk in response.iter_content(1 << 16):
                        handle.write(chunk)
            size = part.stat().st_size
            if size < 1024:
                raise ValueError(f"only {size} bytes")
            if dest.suffix.lower() == ".pdf":
                with part.open("rb") as handle:
                    if handle.read(5) != b"%PDF-":
                        raise ValueError("response is not a PDF")
            part.replace(dest)
            return
        except Exception as exc:
            part.unlink(missing_ok=True)
            if attempt == attempts:
                raise RuntimeError(f"{dest.name}: {exc}") from exc
            time.sleep(2 * attempt)


def listing(years: list[int], kinds: tuple = KINDS) -> int:
    """Print what each index yields, one `name<TAB>url` line per document.

    The provenance of a listing is the page it came from, so this prints the URL
    that will be fetched rather than reconstructing it. For a declaración jurada the
    count is reported as layout plus instructions, because one number is two
    documents there and summing them would hide which half is missing.
    """
    session = requests.Session()
    session.headers.update(HEADERS)
    total = 0
    for year in years:
        for kind in kinds:
            if not publishes(kind, year):
                continue
            try:
                if kind == "FORMULARIO" and year == FORMULARIO_CATALOGO:
                    rows = catalogo_rows(session)
                    records = catalogo_documents(session, rows)
                    links = {name: record["url"] for name, record in records.items()}
                    print(catalogo_summary(rows, records))
                else:
                    links = index_links(session, kind, year)
            except requests.HTTPError as exc:
                print(f"{year} {kind}: no index ({exc.response.status_code})", file=sys.stderr)
                continue
            except requests.RequestException as exc:
                print(f"{year} {kind}: {exc}", file=sys.stderr)
                continue
            total += len(links)
            if kind == "FORMULARIO" and year != FORMULARIO_CATALOGO:
                instructions = [n for n in links if formulario_key(n).endswith("_instrucciones")]
                print(
                    f"{year}-{kind}: layouts={len(links) - len(instructions)}"
                    f" instrucciones={len(instructions)} total={len(links)}"
                )
            elif kind != "FORMULARIO":
                print(f"{year}-{kind}: total={len(links)}")
            for name, url in links.items():
                print(f"  {name}\t{url}")
    print(f"\nlisted {total}")
    return 0


def report(rows: list[tuple], missing: dict[str, dict[str, str]], list_missing: bool) -> int:
    print(f"{'year':<7}{'type':<13}{'sii':>5}{'raw':>5}{'md':>5}{'missing':>9}")
    total = 0
    for year, kind, expected, raw, md, absent in rows:
        # `actual` is the catalogue token, which is one character wider than a year.
        print(f"{year:<7}{kind:<13}{expected:>5}{raw:>5}{md:>5}{absent:>9}")
        total += absent
    print(f"{'total':<19}{'':>5}{'':>5}{'':>5}{total:>9}")
    if list_missing:
        for year, kind, expected, raw, md, absent in rows:
            if absent:
                print(f"\n{year}-{kind}")
                for name in missing[kind + str(year)]:
                    print(f"  {name}")
    return 1 if total else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--download", action="store_true", help="fetch missing files")
    parser.add_argument("--check", action="store_true", help="report only (default)")
    parser.add_argument("--list", action="store_true", help="print every document of every index with its URL")
    parser.add_argument("--pending", action="store_true", help="list documents with a source but no .md")
    parser.add_argument("--unpack", action="store_true", help="extract the circular from .zip archives")
    parser.add_argument(
        "--publish",
        action="store_true",
        help="move converted sources to the PDF mirror (SRC_OFICIOS for the HTML oficios)",
    )
    parser.add_argument("--vigencia", action="store_true", help="rebuild the supersession map")
    parser.add_argument("--list-missing", action="store_true", help="name every missing file")
    parser.add_argument(
        "--years",
        type=int,
        nargs="+",
        help=f"default {FIRST_YEAR}..current, plus the {FORMULARIO_CATALOGO} catalogue",
    )
    parser.add_argument(
        "--kind",
        nargs="+",
        choices=KINDS,
        help="only these families (default: all of them)",
    )
    args = parser.parse_args()

    years = args.years or list(range(FIRST_YEAR, date.today().year + 1)) + [
        FORMULARIO_CATALOGO
    ]
    kinds = tuple(args.kind) if args.kind else KINDS
    if args.vigencia:
        import backfill_metadata

        return backfill_metadata.rebuild()
    if args.pending:
        return pending(years, kinds)
    if args.list:
        return listing(years, kinds)
    if args.unpack:
        return unpack(years)
    if args.publish:
        return publish(years, kinds)

    session = requests.Session()
    session.headers.update(HEADERS)

    rows: list[tuple] = []
    missing: dict[str, dict[str, str]] = {}
    failures = 0

    for year in years:
        for kind in kinds:
            if not publishes(kind, year):
                continue
            records: dict[str, dict] = {}
            try:
                if kind == "OFICIO" and oficio_branch(year) == "html":
                    # The same listing, kept whole: the `.doc` twin is recorded in
                    # the manifest but never downloaded.
                    records = oficio_html_records(session, year)
                    links = oficio_html_links(records)
                elif kind == "FORMULARIO":
                    # A formulario has to remember where it came from: the exact URL
                    # and the AT it belongs to (or `actual` for a plain form) cannot
                    # be derived from the source name later.
                    records = formulario_records(session, year)
                    links = {name: record["url"] for name, record in records.items()}
                else:
                    links = index_links(session, kind, year)
            except requests.HTTPError as exc:
                print(f"{year} {kind}: no index ({exc.response.status_code})", file=sys.stderr)
                continue
            except requests.RequestException as exc:
                print(f"{year} {kind}: {exc}", file=sys.stderr)
                continue

            folder = RAW / f"{year}-{kind}"
            absent = {
                name: url for name, url in links.items() if not has_source(kind, year, name)
            }
            missing[kind + str(year)] = absent

            if args.download and absent:
                label = f"{year}-{kind}"
                for done, (name, url) in enumerate(absent.items(), 1):
                    print(f"[{label}] {done}/{len(absent)} {name}", flush=True)
                    try:
                        download(session, url, folder / name)
                        if records:
                            write_source_record(folder / name, records[name])
                    except RuntimeError as exc:
                        failures += 1
                        print(f"  FAILED {exc}", file=sys.stderr)
                    time.sleep(0.5)

            still = [name for name in absent if not has_source(kind, year, name)]
            rows.append(
                (
                    year,
                    kind,
                    len(links),
                    len(links) - len(still),
                    already_processed(kind, year),
                    len(still),
                )
            )

    print()
    code = report(rows, missing, args.list_missing and not args.download)
    return 1 if failures or code else 0


if __name__ == "__main__":
    sys.exit(main())
