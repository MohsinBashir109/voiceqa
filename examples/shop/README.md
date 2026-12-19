# Example shop

A tiny shop that voiceqa's checks are proven against. The server is Python standard library
only (`http.server` + `sqlite3`), the UI is one HTML page with vanilla JavaScript, and nothing
needs building.

## Run it

```bash
python3 examples/shop/app.py --port 8077 --db /tmp/shop.db
```

Open http://127.0.0.1:8077. If the database file does not exist it is seeded on start. To reset
it, seed a fresh one:

```bash
python3 examples/shop/seed.py /tmp/shop.db
```

The seed is deterministic: 60 products (20 each of books, games and tools) and 3 orders.
`--host` defaults to `127.0.0.1`; `VOICEQA_SHOP_LOG=1` prints request logs.

## Screens

| Screen | Hash route | API |
|---|---|---|
| Product list: category filter, search, sort, pagination | `#/products?category=&q=&sort=&page=` | `GET /api/products` |
| Product detail, add to cart | `#/products/<id>` | `GET /api/products/<id>` |
| Cart with computed total, place order, clear cart | `#/cart` | `POST /api/orders` |
| Order list | `#/orders` | `GET /api/orders` |
| Order detail, delete (asks to confirm) | `#/orders/<id>` | `GET`, `DELETE /api/orders/<id>` |
| Summary: products, stock and units sold per category | `#/summary` | `GET /api/summary` |
| Help: the pricing rule | `#/help` | `GET /api/config` |

Every API response is `{ "success", "statusCode", "message", "data" }`.
`GET /api/products` takes `category` (books, games, tools), `q` (name contains, case
insensitive), `sort` (`name`, `-name`, `price`, `-price`), `page` and `page_size` (1 to 50,
default 10), and returns `{ items, page, page_size, total, pages }`. Prices are dollars in the
API and cents in the database (`price_cents`, `subtotal_cents`, `discount_cents`,
`total_cents`).

## Pricing rule

The subtotal is the sum of `qty * price` over the order's lines. When the subtotal is over
100.00, the whole subtotal gets 10% off, rounded half up to the cent; otherwise there is no
discount. The total is the subtotal minus the discount. The cart and order screens price the
lines themselves using the percentage from `GET /api/config`.

## E2E

Python Playwright under `e2e/`, headless. Each run starts the app on a free port with a fresh
temporary database. From the repository root:

```bash
uv run --with pytest --with pytest-playwright pytest examples/shop/e2e -q
# or with the project venv, which already has playwright:
.venv/bin/python -m pytest examples/shop/e2e -q
```

`examples/shop/pytest.ini` keeps the root `pyproject.toml` settings (coverage gate, `tests/`)
away from this suite, and the root `uv run pytest` only collects `tests/`. If Chromium is
missing, run `uv run playwright install chromium`.

## Planted bugs

All off by default. Turn one or more on with a comma list, for the app and for the e2e (the e2e
passes its environment to the app it starts):

```bash
VOICEQA_SHOP_BUG=filter,total python3 examples/shop/app.py --db /tmp/shop.db
VOICEQA_SHOP_BUG=filter,total .venv/bin/python -m pytest examples/shop/e2e -q
```

| Name | What goes wrong | Where | E2E that fails |
|---|---|---|---|
| `filter` | the category filter is ignored on page 2 and later | `app.py` `list_products` | `test_filter_holds_on_page_two` |
| `pagination` | page 2 and later start one row early, repeating the previous page's last item | `app.py` `list_products` | `test_pagination_visits_each_product_once` |
| `mixed-category` | the summary's books row also counts tools | `app.py` `summary` | `test_summary_counts_match_product_list` |
| `total` | the API returns the total without the discount; the screens still show the right one and the database holds the right one | `app.py` `order_json` | `test_order_total_matches_api_and_db` |
| `display` | the UI truncates prices to ten cents, so the screen disagrees with the API | `static/app.js` `priceText` | `test_first_page_matches_api` |
| `db-write` | creating an order stores each qty plus one, while the response echoes what was asked for | `app.py` `create_order` | `test_order_total_matches_api_and_db` |
| `dead-button` | Clear cart renders with no handler | `static/app.js` `cartScreen` | `test_clear_cart` |
| `dead-link` | the Help nav link points at `/help`, a route that returns 404 | `static/app.js` (bottom) | `test_nav_links_open_screens` |
| `stuck-spinner` | the summary screen never hides its spinner | `static/app.js` `render` | `test_summary_spinner_clears` |
| `calc` | the discount is 5% instead of 10%, everywhere | `app.py` `DISCOUNT_PERCENT` | none, by design |

`calc` is the case only known answers catch. API, UI and database all agree, because they all
follow the same wrong rule, and the e2e derives its expected total from the app's own
`/api/config`. That proves the three layers are consistent, not that the rule is right. The
signed-off case in `.voiceqa/known-answers/order-discount.toml` holds the right answer (204.00
for the order in it); with `calc` on the app returns 215.34.

An unknown name in `VOICEQA_SHOP_BUG` stops the app at start so a typo cannot pass silently.
