import json
import os
import re
import sys
import time
from datetime import datetime
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

import requests
from google import genai
from google.genai import types

sys.stdout.reconfigure(line_buffering=True)

MSK_TZ = ZoneInfo("Europe/Moscow")
VK_DOMAIN = "nk_knn"
VK_GROUP_URLS = [
    f"https://m.vk.com/{VK_DOMAIN}",
    f"https://vk.com/{VK_DOMAIN}",
]
TARGET_GROUP = "2561"
OUTPUT_JSON = "schedule.json"
DOWNLOAD_PDF = "latest_schedule.pdf"
GEMINI_MODELS = [
    "gemini-3.5-flash",
    "gemini-3.5-flash-lite",
]

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
}


def now_msk() -> datetime:
    return datetime.now(MSK_TZ)


def is_first_second_course_text(text: str) -> bool:
    cleaned = re.sub(r"\s+", " ", text.lower())
    has_1_2 = bool(
        re.search(r"(1\s*,\s*2|1\s*-\s*2|1\s*и\s*2|1\s+и\s+2\s+курс|1,\s*2\s*курс|1_2)", cleaned)
    )
    has_3_4 = bool(re.search(r"(3\s*,\s*4|3\s*-\s*4|3\s*и\s*4|3,\s*4\s*курс|3_4)", cleaned))
    return has_1_2 and not has_3_4


def extract_date_from_text(text: str) -> str | None:
    match = re.search(r"(\d{2})\.(\d{2})\.(\d{2,4})", text)
    if not match:
        return None
    day, month, year = match.groups()
    if len(year) == 2:
        year = "20" + year
    return f"{year}-{month}-{day}"


def find_recent_pdfs_via_vk_api() -> list[tuple[str, str]]:
    token = os.environ.get("VK_TOKEN", "").strip()
    if not token:
        print("VK_TOKEN не задан — пропускаем VK API")
        return []

    today_str = now_msk().strftime("%Y-%m-%d")
    results: list[tuple[str, str]] = []
    seen_dates: set[str] = set()

    try:
        resp = requests.get(
            "https://api.vk.com/method/wall.get",
            params={
                "domain": VK_DOMAIN,
                "count": 20,
                "access_token": token,
                "v": "5.199",
            },
            timeout=20,
        )
        resp.raise_for_status()
        payload = resp.json()

        if "error" in payload:
            print("Ошибка VK API:", payload["error"])
            return []

        items = payload.get("response", {}).get("items", [])

        for post in items:
            post_text = post.get("text", "") or ""
            attachments = post.get("attachments", []) or []

            for att in attachments:
                if att.get("type") != "doc":
                    continue
                doc = att.get("doc", {})
                ext = str(doc.get("ext", "")).lower()
                title = str(doc.get("title", ""))
                url = doc.get("url", "")

                if ext != "pdf" or not url:
                    continue

                combined = f"{post_text} {title}"
                if not is_first_second_course_text(combined):
                    continue

                doc_date = extract_date_from_text(combined)
                if doc_date:
                    if doc_date < today_str and len(results) > 0:
                        continue
                    if doc_date in seen_dates:
                        continue
                    seen_dates.add(doc_date)

                results.append((url, f"VK API: {title} | {post_text[:120]}"))
                if len(results) >= 2:
                    return results

    except Exception as e:
        print(f"Не удалось получить стену через VK API: {e}")

    return results


def find_latest_pdf_via_html() -> list[tuple[str, str]]:
    for base_url in VK_GROUP_URLS:
        try:
            resp = requests.get(base_url, headers=HEADERS, timeout=20)
            resp.raise_for_status()
            html = resp.text

            doc_links = re.findall(
                r'(?:https?://(?:m\.)?vk\.(?:com|ru))?/doc-\d+_\d+(?:\?[^"\'\s<>\\]+)?',
                html,
                flags=re.I,
            )

            chunks = re.split(r"(?:Расписание\s+)", html, flags=re.I)
            for chunk in chunks[1:]:
                snippet = re.sub(r"<[^>]+>", " ", chunk)
                snippet = re.sub(r"\s+", " ", snippet)[:450]
                if is_first_second_course_text("Расписание " + snippet):
                    chunk_docs = re.findall(
                        r'(?:https?://(?:m\.)?vk\.(?:com|ru))?/doc-\d+_\d+(?:\?[^"\'\s<>\\]+)?',
                        chunk,
                        flags=re.I,
                    )
                    if chunk_docs:
                        full_url = urljoin(base_url, chunk_docs[0].replace("\\/", "/"))
                        return [(full_url, snippet.strip())]

            if doc_links:
                full_url = urljoin(base_url, doc_links[0].replace("\\/", "/"))
                return [(full_url, f"Найден документ на {base_url}")]

        except Exception as e:
            print(f"Не удалось прочитать {base_url}: {e}")

    return []


def download_file(url: str, dest_path: str) -> bool:
    try:
        session = requests.Session()
        resp = session.get(url, headers=HEADERS, timeout=25, allow_redirects=True)
        resp.raise_for_status()

        if resp.content.startswith(b"%PDF"):
            with open(dest_path, "wb") as f:
                f.write(resp.content)
            return True

        html = resp.text
        direct_match = re.search(
            r'https?://[^\s"\'<>\\]+(?:userapi\.com|vkuser\.net)[^\s"\'<>\\]+',
            html,
            flags=re.I,
        )
        if direct_match:
            direct_url = direct_match.group(0).replace("\\/", "/").replace("&amp;", "&")
            resp2 = session.get(direct_url, headers=HEADERS, timeout=25, allow_redirects=True)
            resp2.raise_for_status()
            if resp2.content.startswith(b"%PDF"):
                with open(dest_path, "wb") as f:
                    f.write(resp2.content)
                return True

        print("Скачанный файл не является PDF")
        return False
    except Exception as e:
        print(f"Ошибка скачивания PDF: {e}")
        return False


def normalize_time_str(val: str) -> str:
    s = str(val or "").strip().replace(".", ":")
    parts = s.split(":")
    if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
        return f"{int(parts[0]):02d}:{int(parts[1]):02d}"
    return s


def lesson_sort_key(lesson: dict) -> int:
    start = normalize_time_str(lesson.get("start", "00:00"))
    parts = start.split(":")
    if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
        return int(parts[0]) * 60 + int(parts[1])
    return 0


def parse_group_schedule_with_gemini(
    pdf_path: str, group: str, hint_date: str | None = None
) -> dict | None:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        print("GEMINI_API_KEY не задан — пропускаем ИИ-разбор")
        return None

    with open(pdf_path, "rb") as f:
        pdf_bytes = f.read()

    client = genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(timeout=45_000),
    )

    date_hint_line = (
        f'Подсказка: в названии файла указана дата "{hint_date}". Используй её, если в самом PDF дата не указана явно.\n'
        if hint_date
        else ""
    )

    prompt = f"""
Посмотри на прикреплённый PDF-файл расписания колледжа и извлеки расписание занятий СТРОГО ТОЛЬКО для группы "{group}".
{date_hint_line}
КРИТИЧЕСКИ ВАЖНЫЕ ПРАВИЛА РАЗБОРА ТАБЛИЦЫ:
1. Таблица состоит из горизонтальных блоков по 4 группы в ряд. У КАЖДОЙ группы ровно 3 вертикальные колонки под её номером: [Время] | [Предмет и преподаватель] | [Кабинет].
2. Найди заголовок ровно "{group}" (обычно он в крайнем правом блоке, под ним буква "Б"). Читай ТОЛЬКО 3 колонки строго под "{group}". НИКОГДА не бери пары из соседней группы слева (например, 2554)!
3. ПУСТЫЕ ЯЧЕЙКИ: если в строке под "{group}" колонка предмета ПУСТАЯ — пропусти эту строку. НИКОГДА не сдвигай нижние пары вверх на пустое время! Бери время строго из колонки [Время] той же самой строки, где написан предмет.
4. ОСОБОЕ ПРАВИЛО ДЛЯ "8.00" / "08:00" НАД КАБИНЕТОМ: если рядом с парой или над/внутри ячейки кабинета (например, над "А302") написано "8.00" или "08:00", это перенос на 0-ю пару в 08:00! Поставь "start": "08:00", а "end": "09:40" (в будни, когда пары по 1 ч 40 мин) или "09:20" (в субботу, когда пары по 1 ч 20 мин). НИКОГДА не оставляй старое время строки (например, 15:30-17:10), если пара перенесена на 8:00!
5. Дата в формате "YYYY-MM-DD" (например, "2026-12-19").
6. Формат времени: "HH:MM" (например, "08:00", "09:20", "10:40", "13:40", "15:20"). Точки заменяй на двоеточия, добавляй ведущий ноль.
7. В "subject" пиши название предмета и преподавателя в скобках, например: "МДК 03.01 Ремонт технол. оборуд. (Бегалиев Э.Б.)".
8. В "room" пиши только кабинет (например, "Б316", "А102", "ПК210") — без "8.00" и без слова "каб.". Если кабинета нет — "".
9. Верни строго валидный JSON без markdown по структуре:
{{
  "date": "YYYY-MM-DD",
  "lessons": [
    {{
      "start": "13:40",
      "end": "15:20",
      "subject": "Название предмета (Преподаватель)",
      "room": "А102"
    }}
  ]
}}
"""

    pdf_part = types.Part.from_bytes(data=pdf_bytes, mime_type="application/pdf")

    response = None
    for model_name in GEMINI_MODELS:
        for attempt in range(1, 3):
            try:
                print(f"Пробуем модель {model_name} (попытка {attempt}/2)...")
                response = client.models.generate_content(
                    model=model_name,
                    contents=[pdf_part, prompt],
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        temperature=0.0,
                    ),
                )
                break
            except Exception as e:
                print(f"Ошибка {model_name} (попытка {attempt}/2): {e}")
                if attempt < 2:
                    time.sleep(3)
        if response is not None:
            break

    if response is None:
        print("Не удалось получить ответ ни от одной модели Gemini")
        return None

    raw_text = (response.text or "").strip()
    print("Ответ Gemini:", raw_text[:600])
    if not raw_text:
        return None

    parsed = json.loads(raw_text)
    if not isinstance(parsed, dict):
        return None

    date_key = str(parsed.get("date") or hint_date or "").strip()
    if not date_key:
        return None

    lessons = []
    for item in parsed.get("lessons", []):
        if not isinstance(item, dict):
            continue
        start = normalize_time_str(item.get("start", ""))
        end = normalize_time_str(item.get("end", ""))
        subject = str(item.get("subject", "")).strip()
        room = str(item.get("room", "")).strip()
        if start and end and subject:
            lessons.append({
                "start": start,
                "end": end,
                "subject": subject,
                "room": room,
            })

    lessons.sort(key=lesson_sort_key)

    return {
        "date": date_key,
        "lessons": lessons,
    }


def load_existing_schedule(path: str) -> dict:
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict) and isinstance(data.get("days"), dict):
                    return data
        except Exception as e:
            print(f"Не удалось прочитать существующий {path}: {e}")

    return {
        "updatedAt": now_msk().strftime("%Y-%m-%d %H:%M"),
        "group": TARGET_GROUP,
        "days": {},
    }


def main() -> None:
    schedule = load_existing_schedule(OUTPUT_JSON)
    schedule["group"] = TARGET_GROUP

    pdf_entries = find_recent_pdfs_via_vk_api()
    if not pdf_entries:
        pdf_entries = find_latest_pdf_via_html()

    print(f"Найдено PDF для обработки: {len(pdf_entries)}")

    updated_any = False
    for pdf_url, post_info in pdf_entries:
        print("---")
        print("Post info:", post_info)
        print("PDF URL:", pdf_url)

        hint_date = extract_date_from_text(post_info)
        if download_file(pdf_url, DOWNLOAD_PDF):
            print("PDF скачан, размер:", os.path.getsize(DOWNLOAD_PDF), "байт")
            parsed = parse_group_schedule_with_gemini(
                DOWNLOAD_PDF, TARGET_GROUP, hint_date=hint_date
            )
            if parsed and parsed["lessons"]:
                schedule["days"][parsed["date"]] = parsed["lessons"]
                updated_any = True
                print(f"Обновлено расписание на {parsed['date']} ({len(parsed['lessons'])} пар)")
            else:
                print("Gemini не вернул пары для группы", TARGET_GROUP)
        else:
            print("Не удалось скачать PDF:", pdf_url)

    if updated_any:
        schedule["days"] = dict(sorted(schedule["days"].items()))
        schedule["updatedAt"] = now_msk().strftime("%Y-%m-%d %H:%M")

    with open(OUTPUT_JSON, "w", encoding="utf-8") as f:
        json.dump(schedule, f, ensure_ascii=False, indent=2)

    print(f"Файл {OUTPUT_JSON} успешно записан")


if __name__ == "__main__":
    main()
