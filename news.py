"""
Ежедневная подборка новостей для чтения с переводом по нажатию на слово.

Что делает:
1. Открывает казахскую версию Tengrinews и собирает ссылки на статьи.
2. Из свежих статей выбирает 3 новые, ближе всего к нужной длине (по умолчанию ~150 слов).
3. Через Groq готовит для каждого слова перевод (1–3 значения).
4. Если каких-то слов не хватает (например, кончился лимит), достраивает их при следующем запуске.
5. Сохраняет результат в docs/news.json — его показывает страница docs/index.html.
6. Раз в день пишет через Groq один учебный текст (диалог, рассказ, монолог, бытовая сценка)
   для уровня B2 и сохраняет его в docs/dialogs.json (вкладка «Диалоги»).

Запуск:  python news.py
Нужен секрет GROQ_API_KEY.
"""

import json
import os
import re
import sys
import time
from datetime import date
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

BASE = os.getenv("NEWS_BASE", "https://kaz.tengrinews.kz/")
LIST_PAGES = [BASE, urljoin(BASE, "news/")]
PER_DAY = int(os.getenv("NEWS_PER_DAY", "3"))            # сколько новостей в день
TARGET_WORDS = int(os.getenv("TARGET_WORDS", "150"))     # желаемая длина новости, слов
MIN_WORDS = int(os.getenv("MIN_WORDS", "80"))            # короче — пропускаем
MAX_WORDS = int(os.getenv("MAX_WORDS", "600"))           # длиннее — пропускаем
MAX_CHARS = 8000                                         # защита от слишком длинных текстов
KEEP = int(os.getenv("KEEP_ARTICLES", "15"))             # сколько статей хранить на странице
CHUNK = 1500                                             # размер куска текста для одного запроса
MAX_CHECK = 25                                           # сколько ссылок проверять за запуск
FILL_BATCH = 120                                         # слов в одном запросе при достройке
MAX_FILL_REQUESTS = 10                                    # запросов на достройку за один запуск
MAX_FILL_TRIES = 3                                       # сколько раз пытаться достроить статью

GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
if not GROQ_API_KEY:
    sys.exit("ОШИБКА: секрет GROQ_API_KEY пустой или не найден. Проверьте Settings → "
             "Secrets and variables → Actions → Repository secrets.")
GROQ_MODEL = os.getenv("GROQ_MODEL", "").strip()   # пусто = выбрать автоматически из доступных
GROQ_TPM = int(os.getenv("GROQ_TPM", "7000"))       # токенов в минуту, которые не хотим превышать
GROQ_MAX_TOKENS = int(os.getenv("GROQ_MAX_TOKENS", "6000"))

ROOT = Path(__file__).parent
OUT = ROOT / "docs" / "news.json"
SEEN = ROOT / "seen.json"
DIALOGS = ROOT / "docs" / "dialogs.json"
KEEP_DIALOGS = int(os.getenv("KEEP_DIALOGS", "30"))

HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                         "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"}

PROMPT = """Ты помогаешь русскоязычному человеку читать новости на казахском языке.
Ниже фрагмент новости. Для КАЖДОГО слова из фрагмента напиши одну строку в формате:
слово | начальная форма | значение 1; значение 2; значение 3

Правила:
- слово пиши в нижнем регистре ровно в той форме, как в тексте; каждое слово один раз;
- значений перевода на русский от 1 до 3, коротко: первое подходит именно в этом тексте,
  остальные — другие частые значения слова (только если они действительно есть);
- имена и названия: в третьей части просто русская запись или оригинал; числа не нужны;
- никаких заголовков, нумерации и пояснений — только строки.

Фрагмент:
"""

FILL_PROMPT = """Переведи казахские слова из новости на русский. Для КАЖДОГО слова напиши одну строку:
слово | начальная форма | значение 1; значение 2; значение 3

Правила: слово пиши ровно как в списке; значений от 1 до 3, коротко (первое — самое подходящее
для новости); имена и названия — просто русская запись или оригинал; никаких заголовков,
нумерации и пояснений — только строки.

"""

KINDS = ["диалог", "рассказ с диалогами", "монолог", "бытовая сценка из жизни (рассказ с живыми репликами)"]

TOPICS = [
    "знакомство с новыми соседями", "приём у врача в поликлинике", "в аптеке", "торг на рынке (базаре)",
    "поездка в такси", "заселение в отель, разговор на ресепшене", "в кафе: заказ и счёт",
    "собеседование на работу", "разговор с начальником о повышении", "в банке: оформление карты или кредита",
    "в ЦОНе: получение справки", "аренда квартиры", "ремонт в квартире, разговор с мастером",
    "встреча друзей после долгой разлуки", "планы на выходные", "поход в театр или кино",
    "свадьба (той): приглашение гостей", "визит к родственникам, дастархан", "покупка телефона в магазине",
    "задержка рейса или поезда", "телефонный разговор: ошибся номером или курьер ищет адрес",
    "жалоба в магазине и возврат товара", "спор соседей из-за шума или парковки",
    "студент и преподаватель: перенос срока сдачи", "разговор о погоде и настроении за чаем",
    "выезд на природу, шашлык", "тренировка в зале, разговор с тренером",
    "бабушка рассказывает внуку о традициях", "обсуждение новостей с коллегами за обедом",
    "выбор подарка на день рождения", "прохожий помогает заблудившемуся туристу в Астане",
]

TEXT_PROMPT = """Напиши на казахском языке {kind} на тему «{topic}» для читателя с уровнем B2.

Требования:
- живой, естественный казахский язык, каким говорят в жизни; уместно использовать устойчивые
  выражения, разговорные обороты и иногда пословицы, но без перебора;
- объём 180–250 слов;
- у диалога и рассказа с диалогами — 2–3 героя с казахскими именами, каждая реплика с новой строки
  и с тире; у монолога — речь от первого лица;
- пиши только по-казахски: без перевода, без пояснений.

Формат ответа: первая строка — короткий заголовок на казахском (до 6 слов), дальше сам текст.
"""

REVIEW_PROMPT = """Ты носитель казахского языка и редактор. Проверь текст ниже: исправь грамматические ошибки,
неестественные обороты и опечатки. Если всё хорошо — оставь без изменений. Сохрани формат:
первая строка — заголовок, дальше текст, реплики с новой строки. Верни только исправленный
текст на казахском, без комментариев.

"""

WORD_RE = re.compile(r"[^\W\d_]+(?:[-’'][^\W\d_]+)*")
ID_RE = re.compile(r"-(\d{5,8})/?$")
KZ_LETTERS = set("әғқңөұүһіӘҒҚҢӨҰҮҺІ")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}")


# ---------- поиск и чтение статей ----------

def list_links():
    """Ссылки на статьи (адрес заканчивается номером), в порядке появления на странице."""
    found = []
    for page in LIST_PAGES:
        try:
            r = requests.get(page, headers=HEADERS, timeout=30)
            r.raise_for_status()
        except Exception as e:
            print(f"Не открылась страница {page}: {e}")
            continue
        soup = BeautifulSoup(r.text, "html.parser")
        for a in soup.find_all("a", href=True):
            url = urljoin(page, a["href"]).split("#")[0].split("?")[0]
            p = urlparse(url)
            if p.netloc.endswith("tengrinews.kz") and ID_RE.search(p.path) and url not in found:
                found.append(url)
    return found


def article_id(url):
    m = ID_RE.search(urlparse(url).path)
    return m.group(1) if m else url


def extract_pub(soup):
    """Дата и время выхода оригинальной новости (строка ISO) или пустая строка."""
    for css, attr in (('meta[property="article:published_time"]', "content"),
                      ('meta[name="article:published_time"]', "content"),
                      ('meta[itemprop="datePublished"]', "content"),
                      ('time[itemprop="datePublished"]', "datetime"),
                      ('meta[property="og:published_time"]', "content"),
                      ("time[datetime]", "datetime")):
        tag = soup.select_one(css)
        value = (tag.get(attr) or "").strip() if tag else ""
        if DATE_RE.match(value):
            return value
    for sc in soup.find_all("script", type="application/ld+json"):
        m = re.search(r'"datePublished"\s*:\s*"([^"]+)"', sc.string or sc.get_text() or "")
        if m and DATE_RE.match(m.group(1).strip()):
            return m.group(1).strip()
    return ""


def fetch_article(url):
    """Возвращает (заголовок, текст, дата выхода). Текст — абзацы через пустую строку."""
    r = requests.get(url, headers=HEADERS, timeout=30)
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")
    pub = extract_pub(soup)  # до удаления скриптов: дата может лежать в них
    for tag in soup(["script", "style", "nav", "footer", "aside", "header", "form", "noscript"]):
        tag.decompose()
    h1 = soup.find("h1")
    title = h1.get_text(" ", strip=True) if h1 else ""

    # Основной текст = блок, в котором больше всего длинных абзацев
    groups = {}
    for p in soup.find_all("p"):
        t = p.get_text(" ", strip=True)
        if len(t) < 30:
            continue
        groups.setdefault(id(p.parent), []).append(t)
    if not groups:
        return title, "", pub
    paras = max(groups.values(), key=lambda g: sum(len(t) for t in g))
    return title, "\n\n".join(paras), pub


def looks_kazakh(text):
    letters = [c for c in text if c.isalpha()]
    return bool(letters) and sum(c in KZ_LETTERS for c in letters) / len(letters) > 0.02


def trim(text):
    if len(text) <= MAX_CHARS:
        return text
    return text[:MAX_CHARS].rsplit("\n\n", 1)[0]


def chunks(text):
    parts, cur = [], ""
    for para in text.split("\n\n"):
        if cur and len(cur) + len(para) > CHUNK:
            parts.append(cur)
            cur = ""
        cur += ("\n\n" if cur else "") + para
    if cur:
        parts.append(cur)
    return parts


def words_of(text):
    return {w.lower() for w in WORD_RE.findall(text)}


# ---------- Groq ----------

class QuotaError(Exception):
    """Лимит Groq кончился или сервис недоступен."""


PREFERRED_MODELS = ["openai/gpt-oss-120b", "openai/gpt-oss-20b"]
NOT_TEXT = ("whisper", "tts", "orpheus", "guard", "safeguard", "compound", "embed", "distil")
_model = None
last_tokens = 0  # сколько токенов потратил последний запрос


def get_model():
    """Название модели Groq: из GROQ_MODEL или подбирается из списка доступных этому ключу."""
    global _model
    if _model:
        return _model
    try:
        r = requests.get("https://api.groq.com/openai/v1/models",
                         headers={"Authorization": f"Bearer {GROQ_API_KEY}"}, timeout=30)
        r.raise_for_status()
        ids = [m["id"] for m in r.json().get("data", [])]
    except Exception as e:
        print(f"Не удалось получить список моделей Groq: {e}")
        _model = GROQ_MODEL or PREFERRED_MODELS[0]
        return _model
    print("Доступные модели Groq: " + ", ".join(sorted(ids)))
    if GROQ_MODEL and GROQ_MODEL in ids:
        _model = GROQ_MODEL
    else:
        if GROQ_MODEL:
            print(f"Модели {GROQ_MODEL} нет в списке — выбираю другую")
        chat = sorted(i for i in ids if not any(w in i.lower() for w in NOT_TEXT))
        _model = next((m for m in PREFERRED_MODELS if m in ids), chat[0] if chat else "")
    if not _model:
        sys.exit("ОШИБКА: у этого ключа Groq нет доступных текстовых моделей.")
    print(f"Использую модель Groq: {_model}")
    return _model


def ask_groq(prompt, temperature=0.2):
    global last_tokens
    model = get_model()
    body = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": temperature,
        "max_tokens": GROQ_MAX_TOKENS,
    }
    if "gpt-oss" in model:
        body["reasoning_effort"] = "low"  # меньше «размышлений» — быстрее и дешевле по токенам
    for attempt in (1, 2):
        r = requests.post(
            "https://api.groq.com/openai/v1/chat/completions",
            headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
            json=body,
            timeout=120,
        )
        if r.status_code == 429 and attempt == 1:
            try:
                wait = float(r.headers.get("retry-after", "20"))
            except ValueError:
                wait = 20
            if wait <= 90:
                print(f"Groq: лимит в минуту, жду {wait:.0f} с и повторяю")
                time.sleep(wait + 1)
                continue
        if r.status_code in (404, 413, 429, 500, 502, 503):
            raise QuotaError(f"Groq {model}: {r.status_code} {r.text.replace(chr(10), ' ')[:500]}")
        if not r.ok:
            raise RuntimeError(f"Groq {model}: {r.status_code} {r.text[:300]}")
        data = r.json()
        last_tokens = int(data.get("usage", {}).get("total_tokens", 0) or 0)
        return data["choices"][0]["message"].get("content") or ""
    raise QuotaError("Groq: не удалось получить ответ")


def pace():
    """Пауза между запросами, чтобы не упереться в лимит токенов в минуту."""
    time.sleep(max(5.0, last_tokens * 60.0 / GROQ_TPM))


def parse_lines(raw):
    """Разбирает строки вида «слово | начальная форма | значение 1; значение 2»."""
    out = {}
    for line in raw.splitlines():
        line = line.strip().strip("`").strip()
        if line.count("|") < 2:
            continue
        parts = [x.strip() for x in line.split("|")]
        word = re.sub(r"^\s*(?:[-*•]|\d+[.)])\s*", "", parts[0]).strip("«»“”\"'[]() ").lower()
        if not word or " " in word or word == "слово":
            continue
        meanings = [m.strip() for m in parts[2].split(";") if m.strip()][:3]
        if not meanings:
            continue
        entry = {"r": meanings}
        lemma = parts[1].strip()
        if lemma and lemma.lower() != word:
            entry["l"] = lemma
        out[word] = entry
    return out


def translate(prompt):
    for attempt in (1, 2):
        try:
            raw = ask_groq(prompt).strip()
            entries = parse_lines(raw)
            if entries:
                return entries
            print(f"Ответ нейросети не разобран (попытка {attempt}). Начало ответа: {raw[:200]!r}")
        except QuotaError:
            raise
        except Exception as e:
            print(f"Словарь не получился (попытка {attempt}): {e}")
        pace()
    return {}


def fill_gaps(articles):
    """Достраивает переводы слов, которых не хватает в сохранённых статьях."""
    used = 0
    for a in articles:
        g = a.setdefault("g", {})
        missing = sorted(words_of(a["text"]) - set(g))
        if not missing:
            a.pop("lim", None)
            continue
        if a.get("tries", 0) >= MAX_FILL_TRIES:
            a.pop("lim", None)
            continue
        title = a.get("title", "")
        print(f"Не хватает переводов ({len(missing)}): {title[:50]}")
        got_any = False
        try:
            for i in range(0, len(missing), FILL_BATCH):
                if used >= MAX_FILL_REQUESTS:
                    return
                used += 1
                batch = ", ".join(missing[i:i + FILL_BATCH])
                got = translate(FILL_PROMPT + f"Заголовок новости: {title}\n\nСлова:\n" + batch)
                g.update(got)
                got_any = got_any or bool(got)
                pace()
        except QuotaError:
            a["lim"] = True
            raise
        if got_any:
            a["tries"] = a.get("tries", 0) + 1
        if not (words_of(a["text"]) - set(g)):
            a.pop("lim", None)


def backfill_pub(articles):
    """Для сохранённых статей без даты выхода пробует найти её на странице оригинала."""
    for a in articles:
        if "pub" in a or not str(a.get("url", "")).startswith("https://"):
            continue
        try:
            r = requests.get(a["url"], headers=HEADERS, timeout=30)
            r.raise_for_status()
            a["pub"] = extract_pub(BeautifulSoup(r.text, "html.parser"))
        except Exception as e:
            print(f"Не удалось узнать дату выхода {a['url']}: {e}")
            continue
        time.sleep(0.5)


# ---------- основная часть ----------

def run_news():
    seen = json.loads(SEEN.read_text(encoding="utf-8")) if SEEN.exists() else []
    old = json.loads(OUT.read_text(encoding="utf-8")) if OUT.exists() else {"articles": []}
    articles = old.get("articles", [])

    links = list_links()
    print(f"Ссылок на статьи найдено: {len(links)}")
    if not links:
        sys.exit("ОШИБКА: не нашёл ни одной ссылки на статью. Скорее всего, сайт изменил "
                 "устройство страниц — пришлите этот лог Claude.")

    # 1. Собираем подходящих кандидатов
    cands, checked = [], 0
    for url in links:
        if checked >= MAX_CHECK:
            break
        aid = article_id(url)
        if aid in seen:
            continue
        checked += 1
        try:
            title, text, pub = fetch_article(url)
        except Exception as e:
            print(f"Не открылась статья {url}: {e}")
            continue
        words = len(text.split())
        if words < MIN_WORDS or words > MAX_WORDS:
            print(f"Не подходит по длине ({words} слов): {url}")
            continue
        if not looks_kazakh(text):
            print(f"Не на казахском: {url}")
            continue
        cands.append({"id": aid, "url": url, "title": title, "text": trim(text),
                      "words": words, "pub": pub})
        time.sleep(0.5)

    # 2. Выбираем те, что ближе всего к нужной длине
    cands.sort(key=lambda c: abs(c["words"] - TARGET_WORDS))
    new, quota = [], False
    for c in cands[:PER_DAY]:
        print(f"Беру: {c['title'][:60]} ({c['words']} слов, дата выхода: {c['pub'] or 'не найдена'})")
        art = {"id": c["id"], "url": c["url"], "title": c["title"], "pub": c["pub"],
               "date": date.today().isoformat(), "text": c["text"], "g": {}}
        try:
            for part in chunks(c["text"]):
                art["g"].update(translate(PROMPT + part))
                pace()
        except QuotaError as e:
            print(f"Groq недоступен или кончился лимит: {str(e)[:300]}")
            art["lim"] = True
            quota = True
        new.append(art)
        seen.append(c["id"])
        if quota:
            print("Останавливаюсь, чтобы не тратить лимит. Недостающее достроится при следующем запуске.")
            break

    if not new:
        print("Новых подходящих статей нет.")
    articles = (new + articles)[:KEEP]

    # 3. Достраиваем недостающие переводы и даты выхода
    if not quota:
        try:
            fill_gaps(articles)
        except QuotaError as e:
            print(f"Groq недоступен при достройке: {str(e)[:300]}")
    backfill_pub(articles)

    if not articles:
        return quota
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(json.dumps({"updated": date.today().isoformat(), "articles": articles},
                              ensure_ascii=False), encoding="utf-8")
    SEEN.write_text(json.dumps(seen[-500:], ensure_ascii=False), encoding="utf-8")
    print(f"Готово: добавлено статей — {len(new)}")
    return quota


# ---------- учебные тексты (диалоги, рассказы, монологи) ----------

def split_title(raw):
    """Первая строка — заголовок, остальное — текст; каждая реплика — отдельный абзац."""
    lines = [ln.strip() for ln in raw.replace("```", "").splitlines() if ln.strip()]
    if not lines:
        return "", ""
    title = ""
    if len(lines) > 1 and len(lines[0].split()) <= 10 and not lines[0].startswith(("—", "-", "–")):
        title = lines.pop(0).strip("#*«»\"“” ").strip()
    return title, "\n\n".join(lines)


def make_text(kind, topic):
    """Пишет и проверяет учебный текст. Возвращает (заголовок, текст) или None."""
    title = text = ""
    for attempt in (1, 2):
        raw = ask_groq(TEXT_PROMPT.format(kind=kind, topic=topic), temperature=0.8)
        title, text = split_title(raw)
        pace()
        if len(text.split()) >= 100 and looks_kazakh(text):
            break
        print(f"Текст не подошёл (попытка {attempt}): слов {len(text.split())}, "
              f"казахский: {looks_kazakh(text)}")
        text = ""
    if not text:
        return None
    try:  # второй проход: проверка грамматики и естественности
        fixed_title, fixed = split_title(ask_groq(REVIEW_PROMPT + title + "\n\n" + text, temperature=0.2))
        pace()
        if len(fixed) >= 0.7 * len(text) and looks_kazakh(fixed):
            title, text = fixed_title or title, fixed
        else:
            print("Проверка вернула странный ответ — оставляю исходный текст")
    except QuotaError as e:
        print(f"Проверка текста пропущена: {str(e)[:200]}")
    return title, text


def run_dialog():
    data = json.loads(DIALOGS.read_text(encoding="utf-8")) if DIALOGS.exists() else {"items": []}
    items = data.get("items", [])
    today = date.today().isoformat()

    if not any(i.get("date") == today for i in items):
        n = date.today().toordinal()
        kind, topic = KINDS[n % len(KINDS)], TOPICS[n % len(TOPICS)]
        print(f"Пишу текст: {kind} — {topic}")
        try:
            made = make_text(kind, topic)
        except QuotaError as e:
            print(f"Groq недоступен, текст на сегодня не написан: {str(e)[:300]}")
            made = None
        if made:
            title, text = made
            item = {"id": "d" + today.replace("-", ""), "date": today, "kind": kind, "topic": topic,
                    "title": title or topic, "text": text, "g": {}}
            try:
                for part in chunks(text):
                    item["g"].update(translate(PROMPT + part))
                    pace()
            except QuotaError as e:
                print(f"Groq недоступен или кончился лимит: {str(e)[:300]}")
                item["lim"] = True
            items.insert(0, item)
            print(f"Текст готов: {item['title']} ({len(text.split())} слов)")
        else:
            print("Текст на сегодня не получился — попробую при следующем запуске.")

    items = items[:KEEP_DIALOGS]
    try:
        fill_gaps(items)
    except QuotaError as e:
        print(f"Groq недоступен при достройке: {str(e)[:300]}")
    if items:
        DIALOGS.parent.mkdir(exist_ok=True)
        DIALOGS.write_text(json.dumps({"updated": today, "items": items}, ensure_ascii=False),
                           encoding="utf-8")


def main():
    quota, error = False, None
    try:
        quota = run_news()
    except SystemExit as e:  # например, сайт новостей изменился: тексты всё равно пишем
        error = e
    if not quota:
        run_dialog()
    if error:
        raise error


if __name__ == "__main__":
    main()
