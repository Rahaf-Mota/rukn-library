from pathlib import Path
import pandas as pd

khater_dir = Path(r"D:\rukn project\ruqn\data\khater")
ratings_path = khater_dir / "ratings.csv"
books_path = khater_dir / "books.csv"

# مثال: إذا كان لديكِ ملف تقييمات اليوتيوب مثلاً youtube_ratings.csv في data/khater
yt_file = khater_dir / "youtube_ratings.csv"

if yt_file.exists():
    yt_df = pd.read_csv(yt_file)
    cols = {c.lower(): c for c in yt_df.columns}
    b_col = cols.get("book_id") or cols.get("id")
    r_col = cols.get("rating")
    u_col = cols.get("user_id")

    if b_col and r_col:
        out = pd.DataFrame({
            "user_id": yt_df[u_col] if u_col else range(1, len(yt_df) + 1),
            "book_id": yt_df[b_col],
            "rating": yt_df[r_col],
        }).dropna(subset=["book_id", "rating"])

        if books_path.exists():
            books_df = pd.read_csv(books_path)
            if "book_id" in books_df.columns:
                valid_ids = set(books_df["book_id"].dropna())
                out = out[out["book_id"].isin(valid_ids)]

        if ratings_path.exists():
            existing = pd.read_csv(ratings_path)
            combined = pd.concat([existing, out], ignore_index=True).drop_duplicates()
        else:
            combined = out

        combined.to_csv(ratings_path, index=False, encoding="utf-8-sig")
        print(f"Merged! Total rows in ratings.csv: {len(combined)} (added from youtube: {len(out)})")
else:
    print("ضعي ملف تقييمات اليوتيوب في data\\khater أو أخبريني باسم الجدول/الملف والعمود الذي يربطها بالكتب.")
