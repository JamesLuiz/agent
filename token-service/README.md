# Token endpoint (Vercel)

LiveKit token endpoint: `POST /api/token` mints a participant JWT so a
browser frontend can join a room and talk to the agent (`assistant-26e0`).
This folder is a self-contained Vercel project — the voice agent at the
repo root (Dockerfile / LiveKit Cloud) is unrelated and untouched.

## Deploy on Vercel

1. Push the repo to GitHub.
2. Vercel dashboard → **New Project** → import the repo.
3. Set **Root Directory** to `token-service`. Framework preset should
   auto-detect **FastAPI** (from `fastapi` in `pyproject.toml` /
   `requirements.txt`); the ASGI entrypoint is `token_endpoint:app`
   (`[tool.vercel]` in `pyproject.toml`). No build command, no Mangum.
4. Before the first deploy (first deployment goes straight to
   production), add these **Production** environment variables:

   | Variable | Value |
   |---|---|
   | `LIVEKIT_URL` | `wss://<project>.livekit.cloud` |
   | `LIVEKIT_API_KEY` | LiveKit API key |
   | `LIVEKIT_API_SECRET` | LiveKit API secret |
   | `ENDPOINT_API_KEY` | Random secret; frontend sends it as `X-API-Key` (required in prod — without it anyone can mint tokens) |
   | `ALLOWED_ORIGINS` | Comma-separated browser origins, e.g. `https://your-frontend.vercel.app` |

   Python version is pinned to 3.13 via `.python-version`.
5. **Deploy**. (Equivalent CLI flow from this folder:
   `npx vercel link`, then `npx vercel deploy --prod`.)

Changing env vars (e.g. `ALLOWED_ORIGINS`) requires a redeploy.

## Smoke test

Opening `https://<your-domain>/` in a browser shows a small hello-world/info
page (with a live `/health` check); the API routes below are the service:

```bash
curl https://<your-domain>/health
# {"ok":true}

curl -X POST https://<your-domain>/api/token \
  -H "X-API-Key: <ENDPOINT_API_KEY>" \
  -H "Content-Type: application/json" \
  -d '{"room_config":{"agents":[{"agent_name":"assistant-26e0"}]}}'
# 201 {"server_url":"wss://...","participant_token":"eyJ..."}
```

## Frontend usage

```ts
import { Room, TokenSource } from 'livekit-client';

const tokenSource = TokenSource.endpoint('https://<your-domain>/api/token', {
  headers: { 'X-API-Key': '<ENDPOINT_API_KEY>' },
});
const { serverUrl, participantToken } = await tokenSource.fetch({
  roomConfig: { agents: [{ agentName: 'assistant-26e0' }] },
});
const room = new Room();
await room.connect(serverUrl, participantToken);
```

## Local dev

From this folder, using the repo-root venv (has all deps):

```bash
../.venv/Scripts/python.exe -m uvicorn token_endpoint:app --port 8000
# or: python token_endpoint.py
```

Standalone slim venv (Python 3.13):

```bash
py -3.13 -m venv .venv
.venv/Scripts/pip install -r requirements.txt httpx==0.29.0 uvicorn==0.58.0
.venv/Scripts/python -m uvicorn token_endpoint:app --port 8000
```

Local env: copy `.env.example` to `.env.local`, or just reuse `../.env`
for `LIVEKIT_*` (loaded automatically). `vercel dev` also works after
`vercel link` + `vercel env pull`.
