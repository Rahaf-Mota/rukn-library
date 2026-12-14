"""Book classes for the «ابحث بما يجول بخاطرك» page (ported unchanged from the semantic-search project's classes.py).

A class is defined by genres + tags + optional title/description keywords; a book may belong to several classes.
"""
from __future__ import annotations

import numpy as np

CLASSES = {
    "تنمية ذاتية": {
        "genres": ["Self-Development", "Self-Help", "تنمية ذاتية وتطوير مهارات"],
        "tags": ["تنمية ذاتية"], "kw": None,
        "phrase": "تنمية ذاتية (self-help, self development)"},
    "أعمال ومال": {
        "genres": ["Business & Personal Finance", "Business & Economics"],
        "tags": [], "kw": None,
        "phrase": "أعمال ومال واقتصاد (business, personal finance)"},
    "بوليسي وغموض": {
        "genres": ["أدب بوليسي وغموض", "Mysteries & Thrillers", "Crime & Thrillers"],
        "tags": ["تحقيق", "جريمة"], "kw": None,
        "phrase": "بوليسي وغموض وجريمة (detective, mystery, crime)"},
    "رعب وتشويق": {
        "genres": ["رعب وتشويق"],
        "tags": ["رعب"], "kw": None,
        "phrase": "رعب (horror)"},
    "تاريخ": {
        "genres": ["History", "تاريخ وسير"],
        "tags": ["تاريخي"], "kw": None,
        "phrase": "تاريخ (history)"},
    "خيال علمي وفانتازيا": {
        "genres": ["Sci-Fi & Fantasy", "خيال علمي"],
        "tags": ["خيال علمي", "فانتازيا"], "kw": None,
        "phrase": "خيال علمي وفانتازيا (science fiction, fantasy)"},
    "رومانسي": {
        "genres": ["Romance"],
        "tags": ["رومانسي", "عاطفي"], "kw": None,
        "phrase": "رومانسي وقصص حب (romance, love story)"},
    "علم نفس": {
        "genres": ["Psychology", "علم النفس والعلاقات"],
        "tags": [], "kw": None,
        "phrase": "علم نفس (psychology)"},
    "دين وإسلاميات": {
        "genres": ["Religion & Spirituality", "Religion", "دين وإسلاميات", "Islam"],
        "tags": ["ديني", "إسلامي"], "kw": None,
        "phrase": "دين وإسلاميات (religion, Islam)"},
    "فلسفة وفكر": {
        "genres": ["Philosophy", "فلسفة وفكر", "فكر وتأملات وأدب"],
        "tags": ["فلسفي"], "kw": None,
        "phrase": "فلسفة وفكر (philosophy)"},
    "سير وتراجم": {
        "genres": ["Biography & Autobiography", "Biographies & Memoirs", "Biography"],
        "tags": [], "kw": r"سيرة ذاتية|مذكرات|autobiograph|memoir|biograph",
        "phrase": "سيرة ذاتية ومذكرات (biography, autobiography, memoir)"},
    "أطفال وناشئة": {
        "genres": ["Kids & Young Adults", "Juvenile Fiction", "Juvenile Nonfiction"],
        "tags": [], "kw": None,
        "phrase": "كتب أطفال (children's books, kids)"},
    "أدب ساخر": {
        "genres": ["أدب ساخر", "Comedy"],
        "tags": ["ساخر", "كوميدي"], "kw": None,
        "phrase": "أدب ساخر وكوميدي (humor, comedy)"},
    "شعر": {
        "genres": ["Arabic poetry", "Poetry", "Poets, Arab"],
        "tags": ["شعر"], "kw": None,
        "phrase": "شعر (poetry)"},
    "سياسة": {
        "genres": ["Political Science", "سياسة وفكر سياسي"],
        "tags": ["سياسي"], "kw": None,
        "phrase": "سياسة (politics, political science)"},
    "روايات وأدب عام": {
        "genres": ["Arabic fiction", "روايات وقصص وأدب عام", "Literary Collections", "Young Adult Fiction",
                   "Arabic literature", "Classics", "Chinese fiction", "American literature",
                   "Popular literature", "Chinese literature"],
        "tags": [], "kw": None,
        "phrase": "روايات وأدب عام (novels, literature, fiction)"},
    "نقد أدبي ولغة": {
        "genres": ["Literary Criticism", "Language Arts & Disciplines", "Languages", "Arabic language",
                   "Foreign Language Study", "أدب ونقد ولغة", "Authors, Arab"],
        "tags": [], "kw": None,
        "phrase": "نقد أدبي ولغة (literary criticism, language)"},
    "علوم وتعليم": {
        "genres": ["Education", "Science", "Science & Nature", "Social Science", "Study Aids", "Reference",
                   "Mathematics", "Technology & Engineering", "Computers"],
        "tags": [], "kw": None,
        "phrase": "علوم وتعليم (science, education)"},
    "سفر ورحلات": {
        "genres": ["Travel & Adventure", "Travel", "أدب رحلات"],
        "tags": [], "kw": None,
        "phrase": "سفر ورحلات (travel)"},
    "فنون وقصص مصورة": {
        "genres": ["Art", "Comics & Graphic Novels", "Performing Arts", "Music", "Architecture",
                   "Architecture, Domestic", "Drama", "Arabic drama"],
        "tags": [], "kw": None,
        "phrase": "فنون وقصص مصورة (art, comics, music)"},
    "صحة وأسرة وعلاقات": {
        "genres": ["Family & Relationships", "Health & Fitness", "Medical", "Body, Mind & Spirit",
                   "Man-woman relationships"],
        "tags": [], "kw": None,
        "phrase": "صحة وأسرة وعلاقات (health, family, relationships)"},
    "رياضة وهوايات وطبخ": {
        "genres": ["Sports & Outdoors", "Cooking"],
        "tags": [], "kw": None,
        "phrase": "رياضة وهوايات وطبخ (sports, hobbies, cooking)"},
}

# rare genres (one or two books each) assigned to the nearest class
_MORE_GENRES = {
    "دين وإسلاميات": ["Islamic education", "Islamic ethics", "Hadith", "Islamic law",
                      "Christianity and other religions", "Daʻwah (Islam)", "Islam and politics",
                      "Islamic modernism", "Hanafites", "Faith (Islam)",
                      "Islamic religious education of children", "Qurʼan", "Koran",
                      "Criminal intent (Islamic law)", "Criminal justice, Administration of (Islamic law)",
                      "Crime (Islamic law)", "Islamic literature, Urdu", "Islamic philosophy", "Soul"],
    "تاريخ": ["Islamic Empire", "Civilization, Arab", "Hashimites", "Enlightenment"],
    "أعمال ومال": ["Economic development", "Banks and banking", "Economic indicators", "Career development",
                   "Economics", "Entrepreneurship", "BUSINESS & ECONOMICS", "اقتصاد وثقافة مالية",
                   "Central planning", "Work"],
    "سياسة": ["Democracy", "Communism", "Military government", "Corruption", "Terrorism",
              "Television and politics"],
    "علم نفس": ["Child psychology", "Juvenile delinquency"],
    "أطفال وناشئة": ["Children's literature", "Children's literature, Arabic", "Young Adult Nonfiction"],
    "فلسفة وفكر": ["Philosophy, Arab", "Philosophers", "Philosophy, Chinese", "Ethics", "Aesthetics",
                   "Arab logic", "Human body (Philosophy)"],
    "رومانسي": ["Romance fiction", "Love stories"],
    "خيال علمي وفانتازيا": ["Fantasy fiction", "Fantasy fiction, American"],
    "شعر": ["English poetry", "Turkish poetry"],
    "بوليسي وغموض": ["Crime", "True Crime", "Crimes of passion"],
    "نقد أدبي ولغة": ["Arabic philology", "Chinese language", "Language Study", "Narration (Rhetoric)",
                      "Authors, Japanese", "Authors, Portuguese", "Authors, French", "Authors, Chinese",
                      "Marginality, Social, in literature", "Alienation (Social psychology) in literature",
                      "Place (Philosophy) in literature", "Islam in literature"],
    "روايات وأدب عام": ["Short stories, Arabic", "American fiction", "Korean fiction", "Korean literature",
                        "Algerian literature (French)", "Arabic essays", "Folklore"],
    "فنون وقصص مصورة": ["Chinese drama", "Motion pictures", "Composers", "Art, African", "Art, European",
                        "Handicraft"],
    "علوم وتعليم": ["Law", "Actions and defenses", "Agriculture", "Astronomical geography", "Geography",
                    "Botany, Medical", "Materia medica", "Bioclimatology", "Rotifera",
                    "Water resources development", "Environmental education",
                    "School management and organization", "Anthropology", "Ethnology",
                    "Encyclopedias and dictionaries", "Subject catalogs", "Printing", "Journalism",
                    "Booksellers and bookselling", "Antiquarian booksellers"],
    "صحة وأسرة وعلاقات": ["Physician services utilization", "Medicine", "Housewives", "Women", "Couples"],
    "رياضة وهوايات وطبخ": ["Vegetarians", "Gardening"],
}
for _c, _gs in _MORE_GENRES.items():
    if _c in CLASSES:
        CLASSES[_c]["genres"] = CLASSES[_c]["genres"] + _gs

# the class name itself is a valid genre (newly classified books carry it in the genre column)
for _c in CLASSES:
    if _c not in CLASSES[_c]["genres"]:
        CLASSES[_c]["genres"] = CLASSES[_c]["genres"] + [_c]

REQUIRED_TEXT_COLUMNS = ["title", "author", "genre", "description", "original_language", "tags"]


def ensure_columns(df):
    """Add any missing text column as empty instead of failing with a KeyError."""
    df = df.copy()
    for c in REQUIRED_TEXT_COLUMNS:
        if c not in df.columns:
            df[c] = ""
    return df


def membership(df):
    """class name -> boolean array (does each book belong to the class)."""
    df = ensure_columns(df)
    genre = df["genre"].fillna("").astype(str)
    tagsets = df["tags"].fillna("").astype(str).apply(
        lambda s: {t.strip() for t in s.split("،") if t.strip()})
    text = (df["title"].fillna("").astype(str) + " "
            + df["description"].fillna("").astype(str).str[:300]).str.lower()
    out = {}
    for c, r in CLASSES.items():
        m = np.array(genre.isin(r["genres"]), dtype=bool)
        if r["tags"]:
            wanted = set(r["tags"])
            m |= np.array(tagsets.apply(lambda s: bool(s & wanted)), dtype=bool)
        if r["kw"]:
            m |= np.array(text.str.contains(r["kw"], regex=True), dtype=bool)
        out[c] = m
    return out
