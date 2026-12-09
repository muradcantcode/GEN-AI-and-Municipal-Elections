"""
run.py — the only file you need to run.

Usage (from this folder, with your virtual environment activated):

    python run.py discover                 # find candidate URLs (all methods enabled in config.yaml)
    python run.py discover --method sitemaps   # only one method: sitemaps / archives / google_news / mediacloud
    python run.py discover --outlet "Le Figaro"  # only one outlet
    python run.py fetch                    # download + extract the candidates (resumable)
    python run.py fetch --limit 50 --outlet "Le Monde"   # small test run
    python run.py fetch --via-archive --outlet "Le Monde" # blocked sites: use Internet Archive copies
    python run.py match                    # apply the AI AND election filter (re-run after editing terms)
    python run.py export                   # write data/corpus.xlsx and data/csv/
    python run.py import-coding            # read your manual coding back from the Excel "Coding" tab
    python run.py import-europresse --folder europresse   # Europresse RIS + PDF exports (Le Monde, Libération, AFP...)
    python run.py reextract                # re-parse saved pages (no internet)
    python run.py reextract --outlet "ici (ex-France Bleu)"   # only one outlet
    python run.py status                   # quick counts
    python run.py all                      # discover + fetch + match + export

Add  --config other.yaml  to use another configuration file.
"""
import argparse

import db
from settings import Settings


def cmd_discover(conn, settings, method=None, outlet=None):
    from discover import Registrar
    from discover.archives import discover_archives
    from discover.google_news import discover_google_news
    from discover.mediacloud_src import discover_mediacloud
    from discover.sitemaps import discover_sitemaps
    from http_client import PoliteClient

    methods = {
        "sitemaps": discover_sitemaps,
        "archives": discover_archives,
        "google_news": discover_google_news,
        "mediacloud": discover_mediacloud,
    }
    chosen = [method] if method else [m for m in methods if settings.discovery.get(m)]
    if outlet:   # only one outlet, e.g. --outlet "France 3 régions"
        settings.outlets = [o for o in settings.outlets if o["name"] == outlet]
        if not settings.outlets:
            raise SystemExit(f'No outlet named "{outlet}" in config.yaml')
    run_id = db.start_run(conn, settings, "discover", {"methods": chosen})
    client = PoliteClient(settings.http)
    registrar = Registrar(conn, settings)
    summary = {}
    try:
        for m in chosen:
            summary[m] = methods[m](conn, settings, client, registrar, run_id)
    except KeyboardInterrupt:
        print("\nInterrupted — what was found so far is saved.")
    finally:
        conn.commit()
        client.close()
        db.finish_run(conn, run_id, summary)
    print(f"Discover done: {summary}")
    cmd_status(conn)


def cmd_status(conn):
    print("\nURL status by outlet:")
    for r in conn.execute("""SELECT s.name, u.status, u.passes_prefilter, COUNT(*) n FROM urls u
                             JOIN sources s ON s.id=u.source_id GROUP BY 1,2,3 ORDER BY 1,2,3"""):
        pf = "" if r["passes_prefilter"] else " (skipped by pre-filter)"
        print(f"  {r['name']:<25} {r['status']:<15}{pf:<25} {r['n']}")
    r = conn.execute("SELECT COUNT(*) n, SUM(kept) k FROM articles").fetchone()
    print(f"Articles downloaded: {r['n']}   in corpus: {r['k'] or 0}")


def main():
    parser = argparse.ArgumentParser(description="Corpus: AI in the 2026 French municipal elections")
    parser.add_argument("command", choices=["discover", "fetch", "match", "export", "import-coding",
                                            "import-europresse", "reextract", "status", "all"])
    parser.add_argument("--config", default=None, help="path to a config file (default: config.yaml)")
    parser.add_argument("--method", default=None, help="discover: only this method")
    parser.add_argument("--limit", type=int, default=None, help="fetch: download at most N URLs")
    parser.add_argument("--outlet", default=None, help='discover/fetch/reextract: only this outlet, e.g. "Le Monde"')
    parser.add_argument("--sample", type=int, default=30, help="export: size of the validation sample")
    parser.add_argument("--folder", default="europresse",
                        help="import-europresse: folder with the Europresse .ris and .pdf files")
    parser.add_argument("--via-archive", action="store_true",
                        help="fetch: download blocked articles from the Internet Archive instead")
    args = parser.parse_args()

    settings = Settings(args.config)
    conn = db.connect(settings.database)
    db.sync_sources(conn, settings)

    from export import run_export, run_import_coding
    from fetch import run_fetch, run_reextract
    from match import run_match

    if args.command in ("discover", "all"):
        cmd_discover(conn, settings, args.method, args.outlet)
    if args.command in ("fetch", "all"):
        if args.via_archive:
            from fetch_archive import run_fetch_via_archive
            run_fetch_via_archive(conn, settings, args.limit, args.outlet)
        else:
            run_fetch(conn, settings, args.limit, args.outlet)
    if args.command in ("match", "all"):
        run_match(conn, settings)
    if args.command in ("export", "all"):
        run_export(conn, settings, args.sample)
    if args.command == "import-europresse":
        from import_europresse import run_import_europresse
        run_import_europresse(conn, settings, args.folder)
    if args.command == "import-coding":
        run_import_coding(conn, settings)
    if args.command == "reextract":
        run_reextract(conn, settings, args.outlet)
    if args.command == "status":
        cmd_status(conn)
    conn.close()


if __name__ == "__main__":
    main()
