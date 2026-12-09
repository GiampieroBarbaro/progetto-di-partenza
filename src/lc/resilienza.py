# src/lc/resilienza.py — strada D: ritentare il modello principale, poi passare alla riserva
"""Un modello che non risponde non deve diventare una risposta finta, né un costo sbagliato.

Tre decisioni, ognuna con un test in tests/test_g1_strada_d.py:
- l'ordine: la riserva sta FUORI e i ritentativi DENTRO, così il principale si ritenta prima
  di passare alla riserva (il primo della lista avvolge gli altri);
- finiti i tentativi si solleva (`on_failure="error"`): con il default «continue» il middleware
  scrive da sé un messaggio dell'assistente, la riserva non scatta mai e la lettura dello stato
  lo scambierebbe per il tetto;
- il costo si calcola con il modello che ha risposto davvero, dal nome datato che il provider
  restituisce, e un nome che la tabella non ha è un errore, non un costo zero.
"""

import re
from collections.abc import Sequence
from decimal import Decimal
from typing import Any

from langchain.agents.middleware import (
    AgentMiddleware,
    ModelFallbackMiddleware,
    ModelRetryMiddleware,
)
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage

from src.agents.loop import PREZZI_PER_1K

# il provider risponde «gpt-4o-mini-2024-07-18»: la data in coda non è un altro listino
DATA_IN_CODA = re.compile(r"-\d{4}-\d{2}-\d{2}$")


def listino(nome: str) -> str:
    """La voce di PREZZI_PER_1K per il nome restituito dal provider, datato o no."""
    base = DATA_IN_CODA.sub("", nome)
    if base not in PREZZI_PER_1K:
        raise ValueError(f"Nessun prezzo per {nome!r}: il costo non sarebbe calcolabile.")
    return base


def modello_che_ha_risposto(m: AIMessage) -> str:
    """Il modello scritto nella risposta, non quello configurato: con la riserva sono diversi."""
    nome = m.response_metadata.get("model_name")
    if not isinstance(nome, str) or not nome:
        raise ValueError(
            "La risposta non dice quale modello l'ha data: il costo non è calcolabile."
        )
    return listino(nome)


def costo_reale(messaggi: Sequence[BaseMessage]) -> Decimal:
    """Il costo di un'esecuzione, risposta per risposta, ognuna al prezzo del suo modello."""
    totale = Decimal("0")
    for m in messaggi:
        if isinstance(m, AIMessage) and m.usage_metadata:  # solo le risposte del provider
            ingresso, uscita = PREZZI_PER_1K[modello_che_ha_risposto(m)]
            uso = m.usage_metadata
            totale += (uso["input_tokens"] * ingresso + uso["output_tokens"] * uscita) / 1000
    return totale


def middleware_resilienza(
    riserva: BaseChatModel | None, tentativi: int = 2, ritardo: float = 1.0
) -> list[AgentMiddleware[Any, Any]]:
    """I middleware da aggiungere all'agente. `ritardo=0` nei test: l'attesa non è la proprietà.

    Il modello principale va costruito con `modello_chat(..., max_retries=0)`: i tentativi
    dell'SDK si moltiplicherebbero con questi (3 x 3 = 9 chiamate prima della riserva).
    """
    ritenta = ModelRetryMiddleware(
        max_retries=tentativi,
        on_failure="error",  # finiti i tentativi si solleva: è così che la riserva lo vede
        initial_delay=ritardo,
        jitter=ritardo > 0,
    )
    if riserva is None:
        return [ritenta]
    # fuori la riserva, dentro i ritentativi: il principale si ritenta prima di cedere il posto
    return [ModelFallbackMiddleware(riserva), ritenta]
