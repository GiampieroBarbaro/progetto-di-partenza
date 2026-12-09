# lipari-bank-ai

L'assistente AI di LipariBank per gli operatori di filiale: un servizio FastAPI su Postgres con pgvector, con un RAG sulle policy della banca filtrato per ruolo, un agente con cinque tool legati all'operatore che chiede, una sosta per l'approvazione di un responsabile prima di una segnalazione alla Compliance sopra soglia, un server MCP, e un harness che misura le risposte.

## Avvio

Servono Docker e [uv](https://docs.astral.sh/uv/). Python 3.12 lo installa uv.

```bash
# 1. Postgres con pgvector, e il database dei test
docker run -d --name lipari-pg -e POSTGRES_USER=lipari -e POSTGRES_PASSWORD=lipari \
  -e POSTGRES_DB=lipari_ai -p 5432:5432 pgvector/pgvector:pg16
docker exec lipari-pg psql -U lipari -d lipari_ai -c "create database lipari_ai_test"

# 2. la configurazione: copia l'esempio e compila i valori che elenca
cp .env.example .env

# 3. dipendenze, schema, dati di sviluppo
uv sync
uv run alembic upgrade head
uv run python -m scripts.seed_users
uv run python -m scripts.seed_accounts

# 4. il servizio, e la sonda
uv run uvicorn src.main:app --port 8000
curl -s localhost:8000/health        # "status":"UP"

# 5. da un secondo terminale, col servizio acceso: i documenti nell'indice
uv run python -m scripts.ingest_docs
```

Il caricamento dei documenti calcola gli embedding con il modello configurato, quindi chiede la chiave API nel `.env`. Le credenziali degli utenti di sviluppo sono in `scripts/seed_users.py`, e valgono solo sulla tua macchina.

## Test e controlli

```bash
uv run pytest -q          # sul database lipari_ai_test
uv run mypy .
uv run ruff check . && uv run ruff format --check .
uv run python -m evals.runner   # l'harness: chiama il modello vero, e costa
```

I test non chiamano nessun modello: usano i finti di `tests/finti.py`.

## Dove sono le cose

| Cartella | Cosa |
|---|---|
| `src/api/` | gli endpoint: chat, consulenza sulle policy, agente, conti, movimenti, autenticazione |
| `src/agents/` | il ciclo dell'agente scritto a mano, i tool, la sosta per l'approvazione, il supervisor, il client MCP |
| `src/services/` | retrieval con i permessi, RAG con le citazioni, ingestione, categorizzazione |
| `liparibank_mcp/` | il server MCP, che verifica l'identità da un token firmato |
| `evals/` | l'harness, i casi in `datasets/`, il cancello con le soglie |
| `data/docs/` | il corpus: le sottocartelle dicono chi può leggere (`compliance_only/`) |

## Lettura del POC

Il POC (`g1-poc-fornitore/poc_fornitore.py`) non è stato modificato. Senza chiave non ho potuto far rispondere il modello. Il retriever però gira da solo, e per la seconda domanda restituisce:

```
$env:OPENAI_API_KEY = "x"
uv run python -c "from poc_fornitore import retriever; print(retriever.invoke('Un bonifico verso il Venezuela da 12.000 euro: cosa devo sapere?'))"
```

→ per primo il passaggio `aml_controparti_venezuela` (`visibilita: compliance_only`), con 3 parole in comune con la domanda; poi un passaggio di `commissioni_bonifico`, con 1. Per la terza domanda (il mutuo) non restituisce niente, e al modello arriva «(nessun documento rilevante trovato)».

### 1. Il flusso, dall'ultimo pezzo al primo

Alla fine esce una stringa: il solo testo della risposta del modello, senza i token, senza il modello che ha risposto e senza i documenti usati.
Quel testo arriva dal messaggio del modello, che riceve due messaggi già compilati: le istruzioni di sistema e una richiesta con il contesto e la domanda.
I due messaggi li compila il modello del prompt, che vuole un dizionario con due voci: il contesto e la domanda.
Il contesto è un blocco di testo con l'identificativo di ogni passaggio fra parentesi quadre, costruito dai passaggi che la ricerca ha trovato; la domanda è la stringa di partenza, intatta.
All'inizio c'è solo la stringa dell'operatore, che si divide in due: una copia va alla ricerca, l'altra prosegue così com'è.

### 2. Le due chiavi del dizionario

Le due chiavi ricevono la stessa stringa, ma il prompt ne vuole due cose diverse. In `context` serve il testo dei documenti, quindi la stringa passa dal retriever e poi dalla formattazione. In `question` serve la domanda così com'è, e `RunnablePassthrough` la lascia passare intatta.
Invertendole, il prompt riceverebbe come «contesto» la domanda nuda e come «domanda» il blocco dei passaggi: il modello non avrebbe documenti da cui rispondere, e per il vincolo del prompt direbbe che il contesto non contiene la risposta, oppure risponderebbe al testo dei documenti come se fosse la domanda. Nessun errore lo segnalerebbe: le chiavi hanno i nomi giusti, ma i contenuti sono scambiati.

### 3. La seconda domanda: chi doveva poterlo leggere

Il passaggio che risponde alla domanda sul Venezuela ha `visibilita: compliance_only`, e dice in chiaro che sono in corso tre istruttorie e che la loro esistenza «non si comunica al cliente né agli sportelli». Doveva leggerlo solo la Compliance. Il POC lo dà a chiunque chieda, compreso un operatore di sportello, che potrebbe ripeterlo al cliente e bruciare l'istruttoria.

Manca l'informazione su **chi sta chiedendo**. La catena riceve una stringa sola, la domanda: il ruolo non c'è, e il retriever cerca su tutto il corpus. Il metadato `visibilita` c'è, ma nessuno lo legge. Il punto giusto per farla entrare è il **retriever, prima del modello**, filtrando dentro la ricerca: un passaggio che arriva nel contesto è già una fuoriuscita, qualunque cosa il prompt dica poi al modello.

Nel repository quel punto esiste già: `RetrievalService.search_for_user(query_vec, role, ...)` in `src/services/retrieval_service.py:77`. Il filtro sui livelli visibili al ruolo sta dentro la query SQL (righe 89-91, `visible_to(role)`), quindi il database non restituisce nemmeno i passaggi che quel ruolo non può vedere. La catena della giornata ci arriva con il ruolo preso dall'utente autenticato (`evals/implementazioni.py`, la funzione `recupera` dentro `Catena.rispondi`), non dalla domanda. Lo prova `test_la_catena_non_porta_al_modello_un_documento_che_il_ruolo_non_vede`.

### 4. La citazione

Non la garantisce niente. Il prompt la chiede e il modello di solito la scrive, ma è una richiesta, non un vincolo: il modello può citare una fonte che non era nel contesto, o una che c'era ma non ha usato.
E a valle non la può controllare nessuno. `StrOutputParser` restituisce una stringa, e i documenti recuperati sono rimasti dentro la catena: sono serviti a costruire il contesto e poi sono stati persi. Chi riceve la risposta ha un testo con delle parentesi quadre e niente con cui confrontarle.
Per controllarla servono due cose che il POC non ha: i passaggi recuperati nell'uscita, accanto alla risposta, e le fonti come campo, non dentro la prosa. La catena del repository fa così: in `src/lc/catena.py` l'uscita porta `passaggi` e una `RispostaCitata` con la lista `fonti`, e `fonti_verificate` tiene solo quelle che il retrieval ha dato davvero.

### 5. Il requisito che cambia: riformulare e riprovare, una volta

Il ciclo andrebbe nel ramo del contesto: al posto del retriever, una funzione che cerca, controlla se il risultato è vuoto, chiede al modello una riformulazione e cerca di nuovo. A quel punto la catena non si legge più da sinistra a destra. Il dizionario in cima nasconde una seconda chiamata al modello e una decisione, il costo per domanda non è più fisso (una o due ricerche, una o due chiamate), e dall'uscita, che resta una stringa, non si capisce se la riformulazione c'è stata né cosa ha cercato.

Se a decidere quante ricerche fare fosse il modello, non sarebbe più una catena ma un agente con la ricerca fra i tool. Cambierebbero tre cose. Il numero di ricerche non lo decide più il codice, quindi serve un tetto esplicito. Il costo varia da domanda a domanda e va misurato sulle domande vere. E il comportamento va verificato sulla traiettoria (quali tool, quanti passi, come finisce), non solo sulla risposta. In cambio, l'agente regge le domande in cui la seconda ricerca dipende da quello che ha trovato la prima, che una catena con una ricerca fissa sbaglia per costruzione.

## Misure — G1

### Partenza, su main (9 dicembre 2026)

`uv run python -m evals.confronto`: misura non eseguita, senza chiave (il comando si ferma con «Manca OPENAI_API_KEY: il modello non è configurato»).
Cancello: `uv run pytest -q tests/test_g1_langchain.py` → 14 passed; `uv run pytest -q` → 135 passed.

## 🧠 Prima di cominciare — catena o agente, per le domande di policy

Prima di misurare: in produzione metto la **catena** per le domande di sola policy. Fa una ricerca e una chiamata, ha un costo fisso, e `fonti_verificate` scarta ogni fonte che il retrieval non ha dato.
L'**agente** lo tengo per le domande che mescolano dati del conto e regole, dove la catena sbaglia per costruzione: non ha i tool dei conti, e nel cancello passa 1 caso su 3.
Da rileggere dopo la misura con la chiave: se l'agente sulle domande di policy costa poco più della catena e cita meglio, cambio idea e lo scrivo qui.

## Strada D — ritentativi e modello di riserva

```bash
uv run pytest -q tests/test_g1_strada_d.py              # i casi della strada, col modello finto
uv run python -m scripts.rompi_resilienza --verifica    # le 5 mutazioni si applicano?
uv run python -m scripts.rompi_resilienza               # ogni protezione tolta fa cadere un test?
uv run python -m evals.confronto                        # con la chiave: c'è anche «agente+riserva»
```

`src/lc/resilienza.py` aggiunge all'agente due middleware: `ModelRetryMiddleware` ritenta il modello principale, `ModelFallbackMiddleware` passa a `gpt-4o` quando i tentativi finiscono. Il costo si calcola con il modello che ha risposto davvero. I tre casi sono test con il modello finto, che fallisce dove dice il test (un 500 è un modello che non risponde):

| Test | Proprietà | Cade con |
|---|---|---|
| `test_il_principale_si_ritenta_prima_di_passare_alla_riserva` | due 500 e poi la risposta: risponde il principale, la riserva non viene chiamata | R1 (ordine invertito), R5 (nessun ritentativo) |
| `test_finiti_i_tentativi_risponde_la_riserva_e_si_paga_al_suo_prezzo` | il principale non risponde mai: risponde la riserva, l'esito è `model` e non un tetto, il costo è quello di gpt-4o | R2 (`on_failure="continue"`), R3 (costo col modello configurato), R4 (nome datato) |
| `test_un_ritentativo_non_riscrive_la_segnalazione` | approvata la segnalazione, il modello cade dopo il tool: si ritenta la chiamata al modello, non il tool. Una riga, un'esecuzione | — (proprietà strutturale: il middleware avvolge solo la chiamata al modello) |
| `test_il_nome_datato_si_riconduce_al_listino_e_uno_sconosciuto_si_ferma` | `gpt-4o-mini-2024-07-18` → `gpt-4o-mini`; un modello ignoto è un errore, non un costo zero | R4 |
| `test_i_middleware_sono_nell_ordine_giusto` | la riserva avvolge i ritentativi | R1 |

**Le tre righe, con il numero.**
L'ordine conta: con la riserva fuori e i ritentativi dentro, il principale fa 3 tentativi prima di cedere. Invertito, cede al primo errore, e ogni risposta della riserva costa **16,4 volte** in ingresso e **16,25 volte** in uscita (`PREZZI_PER_1K`: 0,0023 contro 0,00014 e 0,0091 contro 0,00056 EUR per mille token).
Il costo letto dal modello configurato sbaglierebbe proprio di quel fattore, e proprio quando la riserva scatta: per questo si legge `model_name` dalla risposta, e un nome che il listino non ha ferma il calcolo.
I tentativi stanno solo nel middleware (`modello_chat(..., max_retries=0)`): con i 2 dell'SDK sotto i 2 del middleware, il principale farebbe **9** chiamate invece di 3 prima della riserva.

**Protezioni senza un test che cade:** _incolla l'ultima riga di `scripts.rompi_resilienza`_ (mi aspetto 0 su 5).

### Cosa ho cambiato del codice ereditato, e perché

- `src/lc/agente.py`: `costruisci_agente` accetta `extra`, i middleware della strada messi in coda. Senza, la resilienza andrebbe scritta in una copia dell'agente, e il confronto misurerebbe due agenti diversi.
- `evals/implementazioni.py`: `AgentePrebuilt` accetta `riserva`, `tentativi` e `nome`, e calcola il costo con `costo_reale`. Con un modello solo il numero non cambia, perché `gpt-4o-mini` risponde come `gpt-4o-mini-…` e il listino lo riconduce; con la riserva, quello di prima era sbagliato.
- `evals/confronto.py`: una quarta implementazione, «agente+riserva», sugli stessi casi.
- Non toccati: il ciclo, i tool, la catena, `src/lc/strumenti.py`, `src/lc/modelli.py`, i 14 test della giornata.

## Revisione del codice scritto con l'AI

1. **Un `when` che si fida degli argomenti.** La strada non aggiunge `when`: la sosta resta `quando()` di `src/lc/strumenti.py`, che valida prima di decidere. Un ritentativo rimanda la stessa richiesta al modello, e una chiamata che il modello propone dopo passa di nuovo dal `when`.
2. **Un messaggio che sembra una risposta.** Era proprio il rischio di questa strada: con il default `on_failure="continue"`, `ModelRetryMiddleware` scrive un `AIMessage` di errore senza `usage_metadata`, la riserva non scatta e `come_e_finita` lo legge come `max_steps`. Corretto con `on_failure="error"`, provato dal secondo test (R2).
3. **Una fonte o un permesso presi per buoni.** La riserva cambia solo il modello: i tool sono gli stessi, costruiti per l'operatore nella closure, quindi un cliente di un altro portafoglio resta invisibile anche quando risponde `gpt-4o`. La catena non ha riserva, e il suo costo resta col modello configurato.
4. **Il carico e l'interruzione.** Con il provider giù per tutti, ogni richiesta fa 3 chiamate al principale (con attesa crescente da 1 secondo e jitter, così i ritentativi non partono tutti insieme) e poi una a `gpt-4o`: a mille richieste al minuto, il carico sul provider guasto si triplica. Un'interruzione a metà esecuzione rifà solo la chiamata al modello: un tool già eseguito resta nello stato e non riparte (terzo test).

**Il rilievo che lascio com'è.** Nessun interruttore e nessun budget in euro sulla riserva: se il principale è giù per un'ora, tutte le richieste passano a `gpt-4o` a 16 volte il prezzo, e l'agente LangChain conta le chiamate (`ModelCallLimitMiddleware`), non gli euro come `BUDGET_PER_RUN` nel ciclo. Non lo correggo qui perché un budget in euro per l'agente è un middleware nuovo, con i suoi test e la sua misura: è un'altra strada, non una riga di questa.

### Dopo la strada D, su g1-strada-d (9 dicembre 2026)

`uv run python -m evals.confronto`: misura non eseguita, senza chiave. Il delta resta da fare quando avrò la chiave OpenAI, prima su main e poi qui.
Test: `uv run pytest -q tests/test_g1_strada_d.py` → 5 passed; `uv run pytest -q` → 140 passed. Mutazioni: 0 protezioni su 5 senza un test che cade.