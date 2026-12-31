"""SIP call handover for LiveKit voice agents.

Wires the "hand off to a human" behaviour of the voice agent to real telephony:

- cold_transfer(): blind transfer via SIP REFER. The caller leaves the LiveKit
  room and rings the human's normal phone number directly. The agent session
  ends once the transfer succeeds.
- warm_transfer_to_human(): agent-assisted warm transfer using LiveKit's
  prebuilt WarmTransferTask (livekit.agents.beta.workflows, beta). The agent
  places the caller on hold, dials the human into a private consultation room,
  briefs them with the conversation context, then connects caller and human.
- transfer_call_to_human(): function tool for the agent (cold path).
- ensure_outbound_trunk(): idempotent bootstrap of the outbound trunk used
  for dial-outs and transfers.

Setup checklist:
1. Carrier side: enable SIP REFER / call transfer on the trunk
   (Twilio CLI example in the guide; Telnyx: "Confirm blind transfer" setting).
2. Create the outbound trunk in LiveKit Cloud (lk CLI JSONs in lk-cli/),
   then set SIP_OUTBOUND_TRUNK_ID in the environment.
3. For inbound calls, create the inbound trunk and dispatch rule (lk-cli/).
4. Set env vars (see env.example).
5. Register the tools on your Agent:
       from tools.handover import transfer_call_to_human, warm_transfer_to_human
       Agent(instructions=build_prompt(), tools=[transfer_call_to_human,
                                                 warm_transfer_to_human])
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Optional

from livekit import api
from livekit.protocol.sip import SIPOutboundTrunkInfo

try:  # livekit.agents exists inside the agents runtime
    from livekit.agents import RunContext, function_tool
except Exception:  # allows import/testing outside the agents runtime
    RunContext = Any

    def function_tool(*args: Any, **kwargs: Any):  # noqa: ANN002, ANN003
        if args and callable(args[0]):
            return args[0]

        def deco(fn):
            return fn

        return deco

logger = logging.getLogger("sip-handover")

DEFAULT_COUNTRY_CODE = os.environ.get("BUSINESS_COUNTRY_CODE", "+234")

_TRANSFER_REASONS = {
    "STR_REJECTED": "the human's side rejected the transfer",
    "STR_RINGING_TIMEOUT": "nobody picked up before the timeout",
    "STR_CALL_ENDED": "the caller hung up before the transfer finished",
    "STR_SUBSCRIPTION_TERMINATED": "the phone provider stopped reporting transfer status",
    "STR_UNSPECIFIED": "the transfer failed for an unspecified reason",
}


def format_destination(destination: str) -> str:
    """Normalize a phone number to tel:+E.164 for SIP transfer targets.

    Examples (with BUSINESS_COUNTRY_CODE=+234):
        08020000000 -> tel:+2348020000000
        2348020000000 -> tel:+2348020000000
        +2348020000000 -> tel:+2348020000000
        tel:+2348020000000 -> tel:+2348020000000 (kept)
        sip:ops@pbx.co -> kept as-is (SIP URI passthrough)
    """
    dest = (destination or "").strip()
    if not dest:
        raise ValueError("destination phone number is empty")
    if dest.lower().startswith("sip:"):
        return dest
    if dest.lower().startswith("tel:"):
        return "tel:" + dest[4:].strip()
    digits = "".join(c for c in dest if c.isdigit() or c == "+")
    if digits.startswith("+"):
        e164 = digits
    elif digits.startswith("00"):
        e164 = "+" + digits[2:]
    elif digits.startswith("0"):
        cc = DEFAULT_COUNTRY_CODE.lstrip("+")
        e164 = f"+{cc}{digits[1:]}"
    else:
        e164 = "+" + digits
    return "tel:" + e164


def find_sip_caller(room: Any) -> Optional[Any]:
    """Return the phone-caller (SIP leg) participant in the room, if present."""
    participants = list(getattr(room, "remote_participants", {}).values())
    for p in participants:
        kind = getattr(p, "kind", None)
        if kind is not None and "SIP" in str(kind).upper():
            return p
    for p in participants:
        attrs = getattr(p, "attributes", None) or {}
        if any(str(k).lower().startswith("sip.") for k in attrs):
            return p
    return None


@dataclass
class TransferResult:
    ok: bool
    reason: str = ""
    detail: str = ""


async def cold_transfer(
    ctx: Any,
    destination: str,
    participant_identity: str = "",
    play_dialtone: bool = False,
    ringing_timeout: int = 30,
) -> TransferResult:
    """Blind-transfer the SIP caller to a normal phone number (SIP REFER).

    The call must already be answered (your agent publishing audio answers
    it). Only SIP participants can be transferred. After success, LiveKit
    ends its side of the call and the session wraps up.
    """
    room = ctx.room
    participant = None
    if participant_identity:
        participant = getattr(room, "remote_participants", {}).get(participant_identity)
    if participant is None:
        participant = find_sip_caller(room)
    if participant is None:
        return TransferResult(
            ok=False,
            reason="no SIP caller found in the room",
            detail="cannot transfer without a SIP participant",
        )

    try:
        transfer_to = format_destination(destination)
    except ValueError as e:
        return TransferResult(ok=False, reason=str(e), detail="bad destination")

    request = api.TransferSIPParticipantRequest(
        room_name=room.name,
        participant_identity=participant.identity,
        transfer_to=transfer_to,
        play_dialtone=play_dialtone,
        ringing_timeout=timedelta(seconds=ringing_timeout),
    )
    try:
        await ctx.api.sip.transfer_sip_participant(request)
        logger.info("transferred %s to %s", participant.identity, transfer_to)
        return TransferResult(
            ok=True,
            detail=f"caller {participant.identity} transferred to {transfer_to}",
        )
    except api.SipCallError as e:
        raw = str(getattr(e, "sip_transfer_reason", "") or "STR_UNSPECIFIED").split(".")[-1]
        reason = _TRANSFER_REASONS.get(raw, raw)
        detail = (
            f"sip_transfer_reason={raw} "
            f"sip_status_code={getattr(e, 'sip_status_code', None)}"
        )
        logger.warning("cold transfer failed: %s", detail)
        return TransferResult(ok=False, reason=reason, detail=detail)
    except Exception as e:  # TwirpError, timeouts, network issues
        logger.exception("cold transfer error")
        raw = str(getattr(e, "sip_transfer_reason", "") or "").split(".")[-1]
        if raw:  # defensive: some SDK versions/wrappers raise non-SipCallError variants
            reason = _TRANSFER_REASONS.get(raw, raw)
            detail = (
                f"sip_transfer_reason={raw} "
                f"sip_status_code={getattr(e, 'sip_status_code', None)}"
            )
            return TransferResult(ok=False, reason=reason, detail=detail)
        return TransferResult(ok=False, reason="server error", detail=str(e))


async def ensure_outbound_trunk(
    ctx: Any,
    name: str,
    hostname: str,
    numbers: list,
    auth_username: str = "",
    auth_password: str = "",
) -> str:
    """Create the outbound trunk if it does not exist yet; return its trunk id.

    Idempotent: matches an existing trunk by name. Use the returned id as
    SIP_OUTBOUND_TRUNK_ID. Run this once from an entrypoint script, or create
    the trunk via `lk sip outbound create` (see lk-cli/ JSONs).
    """
    trunks = await ctx.api.sip.list_outbound_trunk(api.ListSIPOutboundTrunkRequest())
    for t in trunks.items:
        if t.name == name:
            return t.sip_trunk_id
    created = await ctx.api.sip.create_outbound_trunk(
        api.CreateSIPOutboundTrunkRequest(
            trunk=SIPOutboundTrunkInfo(
                name=name,
                address=hostname,
                numbers=numbers,
                auth_username=auth_username or None,
                auth_password=auth_password or None,
            )
        )
    )
    logger.info("created outbound trunk %s (%s)", name, created.sip_trunk_id)
    return created.sip_trunk_id


@function_tool
async def transfer_call_to_human(
    context: RunContext,
    destination: str = "",
    ringing_timeout: int = 30,
) -> str:
    """Cold-transfer the caller to a human on a normal phone number.

    Use when the caller demands a human, when the matter needs a human
    decision, or during an emergency after you have told the caller you are
    connecting them now. Tell the caller what is happening BEFORE calling
    this tool. The session ends once the human answers.

    Args:
        destination: the human's phone number; falls back to HUMAN_HANDOFF_NUMBER.
        ringing_timeout: seconds to wait for the human to pick up.
    """
    dest = destination or os.environ.get("HUMAN_HANDOFF_NUMBER", "")
    if not dest:
        return (
            "Handover is not configured: no destination number is set. "
            "Apologize once, take the caller's name and number, and promise a callback."
        )
    result = await cold_transfer(context, dest, ringing_timeout=ringing_timeout)
    if result.ok:
        return "Transfer started. Say a short goodbye: a human is connecting now."
    return (
        f"Transfer failed: {result.reason}. Go back to the caller, apologize once, "
        "take their name and number, and promise a human callback."
    )


@function_tool
async def warm_transfer_to_human(
    context: RunContext,
    destination: str = "",
    ringing_timeout: float = 30.0,
    dtmf: str = "",
) -> str:
    """Warm-transfer the caller to a human with a spoken briefing.

    The caller is put on hold, the human is dialed into a private room, the
    agent briefs them with the conversation so far, then caller and human are
    connected. Use this for angry callers, sensitive matters, or VIPs where
    context matters. Tell the caller you are bringing in a colleague first.

    Args:
        destination: the human's phone number; falls back to HUMAN_HANDOFF_NUMBER.
        ringing_timeout: seconds to wait for the human to pick up.
        dtmf: optional extension digits to dial after connecting, e.g. 'ww1234#'.
    """
    dest = destination or os.environ.get("HUMAN_HANDOFF_NUMBER", "")
    if not dest:
        return (
            "Handover is not configured: no destination number is set. "
            "Apologize once, take the caller's name and number, and promise a callback."
        )
    try:
        from livekit.agents.beta.workflows import WarmTransferTask
    except Exception as e:
        return (
            f"Warm transfer is unavailable in this agents version ({e}); "
            "use the cold transfer tool instead."
        )

    kwargs: dict = {"sip_call_to": format_destination(dest), "ringing_timeout": ringing_timeout}
    trunk_id = os.environ.get("SIP_OUTBOUND_TRUNK_ID", "").strip()
    if trunk_id:
        kwargs["sip_trunk_id"] = trunk_id
    else:
        from livekit.protocol.sip import SIPOutboundConfig

        hostname = os.environ.get("SIP_TRUNK_HOSTNAME", "").strip()
        if not hostname:
            return (
                "No outbound trunk configured: set SIP_OUTBOUND_TRUNK_ID "
                "or SIP_TRUNK_HOSTNAME first."
            )
        kwargs["sip_connection"] = SIPOutboundConfig(
            hostname=hostname,
            auth_username=os.environ.get("SIP_AUTH_USERNAME", ""),
            auth_password=os.environ.get("SIP_AUTH_PASSWORD", ""),
        )
    if dtmf:
        kwargs["dtmf"] = dtmf
    chat_ctx = getattr(getattr(context, "session", None), "chat_ctx", None)
    if chat_ctx is not None:
        kwargs["chat_ctx"] = chat_ctx

    try:
        result = await WarmTransferTask(**kwargs)
        return f"Warm transfer completed. Result: {result}"
    except Exception as e:
        logger.exception("warm transfer error")
        return (
            f"Warm transfer failed: {e}. Go back to the caller, apologize once, "
            "take their name and number, and promise a human callback."
        )