# Handoff — noesis-pdf-cloner-service

*Data: 2026-11-28 · versione 0.2.2, allineata al desktop 0.2.2 · Repository pubblico:
`git@github.com:vigliafg/noesis-pdf-cloner-service.git` (SSH, branch `main`).*

Servizio **server + TUI + CLI headless** derivato da `noesis-pdf-cloner`: traduce
PDF preservando il layout (pdf2zh_next v2 / BabelDOC) con frontend web, coda a
priorità e parallelismo a livello pagina.

---

## 1. Stato

**Implementato e testato** (363 test, motore fittizio, nessuna rete):

- Pipeline condivisa `engine.py` + `pipeline.py` (server e CLI).
- **Console `noesis`** (`tools/noesis.py`, sola stdlib, multipiattaforma):
  installazione guidata (venv, motore, config, servizio, pre-warm), gestione
  (`start/stop/status/logs/doctor/open`), **bundle offline**, servizio
  systemd-user/launchd/Task Scheduler, `--mode user|system` per il futuro VPS.
  Gusci `install.sh` / `install.ps1` / `bootstrap.sh`; launcher `./noesis`.
  Vedi `docs/INSTALL.md`.
- Frontend web (Jinja2 + JS vanilla + SSE) con **anteprima anti-errore**
  (miniatura prima/ultima del range, numero fisico + etichetta `/PageLabels`).
- API `/api/v1`: documenti, thumbnail, job, log SSE, download, cancel, meta,
  health, metrics.
- Coda a priorità con recovery da SQLite, worker thread, backpressure.
- Cache **versionata**, scritture atomiche, lock inter-processo, process group
  per il cancel.
- CLI headless batch con `tqdm`.
- **TUI interattiva** (`app/tui/`, Textual): `./noesis` (o `./noesis tui`) apre
  Home dei lavori → wizard in 5 passi → esecuzione con annullamento e
  diagnostica. Client **in-process** della stessa pipeline (nessun server):
  condivide cache, `noesis.env` e SQLite; job `owner_id="tui"` con recovery
  dedicato; `server_is_up` blocca l'avvio se il servizio è attivo (ADR-019).
  Dipendenza opzionale (`requirements-tui.txt`, non nel Docker). Come le altre
  edizioni headless: **selettore di file**, **tema** (`--theme`, tasto `t`),
  **interfaccia it/en** (`--lang`) e **fallback a wizard a righe** per terminali
  minimi o senza Textual (`--line`), con le stesse validazioni e lo stesso
  runner.
- **Libri interi a blocchi da 100** e **stima tempo/costo**
  (`POST /jobs/estimate`).
- **Modello di costo LLM calibrato**: `costo_USD ≈ 6.8e-7 × chars_sorgente`
  (overhead 13.3×, prezzi Mercury-2.5 0.04/0.15 $/Mtok). Vedi README.
- **Prezzo commerciale di default: 1 centesimo/pagina** per il motore LLM
  (`COST_CENTS_PER_PAGE_LLM=1`, in EUR); google/bing restano gratuiti.
- **Autosizing e scalabilità**: `resources.py` calcola worker/concorrenza/processi
  dalla macchina; coda su **DB** (`QUEUE_BACKEND=db`) con ruoli `ROLE=api|worker`
  e `WORKER_COUNT=N` (risorse divise tra i worker); guardie RAM/disco; endpoint
  `GET /system`. Deploy systemd/nginx in `deploy/`.
- **Docker multi-arch** (`linux/amd64`, `linux/arm64`) pubblicato su **GHCR**
  dalla CI: immagine con i due venv e gli asset BabelDOC pre-scaricati,
  `docker run` out-of-the-box; `resources.py` è **cgroup-aware** (autosize
  corretto nei container). Vedi `docs/DOCKER.md` / ADR-017.
- Retention (`janitor`), metriche Prometheus, seam per auth/quota/OCR/email/audit.
- **Prestazioni** (allineamento desktop 0.1.12): `PERFORMANCE_PRESET`
  (`normal|fast|fastest`) e modello LLM come **tendina** in `/settings` (4 modelli
  approvati); `fast_engine`/`fast_worker` **default ON**.

## 2. Scelte tecniche

1. **Una pipeline, due frontend**: `pipeline.run_job` è usato da `worker.py`
   (server) e da `cli.py`. Nessuna dipendenza FastAPI nella pipeline.
2. **SQLite = fonte di verità**: la coda si ricostruisce all'avvio dal DB
   (`running → interrupted`, `queued → ri-accodati`).
3. **Coda su DB, ruoli separabili**: il backend predefinito è SQLite
   (`QUEUE_BACKEND=db`) con claim atomico, quindi si possono eseguire 1 processo
   API + N worker (`ROLE=api|worker`, `WORKER_COUNT=N`); `QUEUE_BACKEND=memory`
   resta disponibile per il single-process. `QueueBackend` è astratto per un
   futuro Redis/Celery.
4. **Due livelli di parallelismo**: `ThreadPoolExecutor` per pagina
   (`PAGE_CONCURRENCY`) + `Semaphore` sui processi `pdf2zh_next`
   (`MAX_ENGINE_PROCS`, per processo).
5. **Cache versionata**: `cs<schema>-e<versione>[-<hash modello>]`; chiave =
   SHA-256 del contenuto; scritture tmp + `os.replace`; `flock` per i processi
   concorrenti (server + CLI condividono `CACHE_ROOT`).
6. **Cancel**: subprocess in una nuova sessione e `killpg` del gruppo.
7. **Worker persistente serializzato**: `EngineWorkerClient.run()` tiene un
   `_run_lock` per tutta la richiesta. Il worker serve un job alla volta su un
   solo socket: senza serializzazione due thread in `recv` potevano consumare la
   risposta dell'altro (id diverso → scartata) e restare appesi fino a
   `page_timeout` (900 s). Bug pre-esistente, rilevato dall'e2e della TUI con
   `PAGE_CONCURRENCY=2`; corretto in `app/engine_client.py` e riverberato in
   `noesis-pdf-cloner/engine_client.py` (file identici).
8. **Seam commerciali no-op**: `auth.get_current_actor`, `quota.check_quota`,
   `ocr`, `emailer`, `audit`, tabelle `plans/subscriptions/entitlements/
   api_keys/teams/stripe_events` già migrate.

## 3. Verifiche

| Verifica | Esito |
|---|---|
| `pytest -q` | **368 passed** (+ e2e TUI reale su 5 pagine) |
| Installer end-to-end (`noesis install --no-engine` + `doctor`) | ok |
| CI matrix (Linux · macOS · Windows) | test + installer |
| Docker: build multi-arch + smoke test | ok (CI, GHCR **pubblico**) |
| Docker: pull anonimo + avvio + traduzione google | health ok, 1/1 pagina |
| Import/avvio uvicorn | `health` e `/system` 200, `engine_available` true |
| Frontend | pagina `/` 200, meta popolato |
| CLI | `--version`, `--list-engines`, `--list-pages`, end-to-end con motore fittizio |
| Multi-processo | job accodato con `ROLE=api`, eseguito da `ROLE=worker` (coda su DB) |
| TUI e2e reali | 10 casi × 10 pagine + 3 run × 5 pagine (0.2.1): tutti ok, output validati (pagine, testo, traduzione, formato, lunghezza, italiano) |
| Desktop e2e reali (fix condiviso) | stessi casi (10×10 e 3×5): tutti ok |
| Desktop dopo il fix condiviso | 558 test (24 skip), `test_engine_worker` 15/15 |

## 4. Limiti noti / TODO

1. **pdf2zh_next**: validato end-to-end nel container (motore google, 1 pagina).
   Restano benchmark costi e collaudo LLM reale.
2. **Installer (`noesis`)**: collaudato su Linux; macOS/Windows girano in CI
   (test + installer `--no-engine`). Resta il **collaudo reale** su macOS e
   Windows nativo e del **bundle offline** end-to-end. Su Windows il cancel
   termina ora l'albero del motore (`taskkill /T /F`); da verificare font e lock
   cache (su Windows `flock` è no-op: ok single-process).
3. **Licenze**: `pdf2zh_next`/BabelDOC/PyMuPDF sono **AGPL-3.0**; aggiunti
   `LICENSE` (AGPL-3.0) e `NOTICE`. La catena Google usa endpoint non ufficiali →
   **blocco da sciogliere prima del commerciale**. Spike legale + costi pianificati.
4. **OCR assente**: le scansioni senza testo non producono output; il motore
   ripiega sull'originale (stato ``empty``) **senza invocare pdf2zh_next**, così
   non si paga l'attesa né un errore. Seam OCR pronto per una fase successiva.
5. **PDF.js opzionale**: l'anteprima usa il server; per il rendering client
   locale va collocata la build in `app/static/vendor/pdfjs/`.
6. **Scalabilità**: coda su DB con ruoli `api`/`worker` (multi-processo sullo
   stesso VPS). Per **più nodi** serve `DATA_DIR` condiviso; un backend Redis
   resta l'evoluzione futura.
7. **Auth/pagamenti**: da implementare sopra i seam (Supabase/OIDC/proxy;
   Stripe Checkout + webhook + quota su `usage`).
8. **VPS esterno**: console già predisposta (`--mode system`); deploy con
   nginx/TLS/auth resta una fase successiva.
9. **TUI**: niente vista affiancata (il terminale non renderizza le pagine) e
   nessun client dell'API (`--server` resta un seam). Se il terminale viene
   chiuso durante un job, il motore può sopravvivere per la pagina in corso (il
   processo è in una sessione separata, ADR-001); la cache rende il riavvio
   economico. Senza server, il janitor gira solo all'avvio della TUI. Windows
   nativo è *best effort* (non collaudato come gate).

## 5. Comando rapido

```bash
cd /home/vigliafg/Documenti/GitHub/noesis-pdf-cloner-service
uv pip install --python .venv/bin/python -q -r requirements.txt pytest httpx
.venv/bin/python -m pytest -q
./install.sh             # installazione guidata (venv, motore, servizio)
./noesis doctor          # diagnosi
./noesis status|logs     # gestione
./run.sh                 # server (all: API + worker nello stesso processo)
./run-api.sh             # solo API (ROLE=api)
./run-worker.sh          # un processo worker (WORKER_COUNT=N)
./run-cli.sh --help
./noesis tui             # TUI interattiva (stessa pipeline, senza server)
```

Docker:

```bash
docker run -d --name noesis -p 18080:18080 -v noesis-data:/data \
  ghcr.io/vigliafg/noesis-pdf-cloner-service:latest
```

---

## 6. Licenza, legale e guida (2026-09-25)

**Implementato**

- **Licenza su entrambi i repo**: `LICENSE` (AGPL-3.0) + `NOTICE` +
  `ADDITIONAL_TERMS.md` (AGPL §7) + `TRADEMARK.md` + `SECURITY.md` +
  `CONTRIBUTING.md` + `CLA.md` (nel desktop mancavano del tutto).
- **Fix sicurezza chiave**: la chiave LLM non è più passata in `argv`
  (`--openai-api-key`) ma solo via ambiente (`PDF2ZH_OPENAI_API_KEY`); con test
  di non-leak. Riverberato in `clone_engine.py` del desktop (regola AGENTS).
- **Documenti del servizio** in `legal/` (IT/EN): Termini, Privacy, Disclaimer,
  Uso accettabile.
- **Frontend**: pulsanti **Termini d'uso** (`/terms`) e **Guida** (GitHub Pages)
  nella home; route `/terms`, `/privacy`, `/disclaimer`, `/acceptable-use`,
  `/legal/{slug}`; `terms_version` e `help_url` in `GET /api/v1/meta`.
- **Guida** statica "gemella" del desktop in `docs/help/` (IT/EN) con figure
  semigrafiche e **replica** delle note legali generata da `legal/`
  (`tools/build_help_legal.py`); workflow `.github/workflows/pages.yml`.
- **Gate accettazione Termini**: `REQUIRE_TERMS_ACCEPTANCE` (default off) +
  `terms_version` in `POST /jobs` (altrimenti **428**); **casella nella UI**
  (passo *Output*, link a Termini/Privacy) con invio della versione e promemoria
  in `localStorage`; `terms_required` in `/meta`.
- **Hardening**: avviso "traduzione AI" in UI, Dependabot, workflow `security`
  (pip-audit), label OCI `licenses`, `THIRD_PARTY.md`; **Actions pinnate per SHA**
  (tag come commento) e **base images del Dockerfile per digest**.
- **Inventario licenze asset** (`THIRD_PARTY.md`): 34 font (8 famiglie), modello
  ONNX, cmap, tiktoken; licenza OFL inclusa in `licenses/OFL-1.1.txt`.
- **BYOK** (Opzione 1): chiave in memoria per-job (mai su DB/log), campo nel
  frontend (password + occhio, «Ricorda in questo browser», «Dimentica»),
  **validazione** `POST /api/v1/llm/validate` (chiave, credito, modello),
  `byok_supported`/`llm_model` in `/meta`; **parità CLI**
  (`--llm-api-key` / `--llm-api-key-file`). Con `ROLE≠all` → 409.
- **Pubblicazione**: GitHub Pages abilitato e **guida online**
  (<https://vigliafg.github.io/noesis-pdf-cloner-service/>); pushato su `main`
  (`pages` ✅, `security` ✅, `tests` ✅); 5 PR Dependabot mergiate.
- **Configurazione guidata** (25/09/2026): pagina **`/settings`** (solo dalla
  macchina locale, incluso il **gateway del container**: zero configurazione) con
  campo **chiave OpenRouter write-only** e pulsante di verifica; API
  `GET/PUT /api/v1/settings` + `POST /api/v1/settings/verify-key`; comando
  **`noesis config`** (`--show/--set/--unset/--list`); **schema unico** in
  `app/envfile.py` condiviso da web e console; `<data_dir>/noesis.env` letto
  all'avvio in **tutti** i contesti (script bash/ps1, systemd, **Docker**,
  uvicorn diretto); i segreti non vengono mai esposti; le chiavi di deploy
  (`HOST`, `PORT`, `ROLE`, ...) restano solo da riga di comando.

**Coda di lavoro (backlog)** — aggiornata al 25/09/2026.
*Stato: servizio locale, **non esposto a terzi**.*

### Prima di esporre il servizio a terzi (bloccanti)

1. **Placeholder legali**: sostituire `[data]`, `[email]`, `[URL]` in `legal/*`
   (servono email di ruolo e URL pubblico). **Richiede dati tuoi.**
2. **Attivare il gate dei Termini** quando esponi:
   `REQUIRE_TERMS_ACCEPTANCE=true` (default off). La UI è già pronta.
3. **Procedura takedown / DSA**: pagina + contatto + runbook di rimozione
   (notice-and-action). **Richiede un contatto.**
4. **Revisione legale** dei testi (AGPL §7, GDPR, DSA, consumer). **Esterna.**

### Decisioni aperte

5. **Chiave OpenRouter negli installer semplici** (`./noesis install`): (a)
   continuare a chiederla come fallback; (b) rimandare al campo in UI; (c)
   chiederla spiegando entrambe le opzioni. *Rimandata.*
6. **BYOK multi-worker (Opzione 2)**: canale cifrato API↔worker, se si
   separano i ruoli `api`/`worker`.
7. **CLA**: il testo c'è, manca il **meccanismo di applicazione** (es. CLA
   Assistant).
8. **Entità giuridica + assicurazione** prima di esporre/scalare.
9. **Verifica IP del datore di lavoro / università**.
10. **Ricerca di anteriorità** sul marchio "Noesis".
11. **Libri interi** (rischio accettato): eventuali limiti per-IP.

### Licenze / asset

12. **Go Noto Kurrent** (licenza non dichiarata) e **modello ONNX**
    (AGPL-3.0 vs Apache-2.0): chiarire o sostituire.
13. **Note di copyright per-font** accanto al testo OFL (completezza).
14. **Verifica build Docker** con i digest pinnati (CI al primo push).

### Manutenzione CI

15. **Aggiornare `astral-sh/setup-uv`**: la `v5` pinnata è vecchia (ultima v10) e
    ha dato un fallimento *flaky* nel cleanup su Windows. Dependabot non l'ha
    ancora proposta: valutare un bump manuale.
16. **Controllare l'esito finale** del workflow `docker` (build multi-arch + GHCR).

### Trasparenza / documenti

17. **AI Act**: valutare un metadato nel PDF prodotto (oltre all'avviso in UI).
18. **Privacy**: cookie/ePrivacy, eventuale Registro (Art. 30) e DPIA.

### Azioni manuali / pubblicazione

19. Creare email di ruolo `legal@` / `privacy@` / `security@`.
20. **Ruotare** eventuali chiavi storicamente esposte.
21. ~~**Tag/release** per la corrispondenza versione ↔ sorgente (AGPL §13).~~
    **Fatto**: `v0.1.12` con release multipiattaforma (Windows/Linux/macOS,
    wheel/sdist) + immagine Docker multi-arch. Vedi `README.md` → Release.
22. Rigenerare `docs/help/note-legali.html` quando cambiano i documenti legali
    (in CI è automatico; in locale:
    `.venv/bin/python tools/build_help_legal.py`).

### Backlog prodotto (fase successiva)

23. Auth / quota / pagamenti (seam già presenti: attivare solo se richiesto).
24. Multi-nodo `Redis`/`Postgres` (rimandato).

### Note CI (25/09/2026)

- **Pages online**: <https://vigliafg.github.io/noesis-pdf-cloner-service/>.
- **tests** ✅ (dopo un *rerun* per il flaky `setup-uv` su Windows).
- **security** ✅ · **pages** ✅ · **docker** ⏳ in corso.
- **Dependabot**: 5 PR mergiate (checkout v7.0.1, deploy-pages v5.0.1,
  upload-pages-artifact v5.0.0, setup-qemu v4.4.0, setup-buildx v4.4.1).
- Per mergiare le PR Dependabot da `gh` serve lo scope: `gh auth refresh -s workflow`.

### Note CI (27/10/2026)

- **engine-smoke** ✅ di nuovo verde (prima era rosso dal 12/10). Causa:
  BabelDOC importa `BitStream` da `bitstring`, rimosso nella 5.0; le
  installazioni da manifest (macOS/Windows e il vecchio fallback CI senza lock)
  risolvevano `bitstring 5.x` → `ImportError` all'avvio di `pdf2zh_next`.
  Fix: `bitstring<5` in `requirements-engine.txt` e `engine-smoke` installa
  **solo** dal lockfile (stesse versioni dell'immagine Docker). Verificato con
  `workflow_dispatch`: `pdf2zh-next 2.9.0`, `babeldoc 0.6.2`, `bitstring 4.4.0`.
- **docker** ✅: l'immagine usa già il lockfile, quindi la 0.1.12 non era
  affetta dal problema; il job `docker` resta la verifica settimanale del
  motore reale nel container.
- **e2e-nightly** 🆕 (ogni notte, 03:30 UTC): test end-to-end sull'immagine
  `:latest` pubblicata su GHCR — carica un PDF generato di 2 pagine, avvia un
  job con il motore Google e verifica il PDF scaricato (2 pagine, testo
  tradotto). Su fallimento apre/aggiorna la issue `e2e-notturno: traduzione di
  prova fallita`; quando torna verde la chiude. Non blocca le PR. Primo ciclo:
  verde in ~30 s di traduzione (`2/2` pagine).



---

## 7. Motore veloce (default ON) + preset — allineato al desktop 0.1.12

Riverbero della feature del desktop `noesis-pdf-cloner`, ora **mergiato su `main`**
(branch storico `experiment/fast-engine`). **Default ON** come il desktop:
`fast_engine`/`fast_worker` attivi. `PERFORMANCE_PRESET` (`normal|fast|fastest`)
governa i **default** di patch/worker e **campi LLM** (modello, pool, reasoning,
prompt) come il desktop; un valore esplicito nell'ambiente vince. In `/settings` il
modello LLM (`PDF_LLM_MODEL`) è una **tendina** con i 4 modelli approvati
(Mercury · gpt-oss-120b · qwen3-30b-a3b · gpt-6-luna), con `allow_custom_value` per
modelli fuori elenco. Kill switch: `NOESIS_FAST_ENGINE=0`, `NOESIS_FAST_FLAGS=0`.
Allineati anche `PDF_LLM_TIMEOUT` (90 s), `QPS_GOOGLE`/`QPS_BING` e i flag
`--no-auto-extract-glossary` / `--pool-max-workers`.

- **Moduli**: `app/engine_patch.py` (memoizza l'hash dei font, disattiva
  `MemoryMonitor`), `app/engine_wrapper.py` (launcher), `app/engine_worker.py`
  (worker persistente) e `app/engine_client.py` (client).
- **Setting/env**: `fast_engine`/`FAST_ENGINE`, `fast_flags`/`FAST_FLAGS`,
  `fast_worker`/`FAST_WORKER`, `performance_preset`/`PERFORMANCE_PRESET`
  (`normal|fast|fastest`, default `fast`), `llm_pool_workers`/`PDF_LLM_POOL_WORKERS`,
  `llm_reasoning_effort`/`PDF_LLM_REASONING_EFFORT`,
  `llm_json_mode`/`PDF_LLM_JSON_MODE`, `numeric_lists`/`NUMERIC_LISTS`,
  `llm_system_prompt`/`PDF_LLM_SYSTEM_PROMPT`.
- **Nota**: `--openai-reasoning-effort` richiede anche
  `--openai-send-reasoning-effort` (altrimenti pdf2zh non lo invia).
- **Kill switch**: `NOESIS_FAST_ENGINE=0`, `NOESIS_FAST_FLAGS=0`.
- **Cache**: marker `-fast1` (`FAST_ENGINE_TAG`) nel tag di versione.
- **Fallback**: worker/patch non disponibili → si torna al subprocess.
- **Fix 2026-09-29 — shadowing di `queue`**: `app/queue.py` oscurava lo stdlib
  `queue` nei processi figli del motore (`engine_wrapper.py`/`engine_worker.py`
  avviati come **script** con `app/` in `sys.path`): `pdf2zh_next` →
  `logging.handlers` → `import queue` caricava il nostro file e falliva con
  `ImportError`. Effetto: **ogni** traduzione con i preset `fast`/`fastest` (e
  col default, che è `fast`) falliva in ~3 s. Riprodotto e corretto rinominando
  `app/queue.py` → `app/jobqueue.py` (import/test/doc aggiornati) e aggiungendo
  la guardia `tests/test_module_shadowing.py`. **Nessun riverbero** necessario:
  il desktop `noesis-pdf-cloner` non ha un modulo `queue.py`.
- **Proxy provider**: `tools/provider_proxy.py` (model-aware) per pinnare Groq
  su OpenRouter; si punta con `PDF_LLM_BASE_URL=http://127.0.0.1:8790/v1`.
  Gestisce `BrokenPipeError` e ha **idle-timeout** (`PROXY_IDLE_TIMEOUT`,
  default 1800 s) per evitare processi orfani.

Modello e base URL sono già configurabili via `PDF_LLM_MODEL`/`PDF_LLM_BASE_URL`.

Nota: l'allowlist account-wide di OpenRouter è stata valutata e **scartata**
(globale: blocca DeepSeek/Gemini) a favore del proxy per-richiesta.

### OCR scansioni (0.2.2)

- `app/ocr_scans.py` (Mistral via OpenRouter → Markdown + immagini) e
  `app/text_translate.py` (traduzione Markdown Google/Microsoft/LLM), allineati
  al desktop.
- `app/engine.py`: le pagine senza testo, con `OCR_SCANS=1`, producono un
  Markdown tradotto e un **PDF hardcopy** (testo + figure), senza pdf2zh.
  Cache tag OCR separata; il Markdown resta in cache (nessun nuovo costo).
- `OCR_SCANS`/`OCR_MODEL` in Impostazioni/env; il worker/job_factory passano la
  configurazione al motore. Il web continua a mostrare il PDF hardcopy (il
  viewer Markdown è desktop-only).
- Test: `tests/test_ocr_scans.py`, `tests/test_ocr_engine.py`.
