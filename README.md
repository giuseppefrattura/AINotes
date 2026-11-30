# AINotes

Applicazione web self-hosted in stile Notion per scrivere, organizzare e condividere note Markdown e snippet di codice tra PC aziendale e PC personale, con assistente AI integrato tramite **9router**.

## Caratteristiche principali

- **Backend leggero:** Python 3.12 + FastAPI + Uvicorn + `httpx` asincrono.
- **Persistenza trasparente:** Ogni nota è salvata come file `.md` in `/data` (o `./data` in locale) con frontmatter YAML minimale (`title`, `updated_at`), leggibile e modificabile anche direttamente sull'host.
- **Sicurezza:** HTTP Basic Auth su tutte le rotte (UI `/` e API `/api/*`) con confronto constant-time (`secrets.compare_digest`). Il repository include inoltre `.gitignore` e hook `pre-commit` per impedire il commit accidentale di `.env`.
- **UI Zero-Build:** Singolo file HTML servito da FastAPI con logo **AIN**, Tailwind CSS (`@tailwindcss/typography`), `marked.js` e `highlight.js`, vista `Split` / `Scrivi` / `Anteprima`, autosalvataggio (debounce 500ms) e copia rapida per intera nota o singolo blocco di codice.
- **AI Contestuale (9router):** Barra comandi AI (`✦ Chiedi all'AI`) con rilevamento automatico del testo selezionato, selezione dinamica del modello (`/api/ai/models`), pulsanti rapidi e streaming SSE (`/api/ai/stream`).

---

## Avvio con Docker Compose (consigliato)

1. **Crea il file `.env`** partendo dal template:

   ```bash
   cp .env.example .env
   ```

2. **Configura `.env`** con credenziali sicure e i parametri di 9router:

   ```env
   APP_USER=admin
   APP_PASSWORD=una-password-molto-sicura
   DATA_DIR=/data
   AI_BASE_URL=http://host.docker.internal:20128/v1
   AI_API_KEY=la-tua-chiave-9router
   AI_DEFAULT_MODEL=auto
   ```

3. **Crea la directory dati e avvia il container:**

   ```bash
   mkdir -p data
   docker compose up -d --build
   ```

4. **Accedi in locale:** apri `http://127.0.0.1:8080` e inserisci `APP_USER` e `APP_PASSWORD`.

> **Nota sui permessi di `./data`:** il container gira con utente non-root (`appuser`, UID/GID `1000`). Su Linux, se `./data` è stata creata da `root`, assicurati che sia scrivibile con `chown -R 1000:1000 data`.

---

## Configurazione Cloudflare Tunnel

`docker-compose.yml` espone AINotes esclusivamente su `127.0.0.1:8080`, così non è raggiungibile direttamente dall'esterno ma è pronto per essere instradato tramite un **Cloudflare Tunnel** (`cloudflared`) già attivo sull'host.

### Opzione A: Dashboard Cloudflare Zero Trust

1. Vai su **Cloudflare Zero Trust → Networks → Tunnels** e seleziona il tuo tunnel.
2. Aggiungi una **Public Hostname** (es. `notes.tuodominio.com`):
   - **Service Type:** `HTTP`
   - **URL:** `127.0.0.1:8080`
3. Salva. Cloudflare gestirà automaticamente HTTPS e instraderà il traffico verso `127.0.0.1:8080`, mantenendo la protezione HTTP Basic Auth di AINotes (opzionalmente puoi aggiungere una policy **Cloudflare Access** davanti per un doppio livello di autenticazione).

### Opzione B: File `config.yml`

Nel file `~/.cloudflared/config.yml` aggiungi la regola ingress prima del catch-all finale:

```yaml
ingress:
  - hostname: notes.tuodominio.com
    service: http://127.0.0.1:8080
  - service: http_status:404
```

Poi riavvia il servizio `cloudflared`.

---

## Avvio locale senza Docker

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

mkdir -p data
set -a && source .env && set +a
export DATA_DIR=./data
export AI_BASE_URL=http://127.0.0.1:20128/v1

uvicorn app.main:app --host 127.0.0.1 --port 8000
```

L'app sarà disponibile su `http://127.0.0.1:8000`.
