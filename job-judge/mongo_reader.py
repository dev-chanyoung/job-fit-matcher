"""Reads job-watcher's MongoDB state to find postings that haven't been
through the 1차 분류(적합/애매/부적합) workflow yet (see CLAUDE.md "세션 시작 시
자동 1차 분류" 절).

job-watcher (../job-watcher/lib/mongo.ts) owns the `job_watcher.seen_postings`
collection -- this module only ever READS it, keyed by posting URL (_id),
with {first_seen, company, title}. job-judge owns a separate
`job_judge_classified` collection in the SAME database for this feature's own
state (which postings this workflow has already classified) -- writing there
never touches job-watcher's collection, so the two projects can't step on
each other's data.

Exception (2026-12-02): jasoseol.com is no longer fetched by job-watcher --
its Cloudflare front rejects Node's fetch -- so jasoseol_fetcher.py inserts
new jasoseol.com URLs into seen_postings itself ($setOnInsert only, never
touching existing or other-site documents).
"""

import os
from datetime import datetime, timezone
from urllib.parse import urlparse

DB_NAME = "job_watcher"
SEEN_COLLECTION = "seen_postings"
CLASSIFIED_COLLECTION = "job_judge_classified"

VALID_TIERS = ("적합", "애매", "부적합")

# 1차 분류 결과를 나누는 기업규모 그룹 (2026-10-26 사용자 요청: 대/중견/공/중소로
# 나눠서 Discord 알림과 분류 작업을 구분). 순서가 곧 Discord 전송 순서다. 스타트업은
# Notion 기업규모 옵션에는 따로 있지만 이 분류에서는 중소기업 그룹에 넣는다.
VALID_SIZES = ("대기업", "중견기업", "공기업", "중소기업")

# job-watcher's Posting.url is the real site URL for whichever source scraped
# it, so the source can be recovered from the host -- seen_postings itself
# doesn't store which site a posting came from.
_SOURCE_HOSTS = {
    "jasoseol.com": "jasoseol",
    "saramin.co.kr": "saramin",
    "job.alio.go.kr": "jobalio",
}


def source_from_url(url: str) -> str:
    host = urlparse(url).netloc.lower()
    for suffix, source in _SOURCE_HOSTS.items():
        if host.endswith(suffix):
            return source
    return "기타"


def _get_db(client=None):
    if client is None:
        from dotenv import load_dotenv

        load_dotenv()
        from pymongo import MongoClient

        uri = os.environ.get("MONGODB_URI")
        if not uri:
            raise RuntimeError("MONGODB_URI is not set")
        client = MongoClient(uri)
    return client[DB_NAME]


def fetch_candidates(client=None) -> list[dict]:
    """Return seen_postings entries with no job_judge_classified record yet.

    Each item: {url, company, title, source, first_seen}.
    """
    db = _get_db(client)
    classified_urls = {doc["_id"] for doc in db[CLASSIFIED_COLLECTION].find({}, {"_id": 1})}

    candidates = []
    for doc in db[SEEN_COLLECTION].find({}):
        url = doc["_id"]
        if url in classified_urls:
            continue
        candidates.append(
            {
                "url": url,
                "company": doc.get("company", ""),
                "title": doc.get("title", ""),
                "source": source_from_url(url),
                "first_seen": doc.get("first_seen"),
            }
        )
    return candidates


def mark_classified(
    url: str,
    company: str,
    title: str,
    source: str,
    tier: str,
    reason: str,
    size: str | None = None,
    client=None,
) -> None:
    """Record a posting's 1차 분류 result so fetch_candidates() never returns
    it again. Upserts by URL -- re-classifying the same URL just overwrites
    its prior result rather than erroring. `size` is the session's 기업규모
    judgment (one of VALID_SIZES); None is allowed for results recorded
    before the size grouping existed."""
    if tier not in VALID_TIERS:
        raise ValueError(f"tier는 {VALID_TIERS} 중 하나여야 합니다 (받은 값: {tier!r})")
    if size is not None and size not in VALID_SIZES:
        raise ValueError(f"size는 {VALID_SIZES} 중 하나여야 합니다 (받은 값: {size!r})")

    db = _get_db(client)
    db[CLASSIFIED_COLLECTION].update_one(
        {"_id": url},
        {
            "$set": {
                "company": company,
                "title": title,
                "source": source,
                "tier": tier,
                "reason": reason,
                "size": size,
                "classified_at": datetime.now(timezone.utc).isoformat(),
            }
        },
        upsert=True,
    )
