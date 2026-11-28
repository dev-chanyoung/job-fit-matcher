import { afterEach, describe, expect, it, vi } from "vitest";
import {
  fetchItPostings,
  fetchListPostings,
  findItSignals,
  parseDeadlineCell,
  parseDetail,
  parseListPage,
} from "../jobalio.js";

// 실제 목록 행 구조(2026-11-28)를 따른다 -- 제목 링크가 `<a .../>제목</a>`처럼 깨져 있다.
function rowHtml(opts: {
  idx: number;
  title?: string;
  org?: string;
  location?: string;
  workType?: string;
  deadline?: string;
}): string {
  const {
    idx,
    title = "2027년 신입직원 공개채용",
    org = "테스트공사",
    location = "서울 \n\t\t\t\t\t\t외 1",
    workType = "정규직",
    deadline = "26.12.11</br>\n\t\t<span class=\"orange\">D-12</span>",
  } = opts;
  return `
    <tr>
      <td style="border-left: medium none;"><label><input type="checkbox" class="ckbox idxs" name="idxs" value="${idx}" /></label></td>
      <td>44</td>
      <td class="left">
        <a href="/recruitview.do?idx=${idx}" target="_blank"/>${title}</a>
      </td>
      <td>${org}</td>
      <td>   ${location} </td>
      <td>   ${workType} </td>
      <td>2026.11.27</td>
      <td>${deadline}</td>
      <td><span class="orange"> 진행중</span></td>
    </tr>`;
}

function pageHtml(rows: string[]): string {
  return `
    <html><body>
      <table class="tbl type_01"><tbody><tr><td>검색 폼</td></tr></tbody></table>
      <table class="tbl type_03">
        <thead><tr><th>번호</th><th>채용제목</th></tr></thead>
        <tbody>${rows.join("\n")}</tbody>
      </table>
    </body></html>`;
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("parseDeadlineCell", () => {
  it("reads the two-digit-year date before the D-day marker", () => {
    expect(parseDeadlineCell("26.12.11 D-12")).toBe("2026-12-11");
    expect(parseDeadlineCell("27.1.5")).toBe("2027-01-05");
  });

  it("returns null when there is no date", () => {
    expect(parseDeadlineCell("채용시 마감")).toBeNull();
  });
});

describe("parseListPage", () => {
  it("maps each row to a Posting despite the self-closing title link", () => {
    const [posting] = parseListPage(
      pageHtml([rowHtml({ idx: 307550, title: "2026년도 A공사 정규직 채용공고", org: "A공사" })]),
    );
    expect(posting).toEqual({
      id: 307550,
      source: "jobalio",
      url: "https://job.alio.go.kr/recruitview.do?idx=307550",
      name: "A공사",
      title: "2026년도 A공사 정규직 채용공고",
      fields: ["정규직", "서울 외 1"],
      end_time: "2026-12-11",
    });
  });

  it("decodes HTML entities in titles", () => {
    const [posting] = parseListPage(pageHtml([rowHtml({ idx: 1, title: "&#039;27년 상반기 공개채용" })]));
    expect(posting.title).toBe("'27년 상반기 공개채용");
  });

  it("skips rows without a posting checkbox (e.g. the empty-result row)", () => {
    const html = pageHtml([`<tr><td colspan="9">검색된 결과가 없습니다.</td></tr>`, rowHtml({ idx: 2 })]);
    expect(parseListPage(html).map((p) => p.id)).toEqual([2]);
  });

  it("throws when the list table is missing", () => {
    expect(() => parseListPage("<html><body></body></html>")).toThrow(/markup may have changed/);
  });
});

describe("fetchListPostings", () => {
  it("stops after a page shorter than the page size", async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      status: 200,
      text: async () => pageHtml([rowHtml({ idx: 10 }), rowHtml({ idx: 11 })]),
    });
    vi.stubGlobal("fetch", fetchMock);

    const postings = await fetchListPostings("https://job.alio.go.kr/recruit.do?ing=2");

    expect(postings.map((p) => p.id)).toEqual([10, 11]);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(fetchMock.mock.calls[0][0]).toBe(
      "https://job.alio.go.kr/recruit.do?ing=2&pageSet=50&pageNo=1",
    );
  });

  it("follows pages while each one is full, without duplicating ids", async () => {
    const full = pageHtml(Array.from({ length: 50 }, (_, i) => rowHtml({ idx: 100 + i })));
    const last = pageHtml([rowHtml({ idx: 149 }), rowHtml({ idx: 200 })]);
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce({ ok: true, status: 200, text: async () => full })
      .mockResolvedValueOnce({ ok: true, status: 200, text: async () => last });
    vi.stubGlobal("fetch", fetchMock);

    const postings = await fetchListPostings();

    expect(postings).toHaveLength(51);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("throws on an HTTP error", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue({ ok: false, status: 503, text: async () => "" }));
    await expect(fetchListPostings()).rejects.toThrow(/HTTP 503/);
  });
});

function detailHtml(opts: {
  ncs?: string;
  workFields?: string;
  tracks?: string[];
  qualification?: string;
  disqualification?: string;
}): string {
  const {
    ncs = "경영.회계.사무",
    workFields = "일반직",
    tracks = ["경영관리"],
    qualification = "학력, 연령 제한 없음",
    disqualification = "「정보통신망 이용촉진 및 정보보호 등에 관한 법률」 제74조 위반자",
  } = opts;
  return `
    <html><body>
      <table><tbody>
        <tr><th>표준직무(NCS)</th><td><p>${ncs}</p></td><th>학력정보</th><td>학력무관</td></tr>
        <tr><th>근무분야</th><td>${workFields}</td><th>채용구분</th><td>신입</td></tr>
      </tbody></table>
      <div id="tab-1" class="tab-content current">
        <h4>응시자격</h4>
        <p>${qualification}</p>
        <h4>결격사유</h4>
        <p>${disqualification}</p>
        <h4>전형절차/방법</h4>
        <p>서류 - 필기 - 면접</p>
      </div>
      <div id="tab-2">
        ${tracks.map((t) => `<table><tbody><tr><th colspan="4" class="interviewName"><span></span>${t}</th></tr></tbody></table>`).join("")}
      </div>
    </body></html>`;
}

describe("parseDetail", () => {
  it("reads NCS, 근무분야, track names, and the body without 결격사유", () => {
    const detail = parseDetail(
      detailHtml({ ncs: "경영.회계.사무,정보통신", workFields: "행정직,전산직", tracks: ["경영관리", "정보기술"] }),
    );
    expect(detail.ncs).toBe("경영.회계.사무,정보통신");
    expect(detail.workFields).toBe("행정직,전산직");
    expect(detail.trackNames).toEqual(["경영관리", "정보기술"]);
    expect(detail.bodyText).toContain("학력, 연령 제한 없음");
    expect(detail.bodyText).not.toContain("정보통신망");
  });
});

describe("findItSignals", () => {
  it("matches a 전산 track even when NCS has no 정보통신", () => {
    const detail = parseDetail(detailHtml({ tracks: ["사무", "전산(6급)"] }));
    expect(findItSignals("2027년 신입직원 공개채용", detail)).toEqual(["채용분야: 전산(6급)"]);
  });

  it("matches NCS 정보통신, 근무분야 전산직, and title keywords", () => {
    const detail = parseDetail(detailHtml({ ncs: "정보통신", workFields: "전산직" }));
    expect(findItSignals("AI 체험형 인턴 채용", detail)).toEqual([
      "NCS 정보통신",
      "근무분야 전산직",
      "제목: AI",
    ]);
  });

  it("ignores ministry names and job-portal notices in the body", () => {
    const detail = parseDetail(
      detailHtml({ qualification: "과학기술정보통신부 산하 출연연구기관. 국가보훈처 취업정보시스템 참조" }),
    );
    expect(findItSignals("정규직 의사직 상시 모집", detail)).toEqual([]);
  });

  it("ignores the 정보통신망법 clause in 결격사유 and English words containing IT/AI", () => {
    const detail = parseDetail(detailHtml({ qualification: "MAIN office, EDITOR 경력 무관" }));
    expect(findItSignals("행정직 신입 채용", detail)).toEqual([]);
  });
});

describe("fetchItPostings", () => {
  const list = pageHtml([rowHtml({ idx: 1 }), rowHtml({ idx: 2 }), rowHtml({ idx: 3 }), rowHtml({ idx: 4 })]);
  const url = (idx: number) => `https://job.alio.go.kr/recruitview.do?idx=${idx}`;

  it("opens details only for unchecked postings and keeps the matched ones", async () => {
    const fetchMock = vi.fn(async (requested: string) => {
      if (requested.includes("recruit.do")) return { ok: true, status: 200, text: async () => list };
      const body = requested.endsWith("idx=3")
        ? detailHtml({ tracks: ["전산"] })
        : detailHtml({});
      return { ok: true, status: 200, text: async () => body };
    });
    vi.stubGlobal("fetch", fetchMock);

    // 1은 예전에 해당 있음, 2는 예전에 해당 없음으로 확인됨.
    const checked = new Map([[url(1), true], [url(2), false]]);
    const { postings, newlyChecked } = await fetchItPostings(checked, { today: "2026-11-28" });

    expect(postings.map((p) => p.id)).toEqual([1, 3]);
    expect(newlyChecked).toEqual({
      [url(3)]: { checked_at: "2026-11-28", matched: true, signals: ["채용분야: 전산"] },
      [url(4)]: { checked_at: "2026-11-28", matched: false, signals: [] },
    });
    const detailCalls = fetchMock.mock.calls.filter(([u]) => u.includes("recruitview"));
    expect(detailCalls.map(([u]) => u)).toEqual([url(3), url(4)]);
  });

  it("does not record a posting whose detail page failed, so it is retried next run", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (requested: string) =>
        requested.includes("recruit.do")
          ? { ok: true, status: 200, text: async () => pageHtml([rowHtml({ idx: 9 })]) }
          : { ok: false, status: 500, text: async () => "" },
      ),
    );
    const { postings, newlyChecked } = await fetchItPostings(new Map());
    expect(postings).toEqual([]);
    expect(newlyChecked).toEqual({});
  });

  it("caps the number of detail pages opened per run", async () => {
    const fetchMock = vi.fn(async (requested: string) => ({
      ok: true,
      status: 200,
      text: async () => (requested.includes("recruit.do") ? list : detailHtml({})),
    }));
    vi.stubGlobal("fetch", fetchMock);
    const { newlyChecked } = await fetchItPostings(new Map(), { maxDetailFetches: 2 });
    expect(Object.keys(newlyChecked)).toEqual([url(1), url(2)]);
  });
});
