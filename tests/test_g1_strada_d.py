# tests/test_g1_strada_d.py — strada D: il modello finto fallisce dove dice il test
"""Ogni test nomina la mutazione di scripts/rompi_resilienza.py che lo fa cadere.

Il modello finto è quello di test_g1_langchain: un copione di risposte HTTP. Un 500 è un modello
che non risponde; ChatOpenAI è costruito con max_retries=0, così ogni 500 è una chiamata sola.
"""

from typing import Any

import httpx2
import pytest
from langchain_core.messages import HumanMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command
from sqlalchemy import text

from src.agents.deps import crea_deps
from src.agents.loop import PREZZI_PER_1K
from src.agents.tools import build_tools_for
from src.auth.deps import UserContext
from src.db.session import AsyncSessionLocal
from src.lc.agente import come_e_finita, costruisci_agente
from src.lc.resilienza import costo_reale, listino, middleware_resilienza
from tests.finti import completion, embedder_finto, openai_finto
from tests.test_g1_langchain import (  # noqa: F401 — banca: la stessa fixture, autouse
    MARCO,
    SEGNALA_25K,
    Copione,
    banca,
    chat,
    tool,
)


def giu() -> httpx2.Response:
    """Il modello che non risponde: un 500, ogni volta una risposta nuova."""
    return httpx2.Response(500, json={"error": {"message": "giù", "type": "server_error"}})


def da(modello: str, testo: str) -> httpx2.Response:
    """Una risposta con il nome datato del modello, come la scrive il provider."""
    dati: dict[str, Any] = completion(testo).json()
    dati["model"] = modello
    return httpx2.Response(200, json=dati)


def config(thread: str) -> RunnableConfig:
    return {"configurable": {"thread_id": f"mbianchi:{thread}"}}


async def test_il_principale_si_ritenta_prima_di_passare_alla_riserva() -> None:
    """R1, R5 — due 500 e poi la risposta: risponde il principale, la riserva non viene chiamata.

    Cade se i ritentativi mancano (R5: risponde la riserva al primo 500) e se l'ordine dei
    middleware si inverte (R1: ogni tentativo passa subito alla riserva).
    """
    primo = Copione([giu(), giu(), completion("Dal principale.")])
    riserva = Copione([completion("Dalla riserva.")])
    agente = costruisci_agente(
        chat(primo),
        [],
        InMemorySaver(),
        extra=middleware_resilienza(chat(riserva), tentativi=2, ritardo=0),
    )
    stato = await agente.ainvoke({"messages": [HumanMessage("ciao")]}, config("ritenta"))
    assert come_e_finita(stato) == ("model", "Dal principale.")
    assert (len(primo.ricevute), len(riserva.ricevute)) == (3, 0)


async def test_finiti_i_tentativi_risponde_la_riserva_e_si_paga_al_suo_prezzo() -> None:
    """R2, R3, R4 — il principale non risponde mai: risponde la riserva, e il costo è il suo.

    Cade se finiti i tentativi il middleware «continua» (R2: scrive un messaggio suo, la riserva
    non scatta e lo stato si legge come un tetto), se il costo usa il modello configurato (R3)
    e se il nome datato non si riconduce al listino (R4).
    """
    primo = Copione([giu(), giu(), giu()])
    riserva = Copione([da("gpt-4o-2024-08-06", "Dalla riserva.")])
    agente = costruisci_agente(
        chat(primo),
        [],
        InMemorySaver(),
        extra=middleware_resilienza(chat(riserva), tentativi=2, ritardo=0),
    )
    stato = await agente.ainvoke({"messages": [HumanMessage("ciao")]}, config("riserva"))
    assert come_e_finita(stato) == ("model", "Dalla riserva.")
    assert len(primo.ricevute) == 3  # il principale, ritentato due volte, prima di cedere
    ingresso, uscita = PREZZI_PER_1K["gpt-4o"]
    atteso = (100 * ingresso + 20 * uscita) / 1000  # i token del finto: 100 in, 20 out
    assert costo_reale(stato["messages"]) == atteso
    piccolo = (100 * PREZZI_PER_1K["gpt-4o-mini"][0] + 20 * PREZZI_PER_1K["gpt-4o-mini"][1]) / 1000
    assert atteso > 10 * piccolo  # il motivo per cui il modello configurato mentirebbe


async def test_un_ritentativo_non_riscrive_la_segnalazione() -> None:
    """Approvata la segnalazione, il modello cade alla chiamata dopo il tool e si ritenta: il
    ritentativo rifà la chiamata al modello, non il tool. Una riga, un'esecuzione del tool."""
    copione = Copione(
        [tool("apri_segnalazione_compliance", SEGNALA_25K), giu(), completion("Aperta.")]
    )
    async with AsyncSessionLocal() as s:
        deps = crea_deps(s, embedder=embedder_finto(), openai=openai_finto(copione))
        agente = costruisci_agente(
            chat(copione),
            build_tools_for(UserContext(**MARCO), deps),
            InMemorySaver(),
            extra=middleware_resilienza(None, tentativi=2, ritardo=0),
        )
        stato = await agente.ainvoke({"messages": [HumanMessage("segnala")]}, config("scrive"))
        assert come_e_finita(stato)[0] == "awaiting_approval"
        stato = await agente.ainvoke(
            Command(resume={"decisions": [{"type": "approve", "message": "ok del responsabile"}]}),
            config("scrive"),
        )
        righe: int = (await s.execute(text("select count(*) from compliance_alerts"))).scalar_one()
    assert come_e_finita(stato) == ("model", "Aperta.")
    eseguiti = [
        m
        for m in stato["messages"]
        if isinstance(m, ToolMessage) and m.name == "apri_segnalazione_compliance"
    ]
    assert (righe, len(eseguiti), len(copione.ricevute)) == (1, 1, 3)


def test_il_nome_datato_si_riconduce_al_listino_e_uno_sconosciuto_si_ferma() -> None:
    """R4 — «gpt-4o-mini-2024-07-18» è gpt-4o-mini, non gpt-4o; un modello ignoto non costa zero."""
    assert listino("gpt-4o-mini-2024-07-18") == "gpt-4o-mini"
    assert listino("gpt-4o-2024-08-06") == "gpt-4o"
    assert listino("gpt-4o-mini") == "gpt-4o-mini"
    with pytest.raises(ValueError, match="Nessun prezzo"):
        listino("modello-ignoto-2025-01-01")


def test_i_middleware_sono_nell_ordine_giusto() -> None:
    """R1 — leggibile anche senza far girare l'agente: la riserva avvolge i ritentativi."""
    nomi = [type(m).__name__ for m in middleware_resilienza(chat(Copione([])), ritardo=0)]
    assert nomi == ["ModelFallbackMiddleware", "ModelRetryMiddleware"]
