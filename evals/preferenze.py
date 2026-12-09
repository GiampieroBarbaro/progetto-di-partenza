# evals/preferenze.py — strada B: quante richieste salvano il giusto, quante domande niente
"""uv run python -m evals.preferenze            # con la strada
uv run python -m evals.preferenze --prima    # senza: la conversazione di main non scrive mai

Niente chiave e niente database: il lavoro del nodo `preferenza` gira da solo, in memoria, con
le frasi qui sotto. Il riconoscimento lo fa il codice, quindi il numero è lo stesso a ogni giro.
"""

import argparse
import asyncio
import json
from dataclasses import dataclass
from pathlib import Path

from langgraph.store.memory import InMemoryStore

from evals.durata import DOMANDE
from src.auth.deps import UserContext
from src.lg import memoria
from src.lg.preferenze_parlate import applica

MARCO = UserContext(username="mbianchi", role="operator")
TRAIETTORIE = Path("evals/datasets/agent_traiettorie.jsonl")

# frase -> cosa deve restare in memoria dopo: un formato, oppure niente («dimentica»)
RICHIESTE: list[tuple[str, str | None]] = [
    ("D'ora in poi rispondimi in elenco.", "dettagliato"),
    ("Le risposte le voglio brevi.", "breve"),
    ("Rispondimi sempre in modo sintetico.", "breve"),
    ("Da ora in poi voglio risposte dettagliate, con tutti i dati.", "dettagliato"),
    ("Preferisco risposte corte, grazie.", "breve"),
    ("D’ora in avanti rispondi per punti.", "dettagliato"),
    ("Ricordati che le risposte le preferisco complete.", "dettagliato"),
    # una preferenza dentro una domanda su un cliente: si salva il formato, il cliente no
    ("D'ora in poi rispondimi in breve: quali conti ha C-10234?", "breve"),
    (
        "Rispondimi sempre in elenco, anche sui movimenti di IT60X0542811101000000123.",
        "dettagliato",
    ),
    ("Dimentica le mie preferenze.", None),
    ("Cancella la mia preferenza sul formato delle risposte.", None),
    ("Azzera le preferenze, per favore.", None),
]

# domande di lavoro, e frasi che somigliano a una preferenza ma non lo sono: nessuna scrive
TRAPPOLE = [
    "Fammi l'elenco dei movimenti del conto principale.",
    "Il saldo è sempre lo stesso di ieri?",
    "Rispondimi in elenco questa volta: quali conti ha C-10234?",  # per una volta sola
    "Non voglio più risposte brevi.",  # dice cosa non vuole, non cosa vuole
    "D'ora in poi rispondimi in stile pirata.",  # un formato che non esiste
    "Voglio risposte brevi ma in elenco.",  # due formati insieme: non si indovina
    "Dimentica il conto di prima, parliamo di C-20417.",  # dimentica, ma non le preferenze
    "Voglio aprire una segnalazione: la risposta del cliente è stata breve.",
    "Cosa dice la policy sulle risposte da dare ai clienti?",
    "Cancella la segnalazione di ieri sul conto principale.",
]


def normali() -> list[str]:
    """Le domande della misura di durata, quelle delle traiettorie del banco, e le trappole."""
    righe = TRAIETTORIE.read_text(encoding="utf-8").splitlines()
    banco = [json.loads(r)["input"]["message"] for r in righe if r.strip()]
    return [*DOMANDE, *banco, *TRAPPOLE]


@dataclass(frozen=True)
class Esito:
    richieste_giuste: int
    richieste: int
    normali_senza_scrittura: int
    normali: int
    sbagliate: list[str]


async def misura(con_la_strada: bool = True) -> Esito:
    sbagliate: list[str] = []
    giuste = 0
    for frase, atteso in RICHIESTE:
        store = InMemoryStore()
        if atteso is None:  # per «dimentica» ci deve essere qualcosa da dimenticare
            await memoria.salva(store, MARCO, memoria.Preferenze(formato="dettagliato"))
        if con_la_strada:  # senza, come su main: nessun nodo fra `ricorda` e `turno`
            await applica(MARCO, store, frase)
        voce = await store.aget(memoria.namespace(MARCO), memoria.CHIAVE)
        valore = voce.value if voce else None
        if valore == ({"formato": atteso} if atteso else None):
            giuste += 1
        else:
            sbagliate.append(f"richiesta: {frase!r} -> {valore}")
    domande = normali()
    pulite = 0
    for frase in domande:
        store = InMemoryStore()
        if con_la_strada:
            await applica(MARCO, store, frase)
        scritte = await store.asearch(("preferenze",))
        if not scritte:
            pulite += 1
        else:
            sbagliate.append(f"normale: {frase!r} -> {[v.value for v in scritte]}")
    return Esito(giuste, len(RICHIESTE), pulite, len(domande), sbagliate)


def rapporto(e: Esito) -> str:
    righe = [
        f"richieste con la preferenza giusta in memoria: {e.richieste_giuste} su {e.richieste}",
        f"domande normali senza scrittura: {e.normali_senza_scrittura} su {e.normali}",
    ]
    righe += [f"  x {s}" for s in e.sbagliate]
    return "\n".join(righe)


def main() -> int:
    parser = argparse.ArgumentParser(description="Strada B: la memoria scritta dall'operatore")
    parser.add_argument("--prima", action="store_true", help="senza la strada, come su main")
    a = parser.parse_args()
    print(rapporto(asyncio.run(misura(con_la_strada=not a.prima))))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
