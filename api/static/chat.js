// Conversation with the advisor for one client. An order is confirmed only with the buttons of its card, which call
// their own route: nothing typed in the chat confirms anything (Límites §5).
import { markdown } from "./markdown.js";
import { ORDER_STATUS, api, cap, day, h, num, profileTag, toast, usd, when } from "./ui.js";

const LAST_CLIENT = "asesoria.client";
const IDEAS = [
  "¿Cuáles son los principales riesgos de NVIDIA según su 10-K?",
  "¿MSFT es idónea para mi perfil y hasta qué monto podría comprar?",
  "¿Qué dice la política interna sobre el monto máximo por orden?",
  "Compra 5 acciones de MSFT",
];
const CHECK = { pass: ["Cumple", "tag"], warn: ["Atención", "tag warn"], fail: ["No cumple", "tag bad"],
  review: ["Revisión", "tag warn"], not_evaluated: ["Sin evaluar", "tag warn"] };
const MARKET = { ask: "precio de venta", last_close: "último cierre" };

function describe(c) {
  if (c.id[0] === "S") return [c.title, c.section, c.period_end && `periodo al ${day(c.period_end)}`];
  if (c.id[0] === "F") return [c.form, c.fiscal_year && `${c.fiscal_period ?? ""} ${c.fiscal_year}`, c.quote ?? c.concept];
  if (c.id[0] === "M") return [c.ticker, c.price && usd(c.price), MARKET[c.source] ?? "histórico de precios",
    (c.as_of ?? c.to) && day(c.as_of ?? c.to)];
  return [c.label, c.quote && `“${c.quote}”`];
}

const safeUrl = (u) => (/^https:\/\//.test(u ?? "") ? u : null);

function toolSteps(traceId) {
  const box = h("div");
  return h("details", { ontoggle: async (e) => {
    if (!e.target.open || box.childNodes.length) return;
    box.append(h("p", { class: "muted small" }, "Cargando…"));
    try {
      const t = await api("GET", `/v1/traces/${traceId}`);
      box.replaceChildren(t.tools.length ? h("ol", { class: "steps" }, t.tools.map((s) => h("li", {},
        h("strong", {}, s.tool), ` ${s.ms ?? 0} ms`, s.error && h("span", { class: "error" }, ` ${s.error}`),
        h("pre", {}, JSON.stringify(s.args)), s.result && h("pre", {}, s.result + (s.truncated ? "…" : "")))))
        : h("p", { class: "muted small" }, "Respondió sin usar herramientas."),
      h("p", { class: "muted small" },
        `${t.model ?? "modelo sin dato"}, ${num((t.ms ?? 0) / 1000, 1)} s, ${num(t.input_tokens ?? 0)} tokens de `
        + `entrada y ${num(t.output_tokens ?? 0)} de salida`));
    } catch (err) {
      box.replaceChildren(h("p", { class: "error small" }, err.message));
    }
  } }, h("summary", {}, "Cómo llegó a la respuesta"), box);
}

function reply(t) {
  const items = new Map();
  const sources = h("details", {}, h("summary", {}, `Fuentes (${t.citations.length})`),
    h("ul", { class: "sources" }, t.citations.map((c) => {
      const url = safeUrl(c.url);
      const li = h("li", {}, h("b", {}, c.id), h("span", {}, describe(c).filter(Boolean).join(", "),
        url && [" ", h("a", { href: url, target: "_blank", rel: "noopener noreferrer" }, "Abrir documento")]));
      items.set(c.id, li);
      return li;
    })));
  const onCite = (id) => {
    const li = items.get(id);
    if (!li) return;
    sources.open = true;
    for (const x of items.values()) x.classList.toggle("hit", x === li);
    li.scrollIntoView({ block: "nearest" });
  };
  return h("article", { class: "reply" }, markdown(t.reply, onCite),
    t.degraded?.includes("market") && h("p", { class: "notice small" },
      "Faltaron datos de mercado: parte del análisis usa costos promedio."),
    h("div", {}, t.citations.length > 0 && sources, toolSteps(t.trace_id)));
}

function orderResult(o) {
  const ok = o.status === "filled" || o.status === "accepted";
  return h("div", { class: "order done" }, h("div", { class: "head" },
    h("h3", {}, `${num(o.qty ?? 0)} ${o.symbol ?? ""}`),
    h("span", { class: ok ? "tag" : o.uncertain ? "tag warn" : "tag bad" },
      o.uncertain ? "Estado incierto" : ORDER_STATUS[o.status] ?? o.status)),
  h("p", { class: "small" }, [o.filled_avg_price && `Precio ${usd(o.filled_avg_price)}.`,
    o.simulated && "Orden simulada: no llegó a ningún bróker.",
    o.uncertain && "La orden se envió y Alpaca no confirmó. No la repitas hasta verificarla.", o.error]
    .filter(Boolean).join(" ")));
}

export async function chatView(sessionId) {
  const clients = await api("GET", "/v1/clients");
  if (!clients.length) {
    return { el: h("div", { class: "admin" }, h("div", { class: "wrap" }, h("h1", {}, "Todavía no hay clientes"),
      h("p", {}, h("a", { href: "#/clientes/nuevo" }, "Crea el primero"), " para empezar a conversar."))) };
  }
  const saved = sessionId ? await api("GET", `/v1/sessions/${encodeURIComponent(sessionId)}`) : null;
  const known = (id) => clients.some((c) => c.client_id === id) && id;
  const clientId = saved?.client_id ?? (known(sessionStorage.getItem(LAST_CLIENT)) || known("C002") || clients[0].client_id);
  sessionStorage.setItem(LAST_CLIENT, clientId);
  let session = saved?.session_id ?? null;
  let busy = false;
  let waiting = false;               // an order card is on screen: the message box is locked
  let timer = null;
  let closed = false;

  const log = h("div", { class: "log", role: "log", "aria-label": "Conversación" });
  const picker = h("select", { id: "client", onchange: (e) => {
    sessionStorage.setItem(LAST_CLIENT, e.target.value);
    if (location.hash === "#/chat") dispatchEvent(new HashChangeEvent("hashchange"));
    else location.hash = "#/chat";
  } }, clients.map((c) => h("option", { value: c.client_id, selected: c.client_id === clientId },
    `${c.client_id}, ${c.alias}`)));
  const input = h("textarea", { id: "message", rows: 1, maxlength: 4000, "aria-label": "Mensaje",
    placeholder: "Escribe tu pregunta",
    oninput: () => { input.style.height = "auto"; input.style.height = `${input.scrollHeight + 2}px`; },
    onkeydown: (e) => {
      if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); send(); }
    } });
  const submit = h("button", { class: "primary" }, "Enviar");
  const hint = h("p", { class: "muted small", hidden: true }, "Confirma o rechaza la orden para seguir conversando.");
  const convs = h("ul", { class: "convs" });
  const side = h("aside", { class: "side client", "aria-label": "Cliente" });

  const lock = () => {
    input.disabled = busy || waiting;
    submit.disabled = busy || waiting;
    hint.hidden = !waiting;
  };
  const add = (...nodes) => {
    log.querySelector(".empty")?.remove();
    log.append(...nodes);
    nodes.at(-1)?.scrollIntoView({ block: nodes.at(-1).offsetHeight > log.clientHeight ? "start" : "nearest" });
  };
  const failure = (message) => h("div", { class: "reply failed", role: "alert" }, h("p", {}, message));

  async function refreshSides() {
    const [list, c] = await Promise.all([api("GET", `/v1/sessions?client_id=${encodeURIComponent(clientId)}`),
      api("GET", `/v1/clients/${encodeURIComponent(clientId)}`)]);
    if (closed) return;
    convs.replaceChildren(...list.map((s) => h("li", {}, h("button", {
      "aria-current": s.session_id === session && "true", onclick: () => { location.hash = `#/chat/${s.session_id}`; },
    }, h("span", {}, s.title), h("span", { class: "muted small" }, when(s.last_ts))))));
    if (!list.length) convs.append(h("li", { class: "muted small none" }, "Aquí quedarán tus conversaciones."));
    side.replaceChildren(h("h2", {}, c.alias), h("p", {}, profileTag(c.profile)),
      h("dl", { class: "facts" },
        h("dt", {}, "Horizonte"), h("dd", {}, `${num(c.horizon_years)} años`),
        h("dt", {}, "Perfil vence"), h("dd", {}, c.profile ? day(c.profile.expires) : "sin dato"),
        h("dt", {}, "Efectivo"), h("dd", {}, usd(c.cash_usd)),
        h("dt", {}, "Total a costo"), h("dd", {}, usd(c.cost_total_usd))),
      h("h2", {}, "Cartera"),
      h("div", { class: "holdings" }, c.positions.length ? c.positions.map((p) => h("div", { class: "holding" }, h("strong", {}, p.ticker),
        h("span", { class: "num" }, usd(p.cost_usd)),
        h("span", { class: "muted" }, `${num(p.qty)} a ${usd(p.avg_cost)}`))) : h("p", { class: "muted" }, "Sin posiciones.")),
      h("a", { href: `#/clientes/${c.client_id}` }, "Editar cliente"));
  }

  function orderCard(p) {
    waiting = true;
    const clock = h("span", { class: "clock" });
    const error = h("p", { class: "error", role: "alert", hidden: true });
    const yes = h("button", { class: "primary", onclick: () => decide(true) }, "Confirmar compra");
    const no = h("button", { onclick: () => decide(false) }, "Rechazar");
    const actions = h("div", { class: "actions" }, yes, no, error);
    const card = h("section", { class: "order", "aria-label": "Orden por confirmar" },
      h("div", { class: "head" }, h("h2", {}, `Comprar ${num(p.qty)} ${p.symbol}`), clock),
      h("dl", { class: "facts" },
        h("dt", {}, "Monto aproximado"), h("dd", {}, usd(p.est_amount)),
        h("dt", {}, p.type === "limit" ? "Precio límite" : "Precio estimado"), h("dd", {}, usd(p.limit_price ?? p.est_price)),
        h("dt", {}, "Tipo"), h("dd", {}, p.type === "limit" ? "Límite" : "A mercado")),
      h("details", {}, h("summary", {}, `Reglas evaluadas (${p.checks.length})`),
        h("ul", { class: "checks" }, p.checks.map((c) => {
          const [text, cls] = CHECK[c.status] ?? [c.status, "tag plain"];
          return h("li", {}, h("span", { class: cls }, text), h("span", {}, c.detail));
        }))),
      actions);

    const finish = (label) => {
      clearInterval(timer);
      waiting = false;
      card.classList.add("done");
      clock.textContent = label;
      actions.remove();
      lock();
    };
    const tick = () => {
      const left = Math.max(0, Math.floor((Date.parse(p.expires_at) - Date.now()) / 1000));
      clock.textContent = `Vence en ${Math.floor(left / 60)}:${String(left % 60).padStart(2, "0")}`;
      if (!left && !busy) finish("Venció sin confirmar");
    };
    async function decide(approved) {
      if (busy) return;
      busy = true;
      yes.disabled = no.disabled = true;
      error.hidden = true;
      (approved ? yes : no).textContent = approved ? "Enviando…" : "Rechazando…";
      lock();
      try {
        const r = await api("POST", `/v1/approvals/${encodeURIComponent(p.request_id)}`, { session_id: session, approved });
        busy = false;
        finish(approved ? "Confirmada" : "Rechazada");
        show(r);
      } catch (e) {
        busy = false;
        if (e.status === 410 || e.code === "already_decided" || e.status === 404) {
          finish(e.status === 410 ? "Venció sin confirmar" : "Ya resuelta");
          add(failure(e.message));
        } else if (e.status === 0 || e.status >= 500) {
          // the decision may have gone through: never offer to confirm again blindly
          finish("Sin respuesta");
          add(failure(`${e.message} Revisa la orden en la ficha del cliente antes de pedirla otra vez.`));
        } else {
          yes.disabled = no.disabled = false;
          yes.textContent = "Confirmar compra";
          no.textContent = "Rechazar";
          error.textContent = e.message;
          error.hidden = false;
        }
      }
      lock();
      refreshSides().catch(() => {});
    }
    clearInterval(timer);
    timer = setInterval(tick, 1000);
    tick();
    lock();
    return card;
  }

  function show(r) {
    if (closed) return;
    const nodes = [r.kind === "error" ? failure(r.reply) : reply(r)];
    if (r.order) nodes.push(orderResult(r.order));
    if (r.pending) nodes.push(orderCard(r.pending));
    add(...nodes);
  }

  async function send(text = input.value.trim()) {
    if (!text || busy || waiting) return;
    busy = true;
    lock();
    const thinking = h("p", { class: "muted thinking" }, "Consultando fuentes y reglas");
    const mine = h("div", { class: "me" }, text);
    add(mine, thinking);
    input.value = "";
    input.style.height = "auto";
    try {
      session ??= (await api("POST", "/v1/sessions", { client_id: clientId })).session_id;
      const r = await api("POST", "/v1/chat", { session_id: session, message: text });
      thinking.remove();
      show(r);
      if (!closed) history.replaceState(null, "", `#/chat/${session}`);      // a reload returns here
    } catch (e) {
      thinking.remove();
      if (closed) return;
      add(failure(e.message));
      input.value = text;                                         // nothing is lost: send it again
    } finally {
      busy = false;
      lock();
      if (!closed) { input.focus(); refreshSides().catch((e) => toast(e.message, true)); }
    }
  }

  const el = h("div", { class: "chat" },
    h("aside", { class: "side list", "aria-label": "Conversaciones" },
      h("div", { class: "pick field" }, h("div", { class: "field" }, h("label", { for: "client" }, "Cliente"), picker),
        h("button", { onclick: () => {
          if (location.hash === "#/chat") dispatchEvent(new HashChangeEvent("hashchange")); else location.hash = "#/chat";
        } }, "Nueva conversación")),
      h("div", { class: "history" }, h("h2", {}, "Conversaciones"), convs)),
    h("div", { class: "talk" }, log,
      h("form", { class: "composer", onsubmit: (e) => { e.preventDefault(); send(); } }, hint, input, submit)),
    side);

  if (saved?.turns.length) {
    for (const t of saved.turns) {
      const decision = t.message.match(/^\[confirmación .+: (aprobada|rechazada)\]$/);
      log.append(decision ? h("p", { class: "event" }, `Orden ${decision[1]} por ti`) : h("div", { class: "me" }, t.message),
        t.kind === "error" ? failure(t.reply) : reply(t));
    }
  } else {
    log.append(h("div", { class: "empty" }, h("div", {}, h("h1", {}, "¿Qué quieres revisar?"),
      h("p", { class: "muted" }, `Respondo con fuentes citadas y según el perfil de ${clients.find((c) =>
        c.client_id === clientId).alias}.`)),
    h("div", { class: "ideas" }, IDEAS.map((t) => h("button", { type: "button", onclick: () => send(t) }, cap(t))))));
  }
  if (saved?.pending) log.append(orderCard(saved.pending));
  await refreshSides();
  return { el, ready: () => { log.scrollTop = saved ? log.scrollHeight : 0; if (!input.disabled) input.focus(); },
    close: () => { closed = true; clearInterval(timer); } };
}
