"""Run data-audit-queries.sql read-only against the supplied SQLite snapshot and print every result."""
import re
import sqlite3
from pathlib import Path

root = Path(__file__).resolve().parents[2]
db = root / "SetuHaul_Data_Package" / "setuhaul_freight_operations.db"
sql = (Path(__file__).parent / "data-audit-queries.sql").read_text(encoding="utf-8")
con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
blocks = re.split(r"^-- \[(Q\d+)\]", sql, flags=re.M)[1:]
for qid, body in zip(blocks[::2], blocks[1::2]):
    title, _, rest = body.partition("\n")
    print(f"=== {qid}{title}")
    for stmt in (s.strip() for s in rest.split(";\n")):
        stmt = stmt.rstrip(";").strip()
        if not stmt:
            continue
        cur = con.execute(stmt)
        rows = cur.fetchall()
        print("columns:", [d[0] for d in cur.description])
        for r in rows:
            print("  ", r)
        print(f"rows: {len(rows)}")
    print()
