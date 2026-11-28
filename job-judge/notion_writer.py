"""Existing tracker lookup/dedup + save to Notion (see docs blueprint section 8).

Write-permission rules (blueprint section 8 table) are enforced here:
- 자동 채움 (auto-fill): 회사명/직무명/공고링크/마감일/기술스택/연차요건/점수 are
  always written from JobPosting/Evaluation (점수 is the sum of the five
  Evaluation.scores components, sent as an EXPLICIT null -- not omitted --
  when there's no evaluation, e.g. a hard-filtered posting; explicit null is
  what clears a stale score left over from a prior evaluation on an update).
  기업규모/도메인 are also auto-filled, but only when
  JobPosting.company_size/domain exactly matches one of Notion's fixed select
  options -- otherwise the column is left blank and the guess is mentioned as
  "추정: OO" text in 결과분석 instead (see format_result_analysis).
- 제안 (suggested): 결과분석 is written for human review.
- 지원상태 (scoped exception): defaults to "관심있음" ONLY when creating a brand
  new page, so new postings sort correctly by default -- EXCEPT when the
  posting's deadline has already passed as of today, in which case the
  create-time default is "지원안함" instead (2026-09-17 사용자 요청). An
  existing row's 지원상태 is never touched by an update, regardless of
  deadline.
- 자동화 금지 (never touched by code): 우선순위/지원동기메모 must never appear as
  keys in any properties payload sent to Notion, for create or update -- and
  지원상태 must never appear in the payload used for an *update* of an
  existing row, only in the one-time create payload.
"""

import os
from datetime import datetime

from hard_filter import is_past
from schemas import SCORE_CAPS, Evaluation, JobPosting

# 필수요건_충족이 배점 대비 1/3 미만인데 verdict가 "적극 지원"이면 결과분석에 경고를
# 붙인다 (2026-09-19). CLAUDE.md에는 이 규칙이 LLM이 지켜야 할 지침으로만 적혀 있었는데,
# 실제로 코드에 검사가 없어서 안 지켜져도 아무 표시가 안 되는 게 확인됐다 -- 판정을
# 강제로 덮어쓰지는 않고, 경고만 코드가 확실하게 붙인다.
_MANDATORY_SCORE_KEY = "필수요건_충족"
_MANDATORY_WARNING_RATIO = 1 / 3

DB_NAME = "백엔드_공고_트래커"

# 기술스택 fixed multi_select options (blueprint section 8). Automation must
# never introduce a new option -- only exact (case-sensitive) matches from
# this list may be written to the 기술스택 column.
FIXED_TECH_STACK_OPTIONS = [
    "Java",
    "Spring Boot",
    "MySQL",
    "AWS",
    "Kotlin",
    "Spring",
    "Kafka",
    "Docker",
    "Python",
    "TypeScript",
    "React",
    "Azure",
    "Kubernetes",
    "Go",
    "C#",
    "C++",
    "MFC",
]

# 기업규모/도메인 fixed select options, exactly as configured in the Notion
# database. Same rule as 기술스택: only an exact (case-sensitive) match may be
# written to the column -- automation must never introduce a new option.
FIXED_COMPANY_SIZE_OPTIONS = ["스타트업", "중소기업", "중견기업", "대기업", "공기업"]
FIXED_DOMAIN_OPTIONS = ["커머스", "핀테크", "금융", "제조/자동차", "IT서비스", "통신"]

SCORE_LABELS = [
    ("필수요건_충족", "필수요건"),
    ("기술스택_일치", "기술스택"),
    ("업무내용_일치", "업무내용"),
    ("우대사항", "우대사항"),
    ("도메인_연관성", "도메인"),
]

# 자기소개서 문항: 사용자가 지원할 회사/직무 행에 직접 원문을 붙여넣는 rich_text 컬럼
# (2026-09-17 사용자 요청). 코드는 이 컬럼 전용으로 update_essay_questions()만 호출하며,
# 다른 어떤 저장 경로에서도 이 프로퍼티 키를 건드리지 않는다 -- save()의 공유 properties
# 딕셔너리에는 절대 포함되지 않는다.
ESSAY_QUESTIONS_PROPERTY = "자기소개서 문항"
KEYWORD_SUGGESTION_MARKER = "→ 키워드 후보:"


def split_question_blocks(text: str) -> list[str]:
    """Split 자기소개서 문항 text into per-question blocks on blank lines.

    A block is everything the user typed for one question, optionally
    followed by a previously-appended keyword-suggestion line. Blank lines
    (one or more) are the separator; leading/trailing whitespace per block is
    stripped and empty blocks are dropped.
    """
    raw_blocks = text.split("\n\n")
    return [b.strip() for b in raw_blocks if b.strip()]


def is_block_pending(block: str) -> bool:
    """A block is pending when it has no keyword-suggestion line yet."""
    return KEYWORD_SUGGESTION_MARKER not in block


def question_text(block: str) -> str:
    """The question itself is always the block's first line."""
    return block.splitlines()[0].strip()


def find_pending_questions(text: str) -> list[str]:
    """Return the question text of every block that has no suggestion yet."""
    return [question_text(b) for b in split_question_blocks(text) if is_block_pending(b)]


def apply_keyword_suggestions(text: str, suggestions: dict[str, str]) -> str:
    """Append a "→ 키워드 후보:" line to each pending block whose question text
    is a key in suggestions. Blocks that already have a suggestion, or whose
    question isn't in suggestions, are returned unchanged. The original
    question text is never modified -- this only ever appends a line.
    """
    blocks = split_question_blocks(text)
    new_blocks = []
    for block in blocks:
        q = question_text(block)
        if is_block_pending(block) and q in suggestions:
            new_blocks.append(f"{block}\n{KEYWORD_SUGGESTION_MARKER} {suggestions[q]}")
        else:
            new_blocks.append(block)
    return "\n\n".join(new_blocks)


def _plain_text(prop: dict) -> str:
    """Extract the concatenated plain text out of a Notion rich_text property
    value (the dict shape returned by the API, not the write-shape helpers
    below)."""
    runs = prop.get("rich_text", []) if prop else []
    return "".join(run.get("plain_text", run.get("text", {}).get("content", "")) for run in runs)


def fetch_existing_companies(client=None, db_id: str | None = None) -> list[str]:
    """Return the 회사명 (title property) of every row already in the
    tracker DB, one entry per row (not deduplicated -- callers that only
    care about distinct/normalized names build a set themselves). Used by
    batch_classify.py's 1차 분류 workflow (2026-09-22 사용자 요청) to avoid
    recommending a company again via Discord when it's already tracked here,
    even under a brand-new posting URL/position the URL+position dedup in
    save() wouldn't otherwise catch."""
    if client is None:
        from dotenv import load_dotenv

        load_dotenv()
        from notion_client import Client

        client = Client(auth=os.environ.get("NOTION_API_KEY"))

    if db_id is None:
        db_id = os.environ.get("NOTION_DB_ID")

    data_source_id = _resolve_data_source_id(client, db_id)

    companies: list[str] = []
    start_cursor = None
    while True:
        kwargs = {"data_source_id": data_source_id, "page_size": 100}
        if start_cursor:
            kwargs["start_cursor"] = start_cursor
        result = client.data_sources.query(**kwargs)

        for page in result.get("results", []):
            company_prop = page.get("properties", {}).get("회사명", {})
            company = "".join(run.get("plain_text", "") for run in company_prop.get("title", []))
            if company:
                companies.append(company)

        if not result.get("has_more"):
            break
        start_cursor = result.get("next_cursor")

    return companies


def expire_past_deadlines(client=None, db_id: str | None = None, dry_run: bool = False) -> list[dict]:
    """Set 지원상태 to 지원안함 on every row whose 마감일 has passed and whose
    지원상태 is still 관심있음 (2026-10-30 사용자 요청: 분류 작업 때 기간 지난
    공고를 자동으로 지원안함 처리). 사용자가 이미 다음 단계로 올려 둔 상태
    (지원 검토중/지원 준비중/지원완료/전형 단계 등)나 지원안함은 건드리지 않고,
    마감일이 비었거나 파싱이 안 되는 행도 건드리지 않는다 (is_past가 False).
    지원상태 외 다른 프로퍼티는 쓰지 않는다. Returns [{"page_id","company",
    "position","deadline"}] for each row changed (or that would change, if
    dry_run)."""
    if client is None:
        from dotenv import load_dotenv

        load_dotenv()
        from notion_client import Client

        client = Client(auth=os.environ.get("NOTION_API_KEY"))

    if db_id is None:
        db_id = os.environ.get("NOTION_DB_ID")

    data_source_id = _resolve_data_source_id(client, db_id)

    expired: list[dict] = []
    start_cursor = None
    while True:
        kwargs = {
            "data_source_id": data_source_id,
            "page_size": 100,
            "filter": {"property": "지원상태", "select": {"equals": "관심있음"}},
        }
        if start_cursor:
            kwargs["start_cursor"] = start_cursor
        result = client.data_sources.query(**kwargs)

        for page in result.get("results", []):
            props = page.get("properties", {})
            deadline = ((props.get("마감일") or {}).get("date") or {}).get("start")
            if not deadline or not is_past(deadline):
                continue
            company = "".join(run.get("plain_text", "") for run in props.get("회사명", {}).get("title", []))
            position = _plain_text(props.get("직무명", {}))
            if not dry_run:
                client.pages.update(page_id=page["id"], properties={"지원상태": _select("지원안함")})
            expired.append(
                {"page_id": page["id"], "company": company, "position": position, "deadline": deadline}
            )

        if not result.get("has_more"):
            break
        start_cursor = result.get("next_cursor")

    return expired


def fetch_essay_question_rows(client=None, db_id: str | None = None) -> list[dict]:
    """Return every row that has non-empty 자기소개서 문항 text, with its
    pending questions already computed.

    Each item: {"page_id", "company", "position", "text", "pending_questions"}.
    Paginates through client.data_sources.query -- a personal job tracker DB
    is small enough that this is never more than a handful of pages.
    """
    if client is None:
        from dotenv import load_dotenv

        load_dotenv()
        from notion_client import Client

        client = Client(auth=os.environ.get("NOTION_API_KEY"))

    if db_id is None:
        db_id = os.environ.get("NOTION_DB_ID")

    data_source_id = _resolve_data_source_id(client, db_id)

    rows: list[dict] = []
    start_cursor = None
    while True:
        kwargs = {"data_source_id": data_source_id, "page_size": 100}
        if start_cursor:
            kwargs["start_cursor"] = start_cursor
        result = client.data_sources.query(**kwargs)

        for page in result.get("results", []):
            props = page.get("properties", {})
            text = _plain_text(props.get(ESSAY_QUESTIONS_PROPERTY, {}))
            if not text.strip():
                continue
            company_prop = props.get("회사명", {})
            company = "".join(
                run.get("plain_text", "") for run in company_prop.get("title", [])
            )
            position = _plain_text(props.get("직무명", {}))
            rows.append(
                {
                    "page_id": page["id"],
                    "company": company,
                    "position": position,
                    "text": text,
                    "pending_questions": find_pending_questions(text),
                }
            )

        if not result.get("has_more"):
            break
        start_cursor = result.get("next_cursor")

    return rows


def update_essay_questions(page_id: str, text: str, client=None) -> None:
    """Write the updated 자기소개서 문항 text back to a single page.

    This is the ONLY property this function ever touches -- it never sees or
    sends 우선순위/지원동기메모/지원상태, so it can't violate the write-permission
    rules those fields require regardless of how it's called.
    """
    if client is None:
        from dotenv import load_dotenv

        load_dotenv()
        from notion_client import Client

        client = Client(auth=os.environ.get("NOTION_API_KEY"))

    client.pages.update(page_id=page_id, properties={ESSAY_QUESTIONS_PROPERTY: _rich_text(text)})


def match_tech_stack(tech_stack: list[str]) -> list[str]:
    """Return only the items in tech_stack that exactly match a fixed option.

    Matching is case-sensitive exact string match against
    FIXED_TECH_STACK_OPTIONS -- e.g. "spring boot" (lowercase) will NOT match
    "Spring Boot". This is intentional: it avoids accidentally normalizing
    unrelated tech names into a fixed option. Non-matching names are dropped
    here; callers should mention them in the 결과분석 text instead.
    """
    fixed_set = set(FIXED_TECH_STACK_OPTIONS)
    return [tech for tech in tech_stack if tech in fixed_set]


def match_company_size(company_size: str | None) -> str | None:
    """Return company_size if it exactly matches a fixed 기업규모 option, else None."""
    if company_size in FIXED_COMPANY_SIZE_OPTIONS:
        return company_size
    return None


def match_domain(domain: str | None) -> str | None:
    """Return domain if it exactly matches a fixed 도메인 option, else None."""
    if domain in FIXED_DOMAIN_OPTIONS:
        return domain
    return None


def classify_years_requirement(job: JobPosting) -> str:
    """Force-classify required_years into "신입~3년" or "경력무관".

    Defaults to "신입~3년" (conservative) whenever required_years is None or
    does not clearly indicate "no experience required". Only returns
    "경력무관" when the text explicitly contains "경력무관" or "무관".
    """
    required_years = job.required_years
    if required_years and ("경력무관" in required_years or "무관" in required_years):
        return "경력무관"
    return "신입~3년"


def format_result_analysis(
    evaluation: Evaluation,
    version: str = "v1",
    uncertain_company_size: str | None = None,
    uncertain_domain: str | None = None,
) -> str:
    """Produce the 결과분석 text block.

    Leads with qualitative fit/mismatch reasoning (which parts match, which
    don't) built from the evidence/gaps fields, since that's what a human
    scans first when deciding whether to apply. The numeric score breakdown
    is kept as a secondary reference line, not the headline. evidence_quality
    is surfaced right under the verdict, and risks (when present) get their
    own section between the gap list and the cover-letter topics -- both
    were previously collected on the Evaluation model but never shown here.
    A score-verdict contradiction warning (필수요건_충족 too low for an
    "적극 지원" verdict) is now enforced here in code, not left to the LLM
    to remember to write. evaluation.summary (2026-09-23) -- a short verdict
    recap, not a restatement of evidence -- is rendered as "총평: ..." right
    above the score-breakdown reference line, when present.

    uncertain_company_size/uncertain_domain are only for the case where the
    guess doesn't match a fixed Notion select option -- they get mentioned
    here as text instead of being written to the 기업규모/도메인 columns.
    """
    date_str = datetime.now().date().isoformat()
    scores = evaluation.scores
    score_parts = " ".join(
        f"{label}{scores.get(key, 0)}" for key, label in SCORE_LABELS
    )
    total = sum(scores.get(key, 0) for key, _ in SCORE_LABELS)

    fit_evidence = [e for e in evaluation.evidence if e.match_level in ("강함", "일부")]
    weak_evidence = [e for e in evaluation.evidence if e.match_level in ("미확인", "없음")]

    lines = [
        f"[{version} 평가결과 / {date_str}]",
        f"판정: {evaluation.verdict}",
    ]

    mandatory_cap = SCORE_CAPS[_MANDATORY_SCORE_KEY]
    mandatory_score = scores.get(_MANDATORY_SCORE_KEY, 0)
    if evaluation.verdict == "적극 지원" and mandatory_score < mandatory_cap * _MANDATORY_WARNING_RATIO:
        lines.append(
            f"⚠ 점수-판정 불일치: 필수요건 근거 부족({mandatory_score}/{mandatory_cap})에도 "
            "적극 지원으로 판정함"
        )

    lines += [
        f"정보 충분도: {evaluation.evidence_quality}",
        "",
        "적합한 부분:",
    ]
    if fit_evidence:
        lines += [
            f"- {e.jd_requirement} → {e.profile_basis} ({e.match_level})"
            for e in fit_evidence
        ]
    else:
        lines.append("- (뚜렷한 강점 근거 없음)")

    lines += ["", "부족하거나 안 맞는 부분:"]
    weak_lines = [
        f"- {e.jd_requirement} → {e.profile_basis} ({e.match_level})"
        for e in weak_evidence
    ] + [f"- {gap}" for gap in evaluation.gaps]
    lines += weak_lines if weak_lines else ["- (특별히 없음)"]

    if evaluation.risks:
        lines += ["", "위험 요인:"] + [f"- {risk}" for risk in evaluation.risks]

    if evaluation.cover_letter_topics:
        lines += ["", f"자소서 소재: {', '.join(evaluation.cover_letter_topics)}"]

    if evaluation.summary:
        lines += ["", f"총평: {evaluation.summary}"]

    lines += ["", f"(참고) 배점: {score_parts} (총{total})"]
    if evaluation.score_breakdown:
        lines += [
            f"  - {label}: {evaluation.score_breakdown[key]}"
            for key, label in SCORE_LABELS
            if key in evaluation.score_breakdown
        ]
    if uncertain_company_size:
        lines.append(f"추정 기업규모: {uncertain_company_size} (고정 옵션에 없어 컬럼 미기입)")
    if uncertain_domain:
        lines.append(f"추정 도메인: {uncertain_domain} (고정 옵션에 없어 컬럼 미기입)")

    return "\n".join(lines)


def format_verdict_summary(evaluation: Evaluation, version: str = "v1.4") -> str:
    """One-line summary for the 결과분석 TABLE PROPERTY -- verdict + total
    score only, so the table view stays scannable instead of showing the
    full multi-paragraph breakdown inline in every cell (2026-09-20 사용자
    요청: 표에서는 판정 결과 한 줄만 보이고, 상세 내용은 페이지를 열어야(클릭)
    보이도록 해달라는 요청). The full breakdown from format_result_analysis
    still belongs in the page BODY (as blocks), not in this property.

    Format is "[버전] 판정 (총점: N, 정보충분도: Y)" -- no date, no "-manual"
    suffix (2026-09-23 사용자 요청: 표가 지저분해진다며 더 간결한 포맷 요청).
    """
    total = sum(evaluation.scores.get(key, 0) for key, _ in SCORE_LABELS)
    return f"[{version}] {evaluation.verdict} (총점: {total}, 정보충분도: {evaluation.evidence_quality})"


_LEVEL_EMOJI = {"강함": "🟢", "일부": "🟡", "미확인": "⚪", "없음": "🔴"}
_VERDICT_CALLOUT = {
    "적극 지원": ("🚀", "green_background"),
    "지원 고려": ("🤔", "yellow_background"),
    "보류": ("⏸️", "gray_background"),
}
_LEVEL_LEGEND = "🟢 강함 · 🟡 일부 · ⚪ 미확인 · 🔴 없음"
# Notion caps a single rich_text run at 2000 chars.
_RICH_TEXT_LIMIT = 1900


def _run(content: str, bold: bool = False, color: str = "default") -> list[dict]:
    return [
        {
            "type": "text",
            "text": {"content": content[i : i + _RICH_TEXT_LIMIT]},
            "annotations": {"bold": bold, "color": color},
        }
        for i in range(0, max(len(content), 1), _RICH_TEXT_LIMIT)
    ]


def _block(kind: str, rich_text: list[dict], **extra) -> dict:
    return {"object": "block", "type": kind, kind: {"rich_text": rich_text, **extra}}


def format_result_analysis_blocks(
    evaluation: Evaluation,
    version: str = "v1.4",
    uncertain_company_size: str | None = None,
    uncertain_domain: str | None = None,
    include_cover_letter_topics: bool = False,
) -> list[dict]:
    """Same content as format_result_analysis, as Notion blocks for the page
    body's "🔍 회사/포지션 분석" section (2026-10-03 사용자 요청: 문단 하나에
    통째로 들어간 텍스트가 가독성이 너무 나쁘다며 이모지/줄바꿈/노션 기능을
    써서 정리해달라는 요청).

    Layout: verdict callout (판정·정보 충분도·총점, 버전·날짜는 회색) → score-verdict
    warning callout (if any) → 총평 callout → level legend → ✅/⚠️ evidence
    lists → 🚩 risks → 📊 배점 상세 toggle. Evidence items are paragraphs, not
    bulleted list items, so the colored level emoji stands in for the bullet
    (사용자 요청: 검은 점 옆에 색 점이 같이 나오지 않게).

    include_cover_letter_topics is off by default because the standard page
    body already has its own "✍️ 자소서/이력서 포인트" section with the same
    topics as bullets.
    """
    date_str = datetime.now().date().isoformat()
    scores = evaluation.scores
    total = sum(scores.get(key, 0) for key, _ in SCORE_LABELS)

    emoji, color = _VERDICT_CALLOUT[evaluation.verdict]
    blocks = [
        _block(
            "callout",
            [
                *_run(f"판정: {evaluation.verdict}", bold=True),
                *_run("   ·   정보 충분도: "),
                *_run(evaluation.evidence_quality, bold=True),
                *_run("   ·   총점: "),
                *_run(str(total), bold=True),
                *_run(f"\n{version} 평가 · {date_str}", color="gray"),
            ],
            icon={"type": "emoji", "emoji": emoji},
            color=color,
        )
    ]

    mandatory_cap = SCORE_CAPS[_MANDATORY_SCORE_KEY]
    mandatory_score = scores.get(_MANDATORY_SCORE_KEY, 0)
    if evaluation.verdict == "적극 지원" and mandatory_score < mandatory_cap * _MANDATORY_WARNING_RATIO:
        blocks.append(
            _block(
                "callout",
                _run(
                    f"점수-판정 불일치: 필수요건 근거 부족({mandatory_score}/{mandatory_cap})에도 "
                    "적극 지원으로 판정함"
                ),
                icon={"type": "emoji", "emoji": "⚠️"},
                color="red_background",
            )
        )

    if evaluation.summary:
        blocks.append(
            _block(
                "callout",
                [*_run("총평", bold=True), *_run("  " + evaluation.summary)],
                icon={"type": "emoji", "emoji": "💬"},
                color="blue_background",
            )
        )

    def evidence_paragraph(e) -> dict:
        return _block(
            "paragraph",
            [
                *_run(_LEVEL_EMOJI[e.match_level] + " "),
                *_run(e.jd_requirement, bold=True),
                *_run("\n→ " + e.profile_basis),
            ],
        )

    def plain_paragraph(text: str) -> dict:
        return _block("paragraph", _run("▪️ " + text))

    def empty_note() -> dict:
        return _block("paragraph", _run("(없음)", color="gray"))

    fit = [e for e in evaluation.evidence if e.match_level in ("강함", "일부")]
    weak = [e for e in evaluation.evidence if e.match_level in ("미확인", "없음")]

    if evaluation.evidence:
        blocks.append(_block("paragraph", _run(_LEVEL_LEGEND, color="gray")))
    blocks.append(_block("heading_3", _run("✅ 적합한 부분")))
    blocks += [evidence_paragraph(e) for e in fit] or [empty_note()]
    blocks.append(_block("heading_3", _run("⚠️ 부족하거나 안 맞는 부분")))
    weak_blocks = [evidence_paragraph(e) for e in weak] + [plain_paragraph(g) for g in evaluation.gaps]
    blocks += weak_blocks or [empty_note()]

    if evaluation.risks:
        blocks.append(_block("heading_3", _run("🚩 위험 요인")))
        blocks += [_block("bulleted_list_item", _run(r)) for r in evaluation.risks]

    if include_cover_letter_topics and evaluation.cover_letter_topics:
        blocks.append(_block("heading_3", _run("✍️ 자소서 소재")))
        blocks += [_block("bulleted_list_item", _run(t)) for t in evaluation.cover_letter_topics]

    score_parts = " · ".join(f"{label}{scores.get(key, 0)}" for key, label in SCORE_LABELS)
    toggle = _block("toggle", [*_run("📊 배점 상세", bold=True), *_run("   " + score_parts, color="gray")])
    breakdown = [
        _block("bulleted_list_item", [*_run(label, bold=True), *_run(": " + evaluation.score_breakdown[key])])
        for key, label in SCORE_LABELS
        if key in evaluation.score_breakdown
    ]
    if breakdown:
        toggle["toggle"]["children"] = breakdown
    blocks.append(toggle)

    if uncertain_company_size:
        blocks.append(_block("paragraph", _run(f"추정 기업규모: {uncertain_company_size} (고정 옵션에 없어 컬럼 미기입)", color="gray")))
    if uncertain_domain:
        blocks.append(_block("paragraph", _run(f"추정 도메인: {uncertain_domain} (고정 옵션에 없어 컬럼 미기입)", color="gray")))
    return blocks


def _title(content: str) -> dict:
    return {"title": [{"text": {"content": content}}]}


def _rich_text(content: str) -> dict:
    return {"rich_text": [{"text": {"content": content}}]}


LINK_ICON = "\U0001F517"  # link icon; only text visible in the 공고링크 column


def _link_icons(urls: list[str | None]) -> dict:
    """A rich_text property made of one link-icon glyph per URL (empty/None
    entries and repeats are skipped), each hyperlinked to its URL, separated
    by a plain space. Used for 공고링크 instead of Notion's plain "url"
    property type so the table view shows short icons instead of the full
    (often very long) posting URLs -- 2026-09-20 사용자 요청. Full URLs are
    preserved as the runs' href/link, just not shown as text. The first URL
    is always the one dedup matches on (see _link_url_of)."""
    runs: list[dict] = []
    seen: set[str] = set()
    for url in urls:
        if not url or url in seen:
            continue
        seen.add(url)
        if runs:
            runs.append({"text": {"content": " "}})
        runs.append({"text": {"content": LINK_ICON, "link": {"url": url}}})
    return {"rich_text": runs}


def _link_icon(url: str | None) -> dict:
    """Single-link form of _link_icons (empty rich_text when there's no URL)."""
    return _link_icons([url])


def _date(content: str | None) -> dict:
    if not content:
        return {"date": None}
    return {"date": {"start": content}}


def _number(value: int | None) -> dict:
    return {"number": value}


def _select(name: str) -> dict:
    return {"select": {"name": name}}


def _multi_select(names: list[str]) -> dict:
    return {"multi_select": [{"name": n} for n in names]}


def _build_properties(
    job: JobPosting,
    result_analysis_text: str,
    version: str | None,
    total_score: int | None = None,
) -> dict:
    """Build a Notion properties dict containing ONLY the fields automation
    is permitted to write: 자동 채움 fields + 기술스택 + 연차요건 + 결과분석
    (+ 평가기준버전 when a version is given, + 점수 when total_score is given).

    자동화 금지 fields (우선순위/지원동기메모) are never constructed here -- they
    simply have no code path that adds them to this dict. 지원상태 is also
    never added here -- the create-only default is layered on separately in
    save(), never as part of this shared create/update payload.
    """
    properties: dict = {
        "회사명": _title(job.company),
        "직무명": _rich_text(job.position),
        "마감일": _date(job.deadline),
        "기술스택": _multi_select(match_tech_stack(job.tech_stack)),
        "연차요건": _select(classify_years_requirement(job)),
        "결과분석": _rich_text(result_analysis_text),
    }
    if job.source_url:
        # 자소설닷컴/사람인 링크(첫 번째, 중복 확인 기준) + 실제 채용 사이트 링크(두 번째, 2026-10-10 요청).
        properties["공고링크"] = _link_icons([job.source_url, job.apply_url])
    if version is not None:
        properties["평가기준버전"] = _rich_text(version)
    # 항상 명시적으로 보낸다 (total_score=None이면 {"number": None}) -- 평가 없이
    # 필터 탈락으로 기존 행을 업데이트할 때, 이전에 평가받아 남아 있던 점수가 그대로
    # 남는 걸 방지한다 (키를 생략하면 Notion update는 기존 값을 건드리지 않는다).
    properties["점수"] = _number(total_score)

    matched_size = match_company_size(job.company_size)
    if matched_size:
        properties["기업규모"] = _select(matched_size)

    matched_domain = match_domain(job.domain)
    if matched_domain:
        properties["도메인"] = _select(matched_domain)

    return properties


def _resolve_data_source_id(client, db_id: str) -> str:
    """Resolve a database ID to its (first) data source ID.

    Notion's API (2025-09+) scopes properties/queries to a "data source"
    under a database rather than the database object itself -- a database
    retrieved by ID exposes a `data_sources` list instead of `properties`
    directly. This tracker DB has exactly one data source in practice, so
    we use the first one.
    """
    db = client.databases.retrieve(database_id=db_id)
    data_sources = db.get("data_sources") or []
    if not data_sources:
        raise RuntimeError(f"Notion database {db_id} has no data sources")
    return data_sources[0]["id"]


def _link_url_of(link_icon_prop: dict) -> str | None:
    """Extract the href out of a 공고링크-shaped rich_text property value
    (the read-shape dict returned by the API), or None if it's empty."""
    runs = link_icon_prop.get("rich_text", []) if link_icon_prop else []
    if not runs:
        return None
    run = runs[0]
    return run.get("href") or run.get("text", {}).get("link", {}).get("url")


def _link_urls_of(link_icon_prop: dict) -> list[str]:
    """Every hyperlink href in a 공고링크-shaped rich_text property value, in
    order (the first one is the posting URL dedup matches on; any further
    ones are links the user added by hand)."""
    runs = link_icon_prop.get("rich_text", []) if link_icon_prop else []
    urls = []
    for run in runs:
        url = run.get("href") or (run.get("text", {}).get("link") or {}).get("url")
        if url:
            urls.append(url)
    return urls


def _has_extra_links(link_icon_prop: dict, known_urls: tuple[str | None, ...] = ()) -> bool:
    """True when the 공고링크 cell holds links beyond the posting link (first)
    and the ones save() itself writes (known_urls, i.e. apply_url) -- i.e. the
    user added extra link icons by hand (2026-10-04 사용자 요청). save() must
    not rewrite the cell then, or an update would collapse it back and
    silently drop the extra links."""
    return any(url not in known_urls for url in _link_urls_of(link_icon_prop)[1:])


def _find_existing_page(client, data_source_id: str, source_url: str, position: str) -> dict | None:
    """Find an existing row (the full query-result page dict) matching both
    source_url and position."""
    query_result = client.data_sources.query(
        data_source_id=data_source_id,
        filter={"property": "직무명", "rich_text": {"equals": position}},
    )
    for page in query_result.get("results", []):
        if _link_url_of(page["properties"].get("공고링크", {})) == source_url:
            return page
    return None


def _find_existing_page_id(client, data_source_id: str, source_url: str, position: str) -> str | None:
    """Find an existing row matching both source_url and position.

    공고링크 is stored as a rich_text hyperlink-icon, not a url property
    (2026-09-20 icon-link migration -- see _link_icon), so Notion's query
    API can no longer filter on the href server-side. Candidates are
    narrowed by 직무명 (still filterable), then matched on href in Python --
    this DB is small enough for that to be cheap, and it preserves the
    same URL+position uniqueness guarantee the old url-property filter gave
    (not URL alone -- a single group-recruiting posting, e.g. a Korean
    대기업 공동채용 notice, commonly lists many distinct roles under one
    shared URL; matching on URL alone would treat every role saved from
    that same page as "the same posting" and silently overwrite one role's
    data with another's).
    """
    page = _find_existing_page(client, data_source_id, source_url, position)
    return page["id"] if page else None


def format_public_it_summary(it_tracks: str) -> str:
    """결과분석 한 줄 요약 -- 공기업 공고를 전산 직무 유무만 기록할 때 (점수 없음)."""
    return f"[공기업] 전산직무 있음: {it_tracks}"


def save(
    job: JobPosting,
    evaluation: Evaluation | None,
    filtered_reason: list[str] | None = None,
    client=None,
    db_id: str | None = None,
    version: str = "v1.4",
    public_it_tracks: str | None = None,
) -> None:
    """Create or update a row in the 백엔드_공고_트래커 Notion DB for job.

    public_it_tracks: 공기업 공고를 점수 평가 없이 "전산 직무가 있다"는 사실만 기록할 때 쓴다
    (2026-11-28 사용자 요청: 공기업은 가산점 위주로 직접 보므로 배점은 필요 없음). evaluation
    없이 이 값만 주면 결과분석에 "[공기업] 전산직무 있음: {값}"을 쓰고 점수 칸은 비운다.

    Looks up an existing row by source_url AND position via
    _find_existing_page_id (not URL alone -- a single group-recruiting
    posting, e.g. a Korean 대기업 공동채용 notice, commonly lists many
    distinct roles under one shared URL; matching on URL alone would treat
    every role saved from that same page as "the same posting" and
    silently overwrite one row's data with another role's evaluation). If
    found, updates it; otherwise creates a new page. In both cases the
    properties payload contains only 자동 채움 + 기술스택 + 연차요건 +
    기업규모/도메인(고정 옵션 매칭 시) + 결과분석 (+ 평가기준버전) fields --
    우선순위/지원동기메모 are never included, and 지원상태 is added ONLY for a
    brand-new page (never on an update to an existing row).

    결과분석 here is only a one-line verdict summary (format_verdict_summary)
    so the table view stays scannable -- the full breakdown belongs in the
    page BODY as blocks (via format_result_analysis), which this function
    never writes; that's the caller's job. If evaluation is None
    (hard-filtered case), 결과분석 is instead "필터 탈락: {reasons}".
    """
    if client is None:
        from dotenv import load_dotenv

        load_dotenv()
        from notion_client import Client

        client = Client(auth=os.environ.get("NOTION_API_KEY"))

    if db_id is None:
        db_id = os.environ.get("NOTION_DB_ID")

    data_source_id = _resolve_data_source_id(client, db_id)

    if evaluation is not None:
        # 결과분석 프로퍼티(표에 보이는 값)는 판정 한 줄 요약만 담는다 -- 상세
        # 근거/배점/추정 기업규모·도메인 등은 format_result_analysis()로 만들어
        # 페이지 본문(블록)에만 넣는다 (2026-09-20 사용자 요청: 표에서는 판정만
        # 보이고 클릭해야 상세가 보이게). uncertain_company_size/uncertain_domain은
        # 이제 본문 블록을 쓰는 쪽(예: Claude 세션의 body-block 스크립트)에서
        # format_result_analysis()를 호출할 때 넘겨야 한다 -- save()는 더 이상
        # 그 텍스트를 어디에도 쓰지 않는다.
        result_analysis_text = format_verdict_summary(evaluation, version=version)
        total_score = sum(evaluation.scores.get(key, 0) for key, _ in SCORE_LABELS)
    elif filtered_reason or not public_it_tracks:
        reasons = ", ".join(filtered_reason or [])
        result_analysis_text = f"필터 탈락: {reasons}"
        total_score = None
    else:
        result_analysis_text = format_public_it_summary(public_it_tracks)
        total_score = None

    properties = _build_properties(job, result_analysis_text, version, total_score)

    existing_page = None
    if job.source_url:
        existing_page = _find_existing_page(client, data_source_id, job.source_url, job.position)

    if existing_page:
        # 사용자가 공고링크 칸에 링크 아이콘을 직접 더 붙여 둔 행이면 칸을 건드리지
        # 않는다 -- 다시 쓰면 아이콘 하나로 덮어써져 추가한 링크가 사라진다.
        if _has_extra_links(existing_page["properties"].get("공고링크", {}), (job.apply_url,)):
            properties.pop("공고링크", None)
        client.pages.update(page_id=existing_page["id"], properties=properties)
    else:
        # 지원상태 default is layered on ONLY here, for a brand-new row, so it
        # sorts correctly from the start -- an update to an existing row above
        # never sees this key and therefore never overwrites a value a human
        # (or a prior run) already set. If the deadline has already passed as
        # of today, default to 지원안함 instead of 관심있음 (2026-09-17 요청).
        default_status = "지원안함" if job.deadline and is_past(job.deadline) else "관심있음"
        create_properties = {**properties, "지원상태": _select(default_status)}
        client.pages.create(
            parent={"type": "data_source_id", "data_source_id": data_source_id},
            properties=create_properties,
        )
