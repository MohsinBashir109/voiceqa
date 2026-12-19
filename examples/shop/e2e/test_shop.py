import re

from conftest import Shop
from playwright.sync_api import Page, expect


def money(cents: int) -> str:
    return f"${cents / 100:.2f}"


def row_ids(ui: Page) -> list[int]:
    return [
        int(i)
        for i in ui.get_by_test_id("product-row").evaluate_all(
            "rows => rows.map(r => r.dataset.id)"
        )
    ]


def pager_total(ui: Page) -> int:
    match = re.search(r"(\d+) products", ui.get_by_test_id("pager").inner_text())
    assert match
    return int(match[1])


def test_first_page_matches_api(ui: Page, shop: Shop) -> None:
    ui.goto("/#/products")
    expect(ui.get_by_test_id("pager")).to_have_text("Page 1 of 6, 60 products")
    api = shop.api("/api/products?page=1&page_size=10&sort=name")["data"]["items"]
    assert row_ids(ui) == [p["id"] for p in api]
    shown = ui.get_by_test_id("product-price").all_inner_texts()
    assert shown == [f"${p['price']:.2f}" for p in api]


def test_filter_holds_on_page_two(ui: Page) -> None:
    ui.goto("/#/products")
    ui.get_by_test_id("category-filter").select_option("games")
    expect(ui.get_by_test_id("pager")).to_have_text("Page 1 of 2, 20 products")
    ui.get_by_test_id("next-page").click()
    expect(ui.get_by_test_id("pager")).to_have_text(re.compile(r"^Page 2 of"))
    assert set(ui.get_by_test_id("product-category").all_inner_texts()) == {"games"}
    expect(ui.get_by_test_id("pager")).to_have_text("Page 2 of 2, 20 products")


def test_pagination_visits_each_product_once(ui: Page) -> None:
    ui.goto("/#/products")
    seen: list[int] = []
    for page in range(1, 7):
        expect(ui.get_by_test_id("pager")).to_have_text(re.compile(rf"^Page {page} of 6"))
        seen += row_ids(ui)
        if page < 6:
            ui.get_by_test_id("next-page").click()
    expect(ui.get_by_test_id("next-page")).to_be_disabled()
    assert len(seen) == 60
    assert len(set(seen)) == 60


def test_search_and_sort(ui: Page, shop: Shop) -> None:
    ui.goto("/#/products")
    ui.get_by_test_id("search-input").fill("chess")
    ui.get_by_test_id("search-button").click()
    expect(ui.get_by_test_id("pager")).to_have_text("Page 1 of 1, 3 products")
    ui.get_by_test_id("sort").select_option("price")
    expect(ui).to_have_url(re.compile(r"sort=price"))
    expect(ui.get_by_test_id("product-row")).to_have_count(3)
    api = shop.api("/api/products?q=chess&sort=price")["data"]["items"]
    assert all("chess" in p["name"].lower() for p in api)
    assert row_ids(ui) == [p["id"] for p in api]
    assert [p["price"] for p in api] == sorted(p["price"] for p in api)


def test_order_total_matches_api_and_db(ui: Page, shop: Shop) -> None:
    wanted = {5: 1, 11: 2}
    for product_id, qty in wanted.items():
        ui.goto(f"/#/products/{product_id}")
        ui.get_by_test_id("qty").fill(str(qty))
        ui.get_by_test_id("add-to-cart").click()
        expect(ui.get_by_test_id("added")).to_have_text(f"Added {qty} to cart.")

    # Expected from the app's own rule, so this proves consistency, not the rule (see README).
    config = shop.api("/api/config")["data"]
    subtotal = sum(
        qty * round(shop.api(f"/api/products/{pid}")["data"]["price"] * 100)
        for pid, qty in wanted.items()
    )
    discount = (subtotal * config["discount_percent"] + 50) // 100 if subtotal > 10_000 else 0
    ui.goto("/#/cart")
    expect(ui.get_by_test_id("subtotal")).to_have_text(money(subtotal))
    expect(ui.get_by_test_id("discount")).to_have_text(money(discount))
    expect(ui.get_by_test_id("total")).to_have_text(money(subtotal - discount))

    ui.get_by_test_id("place-order").click()
    expect(ui.get_by_test_id("order-title")).to_be_visible()
    order_id = int(ui.url.rsplit("/", 1)[1])
    expect(ui.get_by_test_id("total")).to_have_text(money(subtotal - discount))
    for product_id, qty in wanted.items():
        item = ui.locator(f"[data-testid=order-item][data-product-id='{product_id}']")
        expect(item.get_by_test_id("item-qty")).to_have_text(str(qty))

    api = shop.api(f"/api/orders/{order_id}")["data"]
    assert money(round(api["total"] * 100)) == ui.get_by_test_id("total").inner_text()
    stored = dict(
        shop.query("SELECT product_id, qty FROM order_items WHERE order_id = ?", order_id)
    )
    assert stored == wanted
    assert shop.query("SELECT total_cents FROM orders WHERE id = ?", order_id) == [
        (subtotal - discount,)
    ]


def test_summary_spinner_clears(ui: Page) -> None:
    ui.goto("/#/summary")
    expect(ui.get_by_test_id("summary-row")).to_have_count(3)
    expect(ui.get_by_test_id("spinner")).to_be_hidden()


def test_summary_counts_match_product_list(ui: Page) -> None:
    ui.goto("/#/summary")
    expect(ui.get_by_test_id("summary-row")).to_have_count(3)
    counts = {
        row.get_attribute("data-category"): int(row.get_by_test_id("summary-products").inner_text())
        for row in ui.get_by_test_id("summary-row").all()
    }
    for category, count in counts.items():
        ui.goto(f"/#/products?category={category}")
        expect(ui.get_by_test_id("pager")).to_have_text(re.compile(r"^Page 1 of"))
        expect(ui.get_by_test_id("product-category").first).to_have_text(str(category))
        assert pager_total(ui) == count, category


def test_delete_order_asks_first(ui: Page, shop: Shop) -> None:
    created = shop.api("/api/orders", "POST", {"items": [{"product_id": 3, "qty": 1}]})
    order_id = created["data"]["id"]
    ui.goto(f"/#/orders/{order_id}")
    expect(ui.get_by_test_id("order-title")).to_have_text(f"Order #{order_id}")

    messages: list[str] = []
    ui.once("dialog", lambda d: (messages.append(d.message), d.dismiss()))
    ui.get_by_test_id("delete-order").click()
    expect(ui.get_by_test_id("order-title")).to_be_visible()
    assert messages == [f"Delete order #{order_id}? This cannot be undone."]
    assert shop.api(f"/api/orders/{order_id}")["statusCode"] == 200

    ui.once("dialog", lambda d: d.accept())
    ui.get_by_test_id("delete-order").click()
    expect(ui).to_have_url(re.compile(r"#/orders$"))
    expect(ui.locator(f"[data-testid=order-row][data-id='{order_id}']")).to_have_count(0)
    assert shop.api(f"/api/orders/{order_id}")["statusCode"] == 404
    assert shop.query("SELECT COUNT(*) FROM order_items WHERE order_id = ?", order_id) == [(0,)]


def test_clear_cart(ui: Page) -> None:
    ui.goto("/#/products/2")
    ui.get_by_test_id("add-to-cart").click()
    expect(ui.get_by_test_id("cart-count")).to_have_text("1")
    ui.goto("/#/cart")
    ui.get_by_test_id("clear-cart").click()
    expect(ui.get_by_test_id("empty")).to_have_text("Your cart is empty.")
    expect(ui.get_by_test_id("cart-count")).to_have_text("0")


def test_nav_links_open_screens(ui: Page) -> None:
    ui.goto("/")
    names = ui.get_by_role("navigation", name="Main").get_by_role("link").all_inner_texts()
    assert len(names) == 5
    for name in names:
        ui.goto("/#/products")
        ui.get_by_role("navigation", name="Main").get_by_role("link", name=name).click()
        expect(ui.locator("#view h1")).to_be_visible()
        expect(ui.get_by_text("Not found")).to_have_count(0)
