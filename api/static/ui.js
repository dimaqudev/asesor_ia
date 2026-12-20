// DOM helpers, API client and formats. Everything the model, the documents or a person wrote enters the page as text
// nodes through h(): there is no HTML parsing anywhere in this folder (SPEC-api; a test checks it).

export function h(tag, props = {}, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(props ?? {})) {
    if (v === undefined || v === null || v === false) continue;
    if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "class") el.className = v;
    else if (k === "value" || k === "checked" || k === "disabled") el[k] = v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  el.append(...children.flat(Infinity).filter((c) => c !== null && c !== undefined && c !== false));
  return el;
}

// ------------------------------------------------------------------ API
const KEY = "asesoria.key";

export class ApiError extends Error {
  constructor(status, body) {
    super(body?.message ?? "El servidor no respondió.");
    this.status = status;
    this.code = body?.code;
    this.requestId = body?.request_id;
  }
}

export function takeKeyFromLink() {
  const m = location.hash.match(/^#clave=(.+)$/);
  if (!m) return;
  sessionStorage.setItem(KEY, decodeURIComponent(m[1]));
  history.replaceState(null, "", "/#/chat");
}

async function send(method, path, body) {
  let r;
  try {
    r = await fetch(path, {
      method,
      headers: { "X-API-Key": sessionStorage.getItem(KEY) ?? "", "Content-Type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch {
    throw new ApiError(0, { message: "No hay conexión con el servidor. ¿Sigue corriendo en la terminal?" });
  }
  const data = await r.json().catch(() => null);
  if (!r.ok) throw new ApiError(r.status, data?.error);
  return data;
}

let asking = null;
function askKey() {
  asking ??= new Promise((resolve) => {
    const dialog = document.getElementById("login");
    const error = document.getElementById("login-error");
    const input = document.getElementById("login-key");
    dialog.oncancel = (e) => e.preventDefault();
    document.getElementById("login-form").onsubmit = async (e) => {
      e.preventDefault();
      sessionStorage.setItem(KEY, input.value.trim());
      try {
        await send("GET", "/v1/clients");
      } catch (err) {
        error.textContent = err.message;
        error.hidden = false;
        return;
      }
      dialog.close();
      asking = null;
      resolve();
    };
    dialog.showModal();
  });
  return asking;
}

export async function api(method, path, body) {
  try {
    return await send(method, path, body);
  } catch (e) {
    if (e.status !== 401) throw e;
    await askKey();
    return send(method, path, body);
  }
}

// ------------------------------------------------------------------ formats
const usdFormat = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" });
export const usd = (v) => (v === null || v === undefined ? "sin dato" : usdFormat.format(v));
export const num = (v, d = 4) => new Intl.NumberFormat("en-US", { maximumFractionDigits: d }).format(v);
export const pct = (v) => `${v > 0 ? "+" : ""}${(v * 100).toFixed(1)}%`;
export const cap = (s) => (s ? s[0].toUpperCase() + s.slice(1) : s);
export const day = (iso) => (iso ? iso.slice(0, 10).split("-").reverse().join("/") : "");
export const when = (iso) => new Date(iso).toLocaleString("es-PE", { dateStyle: "short", timeStyle: "short" });
export const LABELS = {
  ninguna: "Ninguna", basica: "Básica", intermedia: "Intermedia", avanzada: "Avanzada",
  salario: "Salario", independiente: "Trabajo independiente", pension: "Pensión", rentas: "Rentas",
};
export const ORDER_STATUS = {
  proposed: "Por confirmar", approved: "Aprobada", submitted: "Enviada", filled: "Ejecutada", accepted: "En curso",
  rejected: "Rechazada", expired: "Vencida", failed: "Falló", canceled: "Cancelada",
};
export const localToday = () => {
  const d = new Date();
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
};

export function profileTag(p) {
  if (!p) return h("span", { class: "tag warn" }, "Sin perfil");
  return h("span", { class: p.current ? "tag" : "tag bad" }, cap(p.profile) + (p.current ? "" : ", vencido"));
}

// ------------------------------------------------------------------ widgets
let toastTimer;
export function toast(message, bad = false) {
  const el = document.getElementById("toast");
  el.textContent = message;
  el.className = bad ? "toast bad" : "toast";
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.hidden = true; }, bad ? 8000 : 3500);
}

export function field(label, control, hint) {
  return h("div", { class: "field" }, h("label", { for: control.id }, label), control, hint && h("small", {}, hint));
}

export function select(id, options, value) {
  return h("select", { id }, options.map(([v, text]) => h("option", { value: v, selected: v === value }, text)));
}

export function table(columns, rows, cls = "stack") {
  return h("div", { class: "scroll" }, h("table", { class: cls },
    h("thead", {}, h("tr", {}, columns.map((c) => h("th", { scope: "col", class: c.num && "num" }, c.label)))),
    h("tbody", {}, rows.map((r) => h("tr", r.go ? { class: "go", onclick: () => { location.hash = r.go; } } : {},
      r.cells.map((cell, i) => h("td", { class: columns[i].num && "num", "data-l": columns[i].label }, cell)))))));
}

/** Submit handler: one request at a time, the error next to the button, the form untouched when it fails. */
export function form(props, submitLabel, save, ...children) {
  const error = h("p", { class: "error", role: "alert", hidden: true });
  const button = h("button", { class: "primary" }, submitLabel);
  const el = h("form", { class: "section", ...props }, ...children, h("div", { class: "actions" }, button, error));
  el.addEventListener("submit", async (e) => {
    e.preventDefault();
    button.disabled = true;
    error.hidden = true;
    try {
      await save();
    } catch (err) {
      error.textContent = err.message;
      error.hidden = false;
    } finally {
      button.disabled = false;
    }
  });
  return el;
}
