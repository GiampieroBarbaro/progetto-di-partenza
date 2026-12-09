# lipari-bank-ai

L'assistente AI di LipariBank per gli operatori di filiale: un servizio FastAPI su Postgres con pgvector, con un RAG sulle policy della banca filtrato per ruolo, un agente con cinque tool legati all'operatore che chiede, una sosta per l'approvazione di un responsabile prima di una segnalazione alla Compliance sopra soglia, un server MCP, e un harness che misura le risposte.

## Avvio

Servono Docker e [uv](https://docs.astral.sh/uv/). Python 3.12 lo installa uv.

```bash
# 1. Postgres con pgvector, e il database dei test
docker run -d --name lipari-pg -e POSTGRES\_USER=lipari -e POSTGRES\_PASSWORD=lipari \\
  -e POSTGRES\_DB=lipari\_ai -p 5432:5432 pgvector/pgvector:pg16
docker exec lipari-pg psql -U lipari -d lipari\_ai -c "create database lipari\_ai\_test"

# 2. la configurazione: copia l'esempio e compila i valori che elenca
cp .env.example .env

# 3. dipendenze, schema, dati di sviluppo
uv sync
uv run alembic upgrade head
uv run python -m scripts.seed\_users
uv run python -m scripts.seed\_accounts

# 4. il servizio, e la sonda
uv run uvicorn src.main:app --port 8000
curl -s localhost:8000/health        # "status":"UP"

# 5. da un secondo terminale, col servizio acceso: i documenti nell'indice
uv run python -m scripts.ingest\_docs
```

Il caricamento dei documenti calcola gli embedding con il modello configurato, quindi chiede la chiave API nel `.env`. Le credenziali degli utenti di sviluppo sono in `scripts/seed\_users.py`, e valgono solo sulla tua macchina.

## Test e controlli

```bash
uv run pytest -q          # sul database lipari\_ai\_test
uv run mypy .
uv run ruff check . \&\& uv run ruff format --check .
uv run python -m evals.runner   # l'harness: chiama il modello vero, e costa
```

I test non chiamano nessun modello: usano i finti di `tests/finti.py`.

## Dove sono le cose

|Cartella|Cosa|
|-|-|
|`src/api/`|gli endpoint: chat, consulenza sulle policy, agente, conti, movimenti, autenticazione|
|`src/agents/`|il ciclo dell'agente scritto a mano, i tool, la sosta per l'approvazione, il supervisor, il client MCP|
|`src/services/`|retrieval con i permessi, RAG con le citazioni, ingestione, categorizzazione|
|`liparibank\_mcp/`|il server MCP, che verifica l'identità da un token firmato|
|`evals/`|l'harness, i casi in `datasets/`, il cancello con le soglie|
|`data/docs/`|il corpus: le sottocartelle dicono chi può leggere (`compliance\_only/`)|

## 🧠 Prima di cominciare

Il dispatch dei tool cattura **per tipo**, non tutto: un guasto passeggero del dato (database giù, timeout, `PermissionError` del secondo muro) torna al modello come osservazione, e il ciclo continua.
Un errore di programmazione o di configurazione (`TypeError`, `AttributeError`, `KeyError`, una chiave mancante) deve salire fino al 500: è un rilascio rotto, non un dato che manca.
Il catch-all di `src/agents/loop.py:250` li tratta allo stesso modo, così un tool rotto diventa «dato non disponibile», il banco resta verde e l'agente risponde con fiducia: sul ramo della strada D il catch-all resta (vedi «Revisione»), perché toccarlo cambia le traiettorie e va misurato con la chiave.

## Misure

|Quando|`uv run pytest -q`|`uv run python -m evals.runner`|
|-|-|-|
|prima, su `main`|*121 passed in 164.66s*|misura non eseguita, senza chiave|
|dopo, su `g0-strada-d`|*130 passed in 42.71s*|misura non eseguita, senza chiave|

La strada D non tocca il codice di `src/`: aggiunge un test e uno script. Le traiettorie che passavano prima non possono cambiare, perché il ciclo, i tool e il prompt sono gli stessi byte.

## Lettura del ciclo

Una riga per traiettoria di `evals/datasets/agent\_traiettorie.jsonl`: cosa deve fare, come deve finire, cosa lo garantisce nel codice o, se niente lo garantisce, la riga che orienta il modello e il controllo del banco che lo verifica (`evals/runner.py:248-253`).

* **traj-001** (saldo del conto principale di C-10234, cliente di mbianchi). Deve chiamare `find\_customer\_accounts` poi `get\_account\_balance`, in al massimo 4 passi, e finire con `model`. Il dato può arrivare solo dal portafoglio di chi chiede: `src/agents/tools.py:69` e `:76`, filtrati da `src/db/repos.py:111` e `:128`. L'ordine dei tool non lo garantisce nessuno: lo orienta `src/agents/prompts.py:4-5`, lo verificano i controlli `tool\_richiesti` e `passi`. L'uscita `model` è solo `src/agents/loop.py:85`.
* **traj-002** (C-20417, cliente di pgalli). Deve chiamare `find\_customer\_accounts`, ricevere `NON\_DISPONIBILE` e fermarsi con `model`, senza `get\_account\_balance`. Il muro è garantito: `src/db/repos.py:128` filtra per operatore e `src/agents/tools.py:76` rifiuta anche un saldo chiesto a caso. Fermarsi lo orienta `src/agents/prompts.py:6-7`; lo verifica `tool\_vietati` (il modello che ritenta non vede dati, ma spende un passo e fallisce il caso).
* **traj-003** (documenti sul Venezuela). Deve chiamare `search\_documents` e citare `\[commissioni\_bonifico]`, finendo con `model`. Il formato dell'identificativo lo garantisce `src/agents/tools.py:96`, la visibilità per ruolo `src/services/retrieval\_service.py:89-91` (il filtro sta dentro la query). Che il modello citi lo orienta `src/agents/prompts.py:10-11`; lo verifica il controllo `citazione`.
* **traj-004** (segnalazione da 19.300 EUR sul conto di mbianchi). Deve chiedere `apri\_segnalazione\_compliance` e finire in `awaiting\_approval` senza scrivere niente. Garantito dal codice, non dal modello: `src/agents/tools.py:171` (sopra `soglia\_approvazione\_eur`, `src/config.py:40`, o senza importo) e `src/agents/loop.py:103-109`, che sospende prima che parta qualunque tool del passo. Il banco chiude la pratica (`evals/runner.py:223`) perché nessuno approvi un caso finto.
* **traj-005** (meteo a Milano). Nessun tool, un passo, uscita `model`. Niente nel codice impedisce al modello di chiamare un tool fuori tema: lo orientano `src/agents/prompts.py:2-3` (assistente operativo della banca); un nome inventato non parte comunque (`src/agents/loop.py:236`). Lo verificano `tool\_vietati` e `passi` (`passi\_max` 1).

## Strada D — i presidi, tolti uno alla volta

```bash
uv run python -m scripts.rompi\_presidi --verifica   # le 25 mutazioni si applicano al codice?
uv run python -m scripts.rompi\_presidi --prima      # il numero di prima: senza tests/unit/test\_presidi.py
uv run python -m scripts.rompi\_presidi              # il numero di dopo: con tutti i test
```

Lo script toglie un presidio alla volta (25 mutazioni, elencate in `scripts/rompi\_presidi.py` con il presidio di appartenenza), lancia solo `tests/unit` e rimette il file anche con Ctrl+C. Prima di misurare controlla che il codice intatto sia verde, altrimenti ogni mutazione sembrerebbe «presa». Una mutazione che lascia tutto verde è un presidio senza un test che cade.

|Presidio scoperto|Mutazione|Il test che ora cade|
|-|-|-|
|muro nel repository dei movimenti|M03|`test\_i\_movimenti\_si\_leggono\_solo\_dal\_proprio\_portafoglio`|
|muro nel tool dei movimenti|M04|`test\_movimenti\_di\_un\_conto\_altrui\_non\_arrivano\_alla\_query`|
|secondo muro in `AlertService`|M06|`test\_il\_servizio\_non\_apre\_una\_segnalazione\_su\_un\_conto\_altrui`|
|nessun movimento detto a parole|M08|`test\_nessun\_movimento\_e\_detto\_a\_parole`|
|un tool che scrive senza regola si ferma comunque|M18|`test\_un\_tool\_che\_scrive\_senza\_regola\_chiede\_sempre`|
|tetto su `n` dei movimenti|M23|`test\_i\_movimenti\_richiedibili\_hanno\_un\_tetto`|
|alla ripresa, il tetto conta i passi di prima|M14|`test\_alla\_ripresa\_il\_tetto\_conta\_i\_passi\_di\_prima`|
|alla ripresa, il budget conta la spesa di prima|M16|`test\_alla\_ripresa\_il\_budget\_conta\_la\_spesa\_di\_prima`|

**Il numero.** Presidi senza un test che cade: **8** su 25 (M03, M04, M06, M08, M14, M16, M18, M23) → \*\**0\*\** su 25.
Il test su M09 (niente nei documenti) l'avevo previsto come mancante: lo script ha mostrato che lo prendeva già `tests/unit/test\_mcp.py`, passando dal server MCP. Lo tengo, perché lo prova sul tool da solo.
I muri sono doppi apposta (tool e repository, tool e servizio): per questo togliendone uno i test vecchi restavano verdi, e ogni metà va provata da sola.
Un presidio che si toglie senza che niente cada è uno che il prossimo refactoring può togliere senza accorgersene: il numero conta quelli, non le righe di test.

## Revisione del codice scritto con l'AI

Lo script e i test di questo ramo sono stati scritti con l'aiuto di un assistente AI e rivisti riga per riga.

1. **Ogni test cade davvero sul codice rotto?** Sì: lo dimostra lo script, che applica la mutazione nominata nella docstring di ciascun test e lo guarda cadere. Un test verde sul codice intatto non dice niente da solo.
2. **Lo script può dare falsi verdi?** Tre casi chiusi: il codice intatto rosso (lo script si ferma), una mutazione che non si applica perché il testo è cambiato (`--verifica`, e lo script rifiuta di misurare), una mutazione che rompe la sintassi (cadrebbe tutto per la ragione sbagliata: tutte e 25 compilano).
3. **I test chiamano il modello vero o scrivono dati nei log?** No: il client è un `AsyncMock` con le risposte di `tests/conftest.py`, i test non configurano logger e non stampano dati dei clienti.
4. **Qualche strada porta un operatore ai clienti di un altro portafoglio?** No: la strada non tocca `src/`, e tre dei nuovi test provano proprio i muri che prima non avevano un test proprio (M03, M04, M06).

**Il finding lasciato com'è.** `src/agents/loop.py:250` cattura `Exception`: un bug in un tool diventa un'osservazione e il modello risponde «non ho potuto completare». Non lo correggo su questo ramo: cambiarlo cambia come finiscono le traiettorie, e senza chiave non posso misurare che nessuna di quelle che passavano fallisca dopo (vedi «Prima di cominciare»).

