"""voiceqa example shop: stdlib-only JSON API and HTML UI over SQLite.

Run: python3 app.py --port 8077 --db /tmp/shop.db
Planted bugs: VOICEQA_SHOP_BUG=filter,pagination,... (see README.md).
"""

import argparse
import contextlib
import json
import math
import os
import re
import sqlite3
import sys
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import seed

HERE = Path(__file__).resolve().parent
CATEGORIES = ("books", "games", "tools")
SORTS = {
    "name": "name ASC, id ASC",
    "-name": "name DESC, id ASC",
    "price": "price_cents ASC, id ASC",
    "-price": "price_cents DESC, id ASC",
}
KNOWN_BUGS = {
    "filter",
    "pagination",
    "mixed-category",
    "total",
    "display",
    "db-write",
    "dead-button",
    "dead-link",
    "stuck-spinner",
    "calc",
}
BUGS = {b.strip() for b in os.environ.get("VOICEQA_SHOP_BUG", "").split(",") if b.strip()}
DISCOUNT_PERCENT = 5 if "calc" in BUGS else seed.DISCOUNT_PERCENT


class ApiError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def money(cents: int) -> float:
    return round(cents / 100, 2)


def int_param(query: dict[str, list[str]], name: str, default: int, lo: int, hi: int) -> int:
    raw = query.get(name, [str(default)])[0]
    if not raw.isdigit() or not lo <= int(raw) <= hi:
        raise ApiError(400, f"{name} must be an integer from {lo} to {hi}")
    return int(raw)


def product_json(row: sqlite3.Row) -> dict[str, object]:
    return {
        "id": row["id"],
        "name": row["name"],
        "category": row["category"],
        "price": money(row["price_cents"]),
        "stock": row["stock"],
    }


def list_products(db: sqlite3.Connection, query: dict[str, list[str]]) -> dict[str, object]:
    page = int_param(query, "page", 1, 1, 10_000)
    page_size = int_param(query, "page_size", 10, 1, 50)
    category = query.get("category", [""])[0]
    q = query.get("q", [""])[0].strip()
    sort = query.get("sort", ["name"])[0]
    if category and category not in CATEGORIES:
        raise ApiError(400, f"category must be one of {', '.join(CATEGORIES)}")
    if sort not in SORTS:
        raise ApiError(400, f"sort must be one of {', '.join(SORTS)}")

    where, args = [], []
    if category and not ("filter" in BUGS and page > 1):
        where.append("category = ?")
        args.append(category)
    if q:
        where.append("name LIKE ?")
        args.append(f"%{q}%")
    clause = f"WHERE {' AND '.join(where)}" if where else ""
    total = db.execute(f"SELECT COUNT(*) FROM products {clause}", args).fetchone()[0]
    offset = (page - 1) * page_size
    if "pagination" in BUGS and page > 1:
        offset -= 1
    rows = db.execute(
        f"SELECT * FROM products {clause} ORDER BY {SORTS[sort]} LIMIT ? OFFSET ?",
        [*args, page_size, offset],
    ).fetchall()
    return {
        "items": [product_json(r) for r in rows],
        "page": page,
        "page_size": page_size,
        "total": total,
        "pages": max(1, math.ceil(total / page_size)),
    }


def get_product(db: sqlite3.Connection, product_id: int) -> dict[str, object]:
    row = db.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
    if row is None:
        raise ApiError(404, "product not found")
    return product_json(row)


def order_json(db: sqlite3.Connection, row: sqlite3.Row) -> dict[str, object]:
    items = db.execute(
        "SELECT oi.product_id, oi.qty, oi.unit_price_cents, p.name, p.category"
        " FROM order_items oi JOIN products p ON p.id = oi.product_id"
        " WHERE oi.order_id = ? ORDER BY oi.id",
        (row["id"],),
    ).fetchall()
    total = row["subtotal_cents"] if "total" in BUGS else row["total_cents"]
    return {
        "id": row["id"],
        "created_at": row["created_at"],
        "items": [
            {
                "product_id": i["product_id"],
                "name": i["name"],
                "category": i["category"],
                "qty": i["qty"],
                "unit_price": money(i["unit_price_cents"]),
                "line_total": money(i["qty"] * i["unit_price_cents"]),
            }
            for i in items
        ],
        "subtotal": money(row["subtotal_cents"]),
        "discount": money(row["discount_cents"]),
        "total": money(total),
    }


def get_order(db: sqlite3.Connection, order_id: int) -> dict[str, object]:
    row = db.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if row is None:
        raise ApiError(404, "order not found")
    return order_json(db, row)


def list_orders(db: sqlite3.Connection) -> list[dict[str, object]]:
    rows = db.execute(
        "SELECT o.id, o.created_at, COUNT(oi.id) AS lines, COALESCE(SUM(oi.qty), 0) AS units"
        " FROM orders o LEFT JOIN order_items oi ON oi.order_id = o.id"
        " GROUP BY o.id ORDER BY o.id DESC"
    ).fetchall()
    return [dict(r) for r in rows]


def create_order(db: sqlite3.Connection, body: object) -> dict[str, object]:
    lines = body.get("items") if isinstance(body, dict) else None
    if not isinstance(lines, list) or not lines:
        raise ApiError(400, "items must be a non-empty list")
    priced = []
    for line in lines:
        pid = line.get("product_id") if isinstance(line, dict) else None
        qty = line.get("qty") if isinstance(line, dict) else None
        if type(pid) is not int or type(qty) is not int or qty < 1:
            raise ApiError(400, "each item needs an integer product_id and a qty of at least 1")
        product = db.execute("SELECT * FROM products WHERE id = ?", (pid,)).fetchone()
        if product is None:
            raise ApiError(400, f"product {pid} does not exist")
        if qty > product["stock"]:
            raise ApiError(400, f"only {product['stock']} of {product['name']} in stock")
        priced.append((pid, qty, product["price_cents"]))

    subtotal = sum(qty * price for _, qty, price in priced)
    discount, total = seed.pricing(subtotal, DISCOUNT_PERCENT)
    with db:
        order_id = db.execute(
            "INSERT INTO orders (created_at, subtotal_cents, discount_cents, total_cents)"
            " VALUES (?, ?, ?, ?)",
            (datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), subtotal, discount, total),
        ).lastrowid
        stored_qty_delta = 1 if "db-write" in BUGS else 0
        db.executemany(
            "INSERT INTO order_items (order_id, product_id, qty, unit_price_cents)"
            " VALUES (?, ?, ?, ?)",
            [(order_id, pid, qty + stored_qty_delta, price) for pid, qty, price in priced],
        )
    order = get_order(db, order_id)
    if "db-write" in BUGS:
        # The response echoes what was asked for, so only the database disagrees.
        for item, (_, qty, _) in zip(order["items"], priced, strict=True):
            item["qty"] = qty
    return order


def delete_order(db: sqlite3.Connection, order_id: int) -> dict[str, object]:
    with db:
        db.execute("DELETE FROM order_items WHERE order_id = ?", (order_id,))
        deleted = db.execute("DELETE FROM orders WHERE id = ?", (order_id,)).rowcount
    if not deleted:
        raise ApiError(404, "order not found")
    return {"id": order_id}


def summary(db: sqlite3.Connection) -> list[dict[str, object]]:
    rows = []
    for category in CATEGORIES:
        included = [category]
        if "mixed-category" in BUGS and category == "books":
            included.append("tools")
        marks = ",".join("?" * len(included))
        products, stock, value = db.execute(
            "SELECT COUNT(*), COALESCE(SUM(stock), 0), COALESCE(SUM(stock * price_cents), 0)"
            f" FROM products WHERE category IN ({marks})",
            included,
        ).fetchone()
        units_sold = db.execute(
            "SELECT COALESCE(SUM(oi.qty), 0) FROM order_items oi"
            f" JOIN products p ON p.id = oi.product_id WHERE p.category IN ({marks})",
            included,
        ).fetchone()[0]
        rows.append(
            {
                "category": category,
                "products": products,
                "stock": stock,
                "stock_value": money(value),
                "units_sold": units_sold,
            }
        )
    return rows


ROUTES = [
    ("GET", r"/api/health", lambda db, m, q, b: {"ok": True}),
    (
        "GET",
        r"/api/config",
        lambda db, m, q, b: {
            "discount_percent": DISCOUNT_PERCENT,
            "discount_threshold": money(seed.DISCOUNT_THRESHOLD_CENTS),
            "categories": list(CATEGORIES),
        },
    ),
    ("GET", r"/api/products", lambda db, m, q, b: list_products(db, q)),
    ("GET", r"/api/products/(\d+)", lambda db, m, q, b: get_product(db, int(m[1]))),
    ("GET", r"/api/orders", lambda db, m, q, b: list_orders(db)),
    ("POST", r"/api/orders", lambda db, m, q, b: create_order(db, b)),
    ("GET", r"/api/orders/(\d+)", lambda db, m, q, b: get_order(db, int(m[1]))),
    ("DELETE", r"/api/orders/(\d+)", lambda db, m, q, b: delete_order(db, int(m[1]))),
    ("GET", r"/api/summary", lambda db, m, q, b: summary(db)),
]


class Handler(BaseHTTPRequestHandler):
    db_path: Path

    def log_message(self, format: str, *args: object) -> None:
        if os.environ.get("VOICEQA_SHOP_LOG"):
            super().log_message(format, *args)

    def send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def envelope(self, status: int, message: str, data: object) -> None:
        payload = {"success": status < 400, "statusCode": status, "message": message, "data": data}
        self.send(status, json.dumps(payload).encode(), "application/json")

    def api(self, method: str) -> None:
        url = urlparse(self.path)
        query = parse_qs(url.query)
        for route_method, pattern, action in ROUTES:
            match = re.fullmatch(pattern, url.path)
            if not match or route_method != method:
                continue
            body = None
            if method == "POST":
                length = int(self.headers.get("Content-Length") or 0)
                try:
                    body = json.loads(self.rfile.read(length) or b"null")
                except json.JSONDecodeError:
                    return self.envelope(400, "body must be JSON", None)
            db = sqlite3.connect(self.db_path)
            db.row_factory = sqlite3.Row
            try:
                data = action(db, match, query, body)
            except ApiError as err:
                return self.envelope(err.status, str(err), None)
            finally:
                db.close()
            return self.envelope(201 if method == "POST" else 200, "ok", data)
        self.envelope(404, "not found", None)

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path.startswith("/api/"):
            return self.api("GET")
        if path in ("/", "/index.html"):
            html = (HERE / "static" / "index.html").read_text()
            html = html.replace("__SHOP_BUGS__", json.dumps(sorted(BUGS)))
            return self.send(200, html.encode(), "text/html; charset=utf-8")
        if path == "/app.js":
            return self.send(
                200, (HERE / "static" / "app.js").read_bytes(), "text/javascript; charset=utf-8"
            )
        self.send(404, b"<h1>404 Not Found</h1>", "text/html; charset=utf-8")

    def do_POST(self) -> None:
        self.api("POST")

    def do_DELETE(self) -> None:
        self.api("DELETE")


def main() -> None:
    parser = argparse.ArgumentParser(description="voiceqa example shop")
    parser.add_argument("--port", type=int, default=8077)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--db", type=Path, default=HERE / "shop.db")
    args = parser.parse_args()

    unknown = BUGS - KNOWN_BUGS
    if unknown:
        sys.exit(f"unknown VOICEQA_SHOP_BUG value(s): {', '.join(sorted(unknown))}")
    if not args.db.exists():
        seed.seed(args.db)
    Handler.db_path = args.db
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    bugs = ", ".join(sorted(BUGS)) or "none"
    print(f"shop on http://{args.host}:{args.port} db={args.db} bugs={bugs}", flush=True)
    with contextlib.suppress(KeyboardInterrupt):
        server.serve_forever()


if __name__ == "__main__":
    main()
