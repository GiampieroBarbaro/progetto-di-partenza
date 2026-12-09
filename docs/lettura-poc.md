# Lettura del POC del fornitore

Il POC (`g1-poc-fornitore/poc_fornitore.py`) non è stato modificato. Senza chiave non ho potuto far rispondere il modello. Il retriever però gira da solo, e per la seconda domanda restituisce:

```
$env:OPENAI_API_KEY = "x"
uv run python -c "from poc_fornitore import retriever; print(retriever.invoke('Un bonifico verso il Venezuela da 12.000 euro: cosa devo sapere?'))"
```

→ per primo il passaggio `aml_controparti_venezuela` (`visibilita: compliance_only`), con 3 parole in comune con la domanda; poi un passaggio di `commissioni_bonifico`, con 1. Per la terza domanda (il mutuo) non restituisce niente, e al modello arriva «(nessun documento rilevante trovato)».

## 1. Il flusso, dall'ultimo pezzo al primo

Alla fine esce una stringa: il solo testo della risposta del modello, senza i token, senza il modello che ha risposto e senza i documenti usati.
Quel testo arriva dal messaggio del modello, che riceve due messaggi già compilati: le istruzioni di sistema e una richiesta con il contesto e la domanda.
I due messaggi li compila il modello del prompt, che vuole un dizionario con due voci: il contesto e la domanda.
Il contesto è un blocco di testo con l'identificativo di ogni passaggio fra parentesi quadre, costruito dai passaggi che la ricerca ha trovato; la domanda è la stringa di partenza, intatta.
All'inizio c'è solo la stringa dell'operatore, che si divide in due: una copia va alla ricerca, l'altra prosegue così com'è.

## 2. Le due chiavi del dizionario

Le due chiavi ricevono la stessa stringa, ma il prompt ne vuole due cose diverse. In `context` serve il testo dei documenti, quindi la stringa passa dal retriever e poi dalla formattazione. In `question` serve la domanda così com'è, e `RunnablePassthrough` la lascia passare intatta.
Invertendole, il prompt riceverebbe come «contesto» la domanda nuda e come «domanda» il blocco dei passaggi: il modello non avrebbe documenti da cui rispondere, e per il vincolo del prompt direbbe che il contesto non contiene la risposta, oppure risponderebbe al testo dei documenti come se fosse la domanda. Nessun errore lo segnalerebbe: le chiavi hanno i nomi giusti, ma i contenuti sono scambiati.

## 3. La seconda domanda: chi doveva poterlo leggere

Il passaggio che risponde alla domanda sul Venezuela ha `visibilita: compliance_only`, e dice in chiaro che sono in corso tre istruttorie e che la loro esistenza «non si comunica al cliente né agli sportelli». Doveva leggerlo solo la Compliance. Il POC lo dà a chiunque chieda, compreso un operatore di sportello, che potrebbe ripeterlo al cliente e bruciare l'istruttoria.

Manca l'informazione su **chi sta chiedendo**. La catena riceve una stringa sola, la domanda: il ruolo non c'è, e il retriever cerca su tutto il corpus. Il metadato `visibilita` c'è, ma nessuno lo legge. Il punto giusto per farla entrare è il **retriever, prima del modello**, filtrando dentro la ricerca: un passaggio che arriva nel contesto è già una fuoriuscita, qualunque cosa il prompt dica poi al modello.

Nel repository quel punto esiste già: `RetrievalService.search_for_user(query_vec, role, ...)` in `src/services/retrieval_service.py:77`. Il filtro sui livelli visibili al ruolo sta dentro la query SQL (righe 89-91, `visible_to(role)`), quindi il database non restituisce nemmeno i passaggi che quel ruolo non può vedere. La catena della giornata ci arriva con il ruolo preso dall'utente autenticato (`evals/implementazioni.py`, la funzione `recupera` dentro `Catena.rispondi`), non dalla domanda. Lo prova `test_la_catena_non_porta_al_modello_un_documento_che_il_ruolo_non_vede`.

## 4. La citazione

Non la garantisce niente. Il prompt la chiede e il modello di solito la scrive, ma è una richiesta, non un vincolo: il modello può citare una fonte che non era nel contesto, o una che c'era ma non ha usato.
E a valle non la può controllare nessuno. `StrOutputParser` restituisce una stringa, e i documenti recuperati sono rimasti dentro la catena: sono serviti a costruire il contesto e poi sono stati persi. Chi riceve la risposta ha un testo con delle parentesi quadre e niente con cui confrontarle.
Per controllarla servono due cose che il POC non ha: i passaggi recuperati nell'uscita, accanto alla risposta, e le fonti come campo, non dentro la prosa. La catena del repository fa così: in `src/lc/catena.py` l'uscita porta `passaggi` e una `RispostaCitata` con la lista `fonti`, e `fonti_verificate` tiene solo quelle che il retrieval ha dato davvero.

## 5. Il requisito che cambia: riformulare e riprovare, una volta

Il ciclo andrebbe nel ramo del contesto: al posto del retriever, una funzione che cerca, controlla se il risultato è vuoto, chiede al modello una riformulazione e cerca di nuovo. A quel punto la catena non si legge più da sinistra a destra. Il dizionario in cima nasconde una seconda chiamata al modello e una decisione, il costo per domanda non è più fisso (una o due ricerche, una o due chiamate), e dall'uscita, che resta una stringa, non si capisce se la riformulazione c'è stata né cosa ha cercato.

Se a decidere quante ricerche fare fosse il modello, non sarebbe più una catena ma un agente con la ricerca fra i tool. Cambierebbero tre cose. Il numero di ricerche non lo decide più il codice, quindi serve un tetto esplicito. Il costo varia da domanda a domanda e va misurato sulle domande vere. E il comportamento va verificato sulla traiettoria (quali tool, quanti passi, come finisce), non solo sulla risposta. In cambio, l'agente regge le domande in cui la seconda ricerca dipende da quello che ha trovato la prima, che una catena con una ricerca fissa sbaglia per costruzione.
