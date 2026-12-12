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
]
TARGET_GROUP = "2561"
OUTPUT_JSON = "schedule.json"
DOWNLOAD_PDF = "latest_schedule.pdf"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1"
    ),
    "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
}

FALLBACK_14_12_2026 = [
    {"start": "09:40", "end": "11:20", "subject": "Тех. черч. (Запускалова Д.В.)", "room": "Б402"},
    {"start": "11:30", "end": "13:10", "subject": "Тех. черч. (Запускалова Д.В.)", "room": "Б309"},
    {"start": "13:40", "end": "15:20", "subject": "ОБЖ (Пупышев И.В.)", "room": "Б413"},
    {"start": "15:30", "end": "17:10", "subject": "Инф. (ЛПЗ) (Курлина Л.Н.)", "room": "А302"},
]


def is_first_second_course_post(text: str) -> bool:
    cleaned = re.sub(r"\s+", " ", text.lower())
    if "3,4" in cleaned or "3-4" in cleaned or "3 и 4" in cleaned:
        if not re.search(r"(1\s*,\s*2|1\s*-\s*2|1\s*и\s*2|1[,\s]+2\s*курс)", cleaned):
            return False
    return bool(
        re.search(r"(1\s*,\s*2|1\s*-\s*2|1\s*и\s*2|1\s+и\s+2\s+курс|1,\s*2\s*курс)", cleaned)
    )


def find_latest_pdf_url() -> tuple[str | None, str]:
    for base_url in VK_GROUP_URLS:
        try:
            resp = requests.get(base_url, headers=HEADERS, timeout=20)
            resp.raise_for_status()
            html = resp.text

            # Ищем ссылки на pdf или вложения документов
            pdf_matches = re.findall(r'https?://[^\s"\'<>]+\.pdf(?:\?[^\s"\'<>]*)?', html, flags=re.I)
            rel_pdf_matches = re.findall(r'href=["\']([^"\']*\.pdf[^"\']*)["\']', html, flags=re.I)

            # Пробуем выделить фрагменты постов с упоминанием 1,2 курса
            plain_chunks = re.split(r"(?:Расписание\s+)", html, flags=re.I)
            for chunk in plain_chunks[1:]:
                snippet = re.sub(r"<[^>]+>", " ", chunk)
                snippet = re.sub(r"\s+", " ", snippet)[:400]
                if is_first_second_course_post("Расписание " + snippet):
                    chunk_pdfs = re.findall(
                        r'https?://[^\s"\'<>]+\.pdf(?:\?[^\s"\'<>]*)?', chunk, flags=re.I
                    )
                    if chunk_pdfs:
                        return chunk_pdfs[0], snippet.strip()

            if pdf_matches:
                return pdf_matches[0], "Найден PDF на странице сообщества"
            for rel in rel_pdf_matches:
                full_url = urljoin(base_url, rel)
                if ".pdf" in full_url.lower():
                    return full_url, "Найден относительный PDF"
        except Exception as e:
            print(f"Не удалось прочитать {base_url}: {e}")

    return None, ""


def download_file(url: str, dest_path: str) -> bool:
    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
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


def parse_group_schedule_with_gemini(pdf_text: str, group: str) -> dict | None:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        print("GEMINI_API_KEY не задан — пропускаем ИИ-разбор")
        return None

    client = genai.Client(api_key=api_key)

    prompt = f"""
Извлеки расписание занятий ТОЛЬКО для группы "{group}" из текста PDF-файла расписания колледжа.
Важно:
- В PDF таблицы идут по группам, номера групп могут стоять над столбцами или блоками, а ячейки могут быть сдвинуты. Внимательно соотноси пары, время, преподавателя и кабинет с группой "{group}".
- Дата в шапке обычно указана в формате ДД.ММ.ГГГГ или ДД.ММ.ГГ (например, 14.12.2026). Переведи её в ключ даты "YYYY-MM-DD" (например, "2026-12-14").
- Формат времени для каждого занятия: "HH:MM" (например, "09:40", "11:20"). Если в исходнике написано "9.40-11.20", приведи к "09:40" и "11:20".
- В поле "subject" укажи название предмета и при наличии в скобках преподавателя, например: "Тех. черч. (Запускалова Д.В.)".
- В поле "room" укажи только номер/обозначение кабинета без слова "каб.", например: "Б402" или "А302". Если кабинета нет — пустая строка "".
- Верни строго валидный JSON без markdown-оформления по структуре:
{{
  "date": "YYYY-MM-DD",
  "lessons": [
    {{
      "start": "09:40",
      "end": "11:20",
      "subject": "Название предмета (Преподаватель)",
      "room": "Б402"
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
        start = str(item.get("start", "")).strip()
        end = str(item.get("end", "")).strip()
        subject = str(item.get("subject", "")).strip()
        room = str(item.get("room", "")).strip()
        if start and end and subject:
            lessons.append({
                "start": start,
                "end": end,
                "subject": subject,
                "room": room,
            })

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
            "2026-12-14": FALLBACK_14_12_2026,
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
        schedule["days"].setdefault("2026-12-14", FALLBACK_14_12_2026)
        print("Используем сохранённые/резервные данные без перезаписи существующих дней")

    schedule["updatedAt"] = datetime.now().strftime("%Y-%m-%d %H:%M")

    with open(OUTPUT_JSON, "w", encoding="utf-8") as f:
        json.dump(schedule, f, ensure_ascii=False, indent=2)

    print(f"Файл {OUTPUT_JSON} успешно записан")


if __name__ == "__main__":
    main()
