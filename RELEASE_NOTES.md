# Noesis PDF Cloner Service 0.2.2

Server **API + web UI**, **TUI** e **CLI headless** della pipeline di
[noesis-pdf-cloner](https://github.com/vigliafg/noesis-pdf-cloner), allineato al
desktop **0.2.2**.

## Novità

- **OCR delle scansioni** (allineato al desktop): con `OCR_SCANS=1` le pagine
  senza livello testo passano da **Mistral OCR** (OpenRouter) e diventano un
  **Markdown tradotto** con le figure in coda, più un **PDF hardcopy** del
  Markdown completo. Niente più `pdf2zh`/BabelDOC su quelle pagine: nessun
  artefatto sulle tabelle.
  - cache OCR per pagina (il riconoscimento si paga una volta; ritradurre non
    richiama Mistral);
  - `OCR_MODEL` per il modello di appoggio (default
    `google/gemini-2.5-flash-lite`);
  - il web continua a mostrare/scaricare il PDF hardcopy.
- **Default LLM `openai/gpt-oss-120b`**: Mercury è ritirato da OpenRouter
  (8/11/2026). I vecchi id `inception/mercury*` vengono ignorati (config/env) e
  i preset `normal`/`fast` usano gpt-oss. Stime di costo aggiornate
  ($0,05/$0,25 per 1M token).
- **Pagine senza testo**: il motore copia l'originale senza invocare
  `pdf2zh_next` (niente errore "no paragraphs"), anche con OCR disattivato.
- **CI**: il job pytest installa `requirements-tui.txt` (test TUI con
  `textual`).

## Verifica

- 10 pagine scan del corpus1: OCR recall 93–100%, tabelle e figure preservate,
  PDF hardcopy 1–3 pagine, 8–11 s/pagina.
- Suite desktop 584 test OK; suite servizio verde (inclusi i nuovi test OCR).
- Release: binari Linux/macOS x64/arm64/Windows, wheel+sdist, `SHA256SUMS.txt`.
- Docker multi-arch `0.2.2` e `latest` (amd64 + arm64) su GHCR.
