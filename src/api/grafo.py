# src/api/grafo.py — strada B: il grafo via HTTP, e la decisione di una persona via HTTP
"""Due endpoint, con le regole della sosta scritta a mano del repository.

- POST /api/ai/grafo: esegue il grafo per l'operatore autenticato. Restituisce la risposta,
  oppure la sosta con il suo payload, il run_id e il thread.
- POST /api/ai/grafo/{run_id}/decisione: solo compliance_lead e risk_lead. Chi ha chiesto non
  decide, la sosta deve essere davvero in attesa, la decisione si scrive con un UPDATE
  condizionato PRIMA di riprendere, e il grafo della ripresa si costruisce per chi aveva
  chiesto, con il ruolo riletto dall'anagrafica degli utenti.

Il thread non arriva mai dal chiamante: è «richiedente:run_id», e il server lo ricompone dalla
riga di agent_runs. agent_runs.id è un uuid di 36 caratteri, e il thread non ci starebbe.
"""

import asyncio
import json
from contextlib import AsyncExitStack
from decimal import Decimal
from typing import Annotated, Any, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, status
from langchain_core.language_models import BaseChatModel
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.types import Command
from pydantic import BaseModel, Field, StrictBool
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.agents.deps import Deps, get_deps
from src.agents.supervisor import MODELLO_TRIAGE
from src.api.agent import RUOLI_APPROVATORI, AgentRequest
from src.auth.deps import UserContext, get_current_user, require_role
from src.db.models import AgentRunState, AppUser
from src.lg.grafo import checkpointer_postgres, costruisci_grafo, stato_iniziale

router = APIRouter(prefix="/api/ai/grafo", tags=["grafo"])

ORIGINE_GRAFO = {"origine": "grafo"}  # in agent_runs.messages: la riga è di una sosta del grafo


# ---------------------------------------------------------------- le dipendenze, sostituibili
_apertura = asyncio.Lock()


async def get_checkpointer(request: Request) -> BaseCheckpointSaver[Any]:
    """Il checkpointer su Postgres, aperto una volta per processo e poi riusato: la sosta può
    durare una notte, e la deve trovare chiunque riprenda. Si apre alla prima richiesta, non
    all'avvio, così le app dei test che non usano il grafo non aprono connessioni psycopg."""
    stato = request.app.state
    if getattr(stato, "checkpointer", None) is None:
        async with _apertura:
            if getattr(stato, "checkpointer", None) is None:
                pila = AsyncExitStack()
                stato.checkpointer = await pila.enter_async_context(checkpointer_postgres())
                stato.pila_checkpointer = pila  # resta aperta quanto il processo
    saver: BaseCheckpointSaver[Any] = stato.checkpointer
    return saver


def get_modelli(deps: Annotated[Deps, Depends(get_deps)]) -> tuple[BaseChatModel, BaseChatModel]:
    """Il modello degli specialisti e quello del triage, con la chiave dal .env."""
    from src.lc.modelli import modello_chat  # qui: senza chiave, un 503 solo su questi endpoint

    return modello_chat(deps.model), modello_chat(MODELLO_TRIAGE)


Saver = Annotated[BaseCheckpointSaver[Any], Depends(get_checkpointer)]
Modelli = Annotated[tuple[BaseChatModel, BaseChatModel], Depends(get_modelli)]


# ---------------------------------------------------------------- i contratti
class GrafoRisposta(BaseModel):
    run_id: str
    stato: Literal["completato", "awaiting_approval"]
    risposta: str
    stopped_by: str  # "model" | "max_steps" | "budget" | "awaiting_approval"
    passi: int
    cost_eur: float
    thread: str | None = None  # solo con la sosta: per leggerlo, non per rimandarlo
    sosta: dict[str, Any] | None = None  # il payload per chi decide


class DecisioneRichiesta(BaseModel):
    # StrictBool: "true", 1 o "sì" non sono un sì. Il nodo `chiedi` lo ricontrolla comunque
    approvato: StrictBool
    motivo: str | None = Field(default=None, max_length=500)


def thread_di(username: str, run_id: str) -> str:
    """La chiave della ripresa, ricomposta da chi aveva chiesto: mai dal chiamante."""
    return f"{username}:{run_id}"


def config_di(username: str, run_id: str) -> RunnableConfig:
    return {"configurable": {"thread_id": thread_di(username, run_id)}}


async def richiedente_di(stato: AgentRunState, session: AsyncSession) -> UserContext | None:
    """Chi aveva chiesto, con il ruolo di OGGI dall'anagrafica: non quello scritto nella riga
    quando si è fermato, e mai quello di chi decide. None se non c'è più."""
    ruolo = await session.scalar(select(AppUser.role).where(AppUser.username == stato.username))
    return None if ruolo is None else UserContext(username=stato.username, role=ruolo)


def _uscita(run_id: str, out: dict[str, Any], username: str) -> GrafoRisposta:
    if out.get("__interrupt__"):
        return GrafoRisposta(
            run_id=run_id,
            stato="awaiting_approval",
            risposta="In attesa di approvazione.",
            stopped_by="awaiting_approval",
            passi=out.get("passi", 0),
            cost_eur=float(out.get("costo_eur", Decimal("0"))),
            thread=thread_di(username, run_id),
            sosta=out["__interrupt__"][0].value,
        )
    return GrafoRisposta(
        run_id=run_id,
        stato="completato",
        risposta=out["risposta"],
        stopped_by=out["stopped_by"],
        passi=out["passi"],
        cost_eur=float(out["costo_eur"]),
    )


# ---------------------------------------------------------------- 1. eseguire
@router.post("", response_model=GrafoRisposta)
async def esegui(
    payload: AgentRequest,
    user: Annotated[UserContext, Depends(get_current_user)],
    deps: Annotated[Deps, Depends(get_deps)],
    saver: Saver,
    modelli: Modelli,
) -> GrafoRisposta:
    llm, llm_triage = modelli
    run_id = str(uuid4())  # 36 caratteri: entra in agent_runs.id
    grafo = costruisci_grafo(
        user, deps, llm, llm_triage, saver, modello=deps.model, modello_triage=MODELLO_TRIAGE
    )
    out: dict[str, Any] = await grafo.ainvoke(
        stato_iniziale(payload.message, user), config_di(user.username, run_id)
    )
    if out.get("__interrupt__"):
        # la coda di chi decide: la stessa tabella delle soste del ciclo, marcata come grafo
        await deps.runs.sospendi(
            run_id=run_id,
            username=user.username,
            role=user.role,
            messages=[ORIGINE_GRAFO],
            pending_calls=[],
            description=json.dumps(out["__interrupt__"][0].value, ensure_ascii=False),
            steps=out.get("passi", 0),
            cost_eur=out.get("costo_eur", Decimal("0")),
            tool_calls=[t for c in out.get("contributi", []) for t in c["tool_calls"]],
        )
    return _uscita(run_id, out, user.username)


# ---------------------------------------------------------------- 2. decidere e riprendere
@router.post("/{run_id}/decisione", response_model=GrafoRisposta)
async def decidi(
    run_id: str,
    payload: DecisioneRichiesta,
    approvatore: Annotated[UserContext, Depends(require_role(*RUOLI_APPROVATORI))],
    deps: Annotated[Deps, Depends(get_deps)],
    saver: Saver,
    modelli: Modelli,
) -> GrafoRisposta:
    # 1. la riga c'è, ed è di una sosta del grafo (non del ciclo scritto a mano)
    stato = await deps.runs.get(run_id)
    if stato is None or stato.messages != [ORIGINE_GRAFO]:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Esecuzione non trovata")

    # 2. chi chiede non decide
    if stato.username == approvatore.username:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "Chi ha richiesto l'azione non può deciderla"
        )

    # 3. il grafo si rifà per CHI AVEVA CHIESTO, con il ruolo dall'anagrafica
    richiedente = await richiedente_di(stato, deps.runs.session)
    if richiedente is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Chi aveva chiesto non è più in anagrafica")
    llm, llm_triage = modelli
    grafo = costruisci_grafo(
        richiedente, deps, llm, llm_triage, saver, modello=deps.model, modello_triage=MODELLO_TRIAGE
    )
    config = config_di(stato.username, run_id)

    # 4. la sosta è davvero lì: una ripresa su un thread che non aspetta non dà errori e non
    #    fa niente, quindi si controlla PRIMA di consumare la decisione
    if (await grafo.aget_state(config)).next != ("chiedi",):
        raise HTTPException(status.HTTP_409_CONFLICT, "Il grafo non è in attesa di una decisione")

    # 5. la decisione si scrive una volta sola, prima di riprendere: di due clic ne vince uno
    vinta = await deps.runs.decidi(
        run_id,
        da=approvatore.username,
        stato="running" if payload.approvato else "rejected",
        motivo=payload.motivo,
    )
    if not vinta:
        raise HTTPException(status.HTTP_409_CONFLICT, "L'esecuzione non è più in attesa")

    # 6. si riprende, con la forma che il nodo `chiedi` si aspetta
    decisione = {
        "approvato": payload.approvato,
        "da": approvatore.username,
        "motivo": payload.motivo,
    }
    out: dict[str, Any] = await grafo.ainvoke(Command(resume=decisione), config)
    if not out.get("__interrupt__"):
        await deps.runs.chiudi(run_id, "done" if payload.approvato else "rejected")
    return _uscita(run_id, out, stato.username)
