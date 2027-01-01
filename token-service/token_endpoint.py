# LiveKit standardized token endpoint (see docs: frontends/build/authentication/endpoint).
# Deployed on Vercel as its own project (Root Directory: token-service/).
# Serves tokens to any frontend app so visitors can join the agent via WebRTC and
# send typed messages (lk.chat topic) during the call.
import os
import uuid
from typing import Dict, Optional

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from google.protobuf import json_format
from livekit import api
from pydantic import BaseModel

load_dotenv(".env")
load_dotenv(".env.local", override=False)
# Local monorepo dev: reuse the repo-root .env when running from token-service/.
load_dotenv("../.env", override=False)

app = FastAPI()

# Browser frontends live on another origin and send X-API-Key, so CORS is
# required. Configure ALLOWED_ORIGINS (comma-separated) in Vercel; the
# defaults cover local dev servers only.
ALLOWED_ORIGINS = [
    origin.strip()
    for origin in os.getenv(
        "ALLOWED_ORIGINS", "http://localhost:3000,http://localhost:5173"
    ).split(",")
    if origin.strip()
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    # Auth is by header (X-API-Key/Bearer), not cookies.
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "X-API-Key", "Authorization"],
)


@app.get("/health", include_in_schema=False)
async def health() -> dict:
    return {"ok": True}


# Dispatch name of the agent deployed to LiveKit Cloud (see @server.rtc_session).
ALLOWED_AGENTS = ["assistant-26e0"]

# Shared secret protecting the endpoint. Required in production (set in
# Vercel); if unset, all requests are accepted (dev only).
ENDPOINT_API_KEY = os.getenv("ENDPOINT_API_KEY", "").strip()


class TokenRequest(BaseModel):
    room_name: Optional[str] = None
    participant_name: Optional[str] = None
    participant_metadata: Optional[str] = None
    participant_attributes: Optional[Dict[str, str]] = None
    room_config: Optional[dict] = None


class User(BaseModel):
    id: str
    name: str


async def authenticate(
    authorization: str = Header(default=""),
    x_api_key: str = Header(default="", alias="X-API-Key"),
) -> User:
    if ENDPOINT_API_KEY:
        provided = x_api_key or authorization.replace("Bearer ", "").strip()
        if provided != ENDPOINT_API_KEY:
            raise HTTPException(status_code=401, detail="Unauthorized")
    return User(id=f"visitor-{uuid.uuid4()}", name="visitor")


async def can_join_room(user: User, room_name: str) -> bool:
    # Dev: allow any room. Replace with real authorization in production.
    return True


@app.post("/api/token", status_code=201)
async def get_token(request: TokenRequest, user: User = Depends(authenticate)):
    api_key = os.getenv("LIVEKIT_API_KEY")
    api_secret = os.getenv("LIVEKIT_API_SECRET")
    server_url = os.getenv("LIVEKIT_URL")

    if not all([api_key, api_secret, server_url]):
        raise HTTPException(status_code=500, detail="Server configuration error")

    if request.room_name and not await can_join_room(user, request.room_name):
        raise HTTPException(status_code=403, detail="Forbidden")
    room_name = request.room_name or f"room-{uuid.uuid4()}"

    token = (
        api.AccessToken(api_key, api_secret)
        .with_identity(user.id)
        .with_grants(api.VideoGrants(room_join=True, room=room_name))
    )
    token = token.with_name(request.participant_name or user.name)
    if request.participant_metadata:
        token = token.with_metadata(request.participant_metadata)
    if request.participant_attributes:
        token = token.with_attributes(request.participant_attributes)

    try:
        room_config = json_format.ParseDict(
            request.room_config or {}, api.RoomConfiguration(), ignore_unknown_fields=True
        )
    except json_format.ParseError:
        raise HTTPException(status_code=400, detail="Invalid room configuration")
    if room_config.agents:
        agent = room_config.agents[0]
        if agent.agent_name not in ALLOWED_AGENTS:
            raise HTTPException(status_code=400, detail="Agent not allowed")
        if agent.deployment:
            raise HTTPException(status_code=400, detail="Deployment not allowed")
        dispatch = api.RoomAgentDispatch(
            agent_name=agent.agent_name, metadata=agent.metadata
        )
        token = token.with_room_config(api.RoomConfiguration(agents=[dispatch]))

    return {
        "server_url": server_url,
        "participant_token": token.to_jwt(),
    }


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8000")))
