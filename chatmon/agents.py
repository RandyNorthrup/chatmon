"""Connecting Chatmon to AI coding agents, so your chatmon reacts while they work.

Each agent has its own way of running a command when something happens.
Connecting writes Chatmon's `notify` command into that agent's own settings;
disconnecting takes it out again. Every change is something you ask for, is
made after a backup of the file it changes (readable by you alone; the last few
are kept), and only ever touches entries that run chatmon (or penguin-companion,
its old name). Run as an administrator or root (an uninstall for everyone),
Chatmon only edits files: it never starts an agent's own command line, which is
found in folders you can write to.

Hooks connected under the old name are moved over when Chatmon runs: the
penguin-companion command is gone, and `migrate()` swaps each agent's old hooks
for chatmon's, which the app does for every agent when it starts.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import tomllib
from pathlib import Path
from typing import ClassVar

from . import paths
from .i18n import N_, _, ngettext

# A log names files and agents, and says what went wrong: never what a settings file holds (they can hold tokens).
logger = logging.getLogger(__name__)

MARK = "chatmon"  # every command we add contains this; it's how we find ours again
LEGACY_MARK = "penguin-companion"  # what the commands contained before the rename

_SOURCE_LABELS = {"claude": "Claude", "codex": "Codex", "gemini": "Gemini", "grok": "Grok", "copilot": "Copilot", "agent": N_("Your agent")}


def source_label(source: str) -> str:
    """A hook's source as a short display name; connection labels may include more, such as "Claude Code"."""
    known = _SOURCE_LABELS.get(source.lower())
    return _(known) if known is not None else source[:1].upper() + source[1:]


def _runs(name: str) -> re.Pattern:
    """`name notify`, the command we add: the program on its own (any folder, quotes, .exe, or run as
    `python -m name`), then notify. Never a word that merely contains it, like chatmonitor."""
    module = name.replace("-", "_")
    # A space, or the next item of a list or a quoted command line: "chatmon", "notify" / 'chatmon.exe' 'notify'.
    between = r"""["']?(?:\s*,\s*|\s+)["']?"""
    # .exe in any case: Windows finds chatmon.EXE, in PATHEXT's capitals.
    return re.compile(rf"""(?:^|[\s/\\"'=])(?:{re.escape(name)}|{re.escape(module)})(?i:\.exe|\.py)?{between}notify(?:\s|$|["',\]])""")


_OURS = _runs(MARK)
_LEGACY = _runs(LEGACY_MARK)


def is_ours(text: str) -> bool:
    return bool(_OURS.search(text) or _LEGACY.search(text))


def is_legacy(text: str) -> bool:
    """A command added under the old name, still to be swapped for chatmon's."""
    return bool(_LEGACY.search(text)) and not _OURS.search(text)


class AgentError(Exception):
    pass


def hook_program() -> list[str]:
    """How a hook runs Chatmon. On Windows, by name when it's on your PATH: agents run hooks there through
    PowerShell, cmd or Git Bash, and a full path doesn't get through all three (bash drops its backslashes,
    PowerShell won't run a quoted one), where the name does, as in the Claude Code plugin."""
    if sys.platform == "win32" and shutil.which(paths.APP):
        return [paths.APP]
    return paths.command_line()


def notify_argv(event: str, source: str, stdin: bool = True) -> list[str]:
    return hook_program() + ["notify", event, "--source", source] + (["--stdin"] if stdin else [])


def shell_line(argv: list[str]) -> str:
    return subprocess.list2cmdline(argv) if sys.platform == "win32" else shlex.join(argv)


BACKUPS_KEPT = 5  # per file: the newest, older ones removed


def backup(path: Path) -> Path | None:
    """A copy of `path`, beside it, before Chatmon changes it. Readable by you alone whatever the original's
    permissions (these files can hold tokens), always a new file (O_EXCL: never written through anything already
    at its name), and only the newest BACKUPS_KEPT of a file's are kept."""
    if not path.exists():
        return None
    data = path.read_bytes()
    stamp = f"{path.name}.chatmon-backup-{time.strftime('%Y%m%d-%H%M%S')}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    n = 1
    while True:
        copy = path.with_name(stamp if n == 1 else f"{stamp}-{n}")  # two in one second: -2, -3...
        try:
            fd = os.open(copy, flags, 0o600)
        except FileExistsError:
            n += 1
            continue
        break
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
    except BaseException:
        copy.unlink(missing_ok=True)
        raise
    _prune_backups(path)
    return copy


def _prune_backups(path: Path) -> None:
    prefix = f"{path.name}.chatmon-backup-"
    found = [
        (item.stat().st_mtime_ns, len(item.name), item.name, item)
        for item in path.parent.iterdir()
        if item.name.startswith(prefix) and item.is_file() and not item.is_symlink()
    ]
    for *_order, item in sorted(found)[:-BACKUPS_KEPT]:
        item.unlink(missing_ok=True)


def elevated() -> bool:
    """Running with an administrator's rights (Windows: an elevated token) or as root. An agent's command line
    is found on your PATH and in folders you can write to, so an elevated Chatmon never starts one: it would run
    as an administrator whatever had been put there. If it can't tell, it counts as elevated."""
    if sys.platform != "win32":
        return os.geteuid() == 0
    import ctypes
    import ctypes.wintypes

    wintypes = ctypes.wintypes

    token_query, token_elevation = 0x0008, 20  # TOKEN_QUERY; TokenElevation, a TOKEN_INFORMATION_CLASS
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi32.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), token_query, ctypes.byref(token)):
        return True
    try:
        value, size = wintypes.DWORD(), wintypes.DWORD()
        if not advapi32.GetTokenInformation(token, token_elevation, ctypes.byref(value), ctypes.sizeof(value), ctypes.byref(size)):
            return True
        return bool(value.value)
    finally:
        kernel32.CloseHandle(token)


def write_atomic(path: Path, text: str, encoding: str = "utf-8") -> None:
    """Replace `path` with `text` all at once. The new copy is made with the old one's permissions from the
    start (a new file: readable by you alone), never briefly open to others: these files can hold tokens."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".chatmon-tmp")
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(fd, "w", encoding=encoding) as fh:
            fh.write(text)
        os.chmod(tmp, mode)  # O_CREAT's mode passes through the umask
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def load_json(path: Path) -> dict:
    """A settings file's contents; refuses (rather than overwrites) anything that isn't a JSON object."""
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
    except ValueError as exc:
        raise AgentError(_("{file} isn't valid JSON ({error}); not touching it.").format(file=path, error=exc)) from None
    if not isinstance(data, dict):
        raise AgentError(_("{file} isn't a JSON object; not touching it.").format(file=path))
    return data


def _changed(connected: bool, agent: str, file: Path | str, saved: Path | None) -> str:
    """What connecting or disconnecting an agent did to its settings file, and where the backup went."""
    if connected:
        text = _("Connected {agent}: {file} (backup: {backup})") if saved else _("Connected {agent}: {file}")
    else:
        text = _("Disconnected {agent}: {file} (backup: {backup})") if saved else _("Disconnected {agent}: {file}")
    return text.format(agent=agent, file=file, backup=saved)


def _not_connected(agent: str) -> str:
    return _("{agent} wasn't connected.").format(agent=agent)


# An agent's status() as words to show: the states themselves are kept as they are (the app compares them).
STATUS_WORDS = {"connected": N_("connected"), "found": N_("found"), "not found": N_("not found"), "installed but off": N_("installed but off")}


def status_words(state: str) -> str:
    """An agent's status ("connected", "found", "not found", "installed but off") in the person's language."""
    return _(STATUS_WORDS[state]) if state in STATUS_WORDS else state


def _home_env(var: str, default: Path) -> Path:
    value = os.environ.get(var)
    return Path(value).expanduser() if value else default


class Agent:
    name = ""
    label = ""
    command = ""  # its command-line program, if it has one

    def config_path(self) -> Path | None:
        return None

    def program(self) -> str | None:
        """Its command line, where it's found."""
        return paths.which(self.command) if self.command else None

    def detected(self) -> bool:
        path = self.config_path()
        return bool(self.program()) or bool(path and path.parent.exists())

    def connected(self) -> bool:
        raise NotImplementedError

    def status(self) -> str:
        if self.connected():
            return "connected"
        return "found" if self.detected() else "not found"

    def connect(self) -> str:
        raise NotImplementedError

    def disconnect(self) -> str:
        raise NotImplementedError

    def manual(self) -> str:
        raise NotImplementedError

    def legacy(self) -> bool:
        """Connected under the old name, penguin-companion."""
        return False

    def migrate(self) -> str:
        """Swap hooks connected under the old name for chatmon's; nothing if there are none."""
        return self.connect() if self.legacy() else ""


class JsonHooks(Agent):
    """Agents whose settings file has Claude Code's shape:
    {"hooks": {"Event": [{"matcher": ..., "hooks": [{"type": "command", "command": "..."}]}]}}"""

    events: ClassVar[dict[str, str]] = {}  # the agent's event name: ours
    matchers: ClassVar[dict[str, str]] = {}  # the agent's event name: which of its kind to catch

    def config_path(self) -> Path:  # each agent's own
        raise NotImplementedError

    def _load(self) -> dict:
        return load_json(self.config_path())

    def hook(self, ours: str) -> dict:
        return {"type": "command", "command": shell_line(notify_argv(ours, self.name))}

    def _entry(self, event: str, ours: str) -> dict:
        group = {"hooks": [self.hook(ours)]}
        return {"matcher": self.matchers[event], **group} if event in self.matchers else group

    @staticmethod
    def _is_ours(group) -> bool:
        return isinstance(group, dict) and any(is_ours(str(h.get("command", ""))) for h in group.get("hooks", []) if isinstance(h, dict))

    def _groups(self) -> list:
        try:
            hooks = self._load().get("hooks") or {}
        except AgentError as exc:
            logger.debug("couldn't read %s's hooks: %s", self.label, exc)
            return []
        return [g for event in self.events for g in hooks.get(event) or []] if isinstance(hooks, dict) else []

    def connected(self) -> bool:
        return any(self._is_ours(g) for g in self._groups())

    def legacy(self) -> bool:
        return any(self._is_ours(g) and is_legacy(json.dumps(g)) for g in self._groups())

    def connect(self) -> str:
        data = self._load()
        hooks = data.setdefault("hooks", {})
        if not isinstance(hooks, dict):
            raise AgentError(_('"hooks" in {file} isn\'t an object; not touching it.').format(file=self.config_path()))
        for event, ours in self.events.items():
            groups = [g for g in (hooks.get(event) or []) if not self._is_ours(g)]
            hooks[event] = [*groups, self._entry(event, ours)]
        saved = backup(self.config_path())
        write_atomic(self.config_path(), json.dumps(data, indent=2) + "\n")
        return _changed(True, self.label, self.config_path(), saved)

    def disconnect(self) -> str:
        data = self._load()
        hooks = data.get("hooks")
        if not isinstance(hooks, dict):
            return _not_connected(self.label)
        for event in list(hooks):
            if isinstance(hooks[event], list):
                kept = [g for g in hooks[event] if not self._is_ours(g)]
                if kept:
                    hooks[event] = kept
                else:
                    del hooks[event]
        if not hooks:
            del data["hooks"]
        saved = backup(self.config_path())
        write_atomic(self.config_path(), json.dumps(data, indent=2) + "\n")
        return _changed(False, self.label, self.config_path(), saved)

    def manual(self) -> str:
        snippet = {"hooks": {event: [self._entry(event, ours)] for event, ours in self.events.items()}}
        return _("Merge into {file}:\n{snippet}").format(file=self.config_path(), snippet=json.dumps(snippet, indent=2))


# No console window for a command-line tool run from the app: there's none of ours for it to share.
if sys.platform == "win32":
    _NO_WINDOW = subprocess.CREATE_NO_WINDOW
else:
    _NO_WINDOW = 0


def _run_json(argv: list[str], what: str) -> object:
    """Run another tool's command line and read its --json output."""
    program = shutil.which(argv[0])  # on Windows, also finds an npm install's claude.cmd, which running "claude" wouldn't
    if not program:
        raise AgentError(_("{program} isn't installed.").format(program=what))
    try:
        proc = subprocess.run(  # noqa: S603 - the agent's own listing command, found on PATH; no shell
            [program, *argv[1:]], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120, creationflags=_NO_WINDOW
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise AgentError(_("{command} failed: {error}").format(command=" ".join(argv[:3]), error=exc)) from None
    if proc.returncode != 0:
        raise AgentError(_("{command} failed: {error}").format(command=" ".join(argv[:3]), error=(proc.stderr or proc.stdout).strip()[-300:]))
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    for text in (proc.stdout, lines[-1] if lines else ""):
        try:
            return json.loads(text)
        except ValueError:
            continue
    return {}


def _agent_cli(argv: list[str], what: str) -> object:
    """An agent's own command line (Claude Code's, Muse Code's), run as you: never with an administrator's or
    root's rights (see elevated)."""
    if elevated():
        raise AgentError(
            _(
                "I don't start {agent}'s command line with administrator rights (it's found in folders you can write to). "
                "Run `chatmon hooks` as yourself to change {agent}."
            ).format(agent=what)
        )
    return _run_json(argv, what)


def _needs_on_path() -> None:
    if not shutil.which(paths.APP):
        raise AgentError(
            _(
                "{app} has to be on your PATH for agent plugins to find it. Install it with "
                "`pipx install git+https://github.com/RandyNorthrup/chatmon`, or link the launcher: ln -s <repo>/bin/{app} ~/.local/bin/"
            ).format(app=paths.APP)
        )


# Editors built on VS Code, each keeping its extensions in ~/<folder>/extensions.
EDITORS = (".vscode", ".vscode-insiders", ".vscode-oss", ".cursor", ".windsurf")
_CLAUDE_EXTENSION = re.compile(r"anthropic\.claude-code-(\d+(?:\.\d+)*)", re.I)


class ClaudeCode(Agent):
    """Claude Code gets Chatmon's hooks from a plugin, which Claude Code
    manages itself; editing its settings file under a running Claude Code
    can be undone the next time it saves."""

    name, label, command = "claude", "Claude Code", "claude"
    MARKETPLACE = "chatmon"
    PLUGIN = "chatmon@chatmon"
    LEGACY_MARKETPLACE = "penguin-companion"
    LEGACY_PLUGIN = "penguin-companion@penguin-companion"

    def config_path(self) -> Path:
        return _home_env("CLAUDE_CONFIG_DIR", Path.home() / ".claude") / "settings.json"

    def program(self) -> str | None:
        """Claude Code's command line: on your PATH, or where its own installers put it, or else inside its
        editor extension. Installed only as the extension (VS Code, Cursor, Windsurf...), Claude Code puts no
        `claude` on PATH, but the extension carries the whole command line with it, and the plugins that one
        installs are the extension's too: both read the same settings. The newest extension's, when an
        editor has kept older ones."""
        found = paths.which(self.command)
        if found:
            return found
        exe = "claude.exe" if sys.platform == "win32" else "claude"
        home = Path.home()
        for installed in (home / ".local" / "bin" / exe, home / ".claude" / "local" / exe):
            if installed.is_file():
                return str(installed)
        bundled = []
        for editor in EDITORS:
            try:
                folders = list((home / editor / "extensions").iterdir())
            except OSError:
                continue
            for folder in folders:
                version = _CLAUDE_EXTENSION.match(folder.name)
                binary = folder / "resources" / "native-binary" / exe
                if version and binary.is_file():
                    bundled.append((tuple(int(n) for n in version.group(1).split(".")), str(binary)))
        return max(bundled)[1] if bundled else None

    def _no_command_line(self) -> str:
        return _(
            "Claude Code's settings are here ({folder}), but not its command line, `claude`: "
            "it isn't on your PATH, nor in a VS Code, Cursor or Windsurf extension."
        ).format(folder=self.config_path().parent)

    def _claude(self, *args: str) -> object:
        program = self.program()
        if program is None:
            raise AgentError(self._no_command_line())
        return _agent_cli([program, *args], self.label)

    @staticmethod
    def packaged_marketplace() -> Path:
        """The marketplace and plugin as they ship, inside the installed package."""
        return Path(__file__).resolve().parent / "integrations" / "claude"

    @staticmethod
    def marketplace_dir() -> Path:
        """Where Claude Code reads the marketplace from: a copy in Chatmon's state folder. Claude Code
        drops a marketplace whose folder has gone, and its plugin with it, so it must not be the
        package's own folder, which an upgrade, a reinstall or a rename takes away."""
        return paths.state_dir() / "integrations" / "claude-marketplace"

    def _publish(self) -> Path:
        """Copy the marketplace as this version ships it to where Claude Code reads it."""
        folder = self.marketplace_dir()
        if folder.exists():
            shutil.rmtree(folder)
        shutil.copytree(self.packaged_marketplace(), folder)
        return folder

    def _plugins(self) -> list:
        found = self._claude("plugin", "list", "--json")
        return found if isinstance(found, list) else []

    def _mine(self, plugin: str | None = None) -> dict | None:
        """Our plugin as Claude Code lists it: chatmon's, else the one from before the rename."""
        found = {p.get("id"): p for p in self._plugins() if isinstance(p, dict)}
        if plugin is not None:
            return found.get(plugin)
        return found.get(self.PLUGIN) or found.get(self.LEGACY_PLUGIN)

    def connected(self) -> bool:
        if elevated():  # Claude Code's command line isn't asked: the marketplace Chatmon gave it says
            return self.marketplace_dir().exists()
        try:
            mine = self._mine()
        except AgentError as exc:
            logger.debug("couldn't ask %s for its plugins: %s", self.label, exc)
            return False
        return bool(mine and mine.get("enabled", True))

    def legacy(self) -> bool:
        try:
            return self._mine(self.LEGACY_PLUGIN) is not None
        except AgentError as exc:
            logger.debug("couldn't ask %s for its plugins: %s", self.label, exc)
            return False

    def migrate(self) -> str:
        if not self.legacy():
            return ""
        was_on = bool((self._mine(self.LEGACY_PLUGIN) or {}).get("enabled", True))
        if was_on:
            _needs_on_path()  # before anything is removed: the new plugin runs `chatmon` by name
        self._remove(self.LEGACY_PLUGIN, self.LEGACY_MARKETPLACE)
        if not was_on:  # it was switched off: leave it off, under the new name too
            return _("Removed Claude Code's {plugin} plugin (it was off)").format(plugin=self.LEGACY_PLUGIN)
        return self.connect()

    def _remove(self, plugin: str, marketplace: str) -> None:
        if self._mine(plugin) is not None:
            self._claude("plugin", "uninstall", plugin, "--scope", "user", "--json")
        try:
            self._claude("plugin", "marketplace", "remove", marketplace, "--json")
        except AgentError as exc:
            logger.debug("couldn't remove %s's %s marketplace: %s", self.label, marketplace, exc)

    def status(self) -> str:
        try:
            mine = self._mine()  # once: each look starts Claude Code's command line, a second or so
        except AgentError as exc:
            logger.debug("couldn't ask %s for its plugins: %s", self.label, exc)
            mine = None
        if mine:
            return "connected" if mine.get("enabled", True) else "installed but off"
        return "found" if self.detected() else "not found"

    def connect(self) -> str:
        _needs_on_path()
        folder = self._publish()
        if self.program() is None:  # Claude Code itself can still add it, from the copy just made
            raise AgentError(
                _("{problem} In Claude Code, run `/plugin marketplace add {folder}`, then `/plugin install {plugin}`.").format(
                    problem=self._no_command_line(), folder=folder, plugin=self.PLUGIN
                )
            )
        markets = self._claude("plugin", "marketplace", "list", "--json")
        names = {m.get("name") for m in markets} if isinstance(markets, list) else set()
        if self.MARKETPLACE not in names:
            self._claude("plugin", "marketplace", "add", str(folder), "--json")
        mine = self._mine(self.PLUGIN)
        if mine is None:
            self._claude("plugin", "install", self.PLUGIN, "--scope", "user", "--json")
        elif not mine.get("enabled", True):
            self._claude("plugin", "enable", self.PLUGIN, "--scope", "user", "--json")
        return _(
            "Connected Claude Code: the {plugin} plugin is installed and on. It takes effect in new "
            "Claude Code sessions; a session that's open now can switch it off again when it saves its "
            "settings, so connect again after closing those if `chatmon hooks` says it's off."
        ).format(plugin=self.PLUGIN)

    def disconnect(self) -> str:
        if elevated():
            # Files only: Claude Code drops a marketplace whose folder has gone, and its plugin with it.
            folder = self.marketplace_dir()
            if not folder.exists():
                return _not_connected(self.label)
            shutil.rmtree(folder)
            return _(
                "Disconnected Claude Code: removed the marketplace Chatmon gave it ({folder}), so it drops the "
                "{plugin} plugin when it next starts"
            ).format(folder=folder, plugin=self.PLUGIN)
        self._remove(self.PLUGIN, self.MARKETPLACE)
        if self.legacy():
            self._remove(self.LEGACY_PLUGIN, self.LEGACY_MARKETPLACE)
        return _("Disconnected Claude Code: uninstalled the {plugin} plugin").format(plugin=self.PLUGIN)

    def manual(self) -> str:
        return _(
            "In Claude Code, run:\n"
            "  /plugin install chatmon --marketplace RandyNorthrup/chatmon\n"
            "or from a terminal:\n"
            "  claude plugin marketplace add {marketplace}\n"
            "  claude plugin install {plugin}\n"
            "The plugin runs `{app} notify ...`, so {app} has to be on your PATH."
        ).format(marketplace=self.packaged_marketplace(), plugin=self.PLUGIN, app=paths.APP)


class Codex(Agent):
    """Codex runs one `notify` program, with a JSON summary, when a turn ends."""

    name, label, command = "codex", "Codex", "codex"
    _LINE = re.compile(r"^[ \t]*notify[ \t]*=.*$\n?", re.M)  # a whole line, its line break too

    def config_path(self) -> Path:
        return _home_env("CODEX_HOME", Path.home() / ".codex") / "config.toml"

    def _argv(self) -> list[str]:
        return notify_argv("done", self.name, stdin=False)

    def _text(self) -> str:
        path = self.config_path()
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def _parse(self, text: str) -> dict:
        try:
            return tomllib.loads(text)
        except tomllib.TOMLDecodeError as exc:
            raise AgentError(_("{file} isn't valid TOML ({error}); not touching it.").format(file=self.config_path(), error=exc)) from None

    def connected(self) -> bool:
        try:
            current = self._parse(self._text()).get("notify")
        except AgentError as exc:
            logger.debug("couldn't read %s's settings: %s", self.label, exc)
            return False
        return isinstance(current, list) and is_ours(" ".join(map(str, current)))

    def legacy(self) -> bool:
        try:
            current = self._parse(self._text()).get("notify")
        except AgentError as exc:
            logger.debug("couldn't read %s's settings: %s", self.label, exc)
            return False
        return isinstance(current, list) and is_legacy(" ".join(map(str, current)))

    @staticmethod
    def _others(parsed: dict) -> dict:
        return {key: value for key, value in parsed.items() if key != "notify"}

    def _without_ours(self, text: str, parsed: dict) -> str:
        """`text` without its top-level notify line, if that one runs chatmon (as it is, if not). The line that
        is: removing it leaves every other key as it was. A line like it in a table, or in a multi-line string,
        stays."""
        current = parsed.get("notify")
        if not (isinstance(current, list) and is_ours(" ".join(map(str, current)))):
            return text
        for m in self._LINE.finditer(text):
            if not is_ours(m.group(0)):
                continue
            candidate = text[: m.start()] + text[m.end() :]
            try:
                if tomllib.loads(candidate) == self._others(parsed):
                    return candidate
            except tomllib.TOMLDecodeError:
                continue
        raise AgentError(_("Couldn't find Chatmon's notify line in {file} on a line of its own; not touching the file.").format(file=self.config_path()))

    @staticmethod
    def _at_top(text: str, line: str) -> str:
        """`line` before the first line that isn't blank or a comment: nothing can have begun there yet (no
        table, array or string), so it's always a top-level key."""
        lines = text.splitlines(keepends=True)
        at = next((i for i, item in enumerate(lines) if item.strip() and not item.lstrip().startswith("#")), len(lines))
        head, rest = "".join(lines[:at]), "".join(lines[at:])
        if head and not head.endswith("\n"):
            head += "\n"
        return head + line + "\n" + ("\n" + rest.lstrip("\n") if rest.strip() else "")

    def connect(self) -> str:
        text = self._text()
        parsed = self._parse(text)
        current = parsed.get("notify")
        if current and not is_ours(" ".join(map(str, current))):
            raise AgentError(
                _(
                    "Codex already runs {program} when a turn ends, and it takes only one program. "
                    "Not replacing it; see `chatmon hooks show codex` to do it by hand."
                ).format(program=repr(current))
            )
        line = "notify = [" + ", ".join(json.dumps(a) for a in self._argv()) + "]"
        new = self._at_top(self._without_ours(text, parsed), line)
        try:
            after = tomllib.loads(new)
        except tomllib.TOMLDecodeError:
            after = {}
        # Only notify may change: every other key, at every depth, exactly as it was.
        if after.get("notify") != self._argv() or self._others(after) != self._others(parsed):
            raise AgentError(_("Couldn't add the notify line cleanly; not touching the file."))
        saved = backup(self.config_path())
        write_atomic(self.config_path(), new)
        return _changed(True, self.label, self.config_path(), saved)

    def disconnect(self) -> str:
        text = self._text()
        parsed = self._parse(text)
        current = parsed.get("notify")
        if not (isinstance(current, list) and is_ours(" ".join(map(str, current)))):
            return _not_connected(self.label)
        new = re.sub(r"\A\n+", "", self._without_ours(text, parsed))
        if self._parse(new) != self._others(parsed):
            raise AgentError(_("Couldn't take the notify line out cleanly; not touching the file."))
        saved = backup(self.config_path())
        write_atomic(self.config_path(), new)
        return _changed(False, self.label, self.config_path(), saved)

    def manual(self) -> str:
        line = "notify = [" + ", ".join(json.dumps(a) for a in self._argv()) + "]"
        return _("Add near the top of {file}, before any [table]:\n{line}").format(file=self.config_path(), line=line)


class Muse(Agent):
    """Muse Code takes hooks from plugins: we install a small one."""

    name, label, command = "muse", "Muse Code", "muse"
    PLUGIN = "chatmon"
    LEGACY_PLUGIN = "penguin-companion"
    events: ClassVar[dict[str, str]] = {"UserPromptSubmit": "working", "PermissionRequest": "needs-you", "Notification": "needs-you", "Stop": "done", "Interrupt": "idle"}

    def bundle_dir(self) -> Path:
        return paths.state_dir() / "integrations" / "muse-plugin"

    def manifest(self) -> dict:
        hooks = [
            {"id": f"{ours}-{event.lower()}", "event": event, "command": notify_argv(ours, self.name), "timeoutMs": 3000, "async": True}
            for event, ours in self.events.items()
        ]
        return {
            "schemaVersion": 1,
            "name": self.PLUGIN,
            "displayName": "Chatmon",
            "version": "1.0.0",
            "description": "Lets your chatmon react while Muse works.",
            "compat": {"source": "native", "manifestDir": ".muse-plugin"},
            "capabilities": {"skills": [], "commands": [], "hooks": hooks, "mcpServers": [], "reminders": []},
        }

    def _muse(self, *args: str) -> dict:
        found = _agent_cli(["muse", "plugins", *args, "--json"], self.label)
        return found if isinstance(found, dict) else {}

    def _installed(self) -> set[str]:
        try:
            plugins = self._muse("list").get("plugins", [])
        except AgentError as exc:
            logger.debug("couldn't ask %s for its plugins: %s", self.label, exc)
            return set()
        ids = ((p.get("plugin") or {}).get("id") for p in plugins if isinstance(p, dict))
        return {i for i in ids if isinstance(i, str)}  # only ever asked about by name

    def connected(self) -> bool:
        if elevated():  # Muse Code's command line isn't asked: the plugin Chatmon gave it says
            return self.bundle_dir().exists()
        return bool({self.PLUGIN, self.LEGACY_PLUGIN} & self._installed())

    def legacy(self) -> bool:
        return self.LEGACY_PLUGIN in self._installed()

    def connect(self) -> str:
        folder = self.bundle_dir()
        write_atomic(folder / ".muse-plugin" / "plugin.json", json.dumps(self.manifest(), indent=2) + "\n")
        installed = self._installed()
        if self.LEGACY_PLUGIN in installed:
            self._muse("remove", self.LEGACY_PLUGIN)
        if self.PLUGIN in installed:
            self._muse("remove", self.PLUGIN)
        self._muse("install", str(folder), "--scope", "user")
        self._muse("approve", self.PLUGIN)
        return _("Connected Muse Code: installed and approved its {plugin} plugin (from {folder})").format(plugin=self.PLUGIN, folder=folder)

    def disconnect(self) -> str:
        if elevated():  # only Muse Code's own command line can remove its plugin: say so, change nothing
            raise AgentError(
                _(
                    "Only Muse Code's own command line can remove its plugin, and I don't start it with administrator "
                    "rights. Run `chatmon hooks disconnect muse` as yourself."
                )
            )
        installed = self._installed() & {self.PLUGIN, self.LEGACY_PLUGIN}
        if not installed:
            return _not_connected(self.label)
        for plugin in sorted(installed):
            self._muse("remove", plugin)
        return _("Disconnected Muse Code: removed its {plugin} plugin").format(plugin=self.PLUGIN)

    def manual(self) -> str:
        return _(
            "Save this as <folder>/.muse-plugin/plugin.json, then run\n"
            "  muse plugins install <folder> --scope user && muse plugins approve {plugin}\n"
            "{manifest}"
        ).format(plugin=self.PLUGIN, manifest=json.dumps(self.manifest(), indent=2))


class Gemini(JsonHooks):
    name, label, command = "gemini", "Gemini CLI", "gemini"
    events: ClassVar[dict[str, str]] = {"BeforeAgent": "working", "Notification": "needs-you", "AfterAgent": "done"}

    def config_path(self) -> Path:
        return _home_env("GEMINI_CLI_HOME", Path.home()) / ".gemini" / "settings.json"

    def hook(self, ours: str) -> dict:
        return {"name": f"chatmon-{ours}", **super().hook(ours), "timeout": 5000}  # Gemini's timeouts are in ms


class Qwen(JsonHooks):
    name, label, command = "qwen", "Qwen Code", "qwen"
    events: ClassVar[dict[str, str]] = {"UserPromptSubmit": "working", "Notification": "needs-you", "Stop": "done"}
    matchers: ClassVar[dict[str, str]] = {"Notification": "permission_prompt"}

    def config_path(self) -> Path:
        return Path.home() / ".qwen" / "settings.json"


class Devin(JsonHooks):
    name, label, command = "devin", "Devin CLI", "devin"
    events: ClassVar[dict[str, str]] = {"UserPromptSubmit": "working", "Stop": "done"}

    def config_path(self) -> Path:
        if sys.platform == "win32":
            return Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming") / "devin" / "config.json"
        return _home_env("XDG_CONFIG_HOME", Path.home() / ".config") / "devin" / "config.json"


class OwnFile(Agent):
    """Agents that read every hooks file in a folder: Chatmon gets a file of its own (chatmon.json; before
    the rename, penguin-companion.json)."""

    def config_path(self) -> Path:  # each agent's own
        raise NotImplementedError

    def content(self) -> dict:
        raise NotImplementedError

    def legacy_path(self) -> Path:
        return self.config_path().with_name(f"{LEGACY_MARK}.json")

    def _ours(self, path: Path) -> bool:
        return path.exists() and is_ours(path.read_text(encoding="utf-8", errors="replace"))

    def connected(self) -> bool:
        return self._ours(self.config_path()) or self._ours(self.legacy_path())

    def legacy(self) -> bool:
        return self._ours(self.legacy_path())

    def connect(self) -> str:
        write_atomic(self.config_path(), json.dumps(self.content(), indent=2) + "\n")
        if self.legacy():
            self.legacy_path().unlink()
        return _changed(True, self.label, self.config_path(), None)

    def disconnect(self) -> str:
        found = [path for path in (self.config_path(), self.legacy_path()) if self._ours(path)]
        if not found:
            return _not_connected(self.label)
        for path in found:
            path.unlink()
        return _("Disconnected {agent}: removed {files}").format(agent=self.label, files=", ".join(map(str, found)))

    def manual(self) -> str:
        return _("Save as {file}:\n{content}").format(file=self.config_path(), content=json.dumps(self.content(), indent=2))


class Grok(OwnFile):
    name, label, command = "grok", "Grok", "grok"

    def config_path(self) -> Path:
        return _home_env("GROK_HOME", Path.home() / ".grok") / "hooks" / f"{MARK}.json"

    def detected(self) -> bool:
        return bool(paths.which("grok")) or self.config_path().parent.parent.exists()

    def content(self) -> dict:
        def group(ours: str, matcher: str | None = None) -> list:
            entry = {"hooks": [{"type": "command", "command": shell_line(notify_argv(ours, self.name)), "timeout": 5}]}
            return [{"matcher": matcher, **entry} if matcher else entry]

        return {
            "hooks": {
                "UserPromptSubmit": group("working"),
                "Notification": group("needs-you", "permission_prompt"),
                "Stop": group("done"),
                "StopFailure": group("done"),
                "StopCancelled": group("idle"),
            }
        }


class Copilot(OwnFile):
    name, label, command = "copilot", "GitHub Copilot CLI", "copilot"

    def config_path(self) -> Path:
        return _home_env("COPILOT_HOME", Path.home() / ".copilot") / "hooks" / f"{MARK}.json"

    def detected(self) -> bool:
        return bool(paths.which("copilot")) or self.config_path().parent.parent.exists()

    def content(self) -> dict:
        def hook(ours: str, matcher: str | None = None) -> list:
            entry = {"type": "command", "command": shell_line(notify_argv(ours, self.name)), "timeoutSec": 5}
            return [{**entry, "matcher": matcher} if matcher else entry]

        # PascalCase keys, so the payload carries hook_event_name.
        return {
            "version": 1,
            "hooks": {
                "UserPromptSubmit": hook("working"),
                "notification": hook("needs-you", "permission_prompt|elicitation_dialog"),
                "Stop": hook("done"),
            },
        }


class Cursor(Agent):
    """Cursor's ~/.cursor/hooks.json: {"version": 1, "hooks": {"event": [{"command": ...}]}}."""

    name, label, command = "cursor", "Cursor", "cursor"
    events: ClassVar[dict[str, str]] = {"beforeSubmitPrompt": "working", "stop": "done"}

    def config_path(self) -> Path:
        return Path.home() / ".cursor" / "hooks.json"

    def _load(self) -> dict:
        return load_json(self.config_path())

    @staticmethod
    def _is_ours(entry) -> bool:
        return isinstance(entry, dict) and is_ours(str(entry.get("command", "")))

    def _entry(self, ours: str) -> dict:
        return {"command": shell_line(notify_argv(ours, self.name)), "timeout": 5}

    def _entries(self) -> list:
        try:
            hooks = self._load().get("hooks") or {}
        except AgentError as exc:
            logger.debug("couldn't read %s's hooks: %s", self.label, exc)
            return []
        return [e for event in self.events for e in hooks.get(event) or []] if isinstance(hooks, dict) else []

    def connected(self) -> bool:
        return any(self._is_ours(e) for e in self._entries())

    def legacy(self) -> bool:
        return any(self._is_ours(e) and is_legacy(str(e.get("command", ""))) for e in self._entries())

    def connect(self) -> str:
        data = self._load()
        data.setdefault("version", 1)
        hooks = data.setdefault("hooks", {})
        if not isinstance(hooks, dict):
            raise AgentError(_('"hooks" in {file} isn\'t an object; not touching it.').format(file=self.config_path()))
        for event, ours in self.events.items():
            hooks[event] = [e for e in hooks.get(event) or [] if not self._is_ours(e)] + [self._entry(ours)]
        saved = backup(self.config_path())
        write_atomic(self.config_path(), json.dumps(data, indent=2) + "\n")
        return _changed(True, self.label, self.config_path(), saved)

    def disconnect(self) -> str:
        data = self._load()
        hooks = data.get("hooks")
        if not isinstance(hooks, dict) or not self.connected():
            return _not_connected(self.label)
        for event in list(hooks):
            if isinstance(hooks[event], list):
                kept = [e for e in hooks[event] if not self._is_ours(e)]
                if kept:
                    hooks[event] = kept
                else:
                    del hooks[event]
        saved = backup(self.config_path())
        write_atomic(self.config_path(), json.dumps(data, indent=2) + "\n")
        return _changed(False, self.label, self.config_path(), saved)

    def manual(self) -> str:
        snippet = {"version": 1, "hooks": {event: [self._entry(ours)] for event, ours in self.events.items()}}
        return _("Merge into {file}:\n{snippet}").format(file=self.config_path(), snippet=json.dumps(snippet, indent=2))


class Cline(Agent):
    """Cline runs the executable named after each event in ~/Documents/Cline/Hooks."""

    name, label, command = "cline", "Cline", "cline"
    events: ClassVar[dict[str, str]] = {"UserPromptSubmit": "working", "TaskComplete": "done", "TaskCancel": "idle"}

    def config_path(self) -> Path:
        return Path.home() / "Documents" / "Cline" / "Hooks"

    def detected(self) -> bool:
        return bool(paths.which("cline")) or self.config_path().parent.exists()

    def _file(self, event: str) -> Path:
        return self.config_path() / (f"{event}.ps1" if sys.platform == "win32" else event)

    def _script(self, ours: str) -> str:
        if sys.platform == "win32":
            argv = notify_argv(ours, self.name, stdin=False)
            quoted = " ".join("'" + a.replace("'", "''") + "'" for a in argv)  # PowerShell single quotes
            return f"# {MARK}\n& {quoted}\nexit 0\n"
        return f"#!/bin/sh\n# {MARK}\n{shell_line(notify_argv(ours, self.name))} || true\n"

    def _text(self, event: str) -> str | None:
        path = self._file(event)
        return path.read_text(encoding="utf-8-sig", errors="replace") if path.exists() else None

    def connected(self) -> bool:
        return any(is_ours(self._text(e) or "") for e in self.events)

    def legacy(self) -> bool:
        return any(is_legacy(self._text(e) or "") for e in self.events)

    def connect(self) -> str:
        taken = [e for e in self.events if (text := self._text(e)) is not None and not is_ours(text)]
        if taken:
            raise AgentError(_("You already have Cline hooks for {events}; not replacing them. See `chatmon hooks show cline`.").format(events=", ".join(taken)))
        for event, ours in self.events.items():
            path = self._file(event)
            backup(path)
            # With a BOM: Windows PowerShell 5.1 reads a script without one in the ANSI code page, which
            # would garble a path like C:\Users\José.
            write_atomic(path, self._script(ours), encoding="utf-8-sig" if path.suffix == ".ps1" else "utf-8")
            if sys.platform != "win32":
                path.chmod(0o700)
        return _('Connected Cline: hook scripts in {folder} (Cline\'s "Enable Hooks" setting has to be on)').format(folder=self.config_path())

    def disconnect(self) -> str:
        removed = 0
        for event in self.events:
            path = self._file(event)
            if is_ours(self._text(event) or ""):
                backup(path)
                path.unlink()
                removed += 1
        if not removed:
            return _not_connected(self.label)
        return ngettext("Disconnected Cline: removed {n} hook script", "Disconnected Cline: removed {n} hook scripts", removed).format(n=removed)

    def manual(self) -> str:
        parts = [_("In {folder}, one executable file per event:").format(folder=self.config_path())]
        for event, ours in self.events.items():
            parts.append(f"--- {self._file(event).name}\n{self._script(ours)}")
        return "\n".join(parts)


AGENTS: list[Agent] = [ClaudeCode(), Codex(), Gemini(), Muse(), Grok(), Copilot(), Cursor(), Cline(), Qwen(), Devin()]


def find(name: str) -> Agent | None:
    return next((a for a in AGENTS if a.name == name), None)


def generic() -> str:
    cmd = shell_line(hook_program())
    return _(
        "Any other agent or script: have its hooks run\n"
        "  {command} notify working   --source NAME    # started on something\n"
        "  {command} notify needs-you --source NAME 'Approve the deploy?'\n"
        "  {command} notify done      --source NAME    # finished\n"
        "Add --stdin if the hook hands over a JSON payload on stdin. The command prints nothing\n"
        "and always succeeds, so it can't block or change what the agent does.\n\n"
        "Aider:  aider --notifications-command '{command} notify done --source aider'\n"
        "Kiro:   add a Shell Command hook on Prompt Submit / Agent Stop that runs the lines above.\n"
        "OpenCode, Amp: these take JavaScript plugins; have one run the lines above on their events."
    ).format(command=cmd)
