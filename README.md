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

## Scoperta — G4

Il server pubblicato (`uv run python -m liparibank_mcp.pubblico`), chiamato senza token:

```
> curl.exe -si http://127.0.0.1:8200/mcp
HTTP/1.1 401 Unauthorized
date: Wed, 09 Dec 2026 15:45:09 GMT
server: uvicorn
content-length: 0
www-authenticate: Bearer resource_metadata="http://127.0.0.1:8200/.well-known/oauth-protected-resource/mcp"
```

I metadati a quell'indirizzo:

```
> curl.exe -s http://127.0.0.1:8200/.well-known/oauth-protected-resource/mcp
{"resource":"http://127.0.0.1:8200/mcp","authorization_servers":["http://127.0.0.1:8000/"],"scopes_supported":["conti:leggi","policy:leggi"],"bearer_methods_supported":["header"],"resource_name":"LipariBank, conti e procedure"}
```

Il 401 dice dove leggere come entrare; i metadati dicono per quale risorsa deve essere il token (`resource`, che è l'audience pretesa dal server), chi lo emette (`authorization_servers`) e quali scope esistono. L'emittente qui non è un server di autorizzazione OAuth completo: il token si ottiene con lo scambio `POST /api/auth/token-mcp`, e il messaggio di fastmcp che, con un token non valido, suggerisce di registrare di nuovo il client parla della registrazione dinamica, che questo server non offre.

## Misure — G4

### Partenza, su main (9 dicembre 2026)

```
> uv run python -m evals.superficie
client | ruolo | tool visti | che scrivono | agente A2A
agente-compliance | compliance_lead | nessuno | 0 | sì
agente-compliance | operator | nessuno | 0 | sì
agente-compliance | risk_lead | nessuno | 0 | no
assistente-filiale | compliance_lead | search_policy v2/1 | 0 | sì
assistente-filiale | operator | find_customer_accounts, get_account_balance, search_policy v2/1 | 0 | sì
assistente-filiale | risk_lead | search_policy v2/1 | 0 | no
supporto-procedure | compliance_lead | search_policy v2/1 | 0 | no
supporto-procedure | operator | search_policy v2/1 | 0 | no
supporto-procedure | risk_lead | search_policy v2/1 | 0 | no
coppie client-ruolo: 9 · tool esposti in tutto: 8
```

Cancello: `uv run pytest -q tests/test_g4_pubblicare.py` → 42 passed; `uv run pytest -q` → 225 passed. Password di sviluppo ruotata: `SEED_PASSWORD` nel `.env`, `uv run python -m scripts.seed_users --ruota`; il login con la password pubblicata risponde 401, quello con la nuova restituisce il token.

### Dopo la strada C, su g4-strada-c (9 dicembre 2026)

```
> uv run python -m evals.superficie
client | ruolo | tool visti | che scrivono | agente A2A
agente-compliance | compliance_lead | nessuno | 0 | sì
agente-compliance | operator | nessuno | 0 | sì
agente-compliance | risk_lead | nessuno | 0 | no
assistente-filiale | compliance_lead | search_policy v2/1 | 0 | sì
assistente-filiale | operator | find_customer_accounts, get_account_balance v2/1, search_policy v2/1 | 0 | sì
assistente-filiale | risk_lead | search_policy v2/1 | 0 | no
supporto-procedure | compliance_lead | search_policy v2/1 | 0 | no
supporto-procedure | operator | search_policy v2/1 | 0 | no
supporto-procedure | risk_lead | search_policy v2/1 | 0 | no
coppie client-ruolo: 9 · tool esposti in tutto: 8
```

**La riga che cambia:** `assistente-filiale | operator`, da `get_account_balance` a `get_account_balance v2/1`. Il saldo si serve in due versioni, la 2 (con `iban`) e la 1 (con `account_id`, fino al 31 marzo 2027), e lo vede solo chi lo vedeva prima: la filiale con l'operatore. Nessun client nuovo, nessun tool in più (8 prima e dopo), nessuno che scrive.
Test: `uv run pytest -q tests/test_g4_strada_c.py` → 8 passed; `uv run pytest -q` → 233 passed.

## 🧠 Prima di cominciare — il saldo al supporto: uno scope in più, o una domanda alla filiale?

Prima di misurare scelgo **l'agente A2A**: il supporto chiede alla filiale, e non vede mai un saldo. La riga del supporto nella superficie resta `search_policy` e basta, per ogni ruolo. È la tabella che l'auditor legge, e «il supporto non legge saldi» resta vero per costruzione, non per come viene usato.
Con lo scope in più il client del supporto (`supporto-procedure`) passerebbe da 1 a 3 tool per l'operatore, e la sua superficie diventerebbe quella della filiale. La differenza fra i due team sarebbe solo il nome del client.
L'integrazione costa di più, ma il confine di responsabilità è scritto: la filiale decide cosa risponde al cliente che chiama. Da rileggere se il volume di queste richieste rende la delega troppo lenta.

## Strada C — una versione che rompe

```bash
uv run pytest -q tests/test_g4_strada_c.py              # i casi della strada
uv run python -m scripts.rompi_versioni --verifica      # le 4 mutazioni si applicano?
uv run python -m scripts.rompi_versioni                 # ogni protezione tolta fa cadere un test?
uv run python -m evals.superficie                       # la superficie, con le due versioni del saldo
```

**Il cambio.** `get_account_balance` versione 2 si chiama con `iban` invece di `account_id`, e l'argomento deve avere la forma di un IBAN della banca. Con la versione 1 un codice cliente passato per sbaglio (`C-10234`) risponde «Non risulta nel portafoglio di questo operatore», che fa pensare al conto di un altro operatore. Con la 2 è un errore di argomenti, che dice cosa manca. La 1 resta servita, identica, fino al **31 marzo 2027**.

**Perché il cambio sta negli argomenti e non nella risposta.** Un client fastmcp legge l'elenco dei tool, che mostra la versione più alta, e valida il risultato di ogni chiamata con lo schema d'uscita che ha letto lì. Se la 2 cambiasse la forma della risposta sotto lo stesso nome, un client che chiede la 1 riceverebbe la forma della 1 e la validerebbe con lo schema della 2: «Invalid structured content». Per questo le due versioni hanno argomenti diversi e lo **stesso** schema d'uscita, e un test lo controlla.

**La data.** La dismissione della 1 sta sul tool (`meta={"dismessa_dal": ...}`), `come_e_fatto` la legge dai tool registrati, e la voce di registry la ripete in `dismissioni`. Il test le confronta, quindi cambiarne una sola lo fa cadere. Il test controlla anche che la data sia futura: il 1° aprile 2027 cade, ed è il promemoria per togliere la versione 1.

**Il numero del server.** Passa da 2.0.0 a **3.0.0**, perché chi chiamava `get_account_balance` senza versione adesso riceve la 2 e i suoi argomenti non valgono più. È un cambio che rompe, e la versione del server lo dichiara.

| Test | Proprietà | Cade con |
|---|---|---|
| `test_il_client_nuovo_chiede_il_saldo_con_l_iban` | senza versione si chiama la 2, con l'IBAN e con lo stesso muro | — |
| `test_un_codice_cliente_non_e_un_iban_nella_2_e_un_conto_altrui_nella_1` | il motivo del cambio: `C-10234` è un errore di argomenti nella 2, un «non risulta» nella 1 | V2 |
| `test_il_client_vecchio_che_chiede_la_1_ottiene_la_1` | dopo aver letto l'elenco, la 1 si chiede e risponde come prima | V4 |
| `test_il_client_vecchio_che_non_dice_la_versione_si_rompe` | il prezzo del cambio: senza versione, i vecchi argomenti sono un errore, e nessun saldo esce per sbaglio | — |
| `test_le_due_versioni_rispondono_nella_stessa_forma` | argomenti diversi, schema d'uscita identico | V1 |
| `test_la_convivenza_ha_una_data_e_la_voce_la_ripete` | la data sul tool e nella voce coincidono, è futura, e la versione più alta non scade | V3 |
| `test_un_doppione_senza_versione_di_un_tool_versionato_ferma_l_avvio` | un `get_account_balance` senza versione accanto alla 1 e alla 2 non si registra: l'avvio si ferma | — (la regola è di fastmcp, il test la tiene ferma) |
| `test_la_superficie_mostra_le_due_versioni_del_saldo` | il saldo, in due versioni, lo vede solo la filiale con l'operatore | — |

**Protezioni senza un test che cade:**0 su 4**. V4 (la versione 1 senza numero) cade già sul primo test che apre il server: fastmcp rifiuta un tool senza versione accanto a uno versionato, e il server non parte..

**Le tre righe, con il numero.**
La convivenza dura **112 giorni** (dal 9 dicembre 2026 al 31 marzo 2027), scritti come data sul tool e nella voce di registry, e il test che le lega cade se ne cambia una sola o se la data passa.
Lo schema d'uscita resta lo stesso fra le due versioni, quindi **tutti** i client fastmcp che chiedono la 1 continuano a funzionare. Con un cambio della forma sotto lo stesso nome, si sarebbero rotti tutti.
La superficie resta di **8** tool esposti in **9** coppie client-ruolo: cambia una sola riga (filiale, operatore), che ora mostra `get_account_balance v2/1`. Una versione nuova non deve allargare chi vede cosa.

### Cosa ho cambiato del codice ereditato, e perché

- `liparibank_mcp/pubblico.py`: `get_account_balance` diventa versione 1, identica a prima, più la data di dismissione nel `meta`; si aggiunge la versione 2 con `iban`; `come_e_fatto` legge anche le date di dismissione; `VERSIONE` passa a 3.0.0. Senza, la 2 non potrebbe convivere con la 1, e la data non sarebbe legata al server.
- `registry/server.json`: versione 3.0.0, `get_account_balance` fra le `versioni_servite`, e le `dismissioni`. È la voce che deve dire il vero sul server.
- `tests/test_g4_pubblicare.py`, tre punti: il test del muro chiama il saldo con `iban`, perché senza versione si chiama la 2; il test della superficie si aspetta `get_account_balance v2/1` nella riga della filiale. È il delta della superficie, come la consegna prevede.
  Il test dei nomi doppi registrava un secondo `get_account_balance` senza versione: adesso che quel tool ha le versioni, fastmcp lo rifiuta con un altro messaggio («Either version all components or none»). Il doppione diventa `find_customer_accounts`, che non ha versioni, così il test prova la stessa cosa di prima; il caso del tool versionato lo prova un test della strada.
- `pyproject.toml` e `uv.lock`: `types-jsonschema` fra le dipendenze di sviluppo. I test della strada importano gli strumenti di `test_g4_pubblicare.py`, quindi mypy strict controlla anche quel file, che usa `jsonschema`.
- Nuovi: `tests/test_g4_strada_c.py`, `scripts/rompi_versioni.py`.

## Revisione del codice scritto con l'AI

1. **Un token che vale troppo.** La strada non tocca i token: la 2 chiede lo stesso scope della 1 (`conti:leggi`), e nessun client vede il saldo se prima non lo vedeva (lo controlla il test sulla superficie).
2. **Un'identità che non viene dal token.** La 2 passa da `_esegui`, che legge l'operatore dal token verificato con `identita()`. L'IBAN è un argomento e decide quale conto, mai di chi è; il muro resta nella query del repository.
3. **Un contratto cambiato in silenzio.** È proprio quello che la strada evita: la 1 resta identica (nome, argomenti, descrizione, risposta), la 2 è una versione nuova, lo schema d'uscita non cambia e un test lo controlla. Il solo cambio per chi non dice la versione è dichiarato: server 3.0.0 e voce di registry.
4. **Un errore che racconta.** L'errore di argomenti della 2 rimanda l'elenco degli errori di validazione, compreso il valore ricevuto e la forma attesa dell'IBAN. Il valore è quello che il chiamante ha mandato, e la forma dell'IBAN non è un segreto, quindi lo lascio. Nessuna eccezione interna esce: la maschera degli errori del server resta attiva.

**Il rilievo che lascio com'è.** Un client che chiede la versione 1 non riceve nessun avviso che verrà tolta: la data è nella voce di registry e nel `meta` del tool, ma l'elenco dei tool mostra solo la versione più alta, con il suo `meta`. Chi non legge la voce lo scopre il 1° aprile 2027. Non lo correggo perché MCP non ha un segnale standard di deprecazione nelle risposte. Inventarne uno, per esempio un campo nel `meta` di ogni risultato della 1, vorrebbe dire scrivere un contratto che nessun client conosce. La voce di registry è il posto dove chi integra legge cosa cambia, ed è lì che la data c'è.
