# Formula readings

Regulators publish many formulas, and some tables, as images. MinerU leaves part of them unread and
misreads others (issue #142), so the readings are kept here. `kbase regulation-formulas` and
`kbase basel-formulas` use them first (`kbase.harvest.readings`); MinerU only sees an image that
has none, typically a new one.

| File | What | Key |
|---|---|---|
| `eu.yaml` | consolidated EU regulations | SHA-256 of the image: images are numbered by position, so a name moves |
| `uk.yaml` | PRA Rulebook | SHA-256 of the image |
| `us.yaml` | Federal Register: 2026 Basel III proposal, subparts E and F; 2013 rule, Table 1 to § __.131 (12 CFR 217.131); 2020 SA-CCR rule, delta of a CDO tranche (12 CFR 217.132) | graphic number (`ep27mr26.120.png`) |
| `basel.yaml` | Basel Framework chapters | image name (`MAR21_20220101_54.svg`) |

An entry holds `latex` (one formula, no `$`) or `text` (Markdown: a table, prose, a diagram as a list), and
may hold a `warning`, which readers see next to the formula. **Formulas are transcribed as
printed**, slips included; the warning says what the print has wrong or lost.

`basel.yaml` also has `notes`: footnotes and FAQs in which bis.org publishes blanks where the
formulas were, in the page and in the PDF. They are filled from the Committee's original
publication, named in `source` with its PDF page (`d457faq`: d457 with its FAQs, `d368`, `ccrfaq`:
the SA-CCR FAQs of March 2018). MAR21.94 FAQ1 and MAR21.99 FAQ2 stay blank: no publication with their
formulas was found.

## How they were read (2026-12-28)

Two Claude models each transcribed every image without seeing the other's work: the EU and UK images
as harvested, the US graphics from the Federal Register PDF of 2026-03-27 on govinfo.gov, the Basel
formulas on the rendered chapter PDFs (robots.txt forbids the images themselves). The two were compared by script,
fonts and spacing aside. For the formulas they differed on two points: a bracket on a cropped image (it has
a warning), and the case of one index in LEV30.16. The 53 US readings whose layout differed were settled by a third
reading; the readers had put the same numbers, except in the haircut table (`ep27mr26.139`), where one had
filled only the first column of the rows that hold for all columns.
Every formula parses in KaTeX. The three
second trees of the UK credit risk mitigation part (Appendix 1) were read once only. So were the two halves of
Table 1 to § __.131 (`er11oc13.028` and `.029`, 78 FR 62213 and 62214) and the
CDO tranche delta (`er24ja20.032`, 85 FR 4424). No human has checked any of it: check a formula against the text before
using it in a capital calculation.

## Adding one

`kbase check-sources` lists the formulas still unread. Look at the image, add the entry, then run
`kbase regulation-formulas --apply-only` (or `kbase basel-formulas`) after a harvest, and ingest. When bis.org
changes a note, `basel-formulas` lists it under `notes_not_found`: correct or remove its fill.
