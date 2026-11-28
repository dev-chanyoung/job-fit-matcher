// Fetches and parses a fixed job.alio.go.kr (잡알리오, 공공기관 채용정보 시스템) search.
//
// Server-rendered HTML like saramin.co.kr: the search form posts to
// /recruit.do, and the same parameters work as a plain GET query string
// (confirmed live 2026-11-28 -- GET and POST returned the same rows), so no
// browser/JS execution is needed. Pagination is `pageNo=N`, page size is
// `pageSet` (10/20/30/40/50).
//
// Each posting row's title link is malformed markup (`<a href="..."/>제목</a>`,
// self-closing), so the title is read from the whole cell's text rather than
// from the <a> element.
import { parse } from "node-html-parser";
import type { Posting } from "./types.js";

// 목록 필터 (2026-11-28 사용자 요청).
// - 채용구분 신입(R2010) + 신입+경력(R2030)
// - 고용형태 정규직(R1010)·무기계약직(R1030)·청년인턴 체험형(R1060)·채용형(R1070).
//   비정규직(R1040, 기간제·단기계약)은 뺐다 -- 넣으면 수탁운영 특수직·기간제가 대부분이다.
//   한 공고에 고용형태가 여러 개면("비정규직 외 1") 나머지 중 하나라도 맞으면 잡힌다.
// - 진행중(ing=2)
// 표준직무(NCS)로는 거르지 않는다: 전산직을 뽑으면서 NCS에 정보통신을 안 붙인 공고가 있어서,
// 목록 전체를 받은 뒤 상세 페이지를 열어 전산 관련 단서가 있는 공고만 남긴다(findItSignals).
// 등록일 기간(s_date/e_date)을 비우면 사이트 기본값(최근 2개월)이 적용된다.
export const SEARCH_URL =
  "https://job.alio.go.kr/recruit.do?ing=2" +
  "&career=R2010&career=R2030" +
  "&work_type=R1010&work_type=R1030&work_type=R1060&work_type=R1070";

const PAGE_SIZE = 50;
const MAX_PAGES = 10;
const USER_AGENT =
  "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 " +
  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36";

async function fetchHtml(url: string): Promise<string> {
  const res = await fetch(url, { headers: { "User-Agent": USER_AGENT } });
  if (!res.ok) {
    throw new Error(`job.alio.go.kr fetch failed: HTTP ${res.status}`);
  }
  return res.text();
}

function cleanText(text: string): string {
  return text
    .replace(/&#0?39;/g, "'")
    .replace(/&quot;/g, '"')
    .replace(/&lt;/g, "<")
    .replace(/&gt;/g, ">")
    .replace(/&amp;/g, "&")
    .replace(/&nbsp;/g, " ")
    .replace(/\s+/g, " ")
    .trim();
}

// 마감일 칸은 "26.12.11" 다음에 "D-12" 같은 표시가 붙는다. 두 자리 연도라 2000년대로 본다.
// 못 알아보면 null(=미상) -- 예외를 던져 전체 스크랩을 막지 않는다.
export function parseDeadlineCell(text: string): string | null {
  const match = /(\d{2})\.(\d{1,2})\.(\d{1,2})/.exec(text);
  if (!match) return null;
  const [, yy, mm, dd] = match;
  return `20${yy}-${mm.padStart(2, "0")}-${dd.padStart(2, "0")}`;
}

// 열 순서: 체크박스(idx) / 번호 / 채용제목 / 기관명 / 근무지 / 고용형태 / 등록일 / 마감일 / 상태.
// 필수 값(idx·제목·기관명)이 없으면 null -- 그 행만 건너뛴다.
function parseRow(row: ReturnType<typeof parse>): Posting | null {
  const checkbox = row.querySelector('input[name="idxs"]');
  const idx = checkbox?.getAttribute("value");
  if (!idx || !/^\d+$/.test(idx)) return null;

  const cells = row.querySelectorAll("td");
  if (cells.length < 8) return null;

  const title = cleanText(cells[2].text);
  const name = cleanText(cells[3].text);
  if (!title || !name) return null;

  const fields: string[] = [];
  for (const value of [cleanText(cells[5].text), cleanText(cells[4].text)]) {
    if (value && !fields.includes(value)) fields.push(value);
  }

  return {
    id: parseInt(idx, 10),
    source: "jobalio",
    url: `https://job.alio.go.kr/recruitview.do?idx=${idx}`,
    name,
    title,
    fields,
    end_time: parseDeadlineCell(cells[7].text),
  };
}

export function parseListPage(html: string): Posting[] {
  const root = parse(html);
  const table = root.querySelector("table.tbl.type_03");
  if (!table) {
    throw new Error(
      "job.alio.go.kr list table (table.tbl.type_03) not found -- markup may have changed",
    );
  }
  const postings: Posting[] = [];
  for (const row of table.querySelectorAll("tbody tr")) {
    const posting = parseRow(row);
    if (posting) postings.push(posting);
  }
  return postings;
}

export async function fetchListPostings(url: string = SEARCH_URL): Promise<Posting[]> {
  const collected: Posting[] = [];
  const seen = new Set<number>();
  const sep = url.includes("?") ? "&" : "?";

  for (let page = 1; page <= MAX_PAGES; page += 1) {
    const html = await fetchHtml(`${url}${sep}pageSet=${PAGE_SIZE}&pageNo=${page}`);
    const items = parseListPage(html);
    for (const item of items) {
      if (!seen.has(item.id)) {
        seen.add(item.id);
        collected.push(item);
      }
    }
    if (items.length < PAGE_SIZE) break;
  }

  return collected;
}

// --- 상세 페이지로 전산직 여부 판단 -------------------------------------------------------

export const detailUrl = (id: number) => `https://job.alio.go.kr/recruitview.do?idx=${id}`;

export interface JobalioDetail {
  ncs: string; // 표준직무(NCS) 칸 (쉼표로 여러 개)
  workFields: string; // 근무분야 칸 (예: "일반직,전산직")
  trackNames: string[]; // 전형단계별 채용정보의 채용분야 이름 (예: "정보기술", "개인정보보호 [정규직 4급]")
  bodyText: string; // 상세요강 중 응시자격·우대내용·전형절차 (결격사유 제외)
}

// 결격사유에는 거의 모든 공고에 「정보통신망 이용촉진 및 정보보호 등에 관한 법률」이 들어가서
// 키워드 검사에서 뺀다.
const EXCLUDED_SECTIONS = new Set(["결격사유"]);

export function parseDetail(html: string): JobalioDetail {
  const root = parse(html);
  const info: Record<string, string> = {};
  for (const th of root.querySelectorAll("th")) {
    const key = cleanText(th.text);
    const td = th.nextElementSibling;
    if ((key === "표준직무(NCS)" || key === "근무분야") && td?.tagName === "TD") {
      info[key] = cleanText(td.text);
    }
  }

  const trackNames = root
    .querySelectorAll("th.interviewName")
    .map((th) => cleanText(th.text))
    .filter(Boolean);

  const parts: string[] = [];
  const tab = root.querySelector("#tab-1");
  if (tab) {
    let section = "";
    for (const child of tab.childNodes) {
      const el = child as ReturnType<typeof parse>;
      if (el.tagName === "H4") {
        section = cleanText(el.text);
      } else if (!EXCLUDED_SECTIONS.has(section)) {
        const text = cleanText(el.text ?? "");
        if (text) parts.push(text);
      }
    }
  }

  return {
    ncs: info["표준직무(NCS)"] ?? "",
    workFields: info["근무분야"] ?? "",
    trackNames,
    bodyText: parts.join(" "),
  };
}

// 영문 약어는 단어 경계로만 본다("AI"가 "MAIN" 안에서 걸리지 않게). "데이터"·"디지털"만으로는
// 너무 넓어서(데이터 입력 사무, 디지털 홍보) 빼고, 빅데이터·데이터베이스·데이터분석만 본다.
const IT_KEYWORD_RE =
  /전산|정보기술|정보화|정보보호|정보보안|정보시스템|정보통신|소프트웨어|빅데이터|데이터베이스|데이터\s?분석|인공지능|클라우드|사이버|네트워크|프로그래머|프로그래밍|개발자|(?<![A-Za-z])(?:IT|ICT|SW|AI|DB)(?![A-Za-z])/;

// 상세요강에 자주 나오지만 직무와 상관없는 고유명사·안내 문구. 키워드 검사 전에 지운다
// (실측 2026-11-28: 출연연 소개의 "과학기술정보통신부", 보훈 안내의 "취업정보시스템"에 걸렸다).
const NON_JOB_PHRASES_RE =
  /과학기술정보통신부|정보통신부|정보통신망|정보통신공사업법|취업정보시스템|채용정보시스템|잡알리오/g;

// 전산직이 있을 만한 공고인지 판단하는 근거 목록. 비어 있으면 해당 없음.
// 판단은 키워드 매칭까지다 -- 실제 지원 적합도는 job-judge 1차 분류가 본다.
export function findItSignals(title: string, detail: JobalioDetail): string[] {
  const signals: string[] = [];
  if (detail.ncs.includes("정보통신")) signals.push("NCS 정보통신");
  if (detail.workFields.includes("전산")) signals.push("근무분야 전산직");
  const keyword = (text: string) => IT_KEYWORD_RE.exec(text)?.[0];
  const inTitle = keyword(title);
  if (inTitle) signals.push(`제목: ${inTitle}`);
  const track = detail.trackNames.find((name) => IT_KEYWORD_RE.test(name));
  if (track) signals.push(`채용분야: ${track}`);
  const inBody = keyword(detail.bodyText.replace(NON_JOB_PHRASES_RE, " "));
  if (inBody) signals.push(`상세요강: ${inBody}`);
  return signals;
}

export interface CheckedEntry {
  checked_at: string;
  matched: boolean;
  signals: string[];
}

// 하루 실행에서 새로 여는 상세 페이지 수 상한 -- Vercel 함수 실행 시간 안에 끝내려고 둔다.
// 남은 공고는 다음 실행에서 이어서 확인한다(확인 기록이 없으니 다시 후보가 된다).
export const MAX_DETAIL_FETCHES = 80;
const DETAIL_CONCURRENCY = 5;

// 목록 전체를 받고, 아직 확인 안 한 공고만 상세 페이지를 열어 전산 관련 단서를 찾는다.
// checked: 예전 실행에서 확인한 결과(URL -> matched). 반환값의 postings는 단서가 있는 공고
// 전부(예전에 확인한 것 포함), newlyChecked는 이번에 새로 확인한 결과(저장은 호출부 몫).
export async function fetchItPostings(
  checked: Map<string, boolean>,
  opts: { url?: string; maxDetailFetches?: number; today?: string } = {},
): Promise<{ postings: Posting[]; newlyChecked: Record<string, CheckedEntry> }> {
  const {
    url = SEARCH_URL,
    maxDetailFetches = MAX_DETAIL_FETCHES,
    today = new Date().toISOString().slice(0, 10),
  } = opts;
  const listed = await fetchListPostings(url);

  const postings = listed.filter((p) => checked.get(p.url) === true);
  const pending = listed.filter((p) => !checked.has(p.url)).slice(0, maxDetailFetches);
  const newlyChecked: Record<string, CheckedEntry> = {};

  for (let i = 0; i < pending.length; i += DETAIL_CONCURRENCY) {
    const batch = pending.slice(i, i + DETAIL_CONCURRENCY);
    const results = await Promise.allSettled(
      batch.map(async (posting) => findItSignals(posting.title, parseDetail(await fetchHtml(posting.url)))),
    );
    results.forEach((result, j) => {
      // 상세 페이지를 못 열었으면 기록하지 않는다 -- 다음 실행에서 다시 확인한다.
      if (result.status !== "fulfilled") return;
      const posting = batch[j];
      const signals = result.value;
      newlyChecked[posting.url] = { checked_at: today, matched: signals.length > 0, signals };
      if (signals.length > 0) postings.push(posting);
    });
  }

  return { postings, newlyChecked };
}
