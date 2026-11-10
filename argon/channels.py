"""Discord, and how a channel attaches to the runtime.

A channel is two halves: something that turns an inbound message into
``runtime.receive``, and a ``send`` callable registered with
``runtime.add_channel``.  Nothing else.  Channels hold no state and make no
decisions — the old system had delivery-target selection logic that silently
fell back to the CLI when a session file went missing, and two days of
check-ins went nowhere.

Discord runs its own asyncio loop in a thread.  ``receive`` is synchronous and
can take thirty seconds, so it goes to a worker rather than blocking the
gateway heartbeat.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable

import logging

from argon.config import Discord as DiscordConfig

log = logging.getLogger("argon.discord")

#: Discord refuses anything longer.
MAX_CHARS = 2000


def chunk(text: str, limit: int = MAX_CHARS) -> list[str]:
    """Split on paragraph then line boundaries, never mid-word."""
    if len(text) <= limit:
        return [text]
    out, current = [], ""
    for para in text.split("\n"):
        candidate = f"{current}\n{para}" if current else para
        if len(candidate) <= limit:
            current = candidate
            continue
        if current:
            out.append(current)
        while len(para) > limit:
            cut = para.rfind(" ", 0, limit)
            cut = cut if cut > limit // 2 else limit
            out.append(para[:cut])
            para = para[cut:].lstrip()
        current = para
    if current:
        out.append(current)
    return out


class DiscordChannel:
    name = "discord"

    def __init__(self, cfg: DiscordConfig, on_message: Callable[[str, Callable[[str], None]], None],
                 remember: Callable[[str], None] | None = None) -> None:
        self.cfg = cfg
        self.on_message = on_message
        #: Persists the last channel he used, so delivery survives a restart.
        self.remember = remember
        self._loop: asyncio.AbstractEventLoop | None = None
        # Seeded from config so the very first message has somewhere to go.
        self._channel_id: int | None = int(cfg.channel_id) if cfg.channel_id.isdigit() else None
        self._client = None
        self._delay = self.BACKOFF_MIN_S
        self.ready = False
        self.error: str | None = None

    #: Reconnect waits double from MIN to MAX, and drop back to MIN once a
    #: connection actually comes up.
    BACKOFF_MIN_S = 2.0
    BACKOFF_MAX_S = 120.0

    def _up(self) -> None:
        self.ready, self.error, self._delay = True, None, self.BACKOFF_MIN_S

    def _down(self, reason: str) -> None:
        self.ready, self.error = False, reason

    def start(self) -> None:
        import discord

        def make_client():
            intents = discord.Intents.default()
            intents.message_content = True
            client = discord.Client(intents=intents)

            @client.event
            async def on_ready():  # noqa: ANN001
                # Say so out loud. A channel that connects silently is
                # indistinguishable from one that failed silently, and "is
                # Discord actually up" should never need a packet capture.
                self._up()
                log.info("discord connected as %s", client.user)

            @client.event
            async def on_resumed():  # noqa: ANN001
                self._up()
                log.info("discord resumed")

            @client.event
            async def on_disconnect():  # noqa: ANN001
                # discord.py retries the gateway itself from here; this only
                # keeps ready/error honest while it does.
                if self.ready:
                    log.warning("discord disconnected")
                self._down("gateway disconnected; reconnecting")

            @client.event
            async def on_message(message):  # noqa: ANN001
                await self.handle(message)

            return client

        def run() -> None:
            self._loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._loop)
            # A wrong token or a refused intent will not fix itself; retrying
            # those just hammers the API with requests it has already rejected.
            fatal = (discord.LoginFailure, discord.PrivilegedIntentsRequired)
            self._loop.run_until_complete(self._supervise(make_client, fatal=fatal))

        threading.Thread(target=run, daemon=True, name="discord").start()

    async def _supervise(self, make_client, sleep=asyncio.sleep, fatal: tuple = ()) -> None:
        """Keep one client alive, replacing it whenever ``start`` gives up.

        discord.py reconnects a gateway that was once up, but ``start`` logs in
        over HTTP first and a DNS failure there raises straight out — at boot,
        before the network is, that used to end the thread for good.  A failed
        client is closed (it still owns an aiohttp session) and never reused.
        """
        self._delay = self.BACKOFF_MIN_S
        while True:
            client = self._client = make_client()
            try:
                await client.start(self.cfg.token)
                self._down("discord client stopped; reconnecting")
            except fatal as e:
                self._down(f"{type(e).__name__}: {e}")
                log.error("discord failed permanently: %s", self.error)
                return
            except Exception as e:  # noqa: BLE001
                self._down(f"{type(e).__name__}: {e}")
            finally:
                # Unset first so send() says "not connected" instead of
                # talking to a closed session.
                self._client = None
                try:
                    await client.close()
                except Exception:  # noqa: BLE001
                    log.exception("discord client close failed")
            delay = self._delay
            self._delay = min(delay * 2, self.BACKOFF_MAX_S)
            log.error("discord down (%s); retrying in %.0fs", self.error, delay)
            await sleep(delay)

    async def handle(self, message) -> None:  # noqa: ANN001
        if message.author == self._client.user:
            return
        # Allow-list is the only authorisation. Empty means nobody, not
        # everybody — an open bot on a public server answers strangers.
        if str(message.author.id) not in self.cfg.allow_from:
            return
        cid = message.channel.id
        # Only follow him into a private channel. Argon's briefs name his
        # assignments and his evening; one message from a public guild
        # channel would have redirected the next one there.
        private = getattr(message.guild, "id", None) is None
        if private and self._channel_id != cid:
            self._channel_id = cid
            if self.remember:
                self.remember(str(cid))
        text = message.content.strip()
        if text:
            # The reply is pinned to this message's channel, never re-read
            # from mutable state, so a later message can't redirect it.
            try:
                result = await asyncio.to_thread(self.on_message, text,
                                                 lambda reply: self.send(reply, channel_id=cid))
                failed = (getattr(result, "error", "") and not getattr(result, "spoke", False)
                          and not str(result.error).startswith("NOT DELIVERED"))
            except Exception:  # noqa: BLE001 - keep the gateway alive and report failure
                log.exception("discord message handling failed")
                failed = True
            if failed:
                try:
                    await asyncio.to_thread(self.send, "I couldn't respond just now. Please try again.", cid)
                except Exception:  # noqa: BLE001
                    log.exception("discord failure reply could not be delivered")

    #: How long the agent thread waits for Discord to accept a message. Long
    #: enough for a REST round trip, short enough not to stall a turn.
    SEND_TIMEOUT_S = 20.0

    def send(self, text: str, channel_id: int | None = None) -> None:
        """Called from the agent's thread, so hop to Discord's loop and wait.

        Waiting matters: the caller has to learn whether this actually landed.
        Returning before the send resolves is how nine messages were recorded
        as sent while every one of them failed.
        """
        client = self._client   # read once: the supervisor swaps it from its own thread
        if not (self._loop and client):
            raise RuntimeError("discord is not connected")
        channel_id = channel_id or self._channel_id
        if not channel_id:
            raise RuntimeError("no discord channel known yet; set discord.channel_id")

        async def deliver() -> None:
            # get_channel only knows guild channels and cached private ones, so
            # it returns None for a DM — which is what Argon actually uses.
            # fetch_channel asks the API and works for both.
            channel = client.get_channel(channel_id)
            if channel is None:
                channel = await client.fetch_channel(channel_id)
            for part in chunk(text):
                await channel.send(part)

        future = asyncio.run_coroutine_threadsafe(deliver(), self._loop)
        future.result(timeout=self.SEND_TIMEOUT_S)   # raises what the send raised


def _selftest() -> None:
    assert chunk("short") == ["short"]

    long_text = "\n".join(f"paragraph {i} " + "x" * 100 for i in range(40))
    parts = chunk(long_text)
    assert len(parts) > 1
    assert all(len(p) <= MAX_CHARS for p in parts), [len(p) for p in parts]
    assert "".join(parts).replace("\n", "") == long_text.replace("\n", "")

    # A single unbroken paragraph still has to fit.
    parts = chunk("y" * 5000)
    assert all(len(p) <= MAX_CHARS for p in parts) and len(parts) == 3

    # Words are not cut when there is a sensible break.
    words = " ".join(["word"] * 900)
    assert all(not p.startswith("ord") for p in chunk(words))

    seen: list[str] = []
    ch = DiscordChannel(DiscordConfig(token="t", allow_from=["1"]),
                        lambda text, reply: seen.append(text))
    # Nowhere to send is an error, never a silent drop.
    try:
        ch.send("nothing is connected yet")
        raise AssertionError("should have raised")
    except RuntimeError as e:
        assert "not connected" in str(e)
    assert seen == []
    assert ch.ready is False and ch.error is None, "starts neither up nor failed"

    # A configured channel id is used before he has ever spoken.
    noop = lambda text, reply: None  # noqa: E731
    seeded = DiscordChannel(DiscordConfig(token="t", channel_id="1477811435487891629"), noop)
    assert seeded._channel_id == 1477811435487891629
    assert DiscordChannel(DiscordConfig(token="t", channel_id="nonsense"), noop)._channel_id is None

    # Inbound: replies go to the incoming channel; only DMs become the proactive one.
    from types import SimpleNamespace as NS

    def msg(author, channel, guild=None, content="hi"):
        return NS(author=NS(id=author), channel=NS(id=channel),
                  guild=NS(id=guild) if guild else None, content=content)

    sent, saved = [], []

    def on_message(text, reply):
        reply("pong")

    dm = DiscordChannel(DiscordConfig(token="t", allow_from=["1"], channel_id="500"),
                        on_message, remember=saved.append)
    dm._client = NS(user="bot")
    dm.send = lambda text, channel_id=None: sent.append((text, channel_id))
    asyncio.run(dm.handle(msg(1, 700)))                    # allowed DM
    assert sent == [("pong", 700)] and saved == ["700"] and dm._channel_id == 700, (sent, saved)
    asyncio.run(dm.handle(msg(1, 900, guild=42)))          # allowed guild message
    assert sent[-1] == ("pong", 900), sent
    dm.on_message = lambda text, reply: NS(error="provider unavailable", spoke=False)
    asyncio.run(dm.handle(msg(1, 901, guild=42)))
    assert sent[-1] == ("I couldn't respond just now. Please try again.", 901)
    dm.on_message = on_message
    assert saved == ["700"] and dm._channel_id == 700, "guild must not become the DM target"
    asyncio.run(dm.handle(msg(2, 701)))                    # unauthorised author
    asyncio.run(dm.handle(msg("bot", 702)))                # self; "bot" not allowed anyway
    dm._client.user = NS(id=1)
    own = msg(1, 703)
    own.author = dm._client.user
    asyncio.run(dm.handle(own))                           # genuine self-message
    assert len(sent) == 3 and saved == ["700"], (sent, saved)
    # Exercise send's real loop hop and explicit destination without Discord.
    loop = asyncio.new_event_loop()
    worker = threading.Thread(target=loop.run_forever)
    worker.start()
    landed, fetched = [], []
    class FakeChannel:
        async def send(self, text):
            landed.append(text)
    class FakeClient:
        def get_channel(self, channel_id):
            assert channel_id == 900, "use the pinned reply channel, not the saved DM"
            return None
        async def fetch_channel(self, channel_id):
            fetched.append(channel_id)
            return FakeChannel()
    real_send = DiscordChannel(DiscordConfig(channel_id="500"), noop)
    real_send._loop, real_send._client = loop, FakeClient()
    try:
        real_send.send("reply", channel_id=900)
        assert fetched == [900] and landed == ["reply"]
    finally:
        loop.call_soon_threadsafe(loop.stop)
        worker.join(timeout=2)
        assert not worker.is_alive()
        loop.close()

    # Supervisor: a startup DNS failure is retried with bounded backoff, every
    # dead client is closed, and ready/error track what is actually true.
    class Stop(BaseException):   # not an Exception, so the supervisor cannot swallow it
        pass

    class Bad(Exception):
        pass

    def supervise(scripts, sleeps_allowed=99, fatal=()):
        """Each script is what one client's start() does; returns the evidence."""
        sup = DiscordChannel(DiscordConfig(token="tok", allow_from=["1"], channel_id="500"), noop)
        clients, sleeps, states = [], [], []

        class Client:
            def __init__(self, script):
                self.script, self.closed, self.user = script, 0, "bot"
            async def start(self, token):
                assert token == "tok"
                assert sup._client is self, "the live client is the one send() uses"
                assert all(c.closed for c in clients[:-1]), "old client leaked"
                return await self.script(sup)
            async def close(self):
                self.closed += 1

        def make():
            clients.append(Client(scripts[len(clients)]))
            return clients[-1]

        async def sleep(seconds):
            states.append((sup.ready, sup.error))
            assert sup._client is None, "no closed client left for send() to use"
            sleeps.append(seconds)
            if len(sleeps) >= sleeps_allowed:
                raise Stop

        try:
            asyncio.run(sup._supervise(make, sleep, fatal))
        except Stop:
            pass
        return sup, clients, sleeps, states

    async def dns(sup):
        raise OSError("Temporary failure in name resolution")

    async def up_then_drop(sup):
        sup._up()                                   # on_ready
        assert sup.ready and sup.error is None, "a reconnect clears the old error"
        sup._down("gateway disconnected; reconnecting")   # on_disconnect
        assert not sup.ready and "disconnected" in sup.error
        sup._up()                                   # on_resumed
        assert sup.ready and sup.error is None
        raise ConnectionResetError("gone")

    async def bad_token(sup):
        raise Bad("Improper token has been passed.")

    async def clean_exit(sup):
        sup._up()

    # Three DNS failures, then up, then a drop, then DNS again.
    sup, clients, sleeps, states = supervise([dns, dns, dns, up_then_drop, dns, dns], sleeps_allowed=6)
    assert sleeps == [2, 4, 8, 2, 4, 8], sleeps        # doubles, resets after a real connection
    assert len(clients) == 6 and all(c.closed == 1 for c in clients), "one close per client"
    assert all(not ready for ready, _ in states), "never ready while waiting to retry"
    assert "name resolution" in states[0][1] and "ConnectionResetError" in states[3][1], states
    assert sup._client is None and not sup.ready

    # Backoff is capped and never zero, so a permanent outage cannot spin.
    _, clients, sleeps, _ = supervise([dns] * 12, sleeps_allowed=12)
    assert sleeps[-3:] == [DiscordChannel.BACKOFF_MAX_S] * 3 and min(sleeps) >= 2, sleeps
    assert sleeps == sorted(sleeps) and len(clients) == 12

    # A start() that returns without raising still waits before the next one.
    sup, clients, sleeps, states = supervise([clean_exit, dns], sleeps_allowed=2)
    assert sleeps == [2, 4] and states[0] == (False, "discord client stopped; reconnecting"), (sleeps, states)

    # A bad token is final: reported, closed, not retried.
    sup, clients, sleeps, _ = supervise([dns, bad_token, dns], fatal=(Bad,))
    assert len(clients) == 2 and sleeps == [2] and clients[1].closed == 1
    assert sup.error == "Bad: Improper token has been passed." and not sup.ready

    # Routing and authorisation are untouched by a reconnect: same allow-list,
    # reply pinned to the incoming channel, DM target survives.
    routed = []

    async def reconnect_then_message(sup):
        sup._up()
        got = []
        sup.send = lambda text, channel_id=None: got.append((text, channel_id))
        sup.on_message = lambda text, reply: reply("pong")
        await sup.handle(msg(2, 800))               # stranger
        await sup.handle(msg(1, 900, guild=42))     # allowed, guild
        assert got == [("pong", 900)] and sup._channel_id == 500, (got, sup._channel_id)
        routed.append(True)
        raise Stop

    _, clients, sleeps, _ = supervise([dns, reconnect_then_message])
    assert len(clients) == 2 and sleeps == [2] and clients[1].closed == 1, "second client ran, and was closed"
    assert routed == [True], "the post-reconnect routing assertions actually ran"

    # While down, send fails loudly and immediately rather than using a dead client.
    sup, *_ = supervise([dns], sleeps_allowed=1)
    sup._loop = object()
    try:
        sup.send("hello")
        raise AssertionError("should have raised")
    except RuntimeError as e:
        assert "not connected" in str(e)

    # The real discord.py types are wired the way the supervisor expects.
    try:
        import discord
    except ImportError:
        discord = None
    if discord:
        assert issubclass(discord.LoginFailure, Exception) and issubclass(discord.PrivilegedIntentsRequired, Exception)
        assert asyncio.iscoroutinefunction(discord.Client.close)

    print("channels selftest ok")


if __name__ == "__main__":
    _selftest()
