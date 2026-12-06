"""Command-line entry point: init-db, discover, run, stats (PRD section 8)."""

import argparse
import json
import os
import sqlite3
import sys
from datetime import date
from pathlib import Path

import anthropic
import httpx

from sg_law_cookies import db
from sg_law_cookies.config import Settings, load_settings
from sg_law_cookies.llm import AnthropicBackend, OllamaBackend
from sg_law_cookies.models import SourceRegistryEntry
from sg_law_cookies.pipeline import PipelineError, run_source
from sg_law_cookies.sitegen import build_site
from sg_law_cookies.zeeker import ZeekerClient, item_type_for


def _cmd_init_db(args: argparse.Namespace, settings: Settings) -> int:
    db.init_db(settings.db_path)
    print(f"initialised {settings.db_path}")
    return 0


def _cmd_discover(args: argparse.Namespace, settings: Settings) -> int:
    """Diff the Zeeker catalogue against the source registry (PRD section 3.2).

    New tables are added inactive with a suggested pipeline; activation is a
    deliberate registry edit. Licence labels are refreshed on every run.
    """
    conn = db.init_db(settings.db_path)
    client = ZeekerClient(base_url=settings.zeeker_base_url)
    known = {(e.zeeker_db, e.table): e for e in db.list_registry(conn)}
    new_count = 0
    for entry in client.discover_catalogue():
        key = (entry.database, entry.table)
        if key in known:
            db.upsert_registry_entry(
                conn, known[key].model_copy(update={"license": entry.license})
            )
        else:
            new_entry = SourceRegistryEntry(
                zeeker_db=entry.database,
                table=entry.table,
                pipeline=item_type_for(entry.table),
                license=entry.license,
                active=False,
            )
            db.upsert_registry_entry(conn, new_entry)
            new_count += 1
            print(
                f"NEW: {entry.database}/{entry.table} "
                f"(license: {entry.license}, suggested pipeline: {new_entry.pipeline}) "
                "— inactive until reviewed"
            )
    print(f"registry: {len(db.list_registry(conn))} tables, {new_count} new")
    return 0


def _set_active(args: argparse.Namespace, settings: Settings, active: bool) -> int:
    """Flip the registry active flag for one <database>/<table> source."""
    zeeker_db, _, table = args.source.partition("/")
    if not zeeker_db or not table:
        print(
            f"error: source must be '<database>/<table>', got {args.source!r}",
            file=sys.stderr,
        )
        return 1
    conn = db.init_db(settings.db_path)
    entry = next(
        (
            e
            for e in db.list_registry(conn)
            if e.zeeker_db == zeeker_db and e.table == table
        ),
        None,
    )
    if entry is None:
        print(
            f"error: no registry entry for {args.source}; "
            "run 'cookies discover' first",
            file=sys.stderr,
        )
        return 1
    db.upsert_registry_entry(conn, entry.model_copy(update={"active": active}))
    state = "active" if active else "inactive"
    print(
        f"{args.source}: {state} "
        f"(pipeline: {entry.pipeline}, license: {entry.license})"
    )
    return 0


def _cmd_activate(args: argparse.Namespace, settings: Settings) -> int:
    return _set_active(args, settings, active=True)


def _cmd_deactivate(args: argparse.Namespace, settings: Settings) -> int:
    return _set_active(args, settings, active=False)


def _build_llm(settings: Settings, pipeline: str = "news") -> AnthropicBackend | OllamaBackend | None:
    """Build an LLMBackend appropriate for the given pipeline.

    When dual_ollama is enabled and a judgment-specific host/model is
    configured, the judgment pipeline uses that backend; everything else
    falls back to the default ollama host/model.
    """
    if settings.llm_backend == "ollama":
        if settings.dual_ollama and pipeline == "judgment" and settings.judgment_ollama_host:
            return OllamaBackend(
                model=settings.judgment_ollama_model or settings.ollama_model,
                host=settings.judgment_ollama_host,
            )
        return OllamaBackend(model=settings.ollama_model, host=settings.ollama_host)
    if settings.llm_backend != "anthropic":
        print(f"error: unknown COOKIES_LLM_BACKEND {settings.llm_backend!r}", file=sys.stderr)
        return None
    if not settings.anthropic_api_key:
        print(
            "error: ANTHROPIC_API_KEY is required unless --dry-run "
            "(or set COOKIES_LLM_BACKEND=ollama)",
            file=sys.stderr,
        )
        return None
    return AnthropicBackend(
        anthropic.Anthropic(api_key=settings.anthropic_api_key), model=settings.model
    )


def _cmd_run(args: argparse.Namespace, settings: Settings) -> int:
    conn = db.init_db(settings.db_path)
    zeeker_client = ZeekerClient(base_url=settings.zeeker_base_url)
    llm = None
    if not args.dry_run:
        # Determine pipeline type from source to choose the right LLM backend
        zeeker_db, _, table = args.source.partition("/")
        pipeline = item_type_for(table)
        llm = _build_llm(settings, pipeline=pipeline)
        if llm is None:
            return 1

    with httpx.Client(timeout=30.0) as folio_client:
        try:
            result = run_source(
                conn,
                zeeker_client,
                llm,
                folio_client,
                source=args.source,
                limit=args.limit,
                dry_run=args.dry_run,
                model=settings.model,
                auto_approve_news=settings.auto_approve_news,
            )
        except PipelineError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1

    if args.dry_run:
        for item in result.dry_run_items:
            print(f"would process: {item.title} ({item.source_url})")
        print(f"{len(result.dry_run_items)} items pending for {args.source}")
    else:
        print(
            f"{args.source}: processed {result.processed} items, "
            f"{len(result.cookies)} cookies, watermark={result.watermark}"
        )
    return 0


def _cmd_approve_news(args: argparse.Namespace, settings: Settings) -> int:
    from sg_law_cookies.news_approval import (
        NewsApprovalError, apply_pending_news, open_news_db, plan_pending_news,
    )

    try:
        if args.apply:
            if not settings.auto_approve_news:
                raise NewsApprovalError("COOKIES_AUTO_APPROVE_NEWS must be enabled")
            if not args.backup or not args.expected_plan:
                raise NewsApprovalError("--apply requires --backup and --expected-plan")
            result = apply_pending_news(settings.db_path, Path(args.backup),
                                        json.loads(Path(args.expected_plan).read_text()))
        else:
            conn = open_news_db(settings.db_path)
            try:
                result = plan_pending_news(conn).report()
                result["action"] = "dry-run"
                result["auto_approve_news_enabled"] = settings.auto_approve_news
            finally:
                conn.close()
        print(json.dumps(result, sort_keys=True))
        return 0
    except (NewsApprovalError, OSError, ValueError, TypeError, KeyError, sqlite3.Error) as exc:
        print(f"news approval failed: {exc}", file=sys.stderr)
        return 1


def _cmd_stats(args: argparse.Namespace, settings: Settings) -> int:
    conn = db.init_db(settings.db_path)
    day = date.fromisoformat(args.date) if args.date else date.today()
    stats = db.compute_daily_stats(conn, day)
    db.save_daily_stats(conn, stats)
    print(stats.model_dump_json(indent=2))
    return 0


def _cmd_backfill_areas(args: argparse.Namespace, settings: Settings) -> int:
    from sg_law_cookies.backfill import backfill_areas

    conn = db.init_db(settings.db_path)
    llm = _build_llm(settings, pipeline="news")
    if llm is None:
        return 1

    def _progress(i, total, cookie, old, new):
        shown = "FAILED" if new is None else (new or ["(none)"])
        print(f"[{i + 1}/{total}] {old or ['General']} -> {shown}  {cookie.headline[:60]}")

    report = backfill_areas(
        conn,
        llm,
        only_general=args.only_general,
        news_only=args.news_only,
        dry_run=args.dry_run,
        progress=_progress,
    )

    verb = "would change" if args.dry_run else "changed"
    print(
        f"\n{report.considered}/{report.total} considered; {verb} {report.changed} "
        f"(+{report.now_tagged} newly tagged, -{report.now_empty} now empty, "
        f"{report.failed} failed)"
    )
    if not args.dry_run and report.changed:
        for day_iso in db.list_cookie_dates(conn):
            db.save_daily_stats(conn, db.compute_daily_stats(conn, date.fromisoformat(day_iso)))
        print(f"recomputed daily stats for {len(db.list_cookie_dates(conn))} days")
    return 0


def _cmd_build(args: argparse.Namespace, settings: Settings) -> int:
    conn = db.init_db(settings.db_path)
    report = build_site(conn, Path(args.out), args.base_url)
    for warning in report.warnings:
        print(f"warning: {warning}", file=sys.stderr)
    print(f"built {report.pages} pages ({len(report.dates)} days) -> {args.out}")
    return 0


def _cmd_migrate_schema(args: argparse.Namespace, settings: Settings) -> int:
    from sg_law_cookies.migration import migrate_copy
    import json
    report = migrate_copy(Path(args.source), Path(args.out))
    print(json.dumps(report, indent=2))
    return 0


def _cmd_restore(args: argparse.Namespace, settings: Settings) -> int:
    from sg_law_cookies.backup import BackupError, restore_db

    try:
        result = restore_db(settings.db_path)
    except BackupError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(
        f"{'already matches' if result.unchanged else 'restored'} s3://{result.bucket}/{result.key} "
        f"({result.size_bytes:,} bytes) -> {result.db_path}"
    )
    return 0


def _cmd_export_public(args: argparse.Namespace, settings: Settings) -> int:
    from sg_law_cookies.public_export import ExportError, export_public_db

    db_path = Path(args.db) if args.db else settings.db_path
    out_path = Path(args.out)
    try:
        result = export_public_db(
            db_path,
            out_path,
            upload=args.upload,
            bucket=args.bucket,
        )
    except ExportError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(
        f"exported {result.cookies} cookies, {result.judgments} judgments, "
        f"{result.judgment_issues} judgment issues, "
        f"{result.unresolved_terms} unresolved terms "
        f"({result.size_bytes:,} bytes) -> {result.db_path}"
    )
    if result.s3_key:
        print(f"uploaded -> s3://{result.s3_bucket}/{result.s3_key}")
    return 0


def _cmd_backup(args: argparse.Namespace, settings: Settings) -> int:
    from sg_law_cookies.backup import BackupError, backup_db

    try:
        result = backup_db(settings.db_path)
    except BackupError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(
        f"backed up {settings.db_path} ({result.size_bytes:,} bytes) -> "
        f"s3://{result.bucket}/{result.dated_key} (+ latest.db)"
    )
    return 0


def _cmd_re_enrich(args: argparse.Namespace, settings: Settings) -> int:
    from sg_law_cookies.re_enrich import re_enrich

    conn = db.init_db(settings.db_path)
    llm = _build_llm(settings, pipeline="news")
    if llm is None:
        return 1

    def _progress(i, total, cookie, status, detail):
        print(f"[{i + 1}/{total}] {status:10s}  {cookie.headline[:60]}  {detail}")

    with httpx.Client(timeout=30.0) as folio_client:
        report = re_enrich(
            conn,
            llm,
            folio_client,
            dry_run=args.dry_run,
            limit=args.limit,
            progress=_progress,
        )

    verb = "would change" if args.dry_run else "changed"
    print(
        f"\n{report.considered}/{report.total} considered; "
        f"{verb} {report.changed} "
        f"({report.re_extracted} re-extracted, {report.failed} failed, "
        f"{report.skipped_clean} already clean, "
        f"{report.skipped_no_source} no source)"
    )
    if not args.dry_run and report.changed:
        for day_iso in db.list_cookie_dates(conn):
            db.save_daily_stats(conn, db.compute_daily_stats(conn, date.fromisoformat(day_iso)))
        print(f"recomputed daily stats for {len(db.list_cookie_dates(conn))} days")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="cookies", description="SG Law Cookies pipeline")
    sub = parser.add_subparsers(dest="command", required=True)

    init_p = sub.add_parser("init-db", help="create the SQLite database")
    init_p.set_defaults(func=_cmd_init_db)

    migration_p = sub.add_parser("migrate-schema", help="Structural migration to a new private copy; never replaces a live DB")
    migration_p.add_argument("--source", required=True)
    migration_p.add_argument("--out", required=True)
    migration_p.set_defaults(func=_cmd_migrate_schema)


    discover_p = sub.add_parser(
        "discover", help="diff the Zeeker catalogue against the source registry"
    )
    discover_p.set_defaults(func=_cmd_discover)

    activate_p = sub.add_parser(
        "activate", help="activate a registry source for processing"
    )
    activate_p.add_argument(
        "source", help="Zeeker source as <database>/<table>, e.g. zeeker-judgements/judgments"
    )
    activate_p.set_defaults(func=_cmd_activate)

    deactivate_p = sub.add_parser(
        "deactivate", help="deactivate a registry source (run will refuse it)"
    )
    deactivate_p.add_argument("source", help="Zeeker source as <database>/<table>")
    deactivate_p.set_defaults(func=_cmd_deactivate)

    run_p = sub.add_parser("run", help="fetch and process new rows for one source")
    run_p.add_argument(
        "--source",
        required=True,
        help="Zeeker source as <database>/<table>, e.g. sglawwatch/headlines",
    )
    run_p.add_argument("--limit", type=int, default=100)
    run_p.add_argument(
        "--dry-run",
        action="store_true",
        help="list pending items without LLM calls or writes",
    )
    run_p.set_defaults(func=_cmd_run)

    approve_p = sub.add_parser("approve-news", help="review/apply a news-only backlog plan; default read-only")
    mode = approve_p.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--dry-run", action="store_true")
    approve_p.add_argument("--expected-plan", help="JSON from an earlier dry-run (required for apply)")
    approve_p.add_argument("--backup", help="new private SQLite backup path (required for apply)")
    approve_p.set_defaults(func=_cmd_approve_news)

    stats_p = sub.add_parser("stats", help="compute and store daily stats")
    stats_p.add_argument("--date", help="YYYY-MM-DD (default: today)")
    stats_p.set_defaults(func=_cmd_stats)

    backfill_p = sub.add_parser(
        "backfill-areas",
        help="re-tag existing cookies' areas of law with the closed-vocabulary classifier",
    )
    backfill_p.add_argument(
        "--only-general",
        action="store_true",
        help="only re-tag cookies that currently have no area (render as General)",
    )
    backfill_p.add_argument(
        "--news-only",
        action="store_true",
        help="only re-tag cookies with a news source (skip judgments)",
    )
    backfill_p.add_argument(
        "--dry-run", action="store_true", help="show changes without writing them"
    )
    backfill_p.set_defaults(func=_cmd_backfill_areas)

    re_enrich_p = sub.add_parser(
        "re-enrich",
        help="re-extract and re-resolve FOLIO tags for cookies with garbage tags",
    )
    re_enrich_p.add_argument(
        "--dry-run", action="store_true", help="show changes without writing them"
    )
    re_enrich_p.add_argument(
        "--limit", type=int, default=None, help="max cookies to process (default: all)"
    )
    re_enrich_p.set_defaults(func=_cmd_re_enrich)

    build_p = sub.add_parser("build", help="render the static site")
    build_p.add_argument("--out", default="./dist", help="output directory (default ./dist)")
    build_p.add_argument(
        "--base-url",
        default=os.environ.get("COOKIES_BASE_URL", "https://cookies.zeeker.sg"),
        help="canonical site base URL (default $COOKIES_BASE_URL or https://cookies.zeeker.sg)",
    )
    build_p.set_defaults(func=_cmd_build)

    backup_p = sub.add_parser(
        "backup", help="snapshot the database and upload to S3 (env: S3_BUCKET, AWS keys)"
    )
    backup_p.set_defaults(func=_cmd_backup)

    restore_p = sub.add_parser(
        "restore",
        help="download the canonical DB from S3, replacing the local one (env: S3_BUCKET, AWS keys)",
    )
    restore_p.set_defaults(func=_cmd_restore)

    export_p = sub.add_parser(
        "export-public",
        help=(
            "derive the public cookies dataset for data.zeeker.sg "
            "(env: S3_BUCKET, AWS keys when --upload)"
        ),
    )
    export_p.add_argument(
        "--db",
        help="source DB path (default: the configured cookies DB)",
    )
    export_p.add_argument(
        "--out",
        default="./export/sg-law-cookies.db",
        help="where to write the export DB (default ./export/sg-law-cookies.db)",
    )
    export_p.add_argument(
        "--upload",
        action="store_true",
        help="upload the export to S3 latest/sg-law-cookies.db (publishes to data.zeeker.sg)",
    )
    export_p.add_argument(
        "--bucket",
        help="override the S3 bucket (default $S3_BUCKET)",
    )
    export_p.set_defaults(func=_cmd_export_public)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    settings = load_settings()
    return args.func(args, settings)


if __name__ == "__main__":
    raise SystemExit(main())
