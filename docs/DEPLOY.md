# Deploying nomad-mcp

Everything below is free tier. The app is one container serving the MCP endpoint (`/mcp`),
the voice API (`/api/*`), the projector UI (`/`), `/healthz` and the receipt public key.

**No keys are required.** With nothing set the app falls back to `AGENT=rules` and runs the whole
finale script. Add `GEMINI_API_KEY` (free: https://aistudio.google.com/apikey) for the real model.

## The HTTPS rule for the microphone

Browsers only allow the microphone (Web Speech API) on **HTTPS or `http://localhost`**.
- Local: `http://localhost:8000` works.
- Any deployed URL must be HTTPS. Render, Hugging Face Spaces and Cloud Run all give you HTTPS by default.
- Opening the app over plain `http://<your-LAN-IP>:8000` from another device will NOT get the microphone.
  Use a tunnel (see Cloudflare Tunnel below) or deploy.
- Use **Chrome or Edge**. Firefox lacks speech recognition; use the text box there.
- Chrome and Edge recognise speech on the vendor's servers, so the laptop needs internet for voice even when the
  app runs locally. Offline, use the text box.

## 1. Local (laptop, no Docker)

macOS / Linux:
```bash
./scripts/run_local.sh
```
Windows (PowerShell):
```powershell
powershell -ExecutionPolicy Bypass -File scripts\run_local.ps1
```
The script installs `uv` if missing, copies `.env.example` to `.env`, runs `uv sync` and starts the
server at http://localhost:8000. Edit `.env` to add keys.

Share your laptop temporarily over HTTPS (free, no account for quick tunnels):
```bash
cloudflared tunnel --url http://localhost:8000
```
Open the printed `https://...trycloudflare.com` URL. Nothing else needs configuring: the assistant reaches the
server's own `/mcp` over loopback, so the changing tunnel URL does not matter.

## 2. Docker

```bash
docker build -t nomad-mcp .
docker run --rm -p 8000:8000 --env-file .env nomad-mcp
```
Open http://localhost:8000. The container honours `PORT` (default 8000). The SQLite file lives inside
the container, so data resets when the container is replaced; that is fine for a demo.

## 3. Render (free web service)

1. Push the repo to GitHub.
2. Render dashboard, New, Blueprint, pick the repo. `render.yaml` configures a free Docker web service
   with health check `/healthz`.
3. Fill the prompted secrets (all optional): `GEMINI_API_KEY`, `RECEIPT_SIGNING_KEY`.
4. Deploy. The URL is HTTPS, so voice works.

Free services sleep after about 15 minutes idle and take roughly a minute to wake. See keep-warm below.
The disk is ephemeral: SQLite resets on each deploy or restart.

## 4. Hugging Face Spaces (Docker Space, free CPU)

1. Create a Space, SDK **Docker**, hardware CPU basic (free).
2. Add this to the top of the Space's `README.md` (Spaces read config from that front matter):
   ```yaml
   ---
   title: nomad-mcp
   sdk: docker
   app_port: 7860
   ---
   ```
3. Push the repo to the Space git remote (`git push space main`).
4. Space Settings, Variables and secrets: add `PORT=7860` as a variable, and secrets such as
   `GEMINI_API_KEY`. Spaces run the container as uid 1000; the Dockerfile already does.
5. The app is at `https://<user>-<space>.hf.space` (HTTPS). Embedding the Space in an iframe can block the
   microphone; open the direct `.hf.space` URL.

Spaces sleep after 48 hours idle; opening the URL wakes them.

## 5. Google Cloud Run (free tier)

```bash
gcloud run deploy nomad-mcp --source . --region asia-south1 \
  --allow-unauthenticated --port 8000 --max-instances 1 \
  --set-env-vars GEMINI_API_KEY=your_key
```
Cloud Run injects `PORT` and serves HTTPS. Keep `--max-instances 1` because SQLite is per-instance;
two instances would not share sessions. It scales to zero when idle (cold start a few seconds).
Prefer Secret Manager (`--set-secrets`) over `--set-env-vars` for real keys.

## 6. Keep it warm (UptimeRobot)

Free hosts sleep. Before a demo:
1. Create a free account at https://uptimerobot.com.
2. Add Monitor, type **HTTP(s)**, URL `https://<your-host>/healthz`, interval 5 minutes.
3. Do not rely on it for correctness: still open the URL a few minutes before presenting.

## Environment variables

`GEMINI_API_KEY`, `GEMINI_MODEL`, `AGENT`, `OPENAI_COMPAT_BASE_URL`, `OPENAI_COMPAT_API_KEY`,
`OPENAI_COMPAT_MODEL`, `DUFFEL_TOKEN`, `FLIGHTS_SOURCE`, `RECEIPT_SIGNING_KEY`, `DATABASE_PATH`,
`HOLD_MINUTES`, `ALLOW_UNVERIFIED_CONFIRMATION`, `PLANT_MISQUOTE_TURN`, `PORT`. (`PUBLIC_BASE_URL` is informational;
do not set it: a wrong value there used to break every turn.)
See `.env.example` for meanings. Generate a stable receipt signing key with:
```bash
python -c "import os,base64;print(base64.b64encode(os.urandom(32)).decode())"
```
If `RECEIPT_SIGNING_KEY` is unset the key is ephemeral, so old receipts stop verifying after a restart.
