# scripts/rompi_http.py — strada B: si toglie una protezione alla volta, e un test deve cadere
"""Ogni mutazione toglie UNA protezione di src/api/grafo.py e lancia i test della strada.

    uv run python -m scripts.rompi_http --verifica   # le mutazioni si applicano?
    uv run python -m scripts.rompi_http              # quale test cade per ognuna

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
TEST = "tests/test_g2_strada_b.py"
FILE = "src/api/grafo.py"


@dataclass(frozen=True)
class Mutazione:
    id: str
    prima: str
    dopo: str
    cosa: str


MUTAZIONI: tuple[Mutazione, ...] = (
    Mutazione(
        "H1",
        "if stato.username == approvatore.username:",
        "if False:",
        "chi ha chiesto l'azione può deciderla",
    ),
    Mutazione(
        "H2",
        "    if not vinta:",
        "    if False:",
        "la decisione non vale una volta sola: chi perde l'UPDATE condizionato riprende lo stesso",
    ),
    Mutazione(
        "H3",
        "richiedente, deps, llm, llm_triage, saver,",
        "approvatore, deps, llm, llm_triage, saver,",
        "il grafo della ripresa costruito per chi decide, non per chi aveva chiesto",
    ),
    Mutazione(
        "H4",
        "return None if ruolo is None else UserContext(username=stato.username, role=ruolo)",
        "return UserContext(username=stato.username, role=stato.role)",
        "il ruolo letto dalla riga della sosta, non dall'anagrafica di oggi",
    ),
    Mutazione(
        "H5",
        "    approvato: StrictBool",
        "    approvato: bool",
        '"true" e 1 accettati come un sì',
    ),
    Mutazione(
        "H6",
        'if (await grafo.aget_state(config)).next != ("chiedi",):',
        "if False:",
        "si riprende senza controllare che la sosta sia davvero in attesa",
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
