#!/usr/bin/env python3
"""Сверка заполненной формы с планом — кодом, а не на слово исполнителя.

  verify.py <папка отклика>          читает fill-plan.json, снимает `browser.mjs snap`, сравнивает
  verify.py <папка> --snap file.txt  сравнить с готовым снимком (тесты)

fill-plan.json:
  {"url": …, "company": …, "title": …, "resume_pdf": …, "cover_letter": …,
   "fields": [{"label": "Имя", "value": "Сапар"}, {"label": "Резюме", "upload": "/…/x.pdf"},
              {"label": "Согласие", "check": true}, {"label": "Город", "select": "Москва"}]}

Правила: каждое value/select есть в форме дословно; файл загружен (имя совпадает); нужные галочки стоят;
поле с непустым значением, которого нет в плане, — расхождение (исполнитель что-то дописал от себя).
Выход 0 = VERIFY: ok, 1 = VERIFY: mismatch (список проблем выше).
"""
import json, re, subprocess, sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
LINE = re.compile(r'^(?P<ref>[fx]?\d*e\d+) (?P<kind>\S+) "(?P<label>[^"]*)"(?: value="(?P<value>[^"]*)")?(?P<rest>.*)$')


def snap():
    p = subprocess.run(["node", str(HERE / "browser.mjs"), "snap"], capture_output=True, text=True)
    if p.returncode:
        sys.exit(f"ERR: snap: {p.stderr.strip()}")
    return p.stdout


ATTACHED = re.compile(r"(открепить|удалить|заменить)\s+(файл|резюме)|remove file|replace file", re.I)


def parse(text):
    items = [m.groupdict() for m in map(LINE.match, text.splitlines()) if m]
    for i, it in enumerate(items):                      # галочка без подписи: подпись — соседняя ссылка/текст
        if it["kind"] in ("checkbox", "radio") and not it["label"].strip() and i + 1 < len(items):
            it["label"] = items[i + 1]["label"]
    return items


def norm(s):
    return re.sub(r"\s+", " ", (s or "").strip()).lower()


def digits(s):
    return re.sub(r"\D", "", s or "")


def same_long(got, want):
    """snap режет значения до 100 символов: длинный текст (письмо) совпал, если показанное — его начало."""
    g, w = norm(got).rstrip("…"), norm(want)
    return len(g) >= 90 and w.startswith(g)


CITY_LABEL = re.compile(r"\bгород|населенн|населённ|\bcity\b", re.I)
CITY_NOISE = {"россия", "рф", "russia", "г", "город"}


def same_city(label, item, want):
    """Подсказка города дописывает страну и регион: «Москва» → «Россия, г Москва», «Москва (Москва)».
    Только для полей города; любое другое лишнее слово («Тверская обл, д Москва») — уже другой город."""
    if not (CITY_LABEL.search(label) and CITY_LABEL.search(item["label"])):
        return False
    got, w = (set(re.findall(r"[\w-]+", norm(x).replace("ё", "е"))) for x in (item["value"], want))
    return bool(w) and w <= got and got - w <= CITY_NOISE


def shown_choice(label, item, want):
    """Кастомный select без value: подпись = «<поле> [<поле>] <выбранный пункт>»."""
    if item["kind"] != "combobox" or item["value"]:
        return False
    got, lab = norm(item["label"]), norm(label)
    if not lab or not got.startswith(lab + " "):
        return False
    while got.startswith(lab + " "):
        got = got[len(lab) + 1:]
    return got == norm(want)


def squash(s):
    return re.sub(r"\s+", "", s or "")


def page_text():
    """Текст страницы: после загрузки многие формы (Ozon) убирают input и показывают имя файла простым текстом."""
    p = subprocess.run(["node", str(HERE / "browser.mjs"), "text", "20000"], capture_output=True, text=True)
    return p.stdout if p.returncode == 0 else ""


def check(plan, items, text=None):
    problems, used = [], set()
    for f in plan.get("fields", []):
        label = f.get("label", "?")
        if "value" in f or "select" in f:
            want = str(f.get("value", f.get("select")))
            hit = [i for i in items if i["value"] is not None and (
                norm(i["value"]) == norm(want) or same_long(i["value"], want) or
                (digits(want) and len(digits(want)) >= 7 and digits(i["value"])[-10:] == digits(want)[-10:]) or
                same_city(label, i, want))]
            if not hit and "select" in f:            # выбор кнопкой-переключателем: в подписи кнопки — выбранный пункт
                hit = [i for i in items if i["kind"] in ("button", "combobox") and norm(i["label"]) == norm(want)
                       or shown_choice(label, i, want)]
            if not hit:
                problems.append(f"нет значения «{want}» ({label})")
            used.update(i["ref"] for i in hit)
        elif "upload" in f:
            name = Path(f["upload"]).name
            hit = [i for i in items if i["kind"] == "file" and name in (i["value"] or "")]
            # после загрузки многие формы прячут input и показывают «Открепить файл»/имя файла
            hit += [i for i in items if not hit and (name in i["label"] or ATTACHED.search(i["label"]))]
            if not hit:
                if text is None:
                    text = page_text()
                if squash(name) in squash(text):         # имя файла в тексте (вёрстка рвёт «имя» и «.pdf») = прикреплён
                    continue
                problems.append(f"файл не загружен: {name} ({label})")
            used.update(i["ref"] for i in hit)
        elif f.get("check"):
            hit = [i for i in items if i["kind"] in ("checkbox", "radio") and norm(label)[:25] in norm(i["label"])]
            # одинаковые подписи («Own variant» в двух вопросах): достаточно, что отмечен один из них
            if not any("[x]" in i["rest"] for i in hit):
                problems.append(f"не отмечено: {label}")
            used.update(i["ref"] for i in hit)
    phones = [digits(str(f.get("value", ""))) for f in plan.get("fields", [])]
    ru_phone = any(len(p) == 10 and p[0] == "9" or len(p) == 11 and p[:2] in ("79", "89") for p in phones)
    for i in items:                                     # лишнее: заполнено, но в плане такого нет
        if i["ref"] in used or i["kind"] in ("checkbox", "radio", "button", "link", "file"):
            continue
        if ru_phone and i["kind"] == "combobox" and norm(i["value"]) == "+7":     # код страны отдельным списком
            continue
        if i["value"]:                                  # предзаполненное сайтом тоже сюда: планировщик должен его учесть
            problems.append(f"лишнее значение не из плана: {i['ref']} {i['kind']} «{i['value'][:60]}»")
    return problems


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    d = Path(sys.argv[1])
    plan = json.loads((d / "fill-plan.json").read_text(encoding="utf-8"))
    offline = "--snap" in sys.argv
    text = Path(sys.argv[sys.argv.index("--snap") + 1]).read_text() if offline else snap()
    (d / "verify-snap.txt").write_text(text, encoding="utf-8")
    problems = check(plan, parse(text), "" if offline else None)
    for p in problems:
        print(f"- {p}")
    print("VERIFY: ok" if not problems else "VERIFY: mismatch")
    sys.exit(1 if problems else 0)


if __name__ == "__main__":
    main()
