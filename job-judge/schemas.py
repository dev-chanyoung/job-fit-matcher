"""Pydantic v2 data models for job-judge (see docs blueprint section 3)."""

from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator

# Evaluation.scores 항목별 배점 상한 (CLAUDE.md "4. 평가" 절과 동일한 배점).
# Evaluation은 정확히 이 5개 키만 허용하고, 각 값은 0~상한 범위여야 한다 -- 누락된
# 키, 오타 키, 범위를 벗어난 값(음수/상한 초과)은 모두 검증 실패로 거절한다.
SCORE_CAPS: dict[str, int] = {
    "필수요건_충족": 30,
    "기술스택_일치": 25,
    "업무내용_일치": 20,
    "우대사항": 15,
    "도메인_연관성": 10,
}


class JobPosting(BaseModel):
    company: str
    position: str
    source_url: Optional[str] = None
    # 실제 채용 사이트(회사 채용 페이지) 링크. source_url이 자소설닷컴/사람인 링크일 때 공고링크 칸에
    # 두 번째 링크 아이콘으로 같이 걸린다 (첫 링크는 항상 source_url -- 중복 확인 기준).
    apply_url: Optional[str] = None
    fetched_at: str  # ISO timestamp
    employment_type: Optional[str] = None  # 신입/경력/인턴 등
    required_years: Optional[str] = None
    education_requirement: Optional[str] = None
    location: Optional[str] = None
    company_size: Optional[str] = None  # 스타트업/중견기업/대기업/공기업 (Notion 고정 옵션과 매칭 시에만 컬럼에 반영)
    domain: Optional[str] = None  # 커머스/핀테크/금융/제조/자동차/IT서비스/통신 (Notion 고정 옵션과 매칭 시에만 컬럼에 반영)
    must_have: list[str] = Field(default_factory=list)
    nice_to_have: list[str] = Field(default_factory=list)
    tech_stack: list[str] = Field(default_factory=list)
    responsibilities: list[str] = Field(default_factory=list)
    deadline: Optional[str] = None
    # --- 공공기관/공기업 공고에서 자주 보는 항목 (2026-10-17 추가) -------------------------
    # 전부 선택 필드다: 사기업 공고는 비워 두면 되고, 기존 JSON/테스트/Notion 저장 흐름은
    # 그대로 동작한다. 본문에 없으면 추측하지 말고 None/빈 목록 + missing_fields에 기록한다.
    # 직렬/직급 원문 (예: "전산 6급", "일반직 7급 전산").
    job_series: Optional[str] = None
    # 채용 방식 (예: "공개경쟁", "경력경쟁", "제한경쟁(보훈)", "체험형 인턴").
    hiring_track: Optional[str] = None
    # 채용 인원 -- 공고에 명시된 이 직렬의 인원. 통합공고에서 직렬별로 안 갈리면 None.
    headcount: Optional[int] = None
    # 어학 기준 원문 (예: "TOEIC 700점 이상") 과 그 성격. "필수"면 미충족 시 서류 단계에서
    # 막히고, "가점"이면 점수가 없어도 지원은 된다. 기준이 없으면 "없음".
    language_requirement: Optional[str] = None
    language_requirement_type: Optional[Literal["필수", "가점", "없음"]] = None
    # 한국사능력검정 요건/가점 원문 (예: "3급 이상 필수", "가점 5점").
    korean_history: Optional[str] = None
    # 응시 필수 자격증 / 가점 자격증 (예: ["정보처리기사"] / ["컴퓨터활용능력 1급"]).
    certifications_required: list[str] = Field(default_factory=list)
    certifications_preferred: list[str] = Field(default_factory=list)
    # 필기시험 과목 (예: ["NCS 직업기초능력", "자료구조", "데이터베이스"]).
    exam_subjects: list[str] = Field(default_factory=list)
    # 체험형 인턴 경력 등 공공기관 인턴 가점 조건 원문 -- "수료"인지 "참여"인지 문구 그대로.
    intern_bonus: Optional[str] = None
    missing_fields: list[str] = Field(default_factory=list)  # 본문에서 못 찾은 항목


class Evidence(BaseModel):
    jd_requirement: str
    profile_basis: str
    match_level: Literal["강함", "일부", "미확인", "없음"]


class Evaluation(BaseModel):
    verdict: Literal["적극 지원", "지원 고려", "보류"]
    scores: dict[str, int]  # SCORE_CAPS의 5개 키, 각 0~해당 상한 범위 (아래 validator가 강제)
    # 2~4문장짜리 총평 -- evidence/gaps/risks를 다시 나열하지 않고 판정 이유를 압축 요약한다
    # (2026-09-23 사용자 요청). format_result_analysis()가 "(참고) 배점:" 바로 위에 "총평: "으로
    # 붙인다. 채워지지 않으면(빈 문자열) 그 줄 자체를 생략한다 -- 기존 데이터 호환을 위해 기본값은
    # 빈 문자열이지만, 새로 작성하는 Evaluation은 항상 채운다.
    summary: str = ""
    evidence: list[Evidence] = Field(default_factory=list)
    gaps: list[str] = Field(default_factory=list)
    cover_letter_topics: list[str] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)
    evidence_quality: Literal["근거 충분", "일부 부족", "자료 부족"]
    # 카테고리별 점수 계산 근거를 한 줄로 남기는 선택 필드 (2026-09-19). 예:
    # "Java 100%x2, Spring 75%x2, Redis 25%x1 -> 75% -> 18.75/25 -> 19점".
    # SCORE_CAPS 키가 아닌 카테고리는 거절하지만, 항목 전체를 채울 필요는 없다
    # (요구사항이 하나뿐이라 계산이랄 게 없는 카테고리는 생략 가능).
    score_breakdown: dict[str, str] = Field(default_factory=dict)

    @field_validator("scores")
    @classmethod
    def _validate_scores(cls, v: dict[str, int]) -> dict[str, int]:
        expected = set(SCORE_CAPS)
        actual = set(v)
        if actual != expected:
            problems = []
            missing = expected - actual
            extra = actual - expected
            if missing:
                problems.append(f"누락된 키: {sorted(missing)}")
            if extra:
                problems.append(f"알 수 없는 키: {sorted(extra)}")
            raise ValueError("scores는 정확히 5개 항목이어야 합니다 -- " + ", ".join(problems))
        for key, cap in SCORE_CAPS.items():
            value = v[key]
            if not (0 <= value <= cap):
                raise ValueError(f"{key}는 0~{cap} 범위여야 합니다 (받은 값: {value})")
        return v

    @field_validator("score_breakdown")
    @classmethod
    def _validate_score_breakdown_keys(cls, v: dict[str, str]) -> dict[str, str]:
        unknown = set(v) - set(SCORE_CAPS)
        if unknown:
            raise ValueError(f"score_breakdown에 알 수 없는 키가 있습니다: {sorted(unknown)}")
        return v
