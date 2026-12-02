"""Unit tests for batch_classify.py.

mongo_reader.fetch_candidates/mark_classified and discord_poster.
post_classified_results are monkeypatched -- no real MongoDB or Discord
calls happen here.
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402
from typer.testing import CliRunner  # noqa: E402

import batch_classify  # noqa: E402
import mongo_reader  # noqa: E402

runner = CliRunner()


@pytest.fixture(autouse=True)
def _no_jasoseol_fetch(monkeypatch):
    """candidates가 실제 자소설닷컴/MongoDB에 접속하지 않게 막는다."""
    monkeypatch.setattr(batch_classify.jasoseol_fetcher, "sync", lambda: [])

_RESULTS = [
    {
        "url": "https://jasoseol.com/a",
        "company": "A사",
        "title": "백엔드",
        "source": "jasoseol",
        "tier": "적합",
        "reason": "Java/Spring 직접 일치",
        "size": "대기업",
    }
]


def _write_json(tmp_path: Path, name: str, data) -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def test_candidates_json_hook_outputs_context_when_present(monkeypatch):
    monkeypatch.setattr(
        batch_classify.mongo_reader,
        "fetch_candidates",
        lambda: [
            {"url": "https://jasoseol.com/a", "company": "A사", "title": "백엔드", "source": "jasoseol", "first_seen": "2026-09-20"}
        ],
    )

    result = runner.invoke(batch_classify.app, ["candidates", "--json-hook"])

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert "A사" in payload["hookSpecificOutput"]["additionalContext"]


def test_candidates_json_hook_silent_when_empty(monkeypatch):
    monkeypatch.setattr(batch_classify.mongo_reader, "fetch_candidates", lambda: [])

    result = runner.invoke(batch_classify.app, ["candidates", "--json-hook"])

    assert result.exit_code == 0
    assert result.output.strip() == ""


def test_candidates_json_hook_silent_when_mongodb_uri_missing(monkeypatch):
    def _raise():
        raise RuntimeError("MONGODB_URI is not set")

    monkeypatch.setattr(batch_classify.mongo_reader, "fetch_candidates", _raise)

    result = runner.invoke(batch_classify.app, ["candidates", "--json-hook"])

    assert result.exit_code == 0
    assert result.output.strip() == ""


def test_record_rejects_invalid_tier(tmp_path, monkeypatch):
    bad_results = [{**_RESULTS[0], "tier": "모름"}]
    results_path = _write_json(tmp_path, "results.json", bad_results)
    mark_calls = []
    monkeypatch.setattr(batch_classify.mongo_reader, "mark_classified", lambda **k: mark_calls.append(k))

    result = runner.invoke(batch_classify.app, ["record", str(results_path)])

    assert result.exit_code == 1
    assert len(mark_calls) == 0


def test_record_rejects_missing_or_invalid_size(tmp_path, monkeypatch):
    no_size = {k: v for k, v in _RESULTS[0].items() if k != "size"}
    mark_calls = []
    monkeypatch.setattr(batch_classify.mongo_reader, "mark_classified", lambda **k: mark_calls.append(k))

    for bad in (no_size, {**_RESULTS[0], "size": "스타트업"}):
        results_path = _write_json(tmp_path, "results.json", [bad])
        result = runner.invoke(batch_classify.app, ["record", str(results_path)])
        assert result.exit_code == 1

    assert len(mark_calls) == 0


def test_record_marks_classified_and_posts_to_discord(tmp_path, monkeypatch):
    results_path = _write_json(tmp_path, "results.json", _RESULTS)
    mark_calls = []
    post_calls = []
    monkeypatch.setattr(batch_classify.mongo_reader, "mark_classified", lambda **k: mark_calls.append(k))
    monkeypatch.setattr(batch_classify.discord_poster, "post_classified_results", lambda results: post_calls.append(results) or {"jasoseol": "sent"})
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://discord.test/webhook")

    result = runner.invoke(batch_classify.app, ["record", str(results_path)])

    assert result.exit_code == 0
    assert len(mark_calls) == 1
    assert mark_calls[0]["url"] == "https://jasoseol.com/a"
    assert mark_calls[0]["size"] == "대기업"
    assert len(post_calls) == 1
    assert "sent" in result.output


def test_dedupe_cross_source_prefers_jasoseol():
    results = [
        {"url": "https://jasoseol.com/x", "company": "G유통그룹", "title": "채용", "source": "jasoseol", "tier": "적합", "reason": "r", "size": "대기업"},
        {"url": "https://www.saramin.co.kr/y", "company": "(주)G유통", "title": "채용", "source": "saramin", "tier": "적합", "reason": "r", "size": "대기업"},
        {"url": "https://www.saramin.co.kr/z", "company": "K중공업(주)", "title": "채용", "source": "saramin", "tier": "적합", "reason": "r", "size": "대기업"},
    ]

    kept = batch_classify._dedupe_cross_source(results)

    kept_urls = {item["url"] for item in kept}
    assert kept_urls == {"https://jasoseol.com/x", "https://www.saramin.co.kr/z"}


def test_dedupe_cross_source_prefers_jobalio_for_public_institutions():
    results = [
        {"url": "https://jasoseol.com/x", "company": "A공사", "title": "신입직원 채용", "source": "jasoseol", "tier": "적합", "reason": "r", "size": "공기업"},
        {"url": "https://job.alio.go.kr/recruitview.do?idx=1", "company": "A공사", "title": "신입직원 채용", "source": "jobalio", "tier": "적합", "reason": "r", "size": "공기업"},
    ]

    kept = batch_classify._dedupe_cross_source(results)

    assert [item["url"] for item in kept] == ["https://job.alio.go.kr/recruitview.do?idx=1"]


def test_dedupe_cross_source_keeps_role_specific_saramin_listing():
    """A saramin listing naming an actual role is NOT the same posting as a
    jasoseol company-wide bundle -- both should reach Discord (2026-09-23
    사용자 요청)."""
    results = [
        {"url": "https://jasoseol.com/x", "company": "C그룹", "title": "26년 하반기 신입사원 모집", "source": "jasoseol", "tier": "적합", "reason": "r", "size": "대기업"},
        {"url": "https://www.saramin.co.kr/y", "company": "C그룹", "title": "26년 하반기 신입사원 채용 (데이터 사이언티스트/데이터)", "source": "saramin", "tier": "적합", "reason": "r", "size": "대기업"},
    ]

    kept = batch_classify._dedupe_cross_source(results)

    kept_urls = {item["url"] for item in kept}
    assert kept_urls == {"https://jasoseol.com/x", "https://www.saramin.co.kr/y"}


def test_dedupe_cross_source_still_drops_matching_generic_bundle():
    """A saramin listing that's itself just a generic company-wide
    announcement (no role named) is still treated as the same posting as
    the jasoseol bundle and dropped."""
    results = [
        {"url": "https://jasoseol.com/x", "company": "G유통그룹", "title": "2027년 신입사원 채용", "source": "jasoseol", "tier": "적합", "reason": "r", "size": "대기업"},
        {"url": "https://www.saramin.co.kr/y", "company": "(주)G유통", "title": "2027년 G유통그룹 신입사원 채용", "source": "saramin", "tier": "적합", "reason": "r", "size": "대기업"},
    ]

    kept = batch_classify._dedupe_cross_source(results)

    assert {item["url"] for item in kept} == {"https://jasoseol.com/x"}


class TestIsGenericBundleTitle:
    def test_no_parens_is_generic(self):
        assert batch_classify._is_generic_bundle_title("2026 신입사원 공개채용") is True

    def test_generic_qualifier_paren_is_generic(self):
        assert batch_classify._is_generic_bundle_title("2026년 신규직원(채용연계형 인턴) 채용공고") is True

    def test_role_paren_is_not_generic(self):
        assert batch_classify._is_generic_bundle_title("2026년 하반기 신입사원 채용(AX_AI 개발)") is False

    def test_nested_role_paren_is_not_generic(self):
        assert (
            batch_classify._is_generic_bundle_title(
                "J그룹 2026년 하반기 신입사원 공개채용(웹개발자(AI응용))"
            )
            is False
        )


def test_dedupe_cross_source_keeps_multiple_postings_from_same_source():
    results = [
        {"url": "https://jasoseol.com/a", "company": "D식품", "title": "백엔드", "source": "jasoseol", "tier": "적합", "reason": "r", "size": "대기업"},
        {"url": "https://jasoseol.com/b", "company": "D식품", "title": "데이터", "source": "jasoseol", "tier": "적합", "reason": "r", "size": "대기업"},
    ]

    kept = batch_classify._dedupe_cross_source(results)

    assert len(kept) == 2


def test_record_excludes_cross_source_duplicates_from_discord_only(tmp_path, monkeypatch):
    results = [
        {"url": "https://jasoseol.com/x", "company": "G유통그룹", "title": "채용", "source": "jasoseol", "tier": "적합", "reason": "r", "size": "대기업"},
        {"url": "https://www.saramin.co.kr/y", "company": "(주)G유통", "title": "채용", "source": "saramin", "tier": "적합", "reason": "r", "size": "대기업"},
    ]
    results_path = _write_json(tmp_path, "results.json", results)
    mark_calls = []
    post_calls = []
    monkeypatch.setattr(batch_classify.mongo_reader, "mark_classified", lambda **k: mark_calls.append(k))
    monkeypatch.setattr(batch_classify.discord_poster, "post_classified_results", lambda results: post_calls.append(results) or {"적합": "sent"})
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://discord.test/webhook")

    result = runner.invoke(batch_classify.app, ["record", str(results_path)])

    assert result.exit_code == 0
    # Both get marked classified in MongoDB regardless of the dedup applied to Discord.
    assert len(mark_calls) == 2
    # Only the jasoseol entry goes to Discord.
    assert len(post_calls) == 1
    assert [item["url"] for item in post_calls[0]] == ["https://jasoseol.com/x"]


def test_dedupe_against_notion_drops_already_tracked_companies(monkeypatch):
    monkeypatch.setattr(
        batch_classify.notion_writer,
        "fetch_existing_companies",
        lambda: ["H그룹 (제조계열사)", "I항공"],
    )
    results = [
        {"url": "https://jasoseol.com/a", "company": "H그룹", "title": "채용", "source": "jasoseol", "tier": "적합", "reason": "r", "size": "대기업"},
        {"url": "https://jasoseol.com/b", "company": "I항공", "title": "채용", "source": "jasoseol", "tier": "적합", "reason": "r", "size": "대기업"},
        {"url": "https://jasoseol.com/c", "company": "D푸드", "title": "채용", "source": "jasoseol", "tier": "적합", "reason": "r", "size": "대기업"},
    ]

    kept = batch_classify._dedupe_against_notion(results)

    assert [item["company"] for item in kept] == ["D푸드"]


def test_dedupe_against_notion_is_best_effort_on_lookup_failure(monkeypatch):
    def _raise():
        raise RuntimeError("NOTION_API_KEY missing")

    monkeypatch.setattr(batch_classify.notion_writer, "fetch_existing_companies", _raise)
    results = [{"url": "https://jasoseol.com/a", "company": "A사", "title": "t", "source": "jasoseol", "tier": "적합", "reason": "r", "size": "대기업"}]

    kept = batch_classify._dedupe_against_notion(results)

    assert kept == results


def test_record_excludes_companies_already_in_notion_from_discord_only(tmp_path, monkeypatch):
    results = [
        {"url": "https://jasoseol.com/a", "company": "H그룹", "title": "채용", "source": "jasoseol", "tier": "적합", "reason": "r", "size": "대기업"},
        {"url": "https://jasoseol.com/b", "company": "D푸드", "title": "채용", "source": "jasoseol", "tier": "적합", "reason": "r", "size": "대기업"},
    ]
    results_path = _write_json(tmp_path, "results.json", results)
    mark_calls = []
    post_calls = []
    monkeypatch.setattr(batch_classify.mongo_reader, "mark_classified", lambda **k: mark_calls.append(k))
    monkeypatch.setattr(batch_classify.notion_writer, "fetch_existing_companies", lambda: ["H그룹"])
    monkeypatch.setattr(batch_classify.discord_poster, "post_classified_results", lambda results: post_calls.append(results) or {"적합": "sent"})
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://discord.test/webhook")

    result = runner.invoke(batch_classify.app, ["record", str(results_path)])

    assert result.exit_code == 0
    assert len(mark_calls) == 2
    assert len(post_calls) == 1
    assert [item["company"] for item in post_calls[0]] == ["D푸드"]


def test_record_skips_discord_when_webhook_unset(tmp_path, monkeypatch):
    results_path = _write_json(tmp_path, "results.json", _RESULTS)
    monkeypatch.setattr(batch_classify.mongo_reader, "mark_classified", lambda **k: None)
    post_calls = []
    monkeypatch.setattr(batch_classify.discord_poster, "post_classified_results", lambda results: post_calls.append(results))
    monkeypatch.delenv("DISCORD_WEBHOOK_URL", raising=False)
    # record() now calls load_dotenv() itself before checking the env var --
    # stub it so this repo's real local .env (which has a real webhook
    # configured) can't repopulate DISCORD_WEBHOOK_URL and defeat this test.
    monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **k: None)

    result = runner.invoke(batch_classify.app, ["record", str(results_path)])

    assert result.exit_code == 0
    assert len(post_calls) == 0
    assert "건너뜀" in result.output


@pytest.fixture(autouse=True)
def _no_real_notion_expiry(monkeypatch):
    # record() calls the Notion expiry sweep; never let a test hit (or write to) real Notion.
    monkeypatch.setattr(batch_classify.notion_writer, "expire_past_deadlines", lambda dry_run=False: [])


def test_record_runs_notion_expiry_sweep(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(batch_classify.mongo_reader, "mark_classified", lambda **k: None)
    monkeypatch.setattr(
        batch_classify.notion_writer,
        "expire_past_deadlines",
        lambda dry_run=False: calls.append(dry_run) or [{"company": "A사", "position": "백엔드", "deadline": "2026-10-01"}],
    )
    monkeypatch.delenv("DISCORD_WEBHOOK_URL", raising=False)
    monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **k: None)
    path = _write_json(tmp_path, "r.json", _RESULTS)

    result = runner.invoke(batch_classify.app, ["record", str(path)])

    assert calls == [False]
    assert "지원안함으로 변경: 1건" in result.output


def test_expire_command_survives_notion_failure(monkeypatch):
    def _raise(dry_run=False):
        raise RuntimeError("no key")

    monkeypatch.setattr(batch_classify.notion_writer, "expire_past_deadlines", _raise)

    result = runner.invoke(batch_classify.app, ["expire"])

    assert result.exit_code == 0
    assert "건너뜀" in result.output


def test_candidates_continues_when_jasoseol_sync_fails(monkeypatch):
    def _raise():
        raise RuntimeError("HTTP 403")

    monkeypatch.setattr(batch_classify.jasoseol_fetcher, "sync", _raise)
    monkeypatch.setattr(
        batch_classify.mongo_reader,
        "fetch_candidates",
        lambda: [{"url": "https://www.saramin.co.kr/x", "company": "B사", "title": "서버", "source": "saramin", "first_seen": "2026-12-02"}],
    )

    result = runner.invoke(batch_classify.app, ["candidates", "--json-hook"])

    assert result.exit_code == 0
    assert "B사" in json.loads(result.output)["hookSpecificOutput"]["additionalContext"]


def test_candidates_skip_jasoseol_does_not_fetch(monkeypatch):
    def _fail():
        raise AssertionError("sync should not be called")

    monkeypatch.setattr(batch_classify.jasoseol_fetcher, "sync", _fail)
    monkeypatch.setattr(batch_classify.mongo_reader, "fetch_candidates", lambda: [])

    result = runner.invoke(batch_classify.app, ["candidates", "--skip-jasoseol"])

    assert result.exit_code == 0
    assert "신규 후보 없음" in result.output
