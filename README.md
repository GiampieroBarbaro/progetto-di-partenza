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

## Misure — G2

### Partenza, su main (9 dicembre 2026)

`uv run python -m evals.confronto`: misura non eseguita, senza chiave.
Cancello: `uv run pytest -q tests/test_g2_langgraph.py` → 31 passed; `uv run pytest -q` → 166 passed. Disegno in `docs/grafo.md`, da `uv run python -m scripts.disegna_grafo`: ogni riga di `PERCORSI` è un cammino del disegno, e `instrada` non compare perché sceglie gli archi.

### Dopo la strada B, su g2-strada-b (9 dicembre 2026)

`uv run python -m evals.confronto`: misura non eseguita, senza chiave. Per questa strada il delta sono i test dei due endpoint: 0 prima (gli endpoint non esistevano), 11 verdi dopo. Protezioni senza un test che cade: 1 su 6 alla prima esecuzione, 0 su 6 dopo.
Test: `uv run pytest -q tests/test_g2_strada_b.py` → 11 passed; `uv run pytest -q` → 177 passed.

## 🧠 Prima di cominciare — il grafo per tutto, o il ciclo per le domande semplici?

Prima di misurare scelgo **il ciclo per le domande semplici e il grafo solo per le segnalazioni**. Sul saldo il grafo paga triage, specialista e sintesi: nel test del banco fa 5 chiamate, dove il caso ne ammette 4.
Sulle segnalazioni l'ordine (conto, poi policy, poi proposta e sosta) è quello che la Compliance pretende, e lì il grafo lo garantisce il codice, non il modello: vale le chiamate in più.
Una base di codice sola sarebbe più semplice, ma il costo in più cadrebbe proprio sulle domande più frequenti. Da rileggere con la misura vera, quando avrò la chiave.

## Strada B — la decisione via HTTP

```bash
uv run python -m scripts.servi                         # il servizio (su Windows: il loop che psycopg accetta)
uv run pytest -q tests/test_g2_strada_b.py             # i test dei due endpoint, col modello finto
uv run python -m scripts.rompi_http --verifica         # le 6 mutazioni si applicano?
uv run python -m scripts.rompi_http                    # ogni protezione tolta fa cadere un test?
```

Due endpoint, in `src/api/grafo.py`:

- `POST /api/ai/grafo`, per l'operatore autenticato. Esegue il grafo e restituisce la risposta, oppure la sosta con il suo payload, il `run_id` e il thread. La sosta va in coda in `agent_runs` (stato `awaiting_approval`, marcata come sosta del grafo).
- `POST /api/ai/grafo/{run_id}/decisione`, solo per `compliance_lead` e `risk_lead`, con corpo `{"approvato": true|false, "motivo": "..."}`. L'ordine dei controlli è questo, e ogni passo è una regola:
  1. la riga c'è ed è del grafo (404);
  2. chi ha chiesto non decide (403);
  3. chi aveva chiesto è ancora in anagrafica, e il grafo si rifà **per lui, con il ruolo riletto da `app_users`**, non con quello di chi decide né con quello scritto nella riga (409);
  4. il grafo è davvero fermo su `chiedi`: una ripresa su un thread che non aspetta non dà errori e non fa niente, quindi si controlla **prima** di consumare la decisione (409);
  5. la decisione si scrive con l'UPDATE condizionato di `RunRepository.decidi`, **prima** di riprendere: di due clic ne vince uno (409);
  6. si riprende con `{"approvato", "da", "motivo"}`, e la riga si chiude `done` o `rejected`.

Il thread non arriva mai dal chiamante: è `richiedente:run_id`, ricomposto dalla riga. `agent_runs.id` è un uuid di 36 caratteri, e il thread non ci starebbe (`mbianchi:` più 36 fa 45). `approvato` è `StrictBool`: `"true"`, `1` e `"sì"` sono un 422, e il nodo `chiedi` ricontrolla comunque che sia un `True` vero.

| Test | Proprietà | Cade con |
|---|---|---|
| `test_la_sosta_torna_con_il_payload_e_il_thread_e_non_scrive` | la sosta torna con payload, run_id di 36 caratteri e thread; nessuna scrittura; la riga è in coda | — |
| `test_approvata_scrive_una_volta_e_una_seconda_decisione_e_un_409` | approvata scrive una riga; la seconda decisione è un 409 | H3 (grafo costruito per chi decide) |
| `test_chi_chiede_non_decide` | lverdi chiede e prova a decidere: 403, decisione non consumata | H1 |
| `test_un_operatore_non_decide` | un operatore non decide: 403 | — (`require_role` del repository) |
| `test_due_decisioni_insieme_una_sola_ripresa` | due clic insieme: `[200, 409]`, una riga, una ripresa | — (nello stesso processo la seconda la ferma già il controllo sulla sosta) |
| `test_chi_perde_l_update_condizionato_non_riprende` | la gara stretta: l'altro clic ha vinto l'UPDATE ma il grafo è ancora su `chiedi`; 409, nessuna scrittura, il grafo non riparte | H2 |
| `test_respinta_non_scrive` | respinta: nessuna riga, stato `rejected` | — |
| `test_una_decisione_che_non_e_un_booleano_vero_e_un_422` | `"true"`, `1`, `"sì"` → 422, la sosta resta in attesa | H5 |
| `test_una_ripresa_su_un_thread_che_non_aspetta_non_consuma_la_decisione` | checkpoint assente: 409 e riga ancora in attesa; dove la sosta c'è, la decisione vale ancora | H6 |
| `test_il_ruolo_di_chi_aveva_chiesto_si_rilegge_dall_anagrafica` | la riga dice `compliance_lead`, l'anagrafica `operator`: vince l'anagrafica; chi non c'è più → nessuna ripresa | H4 |
| `test_il_servizio_monta_i_due_endpoint` | i due percorsi sono nell'app vera | — |

**Protezioni senza un test che cade:** 1 su 6 alla prima esecuzione, **0 su 6** dopo l'undicesimo test (`uv run python -m scripts.rompi_http`).

La prima esecuzione di `scripts.rompi_http` ha trovato un falso verde: togliendo l'UPDATE condizionato (H2) nessun test cadeva. Nel test dei due clic, nello stesso processo, il primo riprende il grafo prima che il secondo controlli lo stato, e il secondo lo ferma il controllo sulla sosta (H6): la protezione di H2 non veniva mai messa alla prova. L'undicesimo test ricrea la gara stretta in modo deterministico, e ora H2 cade.

Alla seconda esecuzione H2 è caduta per prima su `test_due_decisioni_insieme_una_sola_ripresa`: quel test vede la gara solo quando i tempi lo permettono, ed è per questo che alla prima era rimasto verde. La garanzia è `test_chi_perde_l_update_condizionato_non_riprende`, che la gara la costruisce invece di sperarla.

**Le tre righe, con il numero.**
La decisione si scrive con l'UPDATE condizionato prima di riprendere: quando l'altro clic ha già vinto e il grafo è ancora fermo, il test dà 409, zero scritture e zero riprese. Senza, l'idempotenza del tool terrebbe comunque **1** segnalazione, ma il grafo ripartirebbe **2** volte, con due sintesi pagate e due firme sulla stessa sosta.
Il controllo che il grafo sia fermo su `chiedi` viene prima della decisione: invertito, una ripresa su un checkpoint che non c'è consumerebbe la decisione e lascerebbe la riga in `running` per sempre, cioè **1** pratica persa per ogni ripresa a vuoto.
Il thread si ricompone da chi aveva chiesto (`richiedente:run_id`, **45** caratteri contro i **36** di `agent_runs.id`). Il chiamante non può puntare la decisione sulla sosta di un altro: decide su un `run_id`, e il thread lo sceglie il server.

### Cosa ho cambiato del codice ereditato, e perché

- `src/main.py`: il router del grafo in più (`app.include_router(grafo.router)`). Senza, i due endpoint esisterebbero solo nei test.
- Nuovi: `src/api/grafo.py`, `scripts/servi.py` (su Windows `uvicorn` avviato semplice usa il loop che psycopg rifiuta, e il checkpointer su Postgres non si aprirebbe), `scripts/rompi_http.py`, `tests/test_g2_strada_b.py`.
- Non toccati: il grafo, lo stato, il ciclo, l'endpoint della sosta scritta a mano, `RunRepository` (riuso `sospendi`, `get`, `decidi` e `chiudi` così come sono).

## Revisione del codice scritto con l'AI

1. **Un campo di storia senza reducer.** La strada non aggiunge campi allo stato: la decisione entra con `Command(resume=...)` e la scrive solo `chiedi` in `decisione`, che è una fotografia, e una fotografia non va sommata. Lo storico delle firme sta in `agent_runs.decisions`, che `decidi` allunga senza riscrivere.
2. **Qualcosa prima della sosta.** L'endpoint non aggiunge nodi con `interrupt`. Però in `esegui` la riga in coda si scrive **dopo** che il grafo si è fermato: se il processo muore fra il checkpoint e `sospendi`, la sosta esiste nel checkpointer ma nessuno la vede in coda. Non scrive niente (fallisce chiuso), ma resta orfana.
3. **Una decisione presa per buona.** `approvato` è `StrictBool` all'ingresso, e `chiedi` accetta solo un `True` vero. Il payload della sosta lo costruisce il nostro nodo e torna al client così com'è. Ho trovato invece un punto nel codice ereditato: l'endpoint della sosta scritta a mano (`/api/ai/agent/{run_id}/approve`) non distingue le righe del grafo. Su una di queste consumerebbe la decisione e poi fallirebbe con un 500, senza scrivere niente.
4. **Il carico e l'interruzione.** A mille richieste al minuto, ogni richiesta ricostruisce il grafo e i due agenti specialisti, e tutte passano da **una** connessione psycopg del checkpointer (`from_conn_string`), non da un pool: sotto carico è la coda. Se il processo muore fra `decidi` e la fine della ripresa, la riga resta `running` e il grafo fermo su `chiedi`: nessuno può più decidere, perché la riga non è più in attesa.

**Il rilievo che lascio com'è.** La riga che resta `running` quando il processo muore a metà ripresa. Non la correggo qui perché servirebbe un recupero, cioè un lavoro che trova le righe `running` con il grafo ancora fermo su `chiedi` e le rimette in attesa, con un test che uccide il processo a metà: è un'altra estensione. E il difetto fallisce chiuso: la segnalazione non viene scritta due volte né senza decisione, al massimo non viene scritta.
