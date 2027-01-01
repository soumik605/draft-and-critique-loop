"""Build a small, deterministic e-commerce SQLite database with deliberate traps.

Traps (on purpose, so a first draft often gets them wrong):
  * no orders.total column  -> revenue = SUM(quantity * unit_price * (1 - discount))
  * status values are Title Case ('Shipped', not 'shipped')
  * dates are ISO TEXT ('2025-03-14')
  * ratios of COUNTs hit SQLite integer division
  * some customers have no orders (needs LEFT JOIN)
  * payments + order_items joined together fan out

Usage (from backend/): python -m app.seed --out data/shop.db
The API also builds it on startup if the file is missing (see ensure_database).
"""
import argparse
import logging
import os
import random
import sqlite3
import tempfile
from datetime import date, timedelta
from pathlib import Path

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE categories (
    id   INTEGER PRIMARY KEY,
    name TEXT NOT NULL
);
CREATE TABLE products (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL,
    category_id INTEGER NOT NULL REFERENCES categories(id),
    price       REAL NOT NULL,
    stock       INTEGER NOT NULL
);
CREATE TABLE customers (
    id         INTEGER PRIMARY KEY,
    name       TEXT NOT NULL,
    email      TEXT NOT NULL,
    country    TEXT NOT NULL,
    city       TEXT NOT NULL,
    created_at TEXT NOT NULL  -- ISO date
);
CREATE TABLE orders (
    id          INTEGER PRIMARY KEY,
    customer_id INTEGER NOT NULL REFERENCES customers(id),
    status      TEXT NOT NULL,  -- 'Pending' | 'Shipped' | 'Delivered' | 'Cancelled' | 'Returned'
    created_at  TEXT NOT NULL,  -- ISO date
    shipped_at  TEXT            -- ISO date, NULL if not shipped
);
CREATE TABLE order_items (
    id         INTEGER PRIMARY KEY,
    order_id   INTEGER NOT NULL REFERENCES orders(id),
    product_id INTEGER NOT NULL REFERENCES products(id),
    quantity   INTEGER NOT NULL,
    unit_price REAL NOT NULL,
    discount   REAL NOT NULL DEFAULT 0  -- fraction, e.g. 0.1 = 10%
);
CREATE TABLE payments (
    id       INTEGER PRIMARY KEY,
    order_id INTEGER NOT NULL REFERENCES orders(id),
    method   TEXT NOT NULL,  -- 'Card' | 'UPI' | 'PayPal' | 'COD'
    amount   REAL NOT NULL,
    paid_at  TEXT NOT NULL
);
"""

CATEGORIES = ["Electronics", "Books", "Home & Kitchen", "Sports", "Toys", "Beauty"]
PRODUCT_WORDS = {
    "Electronics": ["Headphones", "Charger", "Smartwatch", "Speaker", "Keyboard", "Mouse", "Webcam"],
    "Books": ["Novel", "Cookbook", "Atlas", "Biography", "Comic", "Textbook"],
    "Home & Kitchen": ["Kettle", "Pan", "Lamp", "Blender", "Mug Set", "Knife Set"],
    "Sports": ["Yoga Mat", "Football", "Dumbbells", "Racket", "Water Bottle"],
    "Toys": ["Puzzle", "Robot Kit", "Board Game", "Plush Bear", "Drone"],
    "Beauty": ["Face Cream", "Shampoo", "Perfume", "Lip Balm", "Sunscreen"],
}
COUNTRIES = {
    "India": ["Mumbai", "Delhi", "Bengaluru", "Pune"],
    "USA": ["New York", "Austin", "Seattle"],
    "Germany": ["Berlin", "Munich"],
    "UK": ["London", "Manchester"],
    "Brazil": ["São Paulo", "Rio de Janeiro"],
}
FIRST = ["Aarav", "Priya", "John", "Emma", "Lukas", "Mia", "Oliver", "Ana", "Rohan", "Sara", "Noah", "Lea"]
LAST = ["Sharma", "Patel", "Smith", "Brown", "Müller", "Schmidt", "Jones", "Silva", "Gupta", "Costa"]
STATUSES = ["Pending", "Shipped", "Delivered", "Cancelled", "Returned"]
STATUS_WEIGHTS = [8, 22, 55, 10, 5]
METHODS = ["Card", "UPI", "PayPal", "COD"]

START = date(2024, 1, 1)
END = date(2025, 12, 31)


def rand_date(rng: random.Random, start: date = START, end: date = END) -> date:
    return start + timedelta(days=rng.randint(0, (end - start).days))


def build(path: Path, seed: int = 42) -> None:
    rng = random.Random(seed)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)

    for i, name in enumerate(CATEGORIES, 1):
        conn.execute("INSERT INTO categories VALUES (?, ?)", (i, name))

    pid = 0
    for cid, cat in enumerate(CATEGORIES, 1):
        for word in PRODUCT_WORDS[cat]:
            for tier in ("Basic", "Pro"):
                pid += 1
                base = rng.uniform(5, 60) if cat in ("Books", "Beauty", "Toys") else rng.uniform(15, 250)
                price = round(base * (1.8 if tier == "Pro" else 1.0), 2)
                conn.execute("INSERT INTO products VALUES (?, ?, ?, ?, ?)",
                             (pid, f"{word} {tier}", cid, price, rng.randint(0, 300)))
    n_products = pid

    n_customers = 120
    for cust in range(1, n_customers + 1):
        country = rng.choice(list(COUNTRIES))
        first, last = rng.choice(FIRST), rng.choice(LAST)
        conn.execute("INSERT INTO customers VALUES (?, ?, ?, ?, ?, ?)",
                     (cust, f"{first} {last}", f"{first.lower()}.{last.lower()}{cust}@example.com",
                      country, rng.choice(COUNTRIES[country]), rand_date(rng).isoformat()))

    # ~15% of customers never order (LEFT JOIN trap)
    active = [c for c in range(1, n_customers + 1) if rng.random() > 0.15]
    oid = item_id = pay_id = 0
    for _ in range(600):
        oid += 1
        created = rand_date(rng)
        status = rng.choices(STATUSES, STATUS_WEIGHTS)[0]
        shipped = (created + timedelta(days=rng.randint(1, 6))).isoformat() \
            if status in ("Shipped", "Delivered", "Returned") else None
        conn.execute("INSERT INTO orders VALUES (?, ?, ?, ?, ?)",
                     (oid, rng.choice(active), status, created.isoformat(), shipped))
        order_total = 0.0
        for _ in range(rng.randint(1, 4)):
            item_id += 1
            prod = rng.randint(1, n_products)
            unit_price = conn.execute("SELECT price FROM products WHERE id = ?", (prod,)).fetchone()[0]
            qty = rng.randint(1, 3)
            disc = rng.choice([0, 0, 0, 0.05, 0.1, 0.2])
            conn.execute("INSERT INTO order_items VALUES (?, ?, ?, ?, ?, ?)",
                         (item_id, oid, prod, qty, unit_price, disc))
            order_total += qty * unit_price * (1 - disc)
        if status != "Cancelled":
            # sometimes split into two payments (fan-out trap)
            parts = [order_total] if rng.random() > 0.2 else [order_total * 0.5, order_total * 0.5]
            for amt in parts:
                pay_id += 1
                conn.execute("INSERT INTO payments VALUES (?, ?, ?, ?, ?)",
                             (pay_id, oid, rng.choice(METHODS), round(amt, 2), created.isoformat()))
    conn.commit()
    conn.close()


def ensure_database(path: str) -> str:
    """Return a path to the demo database, building it if the file is missing.

    Hosts like Vercel deploy from git, where the generated file isn't committed, and only
    allow writes to the temp folder: if the configured path can't be written, build it there.
    """
    if Path(path).exists():
        return path
    for target in (Path(path), Path(tempfile.gettempdir()) / "shop.db"):
        if target.exists():
            return str(target)
        try:
            partial = target.with_name(f"{target.name}.{os.getpid()}.tmp")
            build(partial)
            partial.replace(target)  # atomic: a reader never sees a half-built file
            log.warning("Demo database was missing: built %s", target)
            return str(target)
        except (OSError, sqlite3.Error):  # read-only folder: try the next place
            continue
    return path  # couldn't build anywhere: /health will report db: false


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="data/shop.db")
    ap.add_argument("--seed", type=int, default=42)
    args = ap.parse_args()
    build(Path(args.out), args.seed)
    print(f"Built {args.out}")