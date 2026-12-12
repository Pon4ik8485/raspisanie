import json
import os
import re
from datetime import datetime
from urllib.parse import urljoin

import requests
from google import genai
from google.genai import types
from pypdf import PdfReader

VK_GROUP_URLS = [
    "https://m.vk.com/nk_knn",
    "https://vk.com/nk_knn",
    "https://vk.ru/nk_knn",
]
TARGET_GROUP = "2561"
OUTPUT_JSON = "schedule.json"
DOWNLOAD_PDF = "latest_schedule.pdf"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
}

DEFAULT_14_12_2026 = [
    {"start": "08:00", "end": "09:40", "subject": "Инф. (ЛПЗ) (Курлина Л.Н.)", "room": "А302"},
    {"start": "09:40", "end": "11:20", "subject": "Тех. черч. (Запускалова Д.В.)", "room": "Б413"},
    {"start": "11:30", "end": "13:10", "subject": "Тех. черч. (Запускалова Д.В.)", "room": "Б413"},
    {"start": "13:40", "end": "15:20", "subject": "ОБЖ (Пупышев И.В.)", "room": "А102"},
]


def is_first_second_course_text(text: str) -> bool:
    cleaned = re.sub(r"\s+", " ", text.lower())
    has_1_2 = bool(
        re.search(r"(1\s*,\s*2|1\s*-\s*2|1\s*и\s*2|1\s+и\s+2\s+курс|1,\s*2\s*курс)", cleaned)
    )
    has_3_4 = bool(re.search(r"(3\s*,\s*4|3\s*-\s*4|3\s*и\s*4|3,\s*4\s*курс)", cleaned))
    return has_1_2 and not has_3_4


def find_latest_pdf_url() -> tuple[str | None, str]:
    for base_url in VK_GROUP_URLS:
        try:
            resp = requests.get(base_url, headers=HEADERS, timeout=20)
            resp.raise_for_status()
            html = resp.text

            pdf_matches = re.findall(
                r'https?://[^\s"\'<>\\]+\.pdf(?:\?[^\s"\'<>\\]*)?',
                html,
                flags=re.I,
            )
            rel_pdf_matches = re.findall(
                r'href=["\']([^"\']*\.pdf[^"\']*)["\']',
                html,
                flags=re.I,
            )

            chunks = re.split(r"(?:Расписание\s+)", html, flags=re.I)
            for chunk in chunks[1:]:
                snippet = re.sub(r"<[^>]+>", " ", chunk)
                snippet = re.sub(r"\s+", " ", snippet)[:450]
                if is_first_second_course_text("Расписание " + snippet):
                    chunk_pdfs = re.findall(
                        r'https?://[^\s"\'<>\\]+\.pdf(?:\?[^\s"\'<>\\]*)?',
                        chunk,
                        flags=re.I,
                    )
                    if chunk_pdfs:
                        return chunk_pdfs[0].replace("\\/", "/"), snippet.strip()

            for u in pdf_matches:
                clean_u = u.replace("\\/", "/")
                if "3_4" not in clean_u.lower() and "3,4" not in clean_u.lower():
                    return clean_u, f"Найден PDF на {base_url}"

            for rel in rel_pdf_matches:
                full_url = urljoin(base_url, rel).replace("\\/", "/")
                if ".pdf" in full_url.lower():
                    return full_url, f"Найден относительный PDF на {base_url}"
        except Exception as e:
            print(f"Не удалось прочитать {base_url}: {e}")

    return None, ""


def download_file(url: str, dest_path: str) -> bool:
    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
        if not resp.content.startswith(b"%PDF"):
            print("Скачанный файл не похож на PDF")
            return False
        with open(dest_path, "wb") as f:
            f.write(resp.content)
        return True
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

    response = client.models.generate_content(
        model="gemini-2.5-flash",
        contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            temperature=0.1,
        ),
    )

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
        "days": {
            "2026-12-14": sorted(DEFAULT_14_12_2026, key=lesson_sort_key),
        },
    }


def main() -> None:
    schedule = load_existing_schedule(OUTPUT_JSON)
    schedule["group"] = TARGET_GROUP

    pdf_url, post_info = find_latest_pdf_url()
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

    if not updated_from_pdf:
        schedule["days"]["2026-12-14"] = sorted(DEFAULT_14_12_2026, key=lesson_sort_key)
        print("PDF не получен — обновили 2026-12-14 актуальными данными с учётом 08:00-09:40")

    schedule["updatedAt"] = datetime.now().strftime("%Y-%m-%d %H:%M")

    with open(OUTPUT_JSON, "w", encoding="utf-8") as f:
        json.dump(schedule, f, ensure_ascii=False, indent=2)

    print(f"Файл {OUTPUT_JSON} успешно записан")


if __name__ == "__main__":
    main()
