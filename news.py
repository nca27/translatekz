"""
Ежедневная подборка новостей для чтения с переводом по нажатию на слово.

Что делает:
1. Открывает казахскую версию Tengrinews и собирает ссылки на статьи.
2. Из свежих статей выбирает 3 новые, ближе всего к нужной длине (по умолчанию ~150 слов).
3. Через Gemini готовит для каждого слова перевод (1–3 значения).
4. Если каких-то слов не хватает (например, кончился лимит), достраивает их при следующем запуске.
5. Сохраняет результат в docs/news.json — его показывает страница docs/index.html.

Запуск:  python news.py
Нужен только секрет GEMINI_API_KEY.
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
CHUNK = 3000                                             # размер куска текста для одного запроса
MAX_CHECK = 25                                           # сколько ссылок проверять за запуск
FILL_BATCH = 150                                         # слов в одном запросе при достройке
MAX_FILL_REQUESTS = 6                                    # запросов на достройку за один запуск
MAX_FILL_TRIES = 3                                       # сколько раз пытаться достроить статью

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
if not GEMINI_API_KEY:
    sys.exit("ОШИБКА: секрет GEMINI_API_KEY пустой или не найден.")
GEMINI_MODELS = [m.strip() for m in
                 os.getenv("GEMINI_MODELS", "gemini-3.8-flash,gemini-3.5-flash-lite").split(",")
                 if m.strip()]

# Запасная нейросеть: включается, если у Gemini кончился лимит (секрет GROQ_API_KEY)
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
GROQ_MODEL = os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile")

ROOT = Path(__file__).parent
OUT = ROOT / "docs" / "news.json"
SEEN = ROOT / "seen.json"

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

WORD_RE = re.compile(r"[^\W\d_]+(?:[-’'][^\W\d_]+)*")
ID_RE = re.compile(r"-(\d{5,8})/?$")
KZ_LETTERS = set("әғқңөұүһіӘҒҚҢӨҰҮҺІ")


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


def fetch_article(url):
    """Возвращает (заголовок, текст). Текст — абзацы через пустую строку."""
    r = requests.get(url, headers=HEADERS, timeout=30)
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")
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
        return title, ""
    paras = max(groups.values(), key=lambda g: sum(len(t) for t in g))
    return title, "\n\n".join(paras)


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


# ---------- Gemini ----------

class QuotaError(Exception):
    """Лимит Gemini кончился или модели недоступны."""


def ask_gemini(prompt):
    last_error = None
    for model in GEMINI_MODELS:
        for attempt in (1, 2, 3):
            r = requests.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                headers={"x-goog-api-key": GEMINI_API_KEY},
                json={
                    "contents": [{"parts": [{"text": prompt}]}],
                    "generationConfig": {"temperature": 0.2, "maxOutputTokens": 20000},
                },
                timeout=120,
            )
            if r.status_code == 404:  # такой модели нет
                last_error = f"{model}: 404"
                print(f"Gemini {last_error} — пробую следующую модель")
                break
            if r.status_code in (429, 503):  # лимит или перегрузка
                body = r.text.replace("\n", " ")
                last_error = f"{model}: {r.status_code} {body[:700]}"
                print(f"Gemini {last_error}")
                if "PerDay" in body:  # дневной лимит — ждать бесполезно
                    print("Это дневной лимит, ждать бесполезно.")
                    break
                m = re.search(r'"retryDelay":\s*"(\d+)', body)
                wait = int(m.group(1)) + 2 if m else 20
                if attempt < 3 and wait <= 70:
                    print(f"Жду {wait} с и повторяю")
                    time.sleep(wait)
                    continue
                break
            if not r.ok:
                raise RuntimeError(f"Gemini {model}: {r.status_code} {r.text[:300]}")
            parts = r.json()["candidates"][0]["content"]["parts"]
            return "".join(p.get("text", "") for p in parts if not p.get("thought"))
    raise QuotaError(f"Все модели Gemini недоступны. Последняя ошибка: {last_error}")


def ask_groq(prompt):
    for attempt in (1, 2):
        r = requests.post(
            "https://api.groq.com/openai/v1/chat/completions",
            headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
            json={
                "model": GROQ_MODEL,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.2,
                "max_tokens": 8000,
            },
            timeout=120,
        )
        if r.status_code == 429 and attempt == 1:
            try:
                wait = float(r.headers.get("retry-after", "20"))
            except ValueError:
                wait = 20
            if wait <= 60:
                print(f"Groq: лимит в минуту, жду {wait:.0f} с и повторяю")
                time.sleep(wait + 1)
                continue
        if r.status_code in (404, 429, 500, 502, 503):
            raise QuotaError(f"Groq {GROQ_MODEL}: {r.status_code} {r.text.replace(chr(10), ' ')[:500]}")
        if not r.ok:
            raise RuntimeError(f"Groq: {r.status_code} {r.text[:300]}")
        return r.json()["choices"][0]["message"]["content"]
    raise QuotaError("Groq: не удалось получить ответ")


gemini_down = False  # после первого отказа Gemini в этом запуске сразу идём в Groq


def ask_llm(prompt, force_groq=False):
    """Сначала Gemini; если недоступен — Groq (если задан ключ)."""
    global gemini_down
    if force_groq and GROQ_API_KEY:
        return ask_groq(prompt)
    if not gemini_down:
        try:
            return ask_gemini(prompt)
        except QuotaError as e:
            if not GROQ_API_KEY:
                raise
            gemini_down = True
            print(f"Gemini недоступен ({str(e)[:150]}) — дальше работаю через Groq")
    if not GROQ_API_KEY:
        raise QuotaError("Gemini недоступен, а ключ Groq не задан")
    return ask_groq(prompt)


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
            # со второй попытки, если есть ключ, пробуем другую нейросеть (Groq)
            raw = ask_llm(prompt, force_groq=(attempt == 2)).strip()
            entries = parse_lines(raw)
            if entries:
                return entries
            print(f"Ответ нейросети не разобран (попытка {attempt}). Начало ответа: {raw[:200]!r}")
        except QuotaError:
            raise
        except Exception as e:
            print(f"Словарь не получился (попытка {attempt}): {e}")
        time.sleep(5)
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
                time.sleep(13)
        except QuotaError:
            a["lim"] = True
            raise
        if got_any:
            a["tries"] = a.get("tries", 0) + 1
        if not (words_of(a["text"]) - set(g)):
            a.pop("lim", None)


# ---------- основная часть ----------

def main():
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
            title, text = fetch_article(url)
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
        cands.append({"id": aid, "url": url, "title": title, "text": trim(text), "words": words})
        time.sleep(0.5)

    # 2. Выбираем те, что ближе всего к нужной длине
    cands.sort(key=lambda c: abs(c["words"] - TARGET_WORDS))
    new, quota = [], False
    for c in cands[:PER_DAY]:
        print(f"Беру: {c['title'][:60]} ({c['words']} слов)")
        art = {"id": c["id"], "url": c["url"], "title": c["title"],
               "date": date.today().isoformat(), "text": c["text"], "g": {}}
        try:
            for part in chunks(c["text"]):
                art["g"].update(translate(PROMPT + part))
                time.sleep(13)  # бесплатный тариф Gemini ограничивает число запросов в минуту
        except QuotaError as e:
            print(f"Нейросети недоступны (лимит или перегрузка): {str(e)[:300]}")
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

    # 3. Достраиваем недостающие переводы
    if not quota:
        try:
            fill_gaps(articles)
        except QuotaError as e:
            print(f"Нейросети недоступны при достройке: {str(e)[:300]}")

    if not articles:
        return
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(json.dumps({"updated": date.today().isoformat(), "articles": articles},
                              ensure_ascii=False), encoding="utf-8")
    SEEN.write_text(json.dumps(seen[-500:], ensure_ascii=False), encoding="utf-8")
    print(f"Готово: добавлено статей — {len(new)}")


if __name__ == "__main__":
    main()
