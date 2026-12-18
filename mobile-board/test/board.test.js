import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

import { createBoardHandler } from "../api/board.js";
import { boardWindow } from "../lib/board-data.js";

const NOW = new Date("2026-12-19T15:20:00Z"); // Sunday morning in Seoul.
const ENV = {
  MOBILE_BOARD_PASSWORD: "fixture-password-123456789",
  MOBILE_BOARD_NOTION_TOKEN: "fixture-notion-token",
  MOBILE_BOARD_NOTION_DATA_SOURCE_ID: "00000000-0000-4000-8000-000000000001",
};
const AUTH = "Basic " + Buffer.from("board:" + ENV.MOBILE_BOARD_PASSWORD).toString("base64");

function page(day, meal, status, menu, owner = "배우자", other = {}) {
  return { object: "page", properties: {
    날짜: { date: { start: day } },
    끼니: { select: { name: meal } },
    상태: { select: { name: status } },
    메뉴: { title: [{ plain_text: menu }] },
    담당: { select: { name: owner } },
    "첫째 반응": { select: { name: "공개하면 안 되는 반응" } },
    레시피: { url: "https://example.invalid/private" },
  }, ...other };
}

function fixtureResponse(results, extra = {}) {
  return Response.json({ results, has_more: false, ...extra });
}

async function request(handler, { authorization = AUTH, method = "GET", url = "/" } = {}) {
  const headers = new Map();
  const response = { setHeader: (key, value) => headers.set(key, value), end: (body) => { response.body = body; } };
  await handler({ headers: { authorization }, method, url }, response);
  return { headers, status: response.statusCode, body: response.body };
}

function makeHandler(fetchNotion, env = ENV) {
  return createBoardHandler({ env, now: () => NOW, fetchNotion });
}

test("KST keeps Sunday in this week and Monday in tomorrow", () => {
  const window = boardWindow(NOW);
  assert.deepEqual([window.from, window.today, window.tomorrow, window.through], [
    "2026-12-14", "2026-12-20", "2026-12-21", "2026-12-21",
  ]);
  assert.equal(window.week.length, 7);
  assert.equal(boardWindow(new Date("2026-12-20T15:00:00Z")).from, "2026-12-21");
  assert.equal(boardWindow(new Date("2026-12-31T14:59:59Z")).tomorrow, "2027-01-01");
});

test("unauthenticated root and direct route make no Notion requests", async () => {
  const handler = makeHandler(() => assert.fail("Notion must not be called"));
  for (const url of ["/", "/api/board", "/api/board?authorization=" + AUTH]) {
    for (const authorization of ["", "Basic YQ==", "Bearer test"]) {
      const result = await request(handler, { url, authorization });
      assert.equal(result.status, 401);
      assert.equal(result.headers.get("WWW-Authenticate"), 'Basic realm="Meal board"');
      assert.match(result.headers.get("Cache-Control"), /no-store/);
      assert.doesNotMatch(result.body, /\[아침\]|\[저녁\]/);
    }
  }
});

test("missing configuration fails closed and write methods are disallowed", async () => {
  const failIfRead = () => assert.fail("Notion must not be called");
  const noPassword = makeHandler(failIfRead, {});
  const noNotion = makeHandler(failIfRead, { MOBILE_BOARD_PASSWORD: ENV.MOBILE_BOARD_PASSWORD });
  assert.equal((await request(noPassword)).status, 503);
  assert.equal((await request(noNotion)).status, 503);
  assert.equal((await request(makeHandler(failIfRead), { method: "POST" })).status, 405);
});

test("server queries only required Notion columns and renders approved, safe roles", async () => {
  const handler = makeHandler((url, options) => {
    assert.equal(url.origin, "https://api.notion.com");
    assert.match(url.pathname, /^\/v1\/data_sources\/[^/]+\/query$/);
    assert.deepEqual(url.searchParams.getAll("filter_properties"), ["날짜", "끼니", "상태", "메뉴", "담당"]);
    assert.equal(options.method, "POST");
    assert.equal(options.headers["Notion-Version"], "2025-09-03");
    assert.equal(options.headers.Authorization, "Bearer " + ENV.MOBILE_BOARD_NOTION_TOKEN);
    assert.equal(options.redirect, "error");
    const { filter } = JSON.parse(options.body);
    assert.equal(filter.and[0].date.on_or_after, "2026-12-14");
    assert.equal(filter.and[1].date.on_or_before, "2026-12-21");
    assert.deepEqual(filter.and[2].or.map(({ select }) => select.equals), ["계획", "확정", "변경", "외식"]);
    return fixtureResponse([
      page("2026-12-18", "저녁", "확정", "된장국"),
      page("2026-12-20", "아침", "계획", "[아침] 달걀 토스트", "H" + "J"),
      page("2026-12-20", "저녁", "외식", "보여 주지 않는 이전 메뉴"),
      page("2026-12-21", "아침", "변경", "닭죽 & <매운맛>", "안전한 역할이 아닌 이름"),
      page("2026-12-21", "저녁", "초안", "미승인 메뉴"),
      page("2026-12-21", "저녁", "계획", "휴지통 메뉴", "미정", { in_trash: true }),
      page("2026-12-22", "저녁", "계획", "범위 밖 메뉴"),
      page("2026-12-19", "아침", "계획", "메뉴 http://example.invalid/private"),
    ]);
  });
  const result = await request(handler);
  assert.equal(result.status, 200);
  assert.match(result.headers.get("Cache-Control"), /private, no-store/);
  assert.equal(result.headers.get("CDN-Cache-Control"), "no-store");
  assert.equal(result.headers.get("Vercel-CDN-Cache-Control"), "no-store");
  assert.match(result.headers.get("Content-Security-Policy"), /frame-ancestors 'none'/);
  assert.match(result.body, /오늘.*12월 20일 \(일\)/);
  assert.match(result.body, /내일.*12월 21일 \(월\)/);
  assert.match(result.body, /달걀 토스트/);
  assert.match(result.body, /담당 본인/);
  assert.match(result.body, /담당 배우자/);
  assert.match(result.body, /담당 미정/);
  assert.match(result.body, />외식</);
  assert.match(result.body, /닭죽 &amp; &lt;매운맛&gt;/);
  assert.match(result.body, /확정 메뉴 없음/);
  assert.match(result.body, /이번 주 나머지 식단/);
  assert.doesNotMatch(result.body, /미승인 메뉴|휴지통 메뉴|범위 밖 메뉴|이전 메뉴|example\.invalid|공개하면 안 되는 반응|안전한 역할이 아닌 이름|fixture-notion-token/);
});

test("duplicate slots across pages do not display conflicting data", async () => {
  let calls = 0;
  const handler = makeHandler((_url, { body }) => {
    calls++;
    if (!JSON.parse(body).start_cursor) {
      return fixtureResponse([page("2026-12-20", "저녁", "계획", "중복 가")], {
        has_more: true, next_cursor: "next",
      });
    }
    assert.equal(JSON.parse(body).start_cursor, "next");
    return fixtureResponse([
      page("2026-12-20", "저녁", "계획", "중복 나"),
      page("2026-12-20", "아침", "계획", "달걀 토스트"),
    ]);
  });
  const { body, status } = await request(handler);
  assert.equal(calls, 2);
  assert.equal(status, 200);
  assert.doesNotMatch(body, /중복 가|중복 나/);
  assert.match(body, /달걀 토스트/);
});

test("fresh read picks up updates and the open page refreshes every three minutes", async () => {
  let menu = "주먹밥";
  const handler = makeHandler(() => fixtureResponse([page("2026-12-20", "아침", "계획", menu)]));
  const initial = await request(handler);
  assert.match(initial.body, /주먹밥/);
  assert.match(initial.body, /setInterval\(refreshBoard, 180000\)/);
  assert.match(initial.body, /addEventListener\("visibilitychange", refreshBoard\)/);
  menu = "계란밥";
  const next = await request(handler);
  assert.match(next.body, /계란밥/);
  assert.doesNotMatch(next.body, /주먹밥/);
});

test("failed or malformed Notion responses retain a generic recoverable message", async () => {
  for (const fetchNotion of [
    () => new Response("provider-token", { status: 500 }),
    () => { throw new Error("provider-token"); },
    () => Response.json({ results: "provider-token", has_more: false }),
  ]) {
    const result = await request(makeHandler(fetchNotion));
    assert.equal(result.status, 503);
    assert.match(result.body, /식단을 불러오지 못했어요/);
    assert.match(result.body, /setInterval/);
    assert.doesNotMatch(result.body, /provider-token/);
  }
});

test("deployment exposes a protected handler and an empty static directory", () => {
  const config = JSON.parse(readFileSync(new URL("../vercel.json", import.meta.url)));
  assert.equal(config.outputDirectory, "public");
  assert.deepEqual(config.rewrites, [{ source: "/", destination: "/api/board" }]);
});
