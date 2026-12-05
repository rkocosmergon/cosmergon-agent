"""The bridge to the native first-person renderer (cos20 #799, package P6).

When the program ``cosmergon-pov`` is installed, the dashboard starts it, keeps the view's area
empty (``pov_place``) and tells it what the view shows, as text lines on its stdin. The lines are
the control protocol of the program (``cosmergon-pov/COSMERGON.md``, "Control channel"): a fixed
window of 48 x 48 squares, x east, y NORTH, (0, 0) the south-west corner, angles in degrees,
0 = east, counter-clockwise.

Stdlib only, no Textual. Nothing here raises into the dashboard.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import math
import os
import re
import select
import stat
import subprocess  # nosec B404 - the one program of this module, started without a shell
import time
from collections.abc import Callable, Iterator, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from cosmergon_agent import pov_place

if TYPE_CHECKING:
    from cosmergon_agent.scope import Sight, SightLevel, SightThing, SightWorld

GRID = 48  # squares on a side of the program's window
MARGIN = 22  # squares: ceil(scope._FAR) = 22, how far a look reaches (the test compares both)
MAX_THINGS = 256  # ids 0..255 of the program
_LINE_MOST = 255
_ROW_ABOVE = 4  # more changed squares in a row than this: one ``row`` line is shorter
_PIPE_BUF = getattr(select, "PIPE_BUF", 512)  # a write up to this size is whole or not at all
_NAMES = {
    ".": "empty",
    "#": "cell",
    "=": "wall",
    "T": "tower",
    "O": "own",
    "R": "ring",
    "K": "alcove",
    "P": "shaftlo",
    "Q": "shafthi",
    "r": "rubble",
    "u": "tower_down",
    "H": "hole",
    "D": "door",
    "d": "door_open",
}
_CHARS = {0: ".", 1: "#", 2: "#", 3: "=", 4: "T"}  # _posture: EMPTY, CELL, OWN, WALL, TOWER
_CHARS_OWN = {**_CHARS, 2: "O"}  # for a program that knows its own kind of square
# _posture: RUBBLE, TOWER_DOWN, HOLE, DOOR, DOOR_OPEN, each only for a program that has the word of
# the same name (``gate`` for DOOR_OPEN)
# A door whose gate is down (9) is a ``D`` for a program that knows doors but not gates.
_CHARS_WORD = {
    "rubble": {5: "r", 6: "u"},
    "hole": {7: "H"},
    "door": {8: "D", 9: "D"},
    "gate": {9: "d"},
}
_DEPLOYABLES = ("bomb", "mega_bomb", "mine")  # the kinds of thing ``deployable`` brings
COMET_FLIGHT_S = 6.0  # how long a comet flies in the picture (cos20 #923: not too fast)
_BELOW_MOST = 16  # levels under the camera's that the program holds (``below`` k = 1..16)
# What a program may be able to do beyond the first protocol, named in its ``capabilities`` file:
# ``own`` (``O`` in a row, ``own`` as a kind), ``origin``, ``daytime``, ``clouds``, ``world``
# (``world``, ``cube`` and ``nocube`` lines), ``kinds`` (the kinds of thing ``monster``, ``bird``
# and ``corpse``; a ``thing`` line may give a known id another kind) and ``ring`` (the kinds of
# square of the field's rim: ``R`` ring, ``K`` alcove, ``P`` shaftlo, ``Q`` shafthi in a row),
# ``rubble`` (``r`` a wall blown up, ``u`` a tower blown up), ``deployable`` (the kinds ``bomb``,
# ``mega_bomb`` and ``mine``), ``hole`` (``H`` a hole in the floor), ``door`` (``D`` the door in
# the middle of a standing wall, cos20 #969), ``gate`` (``d`` such a door while a body of the
# field's owner touches it: its gate sinks into the floor, cos20 #969 T5) and ``below``
# (``below k`` lines for the levels under the camera's, k = 1..16; only together with ``hole``),
# ``plague`` (``plague x y mask`` for a square of the window: bit 0 the floor, bit 1 the cube
# standing on it; mask 0 when the plague is gone; only on a change; cos20 #923 V5), ``flare``
# (``flare s``, s = 0..1000 the share of the eruption still to run, 0 when none; only on a
# change; #923 V7), ``comet`` (``comet id x0 y0 z0 x1 y1 z1 ms``: a comet flies from window square
# x0, y0 (squares as in ``cell``, may lie outside the window) at level z0 to x1, y1 at z1, levels
# as steps over (+) or under (-) the camera's level, ``ms`` the flight still to run, once at its
# start and again if its track changes; ``comet id end`` when it has struck; #923 V7) and
# ``fight`` (``shot id angle``: the thing fires along the angle; ``hit id``: it is hit;
# cos20 #831) and
# ``fall`` (a last number on ``cam`` and ``thing``: the height of the feet over the floor of the
# level shown, in units; the camera changes level when the eye sinks under the floor; #923 V6) and
# ``hud`` (``hud do|where|say <text>``: what the followed body does, where, and one sentence
# of what happens to it; at most 40 printable ASCII characters each; cos20 #799) and ``hudtext``
# (the program takes UTF-8 with ``·`` and ``—`` as well, draws the case as sent, and knows
# ``hud rows <n>`` (the lines of the view's area in the terminal) and
# ``hud colours <text> <fill>``), ``clock`` (``clock <unix_utc_seconds>`` at the start and once a
# minute, ``place <lat> <lon>`` once: the sun and moon stand where they stand at that place and
# time; cos20 #1039) and ``shadows`` (the program draws cast shadows; ``shadows 0|1`` switches
# them, the program starts with 1, so the bridge sends nothing).
CAPABILITIES = frozenset(
    {
        "own",
        "origin",
        "daytime",
        "clock",
        "shadows",
        "clouds",
        "world",
        "kinds",
        "ring",
        "shaft",
        "rubble",
        "deployable",
        "hole",
        "door",
        "gate",
        "below",
        "plague",
        "flare",
        "comet",
        "fight",
        "fall",
        "hud",
        "hudtext",
    }
)
_BUNKS = 16  # bunks on a wall of the rim
_SHAFT = (1, 2)  # the positions along a wall (from its start) of the two squares of a shaft
_UNITS_M = 32  # the program's units a metre
_FALL_CAM = 128  # the camera's feet over the floor in units, at most (and at least minus this)
_FALL_THING = (-2048, 128)  # a thing's feet over the floor in units, the program's limits
_SHAFT_MOST = 100  # the highest floor of a shaft the program takes (its ceiling is at 109)
_LIKE_MARAUDER = frozenset({"monster", "bird"})  # what a program without ``kinds`` draws so
_CAPS_FILE = "capabilities"  # next to the program; a program without it gets the first protocol
_CAPS_MOST = 1024  # bytes read of that file
_THEME_NAME = re.compile(r"[a-z0-9]{1,32}")
_THEME_DEFAULT = "wueste"
_TZ_DEFAULT = "Europe/Berlin"
PLACE_DEFAULT = "hamburg"
_PLACES = {  # the names a user may give (lower case), as latitude, longitude in degrees
    "hamburg": (53.5511, 9.9937),
    "berlin": (52.52, 13.405),
    "muenchen": (48.1374, 11.5755),
    "koeln": (50.9375, 6.9603),
    "frankfurt": (50.1109, 8.6821),
    "wien": (48.2082, 16.3738),
    "zuerich": (47.3769, 8.5417),
    "london": (51.5074, -0.1278),
    "new-york": (40.7128, -74.006),
    "sydney": (-33.8688, 151.2093),
}
_COORDS = re.compile(r"\s*(-?\d{1,3}(?:\.\d{1,12})?)\s*[, ]\s*(-?\d{1,3}(?:\.\d{1,12})?)\s*")
_CLOCK_EVERY_S = 60.0  # ``clock`` once a minute, by the monotonic clock
_UNIX_MOST = 4_102_444_800  # the program's limit for ``clock`` (2100-01-01)
_NOON = 720  # minutes: the time sent when no zone can be had
_ENV_KEYS = (
    "HOME",
    "XDG_RUNTIME_DIR",
    "XDG_DATA_HOME",
    "WAYLAND_DISPLAY",
    "DISPLAY",
    "LANG",
    "LC_ALL",
)
_PATH = "/usr/bin:/bin"
_POS_MOST = 47.9999  # a position is below 48
_GRID_MOST = 10_000  # a cube's grid position is within +-10,000 (the program's limit)
_DIM_LEAST, _DIM_MOST = 8, 1024  # a cube's edge in cells (the program's limit)
MAX_CUBES = 64  # ids 0..63 of the program's neighbour cubes


# --- finding the program ------------------------------------------------------------------------


def _uid() -> int | None:
    getuid = getattr(os, "getuid", None)
    return getuid() if getuid is not None else None


def _candidate() -> Path | None:
    """The path asked for: ``COSMERGON_POV`` (absolute), else under ``XDG_DATA_HOME``."""
    explicit = os.environ.get("COSMERGON_POV", "")
    if explicit:
        return Path(explicit) if os.path.isabs(explicit) else None
    base = os.environ.get("XDG_DATA_HOME", "")
    if not base or not os.path.isabs(base):  # the XDG rule: a relative value is ignored
        base = os.path.join(os.path.expanduser("~"), ".local", "share")
    return Path(base) / "cosmergon-pov" / "cosmergon-pov"


def _ours(info: os.stat_result, uid: int) -> bool:
    return info.st_uid in (uid, 0) and not info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)


def _safe_file(wanted: Path, uid: int, *, executable: bool = False) -> Path | None:
    """The resolved file when it is a regular file of this user or root that group and others
    cannot write, in a directory of the same kind (and executable when asked); else None."""
    try:
        real = Path(os.path.realpath(wanted))
        file_info, dir_info = os.stat(real), os.stat(real.parent)
    except (OSError, ValueError):
        return None
    if not stat.S_ISREG(file_info.st_mode) or not stat.S_ISDIR(dir_info.st_mode):
        return None
    if executable and not os.access(real, os.X_OK):
        return None
    if not _ours(file_info, uid) or not _ours(dir_info, uid):
        return None
    return real


def program_path() -> Path | None:
    """The renderer's file, or None unless it is a safe thing to start.

    No search through ``PATH``. The file (after resolving links) is a regular, executable file
    of this user or root that group and others cannot write, in a directory of the same kind.
    """
    uid = _uid()
    wanted = _candidate()
    if uid is None or wanted is None:
        return None
    return _safe_file(wanted, uid, executable=True)


def theme_name() -> str | None:
    """The theme asked for: ``COSMERGON_POV_THEME`` (``[a-z0-9]{1,32}``), else ``wueste``.

    ``none`` is no theme. A value of any other shape (unset, empty, unsafe) counts as not set.
    """
    name = os.environ.get("COSMERGON_POV_THEME", "")
    if not _THEME_NAME.fullmatch(name):
        name = _THEME_DEFAULT
    return None if name == "none" else name


def theme_path(program: Path) -> Path | None:
    """``theme-<name>.wad`` next to the program, if it is safe by the program's own rules."""
    name, uid = theme_name(), _uid()
    if name is None or uid is None:
        return None
    return _safe_file(program.parent / f"theme-{name}.wad", uid)


def capabilities(program: Path) -> frozenset[str]:
    """What the program says it can: the words of ``capabilities`` next to it.

    The file must be safe like the program. No file, an unsafe one or an unreadable one: the
    empty set, i.e. the first protocol only (what an older program understands).
    """
    uid = _uid()
    real = None if uid is None else _safe_file(program.parent / _CAPS_FILE, uid)
    if real is None:
        return frozenset()
    try:
        with open(real, "rb") as handle:
            words = handle.read(_CAPS_MOST).decode("ascii", "replace").split()
    except OSError:
        return frozenset()
    return CAPABILITIES.intersection(words)


# --- the window follower ------------------------------------------------------------------------

_FOLLOW_FILE = "pov-follow.json"  # next to the place file; written by the follower program
_FOLLOW_MOST = 4096  # bytes read of that file


def _follow_pid(uid: int) -> int | None:
    """The pid in the follower's file, or None unless the file is ours and well formed."""
    place = pov_place.place_path()
    if place is None:
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(place.with_name(_FOLLOW_FILE), flags)
    except (OSError, ValueError):
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != uid:
            return None
        if info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            return None
        data = json.loads(os.read(fd, _FOLLOW_MOST))
    except (OSError, ValueError, RecursionError):  # deep nesting fits into 4096 bytes
        return None
    finally:
        os.close(fd)
    pid = data.get("pid") if isinstance(data, dict) else None
    return pid if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0 else None


def follower_alive() -> bool:
    """True when the follower program (it lays the window over the placeholder) lives.

    It says so in ``$XDG_RUNTIME_DIR/cosmergon/pov-follow.json`` (a regular file of ours that
    group and others cannot write) with its ``pid``; that process must exist and be ours.
    Anything else, and any error, is False.
    """
    uid = _uid()
    if uid is None:
        return False
    pid = _follow_pid(uid)
    if pid is None:
        return False
    try:
        os.kill(pid, 0)
    except (OSError, OverflowError):  # gone, not ours, or no such number
        return False
    return True


def window_allowed() -> bool:
    """May the program be started? Over the view with a follower, else in a window beside.

    The program lies in its folder only when the user chose it (``cosmergon --install-view``, the
    guided installation), so its window is asked for (cos20 #853). ``COSMERGON_POV_WINDOW=follow``
    allows it only with a living follower: Shikigon sets it, so that no window is tiled beside
    the terminal while its follower is still starting (cos20 #799, 21.11.2026).
    """
    if os.environ.get("COSMERGON_POV_WINDOW") == "follow":
        return follower_alive()
    return True


# --- the translation ----------------------------------------------------------------------------
#
# Axes and angles (scope.py, read, not guessed):
#   * a square is grid[y][x] (Field.at, scope.py:249), the camera looks along (cos a, sin a)
#     (Pov.step, scope.py:288-291);
#   * a thing with ``across = ry * dx - rx * dy`` > 0 is drawn on the RIGHT of the picture
#     (Pov._things, scope.py:441-446: left = (across / away / _REACH + 1) / 2 * width).
#   So turning from the looking direction towards +y is a turn to the right: the scope's
#   y axis points to the viewer's right-hand side, i.e. SOUTH when the map is read with
#   x to the east. The program has y north and counter-clockwise = left, hence
#       program y = const - scope y,   program angle = - scope angle.
#   A thing straight ahead stays straight ahead: (cos a, sin a) -> (cos a, -sin a) = angle -a.


def _num(value: float, most: float) -> str:
    return f"{min(max(value, 0.0), most) + 0.0:.4f}"


def _angle(radians: float) -> str:
    return f"{(-math.degrees(radians)) % 360.0:.2f}"


class Window:
    """What the program was told last, and the lines that bring it up to date.

    The 48 x 48 window is a cut-out of the field around the camera, in whole squares. Squares
    outside the field are empty. ``update`` returns the lines for one state; ``reset`` forgets
    what was sent (lines were lost), so that the next ``update`` sends everything anew.
    """

    def __init__(
        self, caps: frozenset[str] = frozenset(), clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._clock = clock
        self._comet: dict[str, list[Any]] = {}  # id -> [start, flight s, coords, told]
        self._comet_over: set[str] = set()  # struck, but still in the world's list
        self._caps = caps  # what the program can beyond the first protocol (``capabilities``)
        self.hud = Hud(clock, "hudtext" in caps)  # only asked for by a program with ``hud``
        self._origin: tuple[int, int] | None = None  # field square at the window's west, south
        self._rows: list[str] = []
        self._ids: dict[object, int] = {}
        self._text: dict[int, str] = {}  # id -> "kind x y angle" as last sent
        self._known: set[int] = set()  # ids the program may hold
        self._cooling: set[int] = set()  # freed in the last update, not yet to be given again
        self._free: set[int] = set(range(MAX_THINGS))
        self._fought: dict[object, tuple[int, float | None]] = {}  # key -> (shot, hp) last seen
        self._cam = ""
        self._shaft = ""  # the shaft line last sent with a floor off the ground, "" for none
        self._world = _WorldTold()
        self._levels: dict[int, Window] = {}  # k -> what was told of the level k under the camera's
        self._wipe: set[int] = set()  # levels to say ``clear`` of at the next update (a reset)
        self._on: tuple[object, object] | None = None  # (level and cube, the sight's ``below``)
        self._plague: dict[tuple[int, int], int] = {}  # (px, py) -> mask as last sent
        self._stale: set[tuple[int, int]] = set()  # squares to say 0 of (a reset lost the lines)
        self._flare: int | None = 0  # the strength last sent; the program starts at 0

    def reset(self) -> None:
        """The program may have missed lines: the next update is the whole window."""
        self._origin = None
        self._text, self._cam, self._shaft = {}, "", ""
        self._fought = {}
        self.hud.reset()
        self._world.forget()
        self._wipe |= set(self._levels)
        self._levels, self._on = {}, None
        self._stale |= set(self._plague)
        self._plague, self._flare = {}, None
        for flight in self._comet.values():
            flight[3] = False  # the program lost its comets: tell the ones still flying again

    def update(self, sight: Sight | None) -> list[str]:
        """The lines that bring the program to ``sight``; empty when nothing changed."""
        if sight is None or not all(math.isfinite(v) for v in (sight.x, sight.y, sight.angle)):
            return []
        old = self._origin
        ox, oy = (None, None) if old is None else old
        ring = "ring" in self._caps
        origin = (
            _axis(sight.x, sight.side, sight.torus, ox, ring),
            _axis(sight.y, sight.side, sight.torus, oy, ring),
        )
        full = old != origin
        rows = _rows(sight, origin, "own" in self._caps, ring, self._caps)
        fights: dict[object, tuple[int, str, float | None]] = {}
        things = self._things(sight, origin, fights)
        lines = self._world.lines(sight.world) if "world" in self._caps else []
        lines += [_origin_line(sight, origin)] if full and "origin" in self._caps else []
        lines += _all_rows(rows) if full else _changed_rows(self._rows, rows)
        lines += self._thing_lines(things, full)
        lines += self._fight_lines(fights) if "fight" in self._caps else []
        lines += self.hud.lines(sight) if "hud" in self._caps else []
        lines += self._below_lines(sight, origin, rows, full)
        lines += self._plague_lines(sight, origin) if "plague" in self._caps else []
        lines += self._flare_lines(sight) if "flare" in self._caps else []
        lines += self._comet_lines(sight, origin) if "comet" in self._caps else []
        lines += self._shaft_lines(sight, origin, full) if ring and "shaft" in self._caps else []
        cam = f"cam {_cam(sight, origin, 'fall' in self._caps)}"
        if full or cam != self._cam:
            lines.append(cam)
        self._origin, self._rows, self._cam = origin, rows, cam
        return lines

    def _plague_lines(self, sight: Sight, origin: tuple[int, int]) -> list[str]:
        """``plague x y mask`` for the squares of the window whose plague changed (0: gone)."""
        ox, oy = origin
        seen = sight.plague
        now: dict[tuple[int, int], int] = {}
        if seen is not None:
            for py in range(GRID):
                for px in range(GRID):
                    mask = seen(ox + px, oy + GRID - 1 - py) & 3
                    if mask:
                        now[(px, py)] = mask
        old = self._plague
        spots = [at for at in sorted(old.keys() | now.keys()) if old.get(at, 0) != now.get(at, 0)]
        lines = [f"plague {x} {y} {now.get((x, y), 0)}" for x, y in spots]
        lines += [f"plague {x} {y} 0" for x, y in sorted(self._stale - now.keys() - set(spots))]
        self._plague, self._stale = now, set()
        return lines

    def _comet_lines(self, sight: Sight, origin: tuple[int, int]) -> list[str]:
        """``comet`` lines: a flight at its start (and on a changed track), ``end`` when it ends.

        The world draws the track once; the flight of ``COMET_FLIGHT_S`` is the bridge's, timed from
        the moment it first sees the track (a track older than that is not flown at all).
        """
        ox, oy = origin
        level = sight.world.level if sight.world else 0
        now, lines = self._clock(), []
        listed = {c.id: c for c in sight.comets}
        for key in sorted(self._comet):
            start, flight, _, _ = self._comet[key]
            if key not in listed or now - start >= flight:
                lines += [f"comet {key} end"] if self._comet[key][3] else []
                del self._comet[key]
                self._comet_over.add(key)
        self._comet_over &= listed.keys()
        for key, c in listed.items():
            if key in self._comet_over or c.age >= COMET_FLIGHT_S:
                self._comet_over.add(key)
                continue
            coords = (
                f"{c.x0 - ox} {GRID - 1 - (c.y0 - oy)} {c.z0 - level} "
                f"{c.x1 - ox} {GRID - 1 - (c.y1 - oy)} {c.z1 - level}"
            )
            flying = self._comet.get(key)
            if flying is None:
                flying = self._comet[key] = [now, COMET_FLIGHT_S - c.age, coords, False]
            elif flying[2] != coords:
                flying[2:] = [coords, False]
            if not flying[3]:
                left = round(1000 * (flying[1] - (now - flying[0])))
                lines.append(f"comet {key} {coords} {max(1, left)}")
                flying[3] = True
        return lines

    def _flare_lines(self, sight: Sight) -> list[str]:
        """``flare s`` when the strength of the eruption is not the one sent last."""
        strength = min(1000, max(0, int(sight.flare)))
        if strength == self._flare:
            return []
        self._flare = strength
        return [f"flare {strength}"]

    def _below_lines(
        self, sight: Sight, origin: tuple[int, int], rows: list[str], full: bool
    ) -> list[str]:
        """The levels under the camera's, as long as a hole of the one above lies in the window.

        ``below k`` lines for k = 1, 2, ... until a level shows no hole, there is none under it,
        or ``_BELOW_MOST``; a level no longer wanted is said ``clear`` once. A new level or cube
        clears them all and builds them anew. A level not read yet stops the chain for now and
        leaves what lies deeper as it is.
        """
        has = {"below", "hole"} <= self._caps and sight.below is not None
        now = (sight.world.level, sight.world.cube) if has and sight.world else None
        mine = (now, sight.below if now else None)
        lines = [f"below {k} clear" for k in sorted(self._wipe)]
        self._wipe = set()
        if mine != self._on:
            lines += [f"below {k} clear" for k in sorted(self._levels)]
            self._levels, self._on = {}, mine
        if now is None or sight.below is None:
            return lines
        wanted, held = 0, _BELOW_MOST + 1
        while wanted < _BELOW_MOST and any("H" in row for row in rows):
            k = wanted + 1
            level = sight.below(k)
            if level is None:
                held = k
                break
            sub = self._levels.get(k)
            fresh = sub is None
            if sub is None:
                sub = self._levels[k] = Window(self._caps)
            lines += [f"below {k} {x}" for x in sub._level(sight, level, origin, full or fresh)]
            rows, wanted = sub._rows, k
        for k in sorted(k for k in self._levels if wanted < k < held):
            del self._levels[k]
            lines.append(f"below {k} clear")
        return lines

    def _level(
        self, sight: Sight, level: SightLevel, origin: tuple[int, int], full: bool
    ) -> list[str]:
        """The rows and things of another level of the cube, as lines of this level's window."""
        under = dataclasses.replace(
            sight,
            at=level.at,
            shown=level.shown,
            things=level.things,
            deployables=(),
            world=None,
            below=None,
        )
        rows = _rows(under, origin, "own" in self._caps, False, self._caps)
        lines = _all_rows(rows) if full else _changed_rows(self._rows, rows)
        lines += self._thing_lines(self._things(under, origin), full)
        self._rows = rows
        return lines

    def _shaft_lines(self, sight: Sight, origin: tuple[int, int], full: bool) -> list[str]:
        """The floor of the shaft the camera's body rides in: its height while it stands there
        between two levels, the ground again when it has left. A window set anew has forgotten
        every floor, so only a floor off the ground is said again."""
        was = "" if full else self._shaft
        cx, cy = math.floor(sight.x), math.floor(sight.y)
        height = min(_SHAFT_MOST, round(sight.lift * _UNITS_M)) if math.isfinite(sight.lift) else 0
        now = ""
        if height > 0 and _rim(sight.side, cx, cy) in ("P", "Q"):
            now = f"shaft {cx - origin[0]} {GRID - 1 - (cy - origin[1])} {height}"
        self._shaft = now
        if now == was:
            return []
        down = [] if not was or was.split()[1:3] == now.split()[1:3] else [_grounded(was)]
        return down + ([now] if now else [])

    def _things(
        self,
        sight: Sight,
        origin: tuple[int, int],
        fights: dict[object, tuple[int, str, float | None]] | None = None,
    ) -> dict[object, tuple[str, str]]:
        """The things in the window, the nearest ``MAX_THINGS``: key -> (kind, "x y angle").

        With ``fights`` it also gets, of each thing told, key -> (shot marker, aim as told, hp).
        """
        found = []
        fall = "fall" in self._caps
        for thing in (*sight.things, *sight.deployables):
            if thing.z is not None and not fall:  # only a program with the word sees a fall
                continue
            kind = self._kind(thing.kind)
            at = _place(sight, origin, thing.x, thing.y)
            if kind is not None and at is not None and math.isfinite(thing.angle):
                far = (thing.x - sight.x) ** 2 + (thing.y - sight.y) ** 2
                found.append((far, repr(thing.key), thing, kind, at))
        found.sort(key=lambda item: item[:2])
        out = {}
        for _, _, thing, kind, (px, py) in found[:MAX_THINGS]:
            where = f"{_num(px, _POS_MOST)} {_num(py, _POS_MOST)} {_angle(thing.angle)}"
            if fall and thing.z is not None and math.isfinite(thing.z):
                where += f" {_units(thing.z, *_FALL_THING)}"
            out[thing.key] = (kind, where)
            if fights is not None:
                aim = thing.aim
                if aim is None or not math.isfinite(aim):
                    aim = thing.angle
                fights[thing.key] = (thing.shot, _angle(aim), thing.hp)
        return out

    def _fight_lines(self, fights: dict[object, tuple[int, str, float | None]]) -> list[str]:
        """``shot`` for a thing whose marker moved, ``hit`` for one whose hit points fell, since
        the update before. A thing seen the first time is no fight: nothing is told of it."""
        lines = []
        for key, (shot, aim, hp) in fights.items():
            before = self._fought.get(key)
            if before is not None:
                if shot != before[0]:
                    lines.append(f"shot {self._ids[key]} {aim}")
                if hp is not None and before[1] is not None and hp < before[1]:
                    lines.append(f"hit {self._ids[key]}")
            self._fought[key] = (shot, hp)
        for key in [k for k in self._fought if k not in fights]:
            del self._fought[key]
        return lines

    def _kind(self, kind: str) -> str | None:
        """The kind the program is told, or None for a thing it must not be told of.

        Without ``kinds`` a monster or a bird is a marauder (the only figure it has), and a
        body that is down is not sent at all: a lying body must not show up standing. Bombs and
        mines are told only to a program that has ``deployable``.
        """
        if kind in _DEPLOYABLES:
            return kind if "deployable" in self._caps else None
        if "kinds" in self._caps:
            return kind
        if kind == "corpse":
            return None
        return "marauder" if kind in _LIKE_MARAUDER else kind

    def _thing_lines(self, things: dict[object, tuple[str, str]], full: bool) -> list[str]:
        """``gone`` for those that left, ``thing`` for those new or changed (all when ``full``)."""
        self._free |= self._cooling  # ids freed by the last update are free again now
        self._cooling = set()
        for key in [k for k in self._ids if k not in things]:
            self._cooling.add(self._ids.pop(key))
        for key in things:
            if key not in self._ids:
                self._ids[key] = self._take()
        now = set(self._ids.values())
        lines = [f"gone {i}" for i in sorted(self._known - now)]
        self._known = now
        for key, (kind, where) in things.items():
            ident = self._ids[key]
            text = f"{kind} {where}"
            if full or self._text.get(ident) != text:
                lines.append(f"thing {ident} {text}")
                self._text[ident] = text
        for ident in [i for i in self._text if i not in now]:
            del self._text[ident]
        return lines

    def _take(self) -> int:
        """The lowest free id; a cooling one only when no other is left (``gone`` comes first)."""
        pool = self._free or self._cooling
        ident = min(pool)
        pool.discard(ident)
        return ident


def _whole(*values: object) -> bool:
    return all(isinstance(v, int) and not isinstance(v, bool) for v in values)


def cube_ok(x: int, y: int, z: int, dim: int) -> bool:
    """Whether the program takes a cube at this grid position with this edge."""
    return (
        _whole(x, y, z, dim)
        and max(abs(x), abs(y), abs(z)) <= _GRID_MOST
        and _DIM_LEAST <= dim <= _DIM_MOST
    )


class _WorldTold:
    """Where the field lies in the world and the neighbour cubes, as the program was told.

    ``lines`` gives ``world`` when cube, level or edge changed, then ``nocube`` for neighbours
    that went and ``cube`` for those new or moved. A neighbour keeps its id while it is among
    the nearest ``MAX_CUBES``. A value the program would reject is not sent at all.
    """

    def __init__(self) -> None:
        self._told: tuple[int, ...] | None = None
        self._ids: dict[object, int] = {}
        self._held: set[int] = set()  # ids the program may hold a cube under
        self._sent: dict[int, tuple[int, int, int, int]] = {}

    def forget(self) -> None:
        """Lines were lost: everything is said again (cubes that went are removed then)."""
        self._told, self._sent = None, {}

    def lines(self, world: SightWorld | None) -> list[str]:
        if world is None:
            return []
        cube = (0, 0, 0) if world.cube is None else world.cube  # the program's own default
        here = (*cube, world.level, world.dim)
        level_ok = _whole(world.level) and 0 <= world.level < world.dim
        if not (cube_ok(*cube, world.dim) and level_ok):
            return []
        out = []
        if here != self._told:
            out.append("world " + " ".join(str(v) for v in here))
            self._told = here
        wanted = self._nearest(world, cube) if world.cube is not None else {}
        return out + self._cube_lines(wanted)

    @staticmethod
    def _nearest(world: SightWorld, cube: tuple[int, ...]) -> dict[object, tuple[int, ...]]:
        """The neighbours the program takes, the nearest ``MAX_CUBES`` by grid distance."""
        found: dict[object, tuple[int, ...]] = {}
        for key, *place in world.neighbours:
            if len(place) == 4 and cube_ok(*place) and tuple(place[:3]) != cube:
                found.setdefault(key, tuple(place))
        cx, cy, cz = cube

        def distance(key: object) -> tuple[int, str]:
            x, y, z = found[key][:3]
            return (x - cx) ** 2 + (y - cy) ** 2 + (z - cz) ** 2, repr(key)

        order = sorted(found, key=distance)
        return {key: found[key] for key in order[:MAX_CUBES]}

    def _cube_lines(self, wanted: dict[object, tuple[int, ...]]) -> list[str]:
        for key in [k for k in self._ids if k not in wanted]:
            del self._ids[key]
        taken = set(self._ids.values())
        free = iter(i for i in range(MAX_CUBES) if i not in taken)
        for key in wanted:
            if key not in self._ids:
                self._ids[key] = next(free)
        now = set(self._ids.values())
        lines = [f"nocube {i}" for i in sorted(self._held - now)]
        self._held = now
        for key, place in wanted.items():
            ident = self._ids[key]
            if self._sent.get(ident) != place:
                lines.append(f"cube {ident} " + " ".join(str(v) for v in place))
                self._sent[ident] = place  # type: ignore[assignment]
        for ident in [i for i in self._sent if i not in now]:
            del self._sent[ident]
        return lines


def _axis(c: float, side: int, torus: bool, old: int | None, ring: bool = False) -> int:
    """Where the window starts on one axis: the old place while the camera has ``MARGIN``
    squares of window on both sides (or the field has no more there), else centred on it.

    The reach of a look is ``scope._FAR`` = 22 squares; the window is 48 wide, so the camera may
    stand between 22 and 26 squares from the west edge, and is put at 24 when it leaves that.

    With ``ring`` the window may reach one square beyond the field on each side (the squares of
    its rim), and a field of at most ``GRID - 2`` squares lies in the middle of it.
    """
    first, last = (-1, side + 1 - GRID) if ring else (0, side - GRID)  # the window's start
    if not torus and (side <= GRID if not ring else last < first):
        return (first + last) // 2 if ring else 0
    if old is not None:
        rel = c - old
        low = rel >= MARGIN or (not torus and old <= first)
        high = GRID - rel >= MARGIN or (not torus and old >= last)
        if low and high:
            return old
    centred = math.floor(c) - GRID // 2
    return centred if torus else min(max(centred, first), last)


def _origin_line(sight: Sight, origin: tuple[int, int]) -> str:
    """``origin``: the world place of the window's square 0, 0 (it sets what a square looks like).

    World x is the field's x; world y points north, so it is the field's y negated (the window's
    row 0 is the field row ``origin y + GRID - 1``). On a torus the place is taken modulo the
    side, so that a square keeps its world place however often the camera went around.
    """
    x, y = origin[0], -(origin[1] + GRID - 1)
    if sight.torus:
        x, y = x % sight.side, y % sight.side - sight.side
    return f"origin {x} {y}"


def _rim(side: int, x: int, y: int) -> str | None:
    """The row character of a square of the field's rim, or None for any other square.

    The rim is the ring of squares at index -1 and ``side`` around the field (corners included).
    A wall has ``_BUNKS`` bunks at ``i * spacing + spacing // 2`` with ``spacing = side // 16``
    (none when that is 0) and a shaft on the positions 1 and 2 from its start; a shaft beats a
    bunk, and the square right beside a shaft is plain wall even where the server has a bunk.
    A position counts along the field's x on the north (y = -1) and south (y = side) walls and
    along its y on the west (x = -1) and east (x = side) walls. The program's ``shaftlo`` is
    the square with the lower program coordinate along the wall (x east, y north); the field's y
    points south, so on the east and west walls that is position 2, on the others position 1.
    """
    if not (-1 <= x <= side and -1 <= y <= side):
        return None
    if 0 <= x < side and 0 <= y < side:
        return None
    along = x if y in (-1, side) and 0 <= x < side else y if 0 <= y < side else None
    if along is None:
        return "R"  # a corner
    low, high = _SHAFT
    if along in _SHAFT:
        flipped = x in (-1, side)  # the field's y runs against the program's
        return "P" if along == (high if flipped else low) else "Q"
    if along in (low - 1, high + 1):
        return "R"  # no bunk right beside a shaft: the two would open into each other
    spacing = side // _BUNKS
    if spacing and along % spacing == spacing // 2 and along // spacing < _BUNKS:
        return "K"
    return "R"


def _rows(
    sight: Sight,
    origin: tuple[int, int],
    own: bool = False,
    ring: bool = False,
    words: frozenset[str] = frozenset(),
) -> list[str]:
    """The window's rows, south (program y 0) first, each 48 characters west to east.

    With ``ring`` the squares of the field's rim that lie in the window are drawn (not on a
    torus, which has no edge); no square of the field is ever replaced by one.
    """
    ox, oy = origin
    chars = dict(_CHARS_OWN if own else _CHARS)
    for word, extra in _CHARS_WORD.items():
        if word in words:
            chars.update(extra)
    at = sight.shown or sight.at  # what is drawn; a sight that knows no more says what stands
    rim = ring and not sight.torus

    def char(x: int, y: int) -> str:
        found = _rim(sight.side, x, y) if rim else None
        return found or chars.get(at(x, y), ".")

    return ["".join(char(ox + px, oy + GRID - 1 - py) for px in range(GRID)) for py in range(GRID)]


def _all_rows(rows: list[str]) -> list[str]:
    return [f"row {py} {text}" for py, text in enumerate(rows)]


def _changed_rows(old: list[str], new: list[str]) -> list[str]:
    """``cell`` lines for a few changed squares of a row, one ``row`` line for more than four:
    a ``cell`` line is about 14 bytes, a ``row`` line 56."""
    lines = []
    for py, (before, now) in enumerate(zip(old, new, strict=True)):
        if before == now:
            continue
        diff = [px for px in range(GRID) if before[px] != now[px]]
        if len(diff) > _ROW_ABOVE:
            lines.append(f"row {py} {now}")
        else:
            lines += [f"cell {px} {py} {_NAMES[now[px]]}" for px in diff]
    return lines


def _place(sight: Sight, origin: tuple[int, int], x: float, y: float) -> tuple[float, float] | None:
    """A field place as the program's window place, or None when it lies outside the window."""
    if not (math.isfinite(x) and math.isfinite(y)):
        return None
    if sight.torus:  # the nearest copy of the thing to the camera
        n = sight.side
        x = sight.x + (x - sight.x + n / 2) % n - n / 2
        y = sight.y + (y - sight.y + n / 2) % n - n / 2
    px, py = x - origin[0], GRID - (y - origin[1])
    return (px, py) if 0.0 <= px < GRID and 0.0 <= py < GRID else None


def _grounded(line: str) -> str:
    """The shaft line that sets the floor of ``line``'s shaft back on the ground."""
    _, px, py, _ = line.split()
    return f"shaft {px} {py} 0"


def _units(metres: float, least: int, most: int) -> int:
    """A height in metres as the program's whole units, within its limits."""
    return min(max(round(metres * _UNITS_M), least), most)


def _cam(sight: Sight, origin: tuple[int, int], fall: bool = False) -> str:
    px, py = sight.x - origin[0], GRID - (sight.y - origin[1])
    text = f"{_num(px, _POS_MOST)} {_num(py, _POS_MOST)} {_angle(sight.angle)}"
    if fall and sight.feet is not None and math.isfinite(sight.feet):
        text += f" {_units(sight.feet, -_FALL_CAM, _FALL_CAM)}"
    return text


# --- the first-person HUD (cos20 #799) ----------------------------------------------------------

_HUD_MOST = 40  # characters of a HUD text, the program's limit
_SAY_EVERY = 1.0  # seconds between two sentences
_HOLD = 1.5  # seconds a sentence about a moment (a hit, a shot) stays a candidate
_NAME_MOST = 16
_NAME_KEEP = re.compile(r"[^A-Za-z0-9-]")
_ASCII_KEEP = re.compile(r"[^\x20-\x7e]")
_TEXT_KEEP = re.compile(r"[^\x20-\x7e\u00b7\u2014]")  # printable ASCII, ``·`` and ``—``
_PLAIN = str.maketrans({"\u00b7": "-", "\u2014": "-"})  # what a program without ``hudtext`` gets
_HEX6 = re.compile(r"^#[0-9a-fA-F]{6}$")
_ROWS = (4, 200)  # the lines of the area the program takes
_LOOT_NEAR = 4.0  # cells: loot nearer than this is "on the ground"
_AIM_ARC = 0.35  # radians: how far off a body's aim may be to count as "at" a thing
_CLOSER = 0.05  # cells a thing must come nearer between two updates to be "coming closer"
_Said = tuple[object, int, str]  # (situation key, rank: the plan's order with the fall first, text)


def hud_text(text: str, utf8: bool = True) -> str:
    """A HUD text as the program takes it: printable ASCII plus ``·`` and ``—``, at most 40
    characters. ``utf8`` False (a program without ``hudtext``): the two become ``-``."""
    if utf8:
        return _TEXT_KEEP.sub("", text)[:_HUD_MOST]
    return _ASCII_KEEP.sub("", text.translate(_PLAIN))[:_HUD_MOST]


def _who(thing: SightThing | None) -> str:
    """``Name`` (letters, digits, hyphen, 16 at most), else ``A marauder`` / ``A monster``."""
    name = _NAME_KEEP.sub("", thing.name)[:_NAME_MOST] if thing is not None else ""
    if name:
        return name
    return "A monster" if thing is not None and thing.kind == "monster" else "A marauder"


class Hud:
    """The four HUD lines of one program: what changed since the last update, rate-limited."""

    def __init__(self, clock: Callable[[], float] = time.monotonic, utf8: bool = False) -> None:
        self._clock = clock
        self._utf8 = utf8  # the program has ``hudtext``: ``·``/``—`` as they are, rows, colours
        self.activity: str | None = None  # what the running mission says (``siege · on the way``)
        # the camera follows the own Marauder (a stranger's mission is unknown)
        self.own: bool = True
        self.rows: int | None = None  # lines of the view's area in the terminal, once known
        self.colours: tuple[str, str] | None = None  # (text, fill) as ``rrggbb``, once known
        self._told: dict[str, str] = {}  # element -> text last sent
        self._known: dict[object, float] | None = None  # key -> distance to me, update before
        self._hero: tuple[int, float | None] | None = None  # (shot, hp) of me, update before
        self._shots: dict[object, int] = {}
        self._held: dict[object, tuple[int, str, float]] = {}  # key -> (rank, sentence, until)
        self._last_key: object = None
        self._last_at = -_SAY_EVERY
        self._hits = 0

    def reset(self) -> None:
        """Lines were lost: say the standing lines anew (the sentence is of the moment)."""
        self._told = {}

    def lines(self, sight: Sight) -> list[str]:
        out = []
        hero = sight.hero
        for element, text in (("do", self._do(hero)), ("where", self._where(sight))):
            text = hud_text(text, self._utf8)
            if self._told.get(element, "") != text:
                self._told[element] = text
                out.append(f"hud {element} {text}".rstrip())
        if self._utf8:
            out += self._look()
        said = self._say(sight)
        if said is not None:
            out.append(f"hud say {hud_text(said, self._utf8)}".rstrip())
        return out

    def _look(self) -> list[str]:
        """``hud rows`` and ``hud colours``, each only when it changed."""
        out = []
        rows = self.rows
        if (
            rows is not None
            and _ROWS[0] <= rows <= _ROWS[1]
            and self._told.get("rows") != str(rows)
        ):
            self._told["rows"] = str(rows)
            out.append(f"hud rows {rows}")
        if self.colours is not None:
            text = " ".join(self.colours)
            if self._told.get("colours") != text:
                self._told["colours"] = text
                out.append(f"hud colours {text}")
        return out

    def _do(self, hero: SightThing | None) -> str:
        if hero is None:
            return ""
        if hero.kind == "corpse":
            return "down"
        if hero.z is not None:
            return "falling"
        if not self.own:
            return ""  # a stranger: nothing is claimed beyond what the picture shows
        return self.activity or "resting in the berth"

    @staticmethod
    def _where(sight: Sight) -> str:
        world = sight.world
        if world is None:
            return ""
        text = f"level {world.level}"
        if world.cube is not None:
            text += " \u00b7 cube {} {} {}".format(*world.cube)
        return text

    def _say(self, sight: Sight) -> str | None:
        """The sentence to send now, or ``None``."""
        now = self._clock()
        hero = sight.hero
        if hero is None:
            return None
        for key, rank, text in self._situations(sight, hero):
            self._held[key] = (rank, text, now + _HOLD)
        self._held = {k: v for k, v in self._held.items() if v[2] > now}
        if not self._held:
            self._last_key = None
            return None
        key = min(self._held, key=lambda k: (self._held[k][0], repr(k)))
        if key == self._last_key or now - self._last_at < _SAY_EVERY:
            return None
        self._last_key, self._last_at = key, now
        return self._held[key][1]

    def _situations(self, sight: Sight, hero: SightThing) -> list[_Said]:
        """What is the case in this update, from the one before; ranks as the plan's list."""
        me = hero.key
        found: list[_Said] = []
        others = [t for t in sight.things if t.kind in ("marauder", "monster") and t.key != me]
        by_key = {t.key: t for t in others}
        near = {t.key: math.hypot(t.x - sight.x, t.y - sight.y) for t in others}
        old_near, old_shots, old_hero = self._known, self._shots, self._hero
        self._known, self._shots = near, {t.key: t.shot for t in others}
        self._hero = (hero.shot, hero.hp)

        def rose(t: SightThing) -> bool:
            return t.key in old_shots and t.shot > old_shots[t.key]

        if hero.z is not None:
            found.append(("fall", 0, "The floor is gone. I fall."))
        if (
            old_hero is not None
            and hero.hp is not None
            and old_hero[1] is not None
            and hero.hp < old_hero[1]
        ):
            self._hits += 1
            found.append((("hit", self._hits), 1, "I am hit."))
        chasers = [t for t in others if t.ziel == me]
        for t in chasers:
            if rose(t):
                found.append((("attacks", t.key), 2, f"{_who(t)} attacks me."))
        if hero.flee:
            found.append(("run", 3, "I run."))
        if old_hero is not None and hero.shot > old_hero[0]:
            aim = hero.aim if hero.aim is not None else hero.angle
            for t in chasers:
                off = math.atan2(t.y - sight.y, t.x - sight.x) - aim
                if abs((off + math.pi) % (2 * math.pi) - math.pi) < _AIM_ARC:
                    found.append(("back", 4, "I fight back."))
                    break
        for t in others:
            target = by_key.get(t.ziel) if t.ziel is not None else None
            if target is None or not rose(t) or t.kind == target.kind == "monster":
                continue
            key = ("fights", t.key, target.key)
            if "monster" in (t.kind, target.kind):
                human = target if t.kind == "monster" else t
                found.append((key, 5, f"{_who(human)} fights a monster."))
            else:
                found.append((key, 5, f"{_who(t)} fights {_who(target)}."))
        for t in chasers:
            if t.kind == "monster":
                found.append((("seen", t.key), 6, "A monster has seen me."))
            else:
                found.append((("coming", t.key), 7, f"{_who(t)} is coming for me."))
        if old_near is not None:
            for t in others:
                old = old_near.get(t.key)
                if t.ziel == me:
                    continue
                if old is None and t.kind == "monster":
                    found.append((("ahead", t.key), 6, "A monster ahead. It has not seen me."))
                elif old is not None and near[t.key] < old - _CLOSER:
                    found.append((("closer", t.key), 7, f"{_who(t)} is coming closer."))
        if any(
            t.kind == "loot" and math.hypot(t.x - sight.x, t.y - sight.y) <= _LOOT_NEAR
            for t in sight.things
        ):
            found.append(("loot", 9, "Loot on the ground."))
        return found


# --- the process --------------------------------------------------------------------------------


def _line_bytes(line: str) -> bytes:
    """A line as UTF-8, at most ``_LINE_MOST`` bytes, cut so that no character is split."""
    return line.encode("utf-8")[:_LINE_MOST].decode("utf-8", "ignore").encode("utf-8")


def _chunks(lines: Sequence[str]) -> Iterator[bytes]:
    """The lines as pieces of whole lines, each up to ``PIPE_BUF`` bytes."""
    piece = b""
    for line in lines:
        data = _line_bytes(line) + b"\n"
        if piece and len(piece) + len(data) > _PIPE_BUF:
            yield piece
            piece = b""
        piece += data
    if piece:
        yield piece


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _zone() -> ZoneInfo | None:
    """The zone the user chose in ``COSMERGON_POV_TZ``, else Berlin, else None.

    Never the system's zone and never a guess from the place: only an explicit choice.
    """
    for name in (os.environ.get("COSMERGON_POV_TZ", ""), _TZ_DEFAULT):
        try:
            if name:
                return ZoneInfo(name)
        except (KeyError, ValueError, OSError):  # not found (a KeyError), no data, bad key
            continue
    return None


def parse_place(value: object) -> tuple[float, float] | None:
    """A place from a name of the small list (``hamburg``, ``new-york``, ...) or ``"lat,lon"``
    in degrees (lat -90..90, lon -180..180); None when it is neither."""
    if not isinstance(value, str) or len(value) > 64:
        return None
    text = value.strip().lower()
    if text in _PLACES:
        return _PLACES[text]
    found = _COORDS.fullmatch(text)
    if found is None:
        return None
    lat, lon = float(found.group(1)), float(found.group(2))
    return (lat, lon) if -90 <= lat <= 90 and -180 <= lon <= 180 else None


def _degrees(value: float) -> str:
    """At most four decimals, no trailing zeros, never ``-0``."""
    text = f"{round(value, 4):.4f}".rstrip("0").rstrip(".")
    return "0" if text in ("-0", "") else text


def choose_place() -> tuple[tuple[float, float], str | None]:
    """The place the user chose and a message when the choice is not usable.

    ``COSMERGON_POV_PLACE`` first, then ``[pov] standort`` of config.toml, else Hamburg. A value
    that is neither a known name nor ``lat,lon`` gives Hamburg and a message; it never raises.
    """
    raw: object = os.environ.get("COSMERGON_POV_PLACE", "")
    if not raw:
        try:
            from cosmergon_agent import config

            raw = config.pov_place()
        except Exception:  # noqa: BLE001  # nosec B110 - a broken config means the default
            raw = None
    if raw in (None, ""):
        return _PLACES[PLACE_DEFAULT], None
    found = parse_place(raw)
    if found is not None:
        return found, None
    names = ", ".join(sorted(_PLACES))
    note = (
        f"3D view: place {str(raw)[:40]!r} is not usable; use 'lat,lon' in degrees "
        f"(e.g. 53.5511,9.9937) or one of: {names}. Using {PLACE_DEFAULT}."
    )
    return _PLACES[PLACE_DEFAULT], note


class Moment:
    """The real time and place for the program: ``clock`` at the start and once a minute,
    ``place`` once. The wall clock and the monotonic clock are two sources that tests replace;
    only a program that names ``clock`` is told."""

    def __init__(
        self,
        place: tuple[float, float] | None = None,
        wall: Callable[[], float] = time.time,
        mono: Callable[[], float] = time.monotonic,
    ) -> None:
        self._place = place if place is not None else _PLACES[PLACE_DEFAULT]
        self._wall = wall
        self._mono = mono
        self._last: float | None = None
        self._placed = False

    def forget(self) -> None:
        """Lines were lost: the next ``lines`` says everything again."""
        self._last, self._placed = None, False

    def lines(self, caps: frozenset[str]) -> list[str]:
        if "clock" not in caps:
            return []
        out: list[str] = []
        try:
            now = self._mono()
            if self._last is None or now - self._last >= _CLOCK_EVERY_S:
                seconds = int(self._wall())
                if 0 <= seconds <= _UNIX_MOST:
                    out.append(f"clock {seconds}")
                self._last = now
            if not self._placed:
                out.append(f"place {_degrees(self._place[0])} {_degrees(self._place[1])}")
                self._placed = True
        except (OSError, ValueError, OverflowError):  # a clock that fails sends nothing
            return out
        return out


class Sky:
    """The time of day and the cloud clock for the program: ``daytime`` once a minute,
    ``clouds`` once (at the start), both from one clock that tests may replace."""

    def __init__(self, clock: Callable[[], datetime] = _utc_now) -> None:
        self._clock = clock
        self._zone = _zone()
        self._minute: int | None = None
        self._clouds = False

    def forget(self) -> None:
        """Lines were lost: the next ``lines`` says everything again."""
        self._minute, self._clouds = None, False

    def lines(self, caps: frozenset[str]) -> list[str]:
        """``clouds`` the first time, ``daytime`` when the minute is not the one sent last."""
        out = []
        try:
            now = self._clock().astimezone(timezone.utc)
            if "clouds" in caps and not self._clouds:
                out.append(f"clouds {now.hour * 3600 + now.minute * 60 + now.second}")
                self._clouds = True
            minute = _NOON if self._zone is None else self._local_minute(now)
            if "daytime" in caps and minute != self._minute:
                out.append(f"daytime {minute}")
                self._minute = minute
        except (OSError, ValueError, OverflowError):  # a clock that fails sends nothing
            return out
        return out

    def _local_minute(self, now: datetime) -> int:
        local = now.astimezone(self._zone)
        return local.hour * 60 + local.minute


def _environment() -> dict[str, str]:
    """What a window program needs of the environment; the dashboard's may hold secrets."""
    env = {key: os.environ[key] for key in _ENV_KEYS if key in os.environ}
    env["PATH"] = _PATH
    return env


class Bridge:
    """The program as a child process, written to without ever waiting for it.

    The pipe is non-blocking. A write of up to ``PIPE_BUF`` bytes is whole or fails with EAGAIN,
    so a line is never cut. When the pipe is full the rest of the text is dropped, ``dropped``
    is set, and the next ``push`` sends the whole window anew. A broken pipe or an exited
    program ends the bridge for good: ``alive`` is False and nothing restarts it.
    """

    def __init__(
        self,
        path: Path,
        clock: Callable[[], datetime] = _utc_now,
        *,
        wall: Callable[[], float] = time.time,
        mono: Callable[[], float] = time.monotonic,
        place: tuple[float, float] | None = None,
    ) -> None:
        self.path = path
        self.caps = capabilities(path)  # fixed for the life of the bridge
        self.window = Window(self.caps)
        self.sky = Sky(clock)
        self.notice: str | None = None  # why the chosen place was not taken, for the caller
        if place is None:
            place, self.notice = choose_place()
            if self.notice:
                logging.getLogger(__name__).warning(self.notice)
        self.moment = Moment(place, wall, mono)
        self.dropped = False
        self._proc: subprocess.Popen[bytes] | None = None
        self._owes_newline = False
        self._ended = False

    def start(self) -> bool:
        """Start the program; False (and the bridge is over) when that is not possible."""
        try:
            self._proc = subprocess.Popen(  # noqa: S603  # nosec B603 - no shell, path from program_path
                self._argv(),
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                start_new_session=False,
                env=_environment(),
                bufsize=0,
            )
            if self._proc.stdin is None:
                raise OSError("no pipe")
            os.set_blocking(self._proc.stdin.fileno(), False)
        except (OSError, ValueError):
            self._ended = True
            self.close()
            return False
        return True

    def _argv(self) -> list[str]:
        theme = theme_path(self.path)
        argv = [str(self.path), "-pov-control"]
        return argv if theme is None else [*argv, "-pov-theme", str(theme)]

    def alive(self) -> bool:
        """Whether the program runs and its pipe stands."""
        proc = self._proc
        if proc is None or self._ended:
            return False
        if proc.poll() is not None:
            self._ended = True
        return not self._ended

    def set_activity(self, do: str | None, own: bool = True) -> None:
        """What the followed body does, for ``hud do`` (``None``: no mission).

        ``own``: the camera follows the own Marauder. For a stranger only what the picture shows
        (``down``, ``falling``) is said, never ``resting in the berth``.
        """
        hud = self.window.hud
        hud.activity = do or None
        hud.own = own

    def set_look(self, rows: int | None, colours: tuple[str, str] | None) -> None:
        """The lines of the view's area and the colours (``#rrggbb``: text, fill) for the HUD;
        only a program with ``hudtext`` is told. ``colours`` is dropped unless both are hex."""
        hud = self.window.hud
        hud.rows = rows
        ok = colours is not None and all(_HEX6.match(c) for c in colours)
        hud.colours = (colours[0][1:].lower(), colours[1][1:].lower()) if colours and ok else None

    def push(self, sight: Sight | None) -> None:
        """Send what changed since the last push (everything after a drop)."""
        if not self.alive():
            return
        if self.dropped:
            self.window.reset()
            self.sky.forget()
            self.moment.forget()
            self.dropped = False
        if sight is None:
            return
        self.send(
            self.moment.lines(self.caps) + self.sky.lines(self.caps) + self.window.update(sight)
        )

    def send(self, lines: Sequence[str]) -> bool:
        """Write the lines; False when some were dropped or the program is gone. Never raises."""
        proc = self._proc
        if proc is None or proc.stdin is None or not self.alive():
            return False
        fd = proc.stdin.fileno()
        try:
            if self._owes_newline:  # a short write cut a line: end it before anything else
                os.write(fd, b"\n")
                self._owes_newline = False
            for piece in _chunks(lines):
                done = os.write(fd, piece)
                if done != len(piece):  # not expected for up to PIPE_BUF bytes
                    self._owes_newline = True
                    raise BlockingIOError
        except BlockingIOError:
            self.dropped = True
            return False
        except (OSError, ValueError):  # broken pipe, closed file
            self._ended = True
            return False
        return True

    def close(self) -> None:
        """``quit``, close the pipe, wait a moment, then terminate, then kill. Never raises."""
        proc, self._ended = self._proc, True
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                self._farewell(proc.stdin.fileno())
                proc.stdin.close()
        except (OSError, ValueError):
            pass
        for action, wait in ((None, 0.5), (proc.terminate, 0.3), (proc.kill, 0.2)):
            if _ended_within(proc, action, wait):
                return

    @staticmethod
    def _farewell(fd: int) -> None:
        try:
            os.write(fd, b"quit\n")
        except OSError:
            pass


def _ended_within(proc: subprocess.Popen[bytes], action: object, seconds: float) -> bool:
    """Do ``action`` (if any), then wait up to ``seconds`` for the end of the process."""
    try:
        if callable(action):
            action()
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                return True
            time.sleep(0.01)
        return proc.poll() is not None
    except Exception:  # never into the dashboard
        return False
