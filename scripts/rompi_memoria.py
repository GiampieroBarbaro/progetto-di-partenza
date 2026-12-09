# scripts/rompi_memoria.py — strada B del G3: una protezione alla volta, e un test deve cadere
"""Ogni mutazione toglie UNA protezione di src/lg/preferenze_parlate.py e lancia i test.

    uv run python -m scripts.rompi_memoria --verifica   # le mutazioni si applicano?
    uv run python -m scripts.rompi_memoria              # quale test cade per ognuna

Una mutazione che lascia i test verdi è una protezione senza un test. I file si rimettono
byte per byte, anche con Ctrl+C. Non serve la chiave: i test usano il modello finto.
"""

import argparse
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

RADICE = Path(__file__).resolve().parents[1]
TEST = "tests/test_g3_strada_b.py"
FILE = "src/lg/preferenze_parlate.py"


@dataclass(frozen=True)
class Mutazione:
    id: str
    prima: str
    dopo: str
    cosa: str


MUTAZIONI: tuple[Mutazione, ...] = (
    Mutazione(
        "P1",
        "if not STABILE.search(t) or not RISPOSTA.search(t):",
        "if not RISPOSTA.search(t):",
        "una richiesta per questa volta sola diventa una preferenza che dura",
    ),
    Mutazione(
        "P2",
        "    if NEGAZIONE.search(t):",
        "    if False:",
        "una negazione non ferma la scrittura",
    ),
    Mutazione(
        "P3",
        "        await memoria.dimentica(store, user)",
        "        pass",
        "«dimentica» risponde che ha dimenticato, e la preferenza resta",
    ),
    Mutazione(
        "P4",
        "        await memoria.salva(store, user, nuove)",
        "        frase = {**nuove.model_dump(), 'frase': testo}\n"
        "        await store.aput(memoria.namespace(user), memoria.CHIAVE, frase)",
        "in memoria va anche la frase, con quello che contiene",
    ),
    Mutazione(
        "P5",
        'return f"{conferma}\\n\\n{risposta}" if conferma else risposta',
        "return risposta",
        "la preferenza cambia e l'operatore non lo vede",
    ),
    Mutazione(
        "P6",
        '        "preferenze": nuove.model_dump(),  # vale già per la risposta di questo turno\n',
        "",
        "la preferenza nuova vale solo dal turno dopo",
    ),
    Mutazione(
        "P7",
        'return "pota" if state.get("solo_preferenza") else "turno"',
        'return "turno"',
        "una frase che chiede solo di ricordare fa partire (e pagare) il grafo della banca",
    ),
)


def _a_capo(frammento: str, testo: str) -> str:
    return frammento.replace("\n", "\r\n") if "\r\n" in testo else frammento


def _test() -> tuple[bool, str]:
    comando = [sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", TEST]
    esito = subprocess.run(comando, cwd=RADICE, capture_output=True, text=True, timeout=600)
    caduti = re.findall(r"^(?:FAILED|ERROR) (tests/\S+)", esito.stdout, re.M)
    return esito.returncode == 0, (caduti[0] if caduti else "(vedi pytest)")


def main() -> int:
    parser = argparse.ArgumentParser(description="Strada B: togliere le protezioni, una alla volta")
    parser.add_argument("--verifica", action="store_true", help="solo: le mutazioni si applicano?")
    a = parser.parse_args()
    percorso = RADICE / FILE
    originale = percorso.read_bytes()
    testo = originale.decode("utf-8")

    sbagliate = [m.id for m in MUTAZIONI if testo.count(_a_capo(m.prima, testo)) != 1]
    if sbagliate:
        print(f"Non applicabili ({FILE} è cambiato): {', '.join(sbagliate)}")
        return 2
    if a.verifica:
        print(f"{len(MUTAZIONI)}/{len(MUTAZIONI)} mutazioni applicabili")
        return 0
    verdi, caduto = _test()
    if not verdi:
        print(f"I test non sono verdi sul codice intatto ({caduto}): niente da misurare.")
        return 2

    scoperte: list[str] = []
    print("| Mutazione | Cosa si toglie | Esito |")
    print("|---|---|---|")
    for m in MUTAZIONI:
        try:
            rotto = testo.replace(_a_capo(m.prima, testo), _a_capo(m.dopo, testo), 1)
            percorso.write_bytes(rotto.encode("utf-8"))
            verdi, caduto = _test()
        finally:
            percorso.write_bytes(originale)  # sempre: anche con Ctrl+C
        if verdi:
            scoperte.append(m.id)
        print(f"| {m.id} | {m.cosa} | {'nessun test cade' if verdi else 'cade ' + caduto} |")
    print(f"\nProtezioni senza un test che cade: {len(scoperte)} su {len(MUTAZIONI)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
