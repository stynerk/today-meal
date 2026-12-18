import { dateLabel } from "./board-data.js";

const styles = `
:root {
  color-scheme: light;
  --paper: #f7f4ea;
  --surface: #fffcf4;
  --ink: #232c24;
  --quiet: #52604e;
  --green: #205c42;
  --line: #d4d9c8;
  --type: "Pretendard", "Apple SD Gothic Neo", "Malgun Gothic", system-ui, sans-serif;
}
* { box-sizing: border-box; }
html, body { margin: 0; }
body {
  color: var(--ink);
  background: var(--paper);
  font: 1rem/1.5 var(--type);
  word-break: keep-all;
  overflow-wrap: anywhere;
}
main {
  max-width: 36rem;
  margin-inline: auto;
  padding: 1.25rem 1rem 2rem;
}
header {
  padding-block-end: .65rem;
  border-block-end: 2px solid var(--green);
}
h1, h2, p { margin: 0; }
h1 { font-size: 1.75rem; line-height: 1.2; letter-spacing: -.04em; }
#update-status {
  min-height: 1.3rem;
  margin-block-start: .3rem;
  color: var(--quiet);
  font-size: .8125rem;
  font-variant-numeric: tabular-nums;
}
.day { margin-block-start: 1rem; }
.day h2 {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: .4rem;
  margin-block-end: .28rem;
  font-size: 1.125rem;
}
time { color: var(--quiet); font-size: .8125rem; font-weight: 500; }
ul { margin: 0; padding: 0; list-style: none; border-block-start: 1px solid var(--line); }
li {
  display: grid;
  grid-template-columns: 2.85rem minmax(0, 1fr) auto;
  align-items: baseline;
  gap: .375rem;
  min-height: 2.625rem;
  padding: .54rem .38rem;
  border-block-end: 1px solid var(--line);
  background: var(--surface);
}
.meal { color: var(--green); font-weight: 750; font-size: .8125rem; }
.menu { min-width: 0; font-size: .9375rem; font-weight: 650; }
.owner { color: var(--quiet); font-size: .8125rem; white-space: nowrap; }
.empty .menu { color: var(--quiet); font-weight: 450; }
details { margin-block-start: .65rem; }
summary {
  display: list-item;
  min-height: 44px;
  padding: .7rem .25rem;
  color: var(--green);
  font-size: .9375rem;
  font-weight: 700;
  cursor: pointer;
}
summary:focus-visible { outline: 2px solid var(--green); outline-offset: 3px; }
.message { margin-block-start: 1rem; color: var(--quiet); }
`;

const refresh = `
let pending = false;
async function refreshBoard() {
  if (pending || document.hidden) return;
  pending = true;
  try {
    const response = await fetch(location.pathname, { cache: "no-store" });
    if (response.status === 401 || response.status === 403) {
      document.getElementById("board").textContent = "";
      document.getElementById("update-status").textContent = "다시 접속해 주세요.";
      return;
    }
    if (!response.ok) throw new Error();
    const replacement = new DOMParser().parseFromString(await response.text(), "text/html");
    const updated = replacement.getElementById("board");
    if (!updated) throw new Error();
    const current = document.getElementById("board");
    if (current.querySelector("details[open]")) {
      const details = updated.querySelector("details");
      if (details) details.open = true;
    }
    const focusWasOnSummary = document.activeElement === current.querySelector("summary");
    current.replaceWith(updated);
    if (focusWasOnSummary) updated.querySelector("summary")?.focus({ preventScroll: true });
    document.getElementById("update-status").textContent =
      replacement.getElementById("update-status").textContent;
  } catch {
    document.getElementById("update-status").textContent = "최신 식단을 확인하지 못했어요.";
  } finally {
    pending = false;
  }
}
setInterval(refreshBoard, 180000);
document.addEventListener("visibilitychange", refreshBoard);
`;

const KST_TIME = new Intl.DateTimeFormat("ko-KR", {
  timeZone: "Asia/Seoul", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
});
const MEALS = ["아침", "저녁"];
const HTML_ENTITY = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
function escape(value) {
  return value.replace(/[&<>"']/g, (symbol) => HTML_ENTITY[symbol]);
}

function renderDay(day, label, meals, compact = false) {
  const date = `<time datetime="${day}">${dateLabel(day)}</time>`;
  const items = MEALS.map((meal) => {
    const slot = meals.get(`${day}:${meal}`);
    if (!slot && compact) return "";
    return `<li${slot ? "" : ' class="empty"'}>
      <span class="meal">[${meal}]</span>
      <span class="menu">${slot ? escape(slot.menu) : "확정 메뉴 없음"}</span>
      ${slot ? `<span class="owner" aria-label="담당 ${escape(slot.owner)}">${escape(slot.owner)}</span>` : ""}
    </li>`;
  }).join("");
  return `<section class="day" aria-labelledby="day-${day}">
    <h2 id="day-${day}">${label} ${date}</h2>
    <ul role="list">${items}</ul>
  </section>`;
}

export function renderBoard({ nonce, meals, window, fetchedAt, message, recoverable = false }) {
  let contents = `<p class="message">${escape(message || "")}</p>`;
  if (meals) {
    const { today, tomorrow, week } = window;
    const remaining = week.filter((day) => day !== today && day !== tomorrow &&
      MEALS.some((meal) => meals.has(`${day}:${meal}`)));
    contents = renderDay(today, "오늘", meals) + renderDay(tomorrow, "내일", meals);
    if (remaining.length) {
      contents += `<details><summary>이번 주 나머지 식단</summary>${remaining.map(
        (day) => renderDay(day, "", meals, true),
      ).join("")}</details>`;
    }
  }

  return `<!doctype html>
<html lang="ko">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>우리 집 식단</title>
  <style nonce="${nonce}">${styles}</style>
</head>
<body>
  <main>
    <header>
      <h1>우리 집 식단</h1>
      <p id="update-status" role="status">${fetchedAt ? `${KST_TIME.format(fetchedAt)} 기준` : ""}</p>
    </header>
    <div id="board">${contents}</div>
  </main>
  ${meals || recoverable ? `<script nonce="${nonce}">${refresh}</script>` : ""}
</body>
</html>`;
}
