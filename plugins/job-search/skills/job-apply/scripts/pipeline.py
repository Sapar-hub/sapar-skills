#!/usr/bin/env python3
"""Отклик по этапам: исполнитель (OpenCode, бесплатно) работает руками, Claude решает и пишет, код проверяет.

  pipeline.py <ключ очереди>            один элемент queue.tsv (worker.sh зовёт это вместо монолитного claude -p)

Этапы (каждый виден строкой в одном статус-сообщении Telegram, во вкладке отклика):
  0. префильтр — без LLM: precheck по «компания + должность» (DUP / SIMILAR 1.00 / BLACKLIST) и раздел города
                  в посте-подборке («СПб:», «Регионы:») → skipped за секунды, без разведки
  1. разведка   — исполнитель: вакансия на сайте работодателя, live/precheck, открыть форму. Итог: RECON: ok <url>
                  Своей формы нет, есть на hh — открыть форму отклика hh: RECON: hh <url>; дальше тот же конвейер,
                  перед заполнением hh.mjs sync переписывает резюме трека
                  код снимает vacancy.md (текст) и form-snap.txt (поля формы)
  2. план       — claude -p, без браузера: tailored-резюме (check + render), fill-plan.json, tracker-row.json,
                  при нехватке данных — tg ask. Итог: PLAN: ok | skip — причина
  3. заполнение — исполнитель строго по fill-plan.json, без отправки
  4. проверка   — verify.py: форма = план (иначе заполнение ещё раз, потом ремонт)
     ремонт     — claude -p с браузером: цель «форма = план», значения из плана, способ ввода свободный
                  (кастомные списки, «свой вариант», iframe); новый вопрос формы — tg ask; потом снова verify.
                  Не сошлось и после ремонта — manual
  5. гейт       — gate.py: скрин + PDF + значения из плана → «отправить» в Telegram → одноразовый токен
  6. отправка   — КОД, не модель: кнопка отправки из снимка формы, click --token, проверка «спасибо/отправлено»
  7. учёт       — applied.tsv, job_tracker (tracker.py: web app или outbox)
  8. hh.ru      — после отклика на сайте: second.py after ищет ту же вакансию на hh → в очередь вторым каналом
Итог в stdout последней строкой: STATUS: done|skipped|paused|failed|manual — … (как у старого worker'а).
manual — заполнение не сошлось с планом за 2 раунда и ремонт не помог: значения из плана уходят пользователю (manual.md + TG),
  очередь не останавливается. Рецепты сайтов (устройство формы, общее для сайта): references/sites/<хост>.md
  + $JOB_APPLY_HOME/sites/<хост>.md (NOTE-строки исполнителя из удачных заполнений) — в промптах плана и заполнения.

Окружение: JOB_APPLY_RUN и TG_THREAD ставит worker.sh. Исполнитель: OpenCode с изолированным конфигом
~/.config/job-apply/opencode-executor (allowlist), из чистой папки в /tmp, с таймаутом и одним повтором.
Лимит провайдера (429): JOB_APPLY_EXEC_FALLBACK=<провайдер/модель>[,<следующая>…] (worker.env, провайдер — в конфиге исполнителя)
— переход на запасную модель до конца прогона; без неё — «usage limit» в STATUS, worker.sh возвращает вакансию в очередь.
"""
import json, os, re, shutil, subprocess, sys, tempfile, time
from pathlib import Path

HERE = Path(__file__).resolve().parent
SKILL = HERE.parent
HOME = Path(os.environ.get("JOB_APPLY_HOME", "~/.local/share/job-apply")).expanduser()
CONF = Path(os.environ.get("JOB_APPLY_CONFIG", "~/.config/job-apply")).expanduser()
EXEC_CONF = CONF / "opencode-executor"
OPENCODE = shutil.which("opencode") or str(Path.home() / ".opencode/bin/opencode")
CLAUDE = shutil.which("claude") or str(Path.home() / ".local/bin/claude")
B = f"node {HERE}/browser.mjs"
SUCCESS = re.compile(r"спасибо|отклик (отправлен|принят|получен)|мы получили|успешно (отправ|принят|подан|зарегистр)|заявк[аи] (отправлен|принят|подан)|"
                     r"резюме доставлено|вы откликнулись|you applied|"
                     r"thank you|application (sent|received|submitted)", re.I)


# --- статус в Telegram: одно сообщение на отклик, правится по ходу ---------------------------------------------

class Status:
    def __init__(self, title):
        self.title, self.lines, self.t0, self.mid = title, [], time.time(), None
        r = subprocess.run(["tg", "send", "--html", f"<b>{esc(title)}</b>\nзапуск"], capture_output=True, text=True)
        self.mid = r.stdout.strip() if r.returncode == 0 else None

    def step(self, name, state="идёт"):
        self.lines = [l for l in self.lines if l[0] != name] + [(name, state, time.time())]
        self.render()

    def render(self, tail=""):
        if not self.mid:
            return
        body = "\n".join(f"{n}: {s}" for n, s, _ in self.lines)
        text = f"<b>{esc(self.title)}</b>\n{mmss(time.time() - self.t0)}\n\n{esc(body)}" + (f"\n\n{esc(tail)}" if tail else "")
        subprocess.run(["tg", "edit", self.mid, "--html", text[:4000]], capture_output=True)


def esc(s):
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def mmss(s):
    return f"{int(s // 60)}:{int(s % 60):02d}"


def sh(cmd, **kw):
    return subprocess.run(cmd, shell=isinstance(cmd, str), capture_output=True, text=True, **kw)


# --- исполнитель и планировщик -------------------------------------------------------------------------------

class ExecutorLimit(Exception):
    pass


# Запасные модели исполнителя (OpenCode «провайдер/модель» через запятую, по порядку, напр.
# opencode/hy4-flash-free,qwen/qwen3.8-max): при лимите текущей берётся следующая ещё не упёршаяся, и она остаётся
# до конца прогона. Провайдеры описаны в opencode-executor/opencode.jsonc, ключи — в worker.env.
FALLBACKS = [m.strip() for m in os.environ.get("JOB_APPLY_EXEC_FALLBACK", "").split(",") if m.strip()]
MODEL = None                                                      # None — модель из конфига исполнителя
LIMITED = set()                                                   # модели, упёршиеся в лимит в этом прогоне


def provider_limit(out):
    """Ошибка лимита провайдера в json-выводе OpenCode -> текст, иначе ''."""
    for line in out.splitlines():
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        err = ev.get("error") if ev.get("type") == "error" else None
        if isinstance(err, dict) and (err.get("status") == 429 or "limit" in str(err.get("type", "")).lower()):
            return f"{err.get('message', err.get('type'))}; retry через ~{int(err.get('retryAfterMs', 0) / 3.6e6)} ч"
    return ""


def executor(prompt, log, timeout=600, tries=2):
    """OpenCode из чистой папки с allowlist-конфигом. -> последний текст ответа ('' — не ответил)."""
    global MODEL
    attempt = 0
    while attempt < tries:
        attempt += 1
        work = tempfile.mkdtemp(prefix="ja-exec.")
        env = {**os.environ, "OPENCODE_CONFIG_DIR": str(EXEC_CONF)}
        cmd = [OPENCODE, "run", "--standalone", "--format", "json"] + (["-m", MODEL] if MODEL else []) + [prompt]
        timed_out = False
        try:
            p = subprocess.run(cmd, cwd=work, env=env, capture_output=True, text=True, timeout=timeout)
            out = p.stdout
        except subprocess.TimeoutExpired as e:
            timed_out = True
            out = (e.stdout or b"").decode(errors="ignore") if isinstance(e.stdout, bytes) else (e.stdout or "")
        Path(f"{log}.{attempt}{'.' + MODEL.replace('/', '_') if MODEL else ''}.jsonl").write_text(out)
        lim = provider_limit(out)
        if lim:
            # лимит провайдера: повтор той же модели не поможет — переходим на запасную (если есть),
            # иначе ExecutorLimit: текст «usage limit» ловит worker.sh, вернёт вакансию в очередь и остановится
            LIMITED.add(MODEL)
            nxt = next((m for m in FALLBACKS if m not in LIMITED), None)
            if nxt:
                if ST:
                    ST.step("исполнитель", f"лимит {MODEL or 'основной модели'} → {nxt}")
                MODEL, attempt = nxt, attempt - 1
                continue
            raise ExecutorLimit(f"usage limit исполнителя (OpenCode{', ' + MODEL if MODEL else ''}): {lim}")
        texts, tools = [], 0
        for line in out.splitlines():
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if ev.get("type") == "text":
                texts.append(ev.get("part", {}).get("text", ""))
            tools += ev.get("type") == "tool_use"
        if timed_out:
            # завис на старте (бесплатная модель так умеет) — повтор; работал и не уложился — повтор не поможет
            if tools >= 3:
                return f"TIMEOUT: {mmss(timeout)}, {tools} команд"
            continue
        if texts:
            return texts[-1]
    return ""


def planner(prompt, appdir, log, timeout=900, allowed=None):
    """claude -p: по умолчанию без браузера — только чтение, запись в папку отклика, resume.mjs, tg. -> финальный текст."""
    allowed = allowed or ["Read", "Write", "Edit", "Glob", "Grep", f"Bash(node {HERE}/resume.mjs:*)", "Bash(tg:*)",
                          "Bash(pdftoppm:*)"]
    cmd = [CLAUDE, "-p", prompt, "--output-format", "json", "--permission-mode", "acceptEdits",
           "--allowedTools", *allowed, "--add-dir", str(appdir), "--add-dir", str(CONF), "--add-dir", str(HOME)]
    if shutil.which("fish"):                                     # креды из config.fish (как у остальных прогонов)
        cmd = [shutil.which("fish"), "-c", "exec $argv", *cmd]
    try:
        p = subprocess.run(cmd, cwd=SKILL, capture_output=True, text=True, timeout=timeout)
        Path(log).write_text(p.stdout + p.stderr)
        res = json.loads(p.stdout or "{}")
        return res.get("result", "") if not res.get("is_error") else f"ERROR: {res.get('result', '')}"
    except (subprocess.TimeoutExpired, json.JSONDecodeError) as e:
        return f"ERROR: {e}"


def last_line(text, tag):
    m = re.findall(rf"^{tag}:\s*(.*)$", text or "", re.M)
    return m[-1].strip() if m else ""


# --- этапы --------------------------------------------------------------------------------------------------

RECON = """Ты исполнитель. Разведка вакансии для отклика. Ничего не заполняй и не отправляй.
Разрешены ТОЛЬКО эти команды (другие запрещены, не пробуй их и не пиши свои скрипты):
  {B} goto <url> | text 8000 | snap | click <ref> | live <url> | press Enter | fill <ref> <текст>
  node {H}/precheck.mjs --company '<компания>' --title '<должность>' --url '<url>'
Вакансия из дайджеста: «{title}» ({details}). Ссылка агрегатора: {href}. Пост: {post}.
{post_text}{hints}
1. Найди ЭТУ вакансию на сайте САМОГО работодателя (карьерный сайт компании; поиск на нём — через fill+press Enter).
   Агрегаторы (changellenge, youngjunior, hirify, hh) — только чтобы узнать компанию и название.
2. {B} live <url> и precheck.
3. Открой форму отклика (кнопка «Откликнуться» и т.п. на странице вакансии; cookie-баннеры закрывай).
   Внутри формы ничего не нажимай и не заполняй. Оставь форму открытой на экране.
Бюджет: не больше 30 команд. Сайт не открывается (ERR_TUNNEL/timeout) — повтори один раз, потом иди дальше.
После 20 команд без страницы вакансии у работодателя — больше не ищи: сразу последняя строка
RECON: not_found — <где искал> (или RECON: hh …, если нашёл на hh). Без итоговой строки разведка считается сбоем.
Если у работодателя нет своей формы, но вакансия есть на hh.ru, — не ищи дальше: live + precheck по hh-ссылке, затем
открой форму отклика hh прямой ссылкой {B} goto https://hh.ru/applicant/vacancy_response?vacancyId=<id из ссылки>
(кнопку «Откликнуться» не нажимай) и последняя строка RECON: hh <url вакансии на hh.ru> | <компания> | <должность>.
Последняя строка ответа ровно одна из:
RECON: ok <url вакансии на сайте работодателя> | <компания> | <должность>
RECON: hh <url вакансии на hh.ru> | <компания> | <должность>
RECON: closed — <почему>
RECON: blacklist — <что сказал precheck>
RECON: dup — <что сказал precheck>
RECON: not_found — <где искал>"""

PLAN = """Скилл job-apply, этап ПЛАН конвейера (браузера нет, форма уже открыта исполнителем). Сначала прочитай SKILL.md
(правила: только факты из master.yaml, без зарплаты, резюме под вакансию). Папка отклика: {appdir}
Входные файлы: {appdir}/vacancy.md (текст вакансии + live/precheck), {appdir}/form-snap.txt (поля формы: ref тип «подпись» *=обязательное).
Сделай:
1. Tailored-резюме в {appdir}/<Фамилия>_<Имя>_<TRACK>.yaml → node {H}/resume.mjs check (исправь всё, что не из мастера)
   → node {H}/resume.mjs render → PDF рядом. Посмотри PNG (pdftoppm -r 70 -png).
2. {appdir}/fill-plan.json:
   {{"url": "<url вакансии>", "company": "...", "title": "...", "resume_pdf": "<абсолютный путь PDF>",
     "cover_letter": "<текст или пусто>",
     "fields": [{{"label": "<подпись поля как в form-snap>", "value": "<точное значение>"}},
                {{"label": "...", "upload": "<абсолютный путь PDF>"}}, {{"label": "...", "check": true}},
                {{"label": "...", "select": "<пункт>"}}]}}
   Каждое заполняемое поле формы — ровно один пункт, значения дословные (телефон — как в профиле). Поля, которые
   не нужны, не включай. Галочки — только обязательные (*) согласия; рассылки/рекламу/подписки не отмечай. Нет данных для обязательного поля — спроси: tg ask "<вопрос>" --text (или --buttons).
3. {appdir}/tracker-row.json: {{"A": компания, "B": должность, "C": "{today}", "D": "Отклик", "E": "Ожидание ответа",
   "F": "<+3 раб. дня: что дальше>", "G": "Уточнить", "H": "<заметки>", "I": url, "J": "<папка/PDF>",
   "K": "<сопроводительное>", "L": "<все поля формы: значения>", "M": "<источник: {feed} → сайт работодателя>", "N": ""}}
Последняя строка: PLAN: ok   или   PLAN: skip — <почему не подаваться>"""

PLAN_HH = """
Это отклик на hh.ru (у работодателя своей формы нет); открыта форма отклика hh (form-snap.txt).
- Резюме на hh — по трекам: ~/.config/job-apply/hh-resumes.json (tracks: ml, da, dc, py; aliases: DS→ml, DA/PA/BA→da …).
  Tailored-yaml назови по алиасу трека как обычно; в fill-plan.json добавь "hh_track": "<ключ из tracks>" —
  код до заполнения перепишет это резюме на hh из твоего yaml (hh.mjs sync).
- В fields: выбор резюме — пункт с названием резюме этого трека, как он виден в form-snap; сопроводительное — в поле
  письма (если поле скрыто за «Сопроводительное письмо»/«Добавить» — так и подпиши поле, исполнитель раскроет);
  вопросы работодателя — ответы по профилю. Файл не загружаем: "resume_pdf" оставь, но upload в fields не нужен.
- tracker-row: M = «<источник> → hh.ru», H начни с «hh.ru: ».
"""

FILL = """Ты исполнитель. ЗАПОЛНИ открытую форму отклика СТРОГО по плану {appdir}/fill-plan.json. ОТПРАВЛЯТЬ НЕЛЬЗЯ
(кнопка отправки всё равно заблокирована без подтверждения пользователя — не пытайся).
Разрешены ТОЛЬКО: {B} snap | fill <ref> <текст> | fill --type <ref> <текст> | upload <ref> <файл> | check <ref> |
  select <ref> <пункт> | antselect <ref> <текст> | pick <текст> | click <ref> (только баннеры/раскрыть поле) | shot | text 3000
  и чтение файла плана. Свои скрипты, curl и т.п. запрещены.
Правила: значения только из плана, дословно. В поле — только значение из плана: не вводи пробные/тестовые значения.
Если маска съедает ввод через fill --type — один раз попробуй обычный fill. Обязательное поле, которого нет в плане,
или поле плана, которого нет на странице, — НЕ заполняй догадкой, остановись.
{recipe}{extra}После заполнения сделай snap и сверь значения.
Если узнал о форме неочевидное и общее для этого сайта (каким вызовом выбирается список, какое поле появляется после
выбора, как вводится дата/телефон) — в последнем сообщении перед строкой FILL напиши это строками «NOTE: …»
(без личных данных, только устройство формы). Последняя строка: FILL: ok   или   FILL: mismatch — <какое поле и почему>"""


REPAIR = """Ты чинишь форму отклика: исполнитель дважды заполнил её не по плану. Вкладка с формой уже открыта — работай в ней.
План: {appdir}/fill-plan.json (прочитай). Расхождения, которые нашла проверка кодом:
{problems}
Цель: форма = план. Значения — ТОЛЬКО из плана, дословно. Способ ввода любой: кастомные списки, радио/«свой вариант»
с полем ввода, поля в iframe (ref вида f2e5 / x0e5), скрытые поля за «Добавить»/«Раскрыть», баннеры поверх формы.
Команды: {B} snap | text 6000 | shot (потом Read {home}/shot.png) | fill <ref> <текст> | fill --type <ref> <текст> |
  upload <ref> <файл> | check <ref> | select <ref> <пункт> | antselect <ref> <текст> | pick <текст> | click <ref> | press <клавиша>
Нельзя: отправлять форму (кнопка отправки заблокирована кодом — не пытайся); вписывать что-либо не из плана или
менять значения плана; уходить на другие страницы и сайты; свои скрипты.
Файл «не загружен», а имя файла есть в text страницы — он загружен, не загружай заново.
Обязательное поле, для которого в плане нет значения (новый вопрос формы), — не придумывай. Спроси пользователя:
  tg ask "{head}: <вопрос формы дословно> (варианты: …)" --text
Ответил — впиши ответ и добавь поле в "fields" плана (Edit fill-plan.json: {{"label": …, "value": …}}), иначе проверка
сочтёт его лишним. Нет ответа — оставь поле пустым и закончи mismatch.
В конце snap и сверь с планом. Неочевидное устройство формы, общее для этого сайта, — строки «NOTE: …» (без личных
данных). Последняя строка: REPAIR: ok   или   REPAIR: mismatch — <что не вышло и почему>"""


def repair(appdir, problems, log):
    """claude -p с браузером чинит форму под план (значения фиксированы, способ ввода свободный). -> текст ответа."""
    plan = json.loads((appdir / "fill-plan.json").read_text(encoding="utf-8"))
    head = f"{plan.get('company', '?')} — {plan.get('title', '?')}"
    prompt = REPAIR.format(B=B, appdir=appdir, problems=problems.strip(), home=HOME, head=head.replace('"', "'"))
    return planner(prompt, appdir, log, allowed=["Read", "Edit", f"Bash(node {HERE}/browser.mjs:*)", "Bash(tg:*)"])


# Рецепты сайтов: устройство формы, общее для всех вакансий одного сайта (VK, Сбер, Ozon… — шаблонные).
# references/sites/<хост>.md — проверенные, в репо; $JOB_APPLY_HOME/sites/<хост>.md — NOTE-строки исполнителя
# из удачных заполнений. Оба идут в промпты плана и заполнения. Правил под отдельные вакансии не пишем.
SITES = [SKILL / "references" / "sites", HOME / "sites"]


def host_of(url):
    from urllib.parse import urlparse
    return (urlparse(url or "").hostname or "").removeprefix("www.")


def recipe(url):
    h = host_of(url)
    parts = [f.read_text(encoding="utf-8").strip() for d in SITES if h and (f := d / f"{h}.md").exists()]
    return "\n\n".join(p for p in parts if p)


def learn(url, out):
    """NOTE-строки исполнителя -> $JOB_APPLY_HOME/sites/<хост>.md (без дублей и без похожего на личные данные)."""
    h = host_of(url)
    notes = [n.strip() for n in re.findall(r"^NOTE:\s*(.+)$", out or "", re.M)]
    notes = [n for n in notes if "@" not in n and not re.search(r"\d{7,}|\+7", n)]
    if not h or not notes:
        return
    f = HOME / "sites" / f"{h}.md"
    f.parent.mkdir(parents=True, exist_ok=True)
    have = f.read_text(encoding="utf-8") if f.exists() else f"# {h} — заметки исполнителя (из удачных заполнений)\n"
    new = [n for n in notes if n not in have]
    if new:
        f.write_text(have.rstrip("\n") + "\n" + "".join(f"- {n}\n" for n in new), encoding="utf-8")


def handoff(appdir, why):
    """Готовые значения из плана -> manual.md + Telegram (текст и PDF). -> ("manual", note)."""
    plan = json.loads((appdir / "fill-plan.json").read_text(encoding="utf-8"))
    rows = []
    for f in plan.get("fields", []):
        v = f.get("value", f.get("select"))
        if v is not None:
            rows.append(f"{f['label']}: {v}")
        elif "upload" in f:
            rows.append(f"{f['label']}: файл {Path(f['upload']).name}")
        elif f.get("check"):
            rows.append(f"[x] {f['label']}")
    cl = (plan.get("cover_letter") or "").strip()
    head = f"{plan.get('company', '?')} — {plan.get('title', '?')}"
    text = ((f"[{head}]({plan['url']})" if plan.get("url") else head) + "\n"
            f"Заполнить руками ({why}).\n\n" + "\n".join(rows) + (f"\n\nСопроводительное:\n{cl}" if cl else ""))
    (appdir / "manual.md").write_text(text + "\n", encoding="utf-8")
    subprocess.run(["tg", "send", text[:4000]], capture_output=True)
    if plan.get("resume_pdf") and Path(plan["resume_pdf"]).exists():
        subprocess.run(["tg", "send", "Резюме для этого отклика", "--doc", plan["resume_pdf"]], capture_output=True)
    return "manual", f"{why}; значения в {appdir.name}/manual.md и в TG"


def recon_hints(appdir):
    """Что уже известно: ссылка, найденная прошлой разведкой этой вакансии, и карьерные сайты компаний из прошлых
    откликов (applied.tsv) — чтобы не перебирать job./career./hr. наугад."""
    out = []
    prev = appdir / "vacancy.md"
    if prev.exists():
        m = re.search(r"^RECON: (?:ok|hh) (\S+)", prev.read_text(encoding="utf-8"), re.M)
        if m:
            out.append(f"Прошлая разведка ЭТОЙ вакансии нашла её здесь: {m.group(1)} — начни с этой ссылки.")
    sites = {}
    applied = HOME / "applied.tsv"
    if applied.exists():
        from urllib.parse import urlparse
        for line in applied.read_text(encoding="utf-8").splitlines():
            f = line.split("\t")
            if len(f) > 3 and f[3].startswith("http") and "hh.ru" not in f[3]:
                h = urlparse(f[3]).hostname or ""
                if h and not re.search(r"changellenge|youngjunior|hirify|t\.me|habr", h):
                    sites.setdefault(f[1].strip(), h)
    if sites:
        out.append("Карьерные сайты компаний из прошлых откликов: " + "; ".join(f"{c} — {h}" for c, h in list(sites.items())[-40:]))
    return ("\n" + "\n".join(out)) if out else ""


def post_plain(q):
    """Полный текст поста канала из базы дайджеста (ссылки как «текст (url)»), "" если нет."""
    try:
        sys.path.insert(0, str(SKILL.parent / "job-digest" / "scripts"))
        import digest as D
        import html as H
        links = [u for u in (q.get("post"), q.get("href")) if u]
        row = next((r for u in links for r in D.db().execute(
            "select html from items where link = ? or guid = ? limit 1", (u, u))), None)
        if not row:
            return ""
        t = re.sub(r'<a [^>]*href="([^"]+)"[^>]*>(.*?)</a>', r"\2 (\1)", row[0], flags=re.S)
        t = H.unescape(re.sub(r"<br\s*/?>|</p>", "\n", t))
        return re.sub(r"<[^>]+>", "", t).strip()
    except Exception as e:
        print(f"WARN: текст поста: {e}", file=sys.stderr)
        return ""


def post_text(q):
    """Текст поста канала из базы дайджеста — t.me из браузера часто не грузится, а текст у нас уже есть."""
    t = post_plain(q)[:3000]
    return f"Текст поста (из базы дайджеста; t.me не открывай — всё нужное здесь):\n---\n{t}\n---" if t else ""


# Префильтр до разведки (без LLM): очевидные дубли и чужой город отсекаются за секунды, а не за минуты разведки.
MOSCOW = re.compile(r"москв|мск|moscow|удал[её]н|remote|онлайн|online|вся росси|любой город", re.I)
OTHER_CITY = re.compile(
    r"спб|санкт|петербург|питер|минск|беларус|казахстан|алмат|астан|ташкент|псков|казан|новосиб|екатеринб|"
    r"нижн\w* новгород|самар|ростов|краснодар|воронеж|пермь|уф[аы]|томск|омск|челябин|тюмен|калининград|"
    r"ярослав|тул[аы]\b|сочи|иннопол|регион|париж|paris|берлин|berlin|london|лондон|дубай|dubai|ереван|тбилиси", re.I)


def split_title(title):
    """«Должность — Компания» (hh, Changellenge) | «Должность / Компания» | «Должность в Компания» (youngjunior)."""
    for sep in (" — ", " / "):
        if sep in title:
            t, c = title.rsplit(sep, 1)
            return c.strip(), t.strip()
    if " в " in title:
        t, c = title.rsplit(" в ", 1)
        return c.strip(), t.strip()
    return "", title.strip()


def city_section(q):
    """Заголовок раздела поста-подборки («Москва:», «СПб:»…), под которым стоит эта вакансия."""
    text = post_plain(q)
    if not text:
        return ""
    href = re.sub(r"[?#].*", "", q.get("href", ""))
    head = ""
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        if not s.startswith(("-", "•", "—")) and s.endswith(":") and len(s) <= 40:
            head = s[:-1]
        elif (href and href in s) or (q["title"][:40] and q["title"][:40] in s):
            return head
    return ""


def prefilter(q):
    """(status, note) — пропустить без разведки; None — идти дальше. Ошибка тут никогда не пропускает вакансию."""
    try:
        if q.get("details", "").startswith("второй канал hh"):
            return None
        company, title = split_title(q["title"])
        if company:
            pc = sh(["node", str(HERE / "precheck.mjs"), "--company", company, "--title", title,
                     "--url", q.get("href", "")]).stdout
            first = pc.strip().splitlines()[0] if pc.strip() else ""
            if first.startswith("BLACKLIST"):
                return "skipped", f"префильтр: blacklist — {pc.strip().splitlines()[1:2] and pc.strip().splitlines()[1].strip()}"
            hit = next((l.strip() for l in pc.splitlines() if re.search(r"\bDUP\b|SIMILAR \(1\.00\)", l)), "")
            if hit:
                return "skipped", f"префильтр: dup — {hit[:200]}"
        where = " ".join(x for x in (city_section(q), q.get("details", "")) if x)
        if where and OTHER_CITY.search(where) and not MOSCOW.search(where):
            return "skipped", f"префильтр: город — «{where[:80]}», в профиле Москва без переезда"
    except Exception as e:
        print(f"WARN: префильтр: {e}", file=sys.stderr)
    return None


def run(key):
    q = json.loads(sh([sys.executable, "-I", str(HERE / "queue.py"), "show", key]).stdout)
    slug = re.sub(r"[^\w]+", "-", q["title"].lower())[:50].strip("-") or key
    appdir = HOME / "applications" / f"q{key.replace('.', '-')}-{slug}"
    appdir.mkdir(parents=True, exist_ok=True)
    logs = appdir / "logs"
    logs.mkdir(exist_ok=True)
    global ST
    st = ST = Status(q["title"])
    today = time.strftime("%Y-%m-%d")

    pf = prefilter(q)
    if pf:
        st.step("префильтр", pf[1])
        return pf

    # 1. разведка (второй канал hh — без неё: вакансия уже найдена на hh, сразу форма отклика)
    st.step("разведка")
    m = re.search(r"hh\.ru/vacancy/(\d+)", q.get("href", ""))
    if q.get("details", "").startswith("второй канал hh") and m:
        sh(f"{B} goto https://hh.ru/applicant/vacancy_response?vacancyId={m.group(1)}")
        out, r = "", f"hh https://hh.ru/vacancy/{m.group(1)} | {q['details'].split(':', 1)[-1].strip()}"
    else:
        out = executor(RECON.format(B=B, H=HERE, post_text=post_text(q), hints=recon_hints(appdir), **q), logs / "1-recon")
        r = last_line(out, "RECON")
    channel = "hh" if r.startswith("hh ") else "site"             # hh: форма отклика hh, тот же конвейер
    if not (r.startswith("ok") or channel == "hh"):
        st.step("разведка", r or "исполнитель не ответил")
        kind = r.split()[0] if r else ""
        # paused — только когда ждём человека у открытой формы; сбой разведки очередь не держит
        status = {"closed": "skipped", "blacklist": "skipped", "dup": "skipped", "not_found": "skipped"}.get(kind, "failed")
        # «не нашёл», потому что браузер не подключился (зависшая вкладка, CDP) — сбой, а не вердикт по вакансии:
        # skipped тут молча терял нормальные вакансии (27.11 — 7 штук за утро)
        if kind == "not_found" and re.search(r"браузер не (запущен|подключ|запуска)|CDP|connectOverCDP", out + r):
            status = "failed"
        if not r:                                                 # бюджет/время кончились без вердикта
            return "failed", f"разведка без итога ({last_line(out, 'TIMEOUT') or 'нет ответа'}): вакансию у работодателя не нашёл"
        return status, f"разведка: {r}"
    url = r.split()[1] if len(r.split()) > 1 else ""
    vac = sh(f"{B} text 20000").stdout
    live = sh(f"{B} live {url}").stdout if url else ""
    (appdir / "vacancy.md").write_text(f"URL: {url}\nRECON: {r}\n\nlive:\n{live}\n\n{vac}", encoding="utf-8")
    (appdir / "form-snap.txt").write_text(sh(f"{B} snap").stdout, encoding="utf-8")
    st.step("разведка", "готово")

    # 2. план (Claude)
    st.step("план и резюме")
    rec = recipe(url)
    rec_txt = f"\nРецепт сайта {host_of(url)} (с прошлых откликов — значения полей бери в его формате):\n{rec}\n" if rec else ""
    out = planner(PLAN.format(appdir=appdir, H=HERE, today=today, feed=q["feed"]) + rec_txt
                  + (PLAN_HH if channel == "hh" else ""), appdir, logs / "2-plan.json")
    p = last_line(out, "PLAN")
    if p.startswith("skip"):
        st.step("план и резюме", p)
        return "skipped", p
    if not p.startswith("ok") or not (appdir / "fill-plan.json").exists():
        st.step("план и резюме", "ошибка")
        return "failed", f"план: {out[-200:]}"
    st.step("план и резюме", "готово")
    if channel == "hh":                                            # резюме трека на hh — из tailored-файла отклика
        st.step("резюме на hh")
        track = json.loads((appdir / "fill-plan.json").read_text(encoding="utf-8")).get("hh_track", "")
        yml = next(iter(sorted(appdir.glob(f"*_{track}.yaml"))), None) if track else None
        if yml:
            sy = sh(["node", str(HERE / "hh.mjs"), "sync", track, str(yml)])
            st.step("резюме на hh", "обновлено" if sy.returncode == 0 else f"не обновил: {sy.stderr.strip()[-120:]}")
        else:
            st.step("резюме на hh", "трек не указан — отклик с текущим резюме")

    # 3–5. заполнение → проверка → гейт (с правками пользователя по кругу)
    extra = ""
    for round_ in range(1, 4):
        st.step("заполнение")
        out = executor(FILL.format(B=B, appdir=appdir, extra=extra, recipe=rec_txt.lstrip("\n")), logs / f"3-fill-{round_}")
        f = last_line(out, "FILL")
        st.step("заполнение", "готово" if f.startswith("ok") else (f or "нет ответа"))
        v = sh([sys.executable, "-I", str(HERE / "verify.py"), str(appdir)])
        st.step("проверка формы", "совпадает с планом" if v.returncode == 0 else "расхождение")
        if v.returncode:
            if round_ < 2:
                extra = f"Прошлая попытка не совпала с планом:\n{v.stdout}\nИсправь именно это.\n"
                continue
            st.step("ремонт формы")                              # Claude с браузером: цель — форма = план
            out = repair(appdir, v.stdout, logs / f"3-repair-{round_}.json")
            v = sh([sys.executable, "-I", str(HERE / "verify.py"), str(appdir)])
            st.step("ремонт формы", "совпадает с планом" if v.returncode == 0
                    else (last_line(out, "REPAIR") or out[-80:] or "нет ответа")[:80])
            if v.returncode:
                return handoff(appdir, f"заполнение не сошлось с планом (и после ремонта): {v.stdout.strip()[:200]}")
        learn(url, out)
        st.step("подтверждение", "жду тебя в чате")
        g = sh([sys.executable, "-I", str(HERE / "gate.py"), str(appdir)])
        if g.returncode == 0:
            token = last_line(g.stdout, "TOKEN")
            break
        if g.returncode == 4:                                    # правка: планировщик переделывает план
            edit = last_line(g.stdout, "EDIT")
            st.step("подтверждение", f"правка: {edit[:80]}")
            out = planner(f"Пользователь просит поправить отклик: «{edit}». Обнови {appdir}/fill-plan.json "
                          f"(и резюме/письмо, если нужно) по правилам SKILL.md. Последняя строка: PLAN: ok",
                          appdir, logs / f"2-plan-edit-{round_}.json")
            extra = "План обновлён после правки пользователя: перезаполни изменившиеся поля.\n"
            continue
        st.step("подтверждение", {2: "нет ответа", 3: "форма не совпала", 5: "стоп"}.get(g.returncode, "ошибка"))
        return "paused", {2: "нет ответа на подтверждение", 5: "пользователь остановил"}.get(g.returncode, g.stdout[-200:])
    else:
        return "paused", "слишком много правок"

    # 6. отправка — код
    st.step("отправка")
    snap = sh(f"{B} snap").stdout
    btn = [m.group(1) for m in re.finditer(r'^(\S+) button "([^"]*)"', snap, re.M)
           if re.search(r"откликн|отправ|подать|submit|apply|send", m.group(2), re.I)]
    if not btn:
        return "paused", "не нашёл кнопку отправки"
    before = sh(f"{B} text 20000").stdout                      # что было на странице ДО нажатия
    seen = {m.group(0).lower() for m in SUCCESS.finditer(before)}
    c = sh(f"{B} click {btn[-1]} --token {token}", env={**os.environ})
    after, ok = "", False
    for _ in range(6):                                           # тост «спасибо» бывает на пару секунд — ловим чаще
        time.sleep(1.5)
        after = sh(f"{B} text 20000").stdout
        # успех — только НОВАЯ фраза: «успешном прохождении стажировки» в тексте вакансии — не подтверждение
        if any(m.group(0).lower() not in seen for m in SUCCESS.finditer(after)) or \
                SUCCESS.findall(after).__len__() > SUCCESS.findall(before).__len__():
            ok = True
            break
    # браузер не пустил форму: обязательная галочка/поле (HTML5-подсказка) — точно не ушло
    # (сама подсказка браузера в текст страницы не попадает — смотрим и на обязательную неотмеченную галочку в snap)
    snap_after = sh(f"{B} snap").stdout
    blocked = re.search(r"Please (check this box|fill (out|in) this field|select)|Заполните это поле|Отметьте этот флажок|"
                        r"Выберите один из", after, re.I) or re.search(r"^\S+ checkbox .*\[ \] \*$", snap_after, re.M)
    sh(f"{B} shot {appdir}/after-submit.png")
    snap2 = sh(f"{B} snap").stdout
    (logs / "6-submit.txt").write_text(f"click rc={c.returncode}\n{c.stdout}{c.stderr}\n--- text\n{after}\n--- snap\n{snap2}",
                                       encoding="utf-8")
    plan = json.loads((appdir / "fill-plan.json").read_text())
    # форма сама очистилась (значений плана больше нет) и ошибок не видно — почти наверняка ушло
    vals = [str(f.get("value")) for f in plan.get("fields", []) if f.get("value")]
    reset = not c.returncode and vals and not any(v in snap2 for v in vals) and \
        not re.search(r"ошибк|обязательн|некоррект|error|required|invalid", after, re.I)
    if blocked:
        ok = reset = False
    if c.returncode or not (ok or reset):
        subprocess.run(["tg", "send", "Не уверен, что отклик ушёл: на странице нет подтверждения. Проверь сам.",
                        "--photo", str(appdir / "after-submit.png")], capture_output=True)
        st.step("отправка", "не подтверждено")
        return "paused", "отправка не подтверждена сайтом — проверить вручную, НЕ отправлять повторно"
    st.step("отправка", "сайт подтвердил" if ok else "форма очистилась, явного «спасибо» нет")

    # 7. учёт
    with open(HOME / "applied.tsv", "a", encoding="utf-8") as fh:
        fh.write("\t".join([today, plan["company"], plan["title"], plan["url"],
                            str(Path(plan.get("resume_pdf", "")).relative_to(HOME / "applications"))
                            if plan.get("resume_pdf", "").startswith(str(HOME / "applications")) else plan.get("resume_pdf", ""),
                            "отправлено (hh)" if channel == "hh" else "отправлено"]) + "\n")
    row = appdir / "tracker-row.json"
    t = sh([sys.executable, "-I", str(HERE / "tracker.py"), "add"], input=row.read_text()) if row.exists() else None
    st.step("трекер", (t.stdout.strip() if t else "нет строки")[:80])
    if channel == "site":                                          # та же вакансия на hh — в очередь вторым каналом
        st.step("hh.ru")
        h = sh([sys.executable, "-I", str(HERE / "second.py"), "after", str(appdir), key])
        st.step("hh.ru", (h.stdout.strip() or h.stderr.strip() or "—")[:80])
    return "done", f"{plan['company']} {plan['title']}"


ST = None
WORDS = {"done": "отправлено", "skipped": "пропущено", "paused": "пауза, нужен ты", "failed": "ошибка",
         "manual": "заполнить руками"}


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    try:
        status, note = run(sys.argv[1])
    except ExecutorLimit as e:
        status, note = "failed", str(e)
    except Exception as e:
        status, note = "failed", f"{type(e).__name__}: {e}"
    if ST:
        ST.render(tail=f"{WORDS.get(status, status)}: {note}")
    print(f"STATUS: {status} — {note}")


if __name__ == "__main__":
    main()
