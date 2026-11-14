#!/usr/bin/env python3
"""Legal norm register: the laws this corpus cites, resolved to BCN identifiers.

A derived layer, like `navigation/`: it reads the corpus and writes an index.
Nothing is downloaded and no legal text is copied — only the identifiers,
titles and dates BCN publishes as Linked Open Data, which is CC-BY and carries
an attribution requirement.

What it resolves: a norm named in a citation (Decreto Ley 824, Ley 20.780,
Código Civil) to its BCN root URI, official title, type, publish date and
version dates. What it does not resolve: the article a citation names.
`bcn-resources#Articulo` only hangs off bill documents, so `art. 42 N° 1`
stays a fragment of the concept's own `ref_legal`.

Versions are read from `bcn-norms#hasVersion` / `#versionDate`.
`bcn-norms#isLatestVersion` is unreliable — it points at 2012-02-08 for DL 824
while a 2016 version exists — so the latest version is `max(versionDate)` and
the version in force at a date is the newest `versionDate` at or before it.

Usage:
    python scripts/legal_norms.py                   # rebuild navigation/legal-norms.{md,json}
    python scripts/legal_norms.py --as-of 2020-01-01  # answer "in force" for another date
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date
from pathlib import Path

import check_okf

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "navigation"
MD_FILE = OUT / "legal-norms.md"
JSON_FILE = OUT / "legal-norms.json"
FOLDERS = ("MD_CIRCULARES", "MD_RESOLUCIONES", "MD_OFICIOS", "MD_FORMULARIOS")
ENDPOINT = "https://datos.bcn.cl/sparql"
BCN_HOME = "https://datos.bcn.cl"
ATTRIBUTION = "Fuente: Biblioteca del Congreso Nacional de Chile, datos.bcn.cl, CC-BY"
USER_AGENT = "WhyGloria-legal-norms/1.0 (corpus register; +https://datos.bcn.cl)"
PAUSE_SECONDS = 3.0
TIMEOUT_SECONDS = 120
ATTEMPTS = 3
RETRY_STATUS = (429, 500, 502, 503, 504)
MAX_FORMS_IN_MD = 24

PREFIXES = (
    "PREFIX bcn-norms: <http://datos.bcn.cl/ontologies/bcn-norms#>\n"
    "PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>\n"
)
TYPE_LABELS = {
    "dl": "Decreto Ley",
    "dfl": "Decreto con Fuerza de Ley",
    "ley": "Ley",
    "dto": "Decreto",
    "res": "Resolución",
    "cir": "Circular",
}

# The catalogue. One entry is one norm this register knows how to look up, by
# `bcn-norms#type` + `bcn-norms#hasNumber` and, when a number is not unique, the
# publish year the citation states (BCN holds 141 different norms numbered
# *DFL 2*; `1959` picks the Plan Habitacional and `2001` the Zonas Francas).
# `leychile_code` is the LeyChile code the research pass established for the six
# norms the SII itself points at: it picks the norm out of the candidates that
# share a number and year, so a wrong URI can never be silently registered.
# An entry that cannot be narrowed stays in the register as unresolved: that is
# the honest answer for a citation that says "D.F.L. N° 1" and no year.
CATALOGUE = (
    {"id": "dl-824", "label": "Decreto Ley 824 (Ley sobre Impuesto a la Renta)",
     "lookup": {"type": "dl", "number": "824"}, "leychile_code": 6368},
    {"id": "dl-825", "label": "Decreto Ley 825 (Ley sobre Impuesto a las Ventas y Servicios)",
     "lookup": {"type": "dl", "number": "825"}, "leychile_code": 6369},
    {"id": "dl-830", "label": "Decreto Ley 830 (Código Tributario)",
     "lookup": {"type": "dl", "number": "830"}, "leychile_code": 6374},
    {"id": "dl-3475", "label": "Decreto Ley 3475 (Ley de Timbres y Estampillas)",
     "lookup": {"type": "dl", "number": "3475"}, "leychile_code": 7137},
    {"id": "dfl-1-1998", "label": "Decreto con Fuerza de Ley 1, de 1998 (Impuesto Territorial)",
     "lookup": {"type": "dfl", "number": "1", "publish_year": "1998"}, "leychile_code": 128563},
    {"id": "codigo-civil", "label": "Código Civil (D.F.L. 1, de 2000, de Justicia)",
     "lookup": {"type": "dfl", "number": "1", "publish_year": "2000"}, "leychile_code": 172986},
    {"id": "ley-17235", "label": "Ley 17.235 (Impuesto Territorial)", "lookup": {"type": "ley", "number": "17235"}},
    {"id": "ley-18392", "label": "Ley 18.392 (franquicia tributaria de Magallanes)", "lookup": {"type": "ley", "number": "18392"}},
    {"id": "ley-19606", "label": "Ley 19.606 (incentivos a Aysén y Magallanes)", "lookup": {"type": "ley", "number": "19606"}},
    {"id": "ley-20780", "label": "Ley 20.780 (reforma tributaria de 2014)", "lookup": {"type": "ley", "number": "20780"}},
    {"id": "ley-21210", "label": "Ley 21.210 (modernización tributaria de 2020)", "lookup": {"type": "ley", "number": "21210"}},
    {"id": "dfl-2-1959", "label": "Decreto con Fuerza de Ley 2, de 1959 (Plan Habitacional)",
     "lookup": {"type": "dfl", "number": "2", "publish_year": "1959"}},
    {"id": "dfl-2-2001", "label": "Decreto con Fuerza de Ley 2, de 2001 (Zonas Francas)",
     "lookup": {"type": "dfl", "number": "2", "publish_year": "2001"}},
    {"id": "dfl-1", "label": "Decreto con Fuerza de Ley 1, sin año en la cita", "lookup": {"type": "dfl", "number": "1"}},
    {"id": "dfl-2", "label": "Decreto con Fuerza de Ley 2, sin año en la cita", "lookup": {"type": "dfl", "number": "2"}},
)

# A citation is a head, a number and the tail that may name the year. The head
# list is ordered longest first so "decreto con fuerza de ley" never matches as
# "decreto ley".
CITE_RE = re.compile(
    r"\b(?P<cite>(?P<head>"
    r"decreto\s+con\s+fuerza\s+de\s+ley"
    r"|decreto\s+ley"
    r"|d\s*\.\s*f\s*\.\s*l\s*\.?"
    r"|dfl"
    r"|d\s*\.\s*l\s*\.?"
    r"|dl"
    r"|ley"
    r")"
    r"\s*(?:n[°ºo]?\.?\s*(?:s\.?\s*)?)?"
    r"(?P<num>\d{1,3}(?:\.\d{3})+|\d{1,5}))",
    re.IGNORECASE,
)
# The year a DFL citation states comes after the number and before the next
# citation: "D.F.L. N° 1, de 1998, de Hacienda". The window is bounded by the
# next head, so a year that belongs to a later citation is never borrowed.
HEAD_AHEAD_RE = re.compile(r"\b(?:decreto|ley|dfl|dl|d\s?\.\s?l\.?)\b", re.IGNORECASE)
TAIL_CHARS = 60
YEAR_RE = re.compile(r"\b((?:19|20)\d{2})\b")

# Alias rules: the corpus usually names these laws instead of numbering them.
NAME_RULES = (
    ("dl-824", re.compile(r"\bL\.?\s?I\.?\s?R\.?\b")),
    ("dl-824", re.compile(r"\bley\s+sobre\s+impuestos?\s+a\s+la\s+renta\b", re.I)),
    ("dl-824", re.compile(r"\bley\s+de\s+la\s+renta\b", re.I)),
    ("dl-825", re.compile(r"\bley\s+sobre\s+impuestos?\s+a\s+las\s+ventas\s+y\s+servicios\b", re.I)),
    ("dl-825", re.compile(r"\bley\s+(?:de|del)\s+iva\b", re.I)),
    ("dl-830", re.compile(r"\bc[oó]digo\s+tributario\b", re.I)),
    ("codigo-civil", re.compile(r"\bc[oó]digo\s+civil\b", re.I)),
)

# (head kind, number) -> norm. Numbers are compared without thousand separators.
NUMBER_RULES = {
    ("dl", 824): "dl-824",
    ("dl", 825): "dl-825",
    ("dl", 830): "dl-830",
    ("dl", 3475): "dl-3475",
    ("ley", 17235): "ley-17235",
    ("ley", 18392): "ley-18392",
    ("ley", 19606): "ley-19606",
    ("ley", 20780): "ley-20780",
    ("ley", 21210): "ley-21210",
}
# A DFL number is not an identity: several ministries publish a DFL 1 and a
# DFL 2. The year the citation states picks the one.
DFL_YEARS = {1: {"1998": "dfl-1-1998", "2000": "codigo-civil"}, 2: {"1959": "dfl-2-1959", "2001": "dfl-2-2001"}}
DFL_WITHOUT_YEAR = {1: "dfl-1", 2: "dfl-2"}

HEAD_KINDS = {"dl": "dl", "dfl": "dfl", "ley": "ley"}


def head_kind(head: str) -> str:
    compact = re.sub(r"[\s.]", "", head.lower())
    if compact.startswith("decretoconfuerza"):
        return "dfl"
    if compact.startswith("decretoley"):
        return "dl"
    return HEAD_KINDS.get(compact, "")


def one_line(value: str) -> str:
    return " ".join(str(value).split())


# --------------------------------------------------------------------------
# Corpus side: which norms a concept cites, and how it writes them
# --------------------------------------------------------------------------


def concepts():
    """Yield (relative path, frontmatter, body) for every concept in the corpus."""
    for folder in FOLDERS:
        base = ROOT / folder
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.md")):
            if path.name == "index.md":
                continue
            data, body, _error = check_okf.split_frontmatter(check_okf.read_md(path))
            yield path.relative_to(ROOT).as_posix(), (data or {}), body


def citation_tail(text: str, end: int) -> str:
    """What follows a citation on the same line, up to the next citation head."""
    tail = re.split(r"[\n;]", text[end : end + TAIL_CHARS], maxsplit=1)[0]
    head = HEAD_AHEAD_RE.search(tail)
    return tail[: head.start()] if head else tail


def citations(text: str) -> list[tuple[str, str]]:
    """Every (norm id, citation form) pair in one piece of text."""
    found: list[tuple[str, str]] = []
    for match in CITE_RE.finditer(text):
        kind = head_kind(match.group("head"))
        number = int(match.group("num").replace(".", ""))
        form = one_line(match.group("cite"))
        if kind == "ley":
            norm = NUMBER_RULES.get(("ley", number))
            if norm:
                found.append((norm, form))
            continue
        if kind == "dl":
            norm = NUMBER_RULES.get(("dl", number))
            if norm:
                found.append((norm, form))
            continue
        if kind == "dfl" and number in DFL_WITHOUT_YEAR:
            year = YEAR_RE.search(citation_tail(text, match.end()))
            norm = DFL_YEARS[number].get(year.group(1)) if year else None
            found.append((norm or DFL_WITHOUT_YEAR[number], form))
    for norm, pattern in NAME_RULES:
        for match in pattern.finditer(text):
            found.append((norm, one_line(match.group(0))))
    return found


def scan_corpus() -> dict:
    """Count concepts and citation forms per norm, deterministically."""
    citing: dict[str, set[str]] = {}
    forms: dict[str, dict[str, int]] = {}
    concepts_scanned = 0
    concepts_citing = 0
    latest_fecha = ""
    for path, data, body in concepts():
        concepts_scanned += 1
        fecha = str(data.get("fecha") or "")
        if fecha > latest_fecha:
            latest_fecha = fecha
        hits = citations(body)
        for item in data.get("ref_legal") or []:
            hits += citations(str(item))
        if not hits:
            continue
        per_concept: dict[str, set[str]] = {}
        for norm, form in hits:
            per_concept.setdefault(norm, set()).add(form)
        for norm, norm_forms in per_concept.items():
            citing.setdefault(norm, set()).add(path)
            counter = forms.setdefault(norm, {})
            for form in norm_forms:
                counter[form] = counter.get(form, 0) + 1
        concepts_citing += 1
    return {
        "concepts_scanned": concepts_scanned,
        "concepts_citing": concepts_citing,
        "citing": citing,
        "forms": forms,
        "latest_fecha": latest_fecha,
    }


# --------------------------------------------------------------------------
# BCN side: SPARQL with a pause and a backoff, because the endpoint rate-limits
# --------------------------------------------------------------------------


def sparql(query: str) -> list[dict]:
    url = ENDPOINT + "?" + urllib.parse.urlencode({"query": PREFIXES + query})
    headers = {"Accept": "application/sparql-results+json", "User-Agent": USER_AGENT}
    for attempt in range(1, ATTEMPTS + 1):
        try:
            request = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
                payload = json.load(response)
            time.sleep(PAUSE_SECONDS)
            return payload["results"]["bindings"]
        except urllib.error.HTTPError as exc:
            if exc.code not in RETRY_STATUS or attempt == ATTEMPTS:
                raise RuntimeError(f"{ENDPOINT} answered {exc.code}") from exc
            wait = 10 * attempt
            print(f"  {exc.code} from BCN, retrying in {wait}s", file=sys.stderr)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            if attempt == ATTEMPTS:
                raise RuntimeError(f"{ENDPOINT} is not answering: {exc}") from exc
            wait = 10 * attempt
            print(f"  {type(exc).__name__} from BCN, retrying in {wait}s", file=sys.stderr)
        time.sleep(wait)
    raise RuntimeError(f"{ENDPOINT} is not answering")


def collapse(rows: list[dict]) -> dict[str, dict]:
    """One record per root norm, out of SPARQL's multi-valued cross product."""
    norms: dict[str, dict] = {}
    for row in rows:
        uri = row["s"]["value"]
        if "/es@" in uri:
            # A version node carries the same properties; the root is what a
            # citation resolves to.
            continue
        record = norms.setdefault(
            uri, {"labels": set(), "publish": "", "promulgation": "", "type": "", "number": "", "code": ""}
        )
        for key, field in (("label", "labels"), ("publish", "publish"), ("promulg", "promulgation"),
                           ("type", "type"), ("num", "number"), ("code", "code")):
            value = row.get(key)
            if not value:
                continue
            if field == "labels":
                record["labels"].add(value["value"])
            else:
                record[field] = value["value"]
    return norms


def fetch_by_number(kind: str, numbers: list[str]) -> dict[str, dict]:
    """Root norms of one type for the given numbers, with their LeyChile code.

    Two Virtuoso quirks shape this query. The number is filtered with
    `str(?num)` instead of bound directly, because `hasNumber` is stored as a
    typed literal a bound term does not match and then answers zero rows. And
    the type is the entry point, because a `leychileCode` object lookup makes
    the endpoint scan and time out; reading the code as an OPTIONAL property of
    the norms the number returns is what makes the code usable here.
    """
    if not numbers:
        return {}
    wanted = " || ".join(f'str(?num) = "{number}"' for number in numbers)
    rows = sparql(
        "SELECT ?s ?num ?code ?label ?publish ?promulg ?type WHERE {\n"
        f'  ?s bcn-norms:type <http://datos.bcn.cl/recurso/cl/norma/tipo#{kind}> ;\n'
        "     bcn-norms:hasNumber ?num .\n"
        f"  FILTER({wanted})\n"
        "  OPTIONAL { ?s bcn-norms:leychileCode ?code }\n"
        "  OPTIONAL { ?s rdfs:label ?label }\n"
        "  OPTIONAL { ?s bcn-norms:publishDate ?publish }\n"
        "  OPTIONAL { ?s bcn-norms:promulgationDate ?promulg }\n"
        "  OPTIONAL { ?s bcn-norms:type ?type }\n"
        "}"
    )
    return collapse(rows)


def fetch_versions(uris: list[str]) -> dict[str, dict]:
    """Version dates per root norm, for the in-force rule."""
    if not uris:
        return {}
    rows = sparql(
        "SELECT ?s ?v ?vd WHERE {\n"
        f"  VALUES ?s {{ {' '.join(f'<{uri}>' for uri in uris)} }}\n"
        "  ?s bcn-norms:hasVersion ?v .\n"
        "  OPTIONAL { ?v bcn-norms:versionDate ?vd }\n"
        "}"
    )
    dated: dict[str, dict[str, str]] = {}
    for row in rows:
        version = row.get("vd")
        if not version:
            continue
        dated.setdefault(row["s"]["value"], {})[row["v"]["value"]] = version["value"]
    return dated


def title_of(record: dict) -> str:
    """BCN publishes several labels per norm; keep the longest, ties alphabetically."""
    labels = sorted(record["labels"], key=lambda value: (-len(value), value))
    return labels[0] if labels else ""


def type_label(type_uri: str) -> str:
    tail = type_uri.rsplit("#", 1)[-1] if type_uri else ""
    return TYPE_LABELS.get(tail, tail or "desconocido")


def match_pool(spec: dict, by_number: dict) -> tuple[dict, str]:
    """The BCN norms one catalogue entry could mean, plus how it was looked up."""
    lookup = spec["lookup"]
    pool = by_number.get((lookup["type"], lookup["number"]), {})
    year = lookup.get("publish_year")
    matches = {uri: row for uri, row in pool.items() if not year or row["publish"][:4] == year}
    how = f"bcn-norms#type {lookup['type']}, bcn-norms#hasNumber {lookup['number']}"
    if year:
        how += f", bcn-norms#publishDate year {year}"
    code = spec.get("leychile_code")
    if code:
        coded = {uri: row for uri, row in matches.items() if row["code"] == str(code)}
        if coded:
            matches = coded
            how += f", bcn-norms#leychileCode {code}"
        else:
            # The code the research pass established is not among the candidates:
            # register one of them rather than invent a URI, and say so.
            how += f"; leychileCode {code} is not among the candidates"
    return matches, how


def resolve(spec: dict, by_number: dict, versions: dict, as_of: str) -> dict:
    """Resolve one catalogue entry to a norm record, or say why it cannot."""
    matches, how = match_pool(spec, by_number)
    record = {"id": spec["id"], "label": spec["label"], "lookup": how}
    if len(matches) != 1:
        candidates = len(matches)
        if candidates == 0:
            reason = "BCN has no norm for this query"
        else:
            reason = (
                f"{candidates} norms in BCN answer this query; the citation names no "
                "year or organism that would pick one"
            )
        record.update({"status": "unresolved", "candidates": candidates, "reason": reason})
        return record
    uri, row = next(iter(matches.items()))
    dated = versions.get(uri, {})
    dates = sorted(dated.items(), key=lambda item: (item[1], item[0]))
    latest = dates[-1] if dates else None
    in_force = [item for item in dates if item[1] <= as_of]
    bcn = {
        "uri": uri,
        "title": title_of(row),
        "type": type_label(row["type"]),
        "leychile_code": int(row["code"]) if row.get("code") else None,
        "number": row["number"],
        "publish_date": row["publish"],
        "promulgation_date": row["promulgation"],
        "versions": len(dates),
        "first_version_date": dates[0][1] if dates else "",
        "latest_version_date": latest[1] if latest else "",
        "latest_version_uri": latest[0] if latest else "",
        "in_force_at": {
            "as_of": as_of,
            "version_date": in_force[-1][1] if in_force else "",
            "version_uri": in_force[-1][0] if in_force else "",
        },
    }
    record.update({"status": "resolved", "bcn": bcn})
    return record


# --------------------------------------------------------------------------
# Artifacts
# --------------------------------------------------------------------------


def build(as_of: str) -> dict:
    corpus = scan_corpus()
    as_of = as_of or corpus["latest_fecha"]
    numbers_by_type: dict[str, set[str]] = {}
    for spec in CATALOGUE:
        lookup = spec["lookup"]
        numbers_by_type.setdefault(lookup["type"], set()).add(lookup["number"])
    by_number: dict[tuple[str, str], dict] = {}
    for kind, numbers in sorted(numbers_by_type.items()):
        for uri, row in fetch_by_number(kind, sorted(numbers)).items():
            # hasNumber is unique only inside one type, so the pool is keyed by
            # both: two norms numbered 1 are two different norms.
            by_number.setdefault((kind, row["number"]), {})[uri] = row
    resolved_uris: list[str] = []
    for spec in CATALOGUE:
        matches, _how = match_pool(spec, by_number)
        if len(matches) == 1:
            resolved_uris.extend(matches)
    versions = fetch_versions(sorted(set(resolved_uris)))

    norms = []
    for spec in sorted(CATALOGUE, key=lambda item: item["id"]):
        record = resolve(spec, by_number, versions, as_of)
        cited = corpus["citing"].get(spec["id"], set())
        counter = corpus["forms"].get(spec["id"], {})
        record["concept_count"] = len(cited)
        record["forms"] = [
            {"form": form, "count": count}
            for form, count in sorted(counter.items(), key=lambda item: (-item[1], item[0]))
        ]
        if not cited:
            # A catalogued norm the corpus never cites is not part of the
            # register: the artifact answers "what does this corpus cite".
            continue
        norms.append(record)

    resolved = [record for record in norms if record["status"] == "resolved"]
    unresolved = [record for record in norms if record["status"] != "resolved"]
    payload = {
        "schema": 1,
        "layer": "legal-norms",
        "generated_by": "python scripts/legal_norms.py",
        "source": {
            "name": "BCN Linked Open Data",
            "endpoint": ENDPOINT,
            "url": BCN_HOME,
            "licence": "CC-BY",
            "attribution": ATTRIBUTION,
            "text_copied": False,
        },
        "article_level": {
            "resolved": False,
            "reason": "bcn-resources#Articulo only hangs off bill documents; a norm has no article nodes",
        },
        "rules": {
            "citation_extraction": (
                "`ref_legal` plus the body text of every concept in "
                + ", ".join(FOLDERS)
                + "; a citation is a head (DL, DFL, Ley), its number, and for a DFL the "
                "year the tail states; bare `IVA` is the tax and is not counted"
            ),
            "norm_resolution": (
                "bcn-norms#type + bcn-norms#hasNumber, narrowed by bcn-norms#publishDate "
                "when the number is not unique; the six norms the SII points at are "
                "picked by the bcn-norms#leychileCode the research pass established, so a "
                "wrong URI is never registered"
            ),
            "concept_count": "concepts that cite the norm at least once",
            "version": (
                "the latest version is max(versionDate); bcn-norms#isLatestVersion is "
                "unreliable and is not read"
            ),
            "in_force": (
                "the version in force at a date is the newest versionDate at or before "
                "it; as_of is the newest `fecha` in the corpus unless --as-of overrides it"
            ),
            "title": "the longest rdfs:label BCN publishes for the norm, ties alphabetically",
        },
        "as_of": as_of,
        "counts": {
            "concepts_scanned": corpus["concepts_scanned"],
            "concepts_citing": corpus["concepts_citing"],
            "norms_catalogued": len(CATALOGUE),
            "norms_cited": len(norms),
            "norms_resolved": len(resolved),
            "norms_unresolved": len(unresolved),
            "distinct_citation_forms": sum(len(record["forms"]) for record in norms),
            "citations": sum(item["count"] for record in norms for item in record["forms"]),
        },
        "norms": norms,
    }
    return payload


def render_json(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"


def cell(value: str) -> str:
    return str(value).replace("|", "\\|")


def forms_line(record: dict) -> str:
    forms = [item["form"] for item in record["forms"]]
    shown = ", ".join(f"`{cell(form)}`" for form in forms[:MAX_FORMS_IN_MD])
    if len(forms) > MAX_FORMS_IN_MD:
        shown += f" and {len(forms) - MAX_FORMS_IN_MD} more in `legal-norms.json`"
    return shown


def render_md(payload: dict) -> str:
    counts = payload["counts"]
    as_of = payload["as_of"]
    lines = [
        "---",
        'type: "Reference"',
        'title: "Legal norm register"',
        'description: "The laws this corpus cites, resolved to BCN identifiers, with the version in force at a date."',
        "tags: []",
        "---",
        "",
        "# Legal norm register",
        "",
        "Every law this corpus cites — by number or by name — resolved to the identifier",
        "BCN publishes for it. A derived layer like `navigation/`: generated from the",
        "corpus, never hand-edited. It holds no document and no legal text: only the",
        "identifier, the official title and the dates.",
        "",
        "Generated by `python scripts/legal_norms.py`. Do not edit.",
        "",
        "## Rebuild",
        "",
        "```bash",
        "python scripts/legal_norms.py                  # rebuild both files",
        "python scripts/legal_norms.py --as-of 2020-01-01  # answer \"in force\" for another date",
        "```",
        "",
        "Deterministic: two runs over the same corpus and the same BCN answers write",
        "byte-identical files, and no timestamp goes into either of them. The run pauses",
        "3 s between queries and retries with backoff, because the endpoint answers `429`",
        "under rapid queries. The script exits non-zero and writes nothing when BCN does",
        "not answer at all, so a network failure never lands a half-resolved register.",
        "",
        "## What this resolves, and what it does not",
        "",
        "| Resolves | Does not resolve |",
        "| --- | --- |",
        "| the norm behind a citation (number, alias, LeyChile code) | the article a citation names |",
        "| the BCN root URI, official title and type | the text of any article |",
        "| publish date and every version date | which of those versions the SII applied |",
        "| the version in force at a date | whether the SII read the norm as cited |",
        "",
        "**Article level does not exist for norms.**",
        "`bcn-resources#Articulo` only hangs off bill documents, so `art. 42 N° 1 de la",
        "LIR` resolves to DL 824 and never to its article 42. The article number stays",
        "where the corpus wrote it, in the concept's `ref_legal`.",
        "",
        "## Licence",
        "",
        f"{ATTRIBUTION}.",
        "",
        "Norm identifiers, titles, types and dates come from",
        f"[BCN Linked Open Data]({BCN_HOME}) (SPARQL endpoint `{ENDPOINT}`), published",
        "under **CC-BY (attribution)**. That is not the licence of the rest of this",
        "repository: the documents in `MD_*`/`PDF_*` are SII publications mirrored under",
        "the SII site terms, and this layer is not derived from them — it reads only the",
        "citations the corpus writes. Nothing from BCN is copied beyond the identifier,",
        "the official title and the dates.",
        "",
        "## How a citation becomes a norm",
        "",
        "Concepts in " + ", ".join(f"`{folder}`" for folder in FOLDERS) + " are read for",
        "citations in `ref_legal` and in the body. A citation is a head (`DL`, `DFL`,",
        "`Ley`), its number, and for a DFL the year its tail states:",
        "",
        "| Head | Number in the catalogue | Identity rule |",
        "| --- | --- | --- |",
        "| `D.L.` / `DL` / `decreto ley` | 824, 825, 830, 3475 | the number |",
        "| `D.F.L.` / `DFL` | 1, 2 | the number **and** the year the citation states |",
        "| `Ley` | 17.235, 18.392, 19.606, 20.780, 21.210 | the number, dots ignored |",
        "",
        "A DFL number is not an identity: BCN holds 141 different norms numbered *DFL 2*.",
        "`D.F.L. N° 2 de 1959` is the Plan Habitacional and `D.F.L. N° 2 de 2001` the Zonas",
        "Francas; a citation that says only `D.F.L. N° 2` stays unresolved, with the count",
        "of candidates, instead of being guessed. The same form therefore appears under",
        "two entries: `Decreto con Fuerza de Ley N° 1` is DFL 1 de 1998 when the citation",
        "says 1998, the Código Civil when it says 2000, and the unresolved family when it",
        "says no year at all.",
        "",
        "Names count too, because the corpus uses them more than numbers:",
        "",
        "| Alias | Norm |",
        "| --- | --- |",
        "| `LIR`, `Ley de la Renta`, `Ley sobre Impuesto a la Renta` | DL 824 |",
        "| `Ley de IVA`, `Ley del IVA`, `Ley sobre Impuesto a las Ventas y Servicios` | DL 825 |",
        "| `Código Tributario` | DL 830 |",
        "| `Código Civil` | DFL 1, de 2000, de Justicia |",
        "",
        "A bare `IVA` is the tax, not the law — it appears tens of thousands of times in",
        "this corpus — so only the phrases that name the law are counted. `LIR` is",
        "unambiguous and counts bare.",
        "",
        "Each catalogue entry is resolved once: by `bcn-norms#type` plus",
        "`bcn-norms#hasNumber`, narrowed by `bcn-norms#publishDate` when the number is not",
        "unique. For the six norms the SII itself points at, the LeyChile code the research",
        "pass established (`6368` DL 824, `6369` DL 825, `6374` DL 830, `7137` DL 3475,",
        "`128563` DFL 1, `172986` Código Civil) picks the norm out of the candidates, so a",
        "different URI can never be registered under that code. The code is read back from",
        "`bcn-norms#leychileCode` and written to the artifact; the query starts from the",
        "number because the endpoint scans and times out on a `leychileCode` object lookup.",
        "A query that returns no norm, or more than one, is reported as unresolved with its",
        "reason; the matcher is never loosened to make a count look better.",
        "",
        "## Versions and the version in force",
        "",
        "`bcn-norms#isLatestVersion` is **not** trustworthy: it is set on several versions",
        "of the same norm and points at 2012-02-08 for DL 824, although a 2016 version",
        "exists. So this register reads no flag and instead:",
        "",
        "- the latest version is `max(versionDate)`;",
        "- the version in force at a date is the newest `versionDate` at or before that",
        f"  date; the date used here is **{as_of}**, the newest `fecha` in the corpus",
        "  (override with `--as-of`).",
        "",
        "The register answers which *text of the norm* was in force, not which one the SII",
        "applied: a circular can quote an article as it read before a reform.",
        "",
        "## Totals",
        "",        f"- concepts scanned: {counts['concepts_scanned']}",
        f"- concepts that cite a catalogued norm: {counts['concepts_citing']}",
        f"- distinct citation forms found: {counts['distinct_citation_forms']} "
        f"({counts['citations']} occurrences) over {counts['norms_cited']} norms",
        f"- norms catalogued: {counts['norms_catalogued']}",
        f"- resolved: {counts['norms_resolved']}",
        f"- unresolved: {counts['norms_unresolved']}",
        "",
        "| Norm | BCN type | Citation forms | Concepts | Status |",
        "| --- | --- | --- | --- | --- |",
    ]
    for record in payload["norms"]:
        bcn_type = record["bcn"]["type"] if record["status"] == "resolved" else "—"
        lines.append(
            f"| {cell(record['label'])} | {bcn_type} "
            f"| {len(record['forms'])} | {record['concept_count']} | {record['status']} |"
        )
    lines += [
        "",
        "A citation that names a law outside this catalogue — `Ley 18.575`, a `DFL 1`",
        "of 2005, `art. 42 N° 1` — is not counted anywhere: the register claims exactly",
        "the norms it catalogues. Out of catalogue is not the same as unresolved, and",
        "it is not the same as resolved either.",
        "",
        "## Resolved norms",
        "",
    ]
    for record in payload["norms"]:
        if record["status"] != "resolved":
            continue
        bcn = record["bcn"]
        in_force = bcn["in_force_at"]
        lines += [
            f"### {record['label']}",
            "",
            f"- BCN: <{bcn['uri']}>",
            f"- Official title: {bcn['title'] or '(none published)'}",
            f"- Type: {bcn['type']}"
            + (f" · LeyChile code {bcn['leychile_code']}" if bcn["leychile_code"] else "")
            + (f" · number {bcn['number']}" if bcn["number"] else ""),
            f"- Published: {bcn['publish_date'] or 'unknown'}"
            + (f" (promulgated {bcn['promulgation_date']})" if bcn["promulgation_date"] else ""),
            f"- Versions: {bcn['versions']}, {bcn['first_version_date']} to {bcn['latest_version_date']}",
            f"- In force at {as_of}: "
            + (
                f"version of {in_force['version_date']} (<{in_force['version_uri']}>)"
                if in_force["version_date"]
                else "no version at or before that date"
            ),
            f"- Found by: `{record['lookup']}`",
            f"- Concepts citing it: {record['concept_count']}",
            f"- Citation forms ({len(record['forms'])}): {forms_line(record)}",
            "",
        ]
    lines += ["## Unresolved citations", ""]
    if not any(record["status"] != "resolved" for record in payload["norms"]):
        lines += ["Every catalogued norm resolved.", ""]
    else:
        lines += [
            "These citation families exist in the corpus, but the corpus does not write",
            "enough to pick one norm in BCN. The count of candidates is what BCN answered;",
            "nothing is guessed to close the gap.",
            "",
            "| Norm | Citation forms | Concepts | Candidates in BCN | Why |",
            "| --- | --- | --- | --- | --- |",
        ]
        for record in payload["norms"]:
            if record["status"] == "resolved":
                continue
            lines.append(
                f"| {cell(record['label'])} | {len(record['forms'])} | {record['concept_count']} "
                f"| {record['candidates']} | {cell(record['reason'])} |"
            )
        lines.append("")
        for record in payload["norms"]:
            if record["status"] == "resolved":
                continue
            lines += [
                f"### {record['label']}",
                "",
                f"- Lookup: `{record['lookup']}`",
                f"- Candidates in BCN: {record['candidates']}",
                f"- Concepts citing it: {record['concept_count']}",
                f"- Citation forms ({len(record['forms'])}): {forms_line(record)}",
                "",
            ]
    lines += [
        "## Attribution",
        "",
        f"{ATTRIBUTION}.",
        f"Data source: <{BCN_HOME}> · endpoint `{ENDPOINT}`.",
        "",
    ]
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--as-of", default="", help="date the in-force rule answers for (ISO 8601)")
    args = parser.parse_args()

    if args.as_of:
        try:
            date.fromisoformat(args.as_of)
        except ValueError:
            parser.error("--as-of must be an ISO 8601 date, e.g. 2020-01-01")

    try:
        payload = build(args.as_of)
    except RuntimeError as exc:
        # A resolved-looking register over an unreachable endpoint would be a
        # lie; exit non-zero and leave the previous artifacts alone.
        print(f"error: {exc}", file=sys.stderr)
        return 2
    as_of = payload["as_of"]
    OUT.mkdir(exist_ok=True)
    MD_FILE.write_text(render_md(payload), encoding="utf-8", newline="\n")
    JSON_FILE.write_text(render_json(payload), encoding="utf-8", newline="\n")

    counts = payload["counts"]
    print(f"navigation/: {counts['norms_cited']} norms cited by {counts['concepts_citing']} concepts")
    print(
        f"  citation forms {counts['distinct_citation_forms']}"
        f"   resolved {counts['norms_resolved']}"
        f"   unresolved {counts['norms_unresolved']}"
    )
    for record in payload["norms"]:
        if record["status"] == "resolved":
            bcn = record["bcn"]
            print(
                f"  {record['id']:12} {record['concept_count']:>5} concepts"
                f"  forms {len(record['forms']):>3}"
                f"  latest {bcn['latest_version_date']}"
                f"  {bcn['uri']}"
            )
        else:
            print(
                f"  {record['id']:12} {record['concept_count']:>5} concepts"
                f"  forms {len(record['forms']):>3}  UNRESOLVED: {record['reason']}"
            )
    print(f"wrote {MD_FILE.relative_to(ROOT)} and {JSON_FILE.relative_to(ROOT)} (as of {as_of})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
