"""Per-instance configuration for Cosmergon agents.

Reads and writes ~/.cosmergon/config.toml with instance-aware credentials.
Supports two formats — flat (single agent) and nested (multi-agent):

Flat format (v0.5.x, single agent)::

    default_instance = "cosmergon-com"

    [instances.cosmergon-com]
    base_url = "https://cosmergon.com"
    api_key = "AGENT-xxx:secret"
    agent_id = "abc123"
    activated = true

Multi-agent format (v0.6.0+, with Master Key)::

    default_instance = "cosmergon-com"

    [instances.cosmergon-com]
    base_url = "https://cosmergon.com"
    player_token = "CSMR-a1b2c3..."
    active_agent = "Odin-blade"

    [instances.cosmergon-com.agents.Odin-blade]
    api_key = "AGENT-ABC:secret"
    agent_id = "uuid-1"

    [instances.cosmergon-com.agents.Odin-scout]
    api_key = "AGENT-DEF:secret"
    agent_id = "uuid-2"

Both formats are read transparently. Migration from flat to nested happens
when the agent name becomes known (after first get_state from server).
"""

from __future__ import annotations

import contextlib
import logging
import os
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib  # type: ignore[no-redef,import-not-found]

import tomli_w

from cosmergon_agent.exceptions import ConfigUnreadableError

logger = logging.getLogger(__name__)

CONFIG_PATH = Path.home() / ".cosmergon" / "config.toml"
_DEFAULT_BASE_URL = "https://cosmergon.com"


# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------


@dataclass
class AgentEntry:
    """Credentials for one agent within an instance."""

    api_key: str = ""
    agent_id: str | None = None


@dataclass
class InstanceConfig:
    """Credentials and metadata for one Cosmergon server instance."""

    api_key: str = ""
    agent_id: str | None = None
    base_url: str = _DEFAULT_BASE_URL
    activated: bool = False
    player_token: str = ""
    active_agent: str = ""
    agents: dict[str, AgentEntry] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.agents is None:
            self.agents = {}


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _instance_name(url: str) -> str:
    """Derive a config key from a server URL.

    >>> _instance_name("https://cosmergon.com")
    'cosmergon-com'
    >>> _instance_name("http://localhost:8000")
    'localhost-8000'
    """
    parsed = urlparse(url)
    netloc = parsed.netloc or parsed.path
    return netloc.replace(".", "-").replace(":", "-").rstrip("-")


def _instance_of(data: dict, base_url: str) -> str:
    """The instance that holds this address, else the name a new one for it gets.

    A key belongs to the world that gave it. Until cos20 #631 (K-AU) a run with another
    ``base_url`` read the keys of the default instance, or of the first there was, and sent them
    to that address, and its own writes went into the default instance under the new address.
    """
    wanted = base_url.rstrip("/").lower()
    for name, cfg in data.get("instances", {}).items():
        if str(cfg.get("base_url", _DEFAULT_BASE_URL)).rstrip("/").lower() == wanted:
            return str(name)
    return _instance_name(base_url)


def _instance_cfg(data: dict, instance: str | None, base_url: str | None) -> dict:
    """What a reader gets: by address only that address, with no fallback; else as it always was
    (the named or default instance, then the first)."""
    instances: dict = data.get("instances", {})
    if instance is None and base_url is not None:
        return instances.get(_instance_of(data, base_url), {})  # type: ignore[no-any-return]
    cfg = instances.get(instance or data.get("default_instance", ""), {})
    return cfg or next(iter(instances.values()), {})  # type: ignore[no-any-return]


def _unreadable(exc: OSError) -> ConfigUnreadableError:
    return ConfigUnreadableError(
        f"{CONFIG_PATH} exists but cannot be read ({exc.__class__.__name__}: "
        f"{exc.strerror or exc}). Fix its owner or permissions \u2014 e.g. after a run with "
        f"sudo: sudo chown $USER {CONFIG_PATH}. Not starting, so no new agent is registered "
        "in place of yours."
    )


def _read_raw() -> dict:
    """Read config.toml as a dict.

    ``{}`` if the file is missing or its content is broken (TOML or encoding; the next save
    sets it aside as ``.broken``, cos20 #587). A file that exists but cannot be read (owner,
    permissions, a folder) raises ``ConfigUnreadableError``: ``{}`` would register a new agent
    in place of the stored one (cos20 #652).
    """
    try:
        CONFIG_PATH.chmod(0o600)
    except FileNotFoundError:
        return {}
    except OSError:
        # cos20 #652: hardening only — a read-only mount must not make the stored keys vanish
        # (that silently registered a new anonymous agent on every start).
        logger.debug("Could not tighten %s to 0600", CONFIG_PATH, exc_info=True)
    try:
        return tomllib.loads(CONFIG_PATH.read_text(encoding="utf-8"))  # type: ignore[no-any-return]
    except FileNotFoundError:
        return {}
    except (tomllib.TOMLDecodeError, UnicodeDecodeError):
        return {}
    except OSError as exc:
        raise _unreadable(exc) from exc


def _read_raw_soft() -> dict:
    """``_read_raw`` for display preferences: an unreadable file means defaults, not a stop."""
    try:
        return _read_raw()
    except ConfigUnreadableError:
        return {}


def _private_dir() -> Path:
    """``~/.cosmergon``, made and kept 0700: what lies in it is the player's alone (cos20 #492).

    An older SDK made the folder with the default mode; it is tightened on the next write.
    """
    folder = CONFIG_PATH.parent
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder.chmod(0o700)
    return folder


def _write_private(path: Path, data: bytes) -> None:
    """Write ``path`` atomically and 0600 from its first byte: a fresh temp file, then rename.

    The temp file has a random name and mode 0600 from its creation (``mkstemp``). Neither a
    fixed name someone else prepared nor the terminal's umask decides who can read it in the
    moment before the rename (cos20 #492, K2).
    """
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _write_raw(data: dict) -> None:
    """Atomic write of config.toml, 0600 from the first byte, in a 0700 folder."""
    _private_dir()
    _set_aside_unreadable()
    _write_private(CONFIG_PATH, tomli_w.dumps(data).encode())


def display_currency() -> str:
    """The currency your partner figures are shown in (``[display] currency``, default EUR).

    One setting for the dashboard and Shikigon (cos20 #757). Display only: the server counts
    and pays out in euros.
    """
    value = (_read_raw_soft().get("display") or {}).get("currency")
    if isinstance(value, str) and len(value) == 3 and value.isalpha():
        return value.upper()
    return "EUR"


def set_display_currency(currency: str) -> bool:
    """Store ``currency`` as ``[display] currency``; ``False`` if config.toml was not readable.

    A file that exists but did not read must not be rewritten from nothing — that would drop
    the stored keys (``_read_raw`` answers ``{}`` on any error).
    """
    try:
        data = _read_raw()
    except ConfigUnreadableError:
        return False
    if CONFIG_PATH.exists() and not data:
        return False
    data.setdefault("display", {})["currency"] = currency.upper()
    _write_raw(data)
    return True


def pov_place() -> str | None:
    """The place of the 3D view: ``[pov] standort``, a name (``hamburg``) or ``"lat,lon"``.

    The raw text, checked by ``pov_bridge.choose_place``; ``None`` if never set.
    """
    value = (_read_raw_soft().get("pov") or {}).get("standort")
    return value if isinstance(value, str) else None


SCOPE_PLACES = ("off", "agent", "economy", "log", "full")


def display_scope() -> tuple[str, str]:
    """Where the view through a marauder's eyes is shown and which cam it had: ``[display]``
    ``scope_place`` (one of ``SCOPE_PLACES``) and ``scope_cam``. ``("off", "")`` if never set.
    """
    display = _read_raw_soft().get("display") or {}
    place, cam = display.get("scope_place"), display.get("scope_cam")
    return (
        place if place in SCOPE_PLACES else "off",
        cam if isinstance(cam, str) and len(cam) <= 64 else "",
    )


def set_display_scope(place: str, cam: str) -> bool:
    """Store place and cam of the view; ``False`` if config.toml was not readable (see
    ``set_display_currency``)."""
    try:
        data = _read_raw()
    except ConfigUnreadableError:
        return False
    if CONFIG_PATH.exists() and not data:
        return False
    data.setdefault("display", {}).update(scope_place=place, scope_cam=cam)
    _write_raw(data)
    return True


def display_scope_blocks() -> bool:
    """Whether the view is drawn in half blocks, not signs: ``[display]`` ``scope_blocks``."""
    return (_read_raw_soft().get("display") or {}).get("scope_blocks") is True


def set_display_scope_blocks(blocks: bool) -> bool:
    """Store the choice of signs or half blocks; ``False`` if config.toml was not readable."""
    try:
        data = _read_raw()
    except ConfigUnreadableError:
        return False
    if CONFIG_PATH.exists() and not data:
        return False
    data.setdefault("display", {}).update(scope_blocks=bool(blocks))
    _write_raw(data)
    return True


def _set_aside_unreadable() -> None:
    """Keep a config.toml that is no valid TOML as ``config.toml.broken`` before it is replaced.

    ``_read_raw()`` reads such a file as ``{}``. Until 0.27.34 the next save then wrote a file
    holding only its own entry: the Master Key and every other agent key were gone without a
    word, after one typo in a hand edit (cos20 #587).
    """
    try:
        tomllib.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return
    except OSError as exc:
        raise _unreadable(exc) from exc  # cos20 #652: the same rule as _read_raw
    except (tomllib.TOMLDecodeError, UnicodeDecodeError):
        broken = CONFIG_PATH.with_suffix(".toml.broken")
        os.replace(CONFIG_PATH, broken)
        logger.warning("%s is no valid TOML; kept it as %s, writing a new one", CONFIG_PATH, broken)


def _migrate_if_needed(data: dict) -> dict:
    """Convert old ``[agent]`` format to ``[instances.*]`` in memory.

    Returns *data* unchanged when no migration is needed.
    """
    agent = data.get("agent")
    if not isinstance(agent, dict) or "api_key" not in agent:
        return data

    name = _instance_name(_DEFAULT_BASE_URL)

    instance: dict = {"base_url": _DEFAULT_BASE_URL, "api_key": agent["api_key"]}
    if agent.get("agent_id"):
        instance["agent_id"] = agent["agent_id"]
    if agent.get("activated"):
        instance["activated"] = True

    new_data: dict = {"default_instance": name}
    if agent.get("onboarding_modal_dismissed"):
        new_data["onboarding_modal_dismissed"] = True
    new_data["instances"] = {name: instance}
    return new_data


def _load_config() -> dict:
    """Read config and migrate in memory (never writes back on read)."""
    return _migrate_if_needed(_read_raw())


# ---------------------------------------------------------------------------
# Public API — credentials
# ---------------------------------------------------------------------------


def _aktiviert(cfg: dict) -> bool:
    """Was the key in this instance set by the user (activated, or a Master Key is present)?

    cos20 #651: ``maybe_migrate`` keeps the instance-level ``activated`` flag; the nested
    format used to report ``True`` regardless, so an expired free key never re-registered.
    A Master-Key setup (``player_token``) stays user-provided, as before.
    """
    return bool(cfg.get("activated", False) or cfg.get("player_token"))


def load_credentials(
    instance: str | None = None, *, base_url: str | None = None
) -> tuple[str, str | None, bool]:
    """Load ``(api_key, agent_id, activated)`` for an instance.

    Reads the nested multi-agent format first (active_agent → agents subtable),
    then falls back to flat format (api_key directly on instance).

    Uses *default_instance* when *instance* is ``None``; with *base_url*, only that address's
    instance. Returns ``("", None, False)`` when nothing is saved.
    """
    data = _load_config()
    if not data.get("instances", {}):
        return "", None, False

    cfg = _instance_cfg(data, instance, base_url)

    # Try nested multi-agent format first
    agents_table = cfg.get("agents", {})
    active = cfg.get("active_agent", "")
    if agents_table and active and active in agents_table:
        agent_cfg = agents_table[active]
        key = agent_cfg.get("api_key", "")
        key = key.replace("\r", "").replace("\n", "")
        return key, agent_cfg.get("agent_id") or None, _aktiviert(cfg)
    if agents_table:
        # active_agent not set or not found — use first agent
        first_agent: dict = next(iter(agents_table.values()), {})
        if first_agent.get("api_key"):
            key = first_agent["api_key"].replace("\r", "").replace("\n", "")
            return key, first_agent.get("agent_id") or None, _aktiviert(cfg)

    # Fall back to flat format (v0.5.x single-agent)
    key = cfg.get("api_key", "")
    key = key.replace("\r", "").replace("\n", "")  # header-injection guard
    return key, cfg.get("agent_id") or None, cfg.get("activated", False)


def save_credentials(
    api_key: str,
    agent_id: str | None,
    *,
    base_url: str = _DEFAULT_BASE_URL,
    activated: bool = False,
    instance: str | None = None,
) -> None:
    """Persist credentials for an instance.  Migrates old format on first write.

    Once the instance holds an ``agents`` table (``maybe_migrate`` makes one on the first
    run), the key goes there as the active agent, named by its id: ``load_credentials``
    reads only the table then. Until 0.27.34 the key was written flat
    and never loaded again, so ``activate`` did nothing and every start after an expired
    free key registered yet another agent (cos20 #587).
    """
    data = _load_config()

    name = instance or _instance_of(data, base_url)

    if "instances" not in data:
        data["instances"] = {}

    inst: dict = data["instances"].setdefault(name, {})
    inst["base_url"] = base_url
    if inst.get("agents"):
        _put_active_agent(inst, api_key, agent_id)
    else:
        inst["api_key"] = api_key
        if agent_id:
            inst["agent_id"] = agent_id
        elif "agent_id" in inst:
            del inst["agent_id"]
    if activated:
        inst["activated"] = True
    elif "activated" in inst:
        del inst["activated"]

    data.setdefault("default_instance", name)

    try:
        _write_raw(data)
    except Exception as exc:
        logger.warning("Failed to save credentials to %s: %s", CONFIG_PATH, exc)


def _put_active_agent(inst: dict, api_key: str, agent_id: str | None) -> None:
    """Store a key in the instance's ``agents`` table under its id, as the active agent."""
    entry = agent_id or "agent"
    inst["agents"][entry] = (
        {"api_key": api_key, "agent_id": agent_id} if agent_id else {"api_key": api_key}
    )
    inst["active_agent"] = entry


# ---------------------------------------------------------------------------
# Public API — multi-agent (v0.6.0+)
# ---------------------------------------------------------------------------


def load_token(instance: str | None = None, *, base_url: str | None = None) -> str:
    """Load the player token (Master Key) for an instance; with *base_url*, only that address's.

    Returns ``""`` if no token is saved.
    """
    data = _load_config()
    if not data.get("instances", {}):
        return ""
    return str(_instance_cfg(data, instance, base_url).get("player_token", ""))


def save_token(
    token: str,
    *,
    base_url: str = _DEFAULT_BASE_URL,
    instance: str | None = None,
) -> bool:
    """Persist a player token (Master Key) for an instance. True once it is written.

    A caller that just had the key rotated must look: the old key works nowhere then, and
    the server shows the new one once (cos20 #631, K-DY).
    """
    data = _load_config()
    name = instance or _instance_of(data, base_url)

    if "instances" not in data:
        data["instances"] = {}

    inst: dict = data["instances"].setdefault(name, {})
    inst["base_url"] = base_url
    inst["player_token"] = token
    data.setdefault("default_instance", name)

    try:
        _write_raw(data)
    except Exception as exc:
        logger.warning("Failed to save token to %s: %s", CONFIG_PATH, exc)
        return False
    return True


def load_all_agents(
    instance: str | None = None, *, base_url: str | None = None
) -> dict[str, AgentEntry]:
    """Load all agents from the nested multi-agent format; with *base_url*, only that address's.

    Returns a dict mapping agent name → AgentEntry.
    Returns empty dict if no agents subtable exists.
    """
    data = _load_config()
    if not data.get("instances", {}):
        return {}

    agents_table = _instance_cfg(data, instance, base_url).get("agents", {})
    result: dict[str, AgentEntry] = {}
    for agent_name, agent_data in agents_table.items():
        result[agent_name] = AgentEntry(
            api_key=agent_data.get("api_key", ""),
            agent_id=agent_data.get("agent_id"),
        )
    return result


def save_agent(
    name: str,
    api_key: str,
    agent_id: str,
    *,
    base_url: str = _DEFAULT_BASE_URL,
    instance: str | None = None,
    activate: bool = False,
) -> None:
    """Save an agent's credentials in the nested multi-agent format.

    If an agent with the same name already exists, it is updated (upsert).
    If there's a name collision with a different agent_id, the second agent
    is stored under its agent_id as key with a warning.

    With *activate* the agent becomes the active one, and the instance counts as the player's
    own (``activated``): a key the player entered is never replaced by a new anonymous agent
    when it fails (cos20, SDK issue 23).
    """
    data = _load_config()
    inst_name = instance or _instance_of(data, base_url)

    if "instances" not in data:
        data["instances"] = {}

    inst: dict = data["instances"].setdefault(inst_name, {})
    inst.setdefault("base_url", base_url)

    if "agents" not in inst:
        inst["agents"] = {}

    agents: dict = inst["agents"]

    # Check for name collision (different agent_id under same name)
    if name in agents and agents[name].get("agent_id") and agents[name]["agent_id"] != agent_id:
        logger.warning(
            "Duplicate agent name '%s'. Storing second agent under ID '%s'.",
            name,
            agent_id,
        )
        name = agent_id

    agents[name] = {"api_key": api_key, "agent_id": agent_id}

    # Set active_agent to this agent if none set
    if activate or not inst.get("active_agent"):
        inst["active_agent"] = name
    if activate:
        inst["activated"] = True

    data.setdefault("default_instance", inst_name)

    try:
        _write_raw(data)
    except Exception as exc:
        logger.warning("Failed to save agent to %s: %s", CONFIG_PATH, exc)


def save_all_agents_and_token(
    token: str,
    agents: list[tuple[str, str, str]],
    active_agent: str,
    *,
    base_url: str = _DEFAULT_BASE_URL,
    instance: str | None = None,
) -> None:
    """Save token + all agents in a single write operation.

    Args:
        token: Player token (Master Key).
        agents: List of (name, api_key, agent_id) tuples.
        active_agent: Name of the agent to set as active.
        base_url: Server URL.
        instance: Instance name override.
    """
    data = _load_config()
    inst_name = instance or _instance_of(data, base_url)

    if "instances" not in data:
        data["instances"] = {}

    inst: dict = data["instances"].setdefault(inst_name, {})
    inst["base_url"] = base_url
    inst["player_token"] = token
    inst["active_agent"] = active_agent

    if "agents" not in inst:
        inst["agents"] = {}

    agents_table: dict = inst["agents"]
    for name, api_key, agent_id in agents:
        # Duplicate name check (same as save_agent)
        effective_name = name
        existing = agents_table.get(name, {})
        if existing.get("agent_id") and existing["agent_id"] != agent_id:
            logger.warning("Duplicate agent name '%s'. Storing under ID '%s'.", name, agent_id)
            effective_name = agent_id
        agents_table[effective_name] = {"api_key": api_key, "agent_id": agent_id}

    data.setdefault("default_instance", inst_name)

    try:
        _write_raw(data)
    except Exception as exc:
        logger.warning("Failed to save agents to %s: %s", CONFIG_PATH, exc)


def set_active_agent(
    name: str,
    *,
    instance: str | None = None,
    base_url: str | None = None,
) -> None:
    """Set which agent is active (used by Dashboard agent-selector)."""
    data = _load_config()
    instances = data.get("instances", {})
    inst_name = instance or (
        _instance_of(data, base_url) if base_url else data.get("default_instance", "")
    )
    if inst_name not in instances:
        return

    instances[inst_name]["active_agent"] = name

    try:
        _write_raw(data)
    except Exception as exc:
        logger.warning("Failed to set active agent in %s: %s", CONFIG_PATH, exc)


def maybe_migrate(
    agent_name: str,
    *,
    instance: str | None = None,
    base_url: str | None = None,
) -> None:
    """Migrate flat api_key+agent_id into an agents.{name} subtable.

    Called after the first successful get_state() when the agent name
    becomes known from the server response. Creates config.toml.bak
    before modifying the format.

    No-op if the config already uses the nested format or if there's
    nothing to migrate.
    """
    data = _load_config()
    instances = data.get("instances", {})
    if not instances:
        return

    inst_name = instance or (
        _instance_of(data, base_url) if base_url else data.get("default_instance", "")
    )
    cfg = instances.get(inst_name, {})
    if not cfg:
        return

    # Already nested — nothing to do
    if cfg.get("agents"):
        return

    # No flat key — nothing to migrate
    flat_key = cfg.get("api_key", "")
    if not flat_key:
        return

    flat_id = cfg.get("agent_id", "")

    # Create backup before first migration
    if CONFIG_PATH.exists():
        bak = CONFIG_PATH.with_suffix(".toml.bak")
        if not bak.exists():
            try:
                _write_private(bak, CONFIG_PATH.read_bytes())  # the key is in it: 0600 too
                logger.info("Config backup created: %s", bak)
            except Exception:
                logger.debug("maybe_migrate: failed, falling back (non-fatal)", exc_info=True)

    # Move flat credentials into nested subtable
    cfg["agents"] = {
        agent_name: {"api_key": flat_key, "agent_id": flat_id} if flat_id else {"api_key": flat_key}
    }
    cfg["active_agent"] = agent_name

    # Remove flat keys (now in subtable)
    cfg.pop("api_key", None)
    cfg.pop("agent_id", None)
    # Keep 'activated' — it's a global flag, not per-agent

    try:
        _write_raw(data)
        logger.info("Config migrated to multi-agent format (agent: %s)", agent_name)
    except Exception as exc:
        logger.warning("Failed to migrate config: %s", exc)


# ---------------------------------------------------------------------------
# Public API — UI state (global, not per-instance)
# ---------------------------------------------------------------------------


def is_token_warning_shown() -> bool:
    """Return True if the token storage warning has been shown."""
    data = _read_raw()
    return bool(data.get("token_warning_shown"))


def set_token_warning_shown() -> None:
    """Mark token storage warning as shown (persists immediately)."""
    data = _load_config()
    data["token_warning_shown"] = True
    try:
        _write_raw(data)
    except Exception:
        logger.debug("set_token_warning_shown: failed, falling back (non-fatal)", exc_info=True)


def is_onboarding_dismissed() -> bool:
    """Return True if the onboarding modal has been dismissed."""
    data = _read_raw()
    # New location (top-level)
    if data.get("onboarding_modal_dismissed"):
        return True
    # Old location (inside [agent] table)
    agent = data.get("agent", {})
    return bool(isinstance(agent, dict) and agent.get("onboarding_modal_dismissed"))


def set_onboarding_dismissed() -> None:
    """Mark onboarding modal as dismissed (persists immediately)."""
    data = _load_config()
    data["onboarding_modal_dismissed"] = True
    try:
        _write_raw(data)
    except Exception:
        logger.debug("set_onboarding_dismissed: failed, falling back (non-fatal)", exc_info=True)
