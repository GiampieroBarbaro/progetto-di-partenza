# tests/unit/test_presidi.py — strada D: i presidi che, tolti, non facevano cadere niente
"""Ogni test nomina la mutazione di scripts/rompi_presidi.py che lo fa cadere.

Nessuno chiama il modello vero: il client è un AsyncMock, le risposte sono `risposta(...)`.
"""

from decimal import Decimal
from typing import cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from openai.types.chat import ChatCompletionMessageFunctionToolCall
from pydantic import BaseModel, ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.agents.approval import riprendi
from src.agents.deps import Deps
from src.agents.loop import BUDGET_PER_RUN, MAX_STEPS, richiede_approvazione
from src.agents.registry import Tool
from src.agents.tools import (
    NESSUN_MOVIMENTO,
    NIENTE_NEI_DOCUMENTI,
    NON_DISPONIBILE,
    MovimentiArgs,
    RicercaArgs,
    build_tools_for,
)
from src.auth.deps import UserContext
from src.db.models import AgentRunState, ComplianceAlert
from src.db.repos import MovementRepository
from src.services.alerts import AlertService
from tests.conftest import CONTO_ALTRUI, CONTO_DI_MARCO, risposta

CERCA = risposta(tool="search_documents", argomenti='{"query": "soglie paesi a rischio"}')


def _tool(tools: list[Tool], nome: str) -> Tool:
    return next(t for t in tools if t.name == nome)


def _sospeso(utente: UserContext, *, steps: int, costo: Decimal) -> AgentRunState:
    """Un run fermo in attesa, senza chiamate pendenti: conta solo da dove riparte."""
    return AgentRunState(
        id="run-presidi",
        username=utente.username,
        role=utente.role,
        status="awaiting_approval",
        messages=[{"role": "user", "content": "soglie per i paesi a rischio"}],
        pending_calls=[],
        description="prova",
        steps=steps,
        cost_eur=costo,
        tool_calls=[],
        decisions=[],
    )


# ---------------------------------------------------------------- il muro, sui movimenti
async def test_i_movimenti_si_leggono_solo_dal_proprio_portafoglio(session: AsyncSession) -> None:
    """M03 — il secondo muro: il repository filtra anche se il tool non controllasse."""
    repo = MovementRepository(session)
    assert len(await repo.recent("mbianchi", CONTO_DI_MARCO, limite=5)) == 1
    assert await repo.recent("pgalli", CONTO_DI_MARCO, limite=5) == []  # il conto di un altro


async def test_movimenti_di_un_conto_altrui_non_arrivano_alla_query(
    deps_spia: MagicMock, marco: UserContext
) -> None:
    """M04 — il primo muro: il conto altrui si ferma nel tool, e il rifiuto è quello del muro."""
    esito = await _tool(build_tools_for(marco, deps_spia), "list_recent_movements").run(
        MovimentiArgs(account_id=CONTO_ALTRUI)
    )
    assert esito == NON_DISPONIBILE  # non «nessun movimento»: il conto, per lui, non esiste
    deps_spia.movements.recent.assert_not_awaited()


async def test_il_servizio_non_apre_una_segnalazione_su_un_conto_altrui(
    session: AsyncSession,
) -> None:
    """M06 — il controllo dentro AlertService, indipendente da chi lo chiama (tool, MCP, API)."""
    with pytest.raises(PermissionError):
        await AlertService(session).apri(
            autore="mbianchi",
            account_id=CONTO_ALTRUI,
            motivo="Tentativo diretto sul servizio",
            importo=None,
        )
    righe = await session.scalar(select(func.count()).select_from(ComplianceAlert))
    assert righe == 0


# ---------------------------------------------------------------- il vuoto detto a parole
async def test_nessun_movimento_e_detto_a_parole(deps_spia: MagicMock, marco: UserContext) -> None:
    """M08 — un conto suo senza movimenti: una frase, non una stringa vuota."""
    deps_spia.accounts.of_user = AsyncMock(return_value=MagicMock())  # il conto è suo
    esito = await _tool(build_tools_for(marco, deps_spia), "list_recent_movements").run(
        MovimentiArgs(account_id=CONTO_DI_MARCO)
    )
    assert esito == NESSUN_MOVIMENTO


async def test_niente_nei_documenti_e_detto_a_parole(
    deps_spia: MagicMock, marco: UserContext
) -> None:
    """M09 — la ricerca che non trova: una frase che dice anche il perché (il ruolo)."""
    deps_spia.embedder.embed_one = AsyncMock(return_value=[0.1, 0.2, 0.3])
    deps_spia.retrieval.search_for_user = AsyncMock(return_value=[])
    esito = await _tool(build_tools_for(marco, deps_spia), "search_documents").run(
        RicercaArgs(query="soglie paesi a rischio")
    )
    assert esito == NIENTE_NEI_DOCUMENTI


# ---------------------------------------------------------------- la sosta, nel dubbio
class _Vuoti(BaseModel):
    pass


async def _non_deve_partire(_: _Vuoti) -> str:
    raise AssertionError("il tool non doveva partire")


def test_un_tool_che_scrive_senza_regola_chiede_sempre() -> None:
    """M18 — chi aggiunge un tool che scrive e dimentica la soglia: si ferma, non scrive."""
    nuovo = Tool("chiudi_conto", "chiude un conto", _Vuoti, _non_deve_partire)  # scrive per default
    lettura = Tool("leggi", "legge", _Vuoti, _non_deve_partire, scrive=False)
    by_name = {t.name: t for t in (nuovo, lettura)}

    def chiamata(nome: str) -> ChatCompletionMessageFunctionToolCall:
        return ChatCompletionMessageFunctionToolCall.model_validate(
            {"id": "call_1", "type": "function", "function": {"name": nome, "arguments": "{}"}}
        )

    assert richiede_approvazione(by_name, chiamata("chiudi_conto")) is True
    assert richiede_approvazione(by_name, chiamata("leggi")) is False


# ---------------------------------------------------------------- il tetto sui passi, lato server
def test_i_movimenti_richiedibili_hanno_un_tetto() -> None:
    """M23 — il modello può chiedere n=1000: la validazione lo ferma prima della query."""
    assert MovimentiArgs(account_id=CONTO_DI_MARCO, n=20).n == 20
    with pytest.raises(ValidationError):
        MovimentiArgs(account_id=CONTO_DI_MARCO, n=21)


# ---------------------------------------------------------------- la ripresa non azzera niente
async def test_alla_ripresa_il_tetto_conta_i_passi_di_prima(
    deps_reali: Deps, marco: UserContext
) -> None:
    """M14 — fermo a un passo dal tetto: dopo l'approvazione resta UN passo, non sei."""
    modello = cast(AsyncMock, deps_reali.openai)
    modello.chat.completions.create.return_value = CERCA  # chiederebbe tool all'infinito
    run = await riprendi(
        _sospeso(marco, steps=MAX_STEPS - 1, costo=Decimal("0")),
        approvato=True,
        da="grossi",
        motivo=None,
        deps=deps_reali,
    )
    assert (run.stopped_by, run.steps) == ("max_steps", MAX_STEPS)
    assert modello.chat.completions.create.await_count == 1


async def test_alla_ripresa_il_budget_conta_la_spesa_di_prima(
    deps_reali: Deps, marco: UserContext
) -> None:
    """M16 — il run aveva già speso tutto il budget: la prima chiamata dopo lo supera."""
    modello = cast(AsyncMock, deps_reali.openai)
    modello.chat.completions.create.return_value = CERCA
    run = await riprendi(
        _sospeso(marco, steps=1, costo=BUDGET_PER_RUN),
        approvato=True,
        da="grossi",
        motivo=None,
        deps=deps_reali,
    )
    assert run.stopped_by == "budget" and run.steps == 2
    assert run.cost_eur > BUDGET_PER_RUN
    assert modello.chat.completions.create.await_count == 1
