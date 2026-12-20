// Catalog administration. Figures, risks and documents come from the filings and are read-only; only the
// classification the policy engine uses (sector, risk level) can be edited.
import { api, day, field, form, h, num, pct, select, table, toast } from "./ui.js";

const level = (n) => h("span", { class: n === 5 ? "tag bad" : n === 4 ? "tag warn" : "tag" }, `Nivel ${n}`);

function amount(row) {
  if (row.unit === "ratio") return `${(row.value * 100).toFixed(1)}%`;
  const currency = row.currency ?? "";
  if (row.unit.endsWith("/shares")) return `${currency} ${num(row.value, 2)}`;
  return `${currency} ${num(row.value / 1e6, 0)} M`;
}

const list = (companies) => table(
  [{ label: "Activo" }, { label: "Sector" }, { label: "Industria" }, { label: "Riesgo" }],
  companies.map((c) => ({ go: `#/empresas/${c.ticker}`, cells: [
    h("span", {}, h("a", { href: `#/empresas/${c.ticker}` }, c.ticker), ` ${c.name}`), c.sector, c.industry,
    level(c.risk_level)] })));

export async function companiesView() {
  const all = await api("GET", "/v1/companies");
  return { el: h("div", { class: "admin" }, h("div", { class: "wrap" },
    h("div", { class: "title" }, h("div", {}, h("h1", {}, "Empresas y fondos"),
      h("p", { class: "muted" }, "Los activos que el asesor conoce. Sumar uno nuevo requiere cargar sus documentos."))),
    h("section", { class: "section" }, h("h2", {}, "Empresas"), list(all.filter((c) => c.asset_type === "stock"))),
    h("section", { class: "section" }, h("h2", {}, "Fondos cotizados (ETF)"), list(all.filter((c) => c.asset_type === "etf"))))) };
}

function figures(t, title) {
  return t && h("section", { class: "section" }, h("h2", {}, title),
    table([{ label: "Cifra" }, { label: "Periodo" }, { label: "Valor", num: true }, { label: "Variación anual", num: true }],
      t.rows.map((r) => ({ cells: [r.label + (r.estimated ? " (estimado)" : ""),
        r.fiscal_period === "FY" ? `Año fiscal ${r.fiscal_year}` : `${r.fiscal_period} ${r.fiscal_year}`,
        amount(r), r.yoy === null ? "sin dato" : pct(r.yoy)] }))));
}

export async function companyView(ticker) {
  const path = `/v1/companies/${encodeURIComponent(ticker)}`;
  const [{ company: c, ficha, risks }, all] = await Promise.all([api("GET", path), api("GET", "/v1/companies")]);
  const sectors = [...new Set(all.map((x) => x.sector))].sort().map((s) => [s, s]);
  const basis = h("textarea", { id: "basis", rows: 3, required: true, maxlength: 400, value: c.risk_basis });
  const levels = select("level", [1, 2, 3, 4, 5].map((n) => [String(n), `Nivel ${n}`]), String(c.risk_level));

  const edit = form({}, "Guardar clasificación", async () => {
    const risk = Number(levels.value);
    if (risk !== c.risk_level && basis.value.trim() === c.risk_basis) {
      basis.focus();
      throw new Error("Cambiaste el nivel de riesgo: actualiza también su sustento.");
    }
    await api("PUT", path, { sector: document.getElementById("sector").value,
      industry: document.getElementById("industry").value, risk_level: risk, risk_basis: basis.value });
    toast(`Clasificación de ${c.ticker} guardada.`);
    dispatchEvent(new HashChangeEvent("hashchange"));
  }, h("h2", {}, "Clasificación"),
  h("p", { class: "muted" }, "Cambia qué clientes pueden comprar este activo, también en conversaciones abiertas."),
  h("div", { class: "fields" }, field("Sector", select("sector", sectors, c.sector)),
    field("Industria", h("input", { id: "industry", required: true, maxlength: 80, value: c.industry ?? "" })),
    field("Nivel de riesgo", levels)),
  field("Sustento del nivel", basis, "Cita la sección de la Política de Perfiles de Riesgo que lo justifica."));

  return { el: h("div", { class: "admin" }, h("div", { class: "wrap" },
    h("div", { class: "title" }, h("div", {}, h("a", { href: "#/empresas" }, "Empresas y fondos"), h("h1", {}, c.name),
      h("p", {}, level(c.risk_level), ` ${[c.ticker, c.exchange].filter(Boolean).join(", ")}`))),
    ficha?.stale && h("p", { class: "notice" }, "Hay un informe más reciente que estas cifras; el asesor lo consulta "
      + "directamente en el documento."),
    edit,
    (ficha?.anual || ficha?.trimestral) && h("div", { class: "two" }, figures(ficha.anual, "Último año"),
      figures(ficha.trimestral, "Último trimestre")),
    ficha?.latest_docs.length > 0 && h("section", { class: "section" }, h("h2", {}, "Documentos vigentes"),
      table([{ label: "Documento" }, { label: "Periodo" }, { label: "Presentado" }], ficha.latest_docs.map((d) => ({ cells: [
        /^https:\/\//.test(d.url ?? "") ? h("a", { href: d.url, target: "_blank", rel: "noopener noreferrer" },
          d.title ?? d.doc_id) : d.title ?? d.doc_id,
        day(d.period_end) || "sin dato", day(d.filing_date) || "sin dato"] })))),
    risks.length > 0 && h("section", { class: "section" }, h("h2", {}, `Factores de riesgo (${risks.length})`),
      h("ol", { class: "risks" }, risks.map((r) => h("li", {}, r.title, r.status === "new"
        && h("span", { class: "tag warn" }, "Nuevo o reformulado"))))),
    !ficha && h("p", { class: "notice" }, "La base de empresas no está construida: ejecuta uv run python -m knowledge.build."))) };
}
