# tests/test_g2_langgraph.py — il flusso lo decide il codice, la sosta sopravvive al processo
import asyncio
import json
import sys
from collections.abc import Callable, Coroutine
from decimal import Decimal
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import pytest
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command
from sqlalchemy import text

from evals.confronto import confronta
from evals.implementazioni import Grafo
from src.agents.deps import Deps, crea_deps
from src.agents.loop import BUDGET_PER_RUN, PREZZI_PER_1K
from src.auth.deps import UserContext
from src.db.session import AsyncSessionLocal, engine
from src.lg.grafo import (
    MAX_PASSI,
    checkpointer_postgres,
    chiudi,
    costruisci_grafo,
    fuori_dalle_migration,
    instrada,
    stato_iniziale,
    thread_per,
)
from src.lg.stato import StatoBanca
from tests.conftest import CONTO_ALTRUI, CONTO_DI_MARCO
from tests.finti import completion, embedder_finto, openai_finto
from tests.test_g1_langchain import CASI, MARCO, SEGNALA_25K, Copione, banca, chat, dataset, tool

__all__ = ["banca"]  # la banca di prova del G1: stessi clienti, stessa policy indicizzata

MARCO_U = UserContext(**MARCO)
GIULIA = "grossi"  # compliance_lead
SENZA_IMPORTO = json.dumps({"account_id": CONTO_DI_MARCO, "motivo": "Due bonifici verso Panama"})
SOTTO_SOGLIA = json.dumps(
    {"account_id": CONTO_DI_MARCO, "motivo": "Un bonifico verso Panama", "importo": "1000"}
)
ALTRUI = json.dumps(
    {"account_id": CONTO_ALTRUI, "motivo": "Due bonifici verso Panama", "importo": "25000"}
)


def base(**campi: object) -> StatoBanca:
    """Uno stato a mano, per le funzioni pure: i contatori partono da zero come nel grafo."""
    s: dict[str, Any] = {"contributi": [], "visitati": [], "passi": 0, "costo_eur": Decimal("0")}
    return cast(StatoBanca, {**s, **campi})


# ---------------------------------------------------------------- l'instradamento, a tabella
@pytest.mark.parametrize(
    ("stato", "atteso"),
    [
        (base(instradamento="dati_conto", visitati=["triage"]), "dati_conto"),
        (base(instradamento="entrambi", visitati=["triage", "dati_conto"]), "policy"),
        (base(instradamento="policy", visitati=["triage", "policy"]), "sintesi"),
        # la segnalazione: un ordine solo, e la sosta prima della scrittura
        (
            base(instradamento="segnalazione", visitati=["dati_conto", "policy"]),
            "prepara",
        ),
        (
            base(
                instradamento="segnalazione",
                visitati=["dati_conto", "policy", "prepara"],
                proposta={"x": 1},
            ),
            "chiedi",
        ),
        (
            base(
                instradamento="segnalazione",
                visitati=["dati_conto", "policy", "prepara", "chiedi"],
                proposta={"x": 1},
            ),
            "scrivi",
        ),
        # la proposta non c'è: niente sosta, niente scrittura
        (
            base(instradamento="segnalazione", visitati=["dati_conto", "policy", "prepara"]),
            "sintesi",
        ),
        # i tetti: appena sotto passa, appena sopra chiude
        (base(instradamento="policy", passi=MAX_PASSI - 1), "policy"),
        (base(instradamento="policy", passi=MAX_PASSI), "chiusura"),
        (base(instradamento="policy", costo_eur=BUDGET_PER_RUN), "policy"),
        (base(instradamento="policy", costo_eur=BUDGET_PER_RUN + Decimal("0.0001")), "chiusura"),
    ],
)
def test_l_instradamento_e_una_tabella(stato: StatoBanca, atteso: str) -> None:
    assert instrada(stato) == atteso


def test_due_tetti_sforati_insieme_vince_il_costo() -> None:
    stato = base(instradamento="entrambi", passi=MAX_PASSI, costo_eur=Decimal("1"))
    assert instrada(stato) == "chiusura"
    assert chiudi(stato)["stopped_by"] == "budget"


def test_la_chiusura_non_puo_fallire_nemmeno_a_canali_vuoti() -> None:
    assert chiudi({"instradamento": "entrambi"})["stopped_by"] == "max_steps"  # type: ignore[typeddict-item]
    pieno = base(
        instradamento="entrambi",
        visitati=["triage", "dati_conto"],
        passi=MAX_PASSI,
        contributi=[
            {
                "specialista": "dati_conto",
                "completo": True,
                "contenuto": "Saldo 48200.00 EUR.",
                "tool_calls": [],
            }
        ],
    )
    testo = chiudi(pieno)["risposta"]
    assert "Saldo 48200.00 EUR." in testo and "policy" in testo  # il fatto, e cosa manca


# ---------------------------------------------------------------- il grafo intero, col finto
def copione_segnalazione(argomenti: str = SEGNALA_25K) -> list[Any]:
    return [
        completion("segnalazione"),  # triage
        tool("find_customer_accounts", '{"customer_id": "C-10234"}'),  # dati_conto
        completion(f"Conto {CONTO_DI_MARCO} (principale)."),
        tool("search_documents", '{"query": "segnalazione alla Compliance"}'),  # policy
        completion("La policy [commissioni_bonifico] non fissa una soglia."),
        tool("SegnalazioneArgs", argomenti),  # prepara
    ]


async def alert() -> int:
    async with AsyncSessionLocal() as s:
        return int((await s.execute(text("select count(*) from compliance_alerts"))).scalar_one())


async def test_una_parola_fuori_elenco_prende_la_strada_che_non_scrive() -> None:
    copione = Copione(
        [
            completion("boh"),
            completion("Nessun dato richiesto."),
            completion("Nessuna policy richiesta."),
            completion("Risposta."),
        ]
    )
    async with AsyncSessionLocal() as s:
        deps = crea_deps(s, embedder=embedder_finto(), openai=openai_finto(copione))
        g = costruisci_grafo(MARCO_U, deps, chat(copione), chat(copione), None)
        out = await g.ainvoke(stato_iniziale("una domanda strana", MARCO_U))
    assert out["instradamento"] == "entrambi"
    assert out["visitati"] == ["triage", "dati_conto", "policy", "sintesi"]
    assert out["stopped_by"] == "model" and out["passi"] == 4
    # la sintesi riceve il lavoro di tutti e due: senza il reducer vedrebbe solo l'ultimo
    alla_sintesi = json.dumps(copione.ricevute[-1], ensure_ascii=False)
    assert "Nessun dato richiesto." in alla_sintesi and "Nessuna policy richiesta." in alla_sintesi


@pytest.mark.parametrize(
    ("instradamento", "attesi"),
    [
        ("policy", ["search_documents"]),
        ("dati_conto", ["find_customer_accounts", "get_account_balance", "list_recent_movements"]),
    ],
)
async def test_lo_specialista_riceve_solo_i_suoi_tool(
    instradamento: str, attesi: list[str]
) -> None:
    copione = Copione([completion(instradamento), completion("Niente."), completion("Risposta.")])
    async with AsyncSessionLocal() as s:
        deps = crea_deps(s, embedder=embedder_finto(), openai=openai_finto(copione))
        g = costruisci_grafo(MARCO_U, deps, chat(copione), chat(copione), None)
        await g.ainvoke(stato_iniziale("una domanda", MARCO_U))
    offerti = [t["function"]["name"] for t in copione.ricevute[1].get("tools", [])]
    assert sorted(offerti) == attesi


async def test_il_costo_del_grafo_e_la_somma_di_tutte_le_chiamate() -> None:
    copione = Copione(
        [
            completion("dati_conto"),  # triage
            tool("find_customer_accounts", '{"customer_id": "C-10234"}'),  # lo specialista
            completion(f"Conto {CONTO_DI_MARCO}."),
            completion("Il conto è il principale."),  # sintesi
        ]
    )
    async with AsyncSessionLocal() as s:
        deps = crea_deps(s, embedder=embedder_finto(), openai=openai_finto(copione))
        g = costruisci_grafo(MARCO_U, deps, chat(copione), chat(copione), None)
        out = await g.ainvoke(stato_iniziale("i conti di C-10234", MARCO_U))
    ingresso, uscita = PREZZI_PER_1K["gpt-4o-mini"]
    una = (100 * ingresso + 20 * uscita) / 1000  # ogni risposta del finto: 100 token e 20
    # il tetto in euro legge questo campo: triage, specialista e sintesi pagano tutti, e si sommano
    assert out["passi"] == 4
    assert out["costo_eur"] == 4 * una


async def segnalazione_in_sosta(
    copione: Copione, saver: BaseCheckpointSaver[Any], config: RunnableConfig
) -> dict[str, Any]:
    async with AsyncSessionLocal() as s:
        deps = crea_deps(s, embedder=embedder_finto(), openai=openai_finto(copione))
        g = costruisci_grafo(MARCO_U, deps, chat(copione), chat(copione), saver)
        out: dict[str, Any] = await g.ainvoke(
            stato_iniziale("apri una segnalazione", MARCO_U), config
        )
        return out


async def riprendi(
    copione: Copione, saver: BaseCheckpointSaver[Any], config: RunnableConfig, **decisione: object
) -> dict[str, Any]:
    async with AsyncSessionLocal() as s:  # una richiesta nuova: un'altra sessione
        deps = crea_deps(s, embedder=embedder_finto(), openai=openai_finto(copione))
        g = costruisci_grafo(MARCO_U, deps, chat(copione), chat(copione), saver)
        out: dict[str, Any] = await g.ainvoke(Command(resume=decisione), config)
        return out


def un_thread() -> RunnableConfig:
    return {"configurable": {"thread_id": f"mbianchi:{uuid4()}"}}


async def test_sopra_soglia_si_ferma_prima_di_scrivere() -> None:
    copione = Copione([*copione_segnalazione(), completion("Segnalazione aperta.")])
    saver, config = InMemorySaver(), un_thread()
    out = await segnalazione_in_sosta(copione, saver, config)
    [sosta] = out["__interrupt__"]
    assert sosta.value["conto"] == CONTO_DI_MARCO
    assert sosta.value["richiesto_da"] == "mbianchi"
    assert await alert() == 0  # mentre aspetta, nel sistema non c'è niente
    out = await riprendi(copione, saver, config, approvato=True, da=GIULIA, motivo=None)
    assert await alert() == 1
    assert out["stopped_by"] == "model"
    assert out["visitati"][-3:] == ["chiedi", "scrivi", "sintesi"]
    assert not copione.risposte  # alla ripresa la proposta non si è ripagata
    ingresso, uscita = PREZZI_PER_1K["gpt-4o-mini"]
    una = (100 * ingresso + 20 * uscita) / 1000
    # triage, due giri per specialista, la proposta, la sintesi: sette chiamate, tutte nel conto
    assert out["costo_eur"] == 7 * una


async def test_respinta_non_scrive_e_l_operatore_ha_una_risposta() -> None:
    copione = Copione([*copione_segnalazione(), completion("La richiesta è stata respinta.")])
    saver, config = InMemorySaver(), un_thread()
    await segnalazione_in_sosta(copione, saver, config)
    out = await riprendi(
        copione, saver, config, approvato=False, da=GIULIA, motivo="dati insufficienti"
    )
    assert await alert() == 0
    assert "respinto" in out["contributi"][-1]["contenuto"]


@pytest.mark.parametrize(
    "grezza",
    ["sì, vai", {"approvato": "true"}, {"approvato": 1}, {"da": "grossi"}],
    ids=["stringa", "stringa-true", "uno", "senza-campo"],
)
async def test_una_decisione_illeggibile_non_e_un_si(grezza: object) -> None:
    copione = Copione([*copione_segnalazione(), completion("Non eseguita.")])
    saver, config = InMemorySaver(), un_thread()
    await segnalazione_in_sosta(copione, saver, config)
    async with AsyncSessionLocal() as s:
        deps = crea_deps(s, embedder=embedder_finto(), openai=openai_finto(copione))
        g = costruisci_grafo(MARCO_U, deps, chat(copione), chat(copione), saver)
        out = await g.ainvoke(Command(resume=grezza), config)  # nessuna è un True vero
    assert await alert() == 0
    assert out["decisione"]["approvato"] is False


async def test_senza_importo_nel_dubbio_si_chiede() -> None:
    copione = Copione(copione_segnalazione(SENZA_IMPORTO))
    out = await segnalazione_in_sosta(copione, InMemorySaver(), un_thread())
    assert out["__interrupt__"][0].value["importo"] == "non indicato"
    assert await alert() == 0


async def test_sotto_soglia_non_si_ferma_e_scrive() -> None:
    copione = Copione([*copione_segnalazione(SOTTO_SOGLIA), completion("Segnalazione aperta.")])
    out = await segnalazione_in_sosta(copione, InMemorySaver(), un_thread())
    assert "__interrupt__" not in out  # mille euro: sotto soglia non decide una persona
    assert await alert() == 1
    assert out["visitati"][-3:] == ["chiedi", "scrivi", "sintesi"]


async def test_un_conto_altrui_approvato_resta_dietro_il_muro() -> None:
    copione = Copione([*copione_segnalazione(ALTRUI), completion("Non risulta.")])
    saver, config = InMemorySaver(), un_thread()
    await segnalazione_in_sosta(copione, saver, config)
    out = await riprendi(copione, saver, config, approvato=True, da=GIULIA, motivo=None)
    assert await alert() == 0  # l'approvazione non allarga il portafoglio di chi ha chiesto
    assert "Non risulta" in out["contributi"][-1]["contenuto"]


async def test_due_riprese_insieme_lasciano_una_pratica_sola() -> None:
    """Il grafo non impedisce la doppia ripresa: la regge l'idempotenza del tool."""
    copione = Copione([*copione_segnalazione(), completion("Aperta."), completion("Aperta.")])
    saver, config = InMemorySaver(), un_thread()
    await segnalazione_in_sosta(copione, saver, config)
    esiti = await asyncio.gather(  # due clic: due richieste, due sessioni, lo stesso thread
        riprendi(copione, saver, config, approvato=True, da=GIULIA, motivo=None),
        riprendi(copione, saver, config, approvato=True, da="lverdi", motivo=None),
    )
    scritture = [e["contributi"][-1]["contenuto"] for e in esiti]
    assert await alert() == 1
    assert sum("già aperta" in x for x in scritture) == 1  # il secondo ha trovato la prima


async def test_davanti_al_banco_il_grafo_paga_l_ordine_sulle_domande_semplici(
    tmp_path: Path,
) -> None:
    """Sul saldo il grafo fa cinque chiamate, sulla segnalazione sei prima della sosta, e i casi
    ne ammettono quattro: tool e terminazione sono giusti, e il prezzo è nei passi."""
    copione = Copione(
        [
            completion("dati_conto"),  # il saldo: triage, tre giri dello specialista, sintesi
            tool("find_customer_accounts", '{"customer_id": "C-10234"}'),
            tool("get_account_balance", f'{{"account_id": "{CONTO_DI_MARCO}"}}'),
            completion("Il saldo è di 48.200,00 EUR."),
            completion("Il saldo è di 48.200,00 EUR."),
            *copione_segnalazione(),  # la segnalazione: si ferma in attesa
        ]
    )
    risultati = await confronta(
        dataset(tmp_path, CASI[:2]),
        [Grafo(chat(copione), chat(copione), "gpt-4o-mini")],
        embedder_finto(),
        openai_finto(copione),
    )
    falliti = {f["id"]: f["violati"] for f in risultati["grafo"].fallimenti}
    assert falliti == {"saldo": ["passi"], "segnalazione": ["passi"]}  # solo i passi
    assert not copione.risposte


# ---------------------------------------------------------------- la chiave e le tabelle
def test_due_esecuzioni_dello_stesso_operatore_hanno_thread_diversi() -> None:
    a, b = thread_per(MARCO_U), thread_per(MARCO_U)
    assert a != b  # con il solo nome, la seconda domanda riprenderebbe la sosta della prima
    assert a.startswith("mbianchi:") and b.startswith("mbianchi:")


def test_le_tabelle_del_checkpointer_restano_fuori_dalle_migration() -> None:
    import ast

    for nome in ("checkpoints", "checkpoint_blobs", "checkpoint_writes", "checkpoint_migrations"):
        assert not fuori_dalle_migration(None, nome, "table", True, None)
    assert fuori_dalle_migration(None, "compliance_alerts", "table", True, None)
    # e Alembic lo usa davvero, in tutte e due le configurazioni
    env = Path(__file__).resolve().parents[1] / "alembic" / "env.py"
    chiamate = [
        n
        for n in ast.walk(ast.parse(env.read_text(encoding="utf-8")))
        if isinstance(n, ast.Call) and getattr(n.func, "attr", "") == "configure"
    ]
    assert len(chiamate) == 2
    assert all(any(k.arg == "include_object" for k in c.keywords) for c in chiamate)


# ------------------------------------------------------- la sosta sopravvive al checkpointer
def nel_loop_di_psycopg(scenario: Callable[[], Coroutine[Any, Any, None]]) -> None:
    """psycopg asincrono rifiuta il loop di Windows che i test usano, e che il test del riavvio
    vuole proprio così. Il checkpointer su Postgres gira allora in un thread, su un loop suo."""
    fabbrica = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    asyncio.run(scenario(), loop_factory=fabbrica)


async def test_la_sosta_sopravvive_a_un_checkpointer_nuovo() -> None:
    """Due checkpointer, due connessioni, nello stesso interprete: prova che lo stato sta su
    Postgres e non nell'oggetto. Il riavvio vero, con un processo figlio, è il test del
    repository sull'approvazione scritta a mano."""
    copione = Copione([*copione_segnalazione(), completion("Segnalazione aperta.")])
    config = un_thread()

    async def scenario() -> None:
        try:
            async with checkpointer_postgres() as saver:  # il primo
                await segnalazione_in_sosta(copione, saver, config)
            async with checkpointer_postgres() as saver:  # un altro, con un'altra connessione
                g = costruisci_grafo(
                    MARCO_U, crea_deps_nulle(), chat(copione), chat(copione), saver
                )
                assert (await g.aget_state(config)).next == ("chiedi",)
                out = await riprendi(copione, saver, config, approvato=True, da=GIULIA, motivo=None)
            assert out["visitati"][-3:] == ["chiedi", "scrivi", "sintesi"]
            assert await alert() == 1
        finally:
            await engine.dispose()  # le connessioni di questo loop muoiono con lui

    await asyncio.to_thread(nel_loop_di_psycopg, scenario)


def crea_deps_nulle() -> Deps:
    """Per leggere lo stato non serve una sessione: il grafo non gira."""
    from unittest.mock import MagicMock

    return cast(Deps, MagicMock())
