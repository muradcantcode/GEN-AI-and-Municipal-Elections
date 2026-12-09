"""
discover/mediacloud_src.py — Media Cloud (https://search.mediacloud.org), optional.

Media Cloud is an open-source academic archive of online news. Create a free
account, copy your API key, then before running:

    Mac/Linux:  export MEDIACLOUD_API_KEY="your-key"
    Windows:    set MEDIACLOUD_API_KEY=your-key

and set `discovery.mediacloud: true` in config.yaml.
Media Cloud gives URLs, titles and dates (not full text); we then download
the pages ourselves like any other candidate.
"""
import os

import db


def discover_mediacloud(conn, settings, client, registrar, run_id):
    key = os.environ.get("MEDIACLOUD_API_KEY")
    if not key:
        print("[mediacloud] skipped: MEDIACLOUD_API_KEY is not set (see discover/mediacloud_src.py)")
        return 0
    from mediacloud.api import SearchApi

    cfg = settings.discovery["mediacloud_settings"]
    api = SearchApi(key)
    q = cfg["query"]
    if not db.query_already_done(conn, "mediacloud", q, settings.start_date.isoformat(), settings.end_date.isoformat()):
        qid = db.get_or_create_query(conn, "mediacloud", q, settings.start_date.isoformat(),
                                     settings.end_date.isoformat(), run_id)
    else:
        print("[mediacloud] already done")
        return 0

    token, rank, n = None, 0, 0
    while True:
        stories, token = api.story_list(q, settings.start_date, settings.end_date,
                                        collection_ids=cfg.get("collection_ids") or [],
                                        source_ids=cfg.get("source_ids") or [],
                                        pagination_token=token)
        for s in stories:
            rank += 1
            if registrar.register_url(s["url"], qid, rank, s.get("publish_date"), s.get("title"),
                                      always_fetch=True):
                n += 1
        conn.commit()
        print(f"[mediacloud] {rank} stories read, {n} from our outlets")
        if not token:
            break
    db.set_query_count(conn, qid, n)
    conn.commit()
    return n
