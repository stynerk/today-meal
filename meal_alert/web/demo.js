const fileNames = {
  initial: '02-shopping-approved',
  alternate: 'alternate',
  silence: '05-silence',
  correction: '06-preference',
  once: 'correction-once',
};
const recordPath = (key) => `/replays/${fileNames[key]}.json`;
const byId = (id) => document.getElementById(id);
const show = (id, visible = true) => { byId(id).hidden = !visible; };
const setText = (id, text) => { byId(id).textContent = text; };
const listText = (items, fallback = '없음') => items.join(', ') || fallback;

function setList(id, lines) {
  byId(id).replaceChildren(...lines.map((line) => {
    const item = document.createElement('li');
    item.textContent = line;
    return item;
  }));
}

async function loadRecord(key) {
  const response = await fetch(recordPath(key));
  if (!response.ok) throw new Error('Replay record is unavailable');
  const record = await response.json();
  if (record.source !== 'synthetic-replay' || !Array.isArray(record.trace)) {
    throw new Error('Replay record is invalid');
  }
  return record.trace;
}

// Pair each proposal with the read in the same event that preceded it.
function readMenus(trace) {
  const menus = [];
  let read;
  let cause;
  for (const entry of trace) {
    if (entry.action === 'event_received') {
      read = undefined;
      cause = undefined;
    }
    if (entry.action === 'alternate_requested' || entry.action === 'text_reply_received') {
      cause = entry.action;
    }
    if (entry.action === 'tool_called' && entry.details.tool === 'read_household') {
      read = entry.details.result;
    }
    if (entry.action === 'proposal_prepared') {
      if (!read) throw new Error('Proposal has no inventory read');
      menus.push({ meal: entry.details.proposal, read, cause });
    }
  }
  return menus;
}

let examples;
let shown;
let usedAlternate = false;
let confirmed = false;
let approved = [];
function setStatus(text, focus = false) {
  show('feedback', Boolean(text));
  setText('feedback', text);
  if (focus && text) byId('feedback').focus({ preventScroll: true });
}

function excludedText(view) {
  const names = view.read.excluded_menus;
  if (!names.length) return '처음 제안이라 뺀 메뉴 없음';
  const label = listText(names);
  if (view.cause === 'alternate_requested') {
    return `이전 메뉴 ${label} 제외. 가상 사용자가 ‘다른 메뉴’를 요청했어요.`;
  }
  if (view.cause === 'text_reply_received') {
    return `${label}의 원래 조리법을 글 요청에 맞게 바꿨어요.`;
  }
  return `제외 목록에는 ${label} 메뉴가 있어요. 이유는 기록에 없어요.`;
}

function showProposal(view, source, label, { allowMenuActions = false } = {}) {
  shown = view;
  const { meal, read } = view;
  setText('proposal-label', label);
  setText('menu', meal.menu);
  setText('reason', meal.reason);
  setText('available', listText(meal.available));
  setText('missing', listText(meal.missing, '살 재료가 없어요'));
  setText('minutes', `${meal.minutes}분`);
  setList('steps', meal.steps);
  setList('read-information', [
    `확인한 재고: ${listText(read.inventory.confirmed)}`,
    `냉동 재고: ${listText(read.inventory.freezer)}`,
    `추정 재고: ${listText(read.inventory.uncertain)}`,
    `가족 취향: ${listText(read.preferences, '기록 없음')}`,
    `최근 메뉴 반응: ${listText(read.recent_feedback.map(({ menu }) => menu), '기록 없음')}`,
  ]);
  setText('considered', meal.reason);
  setText('excluded', excludedText(view));
  byId('decision-source').href = recordPath(source);
  byId('why').open = false;
  show('proposal');
  show('menu-actions', allowMenuActions);
  byId('menu').focus({ preventScroll: true });
}

function renderShopping() {
  show('shopping-empty', approved.length === 0);
  setList('approved', approved);
  show('clear-shopping', approved.length > 0);
}

function reset() {
  usedAlternate = false;
  confirmed = false;
  approved = [];
  shown = undefined;
  for (const id of [
    'clock', 'progress', 'proposal', 'shopping-question', 'shopping-list',
    'correction', 'rewrite', 'recorded-reply', 'preference', 'restart',
  ]) show(id, false);
  show('correction-open');
  setText('correction-explainer', '별도 접시를 부탁한 다른 가상 가족의 예시도 볼 수 있어요.');
  setStatus('');
  show('preview');
  byId('other').disabled = false;
  byId('start').disabled = false;
  byId('start').focus();
}

const pause = (duration) => new Promise((resolve) => setTimeout(resolve, duration));

async function start() {
  byId('start').disabled = true;
  show('preview', false);
  show('clock');
  setText('clock-time', '17:29');
  setText('clock-label', '저녁 제안 시각');
  byId('experience').scrollIntoView({ block: 'nearest' });
  const reduced = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  const duration = reduced ? 100 : 230;
  await pause(duration);
  setText('clock-time', examples.initial.meal.event.scheduled_at.slice(11, 16));
  show('progress');
  const steps = [...byId('progress').children];
  for (const step of steps) {
    step.setAttribute('aria-current', 'step');
    await pause(duration);
    step.removeAttribute('aria-current');
  }
  show('progress', false);
  showProposal(examples.initial, 'initial', '오늘 저녁 제안', { allowMenuActions: true });
  show('shopping-list');
  renderShopping();
  show('correction');
  show('restart');
}

function accept() {
  confirmed = true;
  show('menu-actions', false);
  const items = shown.meal.shopping_items;
  setStatus('이 메뉴로 할게요.', items.length === 0);
  show('shopping-question', items.length > 0);
  if (items.length) {
    setList('needed', items.map(({ name }) => name));
    byId('add-shopping').focus({ preventScroll: true });
  }
}

function chooseShopping(acceptItems) {
  if (!confirmed || byId('shopping-question').hidden) return;
  if (acceptItems) {
    approved = shown.meal.shopping_items.map(({ name }) => name);
  }
  show('shopping-question', false);
  renderShopping();
  setStatus(acceptItems ? '장보기 목록에 담았어요.' : '장보기 목록에 담지 않았어요.', true);
}

function chooseAlternative() {
  if (usedAlternate || confirmed) return;
  usedAlternate = true;
  showProposal(examples.alternate, 'alternate', '다음 저녁 제안', { allowMenuActions: true });
  byId('other').disabled = true;
  setStatus('다른 메뉴 한 개를 보여 드렸어요.');
}

function skip() {
  confirmed = true;
  show('menu-actions', false);
  show('shopping-question', false);
  setStatus('오늘 제안을 건너뛰었어요. 추가 알림은 보내지 않아요.', true);
}

function openCorrection() {
  show('correction-open', false);
  show('shopping-question', false);
  show('shopping-list', false);
  setStatus('');
  showProposal(examples.correction[0], 'correction', '별도 가상 가족의 저녁 제안');
  setText('correction-explainer', '저녁 제안에 예시 답장을 보내 보세요.');
  show('rewrite');
  byId('rewrite').focus({ preventScroll: true });
}

function rewrite() {
  show('rewrite', false);
  showProposal(examples.correction[1], 'correction', '글 답장을 반영한 저녁 제안');
  const reply = `기록의 예시 답장: “${examples.reply}”`;
  setText('recorded-reply', reply);
  show('recorded-reply');
  setText('preference-text', examples.correction[1].meal.preference);
  show('preference');
  byId('remember').focus({ preventScroll: true });
}

function choosePreference(remember) {
  show('preference', false);
  const source = remember ? 'correction' : 'once';
  const menu = examples[source][2];
  setText('clock-time', menu.meal.event.scheduled_at.slice(11, 16));
  setText('clock-label', '다음 날 아침 제안 시각');
  setStatus(remember ? '저장한 취향을 다음 아침에 반영했어요.' : '이번 저녁에만 반영했어요.');
  showProposal(menu, source, '다음 아침 제안');
}

async function load() {
  byId('start').disabled = true;
  show('failure', false);
  try {
    const [initial, alternate, silence, correction, once] = await Promise.all(
      Object.keys(fileNames).map(loadRecord),
    );
    examples = {
      initial: readMenus(initial)[0],
      alternate: readMenus(alternate)[1],
      correction: readMenus(correction),
      once: readMenus(once),
      reply: correction.find(({ action }) => action === 'text_reply_received').details.reply,
    };
    setText('preview-menu', examples.initial.meal.menu);
    setText('preview-reason', examples.initial.meal.reason);
    const scheduled = silence.find(({ action }) => action === 'event_received').details.input;
    const held = silence.find(({ action }) => action === 'held').details;
    setText('quiet-time', scheduled.scheduled_at.slice(11, 16));
    setText('quiet-reason', held.reason);
    const sent = silence.filter(({ action }) => action === 'delivered').length;
    const reads = silence.filter(({ action }) => action === 'tool_called').length;
    setText('quiet-result', `읽기 도구 ${reads}회 · 모의 알림 ${sent}건`);
    show('quiet-section');
    byId('start').disabled = false;
  } catch {
    setText('preview-menu', '미리보기를 불러올 수 없어요');
    show('failure');
  }
}

byId('start').addEventListener('click', start);
byId('restart').addEventListener('click', reset);
byId('accept').addEventListener('click', accept);
byId('other').addEventListener('click', chooseAlternative);
byId('skip').addEventListener('click', skip);
byId('add-shopping').addEventListener('click', () => chooseShopping(true));
byId('decline-shopping').addEventListener('click', () => chooseShopping(false));
byId('clear-shopping').addEventListener('click', () => {
  approved = [];
  renderShopping();
  setStatus('장보기 목록에서 뺐어요.', true);
});
byId('correction-open').addEventListener('click', openCorrection);
byId('rewrite').addEventListener('click', rewrite);
byId('remember').addEventListener('click', () => choosePreference(true));
byId('once').addEventListener('click', () => choosePreference(false));
byId('retry').addEventListener('click', load);
load();
