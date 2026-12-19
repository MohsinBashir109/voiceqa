"""Create a fresh shop database with deterministic data: python3 seed.py PATH"""

import sqlite3
import sys
from pathlib import Path

SCHEMA = """
CREATE TABLE products (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    category TEXT NOT NULL CHECK (category IN ('books', 'games', 'tools')),
    price_cents INTEGER NOT NULL CHECK (price_cents > 0),
    stock INTEGER NOT NULL CHECK (stock >= 0)
);
CREATE TABLE orders (
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    subtotal_cents INTEGER NOT NULL,
    discount_cents INTEGER NOT NULL,
    total_cents INTEGER NOT NULL
);
CREATE TABLE order_items (
    id INTEGER PRIMARY KEY,
    order_id INTEGER NOT NULL REFERENCES orders (id) ON DELETE CASCADE,
    product_id INTEGER NOT NULL REFERENCES products (id),
    qty INTEGER NOT NULL CHECK (qty > 0),
    unit_price_cents INTEGER NOT NULL
);
"""

NAMES = {
    "books": [
        "Atlas of Rivers",
        "Bread Basics",
        "City Gardens",
        "Deep Sea Notes",
        "Easy Origami",
        "Field Guide to Birds",
        "Garden Year",
        "Home Repair Handbook",
        "Island Stories",
        "Jazz for Beginners",
        "Kitchen Science",
        "Letters from the North",
        "Mountain Trails",
        "Night Sky Atlas",
        "Old Maps",
        "Pocket Chess Openings",
        "Quiet Woods",
        "River Recipes",
        "Small Boats",
        "Tide Tables",
    ],
    "games": [
        "Abacus Race",
        "Board of Kings",
        "Castle Siege",
        "Dice Tower",
        "Echo Cards",
        "Forest Quest",
        "Galaxy Traders",
        "Harbor Rush",
        "Ice Bridge",
        "Jungle Dash",
        "Knight Moves",
        "Lantern Hunt",
        "Market Day",
        "Ninja Chess",
        "Ocean Puzzle",
        "Pirate Cove",
        "Quick Words",
        "Rail Builders",
        "Star Chess",
        "Tower Stack",
    ],
    "tools": [
        "Adjustable Wrench",
        "Bench Vise",
        "Claw Hammer",
        "Drill Bit Set",
        "Electric Sander",
        "File Set",
        "Glue Gun",
        "Hand Saw",
        "Impact Driver",
        "Jigsaw",
        "Knife Sharpener",
        "Level 60cm",
        "Measuring Tape",
        "Nail Set",
        "Orbital Polisher",
        "Pliers Set",
        "Quick Clamp",
        "Rotary Tool",
        "Screwdriver Kit",
        "Tool Belt",
    ],
}

# (created_at, [(product_id, qty), ...]); prices are copied from the product at seed time.
ORDERS = [
    ("2026-12-01T09:00:00Z", [(1, 1), (22, 2)]),
    ("2026-12-02T14:30:00Z", [(45, 1), (50, 3)]),
    ("2026-12-03T11:15:00Z", [(10, 2)]),
]

DISCOUNT_THRESHOLD_CENTS = 10_000
DISCOUNT_PERCENT = 10


def price_for(n: int) -> int:
    return 499 + (n * 1373) % 8000 // 50 * 50 + (n % 3) * 20


def pricing(subtotal_cents: int, percent: int = DISCOUNT_PERCENT) -> tuple[int, int]:
    """Return (discount, total) in cents: `percent` off the subtotal when over 100.00."""
    over = subtotal_cents > DISCOUNT_THRESHOLD_CENTS
    discount = (subtotal_cents * percent + 50) // 100 if over else 0
    return discount, subtotal_cents - discount


def seed(path: Path) -> None:
    path.unlink(missing_ok=True)
    conn = sqlite3.connect(path)
    with conn:
        conn.executescript(SCHEMA)
        n = 0
        for category, names in NAMES.items():
            for name in names:
                n += 1
                conn.execute(
                    "INSERT INTO products (id, name, category, price_cents, stock)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (n, name, category, price_for(n), (n * 7) % 40 + 1),
                )
        for created_at, lines in ORDERS:
            priced = [
                (
                    pid,
                    qty,
                    conn.execute(
                        "SELECT price_cents FROM products WHERE id = ?", (pid,)
                    ).fetchone()[0],
                )
                for pid, qty in lines
            ]
            subtotal = sum(qty * price for _, qty, price in priced)
            discount, total = pricing(subtotal)
            order_id = conn.execute(
                "INSERT INTO orders (created_at, subtotal_cents, discount_cents, total_cents)"
                " VALUES (?, ?, ?, ?)",
                (created_at, subtotal, discount, total),
            ).lastrowid
            conn.executemany(
                "INSERT INTO order_items (order_id, product_id, qty, unit_price_cents)"
                " VALUES (?, ?, ?, ?)",
                [(order_id, pid, qty, price) for pid, qty, price in priced],
            )
    conn.close()


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("usage: python3 seed.py PATH")
    seed(Path(sys.argv[1]))
    print(f"seeded {sys.argv[1]}")
