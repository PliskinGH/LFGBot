"""The panel's reads of the bot's servers, through a REST-only Discord client.

One ``DiscordReads`` per web process, owned by the app (``app.state.discord``):
it logs the bot token in for REST calls and never connects to the gateway, so
the bot keeps its session. The typed objects save hand-parsing JSON, and the
rate-limit handling covers a page that asks Discord several things. The panel's
own login lives in ``auth``: the OAuth code grant is not part of discord.py.
"""

import time
from typing import Any

import aiohttp
import discord
from discord.http import Route

from common.constants import MENTION_RE

from . import settings

# Read once and kept briefly: a page render must not wait on Discord twice.
GUILDS_TIMEOUT = 60
LIST_TIMEOUT = 300
# How many members Discord's search is asked for before a name is matched.
MEMBER_SEARCH_LIMIT = 10

# A role mention is the one form a ping has that names a role rather than a user.
ROLE_MENTION_PREFIX = "<@&"

# Channel types the panel offers: where an LFG post goes, and the forums.
TEXT_CHANNEL_TYPES = (discord.ChannelType.text, discord.ChannelType.news)
FORUM_CHANNEL_TYPES = (discord.ChannelType.forum,)
ALL_CHANNEL_TYPES = TEXT_CHANNEL_TYPES + FORUM_CHANNEL_TYPES

# What one of these reads raises when it fails or cannot be trusted.
UNREACHABLE = (discord.DiscordException, aiohttp.ClientError, KeyError,
               ValueError, TypeError, AttributeError, TimeoutError, OSError)


class DiscordReads:
    """The Discord reads of one panel process, and the client they go through."""

    def __init__(self, token: str | None = None):
        self.token = token if token is not None else settings.DISCORD_TOKEN
        # Set by open(); a test sets it to a stand-in instead.
        self.client: discord.Client | None = None
        self._cache: dict[str, tuple[float, Any]] = {}

    async def open(self) -> None:
        """Log the REST client in with the bot token, never touching the gateway.

        A token Discord refuses leaves the panel usable: the pages then show
        the mentions the configuration stores instead of the names behind them.
        """
        if (not self.token):
            self._unreadable("DISCORD_TOKEN is not set")
            return
        intents = discord.Intents.none()
        # Only the member reads need a privileged bit; the client never opens a
        # gateway, so enabling it here costs nothing else.
        intents.members = True
        client = discord.Client(intents=intents)
        try:
            await client.login(self.token)
        except (discord.LoginFailure, discord.HTTPException, OSError) as error:
            self._unreadable(str(error))
            await client.close()
            return
        self.client = client

    async def close(self) -> None:
        """Close the client, releasing the session it reads through."""
        if (self.client is not None):
            await self.client.close()
            self.client = None

    def can_read(self) -> bool:
        """Whether Discord can be read at all, i.e. the client is logged in."""
        return self.client is not None

    async def guilds(self) -> list[dict]:
        """Every server the bot is in, as ``{id, name}`` (cached briefly)."""
        cached = self._remembered("guilds")
        if (cached is not None):
            return cached
        if (self.client is None):
            return []
        guilds = [{"id": guild.id, "name": guild.name}
                  async for guild in self.client.fetch_guilds(limit=None)]
        return self._remember("guilds", guilds, GUILDS_TIMEOUT)

    async def guild_ids(self) -> set[int]:
        """The servers the bot is in; empty when Discord cannot be read."""
        try:
            return {guild["id"] for guild in await self.guilds()}
        except Exception as error:
            self._warn("server list", error)
            return set()

    async def name_of(self, guild_id: int) -> str | None:
        """The name Discord knows for a server, or None when it cannot be read."""
        try:
            guilds = await self.guilds()
        except Exception as error:
            self._warn("server list", error)
            return None
        return next((guild["name"] for guild in guilds
                     if guild["id"] == guild_id), None)

    async def channels(
            self, guild_id: int,
            types: tuple[discord.ChannelType, ...] = TEXT_CHANNEL_TYPES,
            ) -> list[dict]:
        """The guild's channels of the given types, as picker choices."""
        wanted = {_channel_type_value(channel_type) for channel_type in types}
        choices = []
        for channel in await self._raw_channels(guild_id):
            choice = _raw_channel_choice(channel, wanted)
            if (choice is not None):
                choices.append(choice)
        return choices

    async def roles(self, guild_id: int) -> list[dict]:
        """The guild's mentionable roles, as picker choices.

        The everyone role and the roles Discord manages are left out: a game
        can mention neither.
        """
        return [{"id": role.id, "label": f"@{role.name}"}
                for role in await self._roles(guild_id)
                if not role.is_default() and not role.managed]

    async def forum_tags(self, channel_id: int) -> list[dict]:
        """A forum channel's available tags, as picker choices."""
        cached = self._remembered(f"tags:{channel_id}")
        if (cached is not None):
            return cached
        if (self.client is None):
            return []
        payload = await self.client.http.request(
            Route("GET", "/channels/{channel_id}", channel_id=channel_id))
        raw_tags = (payload.get("available_tags") or []
                    if isinstance(payload, dict) else [])
        tags = []
        for tag in raw_tags:
            choice = _raw_tag_choice(tag)
            if (choice is not None):
                tags.append(choice)
        return self._remember(f"tags:{channel_id}", tags, LIST_TIMEOUT)

    async def labels(self, guild_id: int) -> dict[str, str]:
        """The guild's channels and roles, keyed by the mention form stored."""
        labels = {channel_mention(choice["id"]): choice["label"]
                  for choice in await self.channels(guild_id, ALL_CHANNEL_TYPES)}
        labels.update({role_mention(choice["id"]): choice["label"]
                       for choice in await self.roles(guild_id)})
        return labels

    async def member_search(self, guild_id: int, query: str,
                            limit: int = MEMBER_SEARCH_LIMIT) -> list[dict]:
        """The members a name matches, as ``{id, label}`` mentions.

        Discord's own search endpoint caps the answer, so a server of any size
        costs the same: a member list is never read. The route is called
        directly because discord.py's own helper needs a gateway connection.
        """
        if (self.client is None):
            return []
        route = Route("GET", "/guilds/{guild_id}/members/search",
                      guild_id=guild_id)
        members = await self.client.http.request(
            route, params={"query": query, "limit": limit})
        return [{"id": user_mention(int(member["user"]["id"])),
                 "label": f"@{member_payload_label(member)}"}
                for member in members]

    async def member_name(self, guild_id: int, user_id: int) -> str | None:
        """The name Discord knows for a member, or None when it cannot be read.

        A member who left the server (or an unreadable Discord) is None, and
        that is remembered, so one page render asks Discord only once.
        """
        cached = self._remembered(f"member:{guild_id}:{user_id}")
        if (cached is not None):
            return cached or None
        if (self.client is None):
            return None
        try:
            guild = await self._guild(guild_id)
            if (guild is None):
                return None
            member = await guild.fetch_member(user_id)
        except Exception as error:
            self._warn(f"member {user_id} of server {guild_id}", error)
            name = ""
        else:
            name = member_label(member)
        return self._remember(f"member:{guild_id}:{user_id}", name,
                              LIST_TIMEOUT) or None

    async def mention_label(self, guild_id: int, mention: str | None) -> str:
        """How a stored role or user mention is shown, or the mention itself."""
        if (not mention):
            return ""
        try:
            if (mention.startswith(ROLE_MENTION_PREFIX)):
                return (await self.labels(guild_id)).get(mention, mention)
            user_id = mention_id(mention)
            if (user_id is None):
                return mention
            name = await self.member_name(guild_id, user_id)
        except Exception as error:
            self._warn(f"label for {mention} in server {guild_id}", error)
            return mention
        return f"@{name}" if (name) else mention

    async def _guild(self, guild_id: int):
        """The guild object, read once and kept briefly (None without a client)."""
        cached = self._remembered(f"guild:{guild_id}")
        if (cached is None):
            if (self.client is None):
                return None
            cached = self._remember(f"guild:{guild_id}",
                                    await self.client.fetch_guild(guild_id),
                                    LIST_TIMEOUT)
        return cached

    async def _raw_channels(self, guild_id: int) -> list:
        """The guild's raw channel payloads, read once and kept briefly."""
        cached = self._remembered(f"channels:{guild_id}")
        if (cached is not None):
            return cached
        if (self.client is None):
            return []
        payloads = await self.client.http.request(
            Route("GET", "/guilds/{guild_id}/channels", guild_id=guild_id))
        if (not isinstance(payloads, list)):
            raise ValueError(
                "Discord returned a channel list of an unexpected shape")
        return self._remember(f"channels:{guild_id}", payloads, LIST_TIMEOUT)

    async def _roles(self, guild_id: int) -> list:
        """The guild's roles, read once and kept briefly."""
        cached = self._remembered(f"roles:{guild_id}")
        if (cached is not None):
            return cached
        guild = await self._guild(guild_id)
        if (guild is None):
            return []
        return self._remember(f"roles:{guild_id}",
                              list(await guild.fetch_roles()), LIST_TIMEOUT)

    def _remember(self, key: str, value: Any, timeout: int) -> Any:
        """Cache a value for a while and return it."""
        self._cache[key] = (time.monotonic() + timeout, value)
        return value

    def _remembered(self, key: str) -> Any:
        """The cached value of a key, or None when it is missing or stale."""
        entry = self._cache.get(key)
        if (entry is None or entry[0] <= time.monotonic()):
            return None
        return entry[1]

    def _unreadable(self, reason: str) -> None:
        """Say why names cannot be read from Discord, and carry on."""
        print(f"Web panel: Discord cannot be read ({reason}): channels and roles "
              "will show as the mentions the configuration stores.")

    def _warn(self, what: str, error: Exception) -> None:
        """Report a failed optional read and let the caller fall back."""
        print(f"Web panel: could not read the {what} "
              f"({type(error).__name__}: {error})")


def _channel_type_value(channel_type) -> int:
    """A channel type as the integer Discord sends in channel payloads."""
    value = getattr(channel_type, "value", channel_type)
    return int(value)


def _raw_channel_choice(channel: Any, wanted: set[int]) -> dict | None:
    """A raw channel payload as a picker choice, or None for any other type."""
    if (not isinstance(channel, dict)):
        return None
    try:
        if (_channel_type_value(channel["type"]) not in wanted):
            return None
        return {"id": int(channel["id"]), "label": f"#{channel['name']}"}
    except (KeyError, TypeError, ValueError):
        return None


def _raw_tag_choice(tag: Any) -> dict | None:
    """A raw forum tag payload as a picker choice, or None when malformed."""
    if (not isinstance(tag, dict)):
        return None
    try:
        return {"id": int(tag["id"]), "label": str(tag["name"])}
    except (KeyError, TypeError, ValueError):
        return None


def channel_mention(channel_id: int) -> str:
    """A channel id in the mention form the configuration stores."""
    return f"<#{channel_id}>"


def user_mention(user_id: int) -> str:
    """A user id in the mention form the configuration stores."""
    return f"<@{user_id}>"


def member_label(member) -> str:
    """The name a ``discord.Member`` is shown under: nick, display name, username."""
    return (getattr(member, "nick", None) or getattr(member, "global_name", None)
            or getattr(member, "name", None) or str(member.id))


def member_payload_label(member: dict) -> str:
    """The name a member read as JSON is shown under (the search's own shape)."""
    user = member.get("user") or {}
    return (member.get("nick") or user.get("global_name")
            or user.get("username") or str(user.get("id") or ""))


def role_mention(role_id: int) -> str:
    """A role id in the mention form the configuration stores."""
    return f"<@&{role_id}>"


def mention_id(value: str | None) -> int | None:
    """The id in a channel or role mention, or None when it is not one."""
    if (not value):
        return None
    match = MENTION_RE.fullmatch(value.strip())
    return int(match.group(1)) if (match) else None