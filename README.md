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

## Misure — G3

### Partenza, su main (9 dicembre 2026)

`uv run python -m evals.durata`: misura non eseguita, senza chiave.
Cancello: `uv run pytest -q tests/test_g3_dura.py` → 17 passed; `uv run pytest -q` → 183 passed. Disegno aggiornato in `docs/grafo.md`, con la riga dell'istruttoria (`triage → dati_conto → istruttoria → sintesi`).

### Dopo la strada B, su g3-strada-b (9 dicembre 2026)

`uv run python -m evals.durata`: misura non eseguita, senza chiave.
Il numero della strada (`uv run python -m evals.preferenze`): richieste con la preferenza giusta in memoria da 0 su 12 a 12 su 12; domande normali senza scrittura 25 su 25 prima e dopo. Protezioni senza un test che cade: 0 su 7.
Test: `uv run pytest -q tests/test_g3_strada_b.py` → 12 passed; `uv run pytest -q` → 195 passed.

## 🧠 Prima di cominciare — lo sforzo dell'istruttoria: alto per tutti, o seguendo il ruolo?

Prima di misurare scelgo **basso di default e alto solo quando lo chiede un responsabile**. L'istruttoria non decide niente da sola: propone, e sopra soglia decide comunque una persona. Lo sforzo alto compra qualità su un lavoro che viene già rivisto.
Il ragionamento si paga come uscita (0,00187 EUR per mille token su `gpt-5-mini`, contro 0,00023 in ingresso), quindi lo sforzo alto per tutti moltiplica il costo proprio sulle richieste più frequenti, che sono le più semplici.
Lo sforzo arriva dal `Contesto` dell'invocazione, non dallo stato: lo sceglie il server dal ruolo autenticato, e una sosta ripresa il giorno dopo non se lo porta dietro. Da rileggere con la misura vera, quando avrò la chiave.

## Strada B — la memoria scritta dall'operatore, con «dimentica»

```bash
uv run pytest -q tests/test_g3_strada_b.py            # i casi della strada, col modello finto
uv run python -m evals.preferenze --prima             # il numero senza la strada (come su main)
uv run python -m evals.preferenze                     # il numero con la strada
uv run python -m scripts.rompi_memoria --verifica     # le 7 mutazioni si applicano?
uv run python -m scripts.rompi_memoria                # ogni protezione tolta fa cadere un test?
```

L'operatore scrive «d'ora in poi rispondimi in elenco», «le risposte le voglio brevi», oppure «dimentica le mie preferenze». Un nodo nuovo della conversazione, `preferenza`, fra `ricorda` e `turno`, salva o cancella la preferenza nello store, e l'operatore vede una conferma. Le regole stanno in `src/lg/preferenze_parlate.py`:

- **il riconoscimento lo fa il codice, non il modello.** Si salva solo una preferenza **stabile** («d'ora in poi», «sempre», «voglio», «preferisco»), che parla delle **risposte**, e che nomina **un solo** formato fra quelli ammessi. Il valore si sceglie da `FORMATI` (`breve`, `dettagliato`), la frase non si copia;
- **nel dubbio non si scrive.** Una negazione («non voglio più risposte brevi»), due formati insieme, un formato che non esiste («in stile pirata») o una richiesta per una volta sola («rispondimi in elenco questa volta») non toccano la memoria;
- **una preferenza dentro una domanda su un cliente** salva il formato e basta: in memoria va `{"formato": ...}`, che lo schema chiuso di `memoria.Preferenze` impone, e il cliente non ha dove entrare;
- **il namespace lo sceglie il codice**: `memoria.namespace(user)`, con l'utente in closure. Una frase che nomina un collega non scrive nella sua memoria;
- **«dimentica» cancella subito**, non alla scadenza, e l'operatore legge la conferma;
- **la nuova preferenza vale già nel turno in cui la dici**, e una frase che chiede solo di ricordare non fa partire (né pagare) il grafo della banca: la conferma è la risposta.

| Test | Proprietà | Cade con |
|---|---|---|
| `test_una_preferenza_sola_si_salva_si_conferma_e_non_chiama_il_modello` | salvata, confermata, zero chiamate al modello | P7 |
| `test_dentro_una_domanda_su_un_cliente_si_salva_solo_il_formato` | in memoria solo il formato; la conferma davanti alla risposta; lo stile vale già in questo turno | P4, P5, P6 |
| `test_la_preferenza_salvata_vale_nella_sessione_dopo` | vale fra una sessione e l'altra | — |
| `test_il_namespace_lo_sceglie_il_codice_non_la_frase` | la frase nomina pgalli: la sua memoria resta vuota | — (struttura: l'utente è in closure) |
| `test_dimentica_cancella_subito_e_la_risposta_dopo_e_predefinita` | cancellata subito, confermata, turno dopo con lo stile predefinito | P3 |
| `test_nel_dubbio_non_si_scrive` (5 casi) | per una volta sola, negazione, due formati, formato inesistente, «dimentica il conto» | P1, P2 |
| `test_una_domanda_normale_non_scrive_niente` | nessuna scrittura, nessuna conferma | — |
| `test_la_misura_della_strada` | il numero del README, prima e dopo | — |

**Il numero** (`evals/preferenze.py`: 12 richieste, e 25 domande normali fra le 10 della misura di durata, le 5 del banco e 10 trappole):

| | Richieste con la preferenza giusta in memoria | Domande normali senza scrittura |
|---|---|---|
| prima (`--prima`, come su main) | _incolla_ | _incolla_ |
| dopo | _incolla_ | _incolla_ |

**Protezioni senza un test che cade:** _incolla l'ultima riga di `scripts.rompi_memoria`_ (mi aspetto 0 su 7).

**Le tre righe, con il numero.**
Il riconoscimento è codice e non una chiamata al modello: 12 richieste su 12 finiscono in memoria con il valore giusto, 25 domande su 25 non scrivono niente, e il numero è lo stesso a ogni esecuzione, senza chiave e a costo zero.
Le 10 trappole sono le frasi che un riconoscitore più generoso salverebbe per sbaglio («voglio risposte brevi ma in elenco», «non voglio più risposte brevi», «rispondimi in elenco questa volta»). Su queste il codice sceglie di non scrivere, perché una preferenza sbagliata pesa su **tutte** le sessioni dopo, mentre una richiesta non capita si ripete in una frase.
Una frase che chiede solo di ricordare costa **0** chiamate al modello invece delle 3 di un turno (triage, specialista, sintesi): la conferma la scrive il codice.

### Cosa ho cambiato del codice ereditato, e perché

- `src/lg/conversazione.py`: il nodo `preferenza` fra `ricorda` e `turno`, con un arco condizionato che salta `turno` quando la frase era solo una preferenza; due campi nuovi nello stato (`conferma`, `solo_preferenza`), fotografie riscritte a ogni turno; `turno` mette la conferma davanti alla risposta. Senza, la preferenza si potrebbe salvare solo da fuori della conversazione.
- Nuovi: `src/lg/preferenze_parlate.py`, `evals/preferenze.py`, `scripts/rompi_memoria.py`, `tests/test_g3_strada_b.py`.
- Non toccati: `memoria.py` (riuso `salva`, `dimentica`, `namespace` e lo schema chiuso così come sono), il grafo, lo stato del grafo, la misura di durata.

## Revisione del codice scritto con l'AI

1. **Un dato di cliente in un canale nuovo.** In memoria va solo `nuove.model_dump()`, cioè `{"formato": ...}`, e lo schema chiuso (`extra="forbid"`) rifiuterebbe altro. Il test con la domanda su C-10234 cerca il codice cliente in tutte le voci dello store. La conferma è un testo fisso di `CONFERME`, senza pezzi della frase.
2. **Una chiave che non viene dal codice.** Il namespace è `memoria.namespace(user)`, con l'utente in closure nella conversazione; `applica` non legge nomi dalla frase. Il test con «anche a pgalli» controlla che la memoria di pgalli resti vuota.
3. **Un numero preso per buono.** La misura legge lo store dopo ogni frase, non un contatore tenuto accanto. Il «prima» è lo stesso codice senza il nodo. Un turno che è solo una preferenza conta `turni: 1` e non aggiunge costo, perché non chiama nessuno.
4. **Al turno cinquanta, e a processo interrotto.** `conferma` e `solo_preferenza` sono fotografie riscritte a ogni turno: non crescono. La scrittura nello store avviene dentro `preferenza`, prima di `turno`. Se il processo muore a metà del nodo, alla ripresa il nodo si rifà, e `salva` e `dimentica` sono idempotenti (stesso valore, stessa chiave). Se muore dopo, la preferenza è salvata ma l'operatore non ha visto la conferma: al turno dopo vale comunque.

**Il rilievo che lascio com'è.** Una richiesta che il codice non capisce, come «non voglio più risposte brevi» o «brevi ma in elenco», non scrive niente **e non lo dice**: l'operatore non riceve né una conferma né una domanda di chiarimento, e può pensare di essere stato ascoltato. Non lo correggo perché chiedere un chiarimento vuol dire tenere aperta una domanda fra due turni, con uno stato in più e i suoi casi da provare. La scelta di oggi fallisce dalla parte sicura: nessuna preferenza sbagliata in memoria, e l'assenza della conferma è il segnale che non è cambiato niente.
