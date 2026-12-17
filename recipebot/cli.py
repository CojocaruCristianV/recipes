"""Command line entry point.

  python -m recipebot --url <link> [--dry-run]
  python -m recipebot --issue N [--dry-run]       (a shared link, a website edit or a re-read)
  python -m recipebot --all-queued [--dry-run]
  python -m recipebot --list-models
  python -m recipebot --probe <link>                (debug: raw Apify output to .probe/)
  python -m recipebot --migrate-init <links.txt>    (bulk import: build migration/manifest.json)
  python -m recipebot --migrate N [--spread] [--dry-run]  (bulk import: read up to N links of the list)
  python -m recipebot --migrate-report              (bulk import: counts and open entries)
  python -m recipebot --migrate-accept 297,1068     (bulk import: add chosen likely duplicates)
  python -m recipebot --migrate-drop 31,66          (bulk import: settle entries without importing)
"""
from __future__ import annotations

import argparse
import os
import sys

from . import config as config_mod
from .gemini import GeminiError
from .processor import STATUS_LABELS, Item, Processor, log, sanitize
from .store import PublishError

QUEUE_LABELS = ["queued", "retry", "processing"]


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="recipebot", description="Recipe link (Instagram, TikTok or a website) -> recipes.json")
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--url", help="Process a single link: Instagram, TikTok or a recipe website (no issue involved)")
    src.add_argument("--issue", type=int, help="Process one issue by number")
    src.add_argument("--all-queued", action="store_true",
                     help="Process all open owner issues labelled queued/retry/processing (and owner issues with no status label)")
    src.add_argument("--list-models", action="store_true",
                     help="Print the Gemini model IDs available to GEMINI_API_KEY and exit")
    src.add_argument("--probe", metavar="URL",
                     help="Debug: save the raw Apify output (post, comments, creator profile) to .probe/")
    src.add_argument("--migrate-init", metavar="FILE",
                     help="Bulk import: build migration/manifest.json from a list of links (one per line)")
    src.add_argument("--migrate", type=int, metavar="N",
                     help="Bulk import: read up to N pending links of migration/manifest.json, commit, stop")
    src.add_argument("--migrate-report", action="store_true",
                     help="Bulk import: print counts, checks and every open entry")
    src.add_argument("--migrate-accept", metavar="IDS",
                     help="Bulk import: add the likely duplicates with these numbers (e.g. 297,1068) "
                          "from their saved recipes to recipes.json and update the manifest; no fetching, "
                          "no Gemini. Writes the two files; commit them yourself")
    src.add_argument("--migrate-drop", metavar="IDS",
                     help="Bulk import: settle these entries without importing them (likely duplicate -> "
                          "duplicate, failed / not a recipe -> removed); writes the manifest; recipes.json "
                          "is not touched. --reason TEXT says why")
    src.add_argument("--reclassify", type=int, metavar="N",
                     help="Check again the cuisine of N recipes saved with a broad one (Asian, Fusion...) "
                          "with one small Gemini call each, and list the proposed changes; writes nothing "
                          "unless --apply is given")
    src.add_argument("--covers", type=int, metavar="N",
                     help="Photo covers: for N Instagram recipes without a photo, download the post's cover "
                          "photo, ask Gemini where the food is and crop around it; a preview in "
                          ".covers-preview/ unless --apply is given")
    p.add_argument("--recent", type=int, default=0, metavar="DAYS",
                   help="With --covers: only recipes added in the last DAYS days (after each processing run)")
    p.add_argument("--only", default="",
                   help="With --covers: only these post codes (comma separated), e.g. DOFwHOeDkrU,CrS0cKog-jo")
    p.add_argument("--apply", action="store_true",
                   help="With --reclassify: save the more specific cuisines to recipes.json (commit and push). "
                        "With --covers: commit the photos and recipes.json")
    p.add_argument("--reason", default="", help="With --migrate-drop: why the entries are dropped")
    p.add_argument("--spread", action="store_true",
                   help="With --migrate: take the links spread over the whole list (test batch)")
    p.add_argument("--dry-run", action="store_true", help="Print JSON; no commit, no issue changes (posts are still read with Apify and Gemini)")
    p.add_argument("--force", action="store_true", help="Reprocess even if the URL is already in recipes.json")
    p.add_argument("--config", help="Path to config.toml (default: repo root)")
    p.add_argument("--model", help="Gemini model for this run (overrides GEMINI_MODEL and config.toml)")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    cfg = config_mod.load(args.config)
    if args.model and args.model.strip():
        cfg["gemini"]["model"] = args.model.strip()
    if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
        try:
            sys.stdout.reconfigure(encoding="utf-8")
            sys.stderr.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass

    if args.probe:
        from .probe import probe

        try:
            return probe(args.probe, cfg)
        except Exception as e:  # noqa: BLE001
            log(status="error", error=sanitize(f"{type(e).__name__}: {e}"))
            return 1

    if args.covers is not None:
        from . import covers

        only = [c.strip() for c in args.only.split(",") if c.strip()] or None
        try:
            out = covers.run(cfg, args.covers, apply=args.apply, only=only, recent_days=args.recent)
        except PublishError as e:
            log(status="error", error=sanitize(e))
            return 3
        except Exception as e:  # noqa: BLE001
            log(status="error", error=sanitize(f"{type(e).__name__}: {e}"))
            return 1
        gh_out = os.environ.get("GITHUB_OUTPUT")
        if gh_out:
            with open(gh_out, "a", encoding="utf-8") as fh:
                fh.write(f"saved={out['saved']}\n")
        return 0 if out["checked"] or not out["stopped"] else 1

    if args.reclassify is not None:
        from . import reclassify

        try:
            out = reclassify.run(cfg, args.reclassify, apply=args.apply)
        except PublishError as e:
            log(status="error", error=sanitize(e))
            return 3
        except Exception as e:  # noqa: BLE001
            log(status="error", error=sanitize(f"{type(e).__name__}: {e}"))
            return 1
        gh_out = os.environ.get("GITHUB_OUTPUT")
        if gh_out:
            with open(gh_out, "a", encoding="utf-8") as fh:
                fh.write(f"saved={out['saved']}\n")
        return 0 if out["checked"] else 1

    if args.migrate_init or args.migrate is not None or args.migrate_report or args.migrate_accept or args.migrate_drop:
        from . import migrate, store

        try:
            if args.migrate_init:
                if migrate.MANIFEST.exists() and not args.force:
                    log(status="error", error=f"{migrate.MANIFEST.name} exists; use --force to rebuild it")
                    return 2
                src = os.path.abspath(args.migrate_init)
                with open(src, encoding="utf-8") as fh:
                    m = migrate.build(fh.read().splitlines(), store.load(), source=os.path.basename(src))
                migrate.MANIFEST.parent.mkdir(exist_ok=True)
                migrate.MANIFEST.write_text(migrate.dumps(m), encoding="utf-8")
                print(migrate.report(m, store.load()))
                return 0
            if args.migrate_report:
                print(migrate.report(migrate.load(), store.load()))
                return 0
            if args.migrate_drop:
                ids = [int(x.lstrip("#")) for x in args.migrate_drop.replace(" ", "").split(",") if x]
                m = migrate.load()
                gone = migrate.drop(m, ids, args.reason.strip())
                if not args.dry_run:
                    migrate.MANIFEST.write_text(migrate.dumps(m), encoding="utf-8")
                log(status="dry-run-drop" if args.dry_run else "import-dropped",
                    entries=[f"#{e['id']} {e['status']}" for e in gone])
                return 0
            if args.migrate_accept:
                ids = [int(x.lstrip("#")) for x in args.migrate_accept.replace(" ", "").split(",") if x]
                m, library = migrate.load(), store.load()
                new = migrate.accept(m, ids, library)
                if not args.dry_run:
                    store.write_atomic(store.merge(library, new))
                    migrate.MANIFEST.write_text(migrate.dumps(m), encoding="utf-8")
                log(status="dry-run-accept" if args.dry_run else "import-accepted",
                    recipes=[f"{r.name} ({r.url})" for r in new])
                return 0
            summary = migrate.run(cfg, args.migrate, dry_run=args.dry_run, sample=args.spread)
        except PublishError as e:
            log(status="error", error=sanitize(e))
            return 3
        except Exception as e:  # noqa: BLE001
            log(status="error", error=sanitize(f"{type(e).__name__}: {e}"))
            return 1
        out = os.environ.get("GITHUB_OUTPUT")
        if out:
            with open(out, "a", encoding="utf-8") as fh:
                fh.write(f"imported={summary['this_run'].get('imported', 0)}\n")
                fh.write(f"stopped={summary.get('stopped') or ''}\n")
                fh.write(f"done={'true' if summary.get('done') else 'false'}\n")
        return 4 if summary.get("stopped") == "model-unavailable" else 0

    if args.list_models:
        try:
            from .gemini import Gemini

            g = Gemini(cfg)
            current = g.models[0]
            fallbacks = g.models[1:]
            names = g.list_models()
            for name in names:
                tag = ""
                if name == current:
                    tag = "   <- configured"
                elif name in fallbacks:
                    tag = f"   <- fallback {fallbacks.index(name) + 1}"
                print(f"{name}{tag}")
            print(f"\nConfigured model: {current}", file=sys.stderr)
            if fallbacks:
                print(f"Fallback models:  {', '.join(fallbacks)}", file=sys.stderr)
            missing = [m for m in g.models if m not in names]
            if missing:
                print(f"Not available to this key (skipped at run time): {', '.join(missing)}",
                      file=sys.stderr)
            return 0
        except Exception as e:  # noqa: BLE001
            log(status="error", error=sanitize(f"{type(e).__name__}: {e}"))
            return 2

    gh = None
    items: list[Item]
    try:
        if args.url:
            items = [Item(url=args.url)]
            if not args.dry_run:
                log(status="info", msg="--url without --dry-run commits and pushes recipes.json")
        else:
            from .gh import GitHub

            gh = GitHub()
            if args.issue:
                issue = gh.issue(args.issue)
                if not gh.is_owner_issue(issue):
                    log(issue=args.issue, status="ignored", error="Issue not authored by the repo owner")
                    return 0
                if issue.get("state") != "open" and not args.force:
                    log(issue=args.issue, status="ignored", error="Issue is closed (use --force)")
                    return 0
                items = [Processor.item_from_issue(issue)]
            else:
                # Also pick up owner issues that carry no status label at all.
                issues = gh.open_issues(QUEUE_LABELS, status_labels=STATUS_LABELS)
                items = [Processor.item_from_issue(i) for i in issues]
            if not args.dry_run and not gh.has_token:
                log(status="error", error="No GitHub token (set GITHUB_TOKEN or run 'gh auth login')")
                return 2

        if not items:
            log(status="run-summary", processed=0, msg="queue empty")
            return 0
        proc = Processor(cfg, dry_run=args.dry_run, force=args.force, gh=gh)
        summary = proc.run(items)
    except GeminiError as e:
        log(status="error", error=sanitize(e))
        return 2
    except PublishError as e:
        log(status="error", error=sanitize(e))
        return 3
    except Exception as e:  # noqa: BLE001
        log(status="error", error=sanitize(f"{type(e).__name__}: {e}"))
        return 1

    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as fh:
            fh.write(f"published={'true' if summary['published'] else 'false'}\n")
            fh.write(f"added={summary['added']}\n")
            fh.write(f"updated={summary.get('updated', 0)}\n")
    if summary.get("stopped") == "model-unavailable":
        # Fail the job so GitHub notifies you; issues stay queued for the next run.
        print(f"::error::Gemini model unavailable ({summary.get('model')}). "
              "Set the repo variable GEMINI_MODEL; queued issues will be processed on the next run.",
              file=sys.stderr)
        return 4
    return 0
