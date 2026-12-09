# src/lg/preferenze_parlate.py — strada B: l'operatore detta la preferenza, o la fa dimenticare
"""La richiesta arriva in testo libero; quello che si salva resta nell'insieme chiuso dello schema.

Il riconoscimento lo fa il codice, non il modello: si salva solo quando la frase è chiara.
- una preferenza STABILE («d'ora in poi», «sempre», «voglio», «preferisco») che parla delle
  RISPOSTE e nomina UN solo formato fra quelli ammessi: il valore si sceglie da FORMATI, la frase
  non si copia;
- «dimentica / cancella / azzera ... le mie preferenze»: la preferenza sparisce subito;
- tutto il resto non scrive niente: una negazione, due formati insieme, un formato che non esiste,
  una richiesta per questa volta sola («rispondimi in elenco»).

Il namespace è quello di memoria.namespace(user), con l'utente in closure: la frase non lo sceglie.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from langchain_core.messages import AIMessage
from langgraph.store.base import BaseStore

from src.auth.deps import UserContext
from src.lg import memoria

Formato = Literal["breve", "dettagliato"]

# i soli valori ammessi, con le parole che li indicano: lo schema di memoria.Preferenze
FORMATI: dict[Formato, re.Pattern[str]] = {
    "breve": re.compile(r"\b(brev[ei]|in breve|cort[ei]|sintetic\w*|concis\w*|poche righe)\b"),
    "dettagliato": re.compile(r"\b(elenc\w*|lista|dettagli\w*|complet[aeio]|per punti)\b"),
}
STABILE = re.compile(
    r"(d'ora in (poi|avanti)|da ora in (poi|avanti)|da adesso in poi|da qui in avanti"
    r"|\bsempre\b|\bin futuro\b|\bvoglio\b|\bpreferisco\b|\bricordati\b)"
)
# «rispondimi», «rispondi», «le risposte»: non «la risposta del cliente», che è un fatto
RISPOSTA = re.compile(r"\b(rispondimi|rispondi|risposte)\b")
NEGAZIONE = re.compile(r"\b(non|mai|niente|nessun\w*)\b")
DIMENTICA = re.compile(r"\b(dimentic\w*|cancell\w*|elimin\w*|azzer\w*|resett\w*)\b.*\bpreferenz")
DOMANDA_VERA = re.compile(r"\?|\bC-\d{5}\b|\bIT\d{2}[A-Z]\d{10,23}\b")

CONFERME = {
    "breve": "Ho salvato la tua preferenza: d'ora in poi risposte brevi.",
    "dettagliato": "Ho salvato la tua preferenza: d'ora in poi risposte in elenco, con i dati.",
    "dimentica": "Ho dimenticato le tue preferenze: da adesso le risposte sono quelle predefinite.",
}


@dataclass(frozen=True)
class Richiesta:
    azione: Literal["salva", "dimentica"]
    formato: Formato | None = None


def _normalizza(testo: str) -> str:
    return testo.lower().replace("’", "'").replace("`", "'")


def riconosci(testo: str) -> Richiesta | None:
    """La richiesta di preferenza nella frase, o None. Nel dubbio, None: non si scrive."""
    t = _normalizza(testo)
    if DIMENTICA.search(t):
        return Richiesta("dimentica")
    if not STABILE.search(t) or not RISPOSTA.search(t):
        return None  # non è una preferenza che dura, o non parla delle risposte
    if NEGAZIONE.search(t):
        return None  # «non voglio più risposte brevi» non dice quale formato vuole
    trovati = [f for f, parole in FORMATI.items() if parole.search(t)]
    if len(trovati) != 1:
        return None  # nessun formato ammesso, o due insieme: non si indovina
    return Richiesta("salva", trovati[0])


def solo_preferenza(testo: str) -> bool:
    """La frase chiede solo di ricordare o dimenticare: niente domanda, niente cliente o conto.
    Allora la conferma è la risposta, e il grafo della banca non parte (né si paga)."""
    return not DOMANDA_VERA.search(testo)


def con_conferma(conferma: str | None, risposta: str) -> str:
    """La conferma davanti alla risposta: l'operatore vede che la memoria è cambiata."""
    return f"{conferma}\n\n{risposta}" if conferma else risposta


def dopo_la_preferenza(state: Mapping[str, Any]) -> str:
    """Se la frase era solo una preferenza, il turno è già fatto: si va a potare."""
    return "pota" if state.get("solo_preferenza") else "turno"


async def applica(user: UserContext, store: BaseStore, testo: str) -> dict[str, Any]:
    """Il lavoro del nodo `preferenza`. L'utente arriva dalla closure della conversazione: il
    namespace lo sceglie il codice, qualunque nome compaia nella frase."""
    richiesta = riconosci(testo)
    if richiesta is None:
        return {"conferma": None, "solo_preferenza": False}
    if richiesta.azione == "dimentica":
        await memoria.dimentica(store, user)  # subito, non alla scadenza
        nuove = memoria.Preferenze()
        conferma = CONFERME["dimentica"]
    else:
        assert richiesta.formato is not None
        nuove = memoria.Preferenze(formato=richiesta.formato)  # il valore dall'insieme chiuso
        await memoria.salva(store, user, nuove)
        conferma = CONFERME[richiesta.formato]
    aggiornamento: dict[str, Any] = {
        "preferenze": nuove.model_dump(),  # vale già per la risposta di questo turno
        "conferma": conferma,
        "solo_preferenza": solo_preferenza(testo),
    }
    if aggiornamento["solo_preferenza"]:
        aggiornamento["messages"] = [AIMessage(conferma)]
        aggiornamento["turni"] = 1
    return aggiornamento
