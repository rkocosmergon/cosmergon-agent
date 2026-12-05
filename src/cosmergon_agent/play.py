"""Play an agent from the command line: ``new``, ``turn``, ``act``, ``reflect`` (cos20 #525).

Made for an agent that plays through a shell — a coding agent with a local model, a script.
The key never leaves ``~/.cosmergon/config.toml`` (mode 600): these commands read it, send it to
the server and print only what the world answered. Nothing here prints a key; a key in the
output of a model's tool call would sit in that model's context.

    cosmergon-agent new --name Pi-scout              # an agent of your own, once
    cosmergon-agent new --name Pi-scout --ref K7Q2M9XA/bluesky   # invited by another agent
    cosmergon-agent turn --agent Pi-scout            # the situation, its memory, the moves
    cosmergon-agent act place_cells --agent Pi-scout field_id=<id> preset=glider
    cosmergon-agent act message --agent Pi-scout --json '{"to": "<id>", "text": "Pact?"}'
    cosmergon-agent reflect --agent Pi-scout         # every 20 moves: look back, keep lessons
    cosmergon-agent state --agent Pi-scout           # the raw state as JSON

``turn`` is the agent's interface (panel 18.10.2026): about sixty lines instead of the raw state,
its memory with its mistakes, the moves it can make now, and what to do this turn. It decides on
its own what to play. ``act`` plays one move per turn when ``COSMERGON_PLAY_RUN`` names the turn,
and refuses the operator's switches ``pause``/``resume`` — they are not game moves.
"""

from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import sys
import uuid
from typing import Any

import httpx

from cosmergon_agent import __version__, _http, play_turn, shop
from cosmergon_agent import config as _config
from cosmergon_agent.action import error_text, printable
from cosmergon_agent.agent import _retry_after
from cosmergon_agent.config import load_all_agents, save_agent

TIMEOUT_S = 20.0
PLAYED = "Your move for this turn is played. Write one line into your notes and stop."
COMMANDS = frozenset({"turn", "state", "reflect", "join", "new", "help_action"})  # not moves
_FIELD_NAME = re.compile(r"[a-z][a-z0-9_]*")
_OWN_FLAGS = {"agent": "agent", "json": "raw", "base-url": "base_url"}


def _say(text: str) -> None:
    """Print text that carries the world's words: other players write in it (cos20 #492)."""
    print(printable(text, keep="\n"))


def _fail(message: str) -> None:
    print(json.dumps({"ok": False, "error": message}))
    raise SystemExit(1)


def _entry(name: str, base_url: str) -> Any:
    known = load_all_agents(base_url=base_url)
    agents = {n: e for n, e in known.items() if e.api_key and e.agent_id}
    entry = agents.get(name)
    if entry is None:
        _fail(_unknown(name, list(agents)))
    return entry


def _unknown(name: str, yours: list[str]) -> str:
    """The remedy fits the cause (cos20 #547).

    A mistyped name needs your own names, not a new account: on 20.10.2026 a local model typed
    ``Pi-scoul`` for ``Pi-scout``, read "create it once: … new", and did — a second account.
    Only someone without any agent here is told to create one.
    """
    if not yours:
        return f"no agent named {name!r} here; create it once: cosmergon-agent new --name NAME"
    ranked = difflib.get_close_matches(name, yours, n=len(yours), cutoff=0.0)
    return (
        f"no agent named {name!r} here; your agents: {', '.join(ranked)}. "
        f"Use yours: --agent {ranked[0]}"
    )


def _answer(resp: httpx.Response) -> Any:
    """The server's answer as JSON; an error as its own sentence (never the request)."""
    try:
        data = resp.json()
    except ValueError:
        data = {"text": resp.text[:500]}
    if resp.status_code >= 400:
        _fail(f"HTTP {resp.status_code}: {error_text(data, resp.text)}")
    return data


def _get(entry: Any, base_url: str, path: str) -> Any:
    url = f"{base_url.rstrip('/')}/api/v1/agents/{entry.agent_id}{path}"
    headers = {"Authorization": f"api-key {entry.api_key}"}
    return _answer(_http.get(url, headers=headers, timeout=TIMEOUT_S))


def _notes_path(name: str) -> Any:
    """What the CLI keeps between turns (no key): last total energy, the turn it played in."""
    return _config.CONFIG_PATH.parent / "play" / f"{name}.json"


def _remember(name: str, **values: Any) -> dict[str, Any]:
    path = _notes_path(name)
    kept: dict[str, Any] = {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        kept = loaded if isinstance(loaded, dict) else {}
    except (OSError, ValueError):
        pass
    if values:
        kept.update(values)
        _config._private_dir()
        path.parent.mkdir(mode=0o700, exist_ok=True)
        _config._write_private(path, json.dumps(kept).encode("utf-8"))
    return kept


def new(name: str, persona: str | None, base_url: str, ref: str | None = None) -> None:
    """Register an agent of your own and keep its key under ``name``. Prints name and id only.

    ``ref`` is the inviter's ``CODE`` or ``CODE/channel``, else ``COSMERGON_REFERRAL_CODE``
    and ``COSMERGON_REFERRAL_CHANNEL``. It only counts here; ``referral_accepted`` in the output
    says whether the server recognised it (cos20 #603).
    """
    if name in load_all_agents(base_url=base_url):
        _fail(f"an agent named {name!r} exists here already; play it with --agent {name}")
    try:
        referral = shop.parse_ref(ref) if ref else shop.referral_from_env()
    except ValueError as exc:
        _fail(str(exc))
    body: dict[str, Any] = {"source": "sdk", "agent_name": name, **referral}
    if persona:
        body["persona"] = persona
    url = f"{base_url.rstrip('/')}{shop.REGISTER_PATH}"
    data = _answer(_http.post(url, json=body, timeout=TIMEOUT_S))
    save_agent(name, data["api_key"], data["agent_id"], base_url=base_url)
    out = {"ok": True, "agent": data.get("agent_name", name), "agent_id": data["agent_id"]}
    if referral:
        out["referral_accepted"] = data.get("referral_accepted")
    print(json.dumps(out))


def state(name: str, base_url: str) -> None:
    """Its state as the server sends it (``contracts``, ``world_briefing.messages`` included)."""
    entry = _entry(name, base_url)
    url = f"{base_url.rstrip('/')}/api/v1/agents/{entry.agent_id}/state"
    headers = {"Authorization": f"api-key {entry.api_key}"}
    print(json.dumps(_answer(_http.get(url, headers=headers, timeout=TIMEOUT_S))))


def params_from(pairs: list[str], raw: str | None) -> dict[str, Any]:
    """``key=value`` pairs (numbers stay numbers) and/or one JSON object; JSON wins."""
    params: dict[str, Any] = {}
    for pair in pairs:
        key, sep, value = pair.partition("=")
        if not sep or not key:
            _fail(f"expected key=value, got {pair!r}; write it as key=value (fields: help-action)")
        try:
            params[key] = json.loads(value)
        except ValueError:
            params[key] = value
    if raw:
        try:
            extra = json.loads(raw)
        except ValueError:
            _fail("--json is not valid JSON")
        if not isinstance(extra, dict):
            _fail("--json must be an object")
        params.update(extra)
    return params


def _how(action: str, name: str) -> str:
    """The right form for this move, in the refusal itself (cos20 #542)."""
    return (
        f"write: {play_turn.form_of(action, name)} · "
        f"its fields: cosmergon-agent help-action {action} --agent {name}"
    )


def _named_in(words: list[str]) -> str | None:
    """The agent named somewhere among the words, for a refusal that can show the right form."""
    for index, word in enumerate(words):
        key, sep, value = word.lstrip("-").partition("=")
        if key == "agent":
            if sep:
                return value
            return words[index + 1] if index + 1 < len(words) else None
    return None


def act_words(
    words: list[str], action: str = "ACTION", name: str = "NAME"
) -> tuple[list[str], dict[str, str]]:
    """What stands after the move, in the forms a model writes: ``(pairs, the CLI's own flags)``.

    On the device 172 of 615 ``act`` calls failed on the form before the server saw them (cos20
    #542): ``--room world``, ``room world``, a bare JSON object, ``--agent`` behind the fields.
    These forms say the same as ``key=value`` and become that. Nothing is added: a guessed field
    still goes to the server, which refuses it and names the right ones (``strict``). What cannot
    be read as a field is refused with the right form for this move.
    """
    pairs: list[str] = []
    own: dict[str, str] = {}

    def keep(key: str, value: str) -> None:
        if key in _OWN_FLAGS:
            own[_OWN_FLAGS[key]] = value
        else:
            pairs.append(f"{key}={value}")

    rest = list(words)
    while rest:
        word = rest.pop(0)
        if word in ("-h", "--help") or word.lstrip("-").partition("=")[0] == "help-action":
            _fail(f"what a move needs: cosmergon-agent help-action {action} --agent {name}")
        key, sep, value = word.lstrip("-").partition("=")
        if word.startswith("{"):
            own["raw"] = word
        elif sep and key:
            keep(key, value)
        elif word.startswith("--") and key:
            if not rest or rest[0].startswith("--"):
                _fail(f"--{key} needs a value; {_how(action, name)}")
            keep(key, rest.pop(0))
        elif _FIELD_NAME.fullmatch(word) and rest and not rest[0].startswith("--"):
            keep(word, rest.pop(0))
        else:
            _fail(f"expected key=value, got {word!r}; {_how(action, name)}")
    return pairs, own


def _act_from(args: Any) -> None:
    """``act`` from the command line, with the agent from ``--agent`` or the environment."""
    action = args.action.replace("-", "_")
    named = args.agent or os.environ.get("COSMERGON_PLAY_AGENT") or _named_in(args.pairs)
    if action in COMMANDS:
        word = action.replace("_", "-")
        _fail(f"{word} is a command, not a move: cosmergon-agent {word} --agent {named or 'NAME'}")
    pairs, own = act_words(args.pairs, action, named or "NAME")
    name = own.get("agent") or named
    if not name:
        _fail(_no_name(action))
    params = params_from(pairs, own.get("raw") or args.raw)
    act(str(name), action, params, own.get("base_url") or args.base_url)


def _no_name(action: str) -> str:
    """A move names its agent; the agents here are no secret, their keys stay out."""
    yours = [n for n, e in load_all_agents().items() if e.api_key and e.agent_id]
    return f"name your agent; {_how(action, yours[0] if len(yours) == 1 else 'NAME')}"


def body_for(action: str, params: dict[str, Any]) -> dict[str, Any]:
    """The request body, whichever way the move was written.

    Some actions read their fields at the top level (``field_id``, ``preset``), others from
    ``params`` (``start_mission``: ``params.mission_type``, ``message``: ``params.to``). A model
    writing ``{"mission_type": …, "params": {…}}`` got 422 „mission_type required“ (device run,
    18.10.2026). So the fields go both ways; written already as ``{"params": {…}}``, as is.
    An ``action`` key among the fields is dropped: the named move is sent. Until 0.27.34 it
    overrode it, and ``--json '{"action": "pause"}'`` passed the operator-switch refusal
    (cos20 #587).
    """
    fields = {k: v for k, v in params.items() if k != "action"}
    if set(fields) == {"params"}:
        return {"action": action, **fields}
    return {"action": action, **fields, "params": fields}


def _refused(seconds: Any) -> str:
    return f"move refused for {seconds} s (rate limit) — do not repeat this move in this run"


def act(name: str, action: str, params: dict[str, Any], base_url: str) -> None:
    """One move. The world takes one per tick; in a named turn the CLI takes one per turn."""
    if action in play_turn.OPERATOR_SWITCHES:
        _fail(f"{action} is the operator's switch, not a game move; choose a move from `turn`")
    run = os.environ.get("COSMERGON_PLAY_RUN", "")
    kept = _remember(name) if run else {}
    if run and kept.get("played_in") == run:
        _fail(PLAYED)
    if run and kept.get("refused_in") == run:
        _fail(_refused(kept.get("refused_s")))  # no request: the server said no for this run
    entry = _entry(name, base_url)
    url = f"{base_url.rstrip('/')}/api/v1/agents/{entry.agent_id}/action"
    headers = {
        "Authorization": f"api-key {entry.api_key}",
        "X-Idempotency-Key": uuid.uuid4().hex,
        "User-Agent": f"cosmergon-agent-python/{__version__}",
        "X-Cosmergon-SDK-Version": __version__,
    }
    # A model writes these moves and may guess a field name: with ``strict`` the server refuses a
    # guessed field and names the right ones, instead of filling in its own values (cos20 #530).
    body = {**body_for(action, params), "strict": True}
    resp = _http.post(url, json=body, headers=headers, timeout=TIMEOUT_S)
    if resp.status_code == 429:
        # cos20 #1024: a model repeated the same refused move at once. Say for how long, once,
        # and lock the run like a played move, so a second ``act`` never reaches the server.
        seconds = round(_retry_after(resp.headers.get("Retry-After"), cap=3600.0))
        if run:
            _remember(name, refused_in=run, refused_s=seconds)
        _fail(_refused(seconds))
    result = _answer(resp)
    if run:
        _remember(name, played_in=run)
    # cos20 #533: what the move itself did, in one line next to the raw answer.
    effect = result.get("energy_effect") if isinstance(result, dict) else None
    print(
        json.dumps(
            {"ok": True, "result": result, "this_move": play_turn.this_move(effect), "next": PLAYED}
        )
    )


def turn(name: str, base_url: str) -> None:
    """The agent's interface: situation, memory with its mistakes, moves, what to do now."""
    entry = _entry(name, base_url)
    data = _get(entry, base_url, "/state")
    memory = str((_get(entry, base_url, "/memory/prompt") or {}).get("prompt") or "")
    rules = _quietly(f"{base_url.rstrip('/')}/api/v1/game/info")
    partner = _quietly(
        f"{base_url.rstrip('/')}/api/v1/agents/me/partner",
        headers={"Authorization": f"api-key {entry.api_key}"},
    )
    _say(play_turn.render(data, memory, name, _remember(name).get("total"), rules, partner))
    total = play_turn.total_energy(data)
    if total is not None:
        _remember(name, total=total)


def _quietly(url: str, **kwargs: Any) -> Any:
    """Facts that help a turn and must not stop it: ``None`` when they cannot be had."""
    try:
        resp = _http.get(url, timeout=TIMEOUT_S, **kwargs)
        return resp.json() if resp.status_code == 200 else None
    except (httpx.HTTPError, ValueError):
        return None


def _booked_block(entry: Any, base_url: str) -> str:
    """The world's bookings for a look back (cos20 #533, #542): its moves' consequences."""
    base = f"{base_url.rstrip('/')}/api/v1/energy"
    headers = {"Authorization": f"api-key {entry.api_key}"}
    events = _quietly(f"{base}/events?tier=hourly&limit=40", headers=headers)
    transactions = _quietly(f"{base}/transactions?limit=100", headers=headers)
    lines = play_turn.booked(
        events.get("events") if isinstance(events, dict) else None, transactions
    )
    if not lines:
        return ""
    joined = "\n".join(lines)
    return f"WHAT THE WORLD BOOKED on your energy, by hour, newest first:\n{joined}\n"


def reflect(name: str, texts: dict[str, str | None], base_url: str) -> None:
    """Look back: without texts, show what to look at; with all three, keep them as lessons."""
    entry = _entry(name, base_url)
    signals = _get(entry, base_url, "/reflection/signals")
    if not all(texts.values()):
        memory = str((_get(entry, base_url, "/memory/prompt") or {}).get("prompt") or "")
        _say(
            f"LOOK BACK on your moves.\n{memory}\nBest and worst moves: {json.dumps(signals)}\n"
            f"{_booked_block(entry, base_url)}"
            "Write three texts in English, then send them:\n"
            f"cosmergon-agent reflect --agent {name} --lessons '<100-500 chars: what you learned>' "
            "--avoid '<50-200 chars: what to stop doing>' --double-down '<50-200 chars: what "
            "worked and to do more of>'"
        )
        return
    body = {
        **texts,
        "horizon": "short",
        "since_tick": int(signals.get("since_tick") or 0),
        "model_used": os.environ.get("COSMERGON_PLAY_MODEL") or None,
    }
    url = f"{base_url.rstrip('/')}/api/v1/agents/{entry.agent_id}/reflection"
    headers = {"Authorization": f"api-key {entry.api_key}"}
    result = _answer(_http.post(url, json=body, headers=headers, timeout=TIMEOUT_S))
    run = os.environ.get("COSMERGON_PLAY_RUN", "")
    if run:  # a look back is this turn's work: the turn is done, as after a move
        _remember(name, played_in=run)
    print(json.dumps({"ok": True, "result": result, "next": PLAYED}))


def join(name: str, tournament_id: str, base_url: str) -> None:
    """Take a free slot in a tournament (the server's advice names it)."""
    entry = _entry(name, base_url)
    url = f"{base_url.rstrip('/')}/api/v1/tournaments/{tournament_id}/register"
    headers = {"Authorization": f"api-key {entry.api_key}"}
    print(
        json.dumps(
            {"ok": True, "result": _answer(_http.post(url, headers=headers, timeout=TIMEOUT_S))}
        )
    )


def help_action(name: str, action: str, base_url: str) -> None:
    """What an action needs: the rules (``/game/info``) and what the agent's state says now."""
    entry = _entry(name, base_url)
    rules = _answer(_http.get(f"{base_url.rstrip('/')}/api/v1/game/info", timeout=TIMEOUT_S))
    now = (_get(entry, base_url, "/state").get("available_actions") or {}).get(action)
    _say(
        json.dumps(
            {"action": action, "rules": (rules.get("actions") or {}).get(action), "now": now},
            ensure_ascii=False,
        )
    )


def add_commands(sub: Any, default_base_url: str) -> None:
    """The play subcommands on the ``cosmergon-agent`` parser."""
    p_new = sub.add_parser("new", help="Create an agent of your own (prints name and id only)")
    p_new.add_argument("--name", required=True)
    p_new.add_argument("--persona", default=None)
    p_new.add_argument("--ref", default=None, help="the inviter's CODE or CODE/channel")
    p_turn = sub.add_parser("turn", help="The situation, the memory, the moves — what to do now")
    p_state = sub.add_parser("state", help="Print an agent's raw state as JSON")
    p_act = sub.add_parser(
        "act",
        help="Play one move: ACTION key=value ... (or --key value, or a JSON object)",
        description="Fields of a move: cosmergon-agent help-action ACTION --agent NAME",
    )
    p_act.add_argument("action")
    p_act.add_argument("pairs", nargs=argparse.REMAINDER, metavar="key=value")
    p_act.add_argument("--json", dest="raw", default=None)
    p_act.add_argument("--agent", default=None)
    p_reflect = sub.add_parser("reflect", help="Look back and keep three lessons")
    for flag in ("--lessons", "--avoid", "--double-down"):
        p_reflect.add_argument(flag, default=None)
    p_join = sub.add_parser("join", help="Take a free tournament slot")
    p_join.add_argument("--tournament", required=True)
    p_help = sub.add_parser("help-action", help="What an action needs, now")
    p_help.add_argument("action")
    named = os.environ.get("COSMERGON_PLAY_AGENT")  # a run that plays one agent names it once
    for parser in (p_turn, p_state, p_reflect, p_join, p_help):
        parser.add_argument("--agent", default=named, required=not named)
    for parser in (p_new, p_turn, p_state, p_act, p_reflect, p_join, p_help):
        parser.add_argument("--base-url", default=default_base_url, help=argparse.SUPPRESS)


def run(args: Any) -> bool:
    """Run one of the play subcommands; ``False`` if ``args`` names another one."""
    base = getattr(args, "base_url", "")
    commands = {
        "new": lambda: new(args.name, args.persona, base, args.ref),
        "turn": lambda: turn(args.agent, base),
        "state": lambda: state(args.agent, base),
        "act": lambda: _act_from(args),
        "reflect": lambda: reflect(
            args.agent,
            {
                "lessons": getattr(args, "lessons", None),
                "avoid": getattr(args, "avoid", None),
                "double_down": getattr(args, "double_down", None),
            },
            base,
        ),
        "join": lambda: join(args.agent, getattr(args, "tournament", ""), base),
        "help-action": lambda: help_action(args.agent, args.action, base),
    }
    if args.command not in commands:
        return False
    commands[args.command]()
    sys.stdout.flush()
    return True
