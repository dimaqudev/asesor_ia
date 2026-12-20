// Client administration: situation, risk questionnaires, cash and positions. The server derives the profile from the
// score (Perfiles §3) and keeps every questionnaire.
import { LABELS, ORDER_STATUS, api, cap, day, field, form, h, localToday, num, profileTag, select, table, toast, usd,
  when } from "./ui.js";

const val = (id) => document.getElementById(id).value;
const checked = (id) => document.getElementById(id).checked;
const options = (...keys) => keys.map((k) => [k, LABELS[k]]);

export async function clientsView() {
  const clients = await api("GET", "/v1/clients");
  return { el: h("div", { class: "admin" }, h("div", { class: "wrap" },
    h("div", { class: "title" }, h("div", {}, h("h1", {}, "Clientes"),
      h("p", { class: "muted" }, "Su perfil y su cartera deciden qué puede comprar cada uno.")),
    h("button", { class: "primary", onclick: () => { location.hash = "#/clientes/nuevo"; } }, "Nuevo cliente")),
    table([{ label: "Cliente" }, { label: "Perfil" }, { label: "Perfil vence" }, { label: "Horizonte" },
      { label: "Efectivo", num: true }, { label: "Total a costo", num: true }],
    clients.map((c) => ({ go: `#/clientes/${c.client_id}`, cells: [
      h("span", {}, h("a", { href: `#/clientes/${c.client_id}` }, c.alias), h("span", { class: "muted" }, ` ${c.client_id}`)),
      profileTag(c.profile), c.profile ? day(c.profile.expires) : "sin dato", `${num(c.horizon_years)} años`,
      usd(c.cash_usd), usd(c.cost_total_usd)] }))))) };
}

// ------------------------------------------------------------------ shared fields
const situationFields = (c = {}) => h("div", { class: "fields" },
  field("Nombre o alias", h("input", { id: "alias", required: true, maxlength: 80, value: c.alias ?? "" })),
  field("Edad", h("input", { id: "age", type: "number", min: 18, max: 120, step: 1, required: true, value: c.age ?? "" })),
  field("Experiencia", select("experience", options("ninguna", "basica", "intermedia", "avanzada"), c.experience ?? "basica")),
  field("Fuente de ingresos", select("income", options("salario", "independiente", "pension", "rentas"),
    c.income_source ?? "salario")),
  field("Horizonte en años", h("input", { id: "horizon", type: "number", min: 0.1, max: 80, step: "any", required: true,
    value: c.horizon_years ?? "" })),
  h("label", { class: "check" }, h("input", { id: "emergency", type: "checkbox", checked: c.emergency_fund ?? false }),
    "Tiene fondo de emergencia de 3 meses"));

const readSituation = () => ({ alias: val("alias"), age: Number(val("age")), experience: val("experience"),
  income_source: val("income"), horizon_years: Number(val("horizon")), emergency_fund: checked("emergency") });

const questionnaireFields = () => h("div", { class: "fields" },
  field("Puntaje", h("input", { id: "score", type: "number", min: 10, max: 50, step: 1, required: true }),
    "10 a 22 conservador, 23 a 36 moderado, 37 a 50 agresivo"),
  field("Fecha del cuestionario", h("input", { id: "qdate", type: "date", required: true, max: localToday(),
    value: localToday() })),
  h("label", { class: "check" }, h("input", { id: "noloss", type: "checkbox" }), "No tolera ninguna pérdida (conservador)"));

const readQuestionnaire = () => ({ score: Number(val("score")), questionnaire_date: val("qdate"),
  no_loss_tolerance: checked("noloss") });

function portfolioFields(companies, cash, positions) {
  const body = h("tbody");
  const addRow = (p = {}) => {
    const row = h("tr", {},
      h("td", { "data-l": "Activo" }, h("select", { "aria-label": "Activo" }, companies.map((c) =>
        h("option", { value: c.ticker, selected: c.ticker === p.ticker }, c.ticker)))),
      h("td", { "data-l": "Cantidad" }, h("input", { type: "number", min: 0, step: "any", required: true,
        "aria-label": "Cantidad", value: p.qty ?? "" })),
      h("td", { "data-l": "Costo promedio" }, h("input", { type: "number", min: 0, step: "any", required: true,
        "aria-label": "Costo promedio en USD", value: p.avg_cost ?? "" })),
      h("td", { "data-l": "" }, h("button", { type: "button", class: "link", onclick: () => row.remove() }, "Quitar")));
    body.append(row);
  };
  positions.forEach(addRow);
  return {
    el: [h("div", { class: "fields" }, field("Efectivo en USD", h("input", { id: "cash", type: "number", min: 0,
      step: "any", required: true, value: cash }))),
    h("div", { class: "scroll" }, h("table", { class: "stack" }, h("thead", {}, h("tr", {},
      ["Activo", "Cantidad", "Costo promedio USD", ""].map((t) => h("th", { scope: "col" }, t)))), body)),
    h("div", {}, h("button", { type: "button", onclick: () => addRow() }, "Agregar posición"))],
    read: () => ({ cash_usd: Number(val("cash")), positions: [...body.rows].map((r) => {
      const [ticker, qty, cost] = r.querySelectorAll("select, input");
      return { ticker: ticker.value, qty: Number(qty.value), avg_cost: Number(cost.value) };
    }) }),
  };
}

// ------------------------------------------------------------------ pages
export async function newClientView() {
  const companies = await api("GET", "/v1/companies");
  const portfolio = portfolioFields(companies, 0, []);
  const f = form({}, "Crear cliente", async () => {
    const c = await api("POST", "/v1/clients", { ...readSituation(), profile: readQuestionnaire(), ...portfolio.read() });
    toast(`${c.alias} quedó registrado como ${c.client_id}.`);
    location.hash = `#/clientes/${c.client_id}`;
  }, h("h2", {}, "Situación"), situationFields(), h("h2", {}, "Cuestionario de riesgo"), questionnaireFields(),
  h("h2", {}, "Cartera"), portfolio.el);
  return { el: h("div", { class: "admin" }, h("div", { class: "wrap" }, h("div", { class: "title" }, h("div", {},
    h("a", { href: "#/clientes" }, "Clientes"), h("h1", {}, "Nuevo cliente"))), f)) };
}

export async function clientView(id) {
  const path = `/v1/clients/${encodeURIComponent(id)}`;
  const [c, companies] = await Promise.all([api("GET", path), api("GET", "/v1/companies")]);
  const portfolio = portfolioFields(companies, c.cash_usd, c.positions);
  const reload = (message) => { toast(message); dispatchEvent(new HashChangeEvent("hashchange")); };

  const situation = form({}, "Guardar situación", async () => {
    await api("PUT", path, readSituation());
    reload("Situación guardada.");
  }, h("h2", {}, "Situación declarada"), situationFields(c));

  const questionnaire = form({}, "Registrar cuestionario", async () => {
    const r = await api("POST", `${path}/profiles`, readQuestionnaire());
    reload(`Cuestionario registrado: perfil ${r.profile.profile}.`);
  }, h("h2", {}, "Nuevo cuestionario de riesgo"),
  h("p", { class: "muted" }, "El puntaje decide el perfil. Los cuestionarios anteriores se conservan."),
  questionnaireFields());
  questionnaire.append(table([{ label: "Versión" }, { label: "Fecha" }, { label: "Puntaje", num: true }, { label: "Perfil" }],
    c.profiles.map((p) => ({ cells: [String(p.version), day(p.questionnaire_date), String(p.score), cap(p.profile)] }))));

  const holdings = form({}, "Guardar cartera", async () => {
    await api("PUT", `${path}/portfolio`, { ...portfolio.read(), version: c.portfolio_version });
    reload("Cartera guardada.");
  }, h("h2", {}, "Cartera"), portfolio.el);

  return { el: h("div", { class: "admin" }, h("div", { class: "wrap" },
    h("div", { class: "title" }, h("div", {}, h("a", { href: "#/clientes" }, "Clientes"), h("h1", {}, c.alias),
      h("p", {}, profileTag(c.profile), ` ${c.client_id}, ${c.profile ? `perfil ${c.profile.current ? "vigente hasta el"
        : "vencido desde el"} ${day(c.profile.expires)}` : "sin cuestionario"}`)),
    h("button", { class: "primary", onclick: () => { sessionStorage.setItem("asesoria.client", c.client_id);
      location.hash = "#/chat"; } }, "Conversar")),
    h("div", { class: "two" }, situation, questionnaire), holdings,
    h("section", { class: "section" }, h("h2", {}, "Órdenes"), c.orders.length
      ? table([{ label: "Fecha" }, { label: "Orden" }, { label: "Monto estimado", num: true }, { label: "Estado" }],
        c.orders.map((o) => ({ cells: [when(o.created_at), `Compra de ${num(o.qty)} ${o.ticker}`, usd(o.est_amount),
          h("span", {}, ORDER_STATUS[o.status] ?? o.status, o.error && h("span", { class: "muted small" }, ` ${o.error}`))] })))
      : h("p", { class: "muted" }, "Todavía no tiene órdenes.")))) };
}
