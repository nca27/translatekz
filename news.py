"""
Ежедневная подборка новостей для чтения с переводом по нажатию на слово.

Что делает:
1. Открывает казахскую версию Tengrinews и собирает ссылки на статьи.
2. Берёт 3 новые статьи (не короткие, на казахском, которых ещё не было).
3. Через Gemini готовит перевод каждого слова.
4. Сохраняет результат в docs/news.json — его показывает страница docs/index.html.

Запуск:  python news.py
Нужен только секрет GEMINI_API_KEY (тот же, что у бота).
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
PER_DAY = int(os.getenv("NEWS_PER_DAY", "3"))         # сколько новостей в день
MIN_CHARS = int(os.getenv("MIN_CHARS", "900"))        # короче — пропускаем
MAX_CHARS = int(os.getenv("MAX_CHARS", "8000"))       # длиннее — обрезаем по абзацу
KEEP = int(os.getenv("KEEP_ARTICLES", "15"))          # сколько статей хранить на странице
CHUNK = 4000                                          # размер куска текста для одного запроса
MAX_CHECK = 30                                        # сколько ссылок проверять за один запуск

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
if not GEMINI_API_KEY:
    sys.exit("ОШИБКА: секрет GEMINI_API_KEY пустой или не найден.")
GEMINI_MODELS = [m.strip() for m in
                 os.getenv("GEMINI_MODELS", "gemini-3.8-flash,gemini-3.5-flash-lite").split(",")
                 if m.strip()]

ROOT = Path(__file__).parent
OUT = ROOT / "docs" / "news.json"
SEEN = ROOT / "seen.json"

HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                         "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"}

PROMPT = """Ты помогаешь русскоязычному человеку читать новости на казахском языке.
Ниже фрагмент новости. Для КАЖДОГО слова из фрагмента дай начальную (словарную) форму и перевод
на русский: по смыслу в этом тексте, коротко (1–3 слова).
Если слово стоит в форме с окончаниями, в поле "n" коротко поясни форму по-русски
(например: «мн. число», «винительный падеж», «прошедшее время»). Если форма начальная — "n" пустое.
Имена собственные, числа и слова, одинаковые с русскими, можно пропустить.
Каждое слово дай один раз; ключ — слово в нижнем регистре ровно в той форме, как оно в тексте.

Ответь ТОЛЬКО JSON-объектом, без пояснений:
{"слово": {"l": "начальная форма", "r": "перевод", "n": "пояснение"}}

Фрагмент:
"""


# ---------- поиск и чтение статей ----------

ID_RE = re.compile(r"-(\d{5,8})/?$")
KZ_LETTERS = set("әғқңөұүһіӘҒҚҢӨҰҮҺІ")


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
    cut = text[:MAX_CHARS].rsplit("\n\n", 1)[0]
    return cut if len(cut) > MIN_CHARS else text[:MAX_CHARS]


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


# ---------- Gemini ----------

class QuotaError(Exception):
    pass


def ask_gemini(prompt):
    last_error = None
    for model in GEMINI_MODELS:
        r = requests.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
            headers={"x-goog-api-key": GEMINI_API_KEY},
            json={
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {"responseMimeType": "application/json",
                                     "temperature": 0.2, "maxOutputTokens": 20000},
            },
            timeout=120,
        )
        if r.status_code in (429, 404, 503):  # лимит, модель недоступна, перегрузка
            last_error = f"{model}: {r.status_code} {r.text[:200]}"
            print(f"Gemini {last_error} — пробую следующую модель")
            continue
        if not r.ok:
            raise RuntimeError(f"Gemini {model}: {r.status_code} {r.text[:300]}")
        parts = r.json()["candidates"][0]["content"]["parts"]
        return "".join(p.get("text", "") for p in parts if not p.get("thought"))
    raise QuotaError(f"Все модели Gemini недоступны. Последняя ошибка: {last_error}")


def glossary_for(chunk):
    for attempt in (1, 2):
        try:
            raw = ask_gemini(PROMPT + chunk).strip()
            raw = re.sub(r"^```(?:json)?|```$", "", raw, flags=re.M).strip()
            data = json.loads(raw[raw.find("{"):raw.rfind("}") + 1])
            out = {}
            for word, d in data.items():
                if isinstance(d, dict) and d.get("r"):
                    out[word.lower()] = {k: str(v).strip() for k, v in d.items()
                                         if k in ("l", "r", "n") and v}
            return out
        except QuotaError:
            raise
        except Exception as e:
            print(f"Словарь не получился (попытка {attempt}): {e}")
            time.sleep(13)
    return {}


# ---------- основная часть ----------

def main():
    seen = json.loads(SEEN.read_text(encoding="utf-8")) if SEEN.exists() else []
    old = json.loads(OUT.read_text(encoding="utf-8")) if OUT.exists() else {"articles": []}

    links = list_links()
    print(f"Ссылок на статьи найдено: {len(links)}")
    if not links:
        sys.exit("ОШИБКА: не нашёл ни одной ссылки на статью. Скорее всего, сайт изменил "
                 "устройство страниц — пришлите этот лог Claude.")

    new, checked = [], 0
    for url in links:
        if len(new) >= PER_DAY or checked >= MAX_CHECK:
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
        if len(text) < MIN_CHARS:
            print(f"Слишком короткая ({len(text)} зн.): {url}")
            continue
        if not looks_kazakh(text):
            print(f"Не на казахском: {url}")
            continue

        text = trim(text)
        print(f"Беру: {title[:60]} ({len(text)} зн.)")
        gloss = {}
        try:
            for part in chunks(text):
                gloss.update(glossary_for(part))
                time.sleep(13)  # бесплатный тариф Gemini ограничивает число запросов в минуту
        except QuotaError as e:
            print(f"Gemini сейчас недоступен или кончился лимит: {str(e)[:200]}")
            print("Останавливаюсь, чтобы не тратить лимит. Запустите позже.")
            break
        if not gloss:
            print("Переводов нет — пропускаю, попробую в другой раз")
            continue
        new.append({"id": aid, "url": url, "title": title,
                    "date": date.today().isoformat(), "text": text, "g": gloss})
        seen.append(aid)

    if not new:
        print("Новых подходящих статей нет.")
        return

    articles = (new + old.get("articles", []))[:KEEP]
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(json.dumps({"updated": date.today().isoformat(), "articles": articles},
                              ensure_ascii=False), encoding="utf-8")
    SEEN.write_text(json.dumps(seen[-500:], ensure_ascii=False), encoding="utf-8")
    print(f"Готово: добавлено статей — {len(new)}")


if __name__ == "__main__":
    main()
