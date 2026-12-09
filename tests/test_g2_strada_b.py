# tests/test_g2_strada_b.py — strada B: il grafo e la decisione via HTTP, col modello finto
"""Ogni test nomina la mutazione di scripts/rompi_http.py che lo fa cadere.

L'app di prova monta il solo router del grafo. Chi chiede arriva dall'header X-Utente (come in
tests/banco_app.py), il modello è il copione del G1, il checkpointer è in memoria e condiviso
fra le richieste: la sosta su Postgres la prova già test_g2_langgraph.
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Any

import httpx
from fastapi import FastAPI, Header
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from sqlalchemy import select

from src.agents.deps import Deps, crea_deps, get_deps
from src.api.grafo import get_checkpointer, get_modelli, richiedente_di, router
from src.auth.deps import UserContext, get_current_user
from src.auth.passwords import hash_password
from src.db.models import AgentRunState, AppUser
from src.db.runs import RunRepository
from src.db.session import AsyncSessionLocal, engine
from tests.conftest import CONTO_DI_MARCO
from tests.finti import completion, embedder_finto, openai_finto
from tests.test_g1_langchain import Copione, chat
from tests.test_g2_langgraph import alert, banca, copione_segnalazione

__all__ = ["banca"]  # la banca di prova del G1: stessi clienti, stessa policy indicizzata

UTENTI = {
    "mbianchi": "operator",
    "pgalli": "operator",
    "grossi": "compliance_lead",
    "lverdi": "risk_lead",
}
CHIEDI = "/api/ai/grafo"
PASSWORD_DEL_SEED = "bootcamp"  # quella di scripts/seed_users.py, solo per lo sviluppo


def decisione(run_id: str) -> str:
    return f"/api/ai/grafo/{run_id}/decisione"


async def _anagrafica() -> None:
    """Gli utenti nel database di test, con il ruolo che hanno oggi. Chi manca si crea con la
    password del seed (scripts/seed_users.py): i test del login lo ritrovano e devono poter
    entrare. A chi c'è già si allinea solo il ruolo, la password non si tocca."""
    async with AsyncSessionLocal() as s:
        for username, ruolo in UTENTI.items():
            riga = await s.scalar(select(AppUser).where(AppUser.username == username))
            if riga is None:
                s.add(
                    AppUser(
                        username=username,
                        full_name=username,
                        password_hash=hash_password(PASSWORD_DEL_SEED),
                        role=ruolo,
                    )
                )
            else:
                riga.role = ruolo
        await s.commit()
    await engine.dispose()  # le connessioni di questo loop non vanno lasciate nel pool


def app_per(copione: Copione, saver: BaseCheckpointSaver[Any]) -> FastAPI:
    app = FastAPI()
    app.include_router(router)

    async def utente(x_utente: Annotated[str, Header()]) -> UserContext:
        return UserContext(username=x_utente, role=UTENTI[x_utente])

    async def servizi() -> AsyncIterator[Deps]:
        async with AsyncSessionLocal() as s:  # una sessione per richiesta, come get_db
            yield crea_deps(s, embedder=embedder_finto(), openai=openai_finto(copione))

    app.dependency_overrides[get_current_user] = utente
    app.dependency_overrides[get_deps] = servizi
    app.dependency_overrides[get_checkpointer] = lambda: saver
    app.dependency_overrides[get_modelli] = lambda: (chat(copione), chat(copione))
    return app


@asynccontextmanager
async def cliente(
    copione: Copione, saver: BaseCheckpointSaver[Any]
) -> AsyncIterator[httpx.AsyncClient]:
    await _anagrafica()
    transport = httpx.ASGITransport(app=app_per(copione, saver))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def chiedi(c: httpx.AsyncClient, chi: str = "mbianchi") -> dict[str, Any]:
    r = await c.post(CHIEDI, json={"message": "apri una segnalazione"}, headers={"X-Utente": chi})
    assert r.status_code == 200, r.text
    corpo: dict[str, Any] = r.json()
    return corpo


async def riga(run_id: str) -> AgentRunState:
    async with AsyncSessionLocal() as s:
        stato = await s.get(AgentRunState, run_id)
    assert stato is not None
    return stato


def segnalazione_che_si_chiude() -> Copione:
    return Copione([*copione_segnalazione(), completion("Segnalazione aperta.")])


# ---------------------------------------------------------------- 1. eseguire
async def test_la_sosta_torna_con_il_payload_e_il_thread_e_non_scrive() -> None:
    async with cliente(segnalazione_che_si_chiude(), InMemorySaver()) as c:
        corpo = await chiedi(c)
    assert corpo["stato"] == "awaiting_approval" and corpo["stopped_by"] == "awaiting_approval"
    assert len(corpo["run_id"]) == 36  # entra in agent_runs.id
    assert corpo["thread"] == f"mbianchi:{corpo['run_id']}"
    assert corpo["sosta"]["conto"] == CONTO_DI_MARCO
    assert corpo["sosta"]["richiesto_da"] == "mbianchi"
    assert await alert() == 0  # mentre aspetta, nel sistema non c'è niente
    assert (await riga(corpo["run_id"])).status == "awaiting_approval"  # in coda per chi decide


# ---------------------------------------------------------------- 2. decidere
async def test_approvata_scrive_una_volta_e_una_seconda_decisione_e_un_409() -> None:
    """H3 — cade se il grafo della ripresa si costruisce per chi decide: il conto è di chi
    aveva chiesto, e il muro fermerebbe la scrittura. La seconda decisione trova la sosta già
    chiusa: 409, e niente riparte."""
    async with cliente(segnalazione_che_si_chiude(), InMemorySaver()) as c:
        run_id = (await chiedi(c))["run_id"]
        r = await c.post(
            decisione(run_id), json={"approvato": True}, headers={"X-Utente": "grossi"}
        )
        assert r.status_code == 200, r.text
        assert r.json()["stato"] == "completato" and r.json()["stopped_by"] == "model"
        assert await alert() == 1
        di_nuovo = await c.post(
            decisione(run_id), json={"approvato": True}, headers={"X-Utente": "lverdi"}
        )
    assert di_nuovo.status_code == 409
    assert await alert() == 1
    stato = await riga(run_id)
    assert (stato.status, stato.decided_by) == ("done", "grossi")


async def test_chi_chiede_non_decide() -> None:
    """H1 — lverdi ha il ruolo per decidere, ma la segnalazione l'ha chiesta lei."""
    async with cliente(segnalazione_che_si_chiude(), InMemorySaver()) as c:
        run_id = (await chiedi(c, chi="lverdi"))["run_id"]
        r = await c.post(
            decisione(run_id), json={"approvato": True}, headers={"X-Utente": "lverdi"}
        )
    assert r.status_code == 403
    assert await alert() == 0
    assert (await riga(run_id)).status == "awaiting_approval"  # la decisione non è consumata


async def test_un_operatore_non_decide() -> None:
    async with cliente(segnalazione_che_si_chiude(), InMemorySaver()) as c:
        run_id = (await chiedi(c))["run_id"]
        r = await c.post(
            decisione(run_id), json={"approvato": True}, headers={"X-Utente": "pgalli"}
        )
    assert r.status_code == 403
    assert await alert() == 0


async def test_due_decisioni_insieme_una_sola_ripresa() -> None:
    """Due clic insieme: una decisione vince, l'altra riceve 409 e il grafo non riparte. Nello
    stesso processo il primo clic di solito riprende prima che il secondo controlli lo stato,
    quindi qui lo ferma il controllo sulla sosta: la gara stretta la prova il test dopo."""
    async with cliente(segnalazione_che_si_chiude(), InMemorySaver()) as c:
        run_id = (await chiedi(c))["run_id"]
        risposte = await asyncio.gather(
            c.post(
                decisione(run_id),
                json={"approvato": True},
                headers={"X-Utente": "grossi"},
            ),
            c.post(
                decisione(run_id),
                json={"approvato": True},
                headers={"X-Utente": "lverdi"},
            ),
        )
    assert sorted(r.status_code for r in risposte) == [200, 409]
    assert await alert() == 1


async def test_chi_perde_l_update_condizionato_non_riprende() -> None:
    """H2 — la gara stretta, resa deterministica: l'altro clic ha già vinto l'UPDATE, ma il
    grafo è ancora fermo su `chiedi`, quindi questa richiesta passa il controllo sulla sosta.
    L'UPDATE condizionato la ferma: 409, nessuna scrittura, e il grafo non riparte."""
    copione = segnalazione_che_si_chiude()
    async with cliente(copione, InMemorySaver()) as c:
        run_id = (await chiedi(c))["run_id"]
        async with AsyncSessionLocal() as s:  # l'altro clic, arrivato un attimo prima
            assert await RunRepository(s).decidi(run_id, da="lverdi", stato="running", motivo=None)
        r = await c.post(
            decisione(run_id), json={"approvato": True}, headers={"X-Utente": "grossi"}
        )
    assert r.status_code == 409
    assert await alert() == 0
    assert len(copione.risposte) == 1  # la sintesi non è stata chiamata: il grafo non è ripartito
    assert (await riga(run_id)).decided_by == "lverdi"  # la firma resta quella di chi ha vinto


async def test_respinta_non_scrive() -> None:
    copione = Copione([*copione_segnalazione(), completion("La richiesta è stata respinta.")])
    async with cliente(copione, InMemorySaver()) as c:
        run_id = (await chiedi(c))["run_id"]
        r = await c.post(
            decisione(run_id),
            json={"approvato": False, "motivo": "dati insufficienti"},
            headers={"X-Utente": "grossi"},
        )
    assert r.status_code == 200 and r.json()["stato"] == "completato"
    assert await alert() == 0
    assert (await riga(run_id)).status == "rejected"


async def test_una_decisione_che_non_e_un_booleano_vero_e_un_422() -> None:
    """H5 — "true" e 1 non sono un sì: la richiesta si rifiuta, e la sosta resta in attesa."""
    async with cliente(segnalazione_che_si_chiude(), InMemorySaver()) as c:
        run_id = (await chiedi(c))["run_id"]
        for grezza in ("true", 1, "sì"):
            r = await c.post(
                decisione(run_id),
                json={"approvato": grezza},
                headers={"X-Utente": "grossi"},
            )
            assert r.status_code == 422, grezza
    assert await alert() == 0
    assert (await riga(run_id)).status == "awaiting_approval"


async def test_una_ripresa_su_un_thread_che_non_aspetta_non_consuma_la_decisione() -> None:
    """H6 — il checkpoint non c'è (un altro checkpointer, vuoto): 409, e la riga resta in
    attesa, così la decisione si può ancora prendere dove la sosta c'è davvero."""
    copione, saver = segnalazione_che_si_chiude(), InMemorySaver()
    async with cliente(copione, saver) as c:
        run_id = (await chiedi(c))["run_id"]
    async with cliente(copione, InMemorySaver()) as altro:
        r = await altro.post(
            decisione(run_id), json={"approvato": True}, headers={"X-Utente": "grossi"}
        )
    assert r.status_code == 409
    assert (await riga(run_id)).status == "awaiting_approval"
    async with cliente(copione, saver) as c:  # dove la sosta c'è, la decisione vale ancora
        r = await c.post(
            decisione(run_id), json={"approvato": True}, headers={"X-Utente": "grossi"}
        )
    assert r.status_code == 200
    assert await alert() == 1


async def test_il_ruolo_di_chi_aveva_chiesto_si_rilegge_dall_anagrafica() -> None:
    """H4 — la riga dice compliance_lead (scritta quando si è fermato, o manomessa): conta
    l'anagrafica di oggi. Chi non c'è più non riprende niente."""
    await _anagrafica()
    manomessa = AgentRunState(id="x", username="mbianchi", role="compliance_lead")
    sparito = AgentRunState(id="y", username="nessuno", role="operator")
    async with AsyncSessionLocal() as s:
        assert await richiedente_di(manomessa, s) == UserContext(
            username="mbianchi", role="operator"
        )
        assert await richiedente_di(sparito, s) is None
    await engine.dispose()


def test_il_servizio_monta_i_due_endpoint() -> None:
    """Nello schema OpenAPI dell'app vera: app.routes, con i router inclusi, mostra solo una
    voce per router (percorso vuoto) e non i percorsi che contiene."""
    from src.main import app

    percorsi = set(app.openapi()["paths"])
    assert {CHIEDI, "/api/ai/grafo/{run_id}/decisione"} <= percorsi
