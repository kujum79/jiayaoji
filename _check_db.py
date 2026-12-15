import sqlite3
c = sqlite3.connect('food_hall.db')
cur = c.cursor()
cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
tables = [r[0] for r in cur.fetchall()]
print('Tables:', tables)
for t in tables:
    cur.execute(f"PRAGMA table_info({t})")
    cols = [r[1] for r in cur.fetchall()]
    if any(x in cols for x in ['layer','source_layer','title']):
        print(f'\n== {t} ==')
        print('cols:', cols)
        cur.execute(f"SELECT * FROM {t} LIMIT 3")
        for r in cur.fetchall():
            print(r[:8])
