"""discord.py client bootstrap shared by the backup and restore CLIs."""

from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

import aiohttp
import discord

# Application flags that say whether a privileged intent is enabled. Each intent
# has a normal bit and a "limited" bit (enabled, but the bot is under 100 guilds
# or unverified) - either one means it is on.
INTENT_FLAGS: Tuple[Tuple[str, int, int], ...] = (
    ("MESSAGE CONTENT", 1 << 18, 1 << 19),
    ("SERVER MEMBERS", 1 << 15, 1 << 16),
    ("PRESENCE", 1 << 13, 1 << 14),
)

APPLICATION_URL = "https://discord.com/api/v10/applications/@me"


class ClientStartupError(RuntimeError):
    """The bot could not connect (bad token, missing intents, not invited)."""


def intents_report(flags: Optional[int]) -> str:
    """Human sentence naming which privileged intents are off, or None if unknown."""
    if flags is None:
        return "Turn on MESSAGE CONTENT, SERVER MEMBERS and PRESENCE."
    off: List[str] = []
    on: List[str] = []
    for label, bit, limited_bit in INTENT_FLAGS:
        (on if flags & (bit | limited_bit) else off).append(label)
    if not off:
        return "All three privileged intents are enabled for this bot."
    sentence = "Off: " + ", ".join(off) + "."
    if on:
        sentence += "  On: " + ", ".join(on) + "."
    return sentence


async def fetch_application_flags(token: str, *, logger: logging.Logger) -> Optional[int]:
    """Read the bot application's flags so we can name the intents that are off."""
    headers = {"Authorization": f"Bot {token}", "User-Agent": "DiscordBot (dbk, 1.0)"}
    timeout = aiohttp.ClientTimeout(total=10)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(APPLICATION_URL, headers=headers) as response:
                if response.status != 200:
                    logger.debug("application/@me returned %s", response.status)
                    return None
                payload = await response.json()
    except Exception as exc:  # noqa: BLE001 - a diagnostic must never mask the real error
        logger.debug("could not read the application flags: %s", exc)
        return None
    flags = payload.get("flags") if isinstance(payload, dict) else None
    return int(flags) if isinstance(flags, int) else None


def build_intents() -> discord.Intents:
    """Everything a full archive needs, including the three privileged intents."""
    intents = discord.Intents.default()  # guilds, guild_messages, guild_reactions, ...
    intents.message_content = True  # privileged: message text
    intents.members = True  # privileged: member list + role assignments
    intents.presences = True  # privileged: presence / member status
    return intents


async def run_with_client(
    token: str,
    factory: Callable[[discord.Client], Awaitable[Any]],
    *,
    logger: logging.Logger,
    on_client: Optional[Callable[[discord.Client], None]] = None,
) -> Any:
    """Connect once, run ``factory`` inside ``on_ready``, then disconnect.

    ``on_client`` receives the live client before connecting, which lets a GUI
    hold a handle for cancellation.
    """
    client = discord.Client(
        intents=build_intents(),
        chunk_guilds_at_startup=False,
        max_ratelimit_timeout=180.0,
    )
    holder: Dict[str, Any] = {}
    if on_client is not None:
        on_client(client)

    @client.event
    async def on_ready() -> None:  # noqa: ANN202 - discord.py event signature
        logger.info("connected as %s (id=%s)", client.user, getattr(client.user, "id", "?"))
        try:
            holder["result"] = await factory(client)
        except BaseException as exc:  # noqa: BLE001 - re-raised after shutdown
            holder["error"] = exc
        finally:
            try:
                await client.close()
            except Exception:  # pragma: no cover - shutdown best effort
                pass

    try:
        await client.start(token)
    except discord.PrivilegedIntentsRequired as exc:
        flags = await fetch_application_flags(token, logger=logger)
        raise ClientStartupError(
            "Discord refused the connection: this bot has privileged intents switched off.\n\n"
            f"{intents_report(flags)}\n\n"
            "Fix it at https://discord.com/developers/applications -> your app -> Bot -> "
            "Privileged Gateway Intents: tick the missing ones, Save, then press Start again. "
            "The bot does not need to be re-invited."
        ) from exc
    except discord.LoginFailure as exc:
        raise ClientStartupError(f"Discord rejected the bot token: {exc}") from exc
    except discord.ConnectionClosed as exc:
        raise ClientStartupError(f"the gateway connection closed unexpectedly: {exc}") from exc
    finally:
        if not client.is_closed():
            try:
                await client.close()
            except Exception:  # pragma: no cover
                pass

    if "error" in holder:
        raise holder["error"]
    if "result" not in holder:
        raise ClientStartupError(
            "the client disconnected before doing any work - check that the bot is invited to the guild"
        )
    return holder["result"]
