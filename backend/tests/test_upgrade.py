"""Updating from a version that stored its data in axiomfinance.db keeps the saved transactions."""
import os
import sqlite3
import subprocess
import sys

ROW = (7, "AAPL", "2026-01-02", "buy", 3.0, 100.5, 1.0, "2026-01-02 10:00:00")
COUNT = "SELECT id, ticker, date, type, quantity, price, fees FROM portfolio_transaction"


def test_saved_transactions_are_imported_once(tmp_path):
    with sqlite3.connect(tmp_path / "axiomfinance.db") as old:
        old.execute("CREATE TABLE portfolio_transaction (id INTEGER PRIMARY KEY, ticker, date, type, quantity, price, fees, created_at)")
        old.execute("INSERT INTO portfolio_transaction VALUES (?, ?, ?, ?, ?, ?, ?, ?)", ROW)
    env = {k: v for k, v in os.environ.items() if k != "DATABASE_URL"} | {"ECONOSIFT_DATA_DIR": str(tmp_path)}

    def start():
        subprocess.run([sys.executable, "-c", "from backend.database import init_db; init_db()"], env=env, check=True)
        return sqlite3.connect(tmp_path / "econosift.db")

    new = start()
    assert new.execute(COUNT).fetchall() == [ROW[:7]]
    new.execute("DELETE FROM portfolio_transaction")
    new.commit()
    assert start().execute(COUNT).fetchall() == []  # deleted ones don't come back
