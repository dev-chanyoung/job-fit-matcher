"""자소설닷컴 신규 공고를 가져와 job-watcher와 같은 `seen_postings`에 넣는다.

2026-11-24부터 자소설닷컴(Cloudflare)이 Node의 fetch 요청을 403으로 막는다. 같은 주소를
curl이나 Python urllib로 열면 200이 나온다. 그래서 자소설닷컴 수집은 job-watcher(Vercel,
Node)에서 빼고 여기서 한다. 1차 분류 후보 조회(`batch_classify.py candidates`) 직전에
실행되므로, 세션을 열 때마다 그 사이 올라온 자소설닷컴 공고가 후보에 들어간다.

검색 조건은 job-watcher의 lib/jasoseol.ts에서 쓰던 두 주소를 그대로 옮겼다. 응답은
Next.js가 서버에서 그린 페이지이고, 결과 목록 전체가 <script id="__NEXT_DATA__"> 안에
JSON으로 들어 있어 브라우저 없이 HTTP 요청과 JSON 파싱만으로 된다.

`seen_postings`는 원래 job-watcher 소유다. 이 모듈은 자소설닷컴 URL 문서만 새로 넣고
(`$setOnInsert`), 이미 있는 문서나 다른 사이트 문서는 건드리지 않는다.
"""

import json
import re
import urllib.request
from datetime import datetime, timedelta, timezone

import mongo_reader

# 대기업/중견/공공기관/기타, 신입·인턴·계약직, IT 직군 13개, 마감 제외.
SEARCH_URL = (
    "https://jasoseol.com/search?division=1%2C3%2C4"
    "&businessTypes=big_business%2Cmiddle_market%2Cpublic_institution%2Cother_business_type"
    "&dutyGroupIds=160%2C164%2C165%2C166%2C170%2C171%2C176%2C177%2C178%2C179%2C180%2C181%2C182"
    "&excludeClosed=true"
)

# 공공기관 청년인턴은 직무가 "사무"/"경영지원"처럼 올라와 IT 직군 필터에 안 걸리므로,
# 공공기관만 직군 필터 없이 한 번 더 조회한다.
PUBLIC_SEARCH_URL = (
    "https://jasoseol.com/search?division=1%2C3%2C4"
    "&businessTypes=public_institution"
    "&excludeClosed=true"
)

PER_PAGE = 100
# 응답 구조가 깨져도 무한 루프에 빠지지 않게 페이지 수 상한을 둔다.
MAX_PAGES = 20
TIMEOUT_SECONDS = 20
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

_NEXT_DATA_RE = re.compile(
    r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', re.S
)

KST = timezone(timedelta(hours=9))


def _fetch_html(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    # 실패하면 예외를 그대로 올린다. "접속 실패"를 "신규 공고 없음"으로 착각하면 안 된다.
    with urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS) as res:
        return res.read().decode("utf-8")


def parse_page(html: str) -> tuple[list[dict], int]:
    """페이지 HTML에서 (원본 공고 목록, 전체 건수)를 꺼낸다."""
    match = _NEXT_DATA_RE.search(html)
    if not match:
        raise ValueError("__NEXT_DATA__ 태그가 없습니다 -- 자소설닷컴 마크업이 바뀌었을 수 있습니다")
    data = json.loads(match.group(1))
    try:
        payload = data["props"]["pageProps"]["dehydratedState"]["queries"][0]["state"]["data"]
        items = payload["data"]
    except (KeyError, IndexError, TypeError) as exc:
        raise ValueError("__NEXT_DATA__ 구조가 예상과 다릅니다 -- 자소설닷컴 응답이 바뀌었을 수 있습니다") from exc
    if not isinstance(items, list):
        raise ValueError("__NEXT_DATA__의 공고 목록이 배열이 아닙니다")
    return items, int(payload.get("totalCount") or len(items))


def _normalize(raw: dict) -> dict:
    return {
        "url": f"https://jasoseol.com/recruit/{raw['id']}",
        "company": raw.get("name") or "",
        "title": raw.get("title") or "",
    }


def fetch_postings(url: str, fetch_html=_fetch_html) -> list[dict]:
    collected: list[dict] = []
    total: int | None = None
    for page in range(1, MAX_PAGES + 1):
        sep = "&" if "?" in url else "?"
        items, count = parse_page(fetch_html(f"{url}{sep}perPage={PER_PAGE}&page={page}"))
        if total is None:
            total = count
        if not items:
            break
        collected.extend(items)
        if len(collected) >= total:
            break
    return [_normalize(raw) for raw in collected]


def fetch_all_watched(fetch_html=_fetch_html) -> list[dict]:
    """두 검색 결과를 합치고 URL로 중복을 없앤다."""
    by_url: dict[str, dict] = {}
    for url in (SEARCH_URL, PUBLIC_SEARCH_URL):
        for posting in fetch_postings(url, fetch_html=fetch_html):
            by_url.setdefault(posting["url"], posting)
    return list(by_url.values())


def sync(client=None, fetch_html=_fetch_html, today: str | None = None) -> list[dict]:
    """자소설닷컴 공고 중 seen_postings에 없는 것을 넣고, 새로 넣은 공고 목록을 돌려준다."""
    postings = fetch_all_watched(fetch_html=fetch_html)
    db = mongo_reader._get_db(client)
    seen = db[mongo_reader.SEEN_COLLECTION]
    known = {
        doc["_id"]
        for doc in seen.find({"_id": {"$in": [p["url"] for p in postings]}}, {"_id": 1})
    }
    first_seen = today or datetime.now(KST).date().isoformat()

    new_postings = [p for p in postings if p["url"] not in known]
    for p in new_postings:
        seen.update_one(
            {"_id": p["url"]},
            {"$setOnInsert": {"first_seen": first_seen, "company": p["company"], "title": p["title"]}},
            upsert=True,
        )
    return new_postings


if __name__ == "__main__":
    added = sync()
    print(f"자소설닷컴 신규 {len(added)}건을 seen_postings에 추가했습니다.")
    for p in added:
        print(f"- {p['company']} / {p['title']} ({p['url']})")
