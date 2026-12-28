"""`kbase` CLI: `ingest`, `check-sources`, `reindex`, `backfill-sections`, `stats`, `verify`,
`search`, `eval`, `harvest` (WP04 §10, WP05 §10, WP13, WP18, issue #92)."""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

import yaml
from corelib.config import get_settings, repo_root
from corelib.db import session_scope
from corelib.errors import AppError
from pydantic import ValidationError as PydanticValidationError

from kbase.config import IngestionConfig, load_kbase_config
from kbase.evaluation import evaluate, load_queries
from kbase.harvest.basel import (
    apply_formulas,
    chapters_needing_pdf,
    chapters_with_formulas,
    fetch_chapter_pdfs,
    harvest_basel,
)
from kbase.harvest.http import PoliteClient
from kbase.harvest.readings import load_readings
from kbase.harvest.regulation import (
    apply_image_formulas,
    convert_images,
    harvest_regulation,
    load_catalog,
    pending_images,
)
from kbase.harvest.runner import HarvestSettings, harvest
from kbase.harvest.schemas import HarvestProfile
from kbase.ingestion import completeness, ops, sources
from kbase.ingestion import reindex as reindex_mod
from kbase.ingestion.backfill import backfill_section_texts
from kbase.ingestion.chunking import Chunker, SectionChunker, StructuralChunker
from kbase.ingestion.parsers.base import Parser
from kbase.ingestion.parsers.markdown import MarkdownParser
from kbase.ingestion.parsers.pdf import PdfParser
from kbase.ingestion.pipeline import ingest as run_ingest
from kbase.retrieval.factory import build_embedder, build_retriever
from kbase.retrieval.query import RetrievalFilters, RetrievalQuery
from kbase.schemas import (
    COLLECTIONS,
    JURISDICTIONS,
    ChunkPolicy,
    IncompleteDocument,
    IngestionRequest,
)


def _failed(command: str, failures: list[str]) -> int:
    """Exit code of a command, with what failed as the last line of its output: the monthly
    refresh quotes that line in its comment, and a report ends with a brace."""
    if not failures:
        return 0
    shown = "; ".join(failures[:5]) + (f"; {len(failures) - 5} more" * (len(failures) > 5))
    sys.stdout.flush()
    print(f"{command} failed: {shown}", file=sys.stderr)
    return 1


def _build_parsers(config: IngestionConfig) -> list[Parser]:
    root = repo_root()
    return [
        MarkdownParser(),
        PdfParser(
            mineru=root / config.mineru_binary,
            adapter=root / config.mineru_adapter,
            cache_dir=root / config.mineru_cache_dir,
            timeout_s=config.pdf_timeout_s,
        ),
    ]


def _build_chunker(strategy: str) -> Chunker:
    return SectionChunker() if strategy == "section" else StructuralChunker()


def _cmd_ingest(args: argparse.Namespace) -> int:
    settings = get_settings()
    config = load_kbase_config()
    request = IngestionRequest(
        source=args.source,
        target=args.target,
        force_reparse=args.force_reparse,
        dry_run=args.dry_run,
    )
    policy = ChunkPolicy(
        strategy="section" if config.chunking.strategy == "section" else "structural",
        min_tokens=config.chunking.min_tokens,
        target_tokens=config.chunking.target_tokens,
        max_tokens=config.chunking.max_tokens,
        overlap_tokens=config.chunking.overlap_tokens,
        keep_equation_with_context=config.chunking.keep_equation_with_context,
        never_split_within=config.chunking.never_split_within,
    )
    embedder = build_embedder(config.embeddings)
    try:
        report = run_ingest(
            request,
            documents_dir=settings.paths.documents_dir,
            parsers=_build_parsers(config.ingestion),
            chunker=_build_chunker(config.chunking.strategy),
            embedder=embedder,
            policy=policy,
            max_file_size_bytes=config.ingestion.max_file_size_mb * 1024 * 1024,
            parse_timeout_s=config.ingestion.parse_timeout_s,
            pdf_max_file_size_bytes=config.ingestion.pdf_max_file_size_mb * 1024 * 1024,
            pdf_timeout_s=config.ingestion.pdf_timeout_s,
            require_page=config.provenance.require_page,
            require_section=config.provenance.require_section,
            drop_section_patterns=config.curation.drop_sections,
            contextual_embeddings=config.embeddings.contextual,
        )
    except AppError as exc:
        return _failed("ingest", [f"{exc.code}: {exc.message}"])
    print(report.model_dump_json(indent=2))
    code = _failed("ingest", [e.message for e in report.errors])
    return code if report.status == "failed" else 0


def _cmd_check_sources(args: argparse.Namespace) -> int:
    documents_dir = get_settings().paths.documents_dir
    targets = args.target or sorted(
        str(p) for p in (repo_root() / "documents").glob("manifest-regulation*.yaml")
    )
    checked = 0
    incomplete: list[IncompleteDocument] = []
    missing_files: list[str] = []
    try:
        for target in targets:
            for item in sources.resolve(Path(target), documents_dir):
                path = Path(item.resolved_path)
                if not path.is_file():
                    missing_files.append(item.meta.doc_key)
                    continue
                issues = completeness.check_file(path, item.source)
                checked += issues is not None
                if issues:
                    incomplete.append(IncompleteDocument(doc_key=item.meta.doc_key, issues=issues))
    except AppError as exc:
        print(f"check-sources failed: {exc.code}: {exc.message}")
        return 2
    if args.summary:
        kinds: Counter[str] = Counter()
        for document in incomplete:
            for issue in document.issues:
                kinds[issue.kind] += issue.count
        detail = ", ".join(f"{kind} {count}" for kind, count in sorted(kinds.items()))
        print(
            f"{len(incomplete)} incomplete of {checked} checked" + (f" ({detail})" * bool(detail))
        )
        if missing_files:
            print(f"files not found: {', '.join(missing_files)}")
    else:
        report = {
            "checked": checked,
            "missing_files": missing_files,
            "incomplete": [d.model_dump(mode="json", exclude_none=True) for d in incomplete],
        }
        print(json.dumps(report, indent=2, ensure_ascii=False))
    return 1 if incomplete or missing_files else 0


def _cmd_reindex(args: argparse.Namespace) -> int:
    config = load_kbase_config()
    embedder = build_embedder(config.embeddings)
    try:
        with session_scope() as session:
            count = reindex_mod.reindex(
                session,
                model_name=args.model,
                embedder=embedder,
                replace=args.replace,
                contextual=config.embeddings.contextual,
            )
    except AppError as exc:
        print(f"reindex failed: {exc.code}: {exc.message}")
        return 1
    print(f"reindexed {count} chunk(s) with model={args.model}")
    return 0


def _cmd_backfill_sections(args: argparse.Namespace) -> int:
    get_settings()
    config = load_kbase_config()
    parsers = _build_parsers(config.ingestion)
    markdown = next(p for p in parsers if isinstance(p, MarkdownParser))
    pdf = next((p for p in parsers if isinstance(p, PdfParser)), None)
    report = backfill_section_texts(
        markdown=markdown, pdf=pdf, doc_keys=args.doc_key, dry_run=args.dry_run
    )
    print(report.model_dump_json(indent=2))
    return 0 if not report.failures else 1


def _cmd_eval(args: argparse.Namespace) -> int:
    queries = load_queries(repo_root() / args.queries)
    try:
        report = evaluate(
            build_retriever(load_kbase_config()),
            queries,
            args.label,
            details=args.details,
            collections=args.collection,
            jurisdictions=args.jurisdiction,
        )
    except AppError as exc:
        print(f"eval failed: {exc.code}: {exc.message}")
        return 1
    output = report.model_dump_json(indent=2)
    if args.output:
        (repo_root() / args.output).write_text(output + "\n", encoding="utf-8")
    print(output)
    return 0


def _cmd_delete(args: argparse.Namespace) -> int:
    with session_scope() as session:
        deleted = ops.delete_documents(session, args.doc_key)
    missing = sorted(set(args.doc_key) - set(deleted))
    print(f"deleted {len(deleted)} document(s): {', '.join(deleted) or '-'}")
    if missing:
        print(f"not found: {', '.join(missing)}")
    return 0 if not missing else 1


def _cmd_stats(_args: argparse.Namespace) -> int:
    with session_scope() as session:
        report = ops.stats(session)
    print(report.model_dump_json(indent=2))
    return 0


def _cmd_usage(args: argparse.Namespace) -> int:
    from corelib.time import utc_now

    from kbase import usage

    since = usage.since_days(args.days, utc_now())
    transcripts = [Path(p).expanduser() for p in args.transcripts]
    transcripts += [usage.claude_project_dir(Path(p)) for p in args.project]
    with session_scope() as session:
        if transcripts:
            report = usage.load_transcripts(
                transcripts, since=since, known_arxiv=usage.known_arxiv_ids(session)
            )
            if args.caller:
                report.calls = [c for c in report.calls if c.caller == args.caller]
        else:
            report = usage.UsageReport(
                calls=usage.load_server_calls(session, since=since, caller=args.caller),
                sources=["obs.tool_invocations"],
            )
    if not args.all_tools:
        report.calls = [c for c in report.calls if c.tool == "kb.search"]
    if args.json:
        print(report.model_dump_json(indent=2))
    else:
        print(usage.render(report, hits=args.hits))
    return 0


def _cmd_verify(_args: argparse.Namespace) -> int:
    config = load_kbase_config()
    with session_scope() as session:
        report = ops.verify(
            session,
            expected_dim=config.embeddings.dim,
            model_name=config.embeddings.model_name,
            model_version=config.embeddings.model_version,
            require_section=config.provenance.require_section,
            injection_allowlist=config.verify.injection_allowlist,
        )
    print(report.model_dump_json(indent=2))
    # Text that addresses the model is a warning to read, not a defect: `ops.VerificationReport`.
    warnings = {"injection_suspects", "injection_allowlisted"}
    found = {k: v for k, v in report.model_dump(exclude={"dimension_ok", *warnings}).items() if v}
    if not report.dimension_ok:
        found["dimension_ok"] = False
    return _failed("verify", [f"{k}: {v}" for k, v in found.items()])


def _cmd_search(args: argparse.Namespace) -> int:
    config = load_kbase_config()
    retriever = build_retriever(config)
    query = RetrievalQuery(
        text=args.query,
        k=args.k or config.retrieval.default_k,
        filters=RetrievalFilters(collections=args.collection, jurisdictions=args.jurisdiction),
        strategy=args.strategy,
        rerank=not args.no_rerank,
    )
    try:
        result = retriever.retrieve(query)
    except AppError as exc:
        print(f"search failed: {exc.code}: {exc.message}")
        return 1
    print(result.model_dump_json(indent=2))
    return 0


def _cmd_harvest(args: argparse.Namespace) -> int:
    root = repo_root()
    config = load_kbase_config().harvest
    profile_path = Path(args.profile)
    if not profile_path.is_absolute():
        profile_path = root / profile_path
    try:
        profile = HarvestProfile.model_validate(
            yaml.safe_load(profile_path.read_text(encoding="utf-8"))
        )
    except (OSError, yaml.YAMLError, PydanticValidationError) as exc:
        print(f"harvest failed: invalid profile {profile_path}: {exc}")
        return 1
    # A profile may write its own manifest (another collection); every generated manifest
    # still counts as known, so no paper lands in two of them.
    manifest = root / (profile.manifest or config.manifest)
    known = dict.fromkeys(
        (manifest, root / config.manifest, *(root / m for m in config.known_manifests))
    )
    settings = HarvestSettings(
        documents_dir=get_settings().paths.documents_dir,
        manifest=manifest,
        known_manifests=tuple(known),
        collection=profile.collection,
        max_equation_chars=config.max_equation_chars,
        html_dir=config.html_dir,
        md_dir=config.md_dir,
        page_size=config.page_size,
        min_text_chars=config.min_text_chars,
    )
    client = PoliteClient(
        user_agent=config.user_agent,
        min_interval_s=config.min_interval_s,
        max_attempts=config.max_attempts,
        timeout_s=config.timeout_s,
    )
    try:
        report = harvest(
            profile, client=client, settings=settings, max_new=args.max_new, dry_run=args.dry_run
        )
    except AppError as exc:
        print(f"harvest failed: {exc.code}: {exc.message}")
        return 1
    print(report.model_dump_json(indent=2, exclude={"papers"} if args.summary else None))
    return 0 if report.failed == 0 or report.converted > 0 else 1


def _cmd_harvest_basel(args: argparse.Namespace) -> int:
    config = load_kbase_config().basel
    client = PoliteClient(
        user_agent=config.user_agent,
        min_interval_s=config.min_interval_s,
        max_attempts=config.max_attempts,
        timeout_s=config.timeout_s,
    )
    try:
        report = harvest_basel(
            client,
            seed_url=config.seed_url,
            standards=args.standard or ([] if args.chapter else ["MAR", "CRE", "CAP"]),
            chapters=args.chapter or [],
            documents_dir=get_settings().paths.documents_dir,
            html_dir=config.html_dir,
            md_dir=config.md_dir,
            manifest=repo_root() / config.manifest,
            dry_run=args.dry_run,
        )
    except AppError as exc:
        print(f"harvest-basel failed: {exc.code}: {exc.message}")
        return 1
    print(report.model_dump_json(indent=2))
    return _failed("harvest-basel", [f"{k}: {v}" for k, v in report.failed.items()])


def _cmd_harvest_regulation(args: argparse.Namespace) -> int:
    config = load_kbase_config().regulation_harvest
    client = PoliteClient(
        user_agent=config.user_agent,
        min_interval_s=config.min_interval_s,
        max_attempts=config.max_attempts,
        timeout_s=config.timeout_s,
    )
    try:
        report = harvest_regulation(
            client,
            load_catalog(repo_root() / args.catalog),
            documents_dir=get_settings().paths.documents_dir,
            root_dir=config.root_dir,
            manifest_dir=repo_root() / config.manifest_dir,
            only=args.only,
            dry_run=args.dry_run,
        )
    except AppError as exc:
        print(f"harvest-regulation failed: {exc.code}: {exc.message}")
        return 1
    print(report.model_dump_json(indent=2))
    return _failed("harvest-regulation", [f"{k}: {v}" for k, v in report.failed.items()])


def _cmd_regulation_formulas(args: argparse.Namespace) -> int:
    config = load_kbase_config()
    root = get_settings().paths.documents_dir / config.regulation_harvest.root_dir
    summary: dict[str, dict[str, int]] = {}
    failures: list[str] = []
    for jurisdiction in args.jurisdiction or ["eu", "uk", "us"]:
        img_dir = root / jurisdiction / "img"
        readings = load_readings(jurisdiction)
        pending = pending_images(img_dir, readings)
        try:
            if pending and not args.apply_only:
                convert_images(
                    pending,
                    mineru=repo_root() / config.ingestion.mineru_binary,
                    timeout_s=config.ingestion.pdf_timeout_s,
                )
        except AppError as exc:
            # The harvest wrote placeholders again: the formulas already read must go back
            # in, or `kbase ingest` would replace good texts by texts without formulas.
            failures.append(f"{jurisdiction}: {exc.message}")
        placed = total = 0
        for md_path in sorted((root / jurisdiction / "md").glob("*.md")):
            original = md_path.read_text("utf-8")
            text, n_placed, n_total = apply_image_formulas(original, img_dir, readings)
            if text != original:
                md_path.write_text(text, encoding="utf-8")
            placed += n_placed
            total += n_total
        summary[jurisdiction] = {
            "images_converted": 0 if args.apply_only else len(pending),
            "placed": placed,
            "placeholders": total,
        }
    print(json.dumps(summary, indent=2))
    return _failed("regulation-formulas", failures)


def _cmd_basel_formulas(args: argparse.Namespace) -> int:
    kbase_config = load_kbase_config()
    config = kbase_config.basel
    documents_dir = get_settings().paths.documents_dir
    codes = args.chapter or chapters_with_formulas(documents_dir, config.md_dir)
    readings = load_readings("basel")
    client = PoliteClient(
        user_agent=config.user_agent,
        min_interval_s=config.min_interval_s,
        max_attempts=config.max_attempts,
        timeout_s=config.timeout_s,
    )
    report = fetch_chapter_pdfs(
        client,
        documents_dir=documents_dir,
        html_dir=config.html_dir,
        pdf_dir=config.pdf_dir,
        codes=chapters_needing_pdf(documents_dir, config.md_dir, codes, readings),
    )
    report.chapters_with_formulas = codes
    if not args.fetch_only:
        pdf_parser = next(
            p for p in _build_parsers(kbase_config.ingestion) if isinstance(p, PdfParser)
        )
        apply_formulas(
            documents_dir=documents_dir,
            html_dir=config.html_dir,
            md_dir=config.md_dir,
            pdf_dir=config.pdf_dir,
            codes=codes,
            to_markdown=pdf_parser.to_markdown,
            report=report,
            readings=readings,
        )
    print(report.model_dump_json(indent=2))
    return _failed("basel-formulas", [f"{k}: {v}" for k, v in report.failed.items()])


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="kbase")
    subparsers = parser.add_subparsers(dest="command", required=True)

    ingest_parser = subparsers.add_parser("ingest", help="Ingest documents into the kbase")
    ingest_parser.add_argument("--source", choices=["manifest", "path"], default="manifest")
    ingest_parser.add_argument("--target", required=True, help="manifest.yaml or file path")
    ingest_parser.add_argument("--force-reparse", action="store_true")
    ingest_parser.add_argument("--dry-run", action="store_true")
    ingest_parser.set_defaults(func=_cmd_ingest)

    check_parser = subparsers.add_parser(
        "check-sources",
        help="Compare harvested texts with their sources: lost formulas, lists, annexes",
        description=(
            "Reads files only, no database. Exits 1 when a document lacks something of its "
            "source. `ingest` makes the same check and stores its result."
        ),
    )
    check_parser.add_argument(
        "--target", action="append", help="Manifest (repeatable; default: every regulation one)"
    )
    check_parser.add_argument("--summary", action="store_true", help="Counts only")
    check_parser.set_defaults(func=_cmd_check_sources)

    reindex_parser = subparsers.add_parser("reindex", help="Re-embed existing chunks")
    reindex_parser.add_argument("--model", required=True)
    reindex_parser.add_argument(
        "--replace", action="store_true", help="Drop other models' vectors once done"
    )
    reindex_parser.set_defaults(func=_cmd_reindex)

    backfill_parser = subparsers.add_parser(
        "backfill-sections",
        help="Store the section texts kb.get_section reads for documents ingested without them",
        description=(
            "Parses each source again and stores its section texts when the parse is the "
            "stored one (same file hash, parser version, section tree and equations); "
            "chunks and embeddings are left as they are. A document that fails a check is "
            "reported: re-ingest it with --force-reparse."
        ),
    )
    backfill_parser.add_argument("--doc-key", action="append", help="Only these (repeatable)")
    backfill_parser.add_argument("--dry-run", action="store_true", help="Check, write nothing")
    backfill_parser.set_defaults(func=_cmd_backfill_sections)

    delete_parser = subparsers.add_parser(
        "delete", help="Remove documents and all their chunks, embeddings and equations"
    )
    delete_parser.add_argument("--doc-key", action="append", required=True)
    delete_parser.set_defaults(func=_cmd_delete)

    stats_parser = subparsers.add_parser("stats", help="Print corpus counters")
    stats_parser.set_defaults(func=_cmd_stats)

    usage_parser = subparsers.add_parser(
        "usage",
        help="What agents searched in the kbase and whether they found it",
        description=(
            "Without --project/--transcripts: the kb calls the MCP server logged "
            "(arguments, caller and hits are kept since 2026-11-15). With them: the calls "
            "read from Claude Code transcripts, with what the agent did next (web searches, "
            "documents opened) and the arXiv papers it cited that the base lacks."
        ),
    )
    usage_parser.add_argument("--days", type=float, help="Only the last N days")
    usage_parser.add_argument("--caller", help="Only this caller (project directory name)")
    usage_parser.add_argument(
        "--project",
        action="append",
        default=[],
        help="Read the Claude Code transcripts of sessions opened in this directory (repeatable)",
    )
    usage_parser.add_argument(
        "--transcripts",
        action="append",
        default=[],
        help="Transcript file or directory (.jsonl, repeatable)",
    )
    usage_parser.add_argument("--hits", type=int, default=3, help="Hits shown per search")
    usage_parser.add_argument(
        "--all-tools", action="store_true", help="Every kb.* call, not only searches"
    )
    usage_parser.add_argument("--json", action="store_true")
    usage_parser.set_defaults(func=_cmd_usage)

    verify_parser = subparsers.add_parser(
        "verify",
        help="Check provenance and consistency",
        description=(
            "Exits 1 on a defect of the base. `injection_suspects` lists chunks whose text "
            "addresses the model that reads it (prompt injection): a warning, exit 0."
        ),
    )
    verify_parser.set_defaults(func=_cmd_verify)

    search_parser = subparsers.add_parser("search", help="Hybrid retrieval over the kbase")
    search_parser.add_argument("query", help="Free-text query")
    search_parser.add_argument("--k", type=int, default=None)
    search_parser.add_argument(
        "--strategy", choices=["hybrid", "vector", "lexical"], default="hybrid"
    )
    search_parser.add_argument("--no-rerank", action="store_true")
    search_parser.add_argument(
        "--collection", action="append", choices=COLLECTIONS, help="Repeatable; default: all"
    )
    search_parser.add_argument(
        "--jurisdiction",
        action="append",
        choices=JURISDICTIONS,
        help="Regulatory results from these only (repeatable; WP21)",
    )
    search_parser.set_defaults(func=_cmd_search)

    eval_parser = subparsers.add_parser("eval", help="Measure search on the reference queries")
    eval_parser.add_argument("--queries", default="benchmarks/retrieval/queries.yaml")
    eval_parser.add_argument("--label", required=True)
    eval_parser.add_argument("--output", help="JSON report, relative to the repo root")
    eval_parser.add_argument("--details", action="store_true", help="Per-query ranks in the report")
    eval_parser.add_argument(
        "--collection",
        action="append",
        choices=COLLECTIONS,
        help="Search only these (repeatable); default: each query's own, else all (WP20 §8)",
    )
    eval_parser.add_argument(
        "--jurisdiction",
        action="append",
        choices=JURISDICTIONS,
        help="Regulatory results from these only (repeatable); default: each query's own",
    )
    eval_parser.set_defaults(func=_cmd_eval)

    basel_parser = subparsers.add_parser(
        "harvest-basel",
        help="Fetch Basel Framework chapters (bis.org) into Markdown and a manifest (WP20)",
    )
    basel_parser.add_argument(
        "--standard", action="append", help="MAR, CRE, CAP… (repeatable; default MAR CRE CAP)"
    )
    basel_parser.add_argument("--chapter", action="append", help="MAR21… (repeatable)")
    basel_parser.add_argument("--dry-run", action="store_true", help="List the chapters only")
    basel_parser.set_defaults(func=_cmd_harvest_basel)

    regulation_parser = subparsers.add_parser(
        "harvest-regulation",
        help="Fetch EU, UK and US rules from a catalogue into Markdown and manifests (WP21)",
    )
    regulation_parser.add_argument(
        "--catalog", required=True, help="configs/harvest/regulation-*.yaml, from the repo root"
    )
    regulation_parser.add_argument("--only", action="append", help="doc_key (repeatable)")
    regulation_parser.add_argument("--dry-run", action="store_true", help="List the documents")
    regulation_parser.set_defaults(func=_cmd_harvest_regulation)

    reg_formulas_parser = subparsers.add_parser(
        "regulation-formulas",
        help="Read formula images of harvested rules (EU, UK, US) through MinerU into LaTeX (WP21)",
    )
    reg_formulas_parser.add_argument(
        "--jurisdiction", action="append", choices=JURISDICTIONS, help="Default: eu, uk, us"
    )
    reg_formulas_parser.add_argument(
        "--apply-only", action="store_true", help="Use the existing LaTeX sidecars, run no MinerU"
    )
    reg_formulas_parser.set_defaults(func=_cmd_regulation_formulas)

    formulas_parser = subparsers.add_parser(
        "basel-formulas",
        help="Fill Basel chapter formulas from their PDFs through MinerU (WP20 step 5b)",
    )
    formulas_parser.add_argument("--chapter", action="append", help="MAR21… (default: all)")
    formulas_parser.add_argument(
        "--fetch-only", action="store_true", help="Download the PDFs, run no MinerU"
    )
    formulas_parser.set_defaults(func=_cmd_basel_formulas)

    harvest_parser = subparsers.add_parser(
        "harvest", help="Fetch arXiv papers into Markdown and a manifest for `ingest`"
    )
    harvest_parser.add_argument("--profile", required=True, help="configs/harvest/<name>.yaml")
    harvest_parser.add_argument("--max-new", type=int, default=None, help="Cap on new papers")
    harvest_parser.add_argument(
        "--dry-run", action="store_true", help="Query arXiv only: no HTML fetch, no file written"
    )
    harvest_parser.add_argument("--summary", action="store_true", help="Omit per-paper results")
    harvest_parser.set_defaults(func=_cmd_harvest)

    return parser


def main(argv: list[str] | None = None) -> None:
    parser = _build_arg_parser()
    args = parser.parse_args(argv if argv is not None else sys.argv[1:])
    sys.exit(args.func(args))
