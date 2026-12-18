import { createHash, randomBytes, timingSafeEqual } from "node:crypto";

import { boardWindow, loadApprovedMeals } from "../lib/board-data.js";
import { renderBoard } from "../lib/board-view.js";

const PASSWORD = /^[A-Za-z0-9!#$%&()*+,\-./;<=>?@[\]^_{|}~]{24,128}$/u;
const DATA_SOURCE_ID = /^(?:[0-9a-f]{32}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})$/iu;

function digest(value) {
  return createHash("sha256").update(value).digest();
}

function isAuthorized(header, password) {
  const token = typeof header === "string" && /^Basic ([A-Za-z0-9+/]{1,180}={0,2})$/i.exec(header);
  if (!token) return false;
  return timingSafeEqual(digest(Buffer.from(token[1], "base64")), digest(`board:${password}`));
}

export function createBoardHandler({
  env = process.env,
  fetchNotion = globalThis.fetch,
  now = () => new Date(),
} = {}) {
  return async function boardHandler(request, response) {
    const nonce = randomBytes(18).toString("base64");
    response.setHeader("Cache-Control", "private, no-store, max-age=0");
    response.setHeader("CDN-Cache-Control", "no-store");
    response.setHeader("Vercel-CDN-Cache-Control", "no-store");
    response.setHeader("Vary", "Authorization");
    response.setHeader("X-Content-Type-Options", "nosniff");
    response.setHeader("X-Robots-Tag", "noindex, nofollow");
    response.setHeader("Referrer-Policy", "no-referrer");
    response.setHeader("Content-Type", "text/html; charset=utf-8");
    response.setHeader("Content-Security-Policy",
      `default-src 'none'; style-src 'nonce-${nonce}'; script-src 'nonce-${nonce}'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'`);

    function finish(status, content) {
      response.statusCode = status;
      response.end(content);
    }

    const password = env.MOBILE_BOARD_PASSWORD;
    if (typeof password !== "string" || !PASSWORD.test(password)) {
      return finish(503, renderBoard({ nonce, message: "식단 보드 설정을 확인해 주세요." }));
    }
    if (!isAuthorized(request.headers?.authorization, password)) {
      response.setHeader("WWW-Authenticate", 'Basic realm="Meal board"');
      return finish(401, renderBoard({ nonce, message: "가족 계정으로 접속해 주세요." }));
    }
    if (request.method !== "GET") {
      response.setHeader("Allow", "GET");
      return finish(405, renderBoard({ nonce, message: "이 요청은 사용할 수 없어요." }));
    }

    const token = env.MOBILE_BOARD_NOTION_TOKEN;
    const id = env.MOBILE_BOARD_NOTION_DATA_SOURCE_ID;
    if (typeof token !== "string" || !token || /\s/u.test(token) || typeof id !== "string" || !DATA_SOURCE_ID.test(id)) {
      return finish(503, renderBoard({ nonce, message: "식단 보드 설정을 확인해 주세요." }));
    }

    const window = boardWindow(now());
    try {
      const meals = await loadApprovedMeals({ id, token, fetchNotion, window });
      return finish(200, renderBoard({ nonce, meals, window, fetchedAt: now() }));
    } catch {
      return finish(503, renderBoard({
        nonce,
        recoverable: true,
        message: "식단을 불러오지 못했어요. 잠시 뒤 다시 확인해 주세요.",
      }));
    }
  };
}

export default createBoardHandler();
