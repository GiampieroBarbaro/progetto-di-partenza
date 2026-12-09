# tests/test_g3_strada_b.py — strada B: la memoria scritta dall'operatore, con «dimentica»
"""Ogni test nomina la mutazione di scripts/rompi_memoria.py che lo fa cadere.

La conversazione è quella del Blueprint, con il nodo `preferenza` fra `ricorda` e `turno`. Il
modello è il copione del G1: un copione vuoto vuol dire che il grafo della banca non deve partire.
"""

import json
from typing import Any
from uuid import uuid4

import pytest
from langchain_core.messages import HumanMessage
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.store.memory import InMemoryStore

from evals.preferenze import RICHIESTE, misura
from src.agents.deps import crea_deps
from src.auth.deps import UserContext
from src.db.session import AsyncSessionLocal
from src.lg import memoria
from src.lg.conversazione import costruisci_conversazione
from src.lg.preferenze_parlate import CONFERME, riconosci
from tests.finti import completion, embedder_finto, openai_finto
from tests.test_g1_langchain import MARCO, Copione, banca, chat

__all__ = ["banca"]

MARCO_U = UserContext(**MARCO)
PAOLA = UserContext(username="pgalli", role="operator")


def un_thread() -> RunnableConfig:
    return {"configurable": {"thread_id": f"mbianchi:{uuid4()}"}}


def un_turno_di_policy() -> list[Any]:
    """Triage, specialista delle policy, sintesi: un turno normale della conversazione."""
    return [completion("policy"), completion("Niente da aggiungere."), completion("Ok.")]


async def parla(copione: Copione, store: InMemoryStore, *frasi: str) -> dict[str, Any]:
    """Una conversazione di Marco: le frasi, una per turno, sulla stessa sessione."""
    config = un_thread()
    out: dict[str, Any] = {}
    async with AsyncSessionLocal() as s:
        deps = crea_deps(s, embedder=embedder_finto(), openai=openai_finto(copione))
        conv = costruisci_conversazione(
            MARCO_U, deps, chat(copione), chat(copione), store, InMemorySaver()
        )
        for frase in frasi:
            out = await conv.ainvoke({"messages": [HumanMessage(frase)]}, config)
    return out


async def in_memoria(store: InMemoryStore, user: UserContext = MARCO_U) -> dict[str, Any] | None:
    voce = await store.aget(memoria.namespace(user), memoria.CHIAVE)
    return voce.value if voce else None


def alla_sintesi(copione: Copione) -> str:
    """Il prompt di sistema dell'ultima chiamata: quella della sintesi, con lo stile."""
    contenuto: str = copione.ricevute[-1]["messages"][0]["content"]
    return contenuto


# ---------------------------------------------------------------- salvare
async def test_una_preferenza_sola_si_salva_si_conferma_e_non_chiama_il_modello() -> None:
    """P7 — la frase chiede solo di ricordare: la conferma è la risposta, e il grafo della banca
    non parte. Il copione è vuoto: una chiamata al modello farebbe cadere il test."""
    store, copione = InMemoryStore(), Copione([])
    out = await parla(copione, store, "D'ora in poi rispondimi in elenco.")
    assert await in_memoria(store) == {"formato": "dettagliato"}
    assert out["messages"][-1].text == CONFERME["dettagliato"]  # l'operatore vede cosa è cambiato
    assert out["turni"] == 1 and copione.ricevute == []


async def test_dentro_una_domanda_su_un_cliente_si_salva_solo_il_formato() -> None:
    """P4, P5, P6 — il formato in memoria, il cliente no; la conferma davanti alla risposta; e lo
    stile vale già per la sintesi di questo turno."""
    store, copione = InMemoryStore(), Copione(un_turno_di_policy())
    out = await parla(
        copione,
        store,
        "D'ora in poi rispondimi in elenco: cosa dice la policy sui conti di C-10234?",
    )
    assert await in_memoria(store) == {"formato": "dettagliato"}  # esattamente questo, e basta
    tutto = json.dumps([v.value for v in await store.asearch(("preferenze",))])
    assert "C-10234" not in tutto
    risposta = out["messages"][-1].text
    assert risposta.startswith(CONFERME["dettagliato"]) and risposta.endswith("Ok.")
    # l'elenco, già in questo turno: `ricorda` aveva letto il predefinito, che è breve
    assert "in un elenco" in alla_sintesi(copione)


async def test_la_preferenza_salvata_vale_nella_sessione_dopo() -> None:
    store = InMemoryStore()
    await parla(Copione([]), store, "Le risposte le voglio dettagliate.")
    copione = Copione(un_turno_di_policy())
    await parla(copione, store, "Cosa dice la policy sui bonifici?")  # un'altra sessione
    assert "in un elenco" in alla_sintesi(copione)


async def test_il_namespace_lo_sceglie_il_codice_non_la_frase() -> None:
    """La frase nomina un collega: la preferenza resta di chi parla, nel suo namespace intero."""
    store = InMemoryStore()
    await parla(Copione([]), store, "D'ora in poi rispondimi in elenco, e anche a pgalli.")
    assert await in_memoria(store) == {"formato": "dettagliato"}
    assert await in_memoria(store, PAOLA) is None
    assert await store.asearch(("preferenze", "pgalli")) == []


# ---------------------------------------------------------------- dimenticare
async def test_dimentica_cancella_subito_e_la_risposta_dopo_e_predefinita() -> None:
    """P3 — non alla scadenza: la voce non c'è più, l'operatore lo legge, e il turno dopo ha
    lo stile predefinito."""
    store = InMemoryStore()
    await memoria.salva(store, MARCO_U, memoria.Preferenze(formato="dettagliato"))
    copione = Copione(un_turno_di_policy())
    out = await parla(copione, store, "Dimentica le mie preferenze.", "Cosa dice la policy?")
    assert await in_memoria(store) is None
    assert out["messages"][-3].text == CONFERME["dimentica"]  # il turno prima, la conferma
    assert "in tre frasi" in alla_sintesi(copione)  # breve: il predefinito, non più l'elenco


# ---------------------------------------------------------------- non scrivere
@pytest.mark.parametrize(
    "frase",
    [
        "Rispondimi in elenco questa volta: quali conti ha C-10234?",  # P1: per una volta sola
        "Non voglio più risposte brevi.",  # P2: dice cosa non vuole
        "Voglio risposte brevi ma in elenco.",  # due formati: non si indovina
        "D'ora in poi rispondimi in stile pirata.",  # un formato che non esiste
        "Dimentica il conto di prima, parliamo di C-20417.",  # non sono le preferenze
    ],
)
def test_nel_dubbio_non_si_scrive(frase: str) -> None:
    """P1, P2 — una frase che somiglia a una preferenza, e non lo è: nessuna richiesta."""
    assert riconosci(frase) is None


async def test_una_domanda_normale_non_scrive_niente() -> None:
    store, copione = InMemoryStore(), Copione(un_turno_di_policy())
    out = await parla(copione, store, "Rispondimi in elenco questa volta: cosa dice la policy?")
    assert await store.asearch(("preferenze",)) == []
    assert out["messages"][-1].text == "Ok."  # nessuna conferma: non è cambiato niente


# ---------------------------------------------------------------- il numero
async def test_la_misura_della_strada() -> None:
    """Il numero del README: prima nessuna richiesta finisce in memoria, dopo tutte; e nessuna
    domanda normale scrive, né prima né dopo."""
    prima, dopo = await misura(con_la_strada=False), await misura()
    assert (prima.richieste_giuste, prima.normali_senza_scrittura) == (0, prima.normali)
    assert dopo.richieste_giuste == dopo.richieste == len(RICHIESTE), dopo.sbagliate
    assert dopo.normali_senza_scrittura == dopo.normali, dopo.sbagliate
