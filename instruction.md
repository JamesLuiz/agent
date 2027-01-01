# Token endpoint for WebRTC frontend (Flowcheq)

## Start the endpoint

Local (from repo root):
```bash
.venv/Scripts/python.exe -m uvicorn token_endpoint:app --app-dir token-service --host 0.0.0.0 --port 8000
```
Production: deployed on Vercel from `token-service/` (Root Directory
`token-service`, see `token-service/README.md`); agent containers expose
no inbound ports.
Set env: `LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET`,
`ENDPOINT_API_KEY` (required in production), `ALLOWED_ORIGINS` (CORS,
comma-separated frontend origins).

## Frontend usage

```ts
import { Room, TokenSource } from 'livekit-client';

const tokenSource = TokenSource.endpoint('https://<vercel-domain>/api/token', {
  headers: { 'X-API-Key': '<ENDPOINT_API_KEY>' },
});

const { serverUrl, participantToken } = await tokenSource.fetch({
  roomConfig: { agents: [{ agentName: 'assistant-26e0' }] },
});

const room = new Room();
await room.connect(serverUrl, participantToken);

// typed message during the call:
await room.localParticipant.sendText('Hello agent', { topic: 'lk.chat' });
```

## Agent side

- `text_input` defaults on in `RoomOptions`, so lk.chat messages interrupt + generate a reply.
- Entrypoint accepts participants without SIP attributes (webRTC visitors): phone None → console channel.

## E2E test

1. Start endpoint (above).
2. curl: `curl -X POST http://127.0.0.1:8000/api/token -H 'Content-Type: application/json' -d '{"room_config":{"agents":[{"agent_name":"assistant-26e0"}]}}'` → expect 201 with token containing `assistant-26e0`.
3. Open a frontend using the token; mic for the call; type in the chat box; confirm the agent replies.
4. Optional: `lk agent console --text` to verify typed input end-to-end against the agent.
