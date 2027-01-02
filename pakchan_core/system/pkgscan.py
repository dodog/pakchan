"""Static checks on an AUR package's PKGBUILD and install scripts.

Text in, findings out: nothing is run, there is no GTK and no network. The review window
(ui/apply.py) shows the result next to the diff.

Two tiers, so that normal packages are not scared off:
  RED     what real AUR malware did and honest packages never do (pipe a download into a shell,
          hide a command name, reach a .onion address, an npm package from the June 2026 attack).
  YELLOW  worth a look, but only when it is NEW in an update (a new download host, a package
          fetched from a registry, a checksum turned into SKIP). Never shown on a first install.

This is a pattern check, not a guarantee. It cannot see inside the source archives, or anything
a URL serves later.
"""

import difflib
import os
import re
from dataclasses import dataclass, field
from typing import Any

try:
    from ..i18n import _
except ImportError:  # loaded as a file of its own (tests/test_pkgscan.py): no translations

    def _(message: str) -> str:
        return message

RED = "red"
YELLOW = "yellow"

# npm packages from the June 2026 atomic-lockfile / js-digest campaign (archcanary, MIT)
BAD_NPM_NAMES = frozenset({"atomic-lockfile", "js-digest", "lockfile-js", "nextfile-js"})

SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh"})
FETCHERS = frozenset({"curl", "wget", "wget2", "aria2c"})
PRIVILEGE = frozenset({"sudo", "sudoedit", "doas", "pkexec", "run0", "su"})
BUILD_FUNCTIONS = frozenset({"prepare", "pkgver", "build", "check", "package"})

# tool -> verbs that fetch a package by name (None: every argument is a package)
_INSTALLERS: dict[str, set[str] | None] = {
    "npm": {"install", "i", "add"},
    "pnpm": {"install", "i", "add"},
    "yarn": {"add"},
    "bun": {"add", "install", "i", "x"},
    "npx": None,
    "bunx": None,
    "pnpx": None,
    "pip": {"install"},
    "pip3": {"install"},
    "pipx": {"install", "run"},
    "gem": {"install"},
    "cargo": {"install"},
    "go": {"install"},
    "cpanm": None,
}
_WATCHED = FETCHERS | PRIVILEGE | SHELLS | frozenset(_INSTALLERS) | {"base64", "eval", "pacman"}

_KEYWORDS = frozenset(
    {"if", "then", "else", "elif", "fi", "do", "done", "while", "until", "for", "case", "esac"}
    | {"!", "{", "}", "function"}
)
_WRAPPERS = frozenset(
    {"env", "nohup", "exec", "command", "builtin", "setsid", "xargs", "nice", "ionice"}
    | {"stdbuf", "timeout", "time"}
)
# options that take a value, so that the value is not mistaken for a package name
_VALUE_FLAGS = frozenset(
    {"--prefix", "--root", "--path", "--git", "--target", "--target-dir", "--cache", "--registry"}
    | {"--index-url", "--extra-index-url", "--features", "--bin", "--profile", "--userconfig"}
    | {"-r", "-e", "-c", "-t", "-i", "-F", "-C", "--cwd", "--dir", "--python", "--version"}
)
# long options that take no value; any other long option may take one (--user root), and the
# word after it is then not a package name. Missing a name costs only a yellow finding.
_BOOL_FLAGS = frozenset(
    {"--global", "--save", "--save-dev", "--save-optional", "--save-exact", "--no-save"}
    | {"--no-audit", "--no-fund", "--force", "--locked", "--frozen", "--frozen-lockfile"}
    | {"--no-track", "--ignore-scripts", "--production", "--legacy-peer-deps", "--quiet"}
    | {"--silent", "--verbose", "--offline", "--prefer-offline", "--no-progress", "--upgrade"}
    | {"--no-package-lock", "--omit-dev", "--unsafe-perm", "--no-cache-dir", "--dev", "--yes"}
)
_PRIV_VALUE_FLAGS = frozenset({"-u", "-g", "-D", "-C", "-h", "-p", "-r", "-t", "-T", "-R", "-U"})

_ASSIGN_RE = re.compile(r"^([A-Za-z_]\w*)=(.*)$", re.S)
_VAR_RE = re.compile(r"\$\{?([A-Za-z_]\w*)\}?")
_FUNC_RE = re.compile(r"^\s*(?:function\s+)?([A-Za-z_][\w-]*)\s*\(\)\s*(\{.*)?$")
_ARRAY_RE = re.compile(r"^\s*(?:declare\s+|local\s+|export\s+)?[A-Za-z_]\w*(?:\[\w*\])?\+?=\(")
_HEREDOC_RE = re.compile(r"<<(?!<)-?\s*(['\"]?)([A-Za-z_]\w*)\1")
# Direction overrides can make code read differently from what it does ("Trojan Source"): red
# anywhere, comments included. Zero-width characters are normal in emoji (U+200D), Persian
# (U+200C) and right-to-left names (U+200E), so they only count when they split an ASCII word.
_BIDI_RE = re.compile("[\u202a-\u202e\u2066-\u2069]")
_ZERO_WIDTH_SPLIT_RE = re.compile("[A-Za-z0-9][\u200b-\u200f\u2060\ufeff]+[A-Za-z0-9]")
_HIDDEN_VARS = "\0hidden"  # env key: names of variables that hold text written in escapes
_ENCODED_ARG_RE = re.compile(r"\\(?:x[0-9a-fA-F]{2}|[0-7]{3})")
_URL_HOST_RE = re.compile(r"[A-Za-z][\w+.-]*://([^/\s'\"?#]+)")
_PKG_NAME_RE = re.compile(r"^(@[a-z0-9._~-]+/)?[A-Za-z0-9._~-]+(@\S+)?$")
_GO_MODULE_RE = re.compile(r"^[\w.-]+\.\w+/\S+@\S+$")
_LOCAL_SUFFIXES = (".tgz", ".tar.gz", ".tar", ".whl", ".zip", ".tar.xz", ".tar.zst")
_SYSTEM_PATH_RE = re.compile(r"^(/usr|/etc|/opt|/bin|/sbin|/boot|/root)\b|\.local/bin")


@dataclass(frozen=True)
class Finding:
    tier: str  # RED or YELLOW
    rule: str  # short id, e.g. "pipe-to-shell"
    file: str
    line_no: int  # 1-based line in the new file, 0 when it is about the whole file
    line: str
    message: str


# ---------------------------------------------------------------------------------------------
# Reading shell text: comments, continuation lines, heredocs, functions
# ---------------------------------------------------------------------------------------------


def _strip_comment(line: str) -> str:
    """Cut a trailing comment; a # inside quotes or in the middle of a word is not one."""
    quote = ""
    prev = " "
    i = 0
    while i < len(line):
        c = line[i]
        if c == "\\" and quote != "'" and i + 1 < len(line):
            i += 2
            prev = "x"
            continue
        if c in "'\"" and quote in ("", c):
            quote = "" if quote else c
        elif c == "#" and not quote and (prev.isspace() or prev in ";&|("):
            return line[:i]
        prev = c
        i += 1
    return line


def _logical_lines(text: str):
    """Yield (first line, last line, text, function scope, is_array) for each command line.

    Lines ending in a backslash are joined, and so is an array that goes over several lines
    (depends=( 'curl' ... ) lists names, it does not run them). A heredoc body is skipped,
    unless the command that reads it is a shell. Scope is the name of the surrounding
    function, "" at the top level."""
    lines = text.splitlines()
    scope = ""
    i = 0
    while i < len(lines):
        start = i
        buf = lines[i]
        while (len(buf) - len(buf.rstrip("\\"))) % 2 == 1 and i + 1 < len(lines):
            i += 1
            buf = buf[:-1] + lines[i]
        i += 1
        stripped = _strip_comment(buf)
        is_array = bool(_ARRAY_RE.match(stripped))
        if is_array:
            while stripped.count("(") > stripped.count(")") and i < len(lines):
                stripped += " " + _strip_comment(lines[i])
                i += 1
        m = _FUNC_RE.match(stripped)
        if m and not is_array:
            rest = m.group(2) or ""
            scope = "" if "}" in rest else m.group(1)
        elif re.match(r"^\}\s*$", stripped):
            scope = ""
        yield start + 1, i, stripped, scope, is_array
        hd = None if is_array else _HEREDOC_RE.search(stripped)
        if hd:
            is_code = bool(re.search(r"\b(?:ba|z|da|k)?sh\b", stripped[: hd.start()]))
            tabs = "<<-" in stripped[hd.start() : hd.start() + 3]
            while i < len(lines):
                body = lines[i]
                i += 1
                if (body.lstrip("\t") if tabs else body).strip() == hd.group(2):
                    break
                if is_code:
                    yield i, i, _strip_comment(body), scope, False


# ---------------------------------------------------------------------------------------------
# A small shell word splitter: enough to see which command a line really runs
# ---------------------------------------------------------------------------------------------


@dataclass
class _Word:
    value: str  # quotes and backslashes removed
    raw: str
    parts: int  # quoted and unquoted runs glued together, e.g. 'b''u''n' is 3
    escaped: bool = False  # a backslash in the middle of the word
    ansi: bool = False  # $'\x63\x75...'
    subs: list = field(default_factory=list)  # commands inside $(...), `...` or <(...)

    @property
    def spliced(self) -> bool:
        return self.parts >= 2 or self.escaped or self.ansi


@dataclass
class _Cmd:
    words: list
    pipe_from: "_Cmd | None" = None


def _skip_group(s: str, i: int) -> int:
    """s[i] is just after a "(": the index of its matching ")" (len(s) when there is none)."""
    depth, quote = 1, ""
    while i < len(s):
        c = s[i]
        if quote:
            if c == "\\" and quote == '"':
                i += 1
            elif c == quote:
                quote = ""
        elif c == "\\":
            i += 1
        elif c in "'\"":
            quote = c
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return len(s)


def _ansi_c(s: str) -> str:
    """Decode the inside of $'...': \\xHH, \\NNN (octal), \\uHHHH and the usual one-letter escapes."""

    def one(m: re.Match[str]) -> str:
        t = m.group(1)
        if t[0] in "xu" and len(t) > 1:  # a lone \x or \u (no digits after it) is just a letter
            return chr(int(t[1:], 16))
        if t[0] in "01234567":
            return chr(int(t, 8) & 0xFF)
        return {"n": "\n", "t": "\t", "r": "\r"}.get(t, t)

    return re.sub(r"\\(x[0-9a-fA-F]{1,2}|u[0-9a-fA-F]{4}|[0-7]{1,3}|.)", one, s)


def _parse(s: str, env: dict, depth: int = 0) -> list:
    """Split shell text into commands made of words. `env` collects simple NAME=value
    assignments, so that a name built from variables can be put back together later."""
    out: list = []
    words: list = []
    val: list = []
    raw: list = []
    subs: list = []
    st: dict[str, Any] = {"parts": 0, "open": False, "esc": False, "ansi": False, "kind": ""}
    link: list = [None]

    def run(kind: str) -> None:
        if st["kind"] != kind or kind == "q":
            st["parts"] += 1
        st["kind"] = kind
        st["open"] = True

    def flush_word() -> None:
        if st["open"]:
            words.append(
                _Word("".join(val), "".join(raw), st["parts"], st["esc"], st["ansi"], subs[:])
            )
        val.clear()
        raw.clear()
        subs.clear()
        st.update(parts=0, open=False, esc=False, ansi=False, kind="")

    def flush_cmd(pipe: bool = False) -> None:
        flush_word()
        if words:
            cmd = _Cmd(words[:], link[0])
            out.append(cmd)
            if len(words) == 1 and depth == 0:
                m = _ASSIGN_RE.match(words[0].raw)
                if m and not words[0].subs and "$" not in words[0].value:
                    env[m.group(1)] = words[0].value.partition("=")[2]
                    if words[0].ansi or _ENCODED_ARG_RE.search(words[0].raw):
                        env.setdefault(_HIDDEN_VARS, set()).add(m.group(1))
            words.clear()
            link[0] = cmd if pipe else None
        elif not pipe:
            link[0] = None

    def sub(inner: str) -> None:
        found = _parse(inner, env, depth + 1) if depth < 4 else []
        out.extend(found)
        subs.extend(found)

    i, n = 0, len(s)
    while i < n:
        c = s[i]
        nxt = s[i + 1 : i + 2]
        if c in " \t\r":
            flush_word()
        elif c in "\n;":
            flush_cmd()
        elif c == "|":
            if nxt == "|":
                flush_cmd()
                i += 1
            else:
                flush_cmd(pipe=True)
                if nxt == "&":
                    i += 1
        elif c == "&":
            if nxt == "&":
                flush_cmd()
                i += 1
            elif (raw and raw[-1][-1:] in "<>") or nxt == ">":
                run("u")
                val.append(c)
                raw.append(c)
            else:
                flush_cmd()
        elif c in "()" and not (c == "(" and raw and raw[-1][-1:] in "$<>"):
            flush_cmd()
        elif c == "\\":
            run("u")
            if i + 1 < n:
                if raw:
                    st["esc"] = True
                val.append(s[i + 1])
                raw.append(s[i : i + 2])
            i += 1
        elif c == "'":
            j = s.find("'", i + 1)
            j = n - 1 if j < 0 else j
            run("q")
            val.append(s[i + 1 : j])
            raw.append(s[i : j + 1])
            i = j
        elif c == "$" and nxt == "'":
            j = i + 2
            while j < n and s[j] != "'":
                j += 2 if s[j] == "\\" else 1
            run("q")
            val.append(_ansi_c(s[i + 2 : j]))
            raw.append(s[i : j + 1])
            st["ansi"] = True
            i = j
        elif c == '"':
            j, buf = i + 1, []
            while j < n and s[j] != '"':
                d = s[j]
                if d == "\\" and j + 1 < n:
                    buf.append(s[j + 1] if s[j + 1] in '$`"\\' else s[j : j + 2])
                    j += 2
                elif d == "$" and s[j + 1 : j + 2] == "(" and s[j + 2 : j + 3] != "(":
                    k = _skip_group(s, j + 2)
                    sub(s[j + 2 : k])
                    buf.append("$(…)")
                    j = k + 1
                elif d == "`":
                    k = s.find("`", j + 1)
                    k = n if k < 0 else k
                    sub(s[j + 1 : k])
                    buf.append("$(…)")
                    j = k + 1
                else:
                    buf.append(d)
                    j += 1
            run("q")
            val.append("".join(buf))
            raw.append(s[i : j + 1])
            i = j
        elif (c == "$" or c in "<>") and nxt == "(" and s[i + 2 : i + 3] != "(":
            k = _skip_group(s, i + 2)
            run("u")
            sub(s[i + 2 : k])
            val.append(c + "(…)")
            raw.append(s[i : k + 1])
            i = k
        elif c == "$" and nxt == "(":  # $(( arithmetic ))
            k = s.find("))", i + 3)
            k = n - 2 if k < 0 else k
            run("u")
            val.append(s[i : k + 2])
            raw.append(s[i : k + 2])
            i = k + 1
        elif c == "$" and nxt == "{":
            k = s.find("}", i + 2)
            k = n - 1 if k < 0 else k
            run("u")
            val.append(s[i : k + 1])
            raw.append(s[i : k + 1])
            i = k
        elif c == "`":
            k = s.find("`", i + 1)
            k = n if k < 0 else k
            run("u")
            sub(s[i + 1 : k])
            val.append("$(…)")
            raw.append(s[i : k + 1])
            i = k
        else:
            run("u")
            val.append(c)
            raw.append(c)
        i += 1
    flush_cmd()
    return out


# ---------------------------------------------------------------------------------------------
# Rules for one command
# ---------------------------------------------------------------------------------------------


def _resolve(value: str, env: dict) -> str:
    return _VAR_RE.sub(lambda m: env.get(m.group(1), m.group(0)), value)


def _head_index(ws: list) -> int | None:
    """Which word is the command that really runs (after NAME=x, keywords, env, nohup, ...)."""
    i = 0
    while i < len(ws):
        w = ws[i]
        if w.value in _KEYWORDS or (_ASSIGN_RE.match(w.raw) and not w.subs):
            i += 1
        elif os.path.basename(w.value) in _WRAPPERS:
            i += 1
            while i < len(ws) and (
                ws[i].value.startswith("-") or ws[i].value.isdigit() or _ASSIGN_RE.match(ws[i].raw)
            ):
                i += 1
        else:
            return i
    return None


def _name_of(cmd: _Cmd, env: dict) -> str:
    i = _head_index(cmd.words)
    return "" if i is None else os.path.basename(_resolve(cmd.words[i].value, env))


def _is_decoder(cmd: _Cmd, env: dict) -> bool:
    name = _name_of(cmd, env)
    vals = {w.value for w in cmd.words}
    return (
        (name in ("printf", "echo") and any(_ENCODED_ARG_RE.search(w.raw) for w in cmd.words))
        or (name == "base64" and bool(vals & {"-d", "--decode", "-D"}))
        or (name == "xxd" and "-r" in vals)
        or (name == "openssl" and "-d" in vals)
    )


def _upstream(cmd: _Cmd):
    c = cmd.pipe_from
    while c is not None:
        yield c
        c = c.pipe_from


def _decoded_name(w: _Word) -> str:
    """The command name hidden in $(printf '\\143\\165...') (or echo -e), '' if it is not that."""
    if not (w.value.startswith(("$(", "`")) and w.subs):
        return ""
    inner = w.subs[0]
    ws = inner.words
    if not ws or os.path.basename(ws[0].value) not in ("printf", "echo"):
        return ""
    text = "".join(x.value for x in ws[1:] if not x.value.startswith("-"))
    return os.path.basename(_ansi_c(text).strip())


def _registry_names(tool: str, args: list) -> list:
    """Package names a registry install asks for. Paths, tarballs and variables are not names."""
    verbs = _INSTALLERS[tool]
    names: list = []
    seen_verb = verbs is None
    skip = False
    bools = _BOOL_FLAGS | ({"--user"} if tool.startswith("pip") else set())
    for a in args:
        v = a.value
        if skip:
            skip = False
            continue
        if v in _VALUE_FLAGS or (v.startswith("--") and "=" not in v and v not in bools):
            skip = True
            continue
        if v.startswith("-"):
            continue
        if not seen_verb:
            if verbs is not None and v not in verbs:
                return []
            seen_verb = True
            continue
        if "$" in v or v.startswith((".", "/", "~")) or v.endswith(_LOCAL_SUFFIXES):
            continue
        if v.startswith(("git+", "http://", "https://")):
            names.append(v)
        elif tool == "go":
            if _GO_MODULE_RE.match(v):
                names.append(v)
        elif _PKG_NAME_RE.match(v):
            names.append(v)
    return names


def _output_path(args: list) -> str:
    """Where curl/wget write the download (-o/-O/--output...), '' when it is not given."""
    for k, a in enumerate(args):
        v = a.value
        if v in ("-o", "-O", "-P", "--output", "--output-document", "--directory-prefix"):
            return args[k + 1].value if k + 1 < len(args) else ""
        for flag in ("--output=", "--output-document=", "--directory-prefix="):
            if v.startswith(flag):
                return v[len(flag) :]
        if v.startswith(("-o", "-O")) and len(v) > 2 and not v.startswith("--"):
            return v[2:]
    return ""


def _check_cmd(cmd: _Cmd, env: dict, kind: str, scope: str, add, depth: int = 0) -> None:
    ws = cmd.words
    for w in ws:
        if w.value.partition("@")[0] in BAD_NPM_NAMES and not w.value.startswith("@"):
            add(
                RED,
                "known-bad-package",
                _("'{name}' is an npm package used by the June 2026 AUR malware campaign.").format(
                    name=w.value
                ),
            )
    i = _head_index(ws)
    if i is None:
        return
    head = ws[i]
    name = os.path.basename(_resolve(head.value, env))
    hidden = head.spliced or name != os.path.basename(head.value)
    decoded = _decoded_name(head)
    if decoded:
        name, hidden = decoded, True
    args = ws[i + 1 :]

    if hidden and name in _WATCHED:
        add(
            RED,
            "hidden-command",
            _(
                "The command '{name}' is written in a way that hides its "
                "name (split quotes, escapes or variables). Honest packages have no reason to."
            ).format(name=name),
        )

    in_build = kind != "install" and (scope in BUILD_FUNCTIONS or scope.startswith("package_"))

    if name in PRIVILEGE:
        _check_privilege(cmd, i, name, kind, in_build, add, env, scope, depth)
    elif name == "eval" or (
        name in SHELLS and any(re.fullmatch(r"-[a-zA-Z]*c[a-zA-Z]*", a.value) for a in args)
    ):
        _check_executor(args, env, kind, scope, add, depth)
    if name in SHELLS:
        for up in _upstream(cmd):
            if _name_of(up, env) in FETCHERS:
                add(
                    RED,
                    "pipe-to-shell",
                    _(
                        "A download is piped straight into a shell, so it runs "
                        "before anyone can read it."
                    ),
                )
                break
            if _is_decoder(up, env):
                add(
                    RED,
                    "encoded-exec",
                    _("Decoded data is piped into a shell: what it runs cannot be reviewed."),
                )
                break
        if any(s.value.startswith("<(") for s in args) and any(
            _name_of(c, env) in FETCHERS for a in args for c in a.subs
        ):
            add(
                RED,
                "pipe-to-shell",
                _(
                    "A download is run through a shell with process "
                    "substitution, so it runs before anyone can read it."
                ),
            )
    if name in FETCHERS:
        out = _output_path(args)
        if _SYSTEM_PATH_RE.search(out):
            add(
                RED,
                "download-to-system-path",
                _("A download is written straight to {path}, outside the package folder.").format(
                    path=out
                ),
            )
        else:
            add(
                YELLOW,
                "network-fetch",
                _(
                    "'{name}' downloads something while the package is "
                    "built or installed. Sources belong in source=() so makepkg can check them."
                ).format(name=name),
            )
    if name in _INSTALLERS:
        found = _registry_names(name, args)
        if found:
            shown = ", ".join(found[:3])
            tier = RED if kind == "install" else YELLOW
            if kind == "install":
                text = _(
                    "'{name}' fetches {packages} from the internet when the package is "
                    "installed, as root. Normal packages install what is in source=()."
                )
            else:
                text = _(
                    "'{name}' fetches {packages} from the internet while building. "
                    "Normal packages install what is in source=()."
                )
            add(tier, "registry-install", text.format(name=name, packages=shown))
    if kind == "install":
        if name == "chpasswd":
            add(RED, "sets-password", _("The install script sets a user's password."))
        if name in ("usermod", "gpasswd", "useradd", "adduser") and any(
            re.search(r"(^|,)(wheel|sudo|root|admin)(,|$)", w.value) for w in args
        ):
            add(
                RED,
                "admin-group",
                _("The install script puts a user into an administrator group."),
            )
    if (
        name == "pacman"
        and kind == "install"
        and any(
            re.match(r"-[A-Za-z]*[SUR]|--(sync|upgrade|remove|noconfirm)", a.value) for a in args
        )
    ):
        add(
            RED,
            "pacman-in-install",
            _(
                "The install script runs pacman to install or remove "
                "packages. Real scriptlets do not do that."
            ),
        )


def _check_privilege(cmd, i, name, kind, in_build, add, env, scope, depth) -> None:
    ws = cmd.words
    j, deescalates = i + 1, False
    while j < len(ws) and ws[j].value.startswith("-"):
        flag = ws[j].value
        if name != "su":
            who = None
            if flag in ("-u", "--user") and j + 1 < len(ws):
                who = ws[j + 1].value
            elif flag.startswith("--user="):
                who = flag.partition("=")[2]
            if who is not None and who not in ("root", "0", "#0", ""):
                deescalates = True  # sudo -u builder ...; but sudo -u root is still root
        j += 2 if flag in _PRIV_VALUE_FLAGS else 1
    if not deescalates:
        if in_build or kind == "other":
            add(
                RED,
                "sudo-in-build",
                _(
                    "'{name}' runs inside the build: makepkg runs it as you, "
                    "so it changes your real system instead of the package folder."
                ).format(name=name),
            )
        elif kind != "install":  # in a scriptlet it is a mistake (already root), not an escape
            add(
                RED,
                "sudo-in-build",
                _("'{name}' at the top of the PKGBUILD runs whenever it is read.").format(
                    name=name
                ),
            )
    if name != "su" and depth < 3 and j < len(ws):
        _check_cmd(_Cmd(ws[j:], cmd.pipe_from), env, kind, scope, add, depth + 1)


def _check_executor(args: list, env: dict, kind: str, scope: str, add, depth: int) -> None:
    """eval and `sh -c`: look at the command text they are given."""
    for a in args:
        for c in a.subs:
            if _name_of(c, env) in FETCHERS:
                add(
                    RED,
                    "pipe-to-shell",
                    _(
                        "A download is passed to eval or sh -c, so it runs before anyone can read it."
                    ),
                )
                return
            if _is_decoder(c, env):
                add(
                    RED,
                    "encoded-exec",
                    _(
                        "Decoded data is passed to eval or sh -c: what it runs cannot be reviewed."
                    ),
                )
                return
        if depth < 3 and not a.value.startswith("-") and not a.subs:
            if env.get(_HIDDEN_VARS, set()) & set(_VAR_RE.findall(a.value)):
                add(
                    RED,
                    "encoded-exec",
                    _(
                        "eval or sh -c runs a variable whose text was written "
                        "in hex or octal escapes, so it cannot be read."
                    ),
                )
                return
            for c in _parse(_resolve(a.value, env), env, 1):
                _check_cmd(c, env, kind, scope, add, depth + 1)


def _check_line(raw_line: str, clean: str, kind: str, add) -> None:
    """Rules that are about the text of a line, not about its commands."""
    if _BIDI_RE.search(raw_line) or _ZERO_WIDTH_SPLIT_RE.search(clean):
        add(
            RED,
            "hidden-unicode",
            _(
                "The line has invisible or direction-changing characters that can hide what it does."
            ),
        )
    if re.search(r"\.onion\b|socks5h?://|\btorsocks\b", clean):
        add(
            RED,
            "tor-fetch",
            _(
                "The line reaches out through Tor or to a .onion address. "
                "AUR malware used this for its command server."
            ),
        )
    if re.search(r"aur@aur\.archlinux\.org", clean):
        add(
            RED,
            "aur-push",
            _(
                "The line talks to the AUR over SSH, which is how one AUR "
                "package spread itself into others."
            ),
        )
    for m in _URL_HOST_RE.finditer(clean):
        if not m.group(1).isascii():
            add(
                RED,
                "lookalike-host",
                _(
                    "The host '{host}' has non-ASCII characters: it "
                    "can look like a trusted site but be a different one."
                ).format(host=m.group(1)),
            )
    if kind == "install" and re.search(
        r"(PasswordAuthentication|PermitRootLogin|PermitEmptyPasswords)\s+yes", clean
    ):
        add(
            RED,
            "ssh-login-opened",
            _("The install script opens SSH to password or root login."),
        )
    if kind == "install" and re.search(r">>?\s*/etc/systemd/system/", clean):
        add(
            RED,
            "writes-systemd-unit",
            _("The install script writes a systemd unit by itself."),
        )


# ---------------------------------------------------------------------------------------------
# Scanning files and packages
# ---------------------------------------------------------------------------------------------


def _file_kind(name: str) -> str:
    if name.endswith(".install"):
        return "install"
    return "pkgbuild" if name == "PKGBUILD" else "other"


def _changed_lines(old: str, new: str) -> set:
    """Line numbers (1-based) of `new` that were added or changed since `old`."""
    a, b = old.splitlines()[:5000], new.splitlines()[:5000]
    changed: set = set()
    for tag, _i1, _i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag in ("replace", "insert"):
            changed.update(range(j1 + 1, j2 + 1))
    return changed


def scan_file(name: str, new: str, old: str | None = None) -> list:
    """Findings for one file.

    old=None   no earlier version to compare with (a first install): every line counts as new,
               but only RED findings are reported.
    old=""     the file is new in this update: every line is new, YELLOW is reported too.
    old="..."  only added or changed lines are reported."""
    kind = _file_kind(name)
    only = None if not old else _changed_lines(old, new)
    allow_yellow = old is not None
    raw_lines = new.splitlines()
    found: list = []
    seen: set = set()
    env: dict = {}
    for first, last, text, scope, is_array in _logical_lines(new):
        if len(text) > 4000:
            text = text[:4000]
        is_new = only is None or bool(only.intersection(range(first, last + 1)))

        def add(tier, rule, message, _f=first, _l=last, _t=text, _new=is_new):
            if not _new or (tier == YELLOW and not allow_yellow) or (rule, _f) in seen:
                return
            seen.add((rule, _f))
            found.append(Finding(tier, rule, name, _f, _t.strip()[:200], message))

        raw = "\n".join(raw_lines[first - 1 : last])
        _check_line(raw, text, kind, add)
        if not is_array:  # an array lists names, it does not run them
            for cmd in _parse(text, env):
                _check_cmd(cmd, env, kind, scope, add)
    return found


def _hosts(text: str) -> set:
    hosts: set = set()
    for arr in re.findall(r"(?ms)^\s*source(?:_\w+)?\+?=\((.*?)\)", text):
        hosts.update(h.lower() for h in re.findall(r"://([^/\s'\"$:]+)", arr))
    return hosts


def _count_skip(text: str) -> int:
    arrays = re.findall(
        r"(?ms)^\s*(?:md5|sha1|sha224|sha256|sha384|sha512|b2|ck)sums(?:_\w+)?=\((.*?)\)", text
    )
    return sum(a.count("SKIP") for a in arrays)


def _has_plain_download(text: str) -> bool:
    for arr in re.findall(r"(?ms)^\s*source(?:_\w+)?\+?=\((.*?)\)", text):
        for url in re.findall(
            r"(?:^|[\s'\"=:])((?:git\+|svn\+|hg\+|bzr\+)?(?:https?|ftp)://\S+)", arr
        ):
            if not url.startswith(("git+", "svn+", "hg+", "bzr+")):
                return True
    return False


def scan_package(files: list) -> list:
    """Findings for a whole package. files: [{"name", "new": text|None, "old": text|None}];
    old=None means there is no earlier version, "" that the file is new. RED first."""
    found: list = []
    for f in files:
        if f.get("new") is None:
            continue
        found += scan_file(f["name"], f["new"], f.get("old"))
        old = f.get("old")
        if old is None:
            continue
        if f["name"].endswith(".install") and old == "":
            found.append(
                Finding(
                    YELLOW,
                    "new-install-script",
                    f["name"],
                    0,
                    "",
                    _("This update adds an install script, which runs as root."),
                )
            )
        if f["name"] == "PKGBUILD":
            found.extend(
                Finding(
                    YELLOW,
                    "new-source-host",
                    f["name"],
                    0,
                    host,
                    _("The package now downloads from {host}, which it did not before.").format(
                        host=host
                    ),
                )
                for host in sorted(_hosts(f["new"]) - _hosts(old))
            )
            if _count_skip(f["new"]) > _count_skip(old) and _has_plain_download(f["new"]):
                found.append(
                    Finding(
                        YELLOW,
                        "checksum-skipped",
                        f["name"],
                        0,
                        "SKIP",
                        _(
                            "A checksum was turned into SKIP, so makepkg no longer "
                            "checks that download."
                        ),
                    )
                )
    found.sort(key=lambda x: (x.tier != RED, x.file, x.line_no))
    return found


def worst_tier(findings: list) -> str | None:
    if any(f.tier == RED for f in findings):
        return RED
    return YELLOW if findings else None


def summary_lines(findings: list) -> list:
    """The findings as (text, kind) pairs for the security strip of the review window.
    Kinds: ok (nothing found), alert-title and alert, caution-title and caution, code (the line
    that was flagged)."""
    if not findings:
        return [
            (
                _("No suspicious patterns found. This is a pattern check, not a guarantee."),
                "ok",
            )
        ]
    lines: list = []
    for tier, title, kind in (
        (RED, _("Looks dangerous"), "alert"),
        (YELLOW, _("Worth a look"), "caution"),
    ):
        group = [f for f in findings if f.tier == tier]
        if not group:
            continue
        lines.append((title, kind + "-title"))
        by_line: dict = {}  # (file, line number) -> findings: a line is shown once
        for f in group:
            by_line.setdefault((f.file, f.line_no), []).append(f)
        for (file, line_no), items in by_line.items():
            where = f"{file}:{line_no}" if line_no else file
            lines.extend((f"{where}: {f.message}", kind) for f in items)
            if line_no and items[0].line:
                lines.append((items[0].line, "code"))
    return lines
