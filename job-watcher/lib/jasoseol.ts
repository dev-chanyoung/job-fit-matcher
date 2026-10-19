// Fetches and parses a fixed jasoseol.com job-search filter.
//
// jasoseol.com's search page is server-rendered by Next.js and ships the
// full result list as JSON inside a <script id="__NEXT_DATA__"> tag -- no
// browser/JS execution needed (confirmed live 2026-09-22 against the
// original Python prototype: perPage=100 returns every posting matching the
// filter in one request). Because the whole thing is a deterministic HTTP
// fetch + JSON parse, this module makes no LLM call.
import type { Posting } from "./types.js";

// 사용자가 실제 보고 있는 필터를 그대로 사용 (대기업/중견기업/공기업/기타, IT 관련 duty
// group, 마감 제외). 공기업은 자소설닷컴 businessTypes 값이 public_institution이다(2026-10-03
// 실제 호출로 확인 -- 공공기관 공고가 이 값으로 잡힘). 2026-10-10에 other_business_type(화면의
// "기타")을 더했다: 자소설닷컴이 대기업/중견으로 분류하지 않은 상장 SW 기업 등이 여기 들어가
// 45건 -> 61건이 된다(추가 16건 중 약 9건이 IT 개발 공고). 필터를 바꾸고 싶으면 이 상수만
// 교체하면 된다.
export const SEARCH_URL =
  "https://jasoseol.com/search?division=1%2C3%2C4" +
  "&businessTypes=big_business%2Cmiddle_market%2Cpublic_institution%2Cother_business_type" +
  "&dutyGroupIds=160%2C164%2C165%2C166%2C170%2C171%2C176%2C177%2C178%2C179%2C180%2C181%2C182" +
  "&excludeClosed=true";

// 공공기관(공기업) 공고는 IT 직군 필터 없이 따로 한 번 더 조회한다(2026-10-19). 공공기관 청년인턴은
// 직무가 "사무"/"경영지원"/"기술"처럼 올라와 IT 직군(dutyGroupIds)에 안 걸려 위 SEARCH_URL만으로는
// 빠진다(실제로 체험형 청년인턴 2건이 빠졌음). 공공기관은 마감 제외 기준 15건 안팎이라 노이즈가 작다.
export const PUBLIC_SEARCH_URL =
  "https://jasoseol.com/search?division=1%2C3%2C4" +
  "&businessTypes=public_institution" +
  "&excludeClosed=true";

const PER_PAGE = 100;
// 현재 필터는 46건(2026-10-03)이라 1페이지(perPage=100)로 충분하지만, 나중에 늘어날 경우를
// 대비한 페이지네이션 안전장치 -- 응답 구조가 깨져도 무한루프에 빠지지 않게 상한을 둔다.
const MAX_PAGES = 20;
const USER_AGENT =
  "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 " +
  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36";

const NEXT_DATA_RE =
  /<script id="__NEXT_DATA__" type="application\/json">([\s\S]*?)<\/script>/;

interface RawPosting {
  id: number;
  name: string;
  title: string;
  end_time: string | null;
  employments?: { field?: string }[];
}

async function fetchHtml(url: string): Promise<string> {
  const res = await fetch(url, { headers: { "User-Agent": USER_AGENT } });
  if (!res.ok) {
    // 실패해도 조용히 넘어가지 않는다 -- "사이트 접속 실패"를 "오늘은 신규 공고
    // 없음"으로 착각하면 안 된다 (Vercel 함수 로그에서 바로 드러나야 함).
    throw new Error(`jasoseol.com fetch failed: HTTP ${res.status}`);
  }
  return res.text();
}

function parseNextData(html: string): unknown {
  const match = NEXT_DATA_RE.exec(html);
  if (!match) {
    throw new Error(
      "__NEXT_DATA__ script tag not found -- jasoseol.com markup may have changed",
    );
  }
  return JSON.parse(match[1]);
}

interface PostingsPayload {
  data: RawPosting[];
  page: number;
  perPage: number;
  totalCount: number;
}

function extractPostings(nextData: unknown): PostingsPayload {
  const payload = (nextData as any)?.props?.pageProps?.dehydratedState
    ?.queries?.[0]?.state?.data;
  if (!payload || !Array.isArray(payload.data)) {
    throw new Error(
      "Unexpected __NEXT_DATA__ shape -- jasoseol.com response structure may have changed",
    );
  }
  return payload as PostingsPayload;
}

function normalize(raw: RawPosting): Posting {
  const fields: string[] = [];
  for (const employment of raw.employments ?? []) {
    if (employment.field && !fields.includes(employment.field)) {
      fields.push(employment.field);
    }
  }
  return {
    id: raw.id,
    source: "jasoseol",
    url: `https://jasoseol.com/recruit/${raw.id}`,
    name: raw.name,
    title: raw.title,
    fields,
    end_time: raw.end_time,
  };
}

export async function fetchAllPostings(
  url: string = SEARCH_URL,
): Promise<Posting[]> {
  const collected: RawPosting[] = [];
  let page = 1;
  let totalCount: number | null = null;

  for (;;) {
    const sep = url.includes("?") ? "&" : "?";
    const pageUrl = `${url}${sep}perPage=${PER_PAGE}&page=${page}`;
    const payload = extractPostings(parseNextData(await fetchHtml(pageUrl)));
    const items = payload.data ?? [];
    if (totalCount === null) totalCount = payload.totalCount ?? items.length;
    if (items.length === 0) break;
    collected.push(...items);
    if (collected.length >= totalCount || page >= MAX_PAGES) break;
    page += 1;
  }

  return collected.map(normalize);
}

// 일반 필터(SEARCH_URL) + 공공기관 전체(PUBLIC_SEARCH_URL)를 합치고 공고 id로 중복을 없앤다.
export async function fetchAllWatchedPostings(): Promise<Posting[]> {
  const [main, pub] = await Promise.all([
    fetchAllPostings(SEARCH_URL),
    fetchAllPostings(PUBLIC_SEARCH_URL),
  ]);
  const byId = new Map<number, Posting>();
  for (const posting of [...main, ...pub]) {
    if (!byId.has(posting.id)) byId.set(posting.id, posting);
  }
  return [...byId.values()];
}
