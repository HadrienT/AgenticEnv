# Closed-form oracles: literature survey

A survey of published closed forms, degenerate cases and reference values for every product
and model in quant-modeling. It was run on 2026-12-05 from a quant-modeling session and moved
here on 2026-12-08, because its output is mainly a list of documents to ingest.

- [report.md](report.md): the synthesis. It lists about 250 references by area, with priority,
  access and what each unlocks, the identities to test and where they belong, ready-made
  reference values with their caveats, and the areas with no published oracle.
- [notes/](notes/): the per-area research notes the report was built from, plus
  `link_verification.md` (Crossref, arXiv and Open Library checks of the citations).

## Ingestion

The references not already in the kbase are split across two manifests:

| Manifest | Content |
|---|---|
| [`manifest-quant-oracles.yaml`](../../manifest-quant-oracles.yaml) | Open copies downloaded on 2026-12-08, stored in `/srv/knowledge/documents/oracles/` |
| [`manifest-quant-oracles-manual.yaml`](../../manifest-quant-oracles-manual.yaml) | Paywalled references, and references with no open copy found, still to obtain by hand |

Both manifests have the same layout and write to the same `oracles/` folder. A PDF dropped at
the path an entry gives is picked up the next time that manifest is ingested.

The report leaves out two references that are not ingestible documents: the QuantLib test
suite (source code, read on GitHub) and Rubinstein's "Somewhere over the rainbow" (Risk, 1991),
for which no link and no verified issue were found. Six OpenGamma quantitative research notes
stand in for the report's single "OpenGamma notes" entry.
