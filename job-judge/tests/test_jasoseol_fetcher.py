"""Unit tests for jasoseol_fetcher.py.

네트워크 대신 HTML을 돌려주는 가짜 fetch 함수와, find()/update_one()만 흉내 내는 메모리
컬렉션을 쓴다 -- 실제 자소설닷컴이나 MongoDB에는 접속하지 않는다.
"""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import jasoseol_fetcher  # noqa: E402
from mongo_reader import SEEN_COLLECTION  # noqa: E402


def _raw(id_, name="A사", title="2026 신입 채용"):
    return {"id": id_, "name": name, "title": title, "end_time": None, "employments": []}


def _page_html(items, total=None):
    data = {
        "props": {
            "pageProps": {
                "dehydratedState": {
                    "queries": [
                        {"state": {"data": {"data": items, "page": 1, "perPage": 100, "totalCount": total if total is not None else len(items)}}}
                    ]
                }
            }
        }
    }
    return f'<html><script id="__NEXT_DATA__" type="application/json">{json.dumps(data, ensure_ascii=False)}</script></html>'


class _FakeSeen:
    def __init__(self, docs=None):
        self.docs = dict(docs or {})

    def find(self, filter, projection=None):
        wanted = set(filter["_id"]["$in"])
        return [{"_id": k} for k in self.docs if k in wanted]

    def update_one(self, filter, update, upsert=False):
        _id = filter["_id"]
        if _id not in self.docs:
            self.docs[_id] = dict(update["$setOnInsert"])


class _FakeClient:
    def __init__(self, seen):
        self._db = {SEEN_COLLECTION: seen}

    def __getitem__(self, name):
        return self._db


def test_parse_page_reads_items_and_total():
    items, total = jasoseol_fetcher.parse_page(_page_html([_raw(1), _raw(2)], total=5))
    assert [i["id"] for i in items] == [1, 2]
    assert total == 5


def test_parse_page_raises_when_next_data_missing():
    with pytest.raises(ValueError):
        jasoseol_fetcher.parse_page("<html>Access denied</html>")


def test_fetch_postings_follows_pages_until_total():
    pages = {1: _page_html([_raw(1), _raw(2)], total=3), 2: _page_html([_raw(3)], total=3)}
    requested = []

    def fake_fetch(url):
        page = int(url.rsplit("page=", 1)[1])
        requested.append(page)
        return pages[page]

    postings = jasoseol_fetcher.fetch_postings(jasoseol_fetcher.SEARCH_URL, fetch_html=fake_fetch)

    assert requested == [1, 2]
    assert [p["url"] for p in postings] == [
        "https://jasoseol.com/recruit/1",
        "https://jasoseol.com/recruit/2",
        "https://jasoseol.com/recruit/3",
    ]


def test_fetch_all_watched_dedupes_across_searches():
    def fake_fetch(url):
        if "dutyGroupIds" in url:
            return _page_html([_raw(1), _raw(2)])
        return _page_html([_raw(2), _raw(9, name="B공사")])

    postings = jasoseol_fetcher.fetch_all_watched(fetch_html=fake_fetch)

    assert sorted(p["url"] for p in postings) == [
        "https://jasoseol.com/recruit/1",
        "https://jasoseol.com/recruit/2",
        "https://jasoseol.com/recruit/9",
    ]


def test_sync_inserts_only_unseen_postings():
    seen = _FakeSeen({"https://jasoseol.com/recruit/1": {"first_seen": "2026-11-01", "company": "A사", "title": "old"}})

    def fake_fetch(url):
        return _page_html([_raw(1), _raw(2, name="C사", title="백엔드 신입")])

    added = jasoseol_fetcher.sync(client=_FakeClient(seen), fetch_html=fake_fetch, today="2026-12-02")

    assert [p["url"] for p in added] == ["https://jasoseol.com/recruit/2"]
    assert seen.docs["https://jasoseol.com/recruit/2"] == {"first_seen": "2026-12-02", "company": "C사", "title": "백엔드 신입"}
    # 이미 있던 문서는 그대로 둔다.
    assert seen.docs["https://jasoseol.com/recruit/1"]["title"] == "old"
