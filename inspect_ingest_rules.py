from pathlib import Path
import pandas as pd

root = Path(r"D:\rukn project\ruqn")
khater = root / "data" / "khater"

for fname in ["ratings.csv", "tags.csv", "book_tags.csv", "books.csv"]:
    p = khater / fname
    if p.exists():
        df = pd.read_csv(p)
        print(f"=== {fname} (rows={len(df)}) ===")
        print("Columns:", list(df.columns))
        print(df.head(3))
        print()
    else:
        print(f"=== {fname}: MISSING ===\n")

for rel in [r"horoof\services\ingest.py", r"horoof\ml\data.py"]:
    p = root / rel
    if p.exists():
        print(f"--- {rel} (rating/tag lines) ---")
        for i, line in enumerate(p.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
            if any(k in line.lower() for k in ["rating", "tag", "user_id", "book_id", "goodreads"]):
                print(f"{i}: {line}")
        print()
