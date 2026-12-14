import re
from pathlib import Path
import pandas as pd

BASE_DIR = Path(__file__).resolve().parent.parent
CSV_PATH = BASE_DIR / "data" / "khater" / "books.csv"

df = pd.read_csv(CSV_PATH)


def is_mostly_english(text: str) -> bool:
    letters = re.findall(r"[A-Za-z\u0600-\u06FF]", text)
    if not letters:
        return True
    en = sum(1 for ch in letters if "A" <= ch <= "Z" or "a" <= ch <= "z")
    return (en / len(letters)) > 0.6


def clean_description(text: str) -> str:
    s = str(text or "").strip()
    if not s or s.lower() == "nan":
        return ""

    s = re.sub(r"\|[^\n]*\|", " ", s)
    s = re.sub(r"[#*`_~]+", " ", s)
    s = s.replace('""', '"')
    s = re.sub(r"Descriptor\(s\):.*$", "", s, flags=re.IGNORECASE)
    s = re.sub(r"--\s*From\s+www\.[^\s]+", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\s+", " ", s).strip()

    max_len = 340
    if len(s) > max_len:
        cut = s[:max_len]
        last_stop = max(
            cut.rfind("."), cut.rfind("،"), cut.rfind("؛"), cut.rfind("!"), cut.rfind("؟")
        )
        if last_stop > 140:
            s = cut[: last_stop + 1].strip()
        else:
            s = cut.rsplit(" ", 1)[0].strip() + "..."

    return s


def fallback_by_language(row) -> str:
    lang = str(row.get("language", "") or "").strip().lower()
    author = str(row.get("author", "") or "").strip()
    cat = str(row.get("الصنف (28)", "") or row.get("genre", "") or "").strip()
    fmt = str(row.get("format", "") or "").strip().lower()

    has_author = bool(author and author.lower() != "nan")
    has_cat = bool(cat and cat.lower() != "nan")

    if lang == "en":
        fmt_en = {
            "audiobook": "audiobook",
            "paper": "print edition",
            "ebook": "e-book",
        }.get(fmt, "book")

        parts = [f"An {fmt_en}" if fmt_en.startswith(("a", "e", "i", "o", "u")) else f"A {fmt_en}"]
        if has_cat:
            parts.append(f"in {cat}")
        if has_author:
            parts.append(f"by {author}")
        return " ".join(parts) + "."

    fmt_ar = {
        "audiobook": "صوتي",
        "paper": "ورقي",
        "ebook": "إلكتروني",
    }.get(fmt, "")

    parts = []
    if has_cat:
        parts.append(f"إصدار في تصنيف «{cat}»")
    else:
        parts.append("إصدار متنوع")

    if has_author:
        parts.append(f"بقلم {author}")
    if fmt_ar:
        parts.append(f"({fmt_ar})")

    return " ".join(parts) + "."


def process_row(row):
    lang = str(row.get("language", "") or "").strip().lower()
    raw_desc = str(row.get("description", "") or "").strip()
    cleaned = clean_description(raw_desc)

    if cleaned and not (lang == "ar" and is_mostly_english(cleaned)):
        return cleaned

    return fallback_by_language(row)


if __name__ == "__main__":
    df["description"] = df.apply(process_row, axis=1)
    df.to_csv(CSV_PATH, index=False, encoding="utf-8-sig")
    print("تم تحديث الأوصاف بنجاح في:", CSV_PATH)