from pathlib import Path
import sqlite3
import json
import pandas as pd

root = Path(r"D:\rukn project\ruqn")
khater_dir = root / "data" / "khater"
khater_dir.mkdir(parents=True, exist_ok=True)
ratings_path = khater_dir / "ratings.csv"

candidates = []

# 1) فحص قواعد بيانات SQLite عن جداول أو أعمدة فيها youtube أو rating
for db_file in root.rglob("*.db"):
    try:
        conn = sqlite3.connect(db_file)
        cur = conn.cursor()
        tables = [r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
        for tbl in tables:
            cols = [c[1] for c in cur.execute(f"PRAGMA table_info('{tbl}')").fetchall()]
            joined = " ".join(cols).lower()
            if "yt" in tbl.lower() or "youtube" in tbl.lower() or "rating" in joined:
                cnt = cur.execute(f"SELECT COUNT(*) FROM '{tbl}'").fetchone()[0]
                print(f"[DB] {db_file.name} -> {tbl} ({cnt} rows) | cols: {cols}")
                if cnt > 0:
                    df_t = pd.read_sql_query(f"SELECT * FROM '{tbl}'", conn)
                    candidates.append((f"{db_file.name}:{tbl}", df_t))
        conn.close()
    except Exception as e:
        print(f"[DB ERR] {db_file}: {e}")

# 2) فحص ملفات CSV و JSON في المشروع التي تحتوي على كلمة youtube أو yt أو rating في اسمها أو أعمدتها
for p in root.rglob("*"):
    if not p.is_file() or "data\\khater" in str(p) or "data/khater" in str(p):
        continue
    name_l = p.name.lower()
    if p.suffix.lower() == ".csv":
        try:
            df_c = pd.read_csv(p)
            cols_l = " ".join(str(c).lower() for c in df_c.columns)
            if "yt" in name_l or "youtube" in name_l or "yt" in cols_l or "youtube" in cols_l or ("rating" in cols_l and len(df_c) > 0):
                print(f"[CSV] {p} ({len(df_c)} rows) | cols: {list(df_c.columns)}")
                candidates.append((str(p), df_c))
        except Exception:
            pass
    elif p.suffix.lower() == ".json":
        try:
            if "yt" in name_l or "youtube" in name_l or "rating" in name_l:
                data = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(data, list) and len(data) > 0:
                    df_j = pd.DataFrame(data)
                    print(f"[JSON] {p} ({len(df_j)} rows) | cols: {list(df_j.columns)}")
                    candidates.append((str(p), df_j))
        except Exception:
            pass

# 3) استخراج أي صفوف تقييم (user_id, book_id/item_id/youtube_id, rating) ودمجها إذا أمكن
added = []
books_path = khater_dir / "books.csv"
books_df = pd.read_csv(books_path) if books_path.exists() else None

for src_name, df in candidates:
    cols_map = {str(c).lower(): c for c in df.columns}
    r_col = next((cols_map[k] for k in cols_map if "rating" in k), None)
    b_col = next((cols_map[k] for k in ["book_id", "item_id", "youtube_id", "video_id", "id"] if k in cols_map), None)
    u_col = next((cols_map[k] for k in ["user_id", "uid", "user"] if k in cols_map), None)

    if r_col and b_col:
        sub = df[[b_col, r_col]].dropna().copy()
        sub.columns = ["book_id", "rating"]
        sub["user_id"] = df.loc[sub.index, u_col] if u_col else range(1, len(sub) + 1)
        sub = sub[["user_id", "book_id", "rating"]]
        if len(sub) > 0:
            added.append((src_name, sub))

if added:
    merged_new = pd.concat([d for _, d in added], ignore_index=True).drop_duplicates()
    if ratings_path.exists():
        old_r = pd.read_csv(ratings_path)
        final_r = pd.concat([old_r, merged_new], ignore_index=True).drop_duplicates()
    else:
        final_r = merged_new
    final_r.to_csv(ratings_path, index=False, encoding="utf-8-sig")
    print(f"\nتم تحديث {ratings_path} -> إجمالي الصفوف الآن: {len(final_r)}")
else:
    print("\nلم يتم العثور تلقائياً على جدول/ملف يحمل أعمدة تقييم ومعرّف واضح.")
