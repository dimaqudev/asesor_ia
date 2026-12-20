// Entry point: access key, header status and hash routes (#/chat, #/clientes/C002, #/empresas/NVDA).
import { chatView } from "./chat.js";
import { clientView, clientsView, newClientView } from "./clients.js";
import { companiesView, companyView } from "./companies.js";
import { api, h, takeKeyFromLink } from "./ui.js";

const main = document.getElementById("main");
let cleanup = null;
let current = 0;

function pick(section, id) {
  if (section === "clientes") return id === "nuevo" ? newClientView() : id ? clientView(id) : clientsView();
  if (section === "empresas") return id ? companyView(id) : companiesView();
  return chatView(id);
}

async function route() {
  if (location.hash.startsWith("#clave=")) takeKeyFromLink();
  const [, section = "chat", id] = location.hash.split("/").map(decodeURIComponent);
  const mine = ++current;
  for (const a of document.querySelectorAll("[data-nav]")) {
    if (a.dataset.nav === section) a.setAttribute("aria-current", "page");
    else a.removeAttribute("aria-current");
  }
  let view;
  try {
    view = await pick(section, id);
  } catch (e) {
    view = { el: h("div", { class: "admin" }, h("div", { class: "wrap" }, h("h1", {}, "No se pudo abrir"),
      h("p", { class: "error" }, e.message),
      h("div", { class: "actions" }, h("button", { onclick: route }, "Reintentar")))) };
  }
  if (mine !== current) { view.close?.(); return; }          // the person already went elsewhere
  cleanup?.();
  cleanup = view.close ?? null;
  main.replaceChildren(view.el);
  view.ready?.();
}

async function status() {
  const el = document.getElementById("mode");
  try {
    const s = await api("GET", "/health");
    const market = { simulado: "Precios simulados", alpaca: "Precios de Alpaca", no_disponible: "Sin datos de mercado" };
    const orders = s.market === "no_disponible" ? "órdenes deshabilitadas"
      : s.order_mode === "dry_run" ? "órdenes simuladas" : "órdenes en paper trading";
    el.textContent = `${market[s.market]}, ${orders}${s.knowledge_db ? "" : ", base de empresas sin construir"}`;
  } catch (e) {
    el.textContent = e.message;
  }
}

takeKeyFromLink();
addEventListener("hashchange", route);
status();
route();
