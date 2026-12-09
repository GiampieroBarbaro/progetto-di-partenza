# scripts/rompi_presidi.py — strada D: un presidio tolto alla volta, e quale test cade
"""Ogni mutazione toglie UN presidio del ciclo, lancia i test di tests/unit e rimette il file.

    uv run python -m scripts.rompi_presidi --verifica   # le mutazioni si applicano?
    uv run python -m scripts.rompi_presidi --prima         # senza i test della strada D
    uv run python -m scripts.rompi_presidi                 # con tutti i test di tests/unit

Una mutazione che lascia i test verdi è un presidio senza un test che cade: il numero della
strada è quanti sono, prima e dopo. I file si ripristinano sempre, anche con Ctrl+C.
"""

import argparse
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

RADICE = Path(__file__).resolve().parents[1]
TEST_DELLA_STRADA = "tests/unit/test_presidi.py"


@dataclass(frozen=True)
class Mutazione:
    id: str
    presidio: str
    file: str
    prima: str  # il testo che c'è, una sola volta nel file
    dopo: str  # il testo che lo sostituisce: il presidio tolto
    cosa: str


MUTAZIONI: tuple[Mutazione, ...] = (
    # ---------------------------------------------------------------- il muro
    Mutazione(
        "M01",
        "muro",
        "src/db/repos.py",
        ".where(Account.id == account_id, Customer.operator == username)\n        )",
        ".where(Account.id == account_id)\n        )",
        "AccountRepository.of_user senza il filtro sul portafoglio",
    ),
    Mutazione(
        "M02",
        "muro",
        "src/db/repos.py",
        ".where(Customer.id == customer_id, Customer.operator == username)",
        ".where(Customer.id == customer_id)",
        "AccountRepository.of_customer senza il filtro sul portafoglio",
    ),
    Mutazione(
        "M03",
        "muro",
        "src/db/repos.py",
        ".where(Account.id == account_id, Customer.operator == username)\n"
        "            .order_by(Movement.booking_date.desc())",
        ".where(Account.id == account_id)\n            .order_by(Movement.booking_date.desc())",
        "MovementRepository.recent senza il filtro sul portafoglio",
    ),
    Mutazione(
        "M04",
        "muro",
        "src/agents/tools.py",
        "        if await deps.accounts.of_user(user.username, a.account_id) is None:\n"
        '            return rifiuta("list_recent_movements", a.account_id)',
        '        if False:\n            return rifiuta("list_recent_movements", a.account_id)',
        "il tool dei movimenti non controlla il conto prima della query",
    ),
    Mutazione(
        "M05",
        "muro",
        "src/agents/tools.py",
        "        if await deps.accounts.of_user(user.username, a.account_id) is None:\n"
        '            return rifiuta("apri_segnalazione_compliance", a.account_id)',
        "        if False:\n"
        '            return rifiuta("apri_segnalazione_compliance", a.account_id)',
        "il tool della segnalazione non controlla il conto prima di scrivere",
    ),
    Mutazione(
        "M06",
        "muro",
        "src/services/alerts.py",
        "        if operatore != autore:",
        "        if False:",
        "AlertService.apri senza il secondo controllo sul portafoglio",
    ),
    Mutazione(
        "M07",
        "muro",
        "src/agents/approval.py",
        "richiedente = UserContext(username=stato.username, role=stato.role)",
        "richiedente = UserContext(username=da, role=stato.role)",
        "alla ripresa i tool si costruiscono per chi approva, non per chi ha chiesto",
    ),
    # ---------------------------------------------------------------- il vuoto detto a parole
    Mutazione(
        "M08",
        "vuoto",
        "src/agents/tools.py",
        "            return NESSUN_MOVIMENTO",
        '            return ""',
        "nessun movimento restituito come stringa vuota",
    ),
    Mutazione(
        "M09",
        "vuoto",
        "src/agents/tools.py",
        "            return NIENTE_NEI_DOCUMENTI",
        '            return ""',
        "nessun documento restituito come stringa vuota",
    ),
    Mutazione(
        "M10",
        "vuoto",
        "src/agents/tools.py",
        "        return NON_DISPONIBILE\n",
        '        return ""\n',
        "il rifiuto del muro restituito come stringa vuota",
    ),
    Mutazione(
        "M11",
        "vuoto",
        "src/agents/loop.py",
        'return "vuoto" if esito in tool.senza_dati else "ok"',
        'return "ok"',
        "nel log ogni risposta senza dati conta come esito pieno",
    ),
    # ---------------------------------------------------------------- l'errore come osservazione
    Mutazione(
        "M12",
        "errore",
        "src/agents/loop.py",
        "    except Exception as e:",
        "    except ZeroDivisionError as e:",
        "l'eccezione di un tool sale invece di tornare al modello",
    ),
    # ---------------------------------------------------------------- il tetto sui passi
    Mutazione(
        "M13",
        "passi",
        "src/agents/loop.py",
        "for _ in range(max_steps - run.steps):",
        "for _ in range(max_steps * 10 - run.steps):",
        "il tetto sui passi moltiplicato per dieci",
    ),
    Mutazione(
        "M14",
        "passi",
        "src/agents/loop.py",
        "for _ in range(max_steps - run.steps):",
        "for _ in range(max_steps):",
        "alla ripresa il tetto non conta i passi fatti prima della sosta",
    ),
    # ---------------------------------------------------------------- il budget
    Mutazione(
        "M15",
        "budget",
        "src/agents/loop.py",
        "        if run.cost_eur > BUDGET_PER_RUN:",
        "        if False:",
        "il controllo sul budget tolto",
    ),
    Mutazione(
        "M16",
        "budget",
        "src/agents/approval.py",
        "cost_eur=Decimal(stato.cost_eur),",
        'cost_eur=Decimal("0"),',
        "alla ripresa il costo già speso riparte da zero",
    ),
    # ---------------------------------------------------------------- la sosta per l'approvazione
    Mutazione(
        "M17",
        "sosta",
        "src/agents/loop.py",
        "in_attesa = [c for c in chiamate if richiede_approvazione(by_name, c)]",
        "in_attesa = [c for c in chiamate if False]",
        "nessuna chiamata va mai in attesa",
    ),
    Mutazione(
        "M18",
        "sosta",
        "src/agents/loop.py",
        "return tool.serve_approvazione is None or tool.serve_approvazione(args)",
        "return tool.serve_approvazione is not None and tool.serve_approvazione(args)",
        "un tool che scrive e non dichiara una regola non chiede l'approvazione",
    ),
    Mutazione(
        "M19",
        "sosta",
        "src/agents/registry.py",
        "    scrive: bool = True",
        "    scrive: bool = False",
        "un tool che non dichiara se scrive è trattato come uno in lettura",
    ),
    Mutazione(
        "M20",
        "importo mancante",
        "src/agents/tools.py",
        "return a.importo is None or a.importo > settings.soglia_approvazione_eur",
        "return a.importo is not None and a.importo > settings.soglia_approvazione_eur",
        "una segnalazione senza importo non chiede l'approvazione",
    ),
    # ---------------------------------------------------------------- chi decide
    Mutazione(
        "M21",
        "chi chiede non decide",
        "src/api/agent.py",
        "    if stato.username == approvatore.username:",
        "    if False:",
        "chi ha chiesto l'azione può approvarla",
    ),
    Mutazione(
        "M22",
        "una decisione sola",
        "src/db/runs.py",
        '.where(AgentRunState.id == run_id, AgentRunState.status == "awaiting_approval")',
        ".where(AgentRunState.id == run_id)",
        "la decisione si scrive anche su un run che non è più in attesa",
    ),
    # ---------------------------------------------------------- presidi in più, trovati leggendo
    Mutazione(
        "M23",
        "tetto lato server",
        "src/agents/tools.py",
        "n: int = Field(default=5, ge=1, le=20,",
        "n: int = Field(default=5, ge=1, le=1000,",
        "il massimo dei movimenti richiedibili alzato da 20 a 1000",
    ),
    Mutazione(
        "M24",
        "log",
        "src/agents/loop.py",
        '        return "<omessi>"',
        "        return argomenti",
        "gli argomenti di un tool che scrive finiscono nel log",
    ),
    Mutazione(
        "M25",
        "log",
        "src/agents/loop.py",
        'campo: v if isinstance(v, int | float) else f"{len(str(v))} car. #{impronta(str(v))}"',
        "campo: v",
        "nel log il valore degli argomenti al posto della loro impronta",
    ),
)


def _test(senza_strada: bool) -> tuple[bool, str]:
    """I test di tests/unit, fermandosi al primo che cade. (verdi?, primo test caduto)"""
    comando = [sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", "tests/unit"]
    if senza_strada:
        comando.append(f"--ignore={TEST_DELLA_STRADA}")
    esito = subprocess.run(comando, cwd=RADICE, capture_output=True, text=True, timeout=900)
    caduti = re.findall(r"^(?:FAILED|ERROR) (tests/\S+)", esito.stdout, re.M)
    return esito.returncode == 0, (caduti[0] if caduti else "")


def _a_capo(frammento: str, testo: str) -> str:
    """Il frammento con gli a capo del file: su Windows un checkout può avere CRLF."""
    return frammento.replace("\n", "\r\n") if "\r\n" in testo else frammento


def _controlla(m: Mutazione) -> str | None:
    """None se la mutazione si applica; altrimenti perché no."""
    testo = (RADICE / m.file).read_bytes().decode("utf-8")
    quante = testo.count(_a_capo(m.prima, testo))
    return None if quante == 1 else f"il testo da mutare compare {quante} volte in {m.file}"


def main() -> int:
    parser = argparse.ArgumentParser(description="Strada D: rompere i presidi, uno alla volta")
    parser.add_argument("--prima", action="store_true", help=f"senza {TEST_DELLA_STRADA}")
    parser.add_argument("--verifica", action="store_true", help="solo: le mutazioni si applicano?")
    parser.add_argument("--solo", nargs="*", default=None, help="solo queste mutazioni (es. M03)")
    a = parser.parse_args()
    scelte = [m for m in MUTAZIONI if a.solo is None or m.id in a.solo]

    problemi: dict[str, str] = {}
    for m in scelte:
        if (perche := _controlla(m)) is not None:
            problemi[m.id] = perche
    for mid, p in problemi.items():
        print(f"{mid}: NON APPLICABILE — {p}")
    if a.verifica:
        print(f"{len(scelte) - len(problemi)}/{len(scelte)} mutazioni applicabili")
        return 1 if problemi else 0
    if problemi:
        print("Il codice non è quello atteso: correggi le mutazioni prima di misurare.")
        return 2

    verdi, caduto = _test(a.prima)
    if not verdi:
        print(f"I test non sono verdi sul codice intatto ({caduto}): niente da misurare.")
        return 2

    righe: list[tuple[Mutazione, str]] = []
    for m in scelte:
        percorso = RADICE / m.file
        originale = percorso.read_bytes()  # i byte: si rimettono identici, fine riga compresi
        inizio = time.monotonic()
        try:
            testo = originale.decode("utf-8")
            rotto = testo.replace(_a_capo(m.prima, testo), _a_capo(m.dopo, testo), 1)
            percorso.write_bytes(rotto.encode("utf-8"))
            verdi, caduto = _test(a.prima)
        finally:
            percorso.write_bytes(originale)  # sempre: anche con Ctrl+C
        esito = "nessun test cade" if verdi else f"cade {caduto or '(vedi pytest)'}"
        righe.append((m, esito))
        print(f"{m.id} {m.presidio:22} {esito}  ({time.monotonic() - inizio:.0f}s)", flush=True)

    scoperti = [m for m, esito in righe if esito == "nessun test cade"]
    print()
    print("| Mutazione | Presidio | Cosa si toglie | Esito |")
    print("|---|---|---|---|")
    for m, esito in righe:
        print(f"| {m.id} | {m.presidio} | {m.cosa} | {esito} |")
    print()
    quali = "con i test della strada" if not a.prima else "senza i test della strada"
    print(f"Presidi senza un test che cade, {quali}: {len(scoperti)} su {len(righe)}")
    if scoperti:
        print("  " + ", ".join(m.id for m in scoperti))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
