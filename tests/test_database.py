import sqlite3

connection = sqlite3.connect("data/productivity.db")

rows = connection.execute(
    "SELECT * FROM tasks"
).fetchall()

for row in rows:
    print(row)

connection.close()