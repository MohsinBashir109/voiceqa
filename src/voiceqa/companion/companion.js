// The companion panel. Runs in voiceqa's own isolated world, so page scripts cannot see the
// binding, the token or this closure; they share only the DOM, where the panel sits in a closed
// shadow root. Python appends `(config)` and evaluates it.
((config) => {
  if (window.top !== window) return;
  const send = globalThis[config.binding];
  if (typeof send !== "function") return;
  const SVG = "http://www.w3.org/2000/svg";
  const ICONS = { done: "M3 8.5l3 3 7-7", current: "M2 8h11M9 4l4 4-4 4" };
  let view = { state: "driving", plan: [], step: 0, window: false, ask: null, cursor: null };
  let host = null;
  let panel = null;
  let pointer = null;
  let at = null;
  let ticker = null;
  let drawn = "";
  let lastEscape = 0;

  const ours = () => host !== null && host.isConnected;
  const post = (message) => {
    if (ours()) send(JSON.stringify({ ...message, token: config.token }));
  };

  const el = (tag, className, text) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  };

  const icon = (name) => {
    const box = el("span", "mark");
    if (!name) return box;
    const svg = document.createElementNS(SVG, "svg");
    svg.setAttribute("viewBox", "0 0 16 16");
    const path = document.createElementNS(SVG, "path");
    path.setAttribute("d", ICONS[name]);
    svg.append(path);
    box.append(svg);
    return box;
  };

  // Only a person's own click counts: never a script's, never one inside a driver action.
  const button = (label, className, onPress, duringActions) => {
    const node = el("button", className, label);
    node.type = "button";
    node.addEventListener("click", (event) => {
      if (!event.isTrusted || (view.window && !duringActions)) return;
      onPress();
    });
    return node;
  };

  const stop = (how) => {
    view = { ...view, state: "stopped", ask: null };
    render(view);
    post({ type: "stop", how });
  };

  const answer = (allow, how) => {
    if (view.state !== "waiting" || !view.ask) return;
    const id = view.ask.id;
    view = { ...view, state: "driving", ask: null };
    render(view);
    post({ type: "answer", id, allow, how });
  };

  const takeOver = (how) => {
    if (view.state !== "driving" && view.state !== "waiting") return;
    view = { ...view, state: "paused", ask: null };
    render(view);
    post({ type: "takeover", how });
  };

  const driving = () => {
    panel.append(el("p", "title", "Claude is driving"));
    const steps = view.plan;
    if (steps.length) {
      panel.append(el("p", "muted", `Step ${view.step + 1} of ${steps.length}`));
      const list = el("ol");
      steps.forEach((text, i) => {
        const kind = i < view.step ? "done" : i === view.step ? "current" : "";
        const item = el("li", kind);
        item.append(icon(kind), el("span", "", text));
        list.append(item);
      });
      panel.append(list);
    }
    panel.append(el("p", "hint", "Click anywhere to take over"));
    const row = el("div", "row");
    row.append(button("Stop", "", () => stop("button"), true));
    panel.append(row);
  };

  const waiting = () => {
    const ask = view.ask;
    panel.append(el("p", "title", "Waiting for you"), el("p", "ask", ask.words));
    const row = el("div", "row");
    row.append(
      button("Allow once", "danger", () => answer(true, "allow"), false),
      button("Don't", "", () => answer(false, "dont"), true),
    );
    const left = el("span", "", `${ask.seconds} s`);
    const foot = el("div", "row split");
    foot.append(el("span", "", "No answer means no"), left);
    panel.append(row, foot);
    let seconds = ask.seconds;
    ticker = setInterval(() => {
      seconds = Math.max(seconds - 1, 0);
      left.textContent = `${seconds} s`;
    }, 1000);
  };

  const paused = () => {
    panel.append(
      el("p", "title", "Paused, you took over"),
      el("p", "muted", "Claude will re-read the page and say what changed. Continue from Claude Code."),
    );
    const row = el("div", "row");
    row.append(button("End run", "", () => stop("end"), true));
    panel.append(row);
  };

  const place = ([x, y], ms) => {
    pointer.style.transition = ms ? `transform ${ms}ms cubic-bezier(0.3, 0, 0.2, 1)` : "none";
    pointer.style.transform = `translate(${x}px, ${y}px)`;
    pointer.hidden = false;
    at = [x, y];
  };

  // Glide from where it was (after a page load: its last place, else the middle); ms it takes.
  const point = ({ x, y, ms }) => {
    if (!pointer) return 0;
    if (!at) {
      place(view.cursor || [innerWidth / 2, innerHeight / 2], 0);
      pointer.getBoundingClientRect(); // commit the start, so the glide runs from it
    }
    const glide = matchMedia("(prefers-reduced-motion: reduce)").matches ? 0 : ms;
    place([x, y], glide);
    return glide;
  };

  const render = (next) => {
    view = next;
    if (!panel) return false;
    if (!at && view.cursor) place(view.cursor, 0);
    // Redraw only what changed: a redraw would drop the user's focus and restart the countdown.
    const shape = JSON.stringify({ ...view, window: false, cursor: null });
    if (shape !== drawn) {
      drawn = shape;
      clearInterval(ticker);
      panel.replaceChildren();
      panel.hidden = view.state === "stopped";
      if (view.state === "driving") driving();
      else if (view.state === "waiting" && view.ask) waiting();
      else if (view.state === "paused") paused();
    }
    if (!host.isConnected) document.documentElement.append(host);
    return host.isConnected;
  };

  const mount = () => {
    // A newer injection into the same document replaces an older one.
    for (const old of document.querySelectorAll("voiceqa-companion")) old.remove();
    host = document.createElement("voiceqa-companion");
    host.setAttribute("aria-hidden", "true");
    const root = host.attachShadow({ mode: "closed" });
    // A constructed stylesheet is not subject to the page's CSP; a style element is.
    try {
      const sheet = new CSSStyleSheet();
      sheet.replaceSync(config.css);
      root.adoptedStyleSheets = [sheet];
    } catch {
      root.append(el("style", "", config.css));
    }
    panel = el("div", "panel");
    panel.addEventListener("click", (event) => event.stopPropagation());
    pointer = el("div", "cursor");
    pointer.hidden = true;
    const svg = document.createElementNS(SVG, "svg");
    svg.setAttribute("viewBox", "-1.5 -1.5 17 25");
    svg.setAttribute("width", "17");
    svg.setAttribute("height", "25");
    const arrow = document.createElementNS(SVG, "path");
    arrow.setAttribute("d", "M0 0V17.2L4 13.4L6.7 19.7L9.5 18.6L6.9 12.4H12.4Z");
    arrow.setAttribute("fill", "#000");
    arrow.setAttribute("stroke", "#fff");
    arrow.setAttribute("stroke-width", "1.4");
    arrow.setAttribute("stroke-linejoin", "round");
    svg.append(arrow);
    pointer.append(svg);
    root.append(panel, pointer);
    document.documentElement.append(host);
    render(view);
    const styled = getComputedStyle(host).position === "fixed";
    post({ type: "ready", styled });
  };

  const outside = (event) => event.isTrusted && !view.window && ours() && event.target !== host;

  // A press on the panel must not reach the page or move focus: an open menu would close on it,
  // and the click the user just allowed would find its target gone.
  for (const kind of ["pointerdown", "mousedown", "focusin"]) {
    addEventListener(kind, (event) => {
      if (!event.isTrusted || !ours() || event.target !== host) return;
      event.stopImmediatePropagation();
      if (kind === "mousedown") event.preventDefault();
    }, true);
  }

  addEventListener("pointerdown", (event) => {
    if (outside(event)) takeOver("click");
  }, true);
  addEventListener("wheel", (event) => {
    if (outside(event)) takeOver("scroll");
  }, { capture: true, passive: true });
  addEventListener("keydown", (event) => {
    if (!event.isTrusted || view.window || !ours()) return;
    if (event.key === "Escape") {
      const now = Date.now();
      const twice = now - lastEscape < 1000;
      lastEscape = twice ? 0 : now;
      if (twice) return stop("escape");
      if (view.state === "waiting") return answer(false, "escape");
      return takeOver("escape");
    }
    if (event.target !== host) takeOver("key");
  }, true);

  globalThis.__voiceqa = {
    render: (next) => render(next),
    point,
    cursor: () => {
      if (!pointer || pointer.hidden || !host.isConnected) return null;
      const r = pointer.getBoundingClientRect();
      return { x: r.left + 1.5, y: r.top + 1.5 };
    },
    hide: (on) => {
      if (!host) return false;
      if (on) host.remove();
      else document.documentElement.append(host);
      return true;
    },
    center: (label) => {
      const found = [...panel.querySelectorAll("button")].find((b) => b.textContent === label);
      if (!found) return null;
      const r = found.getBoundingClientRect();
      return { x: r.left + r.width / 2, y: r.top + r.height / 2 };
    },
    focus: (label) => {
      const found = [...panel.querySelectorAll("button")].find((b) => b.textContent === label);
      if (found) found.focus();
      return Boolean(found);
    },
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", mount, { once: true });
  } else {
    mount();
  }
});
