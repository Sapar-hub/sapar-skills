#!/usr/bin/env node
// Управление настоящим Chromium через CDP: агент читает страницу текстом и жмёт по ref.
// Браузер живёт между командами (профиль с куками в $JOB_APPLY_HOME/profile).
//
//   browser.mjs start [--headless] [--direct]   запустить (--direct: мимо прокси из env)
//   browser.mjs stop
//   browser.mjs goto <url>
//   browser.mjs live <url>          вакансия ещё открыта? LIVE | CLOSED | UNSURE + улики
//   browser.mjs snap                интерактивные элементы: ref, роль, подпись, значение
//   browser.mjs text [maxChars]     видимый текст страницы
//   browser.mjs click <ref>
//   browser.mjs antselect <ref> <text>  выпадашка Ant Design: открыть, (поиск), выбрать пункт
//   browser.mjs pick <text>        клик по видимому элементу с этим текстом (выпадашки из div без ролей)
//   browser.mjs fill <ref> <text>   (--type: печатать посимвольно, для полей с маской)
//   browser.mjs select <ref> <option label|value>
//   browser.mjs check <ref> | uncheck <ref>
//   browser.mjs upload <ref> <file>
//   browser.mjs press <key>         Enter, Tab, Escape…
//   browser.mjs tabs | tab <n>      вкладки / переключиться
//   browser.mjs shot [file.png]     скриншот (по умолчанию $JOB_APPLY_HOME/shot.png, в прогоне shot-<прогон>.png)
//   browser.mjs droptab             закрыть вкладку прогона (worker.sh в конце отклика)
//   browser.mjs reap [--dry]        погасить браузер, если он простаивает (таймер job-apply-reap)
//   browser.mjs back | wait <ms>
import { chromium } from 'playwright';
import { claimBrowser, touchBrowser, liveRuns, needToken, useToken, IS_SUBMIT_JS, ENTER_SUBMITS_JS, SUBMIT_RE } from './lock.mjs';
import { closeHungTabs } from './cdp-health.mjs';
import { spawn } from 'node:child_process';
import { mkdirSync, readFileSync, writeFileSync, existsSync, openSync, readdirSync, rmSync, statSync } from 'node:fs';
import { homedir } from 'node:os';
import { join, resolve } from 'node:path';

const HOME = process.env.JOB_APPLY_HOME || join(homedir(), '.local/share/job-apply');
const PORT = Number(process.env.JOB_APPLY_PORT || 9333);
const CDP = `http://127.0.0.1:${PORT}`;
const TAB_FILE = join(HOME, 'tab');

const die = (m) => { console.error(`ERR: ${m}`); process.exit(1); };
// `browser.mjs snap | head`: читатель закрыл трубу — это не ошибка
process.stdout.on('error', (e) => { if (e.code === 'EPIPE') process.exit(0); throw e; });

// Выполняется в каждом фрейме: размечает элементы data-jref и возвращает их описание.
const SNAP_JS = (prefix) => {
  document.querySelectorAll('[data-jref]').forEach((e) => e.removeAttribute('data-jref'));
  const SEL = 'a[href],button,input,textarea,select,[role=button],[role=link],[role=checkbox],[role=radio],' +
    '[role=combobox],[role=option],[role=tab],[role=menuitem],[role=switch],[contenteditable=true],summary';
  const clean = (s) => (s || '').replace(/\s+/g, ' ').trim().slice(0, 100);
  const visible = (el) => {
    const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
  };
  // текст рядом с галочкой: value «on» — не подпись; поднимаемся к ближайшему предку с текстом
  const near = (el) => {
    let n = el;
    for (let i = 0; i < 4 && n.parentElement; i++) { n = n.parentElement; const t = clean(n.innerText); if (t) return t; }
    return '';
  };
  const label = (el) => {
    const by = el.getAttribute('aria-labelledby');
    const box = ['checkbox', 'radio'].includes((el.getAttribute('type') || '').toLowerCase());
    if (box) return clean(el.getAttribute('aria-label') ||
      (by && by.split(' ').map((id) => document.getElementById(id)?.innerText).join(' ')) ||
      (el.labels && el.labels[0]?.innerText) || el.closest('label')?.innerText || near(el) || el.getAttribute('name'));
    return clean(el.getAttribute('aria-label') ||
      (by && by.split(' ').map((id) => document.getElementById(id)?.innerText).join(' ')) ||
      (el.labels && el.labels[0]?.innerText) || el.closest('label')?.innerText ||
      // antd / подобные: подпись поля в обёртке формы, не в <label for>
      el.closest('.ant-form-item, [class*="form-item"], [class*="FormItem"]')?.querySelector('label, [class*="label"]')?.innerText ||
      el.getAttribute('placeholder') || el.innerText || el.value || el.getAttribute('title') ||
      el.getAttribute('name') || el.getAttribute('alt'));
  };
  const out = []; let n = 0;
  for (const el of document.querySelectorAll(SEL)) {
    const t = (el.getAttribute('type') || '').toLowerCase();
    // file/checkbox/radio часто спрятаны под кастомной вёрсткой — их берём всегда
    if (!visible(el) && !['file', 'checkbox', 'radio'].includes(t)) continue;
    if (el.disabled || t === 'hidden') continue;
    const ref = `${prefix}e${++n}`;
    el.setAttribute('data-jref', ref);
    const tag = el.tagName.toLowerCase();
    const role = el.getAttribute('role') || (tag === 'input' ? (t || 'text') : tag === 'a' ? 'link' : tag);
    let extra = '';
    if (tag === 'select') extra = ' options=[' + [...el.options].slice(0, 15).map((o) => clean(o.text)).join(' | ') + ']' +
      ` selected="${clean(el.selectedOptions[0]?.text)}"`;
    else if (['checkbox', 'radio'].includes(t) || ['checkbox', 'radio', 'switch'].includes(role))
      extra = (el.checked || el.getAttribute('aria-checked') === 'true') ? ' [x]' : ' [ ]';
    else if (['input', 'textarea'].includes(tag) && el.value) extra = ` value="${clean(el.value)}"`;
    else if (role === 'combobox') {
      // кастомные списки (antd, react-select): input пустой, выбранное — в соседнем элементе
      const host = el.closest('.ant-select, [class*="select__control"], [class*="Select-control"], [class*="-container"]');
      const picked = host?.querySelector('.ant-select-selection-item, [class*="singleValue"], [class*="single-value"]');
      if (picked && clean(picked.innerText)) extra = ` value="${clean(picked.innerText)}"`;
    }
    if (el.required || el.getAttribute('aria-required') === 'true') extra += ' *';
    if (tag === 'a') extra += ` -> ${el.getAttribute('href').slice(0, 80)}`;
    out.push(`${ref} ${role} "${label(el)}"${extra}`);
  }
  return out;
};

// Прогон (JOB_APPLY_RUN) работает в СВОЕЙ вкладке: браузер один (профиль с логинами), прогонов — сколько угодно
// параллельно. Вкладка прогона — по targetId CDP в $JOB_APPLY_HOME/tabs/<прогон>; ручной запуск — «текущая» (TAB_FILE).
const RUN = process.env.JOB_APPLY_RUN || '';
const RUN_TAB = RUN ? join(HOME, 'tabs', RUN) : '';

async function targetId(ctx, page) {
  const s = await ctx.newCDPSession(page);
  try { return (await s.send('Target.getTargetInfo')).targetInfo.targetId; } finally { await s.detach().catch(() => {}); }
}

const runTabs = () => (existsSync(RUN_TAB) ? readFileSync(RUN_TAB, 'utf8').split('\n').filter(Boolean) : []);

async function rememberTab(ctx, page) {
  mkdirSync(join(HOME, 'tabs'), { recursive: true });
  // первая строка — текущая вкладка, дальше прежние: после попапа (target=_blank) старая тоже наша, droptab закроет все
  const id = await targetId(ctx, page);
  writeFileSync(RUN_TAB, [id, ...runTabs().filter((x) => x !== id)].join('\n'));
}

async function connect() {
  await claimBrowser(HOME);                         // эксклюзивный режим (JOB_APPLY_PARALLEL=0) — ждём своей очереди
  let browser;
  await closeHungTabs(PORT);                        // зависшая вкладка иначе вешает connectOverCDP навсегда
  try { browser = await chromium.connectOverCDP(CDP); } catch { die('браузер не запущен: browser.mjs start'); }
  const ctx = browser.contexts()[0];
  const pages = ctx.pages();
  if (!pages.length) pages.push(await ctx.newPage());
  let page;
  if (RUN) {
    const want = runTabs()[0] || '';
    for (const p of pages) if (want && await targetId(ctx, p).catch(() => '') === want) { page = p; break; }
    if (!page) {
      // прогон, начатый до вкладок по прогонам, держит браузер (browser.owner) — его форма в «текущей» вкладке
      const owner = existsSync(join(HOME, 'browser.owner')) ? readFileSync(join(HOME, 'browser.owner'), 'utf8').trim() : '';
      if (!want && owner === RUN) {
        let i = existsSync(TAB_FILE) ? Number(readFileSync(TAB_FILE, 'utf8')) : pages.length - 1;
        page = pages[i >= 0 && i < pages.length ? i : pages.length - 1];
      } else {
        page = await ctx.newPage();
        pages.push(page);
      }
      await rememberTab(ctx, page);
    }
  } else {
    let i = existsSync(TAB_FILE) ? Number(readFileSync(TAB_FILE, 'utf8')) : pages.length - 1;
    if (!(i >= 0 && i < pages.length)) i = pages.length - 1;
    page = pages[i];
  }
  // узкое окно = мобильная вёрстка с баннерами «скачайте приложение», перекрывающими формы
  await page.setViewportSize({ width: 1366, height: 900 }).catch(() => {});
  return { browser, ctx, pages, page };
}

// отправка в headless-прогоне: только с токеном от gate.py (см. lock.mjs)
function gate(rest) {
  const i = rest.indexOf('--token');
  if (!useToken(HOME, i >= 0 ? rest[i + 1] : '')) {
    die('ОТПРАВКА ЗАБЛОКИРОВАНА: нужен токен от gate.py (подтверждение пользователя в Telegram). '
      + 'Запусти python3 -I scripts/gate.py <папка отклика> и повтори с --token <токен>.');
  }
}

// ref вида f2e14 -> фрейм №2; e14 -> главный фрейм
function locate(page, ref) {
  const m = /^(?:f(\d+))?e\d+$/.exec(ref || '');
  if (!m) die(`плохой ref: ${ref}`);
  const frame = m[1] ? page.frames()[Number(m[1])] : page.mainFrame();
  if (!frame) die(`нет фрейма для ${ref} — сделай snap заново`);
  return frame.locator(`[data-jref="${ref}"]`);
}

// --- iframe из другого процесса (forms.ozon.ru и т.п.) ---
// Playwright по CDP-подключению их не видит, а отладочный порт отдаёт каждый как отдельную цель.
// Работаем с ними напрямую: Runtime.evaluate в цели iframe. Ref таких элементов: x<номер>e<n>.
async function oopifs(page) {
  const s = await page.context().newCDPSession(page);
  const { targetInfo } = await s.send('Target.getTargetInfo');
  await s.detach();
  const list = await (await fetch(`${CDP}/json/list`)).json();
  return list.filter((t) => t.type === 'iframe' && t.parentId === targetInfo.targetId);
}

function cdpEval(wsUrl, expression) {
  return new Promise((ok, fail) => {
    const ws = new WebSocket(wsUrl);
    const timer = setTimeout(() => { ws.close(); fail(new Error('iframe не ответил за 15 с')); }, 15000);
    ws.onopen = () => ws.send(JSON.stringify({ id: 1, method: 'Runtime.evaluate',
      params: { expression, returnByValue: true, awaitPromise: true, userGesture: true } }));
    ws.onmessage = (m) => {
      const r = JSON.parse(m.data);
      if (r.id !== 1) return;
      clearTimeout(timer); ws.close();
      if (r.result?.exceptionDetails) fail(new Error(r.result.exceptionDetails.exception?.description || 'ошибка в iframe'));
      else ok(r.result?.result?.value);
    };
    ws.onerror = () => { clearTimeout(timer); fail(new Error('нет связи с iframe')); };
  });
}

// файл в <input type=file> внутри iframe x…: объект элемента по data-jref → DOM.setFileInputFiles (сам шлёт input/change)
function cdpUpload(wsUrl, ref, file) {
  return new Promise((ok, fail) => {
    const ws = new WebSocket(wsUrl);
    const timer = setTimeout(() => { ws.close(); fail(new Error('iframe не ответил за 15 с')); }, 15000);
    const done = (f, v) => { clearTimeout(timer); ws.close(); f(v); };
    ws.onopen = () => ws.send(JSON.stringify({ id: 1, method: 'Runtime.evaluate',
      params: { expression: `document.querySelector('[data-jref="${ref}"]')` } }));
    ws.onmessage = (m) => {
      const r = JSON.parse(m.data);
      if (r.id === 1) {
        const id = r.result?.result?.objectId;
        if (!id) return done(fail, new Error(`нет ${ref} — сделай snap заново`));
        ws.send(JSON.stringify({ id: 2, method: 'DOM.setFileInputFiles', params: { files: [file], objectId: id } }));
      } else if (r.id === 2) {
        if (r.error) done(fail, new Error(r.error.message || 'setFileInputFiles не сработал'));
        else done(ok, 'OK');
      }
    };
    ws.onerror = () => done(fail, new Error('нет связи с iframe'));
  });
}

// действие над элементом в iframe; el — элемент по data-jref
const OOPIF_ACT = (ref, action, value) => `(() => {
  const el = document.querySelector('[data-jref="${ref}"]');
  if (!el) throw new Error('нет ${ref} — сделай snap заново');
  el.scrollIntoView({ block: 'center' });
  const act = ${JSON.stringify(action)}, val = ${JSON.stringify(value ?? '')};
  if (act === 'click') { el.click(); return 'OK'; }
  if (act === 'check' || act === 'uncheck') {
    const on = el.checked || el.getAttribute('aria-checked') === 'true';
    if (on !== (act === 'check')) el.click();
    return 'OK';
  }
  if (act === 'focus') { el.focus(); return 'OK'; }
  if (act === 'fill') {
    el.focus();
    if (el.isContentEditable) el.textContent = val;
    else {   // нативный сеттер, иначе React/Vue не заметят изменение
      const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
      Object.getOwnPropertyDescriptor(proto, 'value').set.call(el, val);
    }
    el.dispatchEvent(new Event('input', { bubbles: true }));
    el.dispatchEvent(new Event('change', { bubbles: true }));
    el.blur();
    return el.value ?? el.textContent;
  }
  throw new Error('неизвестное действие ' + act);
})()`;

async function oopifAct(page, ref, action, value) {
  const n = Number(/^x(\d+)e\d+$/.exec(ref)[1]);
  const t = (await oopifs(page))[n];
  if (!t) die(`нет iframe x${n} — сделай snap заново`);
  return cdpEval(t.webSocketDebuggerUrl, OOPIF_ACT(ref, action, value));
}
// живой ли браузер на CDP. HTTP с жёстким таймаутом: зависший Chromium принимает соединение и молчит,
// а connectOverCDP свой timeout в этом случае не соблюдает
async function cdpAlive(ms = 5000) {
  let ws;
  try {
    const r = await fetch(`http://127.0.0.1:${PORT}/json/version`, { signal: AbortSignal.timeout(ms) });
    if (!r.ok) return false;
    // HTTP-эндпоинт отвечает и тогда, когда сам браузер завис (connectOverCDP висит на «ws connected»):
    // спрашиваем Browser.getVersion по websocket с тем же таймаутом
    const { webSocketDebuggerUrl } = await r.json();
    ws = new WebSocket(webSocketDebuggerUrl);
    return await new Promise((resolve) => {
      const t = setTimeout(() => resolve(false), ms);
      ws.onopen = () => ws.send(JSON.stringify({ id: 1, method: 'Browser.getVersion' }));
      ws.onmessage = (e) => { try { if (JSON.parse(e.data).id === 1) { clearTimeout(t); resolve(true); } } catch {} };
      ws.onerror = () => { clearTimeout(t); resolve(false); };
    });
  } catch { return false; } finally { try { ws?.close(); } catch {} }
}

// процессы Chromium именно этого профиля и порта (по /proc, без pkill по шаблону) → SIGKILL; -> сколько убито
function killStale() {
  const prof = `--user-data-dir=${join(HOME, 'profile')}`, port = `--remote-debugging-port=${PORT}`;
  let n = 0;
  for (const pid of readdirSync('/proc').filter((d) => /^\d+$/.test(d) && Number(d) !== process.pid)) {
    let cmd = '';
    try { cmd = readFileSync(`/proc/${pid}/cmdline`, 'utf8'); } catch { continue; }
    const argv = cmd.split(/[\0 ]/);                   // Chromium переписывает argv: аргументы через пробел, не \0
    if (argv.includes(prof) && argv.includes(port)) { try { process.kill(Number(pid), 'SIGKILL'); n++; } catch {} }
  }
  for (const f of ['SingletonLock', 'SingletonSocket', 'SingletonCookie']) rmSync(join(HOME, 'profile', f), { force: true });
  if (n) console.error(`WARN: браузер не отвечал на ${CDP} — убил ${n} зависших процессов`);
  return n;
}

const isX = (ref) => /^x\d+e\d+$/.test(ref || '');

async function settle(page) {
  await page.waitForLoadState('load', { timeout: 15000 }).catch(() => {});
  await page.waitForTimeout(1200);
}

// сайты любят перезагружать страницу сразу после load — тогда просто пробуем ещё раз
async function retry(fn, page) {
  for (let i = 0; ; i++) {
    try { return await fn(); } catch (e) {
      if (i >= 3 || !/context was destroyed|navigat/i.test(e.message)) throw e;
      await settle(page);
    }
  }
}

// главный процесс браузера этого профиля и порта -> его argv | null
function mainArgv() {
  const prof = `--user-data-dir=${join(HOME, 'profile')}`, port = `--remote-debugging-port=${PORT}`;
  for (const pid of readdirSync('/proc').filter((d) => /^\d+$/.test(d))) {
    let argv;
    try { argv = readFileSync(`/proc/${pid}/cmdline`, 'utf8').split(/[\0 ]/); } catch { continue; }
    if (argv.includes(prof) && argv.includes(port) && !argv.some((a) => a.startsWith('--type='))) return argv;
  }
  return null;
}

// кто-то подключён к CDP прямо сейчас (в т.ч. скрипт мимо browser.mjs): ESTABLISHED на нашем порту
function cdpBusy() {
  const port = `:${PORT.toString(16).toUpperCase().padStart(4, '0')}`;
  return readFileSync('/proc/net/tcp', 'utf8').split('\n').slice(1).map((l) => l.trim().split(/\s+/))
    .some((f) => f[1]?.endsWith(port) && f[3] === '01');
}

const cmds = {
  // Браузер не вечный: простоял JOB_APPLY_IDLE_MIN (60) минут — гасим вместе с забытыми вкладками, следующий start поднимет.
  // Логины в профиле остаются. Не трогаем: видимое окно (в нём может работать человек), идущий прогон, подключённый
  // клиент CDP и форму прогона на паузе моложе JOB_APPLY_PAUSED_H (24) часов.
  async reap(args) {
    const keep = (why) => console.log(`KEEP: ${why}`);
    const argv = mainArgv();
    if (!argv) return keep('браузер не запущен');
    if (!argv.includes('--ozone-platform=x11') && !argv.some((a) => a.startsWith('--headless'))) return keep('видимое окно');
    if (cdpBusy()) return keep('к CDP подключён клиент');
    const runs = liveRuns(HOME);
    if (runs.length) return keep(`идёт прогон ${runs.join(', ')}`);
    const used = join(HOME, 'browser.used');
    if (!existsSync(used)) { touchBrowser(HOME); return keep('нет отметки об использовании — считаю простой с этого момента'); }
    const idle = (Date.now() - statSync(used).mtimeMs) / 60_000, max = Number(process.env.JOB_APPLY_IDLE_MIN || 60);
    if (idle < max) return keep(`простой ${Math.floor(idle)} мин из ${max}`);
    let targets, ws;
    try {
      const get = async (p) => (await fetch(`${CDP}${p}`, { signal: AbortSignal.timeout(5000) })).json();
      targets = (await get('/json/list')).filter((t) => t.type === 'page');
      ws = (await get('/json/version')).webSocketDebuggerUrl;
    } catch { return keep('CDP не отвечает — зависший браузер лечит start'); }
    const live = new Set(targets.map((t) => t.id)), dir = join(HOME, 'tabs'), hours = Number(process.env.JOB_APPLY_PAUSED_H || 24);
    const files = existsSync(dir) ? readdirSync(dir) : [];
    const held = files.filter((f) => Date.now() - statSync(join(dir, f)).mtimeMs < hours * 3600_000
      && readFileSync(join(dir, f), 'utf8').split('\n').some((id) => live.has(id)));
    if (held.length) return keep(`форма на паузе: ${held.join(', ')}`);
    if (args.includes('--dry')) return console.log(`DRY: погасил бы (простой ${Math.floor(idle)} мин):\n` + targets.map((t) => `  ${t.url.slice(0, 100)}`).join('\n'));
    const sock = new WebSocket(ws);
    sock.onopen = () => sock.send(JSON.stringify({ id: 1, method: 'Browser.close' }));
    sock.onerror = () => {};
    for (let i = 0; i < 60 && mainArgv(); i++) await new Promise((r) => setTimeout(r, 250));
    if (mainArgv()) die('браузер не закрылся за 15 с');
    for (const f of files) rmSync(join(dir, f), { force: true });     // targetId умерли вместе с браузером
    rmSync(TAB_FILE, { force: true });
    console.log(`OK: погашен после ${Math.floor(idle)} мин простоя, вкладок было ${targets.length}`);
  },
  async start(args) {
    touchBrowser(HOME);
    mkdirSync(join(HOME, 'profile'), { recursive: true });
    if (await cdpAlive()) { await closeHungTabs(PORT); return console.log('OK: уже запущен'); }
    // порт не отвечает, а процесс жив (Xvfb умер под окном → Chromium висит): без этого connect ждал бесконечно
    if (killStale()) await new Promise((r) => setTimeout(r, 1500));
    const flags = [`--remote-debugging-port=${PORT}`, '--remote-debugging-address=127.0.0.1',
      `--user-data-dir=${join(HOME, 'profile')}`, '--no-first-run', '--no-default-browser-check', '--lang=ru-RU', '--window-size=1400,1000'];
    // --offscreen: настоящее окно (WAF вроде job.psbank.ru режут headless), но на невидимом Xvfb (JOB_APPLY_XVFB, :99),
    // чтобы таймеры не открывали окно на экране. Нет Xvfb — headless как запасной вариант.
    const xvfb = process.env.JOB_APPLY_XVFB || ':99';
    const offscreen = args.includes('--offscreen') && existsSync(`/tmp/.X11-unix/X${xvfb.replace(/^:/, '')}`);
    if (args.includes('--headless') || (args.includes('--offscreen') && !offscreen)) flags.push('--headless=new');
    if (offscreen) flags.push('--ozone-platform=x11');
    // Российские сайты, которые режут зарубежный выход («VPN detected» на hh), — мимо прокси, напрямую.
    // Список: JOB_APPLY_DIRECT_HOSTS (через ;), по умолчанию hh и ПСБ (job.psbank.ru ещё и режет headless — только окно). Chromium сам читает *_PROXY только без --proxy-server,
    // поэтому прокси из окружения передаём флагом, а исключения — --proxy-bypass-list.
    const envProxy = process.env.HTTPS_PROXY || process.env.https_proxy || process.env.ALL_PROXY || process.env.all_proxy;
    const direct = process.env.JOB_APPLY_DIRECT_HOSTS ?? 'hh.ru;*.hh.ru;hhcdn.ru;*.hhcdn.ru;psbank.ru;*.psbank.ru';
    if (args.includes('--direct')) flags.push('--no-proxy-server');
    else if (envProxy) flags.push(`--proxy-server=${envProxy}`, `--proxy-bypass-list=${direct}`);
    const log = openSync(join(HOME, 'chrome.log'), 'a');
    // Свои корневые сертификаты (напр. SberCA для входа через Сбер ID) — только для этого браузера: Chromium на Linux
    // берёт хранилище из $HOME/.pki/nssdb, поэтому при наличии HOME/chrome-home/.pki/nssdb запускаем с этим HOME.
    const certHome = join(HOME, 'chrome-home');
    const env = existsSync(join(certHome, '.pki', 'nssdb')) ? { ...process.env, HOME: certHome } : { ...process.env };
    if (offscreen) { env.DISPLAY = xvfb; delete env.WAYLAND_DISPLAY; }
    spawn(chromium.executablePath(), [...flags, 'about:blank'], { detached: true, stdio: ['ignore', log, log], env }).unref();
    for (let i = 0; i < 40; i++) {
      await new Promise((r) => setTimeout(r, 250));
      if (await cdpAlive(1000)) return console.log(`OK: браузер на ${CDP}`);
    }
    die(`не поднялся, смотри ${join(HOME, 'chrome.log')}`);
  },
  async stop() {
    const { browser } = await connect();
    const s = await browser.newBrowserCDPSession();
    await s.send('Browser.close').catch(() => {});
    console.log('OK: закрыт');
  },
  async goto([url], { page }) {
    // один и тот же адрес в прогоне не ждём дважды: второй сбой подряд — сразу стоп (раньше исполнитель
    // мог 6 раз по минуте ждать недоступную страницу)
    const run = process.env.JOB_APPLY_RUN;                          // ручной запуск — без памяти сбоев
    const memo = run ? join(HOME, 'runs', `${run}.failed-urls`) : null;
    const failed = memo && existsSync(memo) ? readFileSync(memo, 'utf8').split('\n') : [];
    if (failed.filter((u) => u === url).length >= 2) die(`адрес уже дважды не открылся в этом прогоне — не пробуй снова: ${url}`);
    try {
      await page.goto(url, { waitUntil: 'domcontentloaded', timeout: 30000 });
    } catch (e) {
      if (memo) { mkdirSync(join(HOME, 'runs'), { recursive: true }); writeFileSync(memo, failed.concat(url).join('\n')); }
      throw e;
    }
    await settle(page);
    console.log(`OK: ${await page.title()} — ${page.url()}`);
  },
  async live([url], { ctx }) {
    if (!url) die('live <url>');
    // отдельная вкладка: текущая может держать недозаполненную анкету
    const page = await ctx.newPage();
    try { await cmds._live(url, page); } finally { await page.close().catch(() => {}); }
  },
  async _live(url, page) {
    const resp = await page.goto(url, { waitUntil: 'domcontentloaded', timeout: 60000 });
    await settle(page);
    const status = resp?.status() ?? 0, final = page.url();
    const info = await page.evaluate(() => {
      const t = document.body.innerText.replace(/\s+/g, ' ');
      const vis = (el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
      const btn = [...document.querySelectorAll('a,button,[role=button],input[type=submit]')].filter(vis)
        .map((el) => (el.innerText || el.value || el.getAttribute('aria-label') || '').trim())
        .find((s) => /^(откликнуться|подать (заявку|отклик)|отправить (заявку|отклик|резюме)|хочу (к вам|в команду)|apply( now| for this job)?|submit application)/i.test(s));
      const fields = [...document.querySelectorAll('input:not([type=hidden]),textarea,select')].filter(vis).length;
      return { text: t, chars: t.length, btn, fields, file: !!document.querySelector('input[type=file]') };
    });
    const CLOSED = /(ваканси[яи] (закрыта|в архиве|неактуальна|больше не актуальна|не найдена|снята)|архивная вакансия|при[её]м (заявок|откликов|резюме) (завершен|завершён|закрыт|окончен)|набор (закрыт|завершен|завершён)|срок подачи (заявок )?(ист[её]к|закончился)|больше не принима|страница не найдена|no longer (accepting|available)|position (has been )?filled|job (is )?(closed|expired)|this (job|posting) (has )?expired|page not found)/i;
    const m = CLOSED.exec(info.text);
    const pathOf = (u) => { try { return new URL(u).pathname.replace(/\/+$/, ''); } catch { return ''; } };
    // ушли с карточки на общий список вакансий или на главную
    const listing = pathOf(url).length > 1 && pathOf(final) !== pathOf(url) &&
      /^(|\/(ru|en))?(\/(vacancies|vacancy|jobs|careers?|career))?$/i.test(pathOf(final));
    const ev = [`HTTP ${status}`, `final ${final}`, `текст ${info.chars} симв.`, `полей ${info.fields}${info.file ? ' (+файл)' : ''}`,
      info.btn ? `кнопка «${info.btn.slice(0, 40)}»` : 'кнопки отклика не видно'];
    if (m) ev.push(`маркер «${info.text.slice(Math.max(0, m.index - 40), m.index + m[0].length + 40).trim()}»`);
    if (listing) ev.push('редирект на общий список');
    const verdict = status >= 400 || listing || m ? 'CLOSED'
      : (info.btn || info.fields >= 3 || info.file) && info.chars > 400 ? 'LIVE' : 'UNSURE';
    console.log(verdict);
    for (const e of ev) console.log(`  ${e}`);
  },
  async snap(_, { page }) {
    console.log(`# ${await page.title()} — ${page.url()}`);
    const frames = page.frames();
    for (const [i, f] of frames.entries()) {
      const lines = await f.evaluate(SNAP_JS, i ? `f${i}` : '').catch(() => []);
      if (!lines.length) continue;
      if (i) console.log(`## frame f${i}: ${f.url().slice(0, 100)}`);
      console.log(lines.join('\n'));
    }
    for (const [j, t] of (await oopifs(page)).entries()) {
      const lines = await cdpEval(t.webSocketDebuggerUrl, `(${SNAP_JS})('x${j}')`).catch(() => []);
      console.log(`## iframe x${j}: ${t.url.slice(0, 100)}`);
      if (lines?.length) console.log(lines.join('\n'));
    }
  },
  async text([max], { page }) {
    let t = await page.evaluate(() => document.body.innerText);
    for (const [j, f] of (await oopifs(page)).entries())
      t += `\n\n## iframe x${j}\n` + await cdpEval(f.webSocketDebuggerUrl, 'document.body.innerText').catch(() => '');
    console.log(t.replace(/\n{3,}/g, '\n\n').slice(0, Number(max) || 6000));
  },
  async antselect([ref, ...v], { page }) {
    const text = v.join(' ');
    const sel = locate(page, ref).locator('xpath=ancestor::div[contains(concat(" ", @class, " "), " ant-select ")][1]');
    await sel.evaluate((el) => el.scrollIntoView({ block: 'center' }));
    await sel.click({ timeout: 5000 }).catch(() => sel.click({ force: true }));   // липкие шапки перекрывают поле
    const input = locate(page, ref);
    const searchable = !(await input.getAttribute('readonly'));
    const type = async (q) => {                                         // с поиском: чистим остаток прошлой попытки,
      await input.press('Control+a').catch(() => {});                   // иначе «МИРЭА» допишется к «РТУ МИРЭА»
      await input.press('Backspace').catch(() => {});
      await input.pressSequentially(q, { delay: 30 });
      await page.waitForTimeout(1200);
    };
    if (searchable) await type(text);
    // все выпадашки Ant Design живут в DOM — берём только список этого поля
    const id = await input.getAttribute('id');
    // открытый (видимый) список — его; по id_list бывает чужой: закрытые списки других полей остаются в DOM
    const vis = page.locator('.ant-select-dropdown:visible .ant-select-item-option');
    const opts = (await vis.count()) ? vis : page.locator(`.ant-select-dropdown:has([id="${id}_list"]) .ant-select-item-option`);
    await opts.first().waitFor({ timeout: 10000 });
    // точный пункт — по title или по тексту целиком («Москва», а не «Москва (деревня)» / «Новая Москва»)
    const esc = text.trim().replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    const find = async () => {
      let exact = opts.filter({ has: page.locator(`xpath=self::*[@title=${JSON.stringify(text)}]`) });
      if (!(await exact.count())) exact = opts.filter({ hasText: new RegExp(`^\\s*${esc}\\s*$`, 'i') });
      return (await exact.count()) ? exact.first() : opts.filter({ hasText: text }).first();
    };
    let pickIt = await find();
    // поиск сайта бывает по слову, а не по фразе («Институт кибербезопасности и…» ничего не находит целиком)
    const first = text.trim().split(/\s+/)[0];
    if (!(await pickIt.count()) && searchable && first !== text.trim()) {
      await type(first);
      pickIt = await find();
    }
    if (!(await pickIt.count())) die(`нет пункта «${text}»; есть: ${(await opts.allInnerTexts()).slice(0, 15).join(' | ')}`);
    await pickIt.click();
    await page.waitForTimeout(400);
    console.log(`OK: ${await sel.locator('.ant-select-selection-item').first().innerText().catch(() => '?')}`);
  },
  async pick(args, { page }) {
    const tok = args.indexOf('--token');
    const text = (tok >= 0 ? args.slice(0, tok) : args).join(' ');
    if (needToken() && SUBMIT_RE.test(text)) gate(args);
    const loc = page.getByText(text, { exact: true }).locator('visible=true');
    const n = await loc.count();
    if (!n) die(`не вижу «${text}» — проверь shot/text`);
    await loc.last().click({ timeout: 10000 });     // last: подсказка рисуется поверх, после поля ввода
    await settle(page);
    console.log(`OK${n > 1 ? ` (совпадений ${n}, взял последнее)` : ''}`);
  },
  async click([ref, ...rest], { page }) {
    if (needToken() && !isX(ref) && await locate(page, ref).evaluate(IS_SUBMIT_JS).catch(() => false)) gate(rest);
    if (isX(ref)) await oopifAct(page, ref, 'click');
    else await locate(page, ref).click({ timeout: 10000 });
    await settle(page);
    console.log('OK');
  },
  async fill(args, { page }) {
    const typed = args.includes('--type');
    const [ref, ...rest] = args.filter((a) => a !== '--type');
    if (isX(ref)) {
      if (!typed) return console.log(`OK: ${ref} = "${await oopifAct(page, ref, 'fill', rest.join(' '))}"`);
      await oopifAct(page, ref, 'fill', '');          // посимвольно: очистить, сфокусировать, ввести с клавиатуры страницы
      await oopifAct(page, ref, 'focus');
      await page.keyboard.type(rest.join(' '), { delay: 40 });
      return console.log(`OK: ${ref} напечатано`);
    }
    const loc = locate(page, ref);
    if (typed) {                      // поля с маской: стереть как человек и напечатать посимвольно
      await loc.click();
      await page.keyboard.press('Control+A');
      await page.keyboard.press('Backspace');
      await loc.pressSequentially(rest.join(' '), { delay: 40 });
    }
    else await loc.fill(rest.join(' '));
    console.log(`OK: ${ref} = "${await loc.inputValue().catch(() => rest.join(' '))}"`);
  },
  async select([ref, ...v], { page }) {
    const val = v.join(' ');
    const loc = locate(page, ref);
    await loc.selectOption({ label: val }).catch(() => loc.selectOption(val));
    console.log('OK');
  },
  async check([ref], { page }) {
    if (isX(ref)) await oopifAct(page, ref, 'check');
    else {
      const loc = locate(page, ref);
      await loc.scrollIntoViewIfNeeded().catch(() => {});
      // кастомные чекбоксы: input спрятан под вёрсткой — тогда кликаем его из JS
      await loc.check({ force: true, timeout: 5000 }).catch(() =>
        loc.evaluate((el) => { if (!(el.checked || el.getAttribute('aria-checked') === 'true')) el.click(); }));
      if (!(await loc.evaluate((el) => el.checked || el.getAttribute('aria-checked') === 'true'))) die(`${ref} не отметился`);
    }
    console.log('OK');
  },
  async uncheck([ref], { page }) {
    if (isX(ref)) await oopifAct(page, ref, 'uncheck');
    else {
      const loc = locate(page, ref);
      await loc.scrollIntoViewIfNeeded().catch(() => {});
      await loc.uncheck({ force: true, timeout: 5000 }).catch(() =>
        loc.evaluate((el) => { if (el.checked || el.getAttribute('aria-checked') === 'true') el.click(); }));
      if (await loc.evaluate((el) => el.checked || el.getAttribute('aria-checked') === 'true')) die(`${ref} не снялся`);
    }
    console.log('OK');
  },
  async upload([ref, file], { page }) {
    if (!existsSync(file)) die(`нет файла ${file}`);
    if (isX(ref)) {                                          // поле в iframe другого сайта (Авито: careers.avito.ru)
      const n = Number(/^x(\d+)e\d+$/.exec(ref)[1]);
      const t = (await oopifs(page))[n];
      if (!t) die(`нет iframe x${n} — сделай snap заново`);
      await cdpUpload(t.webSocketDebuggerUrl, ref, resolve(file));
    } else await locate(page, ref).setInputFiles(resolve(file));
    await settle(page);
    console.log('OK');
  },
  async press([key, ...rest], { page }) {
    if (needToken() && /^enter$/i.test(key) && await page.evaluate(ENTER_SUBMITS_JS).catch(() => false)) gate(rest);
    await page.keyboard.press(key); await settle(page); console.log('OK');
  },
  async back(_, { page }) { await page.goBack(); await settle(page); console.log(`OK: ${page.url()}`); },
  async wait([ms], { page }) { await page.waitForTimeout(Number(ms) || 1000); console.log('OK'); },
  async droptab(_, { ctx, pages, page }) {         // конец прогона: закрыть все его вкладки
    if (!RUN) die('droptab — только в прогоне (JOB_APPLY_RUN)');
    const ids = runTabs();
    for (const p of pages) if (p !== page && ids.includes(await targetId(ctx, p).catch(() => ''))) await p.close().catch(() => {});
    await page.close().catch(() => {});
    try { (await import('node:fs')).unlinkSync(RUN_TAB); } catch {}
    console.log('OK: вкладка прогона закрыта');
  },
  async shot([file], { page }) {
    const out = resolve(file || join(HOME, RUN ? `shot-${RUN}.png` : 'shot.png'));
    await page.screenshot({ path: out });
    console.log(out);
  },
  async tabs(_, { pages, page }) {
    for (const [i, p] of pages.entries()) console.log(`${p === page ? '*' : ' '}${i} ${await p.title()} — ${p.url()}`);
  },
  async tab([n], { pages }) {
    if (!pages[Number(n)]) die(`нет вкладки ${n}`);
    writeFileSync(TAB_FILE, String(n));
    await pages[Number(n)].bringToFront();
    console.log(`OK: ${pages[Number(n)].url()}`);
  },
};

const [cmd, ...args] = process.argv.slice(2);
if (!cmds[cmd] || cmd.startsWith('_')) die(`команды: ${Object.keys(cmds).filter((k) => !k.startsWith('_')).join(', ')}`);
mkdirSync(HOME, { recursive: true });
if (cmd === 'start' || cmd === 'reap') await cmds[cmd](args);
else {
  const c = await connect();
  // новая вкладка, открытая кликом (target=_blank), становится текущей
  if (cmd === 'click') c.ctx.once('page', (p) => (RUN ? rememberTab(c.ctx, p).catch(() => {})
    : writeFileSync(TAB_FILE, String(c.ctx.pages().indexOf(p)))));
  // повторяем только чтение: повторный click/fill может, например, отправить анкету дважды
  const run = () => cmds[cmd](args, c);
  try { await (['snap', 'text', 'tabs', 'shot'].includes(cmd) ? retry(run, c.page) : run()); }
  catch (e) {
    // лог Playwright на 50 строк агенту не нужен: суть + что перекрывает элемент
    const lines = e.message.split('\n');
    const cover = lines.find((l) => l.includes('intercepts pointer events'));
    die(lines[0] + (cover ? `\n  перекрыто: ${cover.trim().slice(0, 160)}` : ''));
  } finally { await c.browser.close().catch(() => {}); }
}
// browser.close() у CDP-подключения только отключается — сам Chromium продолжает жить
process.exit(0);
