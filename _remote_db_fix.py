#!/usr/bin/env python3
import sqlite3

db = "/var/www/jiayaoji/backend/data/jiayaoji.db"
conn = sqlite3.connect(db)

# V710u 完整建表 SQL（和后端 _fh_scan_db() 一致）
conn.execute("""CREATE TABLE IF NOT EXISTS food_hall_scan_uploads (
    id TEXT PRIMARY KEY,
    publish_date TEXT,
    category TEXT DEFAULT '',
    sub_category TEXT DEFAULT '',
    title TEXT DEFAULT '',
    summary TEXT DEFAULT '',
    content TEXT DEFAULT '',
    tips TEXT DEFAULT '[]',
    tags TEXT DEFAULT '[]',
    structured_data TEXT DEFAULT '',
    article_type TEXT DEFAULT '',
    review_status TEXT DEFAULT 'pending',
    source TEXT DEFAULT 'scan',
    created_at TEXT,
    updated_at TEXT
)""")

# 兼容旧表加新字段（表刚创建所以不会进 except）
for col in [("structured_data", ""), ("article_type", "")]:
    try:
        conn.execute(f"ALTER TABLE food_hall_scan_uploads ADD COLUMN {col[0]} TEXT DEFAULT '{col[1]}'")
    except Exception:
        pass

conn.commit()

cur = conn.execute("PRAGMA table_info(food_hall_scan_uploads)")
cols = [r[1] for r in cur]
print("✅ 表已创建，字段:", cols)
conn.close()
