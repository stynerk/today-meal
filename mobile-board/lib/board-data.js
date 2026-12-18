const KST_DATE = new Intl.DateTimeFormat("en-CA", {
  timeZone: "Asia/Seoul", year: "numeric", month: "2-digit", day: "2-digit",
});
const WEEKDAYS = ["일", "월", "화", "수", "목", "금", "토"];
const STATUSES = ["계획", "확정", "변경", "외식"];
const MEALS = ["아침", "저녁"];
const COLUMNS = ["날짜", "끼니", "상태", "메뉴", "담당"];
const DAY = /^\d{4}-\d{2}-\d{2}$/;
const MEAL_PREFIX = /^(?:\s*\[(?:아침|저녁)\]\s*)+/;
const PRIVATE_REFERENCE =
  /@|https?\s*[:：]|www\.|\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b|\b[0-9a-f]{32}\b|(?:\d[\s.\-()]*){9,}|(?:실명|이름)\s*[:：=]|(?:첫째|둘째|아이)\s*[(（:]|[가-힣]{2,4}(?:님|군|양)(?=\s|[,.!?]|$)/i;

function addDays(day, count) {
  const next = new Date(`${day}T00:00:00Z`);
  next.setUTCDate(next.getUTCDate() + count);
  return next.toISOString().slice(0, 10);
}

export function boardWindow(now) {
  const parts = Object.fromEntries(KST_DATE.formatToParts(now).map(({ type, value }) => [type, value]));
  const today = `${parts.year}-${parts.month}-${parts.day}`;
  const tomorrow = addDays(today, 1);
  const weekday = new Date(`${today}T00:00:00Z`).getUTCDay();
  const from = addDays(today, -((weekday + 6) % 7));
  const week = Array.from({ length: 7 }, (_, offset) => addDays(from, offset));
  return { today, tomorrow, from, through: tomorrow > week[6] ? tomorrow : week[6], week };
}

export function dateLabel(day) {
  const date = new Date(`${day}T00:00:00Z`);
  return `${date.getUTCMonth() + 1}월 ${date.getUTCDate()}일 (${WEEKDAYS[date.getUTCDay()]})`;
}

function mealFromPage(page, { from, through }) {
  if (page?.object !== "page" || page.archived || page.in_trash) return null;
  const properties = page.properties;
  const dateStart = properties?.["날짜"]?.date?.start;
  const day = typeof dateStart === "string" ? dateStart.split("T", 1)[0] : "";
  const meal = properties?.["끼니"]?.select?.name;
  const status = properties?.["상태"]?.select?.name;
  if (!DAY.test(day) || day < from || day > through || !MEALS.includes(meal) || !STATUSES.includes(status)) {
    return null;
  }

  const title = properties?.["메뉴"]?.title;
  const menu = (Array.isArray(title) ? title.map((item) => item?.plain_text || item?.text?.content || "").join("") : "")
    .replace(MEAL_PREFIX, "").replace(/\s+/gu, " ").trim();
  if (status !== "외식" && (!menu || PRIVATE_REFERENCE.test(menu))) return null;

  const name = properties?.["담당"]?.select?.name;
  const owner = name === "H" + "J" ? "본인" : name === "배우자" ? name : "미정";
  return { day, meal, menu: status === "외식" ? "외식" : menu, owner, eatingOut: status === "외식" };
}

export async function loadApprovedMeals({ id, token, fetchNotion, window }) {
  const url = new URL(`https://api.notion.com/v1/data_sources/${id}/query`);
  for (const column of COLUMNS) url.searchParams.append("filter_properties", column);
  const filter = { and: [
    { property: "날짜", date: { on_or_after: window.from } },
    { property: "날짜", date: { on_or_before: window.through } },
    { or: STATUSES.map((name) => ({ property: "상태", select: { equals: name } })) },
  ] };
  const meals = new Map();
  const duplicates = new Set();
  const cursors = new Set();
  const signal = AbortSignal.timeout(8000);
  let cursor;

  do {
    const response = await fetchNotion(url, {
      method: "POST",
      headers: {
        Authorization: `Bearer ${token}`,
        "Content-Type": "application/json",
        "Notion-Version": "2025-09-03",
      },
      body: JSON.stringify({ filter, page_size: 100, start_cursor: cursor }),
      cache: "no-store",
      redirect: "error",
      signal,
    });
    if (!response.ok) throw new Error("Notion query failed");
    const page = await response.json();
    if (!Array.isArray(page?.results) || typeof page.has_more !== "boolean") {
      throw new Error("Invalid Notion query result");
    }
    for (const row of page.results) {
      const entry = mealFromPage(row, window);
      if (!entry) continue;
      const slot = `${entry.day}:${entry.meal}`;
      if (meals.has(slot)) duplicates.add(slot);
      meals.set(slot, entry);
    }
    if (!page.has_more) break;
    cursor = page.next_cursor;
    if (typeof cursor !== "string" || !cursor || cursors.has(cursor) || cursors.size === 4) {
      throw new Error("Invalid Notion pagination");
    }
    cursors.add(cursor);
  } while (cursor);

  // A duplicate slot is ambiguous. Keep the remaining approved meals visible.
  for (const slot of duplicates) meals.delete(slot);
  return meals;
}
