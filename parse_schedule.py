import json
import os
import re
import time
from datetime import datetime
from urllib.parse import urljoin

import requests
from google import genai
from google.genai import types
from pypdf import PdfReader

VK_DOMAIN = "nk_knn"
VK_GROUP_URLS = [
    f"https://m.vk.com/{VK_DOMAIN}",
    f"https://vk.com/{VK_DOMAIN}",
]
TARGET_GROUP = "2561"
OUTPUT_JSON = "schedule.json"
DOWNLOAD_PDF = "latest_schedule.pdf"
GEMINI_MODELS = [
    "gemini-3.5-flash-lite",
    "gemini-3.5-flash",
]

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
}


def is_first_second_course_text(text: str) -> bool:
    cleaned = re.sub(r"\s+", " ", text.lower())
    has_1_2 = bool(
        re.search(r"(1\s*,\s*2|1\s*-\s*2|1\s*и\s*2|1\s+и\s+2\s+курс|1,\s*2\s*курс|1_2)", cleaned)
    )
    has_3_4 = bool(re.search(r"(3\s*,\s*4|3\s*-\s*4|3\s*и\s*4|3,\s*4\s*курс|3_4)", cleaned))
    return has_1_2 and not has_3_4


def find_latest_pdf_via_vk_api() -> tuple[str | None, str]:
    token = os.environ.get("VK_TOKEN", "").strip()
    if not token:
        print("VK_TOKEN не задан — пропускаем VK API")
        return None, ""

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
            return None, ""

        items = payload.get("response", {}).get("items", [])
        fallback_pdf = None
        fallback_info = ""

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
                if is_first_second_course_text(combined):
                    return url, f"VK API: {title} | {post_text[:120]}"

                if not fallback_pdf and not re.search(r"(3\s*,\s*4|3\s*-\s*4|3_4)", combined.lower()):
                    fallback_pdf = url
                    fallback_info = f"VK API (fallback): {title}"

        if fallback_pdf:
            return fallback_pdf, fallback_info

    except Exception as e:
        print(f"Не удалось получить стену через VK API: {e}")

    return None, ""


def find_latest_pdf_via_html() -> tuple[str | None, str]:
    for base_url in VK_GROUP_URLS:
        try:
            resp = requests.get(base_url, headers=HEADERS, timeout=20)
            resp.raise_for_status()
            html = resp.text

            # Ищем ссылки на документы ВК (/doc-XXXX_YYYY...)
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
                        return full_url, snippet.strip()

            if doc_links:
                full_url = urljoin(base_url, doc_links[0].replace("\\/", "/"))
                return full_url, f"Найден документ на {base_url}"

        except Exception as e:
            print(f"Не удалось прочитать {base_url}: {e}")

    return None, ""


def download_file(url: str, dest_path: str) -> bool:
    try:
        session = requests.Session()
        resp = session.get(url, headers=HEADERS, timeout=30, allow_redirects=True)
        resp.raise_for_status()

        if resp.content.startswith(b"%PDF"):
            with open(dest_path, "wb") as f:
                f.write(resp.content)
            return True

        # Если ВК вернул HTML-страницу предпросмотра документа — вытаскиваем прямую ссылку
        html = resp.text
        direct_match = re.search(
            r'https?://[^\s"\'<>\\]+(?:userapi\.com|vkuser\.net)[^\s"\'<>\\]+',
            html,
            flags=re.I,
        )
        if direct_match:
            direct_url = direct_match.group(0).replace("\\/", "/").replace("&amp;", "&")
            resp2 = session.get(direct_url, headers=HEADERS, timeout=30, allow_redirects=True)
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


def extract_pdf_text(pdf_path: str) -> str:
    reader = PdfReader(pdf_path)
    pages_text = []
    for idx, page in enumerate(reader.pages, start=1):
        txt = page.extract_text() or ""
        pages_text.append(f"--- СТРАНИЦА {idx} ---\n{txt}")
    return "\n\n".join(pages_text)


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


def parse_group_schedule_with_gemini(pdf_text: str, group: str) -> dict | None:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        print("GEMINI_API_KEY не задан — пропускаем ИИ-разбор")
        return None

    client = genai.Client(api_key=api_key)

    prompt = f"""
Извлеки расписание занятий ТОЛЬКО для группы "{group}" из текста PDF-файла расписания колледжа.
Очень важные правила разбора таблицы:
1. В PDF таблицы идут по группам, номера групп могут стоять над столбцами или блоками, а ячейки могут быть сдвинуты. Внимательно соотноси пары, время, преподавателя и кабинет с группой "{group}".
2. ОСОБОЕ ПРАВИЛО ДЛЯ "8.00" / "08:00" НАД КАБИНЕТОМ: если рядом с парой или над/внутри ячейки кабинета (например, над "А302") написано "8.00" или "08:00", это означает перенос пары на 0-ю пару в 08:00! В таком случае "start" должно быть "08:00", а "end" — "09:40" (если явно не указано другое время окончания). Не используй время строки вроде "15:30-17:10", если пара перенесена на 8:00!
3. Дата в шапке обычно указана в формате ДД.ММ.ГГГГ или ДД.ММ.ГГ (например, 14.12.2026). Переведи её в ключ даты "YYYY-MM-DD" (например, "2026-12-14").
4. Формат времени для каждого занятия: "HH:MM" (например, "08:00", "09:40", "11:20"). Если в исходнике написано "9.40-11.20", приведи к "09:40" и "11:20".
5. В поле "subject" укажи название предмета и при наличии в скобках преподавателя, например: "Инф. (ЛПЗ) (Курлина Л.Н.)".
6. В поле "room" укажи только номер/обозначение кабинета (например, "А302" или "Б413") — без "8.00" и без слова "каб.". Если кабинета нет — пустая строка "".
7. Верни строго валидный JSON без markdown-оформления по структуре:
{{
  "date": "YYYY-MM-DD",
  "lessons": [
    {{
      "start": "08:00",
      "end": "09:40",
      "subject": "Название предмета (Преподаватель)",
      "room": "А302"
    }}
  ]
}}

Текст PDF:
{pdf_text[:28000]}
"""

    response = None
    for model_name in GEMINI_MODELS:
        for attempt in range(1, 4):
            try:
                print(f"Пробуем модель {model_name} (попытка {attempt}/3)...")
                response = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        temperature=0.1,
                    ),
                )
                break
            except Exception as e:
                print(f"Ошибка {model_name} (попытка {attempt}/3): {e}")
                if attempt < 3:
                    time.sleep(5 * attempt)
        if response is not None:
            break

    if response is None:
        print("Не удалось получить ответ ни от одной модели Gemini")
        return None

    raw_text = (response.text or "").strip()
    if not raw_text:
        return None

    parsed = json.loads(raw_text)
    if not isinstance(parsed, dict) or not parsed.get("date"):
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
        "date": str(parsed["date"]).strip(),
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
        "updatedAt": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "group": TARGET_GROUP,
        "days": {},
    }


def main() -> None:
    schedule = load_existing_schedule(OUTPUT_JSON)
    schedule["group"] = TARGET_GROUP

    pdf_url, post_info = find_latest_pdf_via_vk_api()
    if not pdf_url:
        pdf_url, post_info = find_latest_pdf_via_html()

    print("Post info:", post_info)
    print("PDF URL:", pdf_url)

    updated_from_pdf = False
    if pdf_url and download_file(pdf_url, DOWNLOAD_PDF):
        pdf_text = extract_pdf_text(DOWNLOAD_PDF)
        print("Extracted PDF chars:", len(pdf_text))
        parsed = parse_group_schedule_with_gemini(pdf_text, TARGET_GROUP)
        if parsed and parsed["lessons"]:
            schedule["days"][parsed["date"]] = parsed["lessons"]
            updated_from_pdf = True
            print(f"Обновлено расписание на {parsed['date']} ({len(parsed['lessons'])} пар)")
        else:
            print("Gemini не вернул пары для группы", TARGET_GROUP)
    else:
        print("PDF не получен — оставляем текущие данные без изменений")

    if updated_from_pdf:
        schedule["updatedAt"] = datetime.now().strftime("%Y-%m-%d %H:%M")

    with open(OUTPUT_JSON, "w", encoding="utf-8") as f:
        json.dump(schedule, f, ensure_ascii=False, indent=2)

    print(f"Файл {OUTPUT_JSON} успешно записан")


if __name__ == "__main__":
    main()
