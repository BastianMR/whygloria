---
type: "Reference"
title: "Agent notes"
description: "Commands and rules for working on this repository with an AI agent."
tags: []
---

# Agent notes

## Commands

```bash
python scripts/sii_pdfs.py --check      # mirror integrity, expect missing = 0
python scripts/sii_pdfs.py --download   # fetch only what is missing
python scripts/sii_pdfs.py --unpack     # extract the zip-only circulares
python scripts/sii_pdfs.py --pending    # sources without a concept, expect 0
python scripts/pdf_to_md.py             # convert pending; needs docling-serve on 127.0.0.1:5001
python scripts/sii_pdfs.py --publish    # move converted sources into PDF_<TYPE>/
python scripts/check_okf.py             # expect 0 problems (reports metadata gaps separately)
python scripts/check_duplicates.py      # expect 0 exact duplicate groups
python scripts/sii_pdfs.py --vigencia   # rebuild status_vigencia + relaciones.json
python scripts/series.py --report       # rebuild series/utm.csv from the corpus
python scripts/navigation.py            # rebuild navigation/ indexes from frontmatter
python scripts/legal_norms.py           # rebuild navigation/legal-norms.* from BCN Linked Open Data
python scripts/backfill_metadata.py     # one-shot: rebuild frontmatter (body, PDF header fallback)
```

## Rules

- `MD_*` is generated. Fix the script or the conversion, never the markdown.
- Match a source to its concept by document number, never by filename.
- Write UTF-8 without BOM and quote YAML frontmatter values.
- The corpus is append-only: never delete a source or a concept.
- Counts in prose are stale by design; ask the scripts for the real state.
- Tax metadata comes from `scripts/metadata.py` over the body; the enums live in
  `scripts/tax_vocab.json`. Do not add a field by hand-editing concepts.
- A missing `materia` or `fecha` is a source gap, not a bug: report it, never
  invent a value.
