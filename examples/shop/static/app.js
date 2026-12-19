"use strict";

const BUGS = new Set(window.SHOP_BUGS || []);
const view = document.getElementById("view");
const spinner = document.getElementById("spinner");
let config = null;

const esc = (s) => String(s).replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);
const money = (n) => `$${n.toFixed(2)}`;
const toCents = (n) => Math.round(n * 100);
const fromCents = (c) => c / 100;

function priceText(price) {
  // Planted `display` bug: truncates to ten cents, so the screen disagrees with the API.
  return BUGS.has("display") ? money(Math.floor(price * 10) / 10) : money(price);
}

function pricing(subtotalCents) {
  const over = subtotalCents > toCents(config.discount_threshold);
  const discount = over ? Math.round((subtotalCents * config.discount_percent) / 100) : 0;
  return { subtotal: subtotalCents, discount, total: subtotalCents - discount };
}

async function api(path, options = {}) {
  const res = await fetch(path, {
    ...options,
    headers: { "Content-Type": "application/json" },
  });
  const body = await res.json();
  if (!body.success) throw new Error(body.message);
  return body.data;
}

function cart() {
  return JSON.parse(localStorage.getItem("shop-cart") || "{}");
}

function saveCart(items) {
  localStorage.setItem("shop-cart", JSON.stringify(items));
  const count = Object.values(items).reduce((a, b) => a + b, 0);
  document.querySelector("[data-testid=cart-count]").textContent = count;
}

function totalsTable(t) {
  return `<table class="totals" data-testid="totals">
    <tr><th>Subtotal</th><td class="num" data-testid="subtotal">${money(fromCents(t.subtotal))}</td></tr>
    <tr><th>Discount</th><td class="num" data-testid="discount">${money(fromCents(t.discount))}</td></tr>
    <tr><th>Total</th><td class="num" data-testid="total">${money(fromCents(t.total))}</td></tr>
  </table>`;
}

function routeParams() {
  const [path, query = ""] = location.hash.replace(/^#/, "").split("?");
  return { path: path || "/products", params: new URLSearchParams(query) };
}

async function productsScreen(params) {
  const category = params.get("category") || "";
  const q = params.get("q") || "";
  const sort = params.get("sort") || "name";
  const page = Number(params.get("page") || 1);
  const query = new URLSearchParams({ page, page_size: 10, sort });
  if (category) query.set("category", category);
  if (q) query.set("q", q);
  const data = await api(`/api/products?${query}`);

  const go = (changes) => {
    const next = new URLSearchParams({ category, q, sort, page, ...changes });
    for (const [k, v] of [...next]) if (!v) next.delete(k);
    location.hash = `#/products?${next}`;
  };
  const option = (value, label, current) =>
    `<option value="${value}"${value === current ? " selected" : ""}>${label}</option>`;

  view.innerHTML = `<h1>Products</h1>
    <form class="controls" data-testid="product-filters">
      <label>Category
        <select name="category" data-testid="category-filter">
          ${option("", "All", category)}
          ${config.categories.map((c) => option(c, c, category)).join("")}
        </select>
      </label>
      <label>Search <input name="q" type="search" value="${esc(q)}" data-testid="search-input"></label>
      <label>Sort
        <select name="sort" data-testid="sort">
          ${option("name", "Name A to Z", sort)}${option("-name", "Name Z to A", sort)}
          ${option("price", "Price low to high", sort)}${option("-price", "Price high to low", sort)}
        </select>
      </label>
      <button type="submit" data-testid="search-button">Search</button>
    </form>
    ${data.items.length ? "" : `<p data-testid="empty">No products match.</p>`}
    <table data-testid="product-table">
      <thead><tr><th>Name</th><th>Category</th><th class="num">Price</th><th class="num">Stock</th></tr></thead>
      <tbody>${data.items.map((p) => `<tr data-testid="product-row" data-id="${p.id}">
        <td><a href="#/products/${p.id}">${esc(p.name)}</a></td>
        <td data-testid="product-category">${p.category}</td>
        <td class="num" data-testid="product-price">${priceText(p.price)}</td>
        <td class="num">${p.stock}</td></tr>`).join("")}</tbody>
    </table>
    <div class="pager">
      <button data-testid="prev-page" ${data.page <= 1 ? "disabled" : ""}>Previous</button>
      <span data-testid="pager">Page ${data.page} of ${data.pages}, ${data.total} products</span>
      <button data-testid="next-page" ${data.page >= data.pages ? "disabled" : ""}>Next</button>
    </div>`;

  const form = view.querySelector("form");
  form.addEventListener("submit", (e) => {
    e.preventDefault();
    go({ q: form.q.value.trim(), page: 1 });
  });
  form.category.addEventListener("change", () => go({ category: form.category.value, page: 1 }));
  form.sort.addEventListener("change", () => go({ sort: form.sort.value, page: 1 }));
  view.querySelector("[data-testid=prev-page]").addEventListener("click", () => go({ page: page - 1 }));
  view.querySelector("[data-testid=next-page]").addEventListener("click", () => go({ page: page + 1 }));
}

async function productScreen(id) {
  const p = await api(`/api/products/${id}`);
  view.innerHTML = `<h1 data-testid="product-name">${esc(p.name)}</h1>
    <p>Category: <span data-testid="product-category">${p.category}</span></p>
    <p>Price: <span data-testid="product-price">${priceText(p.price)}</span></p>
    <p>In stock: <span data-testid="product-stock">${p.stock}</span></p>
    <label>Quantity <input type="number" min="1" max="${p.stock}" value="1" data-testid="qty"></label>
    <button data-testid="add-to-cart">Add to cart</button>
    <p data-testid="added" role="status"></p>`;
  view.querySelector("[data-testid=add-to-cart]").addEventListener("click", () => {
    const qty = Number(view.querySelector("[data-testid=qty]").value);
    if (!Number.isInteger(qty) || qty < 1) return;
    const items = cart();
    items[p.id] = (items[p.id] || 0) + qty;
    saveCart(items);
    view.querySelector("[data-testid=added]").textContent = `Added ${qty} to cart.`;
  });
}

async function cartScreen() {
  const items = cart();
  const ids = Object.keys(items);
  if (!ids.length) {
    view.innerHTML = `<h1>Cart</h1><p data-testid="empty">Your cart is empty.</p>`;
    return;
  }
  const products = await Promise.all(ids.map((id) => api(`/api/products/${id}`)));
  const subtotal = products.reduce((sum, p) => sum + items[p.id] * toCents(p.price), 0);
  view.innerHTML = `<h1>Cart</h1>
    <table data-testid="cart-table">
      <thead><tr><th>Product</th><th class="num">Qty</th><th class="num">Price</th><th class="num">Line total</th></tr></thead>
      <tbody>${products.map((p) => `<tr data-testid="cart-row" data-id="${p.id}">
        <td>${esc(p.name)}</td><td class="num">${items[p.id]}</td>
        <td class="num">${priceText(p.price)}</td>
        <td class="num">${money(fromCents(items[p.id] * toCents(p.price)))}</td></tr>`).join("")}</tbody>
    </table>
    ${totalsTable(pricing(subtotal))}
    <button data-testid="place-order">Place order</button>
    <button data-testid="clear-cart">Clear cart</button>
    <p data-testid="cart-error" role="alert"></p>`;
  view.querySelector("[data-testid=place-order]").addEventListener("click", async () => {
    try {
      const order = await api("/api/orders", {
        method: "POST",
        body: JSON.stringify({
          items: ids.map((id) => ({ product_id: Number(id), qty: items[id] })),
        }),
      });
      saveCart({});
      location.hash = `#/orders/${order.id}`;
    } catch (err) {
      view.querySelector("[data-testid=cart-error]").textContent = err.message;
    }
  });
  // Planted `dead-button` bug: the button renders but nothing is listening.
  if (!BUGS.has("dead-button")) {
    view.querySelector("[data-testid=clear-cart]").addEventListener("click", () => {
      saveCart({});
      render();
    });
  }
}

async function ordersScreen() {
  const orders = await api("/api/orders");
  view.innerHTML = `<h1>Orders</h1>
    ${orders.length ? "" : `<p data-testid="empty">No orders yet.</p>`}
    <table data-testid="orders-table">
      <thead><tr><th>Order</th><th>Placed</th><th class="num">Lines</th><th class="num">Units</th></tr></thead>
      <tbody>${orders.map((o) => `<tr data-testid="order-row" data-id="${o.id}">
        <td><a href="#/orders/${o.id}">Order #${o.id}</a></td><td>${o.created_at}</td>
        <td class="num">${o.lines}</td><td class="num">${o.units}</td></tr>`).join("")}</tbody>
    </table>`;
}

async function orderScreen(id) {
  const order = await api(`/api/orders/${id}`);
  // The screen prices the lines itself, so an API total that skips the discount stays hidden here.
  const subtotal = order.items.reduce((sum, i) => sum + i.qty * toCents(i.unit_price), 0);
  view.innerHTML = `<h1 data-testid="order-title">Order #${order.id}</h1>
    <p>Placed ${order.created_at}</p>
    <table data-testid="order-items">
      <thead><tr><th>Product</th><th>Category</th><th class="num">Qty</th><th class="num">Price</th><th class="num">Line total</th></tr></thead>
      <tbody>${order.items.map((i) => `<tr data-testid="order-item" data-product-id="${i.product_id}">
        <td>${esc(i.name)}</td><td>${i.category}</td><td class="num" data-testid="item-qty">${i.qty}</td>
        <td class="num">${priceText(i.unit_price)}</td>
        <td class="num">${money(fromCents(i.qty * toCents(i.unit_price)))}</td></tr>`).join("")}</tbody>
    </table>
    ${totalsTable(pricing(subtotal))}
    <button data-testid="delete-order">Delete order</button>
    <p data-testid="order-error" role="alert"></p>`;
  view.querySelector("[data-testid=delete-order]").addEventListener("click", async () => {
    if (!confirm(`Delete order #${order.id}? This cannot be undone.`)) return;
    try {
      await api(`/api/orders/${order.id}`, { method: "DELETE" });
      location.hash = "#/orders";
    } catch (err) {
      view.querySelector("[data-testid=order-error]").textContent = err.message;
    }
  });
}

async function summaryScreen() {
  const rows = await api("/api/summary");
  view.innerHTML = `<h1>Summary</h1>
    <table data-testid="summary-table">
      <thead><tr><th>Category</th><th class="num">Products</th><th class="num">Units in stock</th>
        <th class="num">Stock value</th><th class="num">Units sold</th></tr></thead>
      <tbody>${rows.map((r) => `<tr data-testid="summary-row" data-category="${r.category}">
        <td>${r.category}</td><td class="num" data-testid="summary-products">${r.products}</td>
        <td class="num">${r.stock}</td><td class="num">${money(r.stock_value)}</td>
        <td class="num">${r.units_sold}</td></tr>`).join("")}</tbody>
    </table>`;
}

function helpScreen() {
  view.innerHTML = `<h1 data-testid="help-title">Help</h1>
    <p>Orders over ${money(config.discount_threshold)} get ${config.discount_percent}% off the whole subtotal.</p>`;
}

async function render() {
  const { path, params } = routeParams();
  const routes = [
    [/^\/products$/, () => productsScreen(params)],
    [/^\/products\/(\d+)$/, (m) => productScreen(m[1])],
    [/^\/cart$/, () => cartScreen()],
    [/^\/orders$/, () => ordersScreen()],
    [/^\/orders\/(\d+)$/, (m) => orderScreen(m[1])],
    [/^\/summary$/, () => summaryScreen()],
    [/^\/help$/, () => helpScreen()],
  ];
  spinner.hidden = false;
  try {
    config = config || (await api("/api/config"));
    const route = routes.find(([re]) => re.test(path));
    if (route) await route[1](path.match(route[0]));
    else view.innerHTML = `<h1>Not found</h1><p role="alert">No screen at ${esc(path)}.</p>`;
  } catch (err) {
    view.innerHTML = `<p role="alert" data-testid="error">${esc(err.message)}</p>`;
  } finally {
    // Planted `stuck-spinner` bug: the summary screen never clears its spinner.
    if (!(BUGS.has("stuck-spinner") && path === "/summary")) spinner.hidden = true;
  }
}

// Planted `dead-link` bug: Help points at a server route that does not exist.
if (BUGS.has("dead-link")) document.querySelector("[data-testid=help-link]").href = "/help";
saveCart(cart());
window.addEventListener("hashchange", render);
render();
