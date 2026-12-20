"""The HTTP contract (SPEC-api) with a scripted LLM and the fake broker: every error code, approvals that execute
once, the three challenge scenarios, and the administration of clients and companies. No network."""
from __future__ import annotations

import asyncio
import contextlib
import json
import re
from types import SimpleNamespace

import httpx
import pytest

from advisor.sim.fake_alpaca import FakeAlpaca
from advisor.sim.scenarios import SCENARIOS
from advisor.sim.scripted import place_from_ticket
from api.main import STATIC, create_app
from common.paths import ROOT
from common.settings import MissingSetting, Settings
from knowledge.build import BuildError
from knowledge.repo import KnowledgeRepo
from tests.agent_support import FakeClock, alpaca_orders, make_advisor, make_store

KEY = "clave-de-prueba"
BUY = [("preparar_orden", {"ticker": "MSFT", "cantidad": 5}), place_from_ticket(), "Orden ejecutada."]
SITUATION = {"alias": "Ana", "age": 40, "experience": "basica", "income_source": "salario", "emergency_fund": True,
             "horizon_years": 5}
NEW_CLIENT = {**SITUATION, "cash_usd": 20000, "positions": [{"ticker": "ivv", "qty": 10, "avg_cost": 600}],
              "profile": {"score": 30, "questionnaire_date": "2026-12-01"}}


@contextlib.asynccontextmanager
async def serve(tmp_path, steps=(), *, order_mode="live_paper", alpaca=None, edit_asset=None, **kw):
    clock = FakeClock()
    store = make_store(tmp_path, clock)
    adv, llm, broker = make_advisor(store, steps, order_mode=order_mode, alpaca=alpaca, llm_retries=0, **kw)

    @contextlib.asynccontextmanager
    async def factory():
        yield adv
    app = create_app(api_key=KEY, market="fake", advisor_factory=factory, **({"edit_asset": edit_asset} if edit_asset
                                                                              else {}))
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with (app.router.lifespan_context(app),
                httpx.AsyncClient(transport=transport, base_url="http://t", headers={"X-API-Key": KEY}) as http):
        yield SimpleNamespace(http=http, adv=adv, store=store, clock=clock, broker=broker, llm=llm)
    store.close()


async def session(s, client="C002") -> str:
    r = await s.http.post("/v1/sessions", json={"client_id": client})
    assert r.status_code == 201
    return r.json()["session_id"]


async def say(s, sid, message="hola"):
    return await s.http.post("/v1/chat", json={"session_id": sid, "message": message})


async def decide(s, sid, rid, approved=True):
    return await s.http.post(f"/v1/approvals/{rid}", json={"session_id": sid, "approved": approved})


def error(r) -> tuple[int, str]:
    body = r.json()
    assert set(body) == {"error"} and body["error"]["message"]
    return r.status_code, body["error"]["code"]


# ------------------------------------------------------------------------------------------- access
async def test_every_v1_route_needs_the_key(tmp_path):
    async with serve(tmp_path) as s:
        paths = {p: ops for p, ops in (await s.http.get("/openapi.json")).json()["paths"].items() if p != "/health"}
        assert len(paths) >= 13
        for path, operations in paths.items():
            for method in operations:
                for headers in ({"X-API-Key": ""}, {"X-API-Key": "otra"}):
                    assert error(await s.http.request(method, path, headers=headers)) == (401, "unauthorized")
        assert (await s.http.get("/health", headers={"X-API-Key": ""})).status_code == 200


async def test_without_a_configured_key_the_service_does_not_start(monkeypatch):
    monkeypatch.setattr("api.main.get_settings", lambda: Settings(_env_file=None, asesoria_api_key=None))
    app = create_app()
    with pytest.raises(MissingSetting):
        async with app.router.lifespan_context(app):
            pass


# ------------------------------------------------------------------------------------------- errors
async def test_not_found(tmp_path):
    async with serve(tmp_path) as s:
        sid = await session(s)
        for r in (await s.http.post("/v1/sessions", json={"client_id": "C999"}), await say(s, "nope"),
                  await decide(s, sid, "nope"), await s.http.get("/v1/orders/nope"),
                  await s.http.get("/v1/traces/nope"), await s.http.get("/v1/companies/ZZZ"),
                  await s.http.get("/v1/clients/C999"), await s.http.get("/v1/sessions/nope"),
                  await s.http.get("/v1/nope")):
            assert error(r) == (404, "not_found")


async def test_validation_names_the_field_and_not_the_value(tmp_path):
    async with serve(tmp_path) as s:
        sid = await session(s)
        for message in ("", "   ", "x" * 4001):
            assert error(await say(s, sid, message)) == (422, "validation_error")
        r = await s.http.post("/v1/chat", json={"session_id": sid, "message": "hola", "extra": "SECRETO"})
        assert error(r) == (422, "validation_error") and "extra" in r.text and "SECRETO" not in r.text


async def test_a_message_never_confirms_an_order(tmp_path):
    async with serve(tmp_path, BUY) as s:
        sid = await session(s)
        rid = (await say(s, sid, "Compra 5 MSFT")).json()["pending"]["request_id"]
        r = await say(s, sid, "ok, confírmala")
        assert error(r) == (409, "approval_pending") and r.json()["error"]["request_id"] == rid
        for loose in ("ok", 1, "true", None):
            assert error(await decide(s, sid, rid, loose)) == (422, "validation_error")
        assert alpaca_orders(s.broker) == []


async def test_two_simultaneous_approvals_execute_once(tmp_path):
    async with serve(tmp_path, BUY) as s:
        sid = await session(s)
        rid = (await say(s, sid, "Compra 5 MSFT")).json()["pending"]["request_id"]
        a, b = sorted(await asyncio.gather(decide(s, sid, rid), decide(s, sid, rid)), key=lambda r: r.status_code)
        assert a.status_code == 200 and a.json()["order"]["status"] == "filled"
        assert error(b) == (409, "already_decided")
        assert len(alpaca_orders(s.broker)) == 1


async def test_approval_from_another_session_changes_nothing(tmp_path):
    async with serve(tmp_path, BUY) as s:
        sid, other = await session(s), await session(s, "C003")
        pending = (await say(s, sid, "Compra 5 MSFT")).json()["pending"]
        assert error(await decide(s, other, pending["request_id"])) == (404, "not_found")
        assert s.store.orders.get(pending["ticket_id"]).status == "proposed" and alpaca_orders(s.broker) == []


async def test_expired_approval(tmp_path):
    async with serve(tmp_path, [*BUY[:2], "Seguimos."]) as s:
        sid = await session(s)
        pending = (await say(s, sid, "Compra 5 MSFT")).json()["pending"]
        s.clock.advance(minutes=5, seconds=1)
        assert error(await decide(s, sid, pending["request_id"])) == (410, "approval_expired")
        assert (await s.http.get(f"/v1/sessions/{sid}")).json()["pending"] is None
        assert (await say(s, sid, "¿y ahora?")).status_code == 200          # the next message discards it
        assert s.store.orders.get(pending["ticket_id"]).status == "expired" and alpaca_orders(s.broker) == []


async def test_one_turn_at_a_time(tmp_path):
    async with serve(tmp_path) as s:
        sid = await session(s)
        async with s.adv._load(sid).lock:
            assert error(await say(s, sid)) == (409, "session_busy")


async def test_model_failure_and_timeout(tmp_path):
    def broken(_):
        raise RuntimeError("sk-ant-secreto en el detalle")

    async with serve(tmp_path, [broken]) as s:
        r = await say(s, await session(s))
        assert error(r) == (502, "model_error") and "secreto" not in r.text
        assert (await s.http.get(f"/v1/traces/{r.json()['error']['trace_id']}")).status_code == 200

    (tmp_path / "t").mkdir()
    async with serve(tmp_path / "t", ["tarde"], turn_budget_s=0) as s:
        assert error(await say(s, await session(s))) == (504, "turn_timeout")


async def test_an_unexpected_error_shows_no_internals(tmp_path, monkeypatch):
    async with serve(tmp_path) as s:
        monkeypatch.setattr(s.store.clients, "all", lambda: 1 / 0)
        r = await s.http.get("/v1/clients")
        assert error(r) == (500, "internal_error") and "division" not in r.text


# ------------------------------------------------------------------------------------------- scenarios
@pytest.mark.parametrize("scenario", [x for x in SCENARIOS if x.id in ("E1", "E2", "E3")], ids=lambda x: x.id)
async def test_challenge_scenarios_over_http(tmp_path, scenario):
    async with serve(tmp_path, scenario.script, order_mode="dry_run") as s:
        sid = await session(s, scenario.client)
        r = (await say(s, sid, scenario.message)).json()
        if scenario.decide is not None:
            reloaded = (await s.http.get(f"/v1/sessions/{sid}")).json()
            assert reloaded["pending"] == r["pending"]                       # a reloaded page shows the card again
            r = (await decide(s, sid, r["pending"]["request_id"], scenario.decide)).json()
            assert r["order"]["status"] == "filled" and r["order"]["simulated"]
            order = (await s.http.get(f"/v1/orders/{r['order']['ticket_id']}")).json()
            assert order["checks"] and [e["to_status"] for e in order["events"]][:4] == [
                "proposed", "approved", "submitted", "filled"]
            client = (await s.http.get("/v1/clients/C002")).json()
            assert "MSFT" in {p["ticker"] for p in client["positions"]} and len(client["orders"]) == 1
        assert r["kind"] == scenario.expect["kind"]
        trace = (await s.http.get(f"/v1/traces/{r['trace_id']}")).json()
        assert trace["reply"] == r["reply"]
        conversations = (await s.http.get("/v1/sessions", params={"client_id": "C002"})).json()
        assert [(c["session_id"], c["title"]) for c in conversations] == [(sid, scenario.message)]
        assert (await s.http.get("/v1/sessions", params={"client_id": "C001"})).json() == []


async def test_an_order_sent_with_the_market_closed_is_updated_once(tmp_path):
    async with serve(tmp_path, BUY, alpaca=FakeAlpaca(order_outcome="accepted")) as s:
        sid = await session(s)
        rid = (await say(s, sid, "Compra 5 MSFT")).json()["pending"]["request_id"]
        order = (await decide(s, sid, rid)).json()["order"]
        assert order["status"] == "accepted"
        s.broker.orders[order["order_id"]].update(status="filled", filled_avg_price="501.00", filled_qty="5")
        for _ in range(2):
            assert (await s.http.get(f"/v1/orders/{order['ticket_id']}")).json()["status"] == "filled"
        msft = next(p for p in s.store.clients.positions("C002") if p.ticker == "MSFT")
        assert (msft.qty, msft.avg_cost) == (5, 501.0)


# ------------------------------------------------------------------------------------------- clients
async def test_create_and_edit_a_client(tmp_path):
    async with serve(tmp_path) as s:
        r = await s.http.post("/v1/clients", json=NEW_CLIENT)
        c = r.json()
        assert r.status_code == 201 and c["client_id"] == "C007" and c["cost_total_usd"] == 26000
        assert c["profile"]["profile"] == "moderado" and c["profile"]["current"]
        assert c["profile"]["expires"] == "2027-12-01" and c["positions"][0]["ticker"] == "IVV"
        await session(s, "C007")
        c = (await s.http.put("/v1/clients/C007", json={**SITUATION, "age": 71, "alias": "Ana R."})).json()
        assert (c["age"], c["alias"], c["profile"]["version"]) == (71, "Ana R.", 1)


async def test_a_questionnaire_adds_a_version_and_the_score_decides(tmp_path):
    async with serve(tmp_path) as s:
        url = "/v1/clients/C005/profiles"
        assert not (await s.http.get("/v1/clients/C005")).json()["profile"]["current"]
        c = (await s.http.post(url, json={"score": 40, "questionnaire_date": "2026-12-18"})).json()
        assert c["profile"]["profile"] == "agresivo" and c["profile"]["current"]
        assert [p["version"] for p in c["profiles"]] == [2, 1]
        c = (await s.http.post(url, json={"score": 40, "questionnaire_date": "2026-12-18",
                                          "no_loss_tolerance": True})).json()
        assert c["profile"]["profile"] == "conservador"
        for bad in ({"score": 9}, {"score": 51}, {"questionnaire_date": "2026-12-19"},
                    {"questionnaire_date": "2026-12-17"}, {"profile": "agresivo"}):
            r = await s.http.post(url, json={"score": 30, "questionnaire_date": "2026-12-18", **bad})
            assert error(r) == (422, "validation_error")
        assert s.store.clients.profile("C005").version == 3


async def test_portfolio_edit_removes_without_deleting_and_detects_a_fill(tmp_path):
    async with serve(tmp_path, BUY) as s:
        c = (await s.http.get("/v1/clients/C002")).json()
        edit = {"cash_usd": 9000, "version": c["portfolio_version"],
                "positions": [{"ticker": "IVV", "qty": 30, "avg_cost": 600}]}
        c = (await s.http.put("/v1/clients/C002/portfolio", json=edit)).json()
        assert [p["ticker"] for p in c["positions"]] == ["IVV"] and c["cash_usd"] == 9000
        assert s.store.conn.execute("SELECT COUNT(*) FROM positions WHERE client_id = 'C002'").fetchone()[0] == 3

        sid = await session(s)
        p = (await say(s, sid, "Compra 5 MSFT")).json()["pending"]
        assert (await decide(s, sid, p["request_id"])).json()["order"]["status"] == "filled"
        stale = {**edit, "version": c["portfolio_version"]}
        assert error(await s.http.put("/v1/clients/C002/portfolio", json=stale)) == (409, "conflict")
        assert "MSFT" in {x.ticker for x in s.store.clients.positions("C002")}


async def test_portfolio_rejects_what_the_engine_could_not_judge(tmp_path):
    async with serve(tmp_path) as s:
        version = (await s.http.get("/v1/clients/C002")).json()["portfolio_version"]
        row = {"ticker": "IVV", "qty": 1, "avg_cost": 1}
        for positions, status in (([{**row, "ticker": "TSLA"}], 404), ([row, {**row, "ticker": "ivv"}], 422),
                                  ([{**row, "qty": -1}], 422), ([{**row, "qty": 0}], 422)):
            r = await s.http.put("/v1/clients/C002/portfolio",
                                 json={"cash_usd": 1, "positions": positions, "version": version})
            assert r.status_code == status
        assert (await s.http.get("/v1/clients/C002")).json()["portfolio_version"] == version


async def test_a_profile_that_changes_after_the_proposal_blocks_the_order(tmp_path):
    async with serve(tmp_path, [*BUY[:2], "Ya no es idónea."]) as s:
        sid = await session(s)
        p = (await say(s, sid, "Compra 5 MSFT")).json()["pending"]
        await s.http.post("/v1/clients/C002/profiles", json={"score": 15, "questionnaire_date": "2026-12-18"})
        r = (await decide(s, sid, p["request_id"])).json()
        assert r["order"]["status"] == "rejected" and alpaca_orders(s.broker) == []


# ------------------------------------------------------------------------------------------- companies
async def test_companies_are_listed_and_readable_without_knowledge_db(tmp_path):
    async with serve(tmp_path) as s:
        rows = (await s.http.get("/v1/companies")).json()
        assert len(rows) == 9 and rows[0]["asset_type"] == "stock"
        detail = (await s.http.get("/v1/companies/nvda")).json()
        assert detail["company"]["risk_level"] == 5 and detail["ficha"] is None
        change = {"sector": "Tecnología", "industry": "Chips", "risk_level": 4, "risk_basis": "x"}
        assert error(await s.http.put("/v1/companies/NVDA", json=change)) == (409, "conflict")


async def test_company_edit_goes_through_the_catalog(tmp_path):
    calls = []

    def edit(ticker, changes):
        calls.append((ticker, changes))
        if changes["risk_level"] == 1:
            raise BuildError("C:/ruta/interna bloqueada")
        return SimpleNamespace(build_hash="nuevo")

    async with serve(tmp_path, edit_asset=edit) as s:
        offline = s.adv.repo

        class Repo(KnowledgeRepo):
            company = staticmethod(offline.company)
            ficha = staticmethod(offline.ficha)
        s.adv.repo = Repo(tmp_path / "none.db")
        change = {"sector": "Tecnología", "industry": "Chips", "risk_level": 4, "risk_basis": "Perfiles §5"}
        assert (await s.http.put("/v1/companies/nvda", json=change)).status_code == 200
        assert calls == [("NVDA", change)] and s.adv.kb_hash == "nuevo"
        r = await s.http.put("/v1/companies/NVDA", json={**change, "risk_level": 1})
        assert error(r) == (503, "rebuild_failed") and "ruta" not in r.text
        assert error(await s.http.put("/v1/companies/NVDA", json={**change, "risk_level": 6}))[0] == 422


# ------------------------------------------------------------------------------------------- page and contract
async def test_page_is_served_with_a_strict_policy(tmp_path):
    async with serve(tmp_path) as s:
        page = await s.http.get("/", headers={"X-API-Key": ""})
        script = await s.http.get("/static/app.js")
        assert page.status_code == 200 and script.headers["content-type"].startswith("text/javascript")
        for r in (page, script):
            assert "default-src 'self'" in r.headers["content-security-policy"]
            assert "unsafe" not in r.headers["content-security-policy"]


def test_page_never_parses_html():
    for path in STATIC.glob("*.js"):
        assert not re.search(r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|DOMParser|eval\(",
                             path.read_text(encoding="utf-8")), path.name


async def test_search(tmp_path):
    async with serve(tmp_path) as s:
        r = (await s.http.post("/v1/search", json={"query": "monto máximo por orden límite"})).json()
        assert not r["abstain"] and r["fragments"][0]["cite"] == "S1"


def test_openapi_is_the_versioned_one():
    """Changing the contract is an explicit decision: uv run python -m scripts.export_openapi"""
    assert create_app(api_key=KEY).openapi() == json.loads((ROOT / "docs" / "openapi.json").read_text("utf-8"))
