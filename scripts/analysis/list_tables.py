#!/usr/bin/env python3
import os
import psycopg2
from dotenv import load_dotenv

# Database credentials
load_dotenv()

DB_HOST = os.getenv('DB_HOST')
DB_PORT = int(os.getenv('DB_PORT', 5432))
DB_USER = os.getenv('DB_USER')
DB_PASSWORD = os.getenv('DB_PASSWORD')

conn = psycopg2.connect(
    host=DB_HOST,
    port=DB_PORT,
    user=DB_USER,
    password=DB_PASSWORD,
    database='cp_ai'
)

cursor = conn.cursor()
cursor.execute("""
    SELECT table_name FROM information_schema.tables
    WHERE table_schema = 'public'
    ORDER BY table_name
""")

print("Tables in cp_ai database:")
for row in cursor.fetchall():
    print(f"  - {row[0]}")

cursor.close()
conn.close()
