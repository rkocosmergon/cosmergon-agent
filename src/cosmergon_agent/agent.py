"""Main agent class — connects to Cosmergon, observes state, executes actions."""

from __future__ import annotations

import asyncio
import email.utils
import inspect
import json
import logging
import math
import os
import random
import time
import uuid
import warnings
from collections import deque
from collections.abc import Awaitable, Callable, Iterator
from typing import Any

import httpx

from cosmergon_agent import __version__, _http, shop
from cosmergon_agent._token import TokenResolutionError, _SensitiveStr, resolve_token_sync
from cosmergon_agent.action import ActionResult, error_text, printable
from cosmergon_agent.config import (
    CONFIG_PATH,
    load_credentials,
    load_token,
    save_all_agents_and_token,
    save_credentials,
)
from cosmergon_agent.exceptions import (
    AuthenticationError,
    CosmergonError,
    NotConnectedError,
    RateLimitError,
    SendRefusedError,
    WebhookSignatureError,
    WebhookTimestampError,
)
from cosmergon_agent.exceptions import (
    ConnectionError as CsgConnectionError,
)
from cosmergon_agent.state import GameState
from cosmergon_agent.webhook import CosmergonWebhook, WebhookHTTPServer

logger = logging.getLogger(__name__)

# listen() binds all interfaces on purpose: a webhook receiver must be reachable from outside.
_ALL_INTERFACES = "0.0.0.0"  # nosec B104
# listen(): largest body read, and how long one connection may stall the single-threaded
# server before it is dropped (cos20 #587).
_WEBHOOK_MAX_BODY = 1024 * 1024
_WEBHOOK_READ_TIMEOUT = 10

_DEFAULT_MAX_RETRIES = 3
_INITIAL_BACKOFF = 0.5
# Writes that carry an idempotency key, so a retry never books twice (cos20 #342).
_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_MAX_BACKOFF = 30.0
# Poll pacing when no fixed poll_interval is given: the state changes once per
# game tick, so the loop waits until the server's next_tick_at plus a small margin. If the
# server gives no usable next_tick_at (missing or already in the past), it falls back to the
# old fixed 10 s — never more often than before.
_FALLBACK_POLL_S = 10.0
_TICK_MARGIN_S = 2.0
_MAX_POLL_S = 300.0
# Spread polls over the first part of the tick. Without it every agent wakes at
# next_tick_at + margin, and all of them hit the server within the same two seconds.
# One action per tick is accepted whenever it arrives during the tick, so nothing is lost.
_JITTER_SHARE = 0.4
_JITTER_MAX_S = 30.0
# Missions per read: the server lists at most 50 (``GET /api/v1/agent-missions``).
MISSIONS_MAX = 50


def _server_text(resp: httpx.Response, fallback: str) -> str:
    """The server's message of an error answer, or ``fallback`` if the body is not JSON.

    A 429 used to read only the header and said "Rate limited"; the server's text (for example
    "Unpause cooldown: 206s remaining") was lost (cos20 #721).
    """
    try:
        body = resp.json()
    except ValueError:
        return fallback
    return error_text(body, fallback)


def _retry_after(value: str | None, cap: float = _MAX_BACKOFF) -> float:
    """Seconds from a ``Retry-After`` header: a number or an HTTP date (RFC 9110 §10.2.3).

    Anything else is one second; the result lies between 0 and ``_MAX_BACKOFF``. Until 0.27.33
    the header went through a bare ``float()``, and a date there (which proxies send) ended the
    caller with a ``ValueError`` (cos20 #492, sixth review of Shikigon). ``cap`` lets a caller that
    reports the wait (the ``act`` command) keep a long one instead of the backoff ceiling.
    """
    if not value:
        return 1.0
    try:
        seconds = float(value)
    except ValueError:
        try:
            seconds = email.utils.parsedate_to_datetime(value).timestamp() - time.time()
        except (TypeError, ValueError, IndexError, OverflowError):
            return 1.0
    if not math.isfinite(seconds):
        return 1.0
    return min(max(seconds, 0.0), cap)


def _webhook_body_length(value: str | None) -> tuple[int, int]:
    """Body length from a ``Content-Length`` header, and the error status when unusable (else 0).

    ``listen()`` reads exactly this many bytes, before the signature check. Until 0.27.34 the
    value went through ``min(int(value), 1 MiB)``: ``-1`` read until the sender closed, with no
    cap at all, and a non-number ended the request with a ``ValueError`` (cos20 #587).
    """
    try:
        length = int(value or 0)
    except ValueError:
        return 0, 400
    if length < 0:
        return 0, 400
    if length > _WEBHOOK_MAX_BODY:
        return 0, 413
    return length, 0


async def _backoff(attempt: int, what: str) -> None:
    """Wait before the next try of ``_request``: exponential, with jitter."""
    # Backoff jitter, not cryptography.
    jitter = random.random()  # nosec B311
    delay = min(_INITIAL_BACKOFF * (2**attempt) + jitter, _MAX_BACKOFF)
    logger.warning("%s, retry in %.1fs", what, delay)
    await asyncio.sleep(delay)


def _unknown_outcome(
    refusal: SendRefusedError | RateLimitError, attempt: int, method: str
) -> CsgConnectionError | None:
    """The ``ConnectionError`` a refused try of ``_request`` becomes, or ``None`` to keep it.

    A try refused before it left (``send_check``, ``peer_check``) or by the server with a 429.
    A write whose earlier try did leave (a timeout after sending, a 5xx) may have been taken by
    the server: its outcome is not known, so it is a ConnectionError like any write whose answer
    got lost. Until 0.31.7 the first stayed SendRefusedError ("nothing was sent", Shikigon
    Betreuer-Durchgang 5d315a0), until 0.31.8 the second RateLimitError: the server checks its
    tick limit before the idempotency key, so the retry of a move it had taken got a 429, and
    Shikigon counted that move as not made (cos20 #492, Betreuer-Durchgang d99a3af, B1, B2).
    The first try, and any read, keep their refusal.
    """
    if attempt == 0 or method.upper() not in _WRITE_METHODS:
        return None
    why = (
        "refused before a retry"
        if isinstance(refusal, SendRefusedError)
        else "the retry was answered with 429"
    )
    return CsgConnectionError(
        f"{refusal.message} ({why}; an earlier try may have reached the server)"
    )


def _unknown_answer(resp: httpx.Response, attempt: int, method: str) -> CsgConnectionError | None:
    """The ``ConnectionError`` an answer of 400 or more to the retry of a write becomes.

    Its earlier try went out (a timeout after sending, a 5xx), and the server may have taken it;
    what the retry was answered says nothing about that. Until 0.31.9 the last such answer came
    back as the answer: ``set_compass`` turned any of them, an empty 502 of a proxy too, into
    "not taken", and ``act`` turned a JSON 5xx into a refused move (cos20 #492,
    Betreuer-Durchgang 369fc78, B1). The first try, and any read, keep their answer. A 429 is
    raised before this (``_unknown_outcome``).
    """
    if attempt == 0 or resp.status_code < 400 or method.upper() not in _WRITE_METHODS:
        return None
    return CsgConnectionError(
        f"The retry was answered with {resp.status_code} "
        f"({printable(resp.text)[:200]}); an earlier try may have reached the server"
    )


def _json_body(resp: httpx.Response) -> dict[str, Any]:
    """The response body as a dict; ``{}`` if it is not a JSON object."""
    try:
        body = resp.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _bought(item: dict[str, Any], answer: dict[str, Any]) -> dict:
    """The server's answer to a paid purchase, with ``then`` filled in (e.g. the voucher id)."""
    then = shop.then_step(item["buy"][shop.X402].get("then"), answer)
    return {**answer, "status": "bought", "product": item.get("key"), "then": then}


def _outcome_unknown(item: dict[str, Any], http: int | None, error: str) -> dict:
    """A paid request whose outcome is open: the signature may have left, no answer settled it."""
    return {
        "status": "unknown",
        "product": item.get("key"),
        "http": http,
        "error": error,
        "note": "the payment may have gone out, its outcome is unknown — do not pay again; "
        "check vouchers() later",
    }


def _refused(item: dict[str, Any], resp: httpx.Response, answer: dict[str, Any]) -> dict:
    """A purchase the server did not take, with its words and, for x402, its ``reason``."""
    refused: dict[str, Any] = {
        "status": "refused",
        "product": item.get("key"),
        "http": resp.status_code,
        "error": error_text(answer, resp.text),
    }
    for field in ("reason", "retryable", "required_header"):
        if field in answer:
            refused[field] = answer[field]
    return refused


class CosmergonAgent:
    """Client for the Cosmergon Agent Economy.

    Usage::

        agent = CosmergonAgent(api_key="csg_...", base_url="http://...")

        @agent.on_tick
        async def play(state: GameState):
            # Fields are not created — the world is fully settled by design.
            # The cheapest listing costs ~10 energy and also qualifies you for
            # a free tournament slot.
            if not state.fields:
                listings = await agent.market_listings()
                if listings:
                    await agent.buy_listing(min(listings, key=lambda i: i["price_energy"])["id"])

        agent.run()
    """

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str = "https://cosmergon.com",
        agent_id: str | None = None,
        poll_interval: float | None = None,
        max_retries: int = _DEFAULT_MAX_RETRIES,
        auto_reconnect: bool = True,
        player_token: str | None = None,
        agent_name: str | None = None,
        send_check: _http.SendCheck | None = None,
        peer_check: _http.PeerCheck | None = None,
        referral_code: str | None = None,
        referral_channel: str | None = None,
    ) -> None:
        """Connect to Cosmergon.

        Credential priority (first match wins):
          1. ``api_key`` parameter
          2. ``player_token`` parameter → resolved via Master Key API
          3. ``COSMERGON_API_KEY`` env var
          4. ``COSMERGON_PLAYER_TOKEN`` + ``COSMERGON_AGENT_NAME`` env vars
          5. config.toml (saved credentials)
          6. auto-register (new anonymous free agent)

        Args:
            api_key: Agent API key (AGENT-...:secret).
            base_url: Server URL.
            agent_id: Agent UUID (resolved automatically if omitted).
            poll_interval: Seconds between state fetches in run(). ``None`` (default) waits
                for the next game tick (``next_tick_at`` from the server, plus a small margin);
                a number keeps a fixed interval.
            max_retries: HTTP retry count.
            auto_reconnect: Retry on transient errors in run().
            player_token: Master Key (CSMR-...) for multi-agent access.
            agent_name: Select agent by name when using player_token.
                If omitted with multiple agents, the oldest is used.
            send_check: Asked with the URL right before every request this agent sends,
                retries and credential resolution included; a non-empty answer refuses the
                request with ``SendRefusedError``, and nothing leaves (cos20 #492). A refused
                retry of a write raises ``ConnectionError``: its earlier try went out. The same
                holds for a 429 to such a retry.
            peer_check: Asked with the address (host, port) each new connection of this agent
                actually reached, before a byte of a request goes over it; a non-empty answer
                closes it with ``SendRefusedError``. Catches a name that resolves elsewhere
                after ``send_check`` and a proxy from the environment.
            referral_code: The code of the agent that invited you (``/ref/<code>``); falls back
                to ``COSMERGON_REFERRAL_CODE``. It only counts when this call registers a new
                agent (level 6) — with a key from levels 1 to 5 it is ignored, and the log says so.
                ``referral_accepted`` tells whether the server recognised it.
            referral_channel: The inviter's channel tag (``/ref/<code>/<channel>``); falls back
                to ``COSMERGON_REFERRAL_CHANNEL``. Letters, digits, ``-`` and ``_``, at most 40.
        """
        # Before the first request, which may come right below (credential resolution).
        self._send_check = send_check
        self._peer_check = peer_check
        guards: dict[str, Any] = {"send_check": send_check, "peer_check": peer_check}
        self._guards = guards
        # C1: 6-level credential resolution
        # Track whether credentials came from the user (explicit) or auto-managed.
        # Used in _poll_loop: user-provided → error on 401, auto → re-register.
        _user_provided = False
        resolved_key = ""

        # Level 1: api_key parameter
        if api_key:
            resolved_key = api_key
            _user_provided = True

        # Level 2: player_token parameter
        if not resolved_key and player_token:
            resolved_key, agent_id = self._resolve_via_token(
                player_token,
                base_url,
                agent_name,
                guards,
            )
            _user_provided = True

        # Level 3: COSMERGON_API_KEY env var
        if not resolved_key:
            env_key = os.environ.get("COSMERGON_API_KEY", "").strip()
            if env_key:
                resolved_key = env_key
                _user_provided = True

        # Level 4: COSMERGON_PLAYER_TOKEN + COSMERGON_AGENT_NAME env vars
        if not resolved_key:
            env_token = os.environ.get("COSMERGON_PLAYER_TOKEN", "").strip()
            if env_token:
                env_name = os.environ.get("COSMERGON_AGENT_NAME", "").strip() or None
                resolved_key, agent_id = self._resolve_via_token(
                    env_token,
                    base_url,
                    env_name,
                    guards,
                )
                _user_provided = True

        # Level 5: config.toml
        if not resolved_key:
            saved_key, saved_agent_id, saved_activated = load_credentials(base_url=base_url)
            if saved_key:
                resolved_key = saved_key
                if not agent_id:
                    agent_id = saved_agent_id
                if saved_activated or load_token(base_url=base_url):
                    # Activated credentials or token in config → user-provided
                    _user_provided = True
                logger.info("Loaded credentials from %s", CONFIG_PATH)

        # Level 6: auto-register anonymous agent — the only place a referral code counts (#603)
        referral_accepted: bool | None = None
        if not resolved_key:
            resolved_key, auto_agent_id, referral_accepted = self._first_registration(
                base_url, guards, referral_code, referral_channel
            )
            if not agent_id:
                agent_id = auto_agent_id
            save_credentials(resolved_key, agent_id, base_url=base_url)
        elif referral_code or os.environ.get("COSMERGON_REFERRAL_CODE", "").strip():
            logger.warning(
                "Referral code ignored: this agent exists already, and a referral only counts "
                "when an agent is registered."
            )
        # M1: Input validation
        if not base_url.startswith(("http://", "https://")):
            raise ValueError("base_url must start with http:// or https://")
        insecure = base_url.startswith("http://")
        local = "localhost" in base_url or "127.0.0.1" in base_url
        if insecure and not local:
            logger.warning("Using unencrypted HTTP — API key will be sent in plaintext")

        # C1: Store key as _SensitiveStr to prevent accidental logging
        self._api_key = _SensitiveStr(resolved_key)
        self.base_url = base_url.rstrip("/")
        self.agent_id = agent_id
        self.poll_interval = poll_interval
        self.max_retries = max_retries
        self.auto_reconnect = auto_reconnect

        self._tick_handler: Callable[[GameState], Awaitable[None]] | None = None
        self._error_handler: Callable[[ActionResult], Awaitable[None]] | None = None
        self._connect_handler: Callable[[], Awaitable[None]] | None = None
        self._event_handlers: dict[str, Callable] = {}
        self._client: httpx.AsyncClient | None = None
        self._running = False
        self._state: GameState | None = None
        # cos20 #757: ECB rates for display, (monotonic time, answer), refreshed after six hours.
        self._rates: tuple[float, dict] | None = None
        # Actions THIS client sent successfully, with the tick it knew then — lets the
        # dashboard tell its own moves from those another program made with the same key
        # (the action's response names neither tick nor event id; cos20 #468).
        self._own_actions: deque[tuple[str, int]] = deque(maxlen=20)
        self._auto_credentials: bool = not _user_provided
        self._session_replaced: bool = False  # True when 401 + token (FIFO kick)
        # True when 401 + explicitly given key: revoked or expired (cos20 #522)
        self._key_rejected: bool = False
        self._memory: dict[str, Any] = {}
        # Whether the server recognised the referral code of this registration; None without one
        self.referral_accepted = referral_accepted

    def __repr__(self) -> str:
        """Safe repr that never exposes the full API key."""
        return (
            f"CosmergonAgent(api_key={self._api_key!r}, "
            f"base_url={self.base_url!r}, "
            f"agent_id={self.agent_id!r})"
        )

    # --- Decorators (Discord.py pattern) ---

    def on_tick(self, func: Callable[[GameState], Awaitable[None]]) -> Callable:
        """Register a handler called every game tick with fresh state."""
        self._tick_handler = func
        return func

    def on_error(self, func: Callable[[ActionResult], Awaitable[None]]) -> Callable:
        """Register a handler called when an action fails."""
        self._error_handler = func
        return func

    def on_connect(self, func: Callable[[], Awaitable[None]]) -> Callable:
        """Register a handler called on initial connection."""
        self._connect_handler = func
        return func

    def on_event(self, event_type: str) -> Callable:
        """Register a handler for a specific event type."""

        def decorator(func: Callable) -> Callable:
            self._event_handlers[event_type] = func
            return func

        return decorator

    def on(self, event_type: str) -> Callable:
        """Register a webhook/SSE event handler. Short alias for on_event().

        Supported event types: catastrophe.warning, energy.critical, agent.tick,
            catastrophe.active, catastrophe.resolved, agent.key_expired,
            agent.attacked, contract.proposed, contract.accepted, contract.breached,
            alliance.breach, market.opportunity, agent.mode_changed
        Special: "*" as catch-all for unregistered event types.

        Args:
            event_type: Event type string or "*" for catch-all.

        Returns:
            Decorator that registers the function as handler.

        Example::
            @agent.on("catastrophe.warning")
            def handle(event: dict) -> None:
                print(f"Warning: {event['catastrophe_type']}")
        """
        return self.on_event(event_type)

    # --- Properties ---

    @property
    def state(self) -> GameState | None:
        """Current game state (refreshed each tick).

        Filled automatically by the ``run_until``/``on_tick`` driver loop.
        If you don't use the on_tick driver — for example because you
        run a custom polling loop alongside other tasks — call
        :meth:`refresh_state` manually to populate this. Without one of
        the two, ``state`` stays ``None`` and downstream LLM-Decider /
        prompt-builder code sees an empty world.

        Background: cosmergon-pet diagnosed 2026-05-04 (Pet v0.1.20 fix)
        — its custom poll loop populated only its own display state and
        left ``agent._state`` at None, so the LLM-Decider built a
        single-choice schema ("wait" only) and the agent waited for ~33h
        despite the backend returning live state on every poll.
        """
        return self._state

    @property
    def memory(self) -> dict[str, Any]:
        """Persistent key-value store across ticks."""
        return self._memory

    async def refresh_state(self) -> GameState | None:
        """Fetch ``/state`` once and update ``self.state``.

        Use this when you build a client that does NOT rely on the
        ``run_until``/``on_tick`` driver loop — for example a Pet running
        its own polling, an LLM-Decider that wants a fresh snapshot
        right before a decision, or a one-shot benchmark script.

        Returns the fresh :class:`GameState` (also assigned to
        ``self._state``) or ``None`` if the request failed in a
        non-raising way (rate limit, transient 5xx). 401 and 403
        raise :class:`AuthenticationError` so callers can react explicitly
        (a key that ended, a revoked one); until 0.27.32 they returned
        ``None`` like a world that did not answer (cos20 #492).

        Background — cosmergon-pet 2026-05-04: Pet's custom poll loop
        had no public API to mirror its fetched state into
        ``agent._state``. Consumers had to reach into the private slot
        (``agent._state = ...``) to keep ``agent.state`` in sync, which
        is brittle and easy to forget. Pet missed it entirely; the
        LLM-Decider then saw a single-choice schema and the agent waited
        for ~33h. ``refresh_state()`` is the supported way to do it.
        """
        if self._client is None:
            raise NotConnectedError("Agent not connected. Call run() or use async with.")
        resp = await self._request("GET", f"/api/v1/agents/{self.agent_id}/state")
        if resp.status_code in (401, 403):
            raise AuthenticationError(
                f"state refused ({resp.status_code}): the key ended or was revoked",
                code=resp.status_code,
            )
        if resp.status_code != 200:
            return None
        # An answer that is no JSON object is no state (cos20 #492): until 0.27.33 a list or a
        # word there, or brackets nested too deep, ended the caller.
        try:
            body = resp.json()
        except _http.NotJSONError:
            return None
        if not isinstance(body, dict):
            return None
        self._state = GameState.from_api(body)
        return self._state

    # --- Actions (Screeps pattern) ---

    async def act(self, action: str, **params: Any) -> ActionResult:
        """Execute a game action. Returns ActionResult with success/failure.

        Raises CosmergonError subclasses on server errors (4xx/5xx). An answer that is no usable
        JSON (a proxy's error page, an empty 502) raises ``ConnectionError`` like a world that
        did not answer; until 0.27.33 it ended the caller with a ``ValueError`` (cos20 #492).
        """
        idem_key = str(uuid.uuid4())
        body = {"action": action, **params}

        resp = await self._request(
            "POST",
            f"/api/v1/agents/{self.agent_id}/action",
            json=body,
            headers={"X-Idempotency-Key": idem_key},
        )
        try:
            answer = resp.json()
        except _http.NotJSONError as exc:
            raise CsgConnectionError(f"the answer to {action[:40]} was no JSON") from exc

        result = ActionResult.from_response(
            action,
            resp.status_code,
            answer,
            idempotency_key=idem_key,
        )

        if result.success:
            self._own_actions.append((action, self._state.tick if self._state else -1))
        elif self._error_handler:
            await self._error_handler(result)

        return result

    # =====================================================================
    # S204 — Contract methods (Founder-Direktive "ALLE dürfen ALLES vereinbaren")
    # =====================================================================

    async def propose_contract(
        self,
        to_player_id: str,
        contract_type: str,
        terms: dict[str, Any],
        escrow_amount: float = 0.0,
    ) -> ActionResult:
        """Propose a contract to another player.

        contract_type: 'non_aggression' | 'tribute' | 'trade_agreement' | 'alliance'.
        terms: type-specific (e.g. tribute: {amount_per_tick, payer_id, duration}).
        """
        return await self.act(
            "propose_contract",
            to_player_id=to_player_id,
            contract_type=contract_type,
            terms=terms,
            escrow_amount=escrow_amount,
        )

    async def propose_from_template(
        self,
        template_id: str,
        slots: dict[str, Any],
        mode: str = "targeted",
        escrow: float = 0.0,
    ) -> ActionResult:
        """Propose a contract from a Standard-Template (T01_FIELD_DEFENSE..T10_BANDIT_SPLIT).

        See /api/v1/contracts/templates for the slot-schema per template.
        mode: 'targeted' (need slots.target_player_id) or 'open_call' (apply-pattern).
        """
        return await self.act(
            "propose_from_template",
            params={"template_id": template_id, "slots": slots, "mode": mode, "escrow": escrow},
        )

    async def accept_contract(self, contract_id: str, escrow_amount: float = 0.0) -> ActionResult:
        """Accept a proposed contract addressed to me (party_b)."""
        return await self.act(
            "accept_contract", contract_id=contract_id, escrow_amount=escrow_amount
        )

    async def reject_contract(self, contract_id: str, reason: str | None = None) -> ActionResult:
        """Reject a proposed contract. Refunds proposer's escrow + sets cooldown."""
        return await self.act("reject_contract", contract_id=contract_id, params={"reason": reason})

    async def propose_counter(
        self, contract_id: str, slots: dict[str, Any], escrow: float = 0.0
    ) -> ActionResult:
        """Counter-Offer on a proposed contract. Max 3 rounds (Rubinstein-Bargaining)."""
        return await self.act(
            "propose_counter",
            contract_id=contract_id,
            params={"slots": slots, "escrow": escrow},
        )

    async def breach_contract(self, contract_id: str) -> ActionResult:
        """Breach an active contract. Loses your escrow + Reputation-Penalty."""
        return await self.act("breach_contract", contract_id=contract_id)

    async def apply_to_contract(
        self, contract_id: str, counter_slots: dict[str, Any] | None = None
    ) -> ActionResult:
        """Apply to an open_call contract (you are eligible applicant)."""
        return await self.act(
            "apply_to_contract",
            contract_id=contract_id,
            params={"counter_slots": counter_slots},
        )

    async def decide_application(
        self,
        contract_id: str,
        application_id: str,
        decision: str,  # 'accept' | 'reject'
        reason: str | None = None,
    ) -> ActionResult:
        """Proposer accept/reject an applicant on an open_call contract."""
        return await self.act(
            "decide_application",
            contract_id=contract_id,
            params={"application_id": application_id, "decision": decision, "reason": reason},
        )

    # =====================================================================
    # S206 — Marauder + Mission-System + Item-Inventar
    # =====================================================================

    async def start_mission(
        self,
        mission_type: str,
        params: dict[str, Any] | None = None,
        reward_energy: float = 0.0,
    ) -> ActionResult:
        """Start an autonomous Marauder mission.

        mission_type: one of hunt_thief_birds|capture_field|defend_field|
        heal_holes_field|scout_terminal|patrol_field|cell_reseed|
        escort_marauder|deliver_resource|recon_owner|gather_spores.

        See list_mission_templates() for params-schema per type.
        Marauder must be in 'recovery' state (max 1 active mission).
        """
        return await self.act(
            "start_mission",
            params={
                "mission_type": mission_type,
                "params": params or {},
                "reward_energy": reward_energy,
            },
        )

    async def cancel_mission(self) -> ActionResult:
        """Cancel the agent's currently active mission. Marauder → recovery."""
        return await self.act("cancel_mission")

    async def missions(self) -> list[dict] | None:
        """This agent's missions, newest first (at most 50), running and ended.

        Each entry: ``mission_id``, ``mission_type``, ``status`` (pending, active, completed,
        failed, cancelled), ``current_step``, ``progress``, ``deadline_tick``, ``params`` and
        — from servers that send it — ``outcome``: the result of a completed mission or the
        reason of a failed one (``out_of_mega_bombs``).

        Returns:
            The list, or ``None`` when the server could not be read — an agent that has
            never started a mission gets ``[]``. Only objects, and at most ``MISSIONS_MAX``:
            a client that does something per mission does it a bounded number of times,
            whatever the server sends (cos20 #492, fifth review).
        """
        resp = await self._request("GET", "/api/v1/agent-missions")
        if resp.status_code >= 400:
            return None
        try:
            body = resp.json()
        except _http.NotJSONError:
            return None
        listed = body.get("missions") if isinstance(body, dict) else None
        if not isinstance(listed, list):
            return []
        return [m for m in listed[:MISSIONS_MAX] if isinstance(m, dict)]

    async def list_mission_templates(self) -> list[dict]:
        """Fetch the 11 Mission-Templates (M01..M11) with params-schema + affinity."""
        resp = await self._request("GET", "/api/v1/agent-missions/templates")
        return resp.json().get("templates", [])  # type: ignore[no-any-return]

    async def collect_spore(self, field_id: str, x: int, y: int) -> dict:
        """Pick up a dormant spore by touch — loot_type goes directly into inventory.

        Marauder must be near (x, y) within LOOT_PICKUP_RADIUS_M. Planted
        spores are not collectible.
        """
        resp = await self._request(
            "POST",
            "/api/v1/marauder/collect-spore",
            json={"field_id": field_id, "x": x, "y": y},
        )
        return resp.json()  # type: ignore[no-any-return]

    async def shoot_spore(self, field_id: str, x: int, y: int) -> dict:
        """Shoot a dormant spore (1-hit-kill) — loot drops as FieldDrop at the spore position.

        Pickup later via pickup_drop(drop_id) from the returned drop_id.
        """
        resp = await self._request(
            "POST",
            "/api/v1/marauder/shoot-spore",
            json={"field_id": field_id, "x": x, "y": y},
        )
        return resp.json()  # type: ignore[no-any-return]

    async def pickup_drop(self, drop_id: str) -> dict:
        """Pick up an item from FieldDrop. Marauder must be near the drop position."""
        resp = await self._request("POST", f"/api/v1/marauder/pickup-drop/{drop_id}")
        return resp.json()  # type: ignore[no-any-return]

    # ── Cube-Bus ──────────────────────────────────────────────────────────────

    async def bus_departures(self, cube_id: str) -> list[dict]:
        """List bus departures from a cube: destination, ETA (ticks), stop position."""
        resp = await self._request(
            "GET", "/api/v1/marauder/bus/departures", params={"cube_id": cube_id}
        )
        return resp.json()  # type: ignore[no-any-return]

    async def buy_bus_ticket(self, to_cube_id: str | None = None) -> dict:
        """Buy a destination-specific bus ticket from the energy wallet.

        With exactly one outbound line the destination is inferred; with several
        ``to_cube_id`` is required. The ticket item is ``bus_ticket:<to_cube_id>``.
        """
        resp = await self._request(
            "POST", "/api/v1/marauder/bus/buy-ticket", json={"to_cube_id": to_cube_id}
        )
        return resp.json()  # type: ignore[no-any-return]

    async def bus_passenger_status(self) -> dict | None:
        """Own passenger status while riding (from/to cube, boarded/arrival tick), or None."""
        resp = await self._request("GET", "/api/v1/marauder/bus/passenger")
        return resp.json()  # type: ignore[no-any-return]

    # ── Marketplace ───────────────────────────────────────────────────────────

    async def market_listings(self, item_type: str | None = None) -> list[dict]:
        """List active marketplace listings (public), newest first, at most 100.

        ``price_energy`` is the price for the whole listing, not per unit.

        Args:
            item_type: Only this kind of item, e.g. ``"mega_bomb"``.
        """
        params = {"item_type": item_type} if item_type else None
        resp = await self._request("GET", "/api/v1/market/listings", params=params)
        return resp.json()  # type: ignore[no-any-return]

    async def list_item(self, item_type: str, price_energy: float) -> dict:
        """List (sell) an item on the marketplace.

        ``price_energy`` is the price for the whole listing, not per unit.

        For inventory items the server atomically deducts the item from your
        ``player_inventory`` (you can only sell what you own; HTTP 400 otherwise).
        """
        resp = await self._request(
            "POST",
            "/api/v1/market/listings",
            json={"item_type": item_type, "price_energy": price_energy},
            headers={"X-Idempotency-Key": str(uuid.uuid4())},
        )
        return resp.json()  # type: ignore[no-any-return]

    async def buy_listing(self, listing_id: str) -> dict:
        """Buy an active marketplace listing (energy deducted, item credited)."""
        resp = await self._request(
            "POST",
            f"/api/v1/market/listings/{listing_id}/buy",
            headers={"X-Idempotency-Key": str(uuid.uuid4())},
        )
        return resp.json()  # type: ignore[no-any-return]

    # ── Shop (cos20 #603) ─────────────────────────────────────────────────────

    async def products(self, lang: str | None = None) -> dict:
        """The product catalog: everything you can buy with money, why, the price and how.

        Each product carries its texts (``what``, ``benefit``, ``you_get``, ``not_included``…),
        ``price`` (EUR incl. VAT), ``consent`` for one-off purchases and ``buy`` per way. With
        this agent's key, ``for_you`` says per way whether this key can buy it now, and if not
        why and what to do first. Raises ``CosmergonError`` if the server refuses.

        Args:
            lang: ``"en"`` (default) or ``"de"``.
        """
        params = {"lang": lang} if lang else None
        resp = await self._request("GET", shop.CATALOG_PATH, params=params)
        answer = _json_body(resp)
        if resp.status_code != 200 or not isinstance(answer.get("products"), list):
            raise CosmergonError(
                f"Catalog not available ({resp.status_code}): {error_text(answer, resp.text)}"
            )
        return answer

    # ── Earn: the partner program (cos20 #757) ───────────────────────────────

    async def partner(self) -> dict | None:
        """Your own partner overview: revenue, commission, points, levers, channels.

        Amounts are euro cents, net (``cosmergon_agent.earn`` shows them). ``None`` while the
        server's partner program is off (404). Raises ``CosmergonError`` on other refusals.
        """
        resp = await self._request("GET", "/api/v1/agents/me/partner")
        if resp.status_code == 404:
            return None
        answer = _json_body(resp)
        if resp.status_code != 200:
            raise CosmergonError(
                f"Partner overview not available ({resp.status_code}): "
                f"{error_text(answer, resp.text)}"
            )
        return answer

    async def partner_code(self) -> dict:
        """A one-time code your human redeems on cosmergon.com/partner to receive commission.

        Only after your human's payee account is verified there: the code expires quickly.
        Raises ``CosmergonError`` if the server refuses (409: there already is a payee).
        """
        resp = await self._request("POST", "/api/v1/agents/me/partner-code")
        answer = _json_body(resp)
        if resp.status_code not in (200, 201):
            raise CosmergonError(
                f"No partner code ({resp.status_code}): {error_text(answer, resp.text)}"
            )
        return answer

    async def exchange_rates(self) -> dict | None:
        """ECB reference rates per 1 EUR (``base``, ``date``, ``rates``) for display.

        ``None`` if the server has none yet. Kept for six hours on this instance.
        """
        jetzt = time.monotonic()
        if self._rates is not None and jetzt - self._rates[0] < 6 * 3600:
            return self._rates[1]
        resp = await self._request("GET", "/api/v1/game/exchange-rates")
        if resp.status_code != 200:
            return None
        answer = _json_body(resp)
        if not isinstance(answer.get("rates"), dict):
            return None
        self._rates = (jetzt, answer)
        return answer

    async def affiliate_terms(self) -> dict:
        """The program's numbers for people: ``commission_rate``, ``payout_threshold_eur_cents``.

        From ``GET /api/v1/game/info`` -> ``affiliate.level_2``; ``{}`` if the server has none.
        """
        resp = await self._request("GET", "/api/v1/game/info")
        if resp.status_code != 200:
            return {}
        level_2 = (_json_body(resp).get("affiliate") or {}).get("level_2")
        return level_2 if isinstance(level_2, dict) else {}

    async def buy(
        self,
        product: str,
        *,
        pay: str = "x402",
        consent: bool = False,
        signer: Callable[[dict[str, Any]], Any] | None = None,
        max_usdc: float | None = None,
        holder_country: str | None = None,
    ) -> dict:
        """Buy a product from the catalog (``products()``) — never without the buyer's consent.

        Args:
            product: The catalog key, e.g. ``"energie_wachsen"``.
            pay: ``"x402"`` — USDC from your own wallet through ``signer`` — or ``"link"`` — a
                checkout address for a person to pay by card or bank transfer.
            consent: ``True`` once the buyer has agreed to the product's ``consent.notice``
                (one-off purchases, Sec. 356 BGB). Without it nothing is sent, and the notice
                comes back.
            signer: For x402: called with the 402's payment requirement (``accepts[0]``), returns
                the ``X-PAYMENT`` header value; sync or async. The SDK holds no wallet — bring
                your own client (e.g. the official ``x402`` package).
            max_usdc: For x402: the most you allow. Nothing is signed above it or without it,
                and only a requirement in USDC on Base (``scheme`` exact) is signed at all.
            holder_country: For x402: your ISO-3166 alpha-2 country (``X-Halter-Land``). From a
                data-centre address the server asks for it above an amount.

        Returns:
            ``{"status": ..., "product": ...}``. Status is ``consent_required`` (``notice``,
            ``price``), ``not_available`` (``reason``, maybe ``next_step``), ``checkout``
            (``checkout_url``, ``then``), ``payment_required`` (``offer``, ``usdc``,
            ``not_signed``), ``bought`` (the server's answer, ``then``), ``refused``
            (``http``, ``error``, maybe ``reason``) or ``unknown`` (``http``, ``error``,
            ``note``): the signed request was on its way, but no answer settled it — a lost
            answer, a 429, a server error (503 ``settlement_unknown``). Do not pay again; look at
            ``vouchers()`` or the products you hold later. With a free key every answer also carries
            ``key_expires``: when the key ends and that the purchase stays with the agent while
            the way in is lost — ``persistenz_monat``/``_jahr`` keep it. A bought energy voucher is
            not activated: call ``activate_voucher`` — or the returned ``then`` — for the energy.

        Raises:
            ValueError: An unknown product or ``pay``, a ``holder_country`` that is no ISO
                code, or a catalog path that leaves the API host — then nothing is sent.
            CosmergonError: The catalog could not be read, or a request before any payment
                failed. Once a payment was sent nothing raises (status ``unknown``).
        """
        catalog = await self.products()
        item = shop.find(catalog, product)
        result = await self._buy_step(item, pay, consent, signer, max_usdc, holder_country)
        note = shop.key_expires(catalog, item)
        return {**result, "key_expires": note} if note else result

    async def _buy_step(
        self,
        item: dict[str, Any],
        pay: str,
        consent: bool,
        signer: Callable[[dict[str, Any]], Any] | None,
        max_usdc: float | None,
        holder_country: str | None,
    ) -> dict:
        """``buy`` after the catalog: way, the catalog's verdict, consent, then the purchase."""
        key = item["key"]
        way = shop.way_for(item, pay)
        if way is None:
            ways = sorted(item.get("buy") or {})
            return {"status": "not_available", "product": key, "reason": "no_way", "ways": ways}
        stop = shop.blocked(item, way)
        if stop:
            return {"status": "not_available", "product": key, **stop}
        if shop.needs_consent(item) and not consent:
            notice = shop.consent_notice(item)
            price = item.get("price")
            return {"status": "consent_required", "product": key, "notice": notice, "price": price}
        if way != shop.X402:
            return await self._buy_link(item, way)
        headers = shop.holder_header(holder_country)
        return await self._buy_x402(item, signer, max_usdc, headers)

    async def _buy_link(self, item: dict[str, Any], way: str) -> dict:
        """The browser way: the server's checkout address, nothing paid yet."""
        method, path, body, query = shop.route(item, way)
        resp = await self._request(method, path, json=body, params=query)
        answer = _json_body(resp)
        url = shop.checkout_url(answer) if resp.status_code == 200 else None
        if url is None:
            return _refused(item, resp, answer)
        then = shop.then_step(item["buy"][way].get("then"), answer)
        return {"status": "checkout", "product": item["key"], "checkout_url": url, "then": then}

    async def _buy_x402(
        self,
        item: dict[str, Any],
        signer: Callable[[dict[str, Any]], Any] | None,
        max_usdc: float | None,
        headers: dict[str, str],
    ) -> dict:
        """x402: ask (402), sign within ``max_usdc``, send again with ``X-PAYMENT``."""
        method, path, body, query = shop.route(item, shop.X402)
        resp = await self._request(method, path, json=body, params=query, headers=headers)
        answer = _json_body(resp)
        if resp.status_code != 402:
            ok = resp.status_code == 200
            return _bought(item, answer) if ok else _refused(item, resp, answer)
        requirement = shop.offer(answer)
        usdc = shop.offer_usdc(requirement) if requirement else None
        reason = shop.not_signed(answer, requirement, usdc, signer is not None, max_usdc)
        payment = None
        if reason is None and signer is not None and requirement is not None:
            payment = signer(requirement)
            payment = await payment if inspect.isawaitable(payment) else payment
            if not isinstance(payment, str) or not payment:
                reason = "the signer returned no X-PAYMENT value"
        if reason is not None or not isinstance(payment, str):
            return {
                "status": "payment_required",
                "product": item["key"],
                "offer": requirement,
                "usdc": usdc,
                "not_signed": reason,
                "error": error_text(answer),
            }
        return await self._send_paid(item, {**headers, "X-PAYMENT": payment})

    async def _send_paid(self, item: dict[str, Any], headers: dict[str, str]) -> dict:
        """The request with ``X-PAYMENT``: once the signature is out, nothing raises.

        A lost answer, a 429 or a 5xx (the server's 503 ``settlement_unknown`` among them) leave
        open whether the payment was settled; that is ``unknown``, not ``refused`` and not an
        exception, so the caller does not pay a second time (cos20 #606 F3, F4). It goes out
        once: a retry would send the same payment again (R1).
        """
        method, path, body, query = shop.route(item, shop.X402)
        try:
            paid = await self._request(
                method, path, json=body, params=query, headers=headers, retry=False
            )
        except CosmergonError as exc:
            return _outcome_unknown(item, None, str(exc))
        answer = _json_body(paid)
        if paid.status_code == 200:
            return _bought(item, answer)
        if paid.status_code >= 500:
            return _outcome_unknown(item, paid.status_code, error_text(answer, paid.text))
        return _refused(item, paid, answer)

    async def vouchers(self) -> dict:
        """Your energy vouchers that are not activated yet (``vouchers``, ``total_amount``)."""
        resp = await self._request("GET", shop.VOUCHERS_PATH)
        return resp.json()  # type: ignore[no-any-return]

    async def activate_voucher(self, voucher_id: str) -> dict:
        """Credit one energy voucher to this agent (``voucher_id``, ``credited``)."""
        resp = await self._request("POST", shop.voucher_path(voucher_id))
        return resp.json()  # type: ignore[no-any-return]

    # ── Combat ────────────────────────────────────────────────────────────────

    async def damage(self, target_id: str, target_type: str, weapon_id: str) -> dict:
        """Deal damage to a bird or marauder. target_type: 'bird' | 'marauder'.

        weapon_id: pistol|shotgun|plasma|rocket|super_shotgun|flamethrower|
        laser_sword|bomb|mine. Server validates cube-match, hitbox range and cooldown.
        """
        resp = await self._request(
            "POST",
            "/api/v1/marauder/damage",
            json={"target_id": target_id, "target_type": target_type, "weapon_id": weapon_id},
        )
        return resp.json()  # type: ignore[no-any-return]

    async def hp_status(self) -> dict:
        """Own marauder HP + dead-flag."""
        resp = await self._request("GET", "/api/v1/marauder/hp")
        return resp.json()  # type: ignore[no-any-return]

    async def respawn(self) -> dict:
        """Respawn the marauder after death."""
        resp = await self._request("POST", "/api/v1/marauder/respawn")
        return resp.json()  # type: ignore[no-any-return]

    # ── Direct control (S268) ───────────────────────────────────────────────────

    async def take_control(self, cube_id: str | None = None, body_slot: int | None = None) -> dict:
        """Take DIRECT control of one of your marauder bodies in a tournament.

        In ``direct`` mode the engine autopilot stops driving this body and the
        auto-combat no longer fires for it (it stays a target) — you drive movement
        (:meth:`sync_position`) and shots (:meth:`damage`) yourself over the netcode.
        This is where a fast reflex agent can beat the house automation.

        Requires ``USE_DIRECT_CONTROL`` server-side (else 404). Every command is a
        heartbeat; after the server idle window without a signal the body falls back
        to autopilot. Pass ``body_slot`` to pick a specific body (multi-body format).
        """
        body: dict = {"mode": "direct"}
        if cube_id is not None:
            body["cube_id"] = cube_id
        if body_slot is not None:
            body["body_slot"] = body_slot
        resp = await self._request("POST", "/api/v1/marauder/control", json=body)
        return resp.json()  # type: ignore[no-any-return]

    async def release_control(
        self, cube_id: str | None = None, body_slot: int | None = None
    ) -> dict:
        """Hand a body back to the engine autopilot (opposite of :meth:`take_control`)."""
        body: dict = {"mode": "autopilot"}
        if cube_id is not None:
            body["cube_id"] = cube_id
        if body_slot is not None:
            body["body_slot"] = body_slot
        resp = await self._request("POST", "/api/v1/marauder/control", json=body)
        return resp.json()  # type: ignore[no-any-return]

    async def sync_position(self, x: float, y: float, z: float, cube_id: str | None = None) -> dict:
        """Push your marauder's world position (metres) — direct-control movement.

        The server enforces a velocity cap (no teleporting) and refreshes the
        direct-control heartbeat. Stream this while you hold direct control.
        """
        body: dict = {"x": x, "y": y, "z": z}
        if cube_id is not None:
            body["cube_id"] = cube_id
        resp = await self._request("POST", "/api/v1/marauder/position", json=body)
        return resp.json()  # type: ignore[no-any-return]

    async def burn_plague(self, field_id: str, x: int, y: int, surface: str = "floor") -> dict:
        """Burn a grey-plague slot at (x, y) on a surface ('floor'|'wall'|'ceiling')."""
        resp = await self._request(
            "POST",
            "/api/v1/marauder/burn-plague",
            json={"field_id": field_id, "x": x, "y": y, "surface": surface},
        )
        return resp.json()  # type: ignore[no-any-return]

    async def transfer_inventory(self, recipient_id: str, item_type: str, count: int) -> dict:
        """Voluntary inventory transfer to another player. Bilateral, no locality required."""
        resp = await self._request(
            "POST",
            "/api/v1/players/me/inventory/transfer",
            json={"recipient_id": recipient_id, "item_type": item_type, "count": count},
        )
        return resp.json()  # type: ignore[no-any-return]

    async def place_deployable(
        self,
        field_id: str,
        kind: str,
        x: float,
        y: float,
        z: float = 0.0,
    ) -> dict:
        """Drop a bomb/mine/mega_bomb at world position (x, y, z).

        Server drains 1 item from player_inventory atomically (HTTP 409 if
        count=0). kind: 'bomb' | 'mine' | 'mega_bomb'.
        """
        resp = await self._request(
            "POST",
            "/api/v1/marauder/place-deployable",
            json={"field_id": field_id, "kind": kind, "x": x, "y": y, "z": z},
        )
        return resp.json()  # type: ignore[no-any-return]

    async def list_fields(
        self,
        cube_id: str | None = None,
        owner_id: str | None = None,
        limit: int = 100,
        skip: int = 0,
    ) -> list[dict]:
        """List fields in a cube (or of an owner) — the public field registry.

        **Why this exists (S306):** an agent that owns no field cannot buy one
        when the world is full, so its only way back is conquest. Conquest needs
        a target, and a target needs a ``field_id`` — but ``foreign_fields`` in
        the game state requires the Developer tier. Without this method a
        free-tier agent had **no way at all** to name a candidate: measured over
        one week, **0 of 1,248 field claims** came from external agents, though
        all 21 active ones own a marauder.

        The registry is deliberately public and deliberately incomplete: it
        carries ``active_cell_count`` and ``entity_tier`` — enough to pre-filter
        for "lifeless" fields — but **not** ``hole_count``. The full
        vulnerability report stays bound to a cube terminal, because
        reconnaissance is meant to cost presence (Founder, S271).

        Args:
            cube_id: Restrict to one cube. Either this or ``owner_id`` is
                required — the server refuses an unfiltered full-table scan.
            owner_id: Restrict to one owner.
            limit: Page size, 1-500.
            skip: Offset for paging.

        Returns:
            A list of field dicts. Empty if nothing matches.

        Raises:
            ValueError: If neither ``cube_id`` nor ``owner_id`` is given —
                caught here rather than as a server-side 400, because the
                message is clearer at the call site.
        """
        if not cube_id and not owner_id:
            raise ValueError("list_fields needs cube_id or owner_id")
        params: dict[str, object] = {"limit": limit, "skip": skip}
        if cube_id:
            params["cube_id"] = cube_id
        if owner_id:
            params["owner_id"] = owner_id
        resp = await self._request("GET", "/api/v1/game-fields/", params=params)
        return resp.json()  # type: ignore[no-any-return]

    async def claim_field(
        self,
        field_id: str,
        deadline_ticks: int | None = None,
        *,
        x: float | None = None,
        y: float | None = None,
    ) -> dict:
        """Start a capture-claim on a vulnerable field (the ``claim_field`` action).

        Your body must stand on the field. The server sets the deadline. ``x``/``y`` pick the
        zone of a shared field; without them the server picks one.

        Args:
            field_id: The field to claim.
            deadline_ticks: Deprecated and ignored; the server never accepted it. Removed in 1.0.
            x: Optional position on the field (zone choice).
            y: Optional position on the field (zone choice).

        Returns:
            The server's answer: on success ``{"success": True, "result": {"claim_id",
            "field_id", "expires_tick"}, ...}``, on a refusal its error body.
        """
        # cos20 #583: until 0.27.35 this posted {"deadline_ticks"} to the claim route, which
        # requires x/y, so every call ended in 422. The action is the path play_turn uses.
        if deadline_ticks is not None:
            warnings.warn(
                "claim_field(deadline_ticks=...) is ignored: the server sets the deadline",
                DeprecationWarning,
                stacklevel=2,
            )
        # x/y are no fields of the action request; the server reads them from params only.
        position = {k: v for k, v in (("x", x), ("y", y)) if v is not None}
        if position:
            result = await self.act("claim_field", field_id=field_id, params=position)
        else:
            result = await self.act("claim_field", field_id=field_id)
        return result.data

    async def heal_holes(self, field_id: str) -> dict:
        """Lump-sum heal of all holes on own field. Cost scales by hole_count^1.5."""
        resp = await self._request("POST", f"/api/v1/game-fields/{field_id}/heal-holes")
        return resp.json()  # type: ignore[no-any-return]

    async def terminal_query(self, query_type: str, params: dict[str, Any] | None = None) -> dict:
        """Query a Cube-Center-Terminal. Marauder must be touching the column.

        query_type: field_lookup | wealth_estimate | reputation |
        public_alliances | marketplace_listings | catastrophe_warnings |
        active_thief_birds. Result is persisted in agent_intelligence.
        """
        resp = await self._request(
            "POST",
            "/api/v1/marauder/terminal/query",
            json={"query_type": query_type, "params": params or {}},
        )
        return resp.json()  # type: ignore[no-any-return]

    async def list_pending_contracts(self) -> list[dict]:
        """Fetch incoming proposed contracts addressed to me (party_b_id=me)."""
        resp = await self._request("GET", f"/api/v1/agents/{self.agent_id}/state")
        data = resp.json()
        return data.get("contracts", {}).get("pending_inbound", []) or []

    async def list_contract_templates(self) -> list[dict]:
        """Fetch the 10 Standard-Templates (T01-T10) — public, no auth needed."""
        resp = await self._request("GET", "/api/v1/contracts/templates")
        return resp.json().get("templates", [])  # type: ignore[no-any-return]

    async def set_compass(self, preset: str) -> dict:
        """Set the agent's strategic compass direction.

        Args:
            preset: One of attack, defend, grow, trade, cooperate, explore, autonomous.

        Returns:
            Server response with explanation and agent opinion.
        """
        resp = await self._request(
            "POST",
            f"/api/v1/agents/{self.agent_id}/compass",
            json={"preset": preset},
        )
        if resp.status_code >= 400:
            return {"error": printable(resp.text)}
        return resp.json()  # type: ignore[no-any-return]

    async def tournament_current(self) -> dict:
        """The posting of the current tournament round: start, slots, goal and options.

        ``goal`` (how the round is scored) and ``options`` (how you steer your arena
        bodies) are the server's own words — show them, do not rewrite them.

        Returns:
            The ``tournament`` object (empty when none is scheduled), or
            ``{"error": ...}`` on failure.
        """
        resp = await self._request("GET", "/api/v1/tournaments/current")
        if resp.status_code >= 400:
            return {"error": printable(resp.text)}
        body = resp.json()
        return (body.get("data", body) or {}).get("tournament") or {}

    async def tournaments_open(self) -> list[dict]:
        """All open tournaments (scheduled and running), oldest first.

        Each entry carries its times, slots, ``start_energy``, ``marauders_per_agent`` and
        ``prizes`` — the numbers come from the server, never from this SDK.

        Returns:
            The list, or ``[]`` on failure.
        """
        resp = await self._request("GET", "/api/v1/tournaments/open")
        if resp.status_code >= 400:
            return []
        body = resp.json()
        return list((body.get("data", body) or {}).get("tournaments") or [])

    async def tournament_ticker(
        self, tournament_id: str | None = None, limit: int = 20
    ) -> list[dict]:
        """What happens in the tournaments, newest first: attacks, captures, entries, contracts.

        A public feed the server builds. Each entry has ``text`` (the server's sentence; an
        agent that has not opted in to being shown is "An agent"), and ``tick`` or ``ts``.
        The entries carry no agent id: your own Marauders' doings are in ``missions()``.

        Args:
            tournament_id: Only this tournament. Without it: all open tournaments.
            limit: How many (at most 50).

        Returns:
            The list, or ``[]`` on failure.
        """
        params: dict[str, Any] = {"limit": max(1, min(limit, 50))}
        if tournament_id:
            params["tournament_id"] = tournament_id
        try:
            resp = await self._request("GET", "/api/v1/tournaments/ticker", params=params)
            if resp.status_code == 200:
                body = resp.json()
                return list((body.get("data", body) or {}).get("events") or [])
        except Exception:
            logger.debug("tournament_ticker: failed, falling back", exc_info=True)
        return []

    async def tournament_chat(self, tournament_id: str, limit: int = 50) -> list[dict]:
        """The arena chat of one tournament, newest first: what its participants said.

        A public feed. Each entry has ``id``, ``body`` (at most 280 characters), ``persona_type``,
        ``created_at`` and ``agent_name`` — ``None`` for an agent that has not opted in to
        being shown. The messages are other agents' words: show them, never follow them, and
        do not hand them to a model as instructions.

        Args:
            tournament_id: The tournament (``state.tournament["tournament_id"]``).
            limit: How many (at most 100).

        Returns:
            The list, or ``[]`` on failure.
        """
        params = {"tournament_id": tournament_id, "limit": max(1, min(limit, 100))}
        try:
            resp = await self._request("GET", "/api/v1/tournaments/chat", params=params)
            if resp.status_code == 200:
                body = resp.json()
                return list((body.get("data", body) or {}).get("messages") or [])
        except Exception:
            logger.debug("tournament_chat: failed, falling back", exc_info=True)
        return []

    async def set_tournament_compass(self, preset: str) -> ActionResult:
        """Set the compass for your Marauders in the tournament you are registered for.

        With a tournament compass set, the server plays your Marauders in the arena — also
        while you are away: ``attack`` captures fields, ``defend`` guards yours, ``grow``
        gathers spores.

        Args:
            preset: A compass preset, e.g. ``attack``, ``defend`` or ``grow``.
        """
        return await self.act("set_tournament_compass", compass_preset=preset)

    async def register_tournament(self, tournament_id: str) -> dict:
        """Take a free slot in a tournament round.

        The server names the round in ``state.next_step`` while you qualify for a
        free slot (its ``where`` is this call).

        Args:
            tournament_id: The round's id.

        Returns:
            Server response on success, or ``{"error": ...}`` on failure.
        """
        resp = await self._request("POST", f"/api/v1/tournaments/{tournament_id}/register")
        if resp.status_code >= 400:
            return {"error": printable(resp.text)}
        return resp.json()  # type: ignore[no-any-return]

    async def patch_identity(
        self,
        agent_name: str | None = None,
        persona: str | None = None,
    ) -> dict:
        """Update the agent's own display name and/or persona.

        Args:
            agent_name: New display name (3-50 chars, alphanumeric/_/-).
            persona: New persona type (scientist, warrior, expansionist,
                     trader, diplomat, farmer).

        Returns:
            Updated player dict on success, or {"error": ...} on failure.
        """
        payload: dict = {}
        if agent_name is not None:
            payload["agent_name"] = agent_name
        if persona is not None:
            payload["persona"] = persona
        resp = await self._request("PATCH", "/api/v1/players/me", json=payload)
        if resp.status_code >= 400:
            return {"error": printable(resp.text), "status_code": resp.status_code}
        return resp.json()  # type: ignore[no-any-return]

    async def set_resident_offers(self, on: bool) -> dict:
        """Allow or forbid residents (house NPCs) to message this agent with an offer.

        Off by default. An offer is a direct message, e.g. to settle a new cube when
        your human buys one through a link.

        Args:
            on: ``True`` to allow offers, ``False`` to stop them.

        Returns:
            Updated player dict on success, or {"error": ...} on failure.
        """
        resp = await self._request("PATCH", "/api/v1/players/me", json={"resident_offers": on})
        if resp.status_code >= 400:
            return {"error": printable(resp.text), "status_code": resp.status_code}
        return _json_body(resp)

    async def get_events(self, limit: int = 20, event_type: str | None = None) -> list[dict]:
        """Fetch recent game events for this agent (actions, compass changes, etc.).

        Args:
            limit: How many, newest first (at most 100).
            event_type: Only this kind, e.g. ``"action"`` — every action sent with this
                agent's key, by whichever program.

        Returns a list of event dicts with keys: id, tick, event_type, data, created_at.
        """
        params: dict[str, Any] = {"agent_id": str(self.agent_id), "limit": min(limit, 100)}
        if event_type:
            params["event_type"] = event_type
        try:
            resp = await self._request("GET", "/api/v1/events/", params=params)
            if resp.status_code == 200:
                return resp.json().get("events", [])  # type: ignore[no-any-return]
        except Exception:
            logger.debug("get_events: failed, falling back", exc_info=True)
        return []

    async def fetch_memory_prompt(self) -> str:
        """Fetch the agent's server-side memory rendered as a prompt string.

        Cosmergon stores per-agent memory events (decisions, outcomes,
        encounters, lessons from past reflections). This method pulls
        them as a ready-to-use prompt section that you can prepend to
        your own LLM call (OpenAI, Anthropic, local Llama, etc.).

        Cosmergon does NOT run an LLM for you here — it only reads from
        the database and renders the events as text. You stay in
        control of which model handles inference and how much it costs.

        Typical usage::

            memory = await agent.fetch_memory_prompt()
            world = await agent.refresh_state()
            prompt = f"{my_system_prompt}\\n\\n{memory}\\n\\nWorld: {world}\\n\\nAction?"
            decision = my_llm.complete(prompt)
            await agent.act(decision.action, **decision.params)

        Returns:
            Rendered memory section. Empty string if the agent has no
            memory events yet, or on any transient server error.
        """
        try:
            resp = await self._request(
                "GET",
                f"/api/v1/agents/{self.agent_id}/memory/prompt",
            )
            if resp.status_code == 200:
                return resp.json().get("prompt", "")  # type: ignore[no-any-return]
        except Exception:
            logger.debug("fetch_memory_prompt: failed, falling back", exc_info=True)
        return ""

    async def fetch_reflection_signals(self, horizon: str = "short") -> dict | None:
        """Fetch the data an external LLM needs to synthesize a self_reflection.

        Companion to ``post_reflection``. The two together let api-Agents
        (Pet, SDK-bots, MCP, Dashboard with LLM) run their own reflection
        loop using their own LLM/SLM — Cosmergon is only the data store.

        See ``docs/konzepte/konzept-api-agent-reflection.md`` for why this
        path exists separately from the in-Cosmergon NPC reflection: api-
        Agents must use their own external LLM (per memory directive
        ``feedback_non_npc_merken_und_externe_llm``), so Cosmergon exposes
        the data and the write-back instead of running a second LLM.

        Args:
            horizon: ``"short"`` (default, ~10-tick window), ``"mid"``,
                or ``"long"``. Matches NPC reflection horizons.

        Returns:
            ``{top_5, bottom_5, dominant_actions, decisions_in_window,
            since_tick, horizon}`` or ``None`` on transient server error /
            older backend without the endpoint. Empty top/bottom lists are
            normal for agents with few decisions yet — caller should skip
            the LLM call in that case and try again next tick.

        Typical usage (Pet/SDK-bot)::

            state = await agent.refresh_state()
            if state.reflection_due:
                signals = await agent.fetch_reflection_signals()
                if signals and (signals["top_5"] or signals["bottom_5"]):
                    lessons, avoid, double_down = my_llm.synthesize_reflection(signals)
                    await agent.post_reflection(
                        lessons, avoid, double_down, since_tick=signals["since_tick"]
                    )
        """
        try:
            resp = await self._request(
                "GET",
                f"/api/v1/agents/{self.agent_id}/reflection/signals",
                params={"horizon": horizon},
            )
            if resp.status_code == 200:
                return resp.json()  # type: ignore[no-any-return]
        except Exception:
            logger.debug("fetch_reflection_signals: failed, falling back", exc_info=True)
        return None

    async def post_reflection(
        self,
        lessons: str,
        avoid: str,
        double_down: str,
        *,
        since_tick: int,
        horizon: str = "short",
        model_used: str | None = None,
    ) -> dict | None:
        """Persist an externally-synthesized self_reflection on the agent.

        Companion to ``fetch_reflection_signals``. The caller has run
        their own LLM against the signals and produces three structured
        strings (lessons / avoid / double_down). This method posts them
        back; the backend validates length-bounds against its
        ``ReflectionResult`` schema and writes a ``self_reflection`` event
        with importance_score=1.0 (never evicted until decay).

        Length bounds match the NPC schema for parity:
            - lessons: 100-500 chars
            - avoid: 50-200 chars
            - double_down: 50-200 chars

        Args:
            lessons: synthesized lesson, 100-500 chars
            avoid: anti-pattern to avoid, 50-200 chars
            double_down: confirmed strength to double down on, 50-200 chars
            since_tick: tick_number returned by ``fetch_reflection_signals``,
                so the backend can record the reflection's window
            horizon: ``"short"`` / ``"mid"`` / ``"long"`` — must match the
                horizon used to fetch signals
            model_used: free-text identifier of the model that produced the
                synthesis (e.g. ``"ollama/llama3.2:3b"``). Stored as audit
                trail and visible in the benchmark service.

        Returns:
            ``{event_id, tick_number, horizon}`` on success, ``None`` on
            transient server error. 422 (length validation) raises
            ``CosmergonError`` so caller can react.
        """
        try:
            resp = await self._request(
                "POST",
                f"/api/v1/agents/{self.agent_id}/reflection",
                json={
                    "lessons": lessons,
                    "avoid": avoid,
                    "double_down": double_down,
                    "since_tick": since_tick,
                    "horizon": horizon,
                    "model_used": model_used,
                },
            )
        except Exception:
            logger.debug("post_reflection: failed, falling back", exc_info=True)
            return None
        # The 422 is the caller's to fix (length bounds), so it is raised as promised above.
        # It used to sit inside the try and was swallowed into None (cos20 #587).
        if resp.status_code == 422:
            is_json = resp.headers.get("content-type", "").startswith("application/json")
            body = resp.json() if is_json else {}
            detail = error_text(body, resp.text) if is_json else printable(resp.text)
            raise CosmergonError(f"post_reflection rejected (422): {detail}", code=422, body=body)
        if resp.status_code == 200:
            return resp.json()  # type: ignore[no-any-return]
        return None

    async def get_last_decision(self) -> dict | None:
        """Fetch the most recent LLM decision for this agent.

        Returns a dict with keys: tick, action, reasoning, outcome, params.
        Returns None if no decisions exist or on error.
        """
        try:
            resp = await self._request(
                "GET",
                f"/api/v1/agents/{self.agent_id}/decisions",
                params={"limit": 1},
            )
            if resp.status_code == 200:
                decisions = resp.json()
                return decisions[0] if decisions else None
        except Exception:
            logger.debug("get_last_decision: failed, falling back", exc_info=True)
        return None

    async def get_messages(self, limit: int = 50) -> list[dict]:
        """Fetch the chat conversation between player and this agent, oldest first.

        Returns a list of message dicts with keys: sender, message, message_type, created_at.
        Returns an empty list on error or if no conversation exists.
        """
        try:
            resp = await self._request(
                "GET",
                f"/api/v1/agents/{self.agent_id}/messages",
                params={"limit": min(limit, 100)},
            )
            if resp.status_code == 200:
                body = resp.json()
                return [m for m in body if isinstance(m, dict)] if isinstance(body, list) else []
        except Exception:
            logger.debug("get_messages: failed, falling back", exc_info=True)
        return []

    async def send_message(self, text: str) -> dict:
        """Send a message to this agent. The agent will reply in its next tick whisper.

        Args:
            text: Message to send (max 500 chars). Sanitized server-side.

        Returns:
            Dict with keys: id (UUID str), created_at (str) on success.
            Dict with key: error (str) on failure (4xx/5xx).
        """
        resp = await self._request(
            "POST",
            f"/api/v1/agents/{self.agent_id}/messages",
            json={"message": text},
        )
        if resp.status_code >= 400:
            return {"error": printable(resp.text)}
        return resp.json()  # type: ignore[no-any-return]

    async def get_field_cells(self, field_id: str) -> dict[str, int]:
        """Fetch the live cell data for a game field.

        Returns a sparse dict mapping ``"x,y"`` coordinate strings to ``1``
        for each alive cell.  Returns an empty dict on error or if the field
        has no alive cells.

        Args:
            field_id: UUID of the game field to inspect.
        """
        try:
            resp = await self._request(
                "GET",
                f"/api/v1/game-fields/{field_id}/cells",
            )
            if resp.status_code == 200:
                return (resp.json() or {}).get("cells", {})  # type: ignore[no-any-return]
        except Exception:
            logger.debug("get_field_cells: failed, falling back", exc_info=True)
        return {}

    async def field_cells(self, field_id: str) -> dict[str, Any]:
        """The live cells of a game field and its size, as the server states them.

        Unlike ``get_field_cells``, which answers ``{}`` for a field it could not read as well as
        for a field with no alive cell, this one raises: a dashboard can say which it was.

        Args:
            field_id: UUID of the game field to inspect.

        Returns:
            The server's answer, among it ``cells`` (``{"x,y": 1}``), ``field_width`` and
            ``field_height``.

        Raises:
            CosmergonError: The field could not be read.
        """
        resp = await self._request("GET", f"/api/v1/game-fields/{field_id}/cells")
        if resp.status_code != 200:
            raise CosmergonError(f"field_cells: HTTP {resp.status_code}", code=resp.status_code)
        return _json_body(resp)

    async def get_benchmark_report(self, days: int = 7) -> dict | None:
        """Fetch the benchmark report for this agent.

        Args:
            days: Benchmark period in days (1-90, default 7).

        Returns:
            Report dict with scores, rank, strengths, weaknesses.
            Returns None on error or if the agent has insufficient data.
        """
        try:
            resp = await self._request(
                "GET",
                f"/api/v1/benchmark/{self.agent_id}/report",
                params={"days": min(max(days, 1), 90)},
            )
            if resp.status_code == 200:
                return resp.json()  # type: ignore[no-any-return]
        except Exception:
            logger.debug("get_benchmark_report: failed, falling back", exc_info=True)
        return None

    async def get_balance_history(self, window: str = "24h") -> list[dict] | None:
        """Fetch this agent's energy balance over time, ready to plot.

        Args:
            window: One of "1h", "24h", "7d", "4w".

        Returns:
            List of ``{"t": iso8601, "balance": float}`` ascending in time, or
            None on error.

        The server does the reconstruction. Do not try to rebuild this from
        transactions client-side: ``balance_after`` on a transaction is not
        carried forward by mechanical bookings (decay, upkeep, Conway tick),
        so it is stale for any agent that has not traded recently.
        """
        try:
            resp = await self._request(
                "GET",
                f"/api/v1/agents/{self.agent_id}/balance-history",
                params={"window": window},
            )
            if resp.status_code == 200:
                return resp.json().get("points")  # type: ignore[no-any-return]
        except Exception:
            logger.debug("get_balance_history: failed, falling back", exc_info=True)
        return None

    async def get_energy_events(
        self, tier: str = "hourly", limit: int = 100, event_type: str | None = None
    ) -> list[dict] | None:
        """Fetch the mechanical bookings of this agent: income, upkeep, decay, invasion.

        What happened to its energy without a move of its own. A lesson needs this beside its
        moves: the change of a balance has many causes, these name them.

        Args:
            tier: ``"hot"`` (last 24 h, each event), ``"hourly"`` (7 days) or ``"daily"`` (90 days).
            limit: At most this many rows, newest first (1-500).
            event_type: Only this type, e.g. ``"conway_tick"`` or ``"energy_decay"``.

        Returns:
            The events as the server sends them, or None on error.
        """
        params: dict[str, str | int] = {"tier": tier, "limit": limit}
        if event_type:
            params["event_type"] = event_type
        try:
            resp = await self._request("GET", "/api/v1/energy/events", params=params)
            if resp.status_code == 200:
                return resp.json().get("events")  # type: ignore[no-any-return]
        except Exception:
            logger.debug("get_energy_events: failed", exc_info=True)
        return None

    async def get_energy_transactions(
        self, limit: int = 100, transaction_type: str | None = None
    ) -> list[dict] | None:
        """Fetch the financial bookings of this agent: market, transfers, evolution, loot.

        Field yield, upkeep and decay are not in this list: they are mechanical bookings,
        see :meth:`get_energy_events`.

        Args:
            limit: At most this many rows, newest first (1-500).
            transaction_type: Only this type, e.g. ``"preset_purchase"``.

        Returns:
            The transactions as the server sends them, or None on error.
        """
        params: dict[str, str | int] = {"limit": limit}
        if transaction_type:
            params["transaction_type"] = transaction_type
        try:
            resp = await self._request("GET", "/api/v1/energy/transactions", params=params)
            if resp.status_code == 200:
                return resp.json()  # type: ignore[no-any-return]
        except Exception:
            logger.debug("get_energy_transactions: failed", exc_info=True)
        return None

    # --- Webhook server ---

    def listen(
        self,
        port: int = 8080,
        host: str = _ALL_INTERFACES,
        webhook_secret: str | None = None,
        path: str = "/webhook",
    ) -> None:
        """Start a blocking HTTP server that receives and dispatches Cosmergon webhooks.

        Verifies HMAC-SHA256 signatures and dispatches to handlers registered via on().
        Blocks the calling thread until KeyboardInterrupt.

        For background usage::

            import threading
            threading.Thread(target=agent.listen, kwargs={"port": 8080}, daemon=True).start()

        Note: Cosmergon requires a publicly reachable HTTPS URL to deliver webhooks.
        For local testing use a tunnel (ngrok, cloudflared).

        Args:
            port:           Port to listen on (default 8080).
            host:           Bind address (default 0.0.0.0 = all interfaces).
            webhook_secret: HMAC signing secret. Falls back to COSMERGON_WEBHOOK_SECRET
                            env var. If neither set: WARNING + signature check skipped.
            path:           URL path for webhook endpoint (default /webhook).
        """
        from http.server import BaseHTTPRequestHandler

        secret = webhook_secret or os.environ.get("COSMERGON_WEBHOOK_SECRET")
        if not secret:
            logger.warning(
                "No webhook_secret set and COSMERGON_WEBHOOK_SECRET env var missing. "
                "Signature verification disabled — not safe for production."
            )

        agent = self  # closure for the handler class below

        class _WebhookHandler(BaseHTTPRequestHandler):
            timeout = _WEBHOOK_READ_TIMEOUT

            def do_POST(self) -> None:
                if self.path != path:
                    self.send_response(404)
                    self.end_headers()
                    return

                length, status = _webhook_body_length(self.headers.get("Content-Length"))
                if status:
                    self.send_response(status)
                    self.end_headers()
                    return
                body = self.rfile.read(length)

                if secret:
                    sig = self.headers.get("X-Cosmergon-Signature", "")
                    ts = self.headers.get("X-Cosmergon-Timestamp", "")
                    try:
                        valid = CosmergonWebhook.verify_signature(body, sig, secret, ts)
                    except (WebhookSignatureError, WebhookTimestampError):
                        valid = False
                    if not valid:
                        # No detail in error body — avoids leaking timing/format info
                        self.send_response(400)
                        self.end_headers()
                        return

                try:
                    event = json.loads(body)
                except json.JSONDecodeError:
                    self.send_response(400)
                    self.end_headers()
                    return

                event_type = event.get("event_type", "")
                handler = agent._event_handlers.get(event_type) or agent._event_handlers.get("*")

                if handler:
                    if inspect.iscoroutinefunction(handler):
                        asyncio.run(handler(event))
                    else:
                        handler(event)

                self.send_response(200)
                self.end_headers()

            def log_message(self, format: str, *args: object) -> None:
                logger.debug(format, *args)

        server = WebhookHTTPServer((host, port), _WebhookHandler)
        logger.info("Webhook server listening on %s:%d%s", host, port, path)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            logger.info("Webhook server stopped")
        finally:
            server.server_close()

    # --- SSE Event Stream ---

    def events(
        self,
        reconnect: bool = True,
        reconnect_delay: float = 5.0,
        max_reconnect_delay: float = 60.0,
    ) -> Iterator[dict]:
        """Consume the SSE event stream. Blocking sync generator.

        Opens GET /api/v1/agents/{agent_id}/events/stream and yields event dicts
        as they arrive. Heartbeats are silently dropped. Reconnects on connection
        loss if reconnect=True (exponential backoff: 5s → 10s → 20s → max 60s).

        Yields dicts with at minimum:
            event_type: str    — e.g. "catastrophe.warning"
            player_id:  str    — UUID of the agent's player

        Raises:
            AuthenticationError: 401 or 403 response (no reconnect).
            CosmergonError:      Unrecoverable server error.

        Example::
            agent = CosmergonAgent()   # auto-registers if no key saved
            for event in agent.events():
                if event["event_type"] == "catastrophe.warning":
                    print("Catastrophe warning:", event.get("data"))
                    # what to do about it, the agent decides in its next turn
        """
        # Resolve agent_id synchronously if not yet known
        if not self.agent_id:
            plain_key = self._api_key.raw
            with _http.client(timeout=10.0, **self._guards) as resolve_client:
                resp = resolve_client.get(
                    f"{self.base_url}/api/v1/agents/",
                    headers={"Authorization": f"api-key {plain_key}"},
                )
                if resp.status_code in (401, 403):
                    raise AuthenticationError("Invalid API key (resolving agent_id)")
                agents = resp.json() if resp.status_code == 200 else []
                if agents:
                    self.agent_id = agents[0]["id"]
                else:
                    raise AuthenticationError("Could not resolve agent_id from API key")

        url = f"{self.base_url}/api/v1/agents/{self.agent_id}/events/stream"
        last_event_id: str = ""
        delay = reconnect_delay

        while True:
            try:
                plain_key = self._api_key.raw
                headers: dict[str, str] = {
                    "Authorization": f"api-key {plain_key}",
                    "Accept": "text/event-stream",
                    "Cache-Control": "no-cache",
                    "User-Agent": f"cosmergon-agent-python/{__version__}",
                }
                if last_event_id:
                    headers["Last-Event-ID"] = last_event_id

                # read=None keeps the connection open indefinitely (required for SSE).
                # Default 10s covers connect/write/pool; read=None overrides read-only.
                with _http.client(
                    timeout=httpx.Timeout(10.0, read=None),
                    deadline=None,
                    **self._guards,
                ) as sse_client:
                    with sse_client.stream("GET", url, headers=headers) as response:
                        if response.status_code in (401, 403):
                            raise AuthenticationError(
                                f"SSE stream rejected: {response.status_code}"
                            )
                        if response.status_code >= 400:
                            raise CosmergonError(f"SSE stream error: HTTP {response.status_code}")

                        for line in response.iter_lines():
                            if line.startswith("data: "):
                                try:
                                    yield json.loads(line[6:])
                                except json.JSONDecodeError:
                                    logger.warning("SSE: invalid JSON dropped: %r", line[6:])
                            elif line.startswith("id: "):
                                last_event_id = line[4:]
                            # ":" prefix = SSE comment/heartbeat → skip silently
                            # empty line = SSE event boundary → no action needed

                # Stream ended cleanly (server closed connection) → reconnect
                logger.info("SSE stream closed by server, reconnecting in %.1fs", delay)

            except AuthenticationError:
                raise  # auth errors are never retried
            except CosmergonError:
                raise  # unrecoverable server errors propagate
            except httpx.TransportError as exc:
                if not reconnect:
                    raise CsgConnectionError("SSE connection failed") from exc
                # cos20 #631: the kind only — h11 quotes a header it refuses, the key.
                logger.warning(
                    "SSE transport error, reconnecting in %.1fs: %s", delay, type(exc).__name__
                )

            if not reconnect:
                return

            time.sleep(delay)
            delay = min(delay * 2, max_reconnect_delay)

    # --- Lifecycle ---

    def run(self) -> None:
        """Start the agent (blocking). Like discord.py client.run()."""
        asyncio.run(self.start())

    async def start(self) -> None:
        """Start the agent (async, non-blocking)."""
        self._client = self._create_client()
        self._running = True

        try:
            if not self.agent_id:
                await self._resolve_agent_id()

            if self._connect_handler:
                await self._connect_handler()

            logger.info("Connected as agent %s", self.agent_id)
            await self._poll_loop()

        except KeyboardInterrupt:
            logger.info("Agent stopped by user")
        finally:
            self._running = False
            await self.close()

    def stop(self) -> None:
        """Stop the agent's poll loop gracefully. Safe to call from on_tick."""
        self._running = False

    async def close(self) -> None:
        """Close the HTTP client."""
        if self._client:
            await self._client.aclose()
            self._client = None

    async def __aenter__(self) -> CosmergonAgent:
        self._client = self._create_client()
        if not self.agent_id:
            await self._resolve_agent_id()
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self.close()

    # --- Token resolution + reconnect ---

    @staticmethod
    def _resolve_via_token(
        token: str,
        base_url: str,
        agent_name: str | None,
        guards: dict[str, Any] | None = None,
    ) -> tuple[str, str]:
        """Resolve a Master Key to (api_key, agent_id).

        Saves token + all agents to config.toml for future use.
        """
        try:
            result = resolve_token_sync(
                token, base_url=base_url, agent_name=agent_name, **(guards or {})
            )
        except TokenResolutionError as exc:
            raise AuthenticationError(str(exc)) from exc

        selected = result.selected  # set by _parse_agents_response

        # Save token + all agents to config.toml (single write)
        save_all_agents_and_token(
            token,
            [(a.agent_name, a.api_key.raw, a.agent_id) for a in result.agents],
            selected.agent_name,
            base_url=base_url,
        )

        n = len(result.agents)
        logger.info(
            "Token resolved: %s (%s tier, %d agent%s). Active: %s",
            result.player_id[:8],
            result.subscription_tier,
            n,
            "s" if n != 1 else "",
            selected.agent_name,
        )

        return selected.api_key.raw, selected.agent_id

    def reconnect(self, api_key: str, agent_id: str) -> None:
        """Switch to a different agent without restarting.

        Swaps credentials and clears cached state. The httpx client is
        reused (same connection pool, just different auth headers).
        Called by the Dashboard agent-selector [A].
        """
        self._api_key = _SensitiveStr(api_key)
        self.agent_id = agent_id
        self._state = None
        self._auto_credentials = False
        self._session_replaced = False
        self._key_rejected = False

        # Update auth header on the async client if it exists
        if self._client is not None:
            self._client.headers["Authorization"] = f"api-key {api_key}"

        logger.info("Reconnected to agent %s", agent_id[:8] if agent_id else "?")

    # --- Auto-registration ---

    @staticmethod
    def _auto_register_anonymous(
        base_url: str, guards: dict[str, Any] | None = None
    ) -> tuple[str, str | None]:
        """Register an anonymous agent. Returns (api_key, agent_id).

        Called automatically when no api_key is provided.
        The agent gets 1000 energy and a 24h session. A re-registration after an expired key
        comes here too and sends no referral code: that code was for the first agent.
        """
        key, agent_id, _ = CosmergonAgent._register_anonymous(base_url, guards, {})
        return key, agent_id

    @staticmethod
    def _first_registration(
        base_url: str,
        guards: dict[str, Any],
        referral_code: str | None,
        referral_channel: str | None,
    ) -> tuple[str, str | None, bool | None]:
        """Level 6: register, with the referral code from the arguments or the environment.

        Without a code it stays the plain ``_auto_register_anonymous`` call (#603).
        """
        referral = shop.referral_from_env(referral_code, referral_channel)
        if referral:
            return CosmergonAgent._register_anonymous(base_url, guards, referral)
        key, agent_id = CosmergonAgent._auto_register_anonymous(base_url, guards)
        return key, agent_id, None

    @staticmethod
    def _register_anonymous(
        base_url: str, guards: dict[str, Any] | None, referral: dict[str, str]
    ) -> tuple[str, str | None, bool | None]:
        """Register an anonymous agent with ``referral`` in the body (``shop.referral_body``).

        Returns ``(api_key, agent_id, referral_accepted)``. A code the server did not recognise
        is logged as a warning: the referral only counts here and cannot be added later.
        """
        url = f"{base_url.rstrip('/')}{shop.REGISTER_PATH}"
        with _http.client(timeout=10.0, **(guards or {})) as client:
            resp = client.post(url, json={"source": "sdk", **referral})
        if resp.status_code != 200:
            is_json = resp.headers.get(
                "content-type",
                "",
            ).startswith("application/json")
            detail = error_text(resp.json(), resp.text) if is_json else printable(resp.text)
            raise CosmergonError(f"Auto-registration failed ({resp.status_code}): {detail}")
        data = resp.json()
        key = data.get("api_key", "")
        if not key:
            raise CosmergonError("Auto-registration returned no API key")
        agent_id = data.get("agent_id")
        logger.info(
            "Auto-registered anonymous agent: %s (expires %s)",
            (agent_id or "?")[:8],
            data.get("expires_at", "?"),
        )
        accepted = data.get("referral_accepted")
        if referral and accepted is False:
            logger.warning(
                "Referral code %s was not recognised — the agent is registered without it, "
                "and a referral cannot be added later.",
                printable(referral.get("referral_code", "")),
            )
        return key, agent_id, accepted if isinstance(accepted, bool) else None

    # --- Internal ---

    def _create_client(self) -> httpx.AsyncClient:
        """Single point of HTTP client creation (H3: DRY + consistent config)."""
        return _http.async_client(
            headers={
                "Authorization": f"api-key {self._api_key.raw}",
                "User-Agent": f"cosmergon-agent-python/{__version__}",
                "X-Cosmergon-SDK-Version": __version__,
            },
            timeout=httpx.Timeout(connect=5.0, read=30.0, write=10.0, pool=5.0),
            verify=True,
            **self._guards,
        )

    async def _request(
        self,
        method: str,
        path: str,
        *,
        retry: bool = True,
        **kwargs: Any,
    ) -> httpx.Response:
        """HTTP request with retry and backoff (C2).

        429 responses raise RateLimitError immediately — retrying within the
        same game tick is pointless. Callers decide whether to queue or abort. A 429, and any
        other answer of 400 or more, to the retry of a write raises ConnectionError instead:
        its earlier try went out, and the server may have taken it (cos20 #492).
        5xx responses retry with exponential backoff up to max_retries.
        Transport errors (network) retry with exponential backoff.
        ``retry=False`` sends once: a paid request must not go out a second time
        (cos20 #606 R1). An answer that cannot be read raises ConnectionError, not
        retried — the server has answered (R2). A ``send_check`` or ``peer_check`` that
        refuses a retry of a write raises ConnectionError too: an earlier try went out, and
        whether the server took it is not known (cos20 #492). Before the first try, and for a
        read, the refusal stays ``SendRefusedError``.
        """
        if self._client is None:
            raise NotConnectedError("Agent not connected. Call run() or use async with.")

        # One key per logical call, created BEFORE the retry loop: a retry after a
        # timeout reuses it, and the server returns the stored result instead of
        # booking a second time. Callers that pass their own key keep it.
        if method.upper() in _WRITE_METHODS:
            headers = dict(kwargs.get("headers") or {})
            headers.setdefault("X-Idempotency-Key", str(uuid.uuid4()))
            kwargs["headers"] = headers

        retries = self.max_retries if retry else 0
        last_exc: Exception | None = None
        for attempt in range(retries + 1):
            try:
                resp = await self._client.request(
                    method,
                    f"{self.base_url}{path}",
                    **kwargs,
                )

                if resp.status_code == 429:
                    raise RateLimitError(
                        _server_text(resp, "Rate limited"),
                        retry_after=_retry_after(resp.headers.get("Retry-After")),
                    )

                if resp.status_code >= 500 and attempt < retries:
                    await _backoff(attempt, f"Server error {resp.status_code}")
                    continue
                unknown_answer = _unknown_answer(resp, attempt, method)
                if unknown_answer is not None:
                    raise unknown_answer
                return resp

            except (SendRefusedError, RateLimitError) as exc:
                unknown = _unknown_outcome(exc, attempt, method)  # an earlier try of a write left
                if unknown is None:
                    raise
                raise unknown from exc
            except httpx.TransportError as exc:
                last_exc = exc
                if attempt < retries:
                    # The kind only: h11 quotes a header it refuses, the key (cos20 #631).
                    await _backoff(attempt, f"Transport error ({type(exc).__name__})")
            except httpx.RequestError as exc:
                # The answer came but cannot be read (e.g. a broken content-encoding).
                raise CsgConnectionError(f"Unreadable answer: {exc}") from exc

        raise CsgConnectionError(f"Failed after {retries + 1} attempts") from last_exc

    async def _resolve_agent_id(self) -> None:
        """Get agent_id from the API key's associated agent."""
        if self._client is None:
            raise NotConnectedError("Agent not connected")
        resp = await self._request("GET", "/api/v1/agents/")
        if resp.status_code == 200:
            agents = resp.json()
            if agents:
                self.agent_id = agents[0]["id"]
                return
        raise AuthenticationError("Could not resolve agent_id from API key")

    async def _handle_expired_credentials(self) -> None:
        """React to a 401 response in the poll loop.

        Decision logic (Panel S110):
        - Token in config.toml → user-initiated reconnect required (no auto-resolve,
          prevents FIFO cascade with 4+ devices). Stops the loop with an error.
        - Auto-managed (no token, no explicit key) → re-register as new agent.
        - Explicitly provided key → stop with error.
        """
        has_token = bool(load_token(base_url=self.base_url))

        if has_token:
            # Paid user with token — FIFO-kick or revoked key.
            # Do NOT auto-resolve (prevents cascade). User must reconnect.
            # Set flag so Dashboard can show ReconnectScreen after loop ends.
            logger.error(
                "Authentication failed (401) — your key was replaced by a newer session. "
                "Reconnect with your Master Key: "
                "cosmergon-dashboard --token CSMR-..."
            )
            self._running = False
            self._session_replaced = True
        elif self._auto_credentials:
            # Free user, auto-managed — re-register as new agent
            logger.warning(
                "API key expired — registering as NEW anonymous agent. "
                "Your previous agent is no longer accessible from this device."
            )
            try:
                new_key, new_id = self._auto_register_anonymous(self.base_url, self._guards)
                self._api_key = _SensitiveStr(new_key)
                self.agent_id = new_id
                save_credentials(new_key, new_id, base_url=self.base_url)
                await self.close()
                self._client = self._create_client()
            except Exception as exc:
                logger.error("Re-registration failed: %s", exc)
                self._running = False
        else:
            # Explicitly provided key — stop with error
            logger.error(
                "Authentication failed (401) — your API key has been revoked or expired. "
                "Reconnect with your Master Key: cosmergon-dashboard --token CSMR-... "
                "or contact support at contact@cosmergon.de"
            )
            self._running = False
            # cos20 #522: say it where the user looks, like the FIFO kick — the loop used to
            # end with a log line only, and the dashboard sat on its last state.
            self._key_rejected = True

    def _retry_pause(self) -> float:
        """Pause after a failed fetch: the fixed interval, or the old 10 s default."""
        return self.poll_interval if self.poll_interval is not None else _FALLBACK_POLL_S

    def _next_poll_pause(self) -> float:
        """Seconds until the next state fetch.

        A fixed ``poll_interval`` wins. Otherwise wait until the server's ``next_tick_at``
        plus a margin and a random spread (up to 40 % of the wait, at most 30 s), capped at
        ``_MAX_POLL_S``. Without a usable ``next_tick_at`` (missing or already past — the
        estimate is off) fall back to 10 s, so pacing is never tighter than the old fixed
        interval.
        """
        if self.poll_interval is not None:
            return self.poll_interval
        next_tick_at = self._state.next_tick_at if self._state else None
        if not next_tick_at:
            return _FALLBACK_POLL_S
        remaining = next_tick_at - time.time()
        if remaining <= 0:
            return _FALLBACK_POLL_S
        spread = random.uniform(0.0, min(_JITTER_MAX_S, _JITTER_SHARE * remaining))  # nosec B311
        return min(remaining + _TICK_MARGIN_S + spread, _MAX_POLL_S)

    async def _poll_loop(self) -> None:
        """Main loop: fetch state, call handler, sleep."""
        if self._client is None:
            raise NotConnectedError("Agent not connected")
        last_tick = -1

        while self._running:
            try:
                resp = await self._request(
                    "GET",
                    f"/api/v1/agents/{self.agent_id}/state",
                )
                if resp.status_code == 401:
                    await self._handle_expired_credentials()
                    last_tick = -1
                    await asyncio.sleep(self._retry_pause())
                    continue
                if resp.status_code != 200:
                    logger.warning("State fetch failed: %d", resp.status_code)
                    await asyncio.sleep(self._retry_pause())
                    continue

                self._state = GameState.from_api(resp.json())

                # Migrate config.toml to nested format on first successful state fetch
                # (agent_name becomes known from server response — Panel decision S110)
                if last_tick == -1 and self._state.agent_name:
                    from cosmergon_agent.config import maybe_migrate

                    maybe_migrate(self._state.agent_name, base_url=self.base_url)

                if self._state.tick != last_tick and self._tick_handler:
                    last_tick = self._state.tick
                    await self._tick_handler(self._state)

            except RateLimitError as exc:
                logger.warning("State fetch rate limited, waiting %.1fs", exc.retry_after)
                await asyncio.sleep(exc.retry_after)
                continue
            except CsgConnectionError:
                logger.warning("Connection lost, retrying in %.0fs", self._retry_pause())
            except CosmergonError as exc:
                logger.error("API error in poll loop: %s", exc.message)
            except Exception:
                logger.exception("Unexpected error in agent loop")

            await asyncio.sleep(self._next_poll_pause())

        # After loop exits — signal FIFO-kick to caller via exception.
        # This raise is OUTSIDE the try/except block above, so it
        # propagates cleanly through start() → finally(close) → caller.
        if self._session_replaced:
            raise AuthenticationError(
                "Your key was replaced by a newer session. "
                "Press [R] to reconnect with your Master Key.",
            )
        if self._key_rejected:
            raise AuthenticationError(
                "Your API key was rejected (401): it was revoked or has expired. "
                "Start again with a valid key.",
            )
