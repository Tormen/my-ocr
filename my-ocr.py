#!/usr/bin/env python3
"""my-ocr -- make scanned documents searchable, with DEVONthink's OCR.

A PDF or picture goes in; a searchable PDF takes its place, the original goes
to the Trash. `my-ocr clip` is apart from that: it turns screenshots in the
clipboard into text, with macOS' reader. `my-ocr --help` says how to drive both.

One file, in this order:
  1. output, errors, config
  2. the PDF tools: facts, the result check, the Producer tag
  3. DEVONthink; the second reader (macOS)
  4. one document, one run, the mutex, alerts
  5. clip, status, reset, the admin flags, main
  6. --run-tests

Runs on any python3 from 3.9 on, standard library only: my-scan starts it from
environments whose PATH finds Apple's /usr/bin/python3 first.
"""

from __future__ import annotations

import contextlib
import ctypes
import dataclasses
import datetime
import filecmp
import errno
import fnmatch
import getpass
import hashlib
import io
import math
import os
import plistlib
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any, Callable, Dict, Final, List, Literal, NoReturn, Optional, Sequence, Tuple, cast

SCRIPT_NAME: Final = "my-ocr"
SCRIPT_VERSION: Final = "1.15"
SCRIPT_COMMIT: Final = "0fc8829d9b"
REPOSITORY: Final = "Tormen/my-ocr"      # whose tags --version may read as releases

# The mark of a document that went through OCR. my-scan files a document only
# when its PDF Producer contains it (its OCR_PRODUCER_TAG), and my-ocr skips
# such a document as already done -- both as a CONTAINS match. It stays
# "FineReader": the engine inside DEVONthink is ABBYY FineReader, and every
# document OCRed before DEVONthink carries the same word.
PRODUCER_TAG: Final = "FineReader"
PRODUCER_OCRED: Final = f"{PRODUCER_TAG} (my-ocr: OCR by DEVONthink/ABBYY)"
# The second reader's word: a marked document WITHOUT text that lacks it was
# only ever seen by one reader, and is read again (judge).
SECOND_READER: Final = "macOS"
PRODUCER_BOTH: Final = f"{PRODUCER_TAG} (my-ocr: OCR by DEVONthink/ABBYY and {SECOND_READER})"
PRODUCER_NOTEXT: Final = f"{PRODUCER_TAG} (my-ocr: no text found by DEVONthink/ABBYY nor {SECOND_READER} -- original kept)"
# Pages whose stored text is no language (garbled) were read once more: whatever
# that gave, the document is done -- the bad text stays beneath, and would send
# it round again.
READ_AGAIN: Final = "read again"
PRODUCER_AGAIN: Final = f"{PRODUCER_TAG} (my-ocr: garbled pages {READ_AGAIN} by {SECOND_READER})"

# what `file --brief` starts with for a document my-ocr can OCR
INPUT_TYPES: Final = ("PDF", "JPEG", "PNG", "TIFF")

# DEVONthink: its process, its preferences, the one group my-ocr works in
DT_PROCESS: Final = "DEVONthink"
DT_DEFAULTS: Final = "com.devon-technologies.think"
DT_GROUP: Final = "/my-ocr"


@dataclass
class Outside:
    """Every outside thing my-ocr talks to, in one place -- the tests point
    each one at a stand-in."""

    dt_app: Path = Path("/Applications/DEVONthink.app")
    # DEVONthink's ABBYY OCR add-on, installed per user by DEVONthink > Install
    # Add-ons. Without it DEVONthink logs "Unable to OCR document" and its
    # `ocr file` never answers (2026-10-25: 2 x 600 s, then the scan
    # was filed as FAILED for what was the engine's fault).
    dt_ocr_helper: Path = Path.home() / "Library/Application Support/DEVONthink/Abbyy/DTOCRHelper.app"
    osascript: str = "/usr/bin/osascript"
    # osascript gets OCR_TIMEOUT plus this before it is killed: AppleScript's own
    # 'with timeout' fires first and says so; the kill is for a DEVONthink that
    # no longer answers at all.
    osa_grace: int = 30
    trash_dir: Path = Path.home() / ".Trash"
    player: str = "/usr/bin/afplay"
    # the site's values for every tool (read_site); none = the neutral ones
    site_conf: Path = Path("/LINKS/default/site.conf")


EXT = Outside()


# --- 1. output, errors -----------------------------------------------------

class OcrError(Exception):
    """The tool's one failure: a code naming the source line, and what to know."""

    def __init__(self, code: str, text: str) -> None:
        super().__init__(f"{code}: {text}")
        self.code = code
        self.text = text


def err(code: str, text: str) -> NoReturn:
    raise OcrError(code, text)


class _Terminated(Exception):
    """SIGTERM: a caller's time limit, launchd, kill."""


class Out:
    """Where every line goes. The narration goes to STDOUT -- my-scan runs
    my-ocr inside its own report and drops stdout under its -Q -- and errors
    and warnings to stderr. -Q silences the narration on the terminal, never
    the LOGFILE."""

    def __init__(self) -> None:
        self.quiet = False
        self.vrb = False
        self.dbg_on = False
        self.log: Optional[IO[str]] = None

    def record(self, text: str) -> None:
        if self.log is None:
            return
        stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        for line in text.splitlines() or [""]:
            self.log.write(f"{stamp} [{os.getpid()}] {line}\n")
        self.log.flush()

    def msg(self, text: str) -> None:
        self.record(text)
        if not self.quiet:
            print(text, flush=True)

    def det(self, text: str) -> None:
        if self.vrb:
            self.msg(text)

    def dbg(self, text: str) -> None:
        if self.dbg_on:
            self.msg(" ~~~ " + text)

    def warn(self, text: str) -> None:
        self.record("WARNING: " + text)
        print("WARNING: " + text, file=sys.stderr, flush=True)

    def error(self, text: str) -> None:
        self.record(text)
        print(text, file=sys.stderr, flush=True)

    def result(self, text: str) -> None:
        """What a command was asked for (status, --version): shown under -Q too."""
        self.record(text)
        print(text, flush=True)


OUT = Out()
_phase = "starting"


def phase(text: str) -> None:
    """What the run is doing now -- the Ctrl-C line names it."""
    global _phase
    _phase = text
    OUT.dbg(f"phase: {text}")


# --- 1. config -------------------------------------------------------------

DEFAULT_CONFIG: Final = '''\
## my-ocr.conf -- KEY="value" lines. my-ocr READS this file, it never runs it:
## no commands, no functions; $NAME and ${NAME} expand a key set above, or the
## environment. Searched, first found wins (my-ocr --help). This text IS the
## defaults: a file holding only the lines it changes is complete.

## where a document goes that could not be OCRed: "" = it stays where it is
## (--move-failed-to <DIR> sets it per run; my-scan passes its FAILED folder)
MOVE_FAILED_TO=""

## file names (shell patterns, space-separated) that are never OCRed and are
## left exactly where they are; "" = none
NO_OCR_FILENAME_PATTERNS="no-ocr-scan*"

## reveal the finished file in the Finder: auto = only when a terminal
## started the run, always, never
REVEAL_IN_FINDER="auto"

## seconds DEVONthink gets for ONE document before my-ocr quits it and tries
## once more; a second time is the end of the run
OCR_TIMEOUT="600"

## seconds a run waits for its turn while another one is OCRing
MUTEX_TIMEOUT="1800"

## seconds without a screenshot before a clipboard watch ends
CLIP_IDLE_TIMEOUT="300"

## my-ocr's own state: the mutex and each run's work folder (copies only --
## never an original). $DATA_BASE_DIR and $LOG_BASE_DIR are the site's
## (my-ocr --help), /var/db and /var/log without it.
STATE_DIR="$DATA_BASE_DIR/$USER/my-ocr"

## the record of every run -- it gets every line, also under -Q.
## LOG="" keeps none (-l / --log turns it on for one run)
LOGFILE="$LOG_BASE_DIR/$USER/my-ocr.log"
LOG=""

## where a STUCK alert also leaves a file, so it is still there tomorrow
STUCK_MARKER_DIR="$HOME/Desktop"

## the command an alert leaves through: a name found on the PATH, or a path.
## Called as  <it> -- <subject> <text>  for a notification, and with
## --mail <subject> <body>  behind those for a mail too
NOTIFY_CMD="my-notify"
'''

Reveal = Literal["auto", "always", "never"]


@dataclass(frozen=True)
class Settings:
    """The config, parsed: every key typed, every default from DEFAULT_CONFIG."""

    files: Tuple[Path, ...]
    move_failed_to: str
    no_ocr_patterns: Tuple[str, ...]
    reveal: Reveal
    ocr_timeout: int
    mutex_timeout: int
    clip_idle_timeout: int
    state_dir: Path
    logfile: Path
    log: bool
    stuck_marker_dir: Path
    notify_cmd: str
    keep_originals: bool = False            # --keep-originals: this run's, no key

    def __post_init__(self) -> None:
        assert self.ocr_timeout > 0 and self.mutex_timeout >= 0 and self.clip_idle_timeout > 0, "checked where the config is read"


@dataclass(frozen=True)
class Site:
    """The site's values for every tool (EXT.site_conf); the defaults are the
    neutral ones a host without that file runs on."""

    data_base_dir: str = "/var/db"
    log_base_dir: str = "/var/log"
    config_search_dir: str = ""      # "" = no site directory is searched


def read_site() -> Site:
    """EXT.site_conf, parsed -- plain KEY="value" lines, never run, nothing
    expanded. Absent: the neutral Site. There but unreadable: an error, never
    the fallback -- this user would keep its state apart from everyone else's."""
    p = EXT.site_conf
    if not p.exists():
        return Site()
    try:
        text = p.read_text(encoding="utf-8")
    except OSError as e:
        err("00001", f"cannot read {p}: {e.strerror} -- the site's directories for every tool")
    for n, line in enumerate(text.splitlines(), 1):
        if not line.strip().startswith("#") and ("$" in line or "`" in line):
            err("00002", f"{p}:{n}: plain values only -- no $NAME, no $(...)")
    names: Dict[str, str] = {}
    read_config_text(text, str(p), names)
    neutral = Site()
    return Site(data_base_dir=names.get("DATA_BASE_DIR", neutral.data_base_dir),
                log_base_dir=names.get("LOG_BASE_DIR", neutral.log_base_dir),
                config_search_dir=names.get("CONFIG_SEARCH_DIR", neutral.config_search_dir))


def config_search_paths(site: Site) -> List[Path]:
    """Where the config is looked for, in order (after $MY_OCR_CONFIG and --config)."""
    d = [Path(site.config_search_dir) / n for n in (f"{SCRIPT_NAME}.conf", SCRIPT_NAME)] if site.config_search_dir else []
    return d + [Path.home() / f".{SCRIPT_NAME}.conf", Path("/etc") / f"{SCRIPT_NAME}.conf",
                Path("/usr/local/etc") / f"{SCRIPT_NAME}.conf"]


_KEY_LINE: Final = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)=(.*)$")
_NAME_REF: Final = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")


def _expand(text: str, names: Dict[str, str], where: str) -> str:
    if "$(" in text or "`" in text:
        err("00003", f"{where}: a command substitution -- my-ocr reads its config, it never runs it")

    def one(m: re.Match[str]) -> str:
        name = m.group(1) or m.group(2)
        if name in names:
            return names[name]
        if name in os.environ:
            return os.environ[name]
        if name == "USER":
            return getpass.getuser()
        if name == "HOME":
            return str(Path.home())
        err("00004", f"{where}: ${name} is not set (a key above, or the environment)")

    return _NAME_REF.sub(one, text)


def parse_value(raw: str, names: Dict[str, str], where: str) -> str:
    """One shell word: unquoted, "double" ($ expanded) and 'single' parts, a
    leading ~ as $HOME, then nothing but a # comment."""
    out: List[str] = []
    i = 0
    while i < len(raw):
        c = raw[i]
        if c == "'":
            j = raw.find("'", i + 1)
            if j < 0:
                err("00005", f"{where}: a ' is not closed")
            out.append(raw[i + 1:j])
            i = j + 1
        elif c == '"':
            j = i + 1
            part: List[str] = []
            while j < len(raw) and raw[j] != '"':
                if raw[j] == "\\" and j + 1 < len(raw) and raw[j + 1] in '"\\$`':
                    j += 1
                part.append(raw[j])
                j += 1
            if j >= len(raw):
                err("00006", f"{where}: a \" is not closed")
            out.append(_expand("".join(part), names, where))
            i = j + 1
        elif c in " \t":
            rest = raw[i:].strip()
            if rest and not rest.startswith("#"):
                err("00007", f"{where}: more than one word -- quote the value")
            break
        else:
            m = re.match(r"[^'\" \t]+", raw[i:])
            assert m is not None, "c is none of the characters the word stops at"
            word = m.group(0)
            i += len(word)
            if not out and (word == "~" or word.startswith("~/")):
                word = str(Path.home()) + word[1:]
            out.append(_expand(word, names, where))
    return "".join(out)


def read_config_text(text: str, where: str, names: Dict[str, str]) -> List[str]:
    """Add the KEY=value lines of `text` to `names`; return the keys it set."""
    keys: List[str] = []
    for n, line in enumerate(text.splitlines(), 1):
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        m = _KEY_LINE.match(s)
        if m is None:
            err("00008", f"{where}:{n}: not a KEY=\"value\" line -- my-ocr reads its config, it never runs it: {s[:60]}")
        names[m.group(1)] = parse_value(m.group(2), names, f"{where}:{n}")
        keys.append(m.group(1))
    return keys


def _seconds(value: str, key: str, where: str, least: int) -> int:
    if not value.isdigit() or int(value) < least:
        err("00009", f"{where}: {key}=\"{value}\" -- a whole number of seconds, at least {least}")
    return int(value)


def load_settings(override: Optional[str]) -> Settings:
    """The defaults, then the first config found on top -- a host with none
    runs on the defaults."""
    phase("reading the config")
    site = read_site()
    # the bases the defaults are written in -- set here, so an exported
    # variable of the same name never takes their place
    names: Dict[str, str] = {"DATA_BASE_DIR": site.data_base_dir, "LOG_BASE_DIR": site.log_base_dir}
    defaults = read_config_text(DEFAULT_CONFIG, "the built-in defaults", names)
    chosen = override or os.environ.get("MY_OCR_CONFIG")
    found: Optional[Path] = None
    if chosen:
        if not Path(chosen).is_file():
            err("00010", f"config '{chosen}' not found (--config / $MY_OCR_CONFIG)")
        found = Path(chosen)
    else:
        found = next((p for p in config_search_paths(site) if p.is_file()), None)
    files: Tuple[Path, ...] = ()
    if found is not None:
        try:
            text = found.read_text(encoding="utf-8")
        except OSError as e:
            err("00011", f"cannot read the config {found}: {e.strerror}")
        for key in read_config_text(text, str(found), names):
            if key not in defaults:
                OUT.warn(f"{found}: {key} is not a my-ocr setting -- ignored ('{SCRIPT_NAME} --create-config' lists them)")
        files = (found,)
    where = str(found) if found is not None else "the built-in defaults"
    reveal = names["REVEAL_IN_FINDER"]
    if reveal not in ("auto", "always", "never"):
        err("00012", f"{where}: REVEAL_IN_FINDER=\"{reveal}\" -- auto, always or never")
    log = names["LOG"]
    if log not in ("", "0", "1"):
        err("00013", f"{where}: LOG=\"{log}\" -- \"1\" (on) or \"\" (off)")
    return Settings(
        files=files,
        move_failed_to=names["MOVE_FAILED_TO"],
        no_ocr_patterns=tuple(names["NO_OCR_FILENAME_PATTERNS"].split()),
        reveal="always" if reveal == "always" else "never" if reveal == "never" else "auto",
        ocr_timeout=_seconds(names["OCR_TIMEOUT"], "OCR_TIMEOUT", where, 1),
        mutex_timeout=_seconds(names["MUTEX_TIMEOUT"], "MUTEX_TIMEOUT", where, 0),
        clip_idle_timeout=_seconds(names["CLIP_IDLE_TIMEOUT"], "CLIP_IDLE_TIMEOUT", where, 1),
        state_dir=Path(names["STATE_DIR"]),
        logfile=Path(names["LOGFILE"]),
        log=log == "1",
        stuck_marker_dir=Path(names["STUCK_MARKER_DIR"]),
        notify_cmd=names["NOTIFY_CMD"])


# --- 2. the PDF tools ------------------------------------------------------

def _tool(name: str) -> Optional[str]:
    """Homebrew's first: a LaunchDaemon's PATH has neither, and Apple ships none."""
    for d in ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin"):
        p = os.path.join(d, name)
        if os.access(p, os.X_OK):
            return p
    return None


PDF_TOOLS: Final = ("pdfinfo", "pdftotext", "pdftoppm", "qpdf")


def required_tools() -> Dict[str, str]:
    """pdfinfo, pdftotext, pdftoppm, qpdf: a result nothing has checked never replaces an
    original, so a host without them refuses to start."""
    found = {n: _tool(n) for n in PDF_TOOLS}
    missing = [n for n, p in found.items() if p is None]
    if missing:
        err("00014", f"{', '.join(missing)} not found -- every result is checked with them before it "
                     f"replaces an original (brew install poppler qpdf)")
    return {n: p for n, p in found.items() if p is not None}


def _run(argv: Sequence[str], timeout: float = 120) -> subprocess.CompletedProcess[str]:
    return subprocess.run(list(argv), capture_output=True, text=True, errors="replace", timeout=timeout)


@dataclass(frozen=True)
class PdfFacts:
    """What pdfinfo says about a file; parses=False when it does not read it.
    `restricted`: it opens for everybody, its publisher forbids changes;
    `locked`: it opens with its password only (parses is False then)."""

    parses: bool
    pages: Optional[int]
    producer: str
    restricted: bool
    locked: bool = False


def pdf_facts(tools: Dict[str, str], path: Path) -> PdfFacts:
    r = _run([tools["pdfinfo"], str(path)])
    if r.returncode != 0:
        return PdfFacts(False, None, "", False, locked="password" in r.stderr)
    info: Dict[str, str] = {}
    for line in r.stdout.splitlines():
        k, sep, v = line.partition(":")
        if sep and k not in info:
            info[k.strip()] = v.strip()
    pages = info.get("Pages", "")
    return PdfFacts(True, int(pages) if pages.isdigit() else None, info.get("Producer", ""),
                    info.get("Encrypted", "no") != "no")


def file_type(path: Path) -> str:
    """The first word of `file --brief`: PDF, JPEG, PNG, TIFF, ..."""
    r = _run(["/usr/bin/file", "--brief", str(path)])
    words = r.stdout.split()
    return words[0] if r.returncode == 0 and words else ""


def text_chars(tools: Dict[str, str], path: Path) -> int:
    r = _run([tools["pdftotext"], str(path), "-"])
    return len("".join(r.stdout.split())) if r.returncode == 0 else 0


# qpdf exit codes: 0 clean, 3 warnings only (not damage), anything else error
_QPDF_OK: Final = (0, 3)


def qpdf_check(tools: Dict[str, str], path: Path) -> int:
    """qpdf's exit code, which is GRADED: 0 clean, 3 warnings only, anything
    else real damage. qpdf walks every object and stream; pdfinfo reads only
    the trailer and the page tree, so a mangled body passes it."""
    return _run([tools["qpdf"], "--check", str(path)], timeout=300).returncode


@dataclass(frozen=True)
class Verdict:
    """The result check: refused (why), or usable -- and whether it holds no text."""

    why: str = ""
    no_text: bool = False
    notes: Tuple[str, ...] = ()

    @property
    def usable(self) -> bool:
        return not self.why


def verify_result(tools: Dict[str, str], result: Path, pages_in: Optional[int]) -> Verdict:
    """Look at the result while the original is still there: from here on the
    result REPLACES it.

    PAGES are what matters: a truncated or half-recognised result comes back
    with fewer pages than went in, and nothing else notices. MORE pages is not
    a failure (the OCR splits a sheet it takes for several pages). NO TEXT is
    not a failure either: everything else here is the evidence that the OCR
    ran correctly, and a page with nothing to recognise -- a photograph, a
    blank sheet -- is a finding about the DOCUMENT."""
    facts = pdf_facts(tools, result)
    if not facts.parses:
        return Verdict(why="it does not parse as a PDF")
    if facts.pages is None:
        return Verdict(why="its page count cannot be read")
    if pages_in is not None and facts.pages < pages_in:
        return Verdict(why=f"it LOST pages -- {pages_in} went in, {facts.pages} came out")
    notes: List[str] = []
    q = qpdf_check(tools, result)
    if q == 3:
        notes.append("qpdf reports warnings (not damage)")
    elif q != 0:
        return Verdict(why=f"qpdf reports it as structurally damaged (exit {q})")
    if pages_in is not None and facts.pages > pages_in:
        notes.append(f"the OCR split pages -- {pages_in} in, {facts.pages} out")
    return Verdict(no_text=text_chars(tools, result) == 0, notes=tuple(notes))


# macOS copyfile(3) flags (<copyfile.h>): carry extended attributes (Finder
# tags, FinderInfo, comments), ACLs, mode, flags, mtime and birthtime onto a
# replacement file before os.replace(). Python's shutil.copystat drops
# extended attributes and birthtime on macOS.
_COPYFILE_ACL: Final = 1 << 0
_COPYFILE_STAT: Final = 1 << 1
_COPYFILE_XATTR: Final = 1 << 2
_COPYFILE_METADATA: Final = _COPYFILE_ACL | _COPYFILE_STAT | _COPYFILE_XATTR

_CopyfileFn = Callable[[bytes, bytes, Optional[int], int], int]
_copyfile_fn: Optional[_CopyfileFn] = None
_copyfile_loaded = False


def _mac_copyfile(src: Path, dst: Path, flags: int) -> Tuple[int, int]:
    """Call macOS copyfile(3); returns (rc, errno), or (-1, ENOSYS) if absent."""
    global _copyfile_fn, _copyfile_loaded
    if not _copyfile_loaded:
        _copyfile_loaded = True
        try:
            lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
            proto = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_char_p, ctypes.c_char_p,
                                     ctypes.c_void_p, ctypes.c_uint32, use_errno=True)
            _copyfile_fn = cast(_CopyfileFn, proto(("copyfile", lib)))
        except (OSError, AttributeError):
            _copyfile_fn = None
    if _copyfile_fn is None:
        return -1, errno.ENOSYS
    ctypes.set_errno(0)
    rc = _copyfile_fn(os.fsencode(src), os.fsencode(dst), None, flags)
    return rc, ctypes.get_errno()


def copy_metadata(src: Path, dst: Path) -> None:
    """Carry `src`'s metadata onto `dst`: extended attributes (including Finder
    tags), ACLs, mode, flags, mtime and birthtime.

    Tries one copyfile(3) COPYFILE_METADATA call first; if the volume refuses a
    part (e.g. ACLs on a network share), applies xattrs, ACLs and stat
    individually so one missing feature does not drop the others, falling back
    to shutil.copystat. A failed xattr copy warns rather than losing tags
    silently."""
    rc, errnum = _mac_copyfile(src, dst, _COPYFILE_METADATA)
    if rc == 0:
        return
    if errnum != errno.ENOSYS:
        xrc, xerr = _mac_copyfile(src, dst, _COPYFILE_XATTR)
        if xrc != 0 and xerr not in (errno.ENOTSUP, errno.EOPNOTSUPP):
            OUT.warn(f"could not preserve extended attributes of '{src.name}': {os.strerror(xerr)}")
        _mac_copyfile(src, dst, _COPYFILE_ACL)
        if _mac_copyfile(src, dst, _COPYFILE_STAT)[0] == 0:
            return
    with contextlib.suppress(OSError):
        shutil.copystat(str(src), str(dst))


def _remove_temp(path: Path) -> None:
    """Remove a temp file, clearing immutable flags if it inherited them."""
    if not os.path.lexists(path):
        return
    try:
        path.unlink()
    except OSError:
        if hasattr(os, "chflags"):
            with contextlib.suppress(OSError):
                os.chflags(str(path), 0)
        with contextlib.suppress(OSError):
            path.unlink()


def tag_producer(tools: Dict[str, str], path: Path, producer: str) -> str:
    """Write `producer` into the PDF's /Producer, in place; "" = done, else why not.

    qpdf's JSON round trip, not a rewrite: the page content is copied through
    untouched and the file grows by the metadata alone (Ghostscript would stamp
    its own /Producer over it). It overwrites a document, so it installs only
    on proof -- the copy parses, kept every page, and qpdf calls it sound --
    and through a rename, so no reader ever sees half a file."""
    import json
    before = pdf_facts(tools, path).pages
    if before is None:
        return "its page count cannot be read"
    work = path.with_name(f".{path.name}.my-ocr-tag.{os.getpid()}")
    js, new = work.with_suffix(".json"), work.with_suffix(".new")
    try:
        if _run([tools["qpdf"], str(path), "--json-output", str(js)], timeout=300).returncode not in _QPDF_OK:
            return "qpdf could not read it as JSON"
        try:
            d = json.loads(js.read_text(encoding="utf-8"))
            objs = d["qpdf"][1]
            trailer = objs["trailer"]["value"]
            ref = trailer.get("/Info")
            if isinstance(ref, str) and f"obj:{ref}" in objs and isinstance(objs[f"obj:{ref}"].get("value"), dict):
                objs[f"obj:{ref}"]["value"]["/Producer"] = "u:" + producer
            else:
                hdr = d["qpdf"][0]
                nid = int(hdr.get("maxobjectid", 0)) + 1
                hdr["maxobjectid"] = nid
                objs[f"obj:{nid} 0 R"] = {"value": {"/Producer": "u:" + producer}}
                trailer["/Info"] = f"{nid} 0 R"
            js.write_text(json.dumps(d), encoding="utf-8")
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            return "could not set /Producer in qpdf's JSON"
        if _run([tools["qpdf"], str(path), f"--update-from-json={js}", str(new)], timeout=300).returncode not in _QPDF_OK:
            return "qpdf could not write the tagged copy"
        after = pdf_facts(tools, new)
        if after.pages != before:
            return f"the tagged copy has {after.pages if after.pages is not None else 'no readable'} page(s), not {before}"
        if qpdf_check(tools, new) not in _QPDF_OK:
            return "the tagged copy does not survive qpdf --check"
        if producer not in after.producer:
            return f"the tagged copy reads Producer '{after.producer}'"
        copy_metadata(path, new)
        os.replace(str(new), str(path))
        return ""
    except OSError as e:
        return f"{e.strerror or e}"
    finally:
        for p in (js, new):
            _remove_temp(p)


# --- 3. DEVONthink ---------------------------------------------------------

# Every call is one osascript run with the paths as ARGUMENTS -- never pasted
# into the script text, so no name can break or change the script. Each one
# answers on one tab-separated line: OK ... or ERR <number> <message>. The tab
# is `sep`, made OUTSIDE the tell block: inside it, the word `tab` is one of
# DEVONthink's own terms, and "OK" & tab & "0" came back as "OKtab0" (seen
# 2026-10-24).
# The group must be NAMED: without one, DEVONthink opens a group SELECTOR
# dialog and waits for a click nobody makes.
# A DEVONthink that the call itself starts answers before its databases are
# open: "Can't get inbox." (-1728, 2026-10-25, the first call after
# launch). So every script that reaches the Inbox first waits for it -- up to
# 60 s, after which the Inbox call fails and says so.
_AS_WAIT_INBOX: Final = '''\
        repeat 60 times
          try
            get inbox
            exit repeat
          on error number -1728
            delay 1
          end try
        end repeat
'''

_AS_OCR: Final = '''\
-- my-ocr:ocr
on run argv
  set sep to character id 9
  set inPath to item 1 of argv
  set outDir to item 2 of argv
  set secs to (item 3 of argv) as integer
  try
    with timeout of secs seconds
      tell application id "DNtp"
''' + _AS_WAIT_INBOX + '''        set g to create location "''' + DT_GROUP + '''" in inbox
        set r to ocr file inPath to g waiting for reply true
        if r is missing value then return "ERR" & sep & "0" & sep & "DEVONthink's OCR returned no document"
        set u to uuid of r
        set p to export record r to outDir DEVONtech_Storage false
        delete record r
        if (get record with uuid u) is missing value then
          set gone to "deleted"
        else
          set gone to "KEPT"
        end if
        return "OK" & sep & p & sep & u & sep & gone
      end tell
    end timeout
  on error m number n
    return "ERR" & sep & n & sep & m
  end try
end run
'''

# What a run killed in the middle left in my-ocr's own group -- that group
# only, never another record. The children are read ONCE (`get`) and deleted
# from that list: a loop over the live `children of g` shifts under its own
# deletes -- "Can't get item 2 of every child" (2026-10-25, two
# leftovers).
_AS_SWEEP: Final = '''\
-- my-ocr:sweep
on run argv
  set sep to character id 9
  try
    with timeout of 120 seconds
      tell application id "DNtp"
''' + _AS_WAIT_INBOX + '''        if not (exists record at "''' + DT_GROUP + '''" in inbox) then return "OK" & sep & "0"
        set g to get record at "''' + DT_GROUP + '''" in inbox
        set kids to get children of g
        set n to count of kids
        repeat with i from 1 to n
          delete record (item i of kids)
        end repeat
        return "OK" & sep & n
      end tell
    end timeout
  on error m number n
    return "ERR" & sep & n & sep & m
  end try
end run
'''

_AS_QUIT: Final = '''\
-- my-ocr:quit
on run argv
  set sep to character id 9
  try
    with timeout of 60 seconds
      tell application id "DNtp" to quit
    end timeout
    return "OK"
  on error m number n
    return "ERR" & sep & n & sep & m
  end try
end run
'''

# AppleScript's error numbers that say something about DEVONthink or the
# machine, not about the document: the run stops on them instead of filing
# every following document under FAILED.
OSA_NOT_AUTHORIZED: Final = -1743     # macOS Automation consent missing
OSA_TIMED_OUT: Final = -1712          # 'with timeout' expired
OSA_ENGINE_GONE: Final = (-600, -609, -903, -10810)   # not running / connection lost / cannot launch


@dataclass(frozen=True)
class Answer:
    """One osascript call: ok and its fields, or the error number and text."""

    ok: bool
    fields: Tuple[str, ...] = ()
    number: int = 0
    text: str = ""
    timed_out: bool = False


def osa(script: str, args: Sequence[str], timeout: int) -> Answer:
    try:
        r = subprocess.run([EXT.osascript, "-", *args], input=script, capture_output=True, text=True,
                           errors="replace", timeout=timeout + EXT.osa_grace)
    except subprocess.TimeoutExpired:
        return Answer(False, timed_out=True, number=OSA_TIMED_OUT,
                      text=f"no answer from DEVONthink in {timeout + EXT.osa_grace}s -- osascript was stopped")
    line = r.stdout.strip().splitlines()[-1] if r.stdout.strip() else ""
    parts = tuple(line.split("\t"))
    if r.returncode == 0 and parts[:1] == ("OK",):
        return Answer(True, fields=parts[1:])
    if r.returncode == 0 and parts[:1] == ("ERR",) and len(parts) >= 3:
        try:
            number = int(parts[1])
        except ValueError:
            number = 0
        return Answer(False, number=number, text="\t".join(parts[2:]), timed_out=number == OSA_TIMED_OUT)
    detail = (r.stderr.strip() or r.stdout.strip() or "no output").splitlines()[-1]
    return Answer(False, number=1, text=f"osascript rc {r.returncode}: {detail}")


def engine_problem(a: Answer) -> str:
    """Why the RUN cannot go on, from an answer -- "" when the answer is about
    one document."""
    if a.number == OSA_NOT_AUTHORIZED:
        return ("macOS does not let my-ocr control DEVONthink -- allow it once: System Settings > "
                "Privacy & Security > Automation, or run 'my-ocr <file>' in a terminal on this Mac "
                f"and answer the dialog [{a.number}: {a.text}]")
    if a.number in OSA_ENGINE_GONE:
        return f"DEVONthink cannot be reached [{a.number}: {a.text}]"
    if a.number == 1:
        return f"DEVONthink could not be asked [{a.text}]"
    return ""


# --- 3. the second reader ----------------------------------------------------

# ABBYY takes a label on a dark box, a business card or a photographed parcel
# for a picture and finds no text in it; macOS reads them (Vision, on this Mac,
# nothing leaves it). It also reads what a QR or bar code SAYS. So a page the
# OCR found less than THIN_PAGE characters on is read again; a page of ordinary
# text never is. 400, not 100: of a printed box the OCR made 174 characters,
# nearly all mangled, where macOS read 900.
THIN_PAGE: Final = 400
READS_MORE: Final = 1.5             # how much more macOS must have read for its lines to be added
READER_BATCH: Final = 8             # pages per osascript call
READER_LONG_EDGE: Final = 4000      # pixels a page is rendered to: 340 dpi for A4

# A page may hold a text, plenty of it, that nobody can search. Two kinds:
#   scrambled  a PDF whose font lacks the table from its glyphs to letters
#              gives the glyphs' numbers: "&RQWDFW" for "Contact", control
#              characters where the blanks are; or signs of a private alphabet
#   garbled    the OCR took print lying on its side -- a drawing's title block,
#              its measures -- for level lines: "gggs 8 1 O Z"
# my-docs has the same three (SIGN, words_read, garbled) to find such documents.
SIGN: Final = re.compile("[\x01-\x08\x0e-\x1f\x7f-\x9f\ue000-\uf8ff\ufffd]")
SCRAMBLED_LEAST: Final = 30         # characters scrambled: fewer is a logo, a bullet
SCRAMBLED_SHARE: Final = 0.25       # .. and this share of the page
GARBLED_LEAST: Final = 100          # letters and digits an OCRed page needs to be judged
GARBLED_SHARE: Final = 0.65         # .. less than this share of them in words: garbled. Of 15 such pages looked at, macOS read lines missing on all


def words_read(text: str) -> List[str]:
    """TEXT's words a person can read: three letters or digits or more -- not one sign four times on end (a hatched
    wall is "RRRRRR"), and nothing scrambled."""
    if SIGN.search(text):
        text = " ".join(w for w in re.split(r"[ \t\r\n\f]+", text) if not SIGN.search(w))
    return [w for w in re.findall(r"[^\W_]{3,}", text) if not re.search(r"(.)\1\1\1", w)]


def garbled(page: str, ocred: bool) -> bool:
    """Is PAGE's text one nobody can search? Bullets of a private alphabet before a word are none; short words and
    lone digits count against an OCRed page only: a PDF made of text holds what its author wrote, tables too."""
    if SIGN.search(page):
        bad = 0
        for w in re.split(r"[ \t\r\n\f]+", page):
            if SIGN.search(w):
                core = re.sub(rf"^{SIGN.pattern}+|{SIGN.pattern}+$", "", w)
                bad += len(w) if SIGN.search(core) or (not core and len(w) >= 4) else 0
        if bad >= SCRAMBLED_LEAST and bad >= SCRAMBLED_SHARE * len("".join(page.split())):
            return True
    if not ocred:
        return False
    letters = sum(map(len, re.findall(r"[^\W_]+", page)))
    return letters >= GARBLED_LEAST and sum(map(len, words_read(page))) < GARBLED_SHARE * letters


def lines_missing(lines: Sequence[Words], text: str) -> List[Words]:
    """LINES, read on a garbled page, without those TEXT, the page's own, has: most of their words are in it."""
    have = {w.lower() for w in words_read(text)}
    out: List[Words] = []
    for one in lines:
        words = words_read(one.text)
        if sum(len(w) for w in words if w.lower() not in have) * 2 > sum(map(len, words)):
            out.append(one)
    return out


def numbers_missing(old: str, new: str) -> List[str]:
    """The numbers of OLD, a garbled page's own text, that NEW, macOS's for it, has not -- a serial, a part's number: five
    digits or more, however they are spaced or dashed in NEW. A page whose letters are scrambled has none to tell: its
    digits are glyphs' numbers. Nor is one digit four times on end a number (a hatched wall is "1111111")."""
    if garbled(old, False):
        return []
    have = re.sub(r"[\s./-]", "", new).lower()
    found = [w.strip("./-") for w in re.findall(r"(?<![^\W_])[A-Za-z0-9][A-Za-z0-9./-]*(?![^\W_])", old)]
    return [w for w in dict.fromkeys(found) if sum(ch.isdigit() for ch in w) >= 5 and not re.search(r"(.)\1\1\1", w)
            and re.sub(r"[./-]", "", w).lower() not in have]


# One argument per picture; one JSON object per picture comes back:
#   lines  [text, 6 numbers]            the page turned the way most of it reads
#   codes  [text or null, base64 of a QR code's raw bytes, its version, 6 numbers]
# The 6 numbers are three corners (bottom left, bottom right, top left; 0..1,
# from the bottom left of the page as it was TURNED: a page scanned lying on its
# side gets its words as level lines, in reading order, not where the ink
# stands -- pdftotext, and all that reads through it, breaks a line that runs
# upwards into its words, last line first.
_JS_READ: Final = '''\
// my-ocr:read
ObjC.import('Vision'); ObjC.import('Foundation')
function corners(b) {
  return [b.bottomLeft, b.bottomRight, b.topLeft].flatMap(p => [p.x, p.y])
}
function look(path, o, requests) {
  const h = $.VNImageRequestHandler.alloc.initWithURLOrientationOptions($.NSURL.fileURLWithPath(path), o, $())
  const e = Ref()
  if (!h.performRequestsError($(requests), e)) throw new Error('macOS could not read the page: ' + ObjC.unwrap(e[0].localizedDescription))
}
function run(argv) {
  return JSON.stringify(argv.map(path => {
    let lines = [], most = 0, best = 1
    for (const o of [1, 3, 6, 8]) {
      const t = $.VNRecognizeTextRequest.alloc.init
      t.recognitionLevel = 0
      t.usesLanguageCorrection = true
      t.automaticallyDetectsLanguage = true
      look(path, o, [t])
      const found = []
      for (let i = 0; i < t.results.count; i++) {
        const c = t.results.objectAtIndex(i).topCandidates(1).objectAtIndex(0)
        if (c.confidence >= 0.5) found.push([ObjC.unwrap(c.string), ...corners(t.results.objectAtIndex(i))])
      }
      const n = found.reduce((a, l) => a + l[0].replace(/\\s/g, '').length * (l[3] - l[1] > Math.abs(l[4] - l[2]) ? 1 : 0.5), 0)
      if (n > most) { most = n; lines = found; best = o }
    }
    const b = $.VNDetectBarcodesRequest.alloc.init
    look(path, best, [b])
    const codes = []
    for (let i = 0; i < b.results.count; i++) {
      const c = b.results.objectAtIndex(i)
      let raw = '', version = 0
      if (ObjC.unwrap(c.symbology) === 'VNBarcodeSymbologyQR') {
        try {
          raw = ObjC.unwrap(c.payloadData.base64EncodedStringWithOptions(0))
          version = Number(c.barcodeDescriptor.symbolVersion)
        } catch (e) { raw = '' }
      }
      const text = ObjC.unwrap(c.payloadStringValue)
      codes.push([text === undefined ? null : text, raw, version, ...corners(c)])
    }
    return {lines, codes}
  }))
}
'''


@dataclass(frozen=True)
class Words:
    """One line of text and where it stands: bottom left, bottom right and top
    left corner, 0..1 from the bottom left of the page as it reads."""

    text: str
    at: Tuple[float, ...]


@dataclass(frozen=True)
class PageRead:
    """What macOS read on one page: its lines, and what its codes say."""

    lines: Tuple[Words, ...]
    codes: Tuple[Words, ...]


def qr_bytes(raw: bytes, version: int) -> bytes:
    """What a QR code says, from its raw bit stream -- for a code whose bytes
    are no UTF-8: macOS gives no text for one (a parcel label of 219 bytes,
    0xFF between its fields, umlauts in the PC's old code page). Segments of
    digits, of capitals and of bytes; anything else ends it."""
    bits = "".join(f"{b:08b}" for b in raw)
    size = 0 if version < 10 else 1 if version < 27 else 2
    capitals = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ $%*+-./:"
    out, at = b"", 0

    def take(n: int) -> int:
        nonlocal at
        at += n
        return int(bits[at - n:at].ljust(n, "0") or "0", 2)

    while at + 4 <= len(bits):
        mode = take(4)
        if mode == 1:
            n = take((10, 12, 14)[size])
            while n > 0 and at < len(bits):
                k = min(n, 3)
                out += str(take((4, 7, 10)[k - 1])).zfill(k).encode()
                n -= k
        elif mode == 2:
            n = take((9, 11, 13)[size])
            while n > 0 and at < len(bits):
                v = take(11 if n > 1 else 6)
                pair = (v // 45, v % 45) if n > 1 else (v,)
                out += "".join(capitals[i % 45] for i in pair).encode()
                n -= 2
        elif mode == 4:
            n = min(take((8, 16, 16)[size]), (len(bits) - at) // 8)
            out += bytes(take(8) for _ in range(n))
        else:
            break
    return out


def code_text(text: Optional[str], data: bytes) -> str:
    """What a code says, as words -- "" when it says nothing a person reads (a
    stamp's or a parcel service's own data), or fewer than 4 characters."""
    if text is not None and not re.search(r"[\x00-\x08\x0e-\x1f\x7f-\x9f\ufffd]", text):
        said = " ".join(text.split())
        return said if len(said) >= 4 else ""
    if text is not None:
        data = text.encode("latin-1", "replace")
    if not data or sum(32 <= b < 127 for b in data) < 0.6 * len(data):
        return ""
    words: List[str] = []
    for part in re.findall(rb"[\x20-\x7e\x80-\xa5\xc0-\xfe]{3,}", data):
        field_ = part.decode("cp437" if re.search(rb"[\x80-\x9f]", part) else "latin-1").strip()
        if len(re.findall(r"\w", field_)) >= 3 and sum(c < "\x7f" for c in field_) >= 0.7 * len(field_):
            words.append(field_)
    return " ".join(words)


def read_pictures(pictures: Sequence[Path]) -> List[PageRead]:
    """macOS's reading of each picture, with one retry on timeout. Raises ValueError with the reason."""
    import base64
    import json
    argv = [EXT.osascript, "-l", "JavaScript", "-", *map(str, pictures)]
    count = len(pictures)
    retried = False
    while True:
        try:
            r = subprocess.run(argv, input=_JS_READ, capture_output=True, text=True,
                               errors="replace", timeout=60 + 30 * count)
            break
        except subprocess.TimeoutExpired as e:
            reason = f"macOS did not finish reading in {e.timeout:.0f}s"
            if retried:
                raise ValueError(reason) from e
            OUT.msg(f"    > {reason} -- retrying {count} {'page' if count == 1 else 'pages'} once")
            retried = True
    if r.returncode != 0:
        raise ValueError((r.stderr.strip() or "osascript gave no reason").splitlines()[-1] + f" [rc {r.returncode}]")
    out: List[PageRead] = []
    try:
        for page in json.loads(r.stdout):
            lines = tuple(Words(str(ln[0]), tuple(float(v) for v in ln[1:7])) for ln in page["lines"])
            codes: Dict[str, Words] = {}
            for text, raw, version, *at in page["codes"]:
                said = code_text(text, b"" if text is not None else qr_bytes(base64.b64decode(raw), int(version)))
                if said:
                    codes.setdefault(said, Words(said, tuple(float(v) for v in at)))
            out.append(PageRead(lines, tuple(codes.values())))
    except (KeyError, TypeError, IndexError) as e:
        raise ValueError(f"macOS's answer is not understood ({type(e).__name__})") from e
    if len(out) != count:
        raise ValueError(f"macOS answered for {len(out)} page(s), not {count}")
    return out


def words_pdf(pages: Sequence[Tuple[Tuple[int, int], Sequence[Words]]]) -> bytes:
    """A PDF of INVISIBLE text (render mode 3), one page per (width, height)
    and its words, each on its place: laid over the pages it was read from, it
    makes them searchable and changes nothing that is seen.

    Whoever reads the text back (pdftotext, a search) goes by where each letter
    stands, so two things are bent for them: a line runs along the page's edge
    even where the paper lay askew -- a tilted one comes back as single letters
    -- and its letters are never closer than a third of their size: closer ones
    count as printed twice, and "MÜLLER" came back as "MÜL ER"."""
    objs: List[bytes] = [
        b"", b"",       # the catalogue and the page tree, once the pages are known
        b"<< /Type /Font /Subtype /Type0 /BaseFont /Helvetica /Encoding /Identity-H "
        b"/DescendantFonts [4 0 R] /ToUnicode 6 0 R >>",
        b"<< /Type /Font /Subtype /CIDFontType2 /BaseFont /Helvetica /CIDToGIDMap /Identity /DW 500 "
        b"/CIDSystemInfo << /Registry (Adobe) /Ordering (Identity) /Supplement 0 >> /FontDescriptor 5 0 R >>",
        b"<< /Type /FontDescriptor /FontName /Helvetica /Flags 4 /FontBBox [0 0 500 1000] /ItalicAngle 0 "
        b"/Ascent 800 /Descent -200 /CapHeight 800 /StemV 80 >>",
    ]

    def stream(data: bytes) -> bytes:
        return b"<< /Length %d >>\nstream\n" % len(data) + data + b"\nendstream"

    # a character's code IS its Unicode number, block by block of 256
    blocks = [b"<%02X00> <%02XFF> <%02X00>" % (i, i, i) for i in range(256)]
    groups = [blocks[i:i + 64] for i in range(0, 256, 64)]
    objs.append(stream(b"/CIDInit /ProcSet findresource begin 12 dict begin begincmap "
                       b"/CMapName /my-ocr def /CMapType 2 def "
                       b"1 begincodespacerange <0000> <FFFF> endcodespacerange\n"
                       + b"\n".join(b"%d beginbfrange\n" % len(g) + b"\n".join(g) + b"\nendbfrange" for g in groups)
                       + b"\nendcmap end end"))
    kids: List[int] = []
    for (w, h), words in pages:
        draw = [b"BT 3 Tr"]
        for one in words:
            text = "".join(c if " " <= c <= "\uffff" and not "\ud800" <= c <= "\udfff" else " " for c in one.text)
            x0, y0, x1, y1, x2, y2 = (v * (w, h)[i % 2] for i, v in enumerate(one.at))
            long_, high = ((x1 - x0) ** 2 + (y1 - y0) ** 2) ** 0.5, ((x2 - x0) ** 2 + (y2 - y0) ** 2) ** 0.5
            if not text.strip() or long_ < 1 or high < 1:
                continue
            turn = math.atan2(y1 - y0, x1 - x0)
            straight = round(turn / (math.pi / 2)) * (math.pi / 2)
            c, s = round(math.cos(straight)), round(math.sin(straight))
            size = min(high * math.cos(turn - straight), 3 * long_ / len(text))
            # from the box's middle: half the line back, a third of a letter down
            x = (x1 + x2) / 2 - c * long_ / 2 + s * 0.3 * size
            y = (y1 + y2) / 2 - s * long_ / 2 - c * 0.3 * size
            draw.append(b"/F %.2f Tf %.2f Tz %d %d %d %d %.2f %.2f Tm <%s> Tj" % (
                size, 100 * long_ / (0.5 * size * len(text)), c, s, -s, c, x, y,
                text.encode("utf-16-be").hex().encode()))
        objs.append(stream(b"\n".join([*draw, b"ET"])))
        objs.append(b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 %d %d] /Contents %d 0 R "
                    b"/Resources << /Font << /F 3 0 R >> >> >>" % (w, h, len(objs)))
        kids.append(len(objs))
    objs[0] = b"<< /Type /Catalog /Pages 2 0 R >>"
    objs[1] = b"<< /Type /Pages /Kids [%s] /Count %d >>" % (b" ".join(b"%d 0 R" % k for k in kids), len(kids))
    out = b"%PDF-1.5\n"
    offsets: List[int] = []
    for i, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + body + b"\nendobj\n"
    return (out + b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1) + b"".join(b"%010d 00000 n \n" % o for o in offsets)
            + b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, len(out)))


def in_rows(code: Words) -> List[Words]:
    """What a code says, as rows of at most 60 characters on the code's own
    place -- one row of 200 would be too narrow to be read back."""
    import textwrap
    rows = textwrap.wrap(code.text, 60)
    x0, y0, x1, y1, x2, y2 = code.at
    out: List[Words] = []
    for k, row in enumerate(rows):
        lo, hi = 1 - (k + 1) / len(rows), 1 - k / len(rows)
        out.append(Words(row, (x0 + (x2 - x0) * lo, y0 + (y2 - y0) * lo, x1 + (x2 - x0) * lo, y1 + (y2 - y0) * lo,
                               x0 + (x2 - x0) * hi, y0 + (y2 - y0) * hi)))
    return out


@dataclass(frozen=True)
class Second:
    """What the second reader did: the document with its words (None: it found
    nothing to add), and that in words -- or why it could not read."""

    made: Optional[Path] = None
    said: str = ""
    failed: bool = False
    again: bool = False                 # pages with a garbled text were among those it read


def page_texts(tools: Dict[str, str], doc: Path) -> List[str]:
    """Each page's text; [] when nothing says."""
    r = _run([tools["pdftotext"], str(doc), "-"])
    count = pdf_facts(tools, doc).pages
    if r.returncode != 0 or count is None:
        return []
    return (r.stdout.split("\f") + [""] * count)[:count]


def readable(texts: Sequence[str]) -> int:
    """How many letters and digits of TEXTS stand in words a person can read."""
    return sum(len(w) for x in texts for w in words_read(x))


def page_place(objs: Dict[str, Any], page: Dict[str, Any]) -> Tuple[float, ...]:
    """The matrix from a picture of PAGE, one of OBJS (qpdf's JSON), its corners (0, 0) and (1, 1), to the page itself: its
    CropBox, turned as its /Rotate says."""
    def held(key: str) -> Any:
        at = page
        while key not in at and "/Parent" in at:          # a page has what the tree above it says
            at = objs[f"obj:{at['/Parent']}"]["value"]
        return json_value(objs, at.get(key))

    def box(key: str) -> Optional[List[float]]:
        x = held(key)
        if not isinstance(x, list):
            return None
        n = [float(json_value(objs, v)) for v in cast("List[Any]", x)]
        return [min(n[0], n[2]), min(n[1], n[3]), max(n[0], n[2]), max(n[1], n[3])]
    media = box("/MediaBox") or [0.0, 0.0, 612.0, 792.0]
    crop = box("/CropBox") or media
    x0, y0, x1, y1 = max(crop[0], media[0]), max(crop[1], media[1]), min(crop[2], media[2]), min(crop[3], media[3])
    if x1 <= x0 or y1 <= y0:
        x0, y0, x1, y1 = media
    wide, high = x1 - x0, y1 - y0
    return {90: (0, high, -wide, 0, x1, y0), 180: (-wide, 0, 0, -high, x1, y1), 270: (0, -high, wide, 0, x0, y1)}.get(
        int(held("/Rotate") or 0) % 360, (wide, 0, 0, high, x0, y0))


def json_value(objs: Dict[str, Any], x: Any) -> Any:
    """X of qpdf's JSON, a reference followed to what it names."""
    while isinstance(x, str) and re.fullmatch(r"\d+ \d+ R", x):
        x = objs[f"obj:{x}"].get("value")
    return x


def lay_words(tools: Dict[str, str], doc: Path, pages: Sequence[int], over: Path, instead: Sequence[int], out: Path) -> None:
    """DOC as OUT: page k of OVER (words_pdf) on the k-th of its PAGES, unseen, beneath what the page draws -- which stays
    byte for byte, as do its boxes and all else. (qpdf --overlay draws the page anew inside its TrimBox: a cover moved by a
    third of a point, and what a print shop's page holds outside that box was cut off.) The text the pages INSTEAD have is left
    out by whoever reads it: their contents stand in a span that says "read nothing here" (/ActualText, empty); a garbled text
    would else stand between the lines read for it, word by word. Raises ValueError."""
    import base64
    import json

    def told(p: Path, *more: str) -> Any:
        r = _run([tools["qpdf"], "--json=2", "--json-key=qpdf", "--json-key=pages", *more, str(p)], timeout=300)
        if r.returncode not in _QPDF_OK:
            raise ValueError(f"qpdf could not read it (exit {r.returncode})")
        return json.loads(r.stdout)

    def stream(data: bytes) -> Dict[str, Any]:
        return {"stream": {"data": base64.b64encode(data).decode(), "dict": {}}}
    try:
        d, words = told(doc), told(over, "--json-stream-data=inline")
        header, objs = d["qpdf"]
        base = int(header["maxobjectid"])

        def moved(x: Any) -> Any:                      # OVER's objects, numbered after DOC's
            if isinstance(x, str):
                return re.sub(r"^(\d+) 0 R$", lambda m: f"{int(m[1]) + base} 0 R", x)
            if isinstance(x, dict):
                return {k: moved(v) for k, v in cast("Dict[str, Any]", x).items()}
            return [moved(v) for v in cast("List[Any]", x)] if isinstance(x, list) else x
        theirs = words["qpdf"][1]
        change: Dict[str, Any] = {f"obj:{int(k[4:-4]) + base} 0 R": moved(v) for k, v in theirs.items() if k != "trailer"}
        last = base + int(words["qpdf"][0]["maxobjectid"])
        change.update({f"obj:{last + 1} 0 R": stream(b"/Span <</ActualText ()>> BDC\n"), f"obj:{last + 2} 0 R": stream(b"\nEMC\n")})
        begin, end, last = f"{last + 1} 0 R", f"{last + 2} 0 R", last + 2
        for n, row in zip(pages, words["pages"]):
            name = f"obj:{d['pages'][n - 1]['object']}"
            page, sheet = objs[name]["value"], theirs[f"obj:{row['object']}"]["value"]
            wide, high = sheet["/MediaBox"][2:]
            form = moved(sheet["/Contents"])
            change[f"obj:{form}"]["stream"]["dict"].update({"/Type": "/XObject", "/Subtype": "/Form", "/BBox": sheet["/MediaBox"],
                                                            "/Resources": moved(sheet["/Resources"])})
            at = page
            while "/Resources" not in at and "/Parent" in at:
                at = objs[f"obj:{at['/Parent']}"]["value"]
            has: Dict[str, Any] = dict(json_value(objs, at.get("/Resources")) or {})
            forms: Dict[str, Any] = dict(json_value(objs, has.get("/XObject")) or {})
            key = "/MyOcrWords"
            while key in forms:
                key += "X"
            page["/Resources"] = {**has, "/XObject": {**forms, key: form}}
            a, b, c, e, x, y = page_place(objs, page)
            last += 1
            change[f"obj:{last} 0 R"] = stream(b"q %.8f %.8f %.8f %.8f %.4f %.4f cm %s Do Q\n" % (
                a / wide, b / wide, c / high, e / high, x, y, key.encode()))
            held = page.get("/Contents", [])
            if isinstance(json_value(objs, held), list):       # the list of a page's streams, kept as an object of its own
                held = json_value(objs, held)
            own = cast("List[Any]", held) if isinstance(held, list) else [held]
            page["/Contents"] = [f"{last} 0 R", *([begin, *own, end] if n in instead else own)]
            change[name] = objs[name]
        header["maxobjectid"] = last
        js = out.with_suffix(".json")
        js.write_text(json.dumps({"version": 2, "qpdf": [header, change]}), encoding="utf-8")
    except (KeyError, IndexError, TypeError, AttributeError) as e:
        raise ValueError(f"its pages are not understood ({type(e).__name__})") from e
    rc = _run([tools["qpdf"], str(doc), f"--update-from-json={js}", str(out)], timeout=300).returncode
    if rc not in _QPDF_OK:
        raise ValueError(f"qpdf could not add its text (exit {rc})")


def second_reader(tools: Dict[str, str], doc: Path, wd: Path, only_garbled: Optional[bool] = None) -> Second:
    """Read the pages of `doc` that hold (almost) no text, or a garbled one,
    once more, with macOS, and lay what it found over them, invisible. `doc`
    itself is never written. The OCR's result stands whatever happens here: a
    failure is said, and the document goes on without the second reading.
    `only_garbled`, for a document that has its text (judge): the garbled
    pages alone -- True: an OCR's text, False: its author's."""
    texts = page_texts(tools, doc)
    if not texts:
        return Second(said="macOS did not read it again: its text cannot be looked at", failed=True)
    have = [len("".join(x.split())) for x in texts]
    odd = {n for n, x in enumerate(texts, 1) if garbled(x, only_garbled is not False)}
    look = [n for n, chars in enumerate(have, 1) if n in odd or (only_garbled is None and chars < THIN_PAGE)]
    layer: List[Tuple[Tuple[int, int], Sequence[Words]]] = []
    pages: List[int] = []
    instead: List[int] = []             # the garbled ones whose text macOS's takes the place of
    lines = codes = numbers = 0
    try:
        for k in range(0, len(look), READER_BATCH):
            pictures: List[Path] = []
            for n in look[k:k + READER_BATCH]:
                stem = wd / f"page{n}"         # a .ppm, not PNG: 0.5 s a page instead of 6
                if _run([tools["pdftoppm"], "-q", "-cropbox", "-f", str(n), "-l", str(n), "-singlefile", "-scale-to",
                         str(READER_LONG_EDGE), str(doc), str(stem)], timeout=300).returncode != 0:
                    raise ValueError(f"page {n} cannot be drawn")
                pictures.append(stem.with_suffix(".ppm"))
            for n, picture, page in zip(look[k:k + READER_BATCH], pictures, read_pictures(pictures)):
                with picture.open("rb") as f:       # "P6", then "<width> <height>"
                    wide, high = [f.readline(), f.readline()][1].split()
                picture.unlink()
                # what the page has stays; macOS's lines are added where it read clearly more. A garbled text
                # goes once macOS read more, else the lines it lacks are added
                known, seen = readable([texts[n - 1]]), readable([w.text for w in page.lines])
                kept: List[str] = []
                if n in odd and seen > known:
                    instead.append(n)
                    kept = numbers_missing(texts[n - 1], "\n".join(w.text for w in [*page.lines, *page.codes]))
                    new: Sequence[Words] = page.lines
                elif n in odd:
                    new = lines_missing(page.lines, texts[n - 1])
                else:
                    new = page.lines if not known or seen > READS_MORE * known else ()
                words = [w for w in new if sum(ch.isalnum() for ch in w.text) >= 2]
                words += [row for c in page.codes for row in in_rows(c)]
                if kept:                 # at the page's foot: where they stood, their old text says nowhere
                    words += in_rows(Words("  ".join(kept), (.05, .01, .95, .01, .05, min(.5, .02 + .015 * (sum(map(len, kept)) // 50)))))
                if sum(ch.isalnum() for w in words for ch in w.text) < 3:
                    continue
                lines += len(new)
                codes += len(page.codes)
                numbers += len(kept)
                pages.append(n)
                layer.append(((int(wide), int(high)), words))
        if not pages:
            return Second(again=bool(odd))
        over, made = wd / "words.pdf", wd / "read.pdf"
        over.write_bytes(words_pdf(layer))
        lay_words(tools, doc, pages, over, instead, made)
        v = verify_result(tools, made, len(have))
        if not v.usable or text_chars(tools, made) <= sum(have) and readable(page_texts(tools, made)) <= readable(texts):
            raise ValueError(f"the document with its text is not usable: {v.why or 'the text cannot be read back'}")
    except (OSError, ValueError, subprocess.TimeoutExpired) as e:
        return Second(said=f"macOS could not read it again: {e}", failed=True)
    found = " and ".join(f"{n} {what}{'' if n == 1 else 's'}" for n, what in ((lines, "line"), (codes, "code")) if n)
    return Second(made, f"macOS read {found} {'the OCR had missed' if only_garbled is not False else 'its text had not'}, on page{'' if len(pages) == 1 else 's'} "
                       f"{', '.join(map(str, pages[:10]))}{', ...' if len(pages) > 10 else ''}"
                       + (f"; {numbers} number{'' if numbers == 1 else 's'} only the old text had: kept" if numbers else ""), again=bool(odd))


# --- 3. DEVONthink's settings ------------------------------------------------

def dt_settings() -> Dict[str, str]:
    """DEVONthink's OCR settings as my-ocr depends on them, read from its
    preferences -- never by starting it. A box DEVONthink leaves at its default
    has no key at all, so "no key" = on, and only `false` = off (seen
    2026-10-23: unticked -> false, ticked again -> key removed)."""
    r = _run(["/usr/bin/defaults", "export", DT_DEFAULTS, "-"])
    prefs: Dict[str, object] = {}
    try:
        loaded: object = plistlib.loads(r.stdout.encode()) if r.returncode == 0 else {}
    except Exception:   # plistlib raises several types for a malformed file  # noqa: BLE001
        loaded = {}
    if isinstance(loaded, dict):
        prefs = {str(k): v for k, v in cast(Dict[object, object], loaded).items()}

    def box(key: str) -> str:
        return "off" if prefs.get(key) is False else "on"

    langs = prefs.get("OCRPlugin.OCRLanguages")
    return {
        "languages": ",".join(str(x) for x in cast(List[object], langs)) if isinstance(langs, list) else "?",
        "deskew": box("OCRPlugin.AutoCorrectSkew"),
        "orientation": box("OCRPlugin.AutoRotate"),
    }


def dt_running() -> str:
    r = _run(["/usr/bin/pgrep", "-x", DT_PROCESS])
    return " ".join(r.stdout.split())


# --- 4. alerts -------------------------------------------------------------

def send_alert(cmd: str, subject: str, text: str, body: str) -> int:
    """The one way an alert leaves my-ocr -- --test-mail goes through it too,
    so a passing test says something about the real ones. One call of `cmd`
    (the config's NOTIFY_CMD) is a notification AND a mail."""
    try:
        return subprocess.run([cmd, "--", subject, text, "--mail", subject, body], timeout=120).returncode
    except (OSError, subprocess.TimeoutExpired) as e:
        OUT.warn(f"{cmd} could not be run (NOTIFY_CMD): {e}")
        return 1


def notify(cmd: str, subject: str, text: str) -> None:
    """A notification only -- for what the person at the machine should see."""
    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
        subprocess.run([cmd, "--", subject, text], timeout=60,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class Incident:
    """Every alert of a run belongs to ONE incident: STUCK, then FAILED or
    RESOLVED. A notification for whoever is at the Mac, a mail for whoever is
    not, and ONE marker file that is still there tomorrow -- moved to the Trash
    when the incident resolves, because a marker is there to be acted on."""

    def __init__(self, s: Settings) -> None:
        self.s = s
        self.marker: Optional[Path] = None

    def stuck(self, subject: str, text: str) -> None:
        OUT.msg(f" >>> !!! {text}")
        if send_alert(self.s.notify_cmd, subject, text, text) != 0:
            OUT.warn(f"{self.s.notify_cmd} failed -- the alert may not have gone out")
        stamp = datetime.datetime.now().strftime("%H:%M:%S")
        try:
            if self.marker is None:
                self.marker = self.s.stuck_marker_dir / f",,{SCRIPT_NAME}.STUCK.{datetime.datetime.now():%Y-%m-%d_%H%M.%S}.txt"
                self.marker.write_text(f"{stamp} {subject}\n{text}\n", encoding="utf-8")
                OUT.msg(f"    > wrote marker {self.marker}")
            else:
                with self.marker.open("a", encoding="utf-8") as f:
                    f.write(f"\n{stamp} {subject}\n{text}\n")
        except OSError as e:
            OUT.warn(f"could not write the marker in {self.s.stuck_marker_dir}: {e.strerror}")

    def resolved(self, how: str) -> None:
        if self.marker is None:
            return
        moved = trash(self.marker)
        text = f"RESOLVED: {how} [marker {'moved to the Trash' if moved else 'NOT moved: ' + str(self.marker)}]"
        OUT.msg(f" >>> {text}")
        if send_alert(self.s.notify_cmd, f"{SCRIPT_NAME} RESOLVED", text, text) != 0:
            OUT.warn(f"{self.s.notify_cmd} failed -- the RESOLVED mail may not have gone out")
        self.marker = None


# --- 4. files: the Trash, the quarantine ------------------------------------

def free_name(folder: Path, name: str) -> Path:
    """`name` in `folder`, or -- when it is taken -- with a time stamp, the way
    the Finder does it. Never onto an existing file: that destroyed what was
    there, and failed outright when it belonged to another user."""
    p = folder / name
    if not (p.exists() or p.is_symlink()):
        return p
    stem, dot, ext = name.rpartition(".")
    if not dot or not stem:
        stem, ext = name, ""
    for extra in (f" {datetime.datetime.now():%H-%M-%S}", f" {datetime.datetime.now():%H-%M-%S} {os.getpid()}"):
        p = folder / (f"{stem}{extra}.{ext}" if ext else f"{stem}{extra}")
        if not (p.exists() or p.is_symlink()):
            return p
    err("00015", f"no free name for '{name}' in {folder}")


def trash(path: Path, name: Optional[str] = None) -> bool:
    """MOVE `path` to the Trash ('trash' does not work on a network share)."""
    try:
        shutil.move(str(path), str(free_name(EXT.trash_dir, name or path.name)))
        return True
    except OSError:
        return False


def quarantine(s: Settings, path: Path) -> str:
    """Where a document that could not be OCRed now is, said in words."""
    if not s.move_failed_to:
        return f"kept where it is: {path}"
    try:
        target = free_name(Path(s.move_failed_to), path.name)
        shutil.move(str(path), str(target))
        return f"moved to {target}"
    except OSError as e:
        return f"could NOT be moved to {s.move_failed_to} ({e.strerror}) -- it is still at {path}"


# --- 4. one document --------------------------------------------------------

Outcome = Literal["ocred", "again", "notext", "refused", "failed"]


@dataclass(frozen=True)
class Done:
    """What happened to one document, and where it is now."""

    outcome: Outcome
    path: Path
    detail: str = ""


class StopRun(Exception):
    """The run cannot go on: DEVONthink is unreachable, or stuck twice."""

    def __init__(self, code: str, text: str) -> None:
        super().__init__(text)
        self.code = code
        self.text = text


@dataclass
class Run:
    """One run's state: settings, tools, its work folder, the incident."""

    s: Settings
    tools: Dict[str, str]
    work: Path
    incident: Incident
    n: int = 0


def kept_folder(s: Settings, original: Path) -> Path:
    """Where --keep-originals puts ORIGINAL: below STATE_DIR/originals, at the path it was called by -- /docs/x, not
    where a link on the way leads."""
    return s.state_dir / "originals" / Path(os.path.abspath(original)).parent.relative_to("/")


def install(s: Settings, result: Path, target: Path, original: Path) -> str:
    """Put `result` in place of `original` at `target`; "" = done, else why not.

    The document is never absent, at any moment: the original is COPIED to the
    Trash -- with --keep-originals to its kept_folder, and compared there -- first, then the result -- already beside the target, on the same
    disk -- is renamed over it in one step. A run killed in between leaves the
    original in place and a spare copy in the Trash, never a hole. The
    replacement keeps the original's metadata (extended attributes including
    Finder tags, ACLs, mode, timestamps and flags)."""
    tmp = target.with_name(f".{target.name}.my-ocr.{os.getpid()}.new")
    try:
        shutil.copyfile(str(result), str(tmp))
        copy_metadata(original, tmp)
        folder = kept_folder(s, original) if s.keep_originals else EXT.trash_dir
        try:
            if s.keep_originals:
                folder.mkdir(parents=True, exist_ok=True)
            spare = free_name(folder, original.name)
            shutil.copyfile(str(original), str(spare))
            copy_metadata(original, spare)
            if s.keep_originals and not filecmp.cmp(str(original), str(spare), shallow=False):
                return f"the original kept in {spare} is not what it was -- nothing replaced"
        except OSError as e:
            return f"could not put the original into {folder if s.keep_originals else 'the Trash'} first ({e.strerror}) -- nothing replaced"
        os.replace(str(tmp), str(target))
        if original != target:
            original.unlink()          # its copy is in the folder
        return ""
    except OSError as e:
        return f"{e.strerror or e}"
    finally:
        _remove_temp(tmp)


def ask_devonthink(run: Run, copy: Path, out: Path) -> Answer:
    """One OCR, retried ONCE when DEVONthink does not answer in time: quit it,
    and the same copy goes again. A second time ends the run."""
    a = osa(_AS_OCR, [str(copy), str(out), str(run.s.ocr_timeout)], run.s.ocr_timeout)
    if not a.timed_out:
        return a
    run.incident.stuck(f"{SCRIPT_NAME} STUCK -- retrying",
                       f"DEVONthink did not finish '{copy.name}' in {run.s.ocr_timeout}s [{a.text}]. "
                       f"Quitting it and trying once more.")
    q = osa(_AS_QUIT, [], 60)
    OUT.msg(f"    > DEVONthink: quit {'done' if q.ok else 'FAILED [' + q.text + ']'}")
    for p in out.iterdir():
        p.unlink()
    a = osa(_AS_OCR, [str(copy), str(out), str(run.s.ocr_timeout)], run.s.ocr_timeout)
    if a.timed_out:
        text = (f"DEVONthink did not finish '{copy.name}' in {run.s.ocr_timeout}s twice -- the run stops here; "
                f"documents not reached yet are untouched [{a.text}]")
        run.incident.stuck(f"{SCRIPT_NAME} STUCK -- gave up", text)
    else:
        run.incident.resolved("the retry got an answer from DEVONthink")
    return a


def markings_drawn(tools: Dict[str, str], copy: Path, wd: Path) -> Path:
    """`copy` with its markings -- a line, a highlight, a stamp, a filled form
    field, drawn OVER the page by a PDF program -- made part of the page: the
    OCR draws the page anew and drops them (an orange outline in a floor plan
    came back as a black "Draft"). `copy` itself where qpdf cannot."""
    drawn = wd / "drawn" / copy.name
    drawn.parent.mkdir()
    r = _run([tools["qpdf"], "--generate-appearances", "--flatten-annotations=screen", str(copy), str(drawn)], timeout=300)
    if r.returncode in _QPDF_OK:
        return drawn
    OUT.msg(f"    > note: markings drawn over its pages, if any, may be missing in the result (qpdf: exit {r.returncode})")
    return copy


def read_again(run: Run, original: Path, copy: Path, wd: Path, ocred: bool) -> Done:
    """The garbled pages of ORIGINAL -- one that has its text, an OCR's where OCRED -- read by macOS, on COPY. The pages
    stay its own: DEVONthink would draw each anew, a letter as a picture of itself. ORIGINAL stays as it is, and where it
    is, when that fails."""
    second = second_reader(run.tools, copy, wd, only_garbled=ocred)
    if second.failed:
        return Done("failed", original, f"{second.said} -- the document stays as it is")
    if second.made is None:
        why = tag_producer(run.tools, original, PRODUCER_AGAIN)
        return Done("failed", original, f"it could not be marked as read again ({why})") if why else Done(
            "again", original, "macOS reads nothing its text has not -- marked as done")
    why = tag_producer(run.tools, second.made, PRODUCER_AGAIN) or install(run.s, second.made, original, original)
    return Done("failed", original, f"the result could not be put in place: {why}") if why else Done("again", original, second.said)


def ocr_one(run: Run, item: Item) -> Done:
    """OCR one document, and leave it in exactly one of five states.

    DEVONthink only ever sees a COPY in my-ocr's work folder. The original is
    touched once, at the very end, after the result has passed the check."""
    original, kind, pages_in = item.path, item.kind, item.pages
    run.n += 1
    wd = run.work / str(run.n)
    out = wd / "out"
    out.mkdir(parents=True)
    copy = wd / (f"my-ocr-{os.getpid()}-{run.n}." + ("pdf" if kind == "PDF" else original.suffix.lower().lstrip(".") or kind.lower()))
    shutil.copyfile(str(original), str(copy))
    if kind == "PDF" and pdf_facts(run.tools, copy).restricted:
        # it opens without a password: only its publisher's "no changes" stands
        # in the way of a text layer
        free = wd / "free.pdf"
        r = _run([run.tools["qpdf"], "--decrypt", str(copy), str(free)], timeout=300)
        if r.returncode not in _QPDF_OK:
            return Done("failed", original, f"its protection against changes could not be lifted (qpdf: exit {r.returncode}) -- "
                                            f"{quarantine(run.s, original)}")
        os.replace(str(free), str(copy))
        OUT.det(f"    > '{original.name}' was protected against changes by its publisher: its searchable copy is not")
    if item.again is not None:
        return read_again(run, original, copy, wd, ocred=item.again)

    a = ask_devonthink(run, markings_drawn(run.tools, copy, wd) if kind == "PDF" else copy, out)
    # DEVONthink puts its own copy of the copy into the Trash, twice a document:
    # scratch, not the user's (no right to list the Trash: they stay there)
    with contextlib.suppress(OSError):
        for left in EXT.trash_dir.iterdir():
            if left.name.startswith((copy.stem + ".", copy.stem + " ")):
                left.unlink()
    if a.timed_out:
        where = quarantine(run.s, original)
        raise StopRun("00016", f"'{original.name}' defeated DEVONthink twice -- {where}. {a.text}")
    if not a.ok:
        problem = engine_problem(a)
        if problem:
            raise StopRun("00017", problem)
        return Done("failed", original, f"DEVONthink could not OCR it [{a.number}: {a.text}] -- {quarantine(run.s, original)}")
    if len(a.fields) >= 3 and a.fields[2] != "deleted":
        OUT.warn(f"DEVONthink kept its record of '{original.name}' (uuid {a.fields[1]}) -- the next run removes it")

    made = [p for p in out.iterdir() if not p.name.startswith(".")]
    if len(made) != 1:
        return Done("failed", original, f"DEVONthink's export left {len(made)} file(s), not 1 -- "
                                        f"{quarantine(run.s, original)}")
    result = made[0]
    # a result that does not take the original's place goes to the Trash under
    # a name that says whose it is
    spoil = f"{original.stem}.my-ocr-result.pdf"

    v = verify_result(run.tools, result, pages_in)
    for note in v.notes:
        OUT.msg(f"    > note: {note} ('{original.name}')")
    if not v.usable:
        trashed = trash(result, spoil)
        where = quarantine(run.s, original)
        notify(run.s.notify_cmd, f"[{SCRIPT_NAME}] OCR REFUSED: {original.name}",
               f"{v.why}. The original was NOT replaced -- {where}. Look at it; it probably needs scanning again.")
        return Done("refused", original, f"{v.why} -- the original was NOT replaced, {where}; "
                                         f"the result {'went to the Trash' if trashed else 'stays in ' + str(result)}")

    # A document with little text on EVERY page is a picture -- a box, a card, a
    # photograph: its pages stay the original's own, as the OCR's copy may be
    # grey and coarse (6.6 MB became 0.3), and macOS's words go over them --
    # unless the OCR read more.
    read = page_texts(run.tools, result)
    picture = kind == "PDF" and all(len("".join(x.split())) < THIN_PAGE for x in read)
    second = second_reader(run.tools, copy if picture else result, wd)
    if picture and second.made is not None and readable(page_texts(run.tools, second.made)) < readable(read):
        second = second_reader(run.tools, result, wd)
    if second.said:
        OUT.msg(f"    > {second.said} ('{original.name}')")
    if second.made is not None:
        result, v = second.made, dataclasses.replace(v, no_text=False)
    elif second.said and v.no_text:
        # only one reader has seen it: no mark says otherwise, the next run tries again
        return Done("failed", original, f"the OCR found no text, and {second.said} -- {quarantine(run.s, original)}")

    if v.no_text and kind == "PDF":
        # nothing to recognise for either: tag the original so no later run
        # OCRs it again
        why = tag_producer(run.tools, original, PRODUCER_NOTEXT)
        if not why:
            trash(result, spoil)
            return Done("notext", original, "neither the OCR nor macOS finds text -- the original was kept and marked as done")
        OUT.msg(f"    > could not mark the original ({why}) -- keeping the OCR result instead")

    why = tag_producer(run.tools, result, PRODUCER_NOTEXT if v.no_text else PRODUCER_AGAIN if second.again
                       else PRODUCER_OCRED if second.made is None else PRODUCER_BOTH)
    if why:
        trashed = trash(result, spoil)
        where = quarantine(run.s, original)
        return Done("refused", original, f"the result could not be marked as OCRed ({why}) -- the original was "
                                         f"NOT replaced, {where}; the result {'went to the Trash' if trashed else 'stays in ' + str(result)}")

    target = original if kind == "PDF" else original.with_suffix(".pdf")
    if target != original and (target.exists() or target.is_symlink()):
        return Done("failed", original, f"'{target.name}' already exists beside it -- nothing was replaced; "
                                        f"{quarantine(run.s, original)}")
    why = install(run.s, result, target, original)
    if why:
        return Done("failed", original, f"the result could not be put in place: {why}")
    return Done("notext" if v.no_text else "ocred", target,
                "neither the OCR nor macOS finds text -- filed as OCRed" if v.no_text else "")


# --- 4. the inputs ----------------------------------------------------------

Skip = Literal["dir", "marker", "type", "unreadable", "already", "locked", "encrypted-named", "twice"]


@dataclass(frozen=True)
class Item:
    """One name the run was given, judged: OCR it (kind, pages), have its
    garbled pages read again (again: True an OCR's text, False its author's),
    or skip it (why)."""

    given: str
    path: Path
    kind: str = ""
    pages: Optional[int] = None
    skip: Optional[Skip] = None
    detail: str = ""
    again: Optional[bool] = None


def judge(s: Settings, tools: Dict[str, str], given: str, seen: Dict[str, str], force: bool) -> Item:
    p = Path(given)
    if p.is_dir():
        return Item(given, p, skip="dir")
    for pat in s.no_ocr_patterns:
        if fnmatch.fnmatchcase(p.name, pat):
            return Item(given, p, skip="marker", detail=pat)
    real = os.path.realpath(given)
    if real in seen:
        return Item(given, p, skip="twice", detail=seen[real])
    seen[real] = given
    kind = file_type(p)
    if kind not in INPUT_TYPES:
        return Item(given, p, skip="type", detail=kind or "unreadable")
    if kind != "PDF":
        return Item(given, p, kind=kind, pages=1 if kind != "TIFF" else None)
    f = pdf_facts(tools, p)
    if (f.restricted or f.locked) and re.search(r"___encrypted\.pdf$", p.name, re.IGNORECASE):
        return Item(given, p, skip="encrypted-named")
    if f.locked:
        return Item(given, p, skip="locked")
    if not f.parses:
        return Item(given, p, skip="unreadable", detail="pdfinfo does not read it")
    # CONTAINS, not equals: "FineReader (my-ocr: ...)" is already done too --
    # but a document without any text only once BOTH readers have seen it, and
    # one with garbled pages only once these were read again
    ocred = PRODUCER_TAG in f.producer
    if not force:
        texts = page_texts(tools, p)
        if READ_AGAIN not in f.producer and any(garbled(x, ocred) for x in texts):
            return Item(given, p, kind="PDF", pages=f.pages, again=ocred)
        if ocred and (SECOND_READER in f.producer or any(x.strip() for x in texts)):
            return Item(given, p, skip="already", detail=f.producer)
    return Item(given, p, kind="PDF", pages=f.pages)


# --- 4. the mutex -----------------------------------------------------------

def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def owner_of(mutex: Path) -> Tuple[Optional[int], str]:
    """The pid in the mutex's owner file, and the whole line; (None, "") when
    there is none yet -- an owner file not written yet is NOT an absent owner."""
    try:
        line = (mutex / "owner").read_text(encoding="utf-8").strip()
    except OSError:
        return None, ""
    m = re.match(r"pid=(\d+)", line)
    return (int(m.group(1)) if m else None), line


def write_owner(mutex: Path, doing: str) -> None:
    tmp = mutex / f".owner.{os.getpid()}"
    tmp.write_text(f"pid={os.getpid()} at={datetime.datetime.now():%Y-%m-%dT%H:%M:%S} doing={doing}\n",
                   encoding="utf-8")
    os.replace(str(tmp), str(mutex / "owner"))


def take_mutex(s: Settings) -> Path:
    """One OCR at a time: an atomic mkdir, waited for. Only a PROVABLY dead
    owner is broken, and never silently -- a long OCR is not a crashed one."""
    phase("waiting for the OCR mutex")
    mutex = s.state_dir / "mutex"
    waited, said = 0, False
    while True:
        try:
            mutex.mkdir()
            write_owner(mutex, "starting")
            return mutex
        except FileExistsError:
            pid, line = owner_of(mutex)
            if pid is not None and not _alive(pid):
                OUT.msg(f" >>> breaking a stale OCR mutex: its owner {pid} is gone ({line})")
                with contextlib.suppress(OSError):
                    (mutex / "owner").unlink()
                with contextlib.suppress(OSError):
                    mutex.rmdir()
                continue
            if not said:
                OUT.msg(f" >>> another OCR is running ({line or 'owner not written yet'}) -- waiting for our turn "
                        f"(at most {s.mutex_timeout}s)")
                said = True
            if waited >= s.mutex_timeout:
                err("00018", f"waited {waited}s for the OCR mutex {mutex} -- it is held by {line or 'an unknown run'}")
            time.sleep(1)
            waited += 1


def release_mutex(mutex: Path) -> None:
    pid, _ = owner_of(mutex)
    if pid != os.getpid():
        OUT.warn(f"the OCR mutex {mutex} is not ours (owner {pid}) -- left alone")
        return
    with contextlib.suppress(OSError):
        (mutex / "owner").unlink()
    try:
        mutex.rmdir()
    except OSError as e:
        OUT.warn(f"could not release the OCR mutex {mutex}: {e.strerror}")


def stale_work(s: Settings) -> List[Path]:
    """Work folders of runs that are gone -- copies only, never an original."""
    root = s.state_dir / "work"
    if not root.is_dir():
        return []
    return sorted(p for p in root.iterdir() if not (p.name.isdigit() and _alive(int(p.name))))


# --- 4. one run --------------------------------------------------------------

@dataclass
class Tally:
    done: List[Done] = field(default_factory=lambda: [])
    skipped: List[Item] = field(default_factory=lambda: [])


def gather(c: Cli) -> List[str]:
    """The names to OCR: the command line and --file. stdin ONLY when neither
    gave any: from a script, a LaunchDaemon or ssh, stdin is an open pipe
    nobody writes to -- reading it would block for ever, holding the mutex."""
    names = list(c.files)
    if c.file_list:
        try:
            names += [x for x in Path(c.file_list).read_text(encoding="utf-8").splitlines() if x.strip()]
        except OSError as e:
            err("00019", f"--file {c.file_list}: {e.strerror}")
    if not names and not c.files_given and not c.file_list:
        if sys.stdin.isatty():
            err("00020", f"no <FILE> to OCR -- name them, pipe them in, or use --file ({SCRIPT_NAME} --help)")
        phase("reading the names on stdin")
        names = [x.rstrip("\n") for x in sys.stdin if x.strip()]
    for n in names:
        if not os.path.lexists(n):
            err("00021", f"'{n}' does not exist")
    return names


def interactive() -> bool:
    """A person started this: a terminal on any of the three streams."""
    return any(s.isatty() for s in (sys.stdin, sys.stdout, sys.stderr))


def summary(t: Tally) -> List[str]:
    k: Dict[str, List[Done]] = {o: [d for d in t.done if d.outcome == o] for o in ("ocred", "again", "notext", "refused", "failed")}
    sk: Dict[str, int] = {}
    for i in t.skipped:
        sk[i.skip or ""] = sk.get(i.skip or "", 0) + 1
    total = len(t.done) + len(t.skipped)
    lines = [f">RESULT< {total} file(s): {len(k['ocred'])} OCRed, "
             + (f"{len(k['again'])} read again, " if k["again"] else "") + f"{len(k['notext'])} with no text, "
             f"{len(k['refused'])} refused, {len(k['failed'])} failed, {len(t.skipped)} skipped"]
    if t.skipped:
        names = {"already": "already OCRed", "type": "not a PDF/JPEG/PNG/TIFF", "unreadable": "unreadable",
                 "dir": "a folder", "marker": "marked no-OCR", "locked": "LOCKED by a password",
                 "encrypted-named": "encrypted (___encrypted)", "twice": "named twice"}
        lines.append(">RESULT<   skipped: " + ", ".join(f"{n} {names.get(w, w)}" for w, n in sorted(sk.items())))
    for d in k["notext"]:
        lines.append(f">RESULT<   no text: {d.path}  ({d.detail})")
    for d in k["refused"]:
        lines.append(f">RESULT<   REFUSED: {d.path}\n>RESULT<            {d.detail}")
    for d in k["failed"]:
        lines.append(f">RESULT<   FAILED: {d.path}\n>RESULT<           {d.detail}")
    for i in t.skipped:
        if i.skip == "locked":
            lines.append(f">RESULT<   LOCKED, open it with its password and run again: {i.path}")
    return lines


def cmd_ocr(s: Settings, c: Cli) -> int:
    phase("checking the tools")
    tools = required_tools()
    names = gather(c)
    if not EXT.dt_app.is_dir():
        err("00022", f"DEVONthink is not installed at {EXT.dt_app} -- my-ocr OCRs with it (brew install --cask devonthink)")
    if not EXT.dt_ocr_helper.is_dir():
        err("00023", f"DEVONthink's ABBYY OCR add-on is missing ({EXT.dt_ocr_helper}) -- install it in DEVONthink > "
                     "Install Add-ons; nothing was touched")
    try:
        s.state_dir.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        err("00024", f"cannot create STATE_DIR {s.state_dir}: {e.strerror}")
    mutex = take_mutex(s)
    work = s.state_dir / "work" / str(os.getpid())
    t = Tally()
    stop: Optional[StopRun] = None
    try:
        for old in stale_work(s):
            shutil.rmtree(old, ignore_errors=True)
            OUT.det(f"    > removed the work folder of run {old.name}, which is gone (copies only)")
        work.mkdir(parents=True)
        run = Run(s, tools, work, Incident(s))
        phase("judging the files")
        items: List[Item] = []
        seen: Dict[str, str] = {}
        for n in names:
            it = judge(s, tools, n, seen, c.force)
            (t.skipped if it.skip else items).append(it)
            if it.skip:
                OUT.det(f"    > skip {n}: {it.skip}{' (' + it.detail + ')' if it.detail else ''}")
        again = sum(1 for it in items if it.again is not None)
        OUT.msg(f" >>> {len(items) - again} of {len(names)} file(s) to OCR with DEVONthink"
                + (f", {again} with garbled pages to read again with macOS" if again else "")
                + (f" ({len(t.skipped)} skipped)" if t.skipped else ""))
        if len(items) > again:
            phase("clearing DEVONthink's my-ocr group")
            a = osa(_AS_SWEEP, [], 120)
            if not a.ok:
                stop = StopRun("00025", engine_problem(a) or f"DEVONthink did not answer [{a.number}: {a.text}]")
            elif a.fields[:1] != ("0",):
                OUT.msg(f"    > removed {a.fields[0]} leftover record(s) from DEVONthink's {DT_GROUP} group")
        for k, it in enumerate(items, 1):
            if stop is not None:
                break
            phase(f"OCRing {it.path.name} ({k}/{len(items)})")
            write_owner(mutex, f"{it.path.name} ({k}/{len(items)})")
            started = time.monotonic()
            try:
                d = ocr_one(run, it)
            except StopRun as e:
                stop = e
                break
            t.done.append(d)
            word = {"ocred": "OCRed", "again": "read again", "notext": "no text", "refused": "REFUSED", "failed": "FAILED"}[d.outcome]
            OUT.msg(f" >>> {word}: {d.path}  [{time.monotonic() - started:.0f}s]" + (f"\n    > {d.detail}" if d.detail and d.outcome in ("again", "refused", "failed") else ""))
    finally:
        shutil.rmtree(work, ignore_errors=True)
        release_mutex(mutex)
    for line in summary(t):
        OUT.msg(line)
    last = next((d.path for d in reversed(t.done) if d.outcome in ("ocred", "again", "notext")), None)
    if last is not None and (s.reveal == "always" or (s.reveal == "auto" and interactive())):
        if subprocess.run(["/usr/bin/open", "-R", str(last)]).returncode == 0:
            OUT.det(f"    > revealed {last} in the Finder")
    if stop is not None:
        reached = len(t.done) + len(t.skipped)
        err(stop.code, f"{stop.text} [{reached} of {len(names)} file(s) dealt with; the rest are untouched]")
    return 0


# --- 5. clip: text from screenshots --------------------------------------------

# The helper: ONE osascript for the whole watch, as an osascript may answer at
# once and still take a minute to end. It alone touches the clipboard and
# Vision, and speaks in JSON lines:
#   -> {"ready": true}                      once
#   -> {"lines": [[text, x, y, w, h], ..]}  a screenshot: its lines, 0..1 from the bottom left
#      {"failed": reason}                   .. that macOS could not read
#   <- {"text": text or null}               what to put in its place; null: leave it
#   -> {"written": true or false}           false: something newer was in the clipboard
# An entry that holds text or a file as well is passed over by its TYPES: its
# content is never asked for. No language correction: it turned "foundation"
# into "fondation", and a text that is no words has nothing to correct.
_JS_CLIP_WATCH: Final = r'''// my-ocr:clip
ObjC.import('AppKit'); ObjC.import('Vision'); ObjC.import('Foundation')
ObjC.bindFunction('getppid', ['int', []])
function watchPasteboard(board) {
  const out = $.NSFileHandle.fileHandleWithStandardOutput, inp = $.NSFileHandle.fileHandleWithStandardInput
  const parent = $.getppid()
  const say = o => out.writeData($(JSON.stringify(o) + '\n').dataUsingEncoding(4))
  let arrived = ''
  function answer() {
    for (;;) {
      const end = arrived.indexOf('\n')
      if (end >= 0) {
        const one = JSON.parse(arrived.slice(0, end))
        arrived = arrived.slice(end + 1)
        return one
      }
      const data = inp.availableData
      if (Number(data.length) === 0) return null
      arrived += ObjC.unwrap($.NSString.alloc.initWithDataEncoding(data, 4))
    }
  }
  function look(type) {
    const h = $.VNImageRequestHandler.alloc.initWithDataOptions(board.dataForType(type), $())
    const t = $.VNRecognizeTextRequest.alloc.init, e = Ref(), lines = []
    t.recognitionLevel = 0
    t.usesLanguageCorrection = false
    if (!h.performRequestsError($([t]), e)) return {failed: ObjC.unwrap(e[0].localizedDescription)}
    for (let i = 0; i < t.results.count; i++) {
      const o = t.results.objectAtIndex(i), b = o.boundingBox
      lines.push([ObjC.unwrap(o.topCandidates(1).objectAtIndex(0).string), b.origin.x, b.origin.y, b.size.width, b.size.height])
    }
    return {lines}
  }
  let seen = Number(board.changeCount)
  say({ready: true})
  while ($.getppid() === parent) {
    const now = Number(board.changeCount)
    if (now === seen) { $.NSThread.sleepForTimeInterval(0.2); continue }
    seen = now
    const types = ObjC.deepUnwrap(board.types) || []
    const picture = ['public.png', 'public.tiff', 'public.jpeg'].find(t => types.includes(t))
    if (!picture || types.some(t => /text|string|html|rtf|url|filenames/i.test(t))) continue
    let told
    try { told = look(picture) } catch (e) { told = {failed: String(e)} }
    say(told)
    const reply = answer()
    if (reply === null) return
    if (reply.text === null) continue
    const mine = Number(board.changeCount) === seen
    if (mine) {
      board.clearContents
      board.setStringForType($(reply.text), 'public.utf8-plain-text')
      seen = Number(board.changeCount)
    }
    say({written: mine})
  }
}
'''

_JS_CLIP: Final = _JS_CLIP_WATCH + r'''
function run() { watchPasteboard($.NSPasteboard.generalPasteboard) }
'''

CLIP_READY: Final = "clip: ready"       # what the watch prints once it watches; `clip start` waits for it
CLIP_START_WAIT: Final = 30             # s `clip start` waits for that
CLIP_STOP_WAIT: Final = 10              # s `clip stop` waits for the watch to end
CLIP_SLIVER: Final = 0.5                # a piece lower than this share of the usual line is what an edge left of one
CLIP_ALIKE: Final = 0.6                 # a line cut by the edge is still this much like itself (0.7 to 0.9 seen)
CLIP_SAME: Final = 0.9                  # .. and one line of a link is read this alike, or it is none

CLIP_ABOUT: Final = f"""
Turns screenshots into text: for a text you can see but not select.
Take one into the clipboard (Ctrl-Cmd-Shift-4), hear the sound, paste.
The watch ends after CLIP_IDLE_TIMEOUT seconds without a screenshot.

  {SCRIPT_NAME} clip start            each screenshot is replaced by its text
  {SCRIPT_NAME} clip start --append   a long text: scroll, one screenshot after
                               the other, each showing the last whole line
                               of the one before; no line is repeated
  {SCRIPT_NAME} clip stop             stop; the text stays in the clipboard"""


@dataclass(frozen=True)
class Piece:
    """What macOS read in one go, and its box: 0..1 from the bottom left."""

    text: str
    x: float
    y: float
    height: float


@dataclass(frozen=True)
class ClipLine:
    """One line of the text. An edge line is the first or last of its
    screenshot: the frame may have cut it, so another copy of it is better."""

    text: str
    height: float                         # as a share of its screenshot's usual line
    edge: bool


@dataclass(frozen=True)
class Joined:
    """The text's lines with a screenshot joined on, and how many of the
    screenshot's lines the text had already: its link, 0 when none was found.
    doubtful: the link is ONE line, and the two screenshots read it differently."""

    lines: Tuple[ClipLine, ...]
    link: int
    doubtful: bool = False


def clip_lines(pieces: Sequence[Piece]) -> Tuple[ClipLine, ...]:
    """A screenshot's lines, top to bottom, the pieces of one row left to right."""
    import statistics
    if not pieces:
        return ()
    usual = statistics.median(p.height for p in pieces)
    rows: List[List[Piece]] = []
    for p in sorted(pieces, key=lambda p: -(p.y + p.height / 2)):
        if p.height < CLIP_SLIVER * usual or not p.text.strip():
            continue
        first = rows[-1][0] if rows else None
        if first is not None and abs(first.y + first.height / 2 - p.y - p.height / 2) < usual / 2:
            rows[-1].append(p)
        else:
            rows.append([p])
    return tuple(ClipLine(" ".join(" ".join(p.text for p in sorted(row, key=lambda p: p.x)).split()),
                          max(p.height for p in row) / usual, n in (0, len(rows) - 1)) for n, row in enumerate(rows))


def _alike(a: str, b: str, least: float) -> float:
    """How alike two lines are, 0..1; 0 when that is below LEAST (told apart cheaply)."""
    import difflib
    m = difflib.SequenceMatcher(None, a, b, autojunk=False)
    if m.real_quick_ratio() < least or m.quick_ratio() < least:
        return 0.0
    r = m.ratio()
    return r if r >= least else 0.0


def clip_join(have: Sequence[ClipLine], shot: Sequence[ClipLine]) -> Joined:
    """SHOT joined to the text so far by its link: the longest run of lines that
    both have, up to the end of the one or the other -- so a screenshot taken
    twice, or of a part the text holds, adds nothing. Without a link all of SHOT
    is added. Of a line's two copies the one no frame can have cut stays."""
    for start in range(len(have)):                     # the earliest start is the longest run
        run = min(len(have) - start, len(shot))
        best = 0.0
        for i in range(run):
            r = _alike(have[start + i].text, shot[i].text, CLIP_ALIKE)
            best = max(best, r)
            if r == 0.0:
                best = 0.0
                break
        if best < CLIP_SAME:
            continue
        lines = list(have)
        for i in range(run):
            old, new = lines[start + i], shot[i]
            if (new.edge, -new.height) < (old.edge, -old.height):
                lines[start + i] = new
        lines.extend(shot[run:])
        return Joined(tuple(lines), run, run == 1 and have[start].text != shot[0].text)
    return Joined((*have, *shot), 0)


def clip_mode(append: bool) -> str:
    return "--append" if append else "each screenshot by itself"


@dataclass(frozen=True)
class ClipState:
    """What a watch says of itself, in its owner file: counts, never a word it read."""

    append: bool
    since: str                            # YYYY-MM-DD_HH:MM
    shots: int = 0
    lines: int = 0
    chars: int = 0
    unlinked: str = ""                    # the numbers of the screenshots without a link: "3,5"
    doubtful: str = ""                    # .. of those whose link is one line read two ways
    unread: int = 0                       # screenshots macOS found no text in

    def written(self) -> str:
        return (f"append={int(self.append)} since={self.since} shots={self.shots} lines={self.lines} chars={self.chars} "
                f"unlinked={self.unlinked} doubtful={self.doubtful} unread={self.unread}")

    @staticmethod
    def parsed(line: str) -> ClipState:
        """From the owner file's whole line, "pid=.. at=.. doing=<written()>"."""
        d = {k: v for k, _, v in (w.partition("=") for w in line.partition("doing=")[2].split())}

        def number(key: str) -> int:
            return int(d[key]) if d.get(key, "").isdigit() else 0
        return ClipState(d.get("append") == "1", d.get("since", "?"), number("shots"), number("lines"), number("chars"),
                         d.get("unlinked", ""), d.get("doubtful", ""), number("unread"))

    def mode(self) -> str:
        day, _, at = self.since.partition("_")
        today = f"{datetime.datetime.now():%Y-%m-%d}"
        return f"{clip_mode(self.append)}, since {at if day == today else f'{day} {at}'}"


@dataclass(frozen=True)
class ClipOwner:
    """Who holds the watch's folder. pid None: it has just been made."""

    pid: Optional[int]
    alive: bool
    state: ClipState


def clip_owner(s: Settings) -> Optional[ClipOwner]:
    """The watch there is -- alive only when its pid still runs a watch: after a
    restart the number may be another program's."""
    folder = s.state_dir / "clip"
    if not folder.is_dir():
        return None
    pid, line = owner_of(folder)
    if pid is None:                       # just made -- or by a watch killed before it could write its name
        try:
            alive = time.time() - folder.stat().st_mtime < CLIP_START_WAIT
        except FileNotFoundError:
            return None
    else:
        alive = _alive(pid) and "clip watch" in _run(["/bin/ps", "-ww", "-o", "command=", "-p", str(pid)]).stdout
    return ClipOwner(pid, alive, ClipState.parsed(line))


def clip_remove(s: Settings) -> None:
    folder = s.state_dir / "clip"
    with contextlib.suppress(OSError):
        for left in list(folder.iterdir()):   # the owner file, and one half written
            left.unlink()
        folder.rmdir()


def clip_take(s: Settings) -> Path:
    """The watch's folder, taken by an atomic mkdir: there is one watch at a time."""
    folder = s.state_dir / "clip"
    try:
        s.state_dir.mkdir(parents=True, exist_ok=True)
        while True:
            try:
                folder.mkdir()
                return folder
            except FileExistsError:
                was = clip_owner(s)
                if was is not None and was.alive:
                    err("00026", f"already watching [pid {was.pid or 'not written yet'}]")
                clip_remove(s)
    except OSError as e:
        err("00027", f"cannot make the watch's folder {folder}: {e.strerror}")


def clip_heard(helper: subprocess.Popen[bytes], pending: bytearray, deadline: Optional[float]) -> Optional[Dict[str, Any]]:
    """Read the helper's next message, keeping any more it wrote for the next call."""
    import json
    import select

    assert helper.stdout is not None, "stdout is a pipe"
    # Read the pipe directly so select cannot miss a line buffered by readline.
    while True:
        line, newline, rest = pending.partition(b"\n")
        if newline:
            pending[:] = rest
            break
        wait = None if deadline is None else max(0.0, deadline - time.monotonic())
        if not select.select([helper.stdout], [], [], wait)[0]:
            raise TimeoutError
        chunk = os.read(helper.stdout.fileno(), 65536)
        if not chunk:
            return None
        pending.extend(chunk)
    try:
        told: object = json.loads(line)
    except ValueError:
        return None
    return cast(Dict[str, Any], told) if isinstance(told, dict) else None


def clip_sound(name: str) -> None:
    """A sound, not waited for: nothing else may show, or take the focus."""
    with contextlib.suppress(OSError):
        subprocess.Popen([EXT.player, f"/System/Library/Sounds/{name}.aiff"],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def clip_watch(s: Settings, append: bool) -> int:
    """The watch itself, which `clip start` puts in the background: the text is
    in its memory and in the clipboard, nowhere else. It ends on idle timeout,
    SIGTERM (`clip stop`), or two helper deaths with nothing read in between."""
    import json
    phase("watching the clipboard")
    folder = clip_take(s)
    helper: Optional[subprocess.Popen[bytes]] = None
    try:
        state = ClipState(append, f"{datetime.datetime.now():%Y-%m-%d_%H:%M}")
        write_owner(folder, state.written())
        have: Tuple[ClipLine, ...] = ()
        spare, announced, sound = 1, False, ""
        pending = bytearray()
        deadline: Optional[float] = None
        while True:
            if helper is None:
                helper = subprocess.Popen([EXT.osascript, "-l", "JavaScript", "-e", _JS_CLIP],
                                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                pending.clear()
            try:
                told = clip_heard(helper, pending, deadline)
            except TimeoutError:
                OUT.record(f"clip: stopped after {s.clip_idle_timeout}s without a screenshot")
                clip_sound("Submarine")
                return 0
            if told is None:
                helper.kill()
                helper = None
                if not spare:
                    clip_sound("Basso")
                    err("00028", "macOS' reader ended twice in a row -- the watch is over")
                spare -= 1
                continue
            if "ready" in told:
                if not announced:
                    deadline = time.monotonic() + s.clip_idle_timeout
                    print(CLIP_READY, flush=True)
                    # from here on nobody listens: a closed terminal must not end the watch
                    null = os.open(os.devnull, os.O_WRONLY)
                    for fd in (1, 2):
                        os.dup2(null, fd)
                    os.close(null)
                    announced = True
                continue
            if "written" in told:
                if told["written"] and sound:  # else something newer is there, and is looked at next
                    clip_sound(sound)
                continue
            deadline = time.monotonic() + s.clip_idle_timeout
            spare = 1
            if "failed" in told:
                OUT.record(f"clip: macOS could not read a screenshot: {told['failed']}")
            raw = cast(List[List[Any]], told.get("lines") or [])
            shot = clip_lines([Piece(str(p[0]), float(p[1]), float(p[2]), float(p[4])) for p in raw])
            text: Optional[str] = None
            if shot:
                n = state.shots + 1
                joined = clip_join(have, shot) if append else Joined(shot, 0)
                lost = append and bool(have) and not joined.link
                have = joined.lines
                text = " ".join(ln.text for ln in have)
                state = dataclasses.replace(
                    state, shots=n, lines=len(have), chars=len(text),
                    unlinked=",".join(filter(None, (state.unlinked, str(n) if lost else ""))),
                    doubtful=",".join(filter(None, (state.doubtful, str(n) if joined.doubtful else ""))))
                sound = "Sosumi" if lost else "Basso" if joined.doubtful else "Tink"
                if lost:                        # already joined in memory, even if a newer clipboard entry wins
                    clip_sound(sound)
                    sound = ""
            else:
                state = dataclasses.replace(state, unread=state.unread + 1)
                clip_sound("Basso")
            write_owner(folder, state.written())
            assert helper.stdin is not None, "stdin is a pipe"
            with contextlib.suppress(OSError):     # it is gone: the next look says so
                helper.stdin.write((json.dumps({"text": text}) + "\n").encode("utf-8"))
                helper.stdin.flush()
    except _Terminated:                            # `clip stop`: how a watch ends
        return 0
    finally:
        if helper is not None:
            helper.kill()                          # never waited for: see _JS_CLIP
        clip_remove(s)


def clip_start(s: Settings, c: Cli) -> int:
    """The watch, started in the background; back once it watches."""
    import select
    now = clip_owner(s)
    if now is not None and now.alive:
        if now.state.append != c.append:
            err("00029", f"already watching, {clip_mode(now.state.append)} -- '{SCRIPT_NAME} clip stop' first")
        OUT.msg(f" >>> already watching, {now.state.mode()}   [pid {now.pid or 'not written yet'}]")
        return 0
    argv = [sys.executable, os.path.realpath(__file__), *(["--config", os.path.abspath(c.config)] if c.config else []),
            *([] if c.log is None else ["--log" if c.log else "--no-log"]), "clip", "watch", *(["--append"] if c.append else [])]
    phase("starting the watch")
    p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         start_new_session=True, cwd="/")
    assert p.stdout is not None, "stdout is a pipe"
    heard, until = b"", time.monotonic() + CLIP_START_WAIT
    ready = CLIP_READY.encode()
    try:
        while ready not in heard and select.select([p.stdout], [], [], max(0.0, until - time.monotonic()))[0]:
            part = os.read(p.stdout.fileno(), 65536)
            if not part:
                break
            heard += part
        p.stdout.close()
    finally:                                       # Ctrl-C here ends it too: nobody was told that it watches
        if ready not in heard:
            p.terminate()
    if ready not in heard:
        said = heard.decode("utf-8", "replace").strip().splitlines()
        err("00030", f"the watch did not start: {said[-1] if said else f'no word from it in {CLIP_START_WAIT}s'}")
    OUT.msg(f" >>> watching the clipboard, {clip_mode(c.append)}   [pid {p.pid}]")
    OUT.msg(f"    > take screenshots with Ctrl-Cmd-Shift-4. Stops after {s.clip_idle_timeout}s without a screenshot "
            f"or with '{SCRIPT_NAME} clip stop'.")
    return 0


def clip_stop(s: Settings) -> int:
    now = clip_owner(s)
    if now is None or not now.alive:
        clip_remove(s)
        OUT.msg(" >>> not watching -- nothing to stop")
        return 0
    if now.pid is None:
        err("00031", "a watch is just being started -- try again in a moment")
    phase("stopping the watch")
    with contextlib.suppress(ProcessLookupError):
        os.kill(now.pid, signal.SIGTERM)
    until = time.monotonic() + CLIP_STOP_WAIT
    while (s.state_dir / "clip").is_dir():
        if time.monotonic() > until:
            err("00032", f"the watch [pid {now.pid}] did not end in {CLIP_STOP_WAIT}s")
        time.sleep(0.05)
    OUT.msg(f" >>> stopped   [{clip_counts(now.state) or 'no screenshot was read'}]")
    return 0


def clip_counts(st: ClipState) -> str:
    """'2001 characters, 18 lines, from 4 screenshots', or "" before the first."""
    def many(n: int, one: str) -> str:
        return f"{n} {one}{'' if n == 1 else 's'}"
    if not st.shots:
        return ""
    return (f"{many(st.chars, 'character')}, {many(st.lines, 'line')}, "
            f"{'from' if st.append or st.shots == 1 else 'the last of'} {many(st.shots, 'screenshot')}")


def clip_status(s: Settings) -> int:
    now = clip_owner(s)
    if now is None:
        OUT.result("CLIP      not watching")
    elif not now.alive:
        OUT.result(f"CLIP      not watching -- the last watch was ended from outside   [pid {now.pid} is gone]")
    else:
        st = now.state
        OUT.result(f"CLIP      watching, {st.mode()}   [pid {now.pid or 'not written yet'}]")
        OUT.result(f"TEXT      {clip_counts(st) or 'nothing yet'}")
        if st.unlinked:
            OUT.result(f"LINK      NOT FOUND for screenshot {st.unlinked} -- all of it was added; text may be missing before it")
        if st.doubtful:
            OUT.result(f"LINK      DOUBTFUL for screenshot {st.doubtful} -- one line shared, and read two ways; let two overlap")
        if st.unread:
            OUT.result(f"UNREAD    {st.unread} screenshot{'' if st.unread == 1 else 's'} without a text macOS could read -- take it again")
    OUT.det(f"          state {s.state_dir / 'clip'}")
    OUT.result(CLIP_ABOUT)
    return 0


def cmd_clip(s: Settings, c: Cli) -> int:
    if c.clip == "start":
        return clip_start(s, c)
    if c.clip == "stop":
        return clip_stop(s)
    if c.clip == "watch":
        return clip_watch(s, c.append)
    return clip_status(s)


# --- 5. status, reset -------------------------------------------------------

def cmd_status(s: Settings) -> int:
    """What my-ocr is doing and what it needs -- read-only: it starts nothing,
    takes no lock and never launches DEVONthink. my-scan reads the OCR line."""
    mutex = s.state_dir / "mutex"
    if mutex.is_dir():
        pid, line = owner_of(mutex)
        doing = re.search(r"doing=(.*)$", line)
        if pid is None or _alive(pid):
            OUT.result(f"OCR       BUSY -- {doing.group(1) if doing else '<not yet known>'}   [{line or 'owner not written yet'}]")
        else:
            OUT.result(f"OCR       STALE LOCK -- owner {pid} is gone ({line}) -- '{SCRIPT_NAME} reset go'")
    else:
        OUT.result("OCR       idle")
    if EXT.dt_app.is_dir():
        pids = dt_running()
        OUT.result(f"ENGINE    DEVONthink installed, {'running [pid ' + pids + ']' if pids else 'not running'}   [{EXT.dt_app}]")
        st = dt_settings()
        OUT.result(f"SETTINGS  languages {st['languages']}, deskew {st['deskew']}, page orientation {st['orientation']}"
                   f"   [{DT_DEFAULTS}]")
        OUT.result(f"ADD-ON    ABBYY OCR installed   [{EXT.dt_ocr_helper}]" if EXT.dt_ocr_helper.is_dir() else
                   f"ADD-ON    ABBYY OCR MISSING -- OCR cannot run (DEVONthink > Install Add-ons)   [{EXT.dt_ocr_helper}]")
    else:
        OUT.result(f"ENGINE    DEVONthink NOT INSTALLED at {EXT.dt_app} -- OCR cannot run (brew install --cask devonthink)")
    # what my-ocr takes, as `file --brief` names it -- my-scan reads this line
    # instead of keeping a list of its own, and takes nothing without it
    OUT.result(f"TYPES     {', '.join(INPUT_TYPES)}")
    tools = {n: _tool(n) for n in PDF_TOOLS}
    missing = [n for n, p in tools.items() if p is None]
    OUT.result("TOOLS     " + (f"MISSING {', '.join(missing)} -- brew install poppler qpdf" if missing else ", ".join(PDF_TOOLS)))
    stale = stale_work(s)
    OUT.result("HEALTH    " + (f"ATTENTION -- {len(stale)} work folder(s) of runs that are gone -- '{SCRIPT_NAME} reset go'"
                               if stale else "ok") + f"   [work folders of gone runs {len(stale)}]")
    OUT.result(f"CONFIG    {s.files[0] if s.files else 'none found -- built-in defaults (' + SCRIPT_NAME + ' --create-config prints them)'}")
    OUT.det(f"          state {s.state_dir}")
    OUT.det(f"          failed documents go to {s.move_failed_to or '(nowhere: they stay where they are)'}")
    return 0


def cmd_reset(s: Settings, go: bool) -> int:
    """my-ocr's machinery back to clean after a run that was killed: a mutex
    whose owner is gone, the work folders of gone runs (copies only). An
    original is never part of it -- my-ocr replaces one only in a single
    rename -- and a LIVE run is never touched. Shows; 'go' does."""
    found = 0
    mutex = s.state_dir / "mutex"
    if mutex.is_dir():
        pid, line = owner_of(mutex)
        if pid is not None and not _alive(pid):
            found += 1
            OUT.msg(f" >>> {'removed' if go else 'would remove'} the OCR mutex of run {pid}, which is gone ({line})")
            if go:
                with contextlib.suppress(OSError):
                    (mutex / "owner").unlink()
                mutex.rmdir()
        else:
            OUT.msg(f" >>> an OCR is running ({line or 'owner not written yet'}) -- left alone")
    for p in stale_work(s):
        found += 1
        OUT.msg(f" >>> {'removed' if go else 'would remove'} the work folder of run {p.name}, which is gone (copies only): {p}")
        if go:
            shutil.rmtree(p)
    if not found:
        OUT.msg(" >>> nothing to reset")
    elif not go:
        OUT.msg(f"    > nothing was changed -- '{SCRIPT_NAME} reset go' does it")
    OUT.det("    > DEVONthink's my-ocr group is cleared by the next run, which starts it anyway")
    return 0


# --- 5. the admin flags -----------------------------------------------------

def build_id() -> str:
    return hashlib.sha256(Path(os.path.realpath(__file__)).read_bytes()).hexdigest()[:12]


def version_line() -> str:
    """The exact bytes (build id) and, in a checkout of my-ocr's OWN repository,
    how far they are past the release they are based on. The release commit is
    the last one that changed the SCRIPT_VERSION line -- `my-rollout release`
    tags nothing, so the nearest tag lags every release -- and the count takes
    this file's commits only: the repository holds my-ocr-finereader.sh too.
    Base, HEAD and count are printed verbatim. A copy in a foreign repo must
    not count that one's history; the link is followed first, as an installed
    link may point into another repo."""
    me = Path(os.path.realpath(__file__))
    bid = build_id()

    def git(*a: str) -> str:
        r = subprocess.run(["git", "-C", str(me.parent), *a], capture_output=True, text=True, timeout=10)
        return r.stdout.strip() if r.returncode == 0 else ""

    try:
        if git("remote", "get-url", "origin").endswith((REPOSITORY, REPOSITORY + ".git")) \
                and git("ls-files", me.name) == me.name:
            base = git("log", "-n", "1", "--format=%h", "-G", "^SCRIPT_VERSION:", "--", me.name)
            n = git("rev-list", "--count", f"{base}..HEAD", "--", me.name) if base else ""
            if n == "0":
                return f"{SCRIPT_NAME} {SCRIPT_VERSION} ({base}: the {SCRIPT_VERSION} release commit, build {bid})"
            if n:
                return (f"{SCRIPT_NAME} {SCRIPT_VERSION}+{n} ({base}..{git('rev-parse', '--short', 'HEAD')}: {n} "
                        f"commit(s) of {SCRIPT_NAME} past the {SCRIPT_VERSION} release, unreleased, build {bid})")
    except (OSError, subprocess.SubprocessError):
        pass
    return f"{SCRIPT_NAME} {SCRIPT_VERSION} ({SCRIPT_COMMIT}, build {bid})"


def cmd_test_mail(s: Settings) -> int:
    """ONE alert through send_alert(), the call the real STUCK alerts make."""
    body = (f"This is a test mail from '{SCRIPT_NAME} --test-mail'. It went out through\n"
            f"send_alert(), the call my-ocr's real STUCK alerts use.\n\n"
            f"Host:    {socket.gethostname().split('.')[0]}\nUser:    {getpass.getuser()}\n"
            f"Time:    {datetime.datetime.now().astimezone():%Y-%m-%d %H:%M:%S %Z}\n"
            f"Config:  {s.files[0] if s.files else 'none (built-in defaults)'}\nVersion: {version_line()}")
    rc = send_alert(s.notify_cmd, f"{SCRIPT_NAME} test mail", "test alert -- a test mail went out too", body)
    if rc != 0:
        err("00033", f"test mail NOT sent to {s.notify_cmd}'s default recipient [{s.notify_cmd} rc {rc}]")
    OUT.result(f" >>> test mail sent to {s.notify_cmd}'s default recipient [{s.notify_cmd} rc {rc}]")
    return 0


def create_config(target: Optional[str]) -> int:
    if target is None:
        sys.stdout.write(DEFAULT_CONFIG)
        return 0
    p = Path(target)
    try:
        with p.open("x", encoding="utf-8") as f:
            f.write(DEFAULT_CONFIG)
    except FileExistsError:
        err("00034", f"{p} exists -- never written over (compare: {SCRIPT_NAME} --create-config | diff - {p})")
    OUT.result(f" >>> wrote the default config to {p}")
    return 0


# --- 5. the command line ------------------------------------------------------

HELP: Final = f"""\
usage: {SCRIPT_NAME} [OPTIONS] [--] [<FILE>..]
       {SCRIPT_NAME} [OPTIONS] status | reset [go]
       {SCRIPT_NAME} [OPTIONS] clip [start [--append] | stop]

Make scanned PDFs and pictures (JPEG, PNG, TIFF) searchable with DEVONthink's
OCR (the ABBYY FineReader engine). Each document that is OCRed is REPLACED
by the searchable PDF -- a picture by a PDF of the same name -- and the
original goes to the Trash (--keep-originals: is kept). Nothing is replaced before the result has passed
the check: it parses, kept every page, qpdf calls it sound.

A page on which that OCR finds little or no text -- a label on a dark box, a
photographed parcel, a QR code -- is read again by macOS itself, on this Mac:
its text, and what its QR and bar codes say, are laid over the page unseen.
A PDF with little text on every page -- a picture -- keeps its own pages.

A page whose text nobody can search is read again by macOS as well: print
lying on its side that an OCR took for level lines, or letters a PDF stores
as mere numbers. A document that has text is judged by it, OCRed before or
not: its garbled pages alone are read, the others and everything seen stay as
they are, and DEVONthink is not asked.

<FILE>s come from the command line and --file; from stdin only when neither
names any. Skipped, and left where they are: documents already OCRed (their
PDF Producer contains "{PRODUCER_TAG}"; one without any text, or with a
garbled one, is read again until macOS has seen it, too), those that open with a password only
(listed), names matching NO_OCR_FILENAME_PATTERNS, folders, other file types. A
PDF that opens for everybody but is protected against changes is OCRed; the
searchable PDF is no longer protected.

The outcome of each document:
  OCRed     the searchable PDF is in its place
  read again  the text macOS read on its garbled pages is in it, with each
            number (a serial, a part's) that only the old text had
  no text   neither reader finds any (a photograph, a blank page): a PDF
            original is KEPT and marked as done, so no later run OCRs it again
  REFUSED   the result failed the check -- the original was NOT replaced
  FAILED    DEVONthink could not OCR it -- or it found no text and macOS could
            not read the pages again; or macOS could not read garbled pages
            (that document stays where it is)
REFUSED and FAILED documents move to MOVE_FAILED_TO / --move-failed-to when
one is set, and otherwise stay where they are. One OCR runs at a time: a
second run waits for its turn. DEVONthink gets OCR_TIMEOUT seconds per
document; then my-ocr quits it and tries once more, alerting (notification,
mail, a marker on the Desktop). A second time stops the run: that document
counts as FAILED, the documents after it are not touched, the exit code is 1.
If the macOS reader hits its time limit, my-ocr tries the same pages once more.

COMMANDS
  status                  what my-ocr is doing and what it needs -- read-only;
                          -V adds the paths (--status / -S: the same)
  reset [go]              clear what a killed run left: a mutex whose owner
                          is gone, its work folder (copies only). Shows what
                          it would do; 'go' does it. A live run is left alone.
  clip                    text from screenshots: is it watching, its counts,
                          and how it is used
  clip start [--append]   watch the clipboard: each new screenshot in it is
                          replaced by its text, lines joined with one space;
                          a sound says it is done.
                          --append: the text of all screenshots since start;
                          lines the new one shows again are not repeated. No
                          such line: all of it is added, with a warning sound
  clip stop               stop watching; the text stays in the clipboard

OPTIONS
  -f, --file <FILE>         read the names to OCR from FILE, one per line
  --move-failed-to <DIR>    where REFUSED and FAILED documents go (else MOVE_FAILED_TO)
  --keep-originals          an original goes below STATE_DIR/originals, at its
                            own path, instead of into the Trash
  -F, --force               OCR documents that are already OCRed, too
  -Q, --quiet               nothing on the terminal but errors
  -V, --verbose             also each skipped file, and the paths
  -D, --debug               also the diagnostics (~~~); implies -V
  -l, --log / -L, --no-log  keep the LOGFILE record of this run / keep none
  --config <FILE>           read FILE instead of searching for one
  --create-config [<FILE>]  the default config, to stdout or into a new FILE
  --test-mail               send one alert the way a STUCK alert goes, and exit
  --run-tests [<FILTER>]    the built-in tests (TAP) -- all, or those whose
                            name holds FILTER; --list prints "<title> TAB <fn>"
                            per test; --titles <FILE> runs FILE's titles
  --version                 the exact build
  -h, --help                this

CONFIG  KEY="value" lines, read and never run -- the first found of
  $MY_OCR_CONFIG, --config <FILE>,
  {', '.join(str(p).replace(str(Path.home()), "~", 1) for p in config_search_paths(Site(config_search_dir="$CONFIG_SEARCH_DIR")))}
  None found: the defaults that --create-config prints.
  {EXT.site_conf}, when there, is read first: the site's CONFIG_SEARCH_DIR,
  and DATA_BASE_DIR / LOG_BASE_DIR, under which STATE_DIR and LOGFILE lie
  by default (without it: /var/db, /var/log, no search directory).

EXIT  0 the run finished (each document's outcome is in the report);
      1 an error -- one line on stderr; 130 Ctrl-C; 143 SIGTERM;
      70 a bug -- one line, the trace in a file

EXAMPLES
  {SCRIPT_NAME} scan.pdf
  {SCRIPT_NAME} --move-failed-to ~/failed *.pdf
  ls *.pdf | {SCRIPT_NAME}"""


@dataclass
class Cli:
    command: str = "ocr"                  # ocr, status, reset, clip, help
    go: bool = False
    clip: str = ""                        # start, stop; watch: the background process itself; "": its status
    append: bool = False
    files: List[str] = field(default_factory=lambda: [])
    files_given: bool = False
    file_list: Optional[str] = None
    move_failed_to: Optional[str] = None
    force: bool = False
    keep_originals: bool = False
    quiet: bool = False
    vrb: bool = False
    dbg: bool = False
    log: Optional[bool] = None
    config: Optional[str] = None


# the verbs the FineReader version had, answered instead of being read as files
GONE_VERBS: Final = {
    "setup": "is not needed any more -- my-ocr asks DEVONthink directly, nothing is wired up. "
             f"'{SCRIPT_NAME} status' says what is missing",
    "install": "is not needed any more -- see 'setup'",
    "uninstall": "has nothing to remove any more -- the FineReader Folder Action of the old my-ocr is "
                 "removed with FineReader itself",
    "stamp-version": "is gone -- '--version' names the exact bytes by themselves",
}


def parse_cli(argv: Sequence[str]) -> Cli:
    """Options anywhere before '--'; a bare word is a FILE, except the verbs."""
    c = Cli()
    it = iter(argv)
    rest = False
    for a in it:
        if rest or not a.startswith("-") or a == "-":
            if not rest and not c.files and c.command == "ocr" and a in ("status", "reset", "clip"):
                c.command = a
            elif not rest and c.command == "reset" and a == "go":
                c.go = True
            elif not rest and c.command == "clip" and not c.clip and a in ("start", "stop", "watch"):
                c.clip = a
            elif not rest and not c.files and a in GONE_VERBS and not os.path.lexists(a):
                err("00035", f"'{a}' {GONE_VERBS[a]}")
            else:
                c.files.append(a)
                c.files_given = True
            continue
        key, eq, val = a.partition("=")
        if a == "--":
            rest = True
            c.files_given = True
        elif a in ("-S", "--status"):
            c.command = "status"
        elif a == "--test-mail":
            c.command = "test-mail"
        elif a in ("-Q", "--quiet"):
            c.quiet = True
        elif a in ("-V", "--verbose"):
            c.vrb = True
        elif a in ("-D", "--debug"):
            c.dbg = True
        elif a in ("-F", "--force"):
            c.force = True
        elif a == "--append":
            c.append = True
        elif a == "--keep-originals":
            c.keep_originals = True
        elif a in ("-l", "--log"):
            c.log = True
        elif a in ("-L", "--no-log"):
            c.log = False
        elif key in ("-f", "--file", "--move-failed-to", "--config"):
            v = val if eq else next(it, None)
            if not v:
                err("00036", f"{key} needs a value ({SCRIPT_NAME} --help)")
            if key == "--move-failed-to":
                if not Path(v).is_dir():
                    err("00037", f"--move-failed-to '{v}' is not a folder -- create it, or leave it out to keep "
                                 f"failed documents where they are")
                c.move_failed_to = v
            elif key == "--config":
                c.config = v
            else:
                c.file_list = v
        elif a in ("-h", "--help"):
            c.command = "help"
        else:
            verb = a.lstrip("-")
            hint = f" -- you mean `{SCRIPT_NAME} {verb}`" if verb in ("reset", "clip") else f" ({SCRIPT_NAME} --help)"
            if a == "--smart-append":
                hint = " -- you mean --append: it skips repeated lines itself"
            err("00038", f"no such option '{a}'{hint}")
    if c.command in ("status", "reset") and c.files:
        err("00039", f"'{c.command}' takes no files: {' '.join(c.files)[:60]}")
    if c.command == "clip" and c.files:
        err("00040", f"'clip' takes start or stop, or nothing -- not '{' '.join(c.files)[:60]}'")
    if c.append and c.clip not in ("start", "watch"):
        err("00041", f"--append goes with '{SCRIPT_NAME} clip start'")
    return c


def setup_output(s: Settings, c: Cli, argv: Sequence[str]) -> None:
    OUT.dbg_on = c.dbg
    OUT.vrb = c.dbg or c.vrb
    OUT.quiet = c.quiet and not OUT.vrb      # -V beats -Q
    if c.log if c.log is not None else s.log:
        try:
            s.logfile.parent.mkdir(parents=True, exist_ok=True)
            OUT.log = s.logfile.open("a", encoding="utf-8")
        except OSError as e:
            err("00042", f"cannot write the LOGFILE {s.logfile}: {e.strerror} (-L runs without one)")
        OUT.record(f"==== {SCRIPT_NAME} {shlex.join(argv)}   [in {Path.cwd()}]")


def run(argv: Sequence[str]) -> int:
    first, _, value = (argv[0] if argv else "").partition("=")
    if first == "--run-tests":
        return run_tests(argv[1:])
    if first == "--version":
        OUT.result(version_line())
        return 0
    if first == "--create-config":
        return create_config(value or (argv[1] if len(argv) > 1 else None))
    c = parse_cli(argv)
    if c.command == "help" or (not argv and sys.stdin.isatty()):
        OUT.result(HELP)
        return 0
    s = dataclasses.replace(load_settings(c.config), keep_originals=c.keep_originals)
    if c.move_failed_to is not None:
        s = dataclasses.replace(s, move_failed_to=c.move_failed_to)
    elif s.move_failed_to and not Path(s.move_failed_to).is_dir():
        err("00043", f"MOVE_FAILED_TO '{s.move_failed_to}' is not a folder ({s.files[0] if s.files else 'config'})")
    setup_output(s, c, argv)
    if c.command == "test-mail":
        return cmd_test_mail(s)
    if c.command == "status":
        return cmd_status(s)
    if c.command == "reset":
        return cmd_reset(s, c.go)
    if c.command == "clip":
        return cmd_clip(s, c)
    return cmd_ocr(s, c)


def trace_file() -> Path:
    log = Path(OUT.log.name) if OUT.log is not None else None
    folder = log.parent if log is not None and os.access(log.parent, os.W_OK) else Path(tempfile.gettempdir())
    return folder / f"{SCRIPT_NAME}.{datetime.datetime.now():%Y-%m-%d_%H%M%S}.{os.getpid()}.trace"


def main(argv: Sequence[str]) -> int:
    """Every way a run ends: 0; 1 with ONE error line; 130 Ctrl-C; 143 SIGTERM;
    70 and a trace file on a bug -- never a traceback on the screen."""
    try:
        return run(argv)
    except OcrError as e:
        OUT.error(f"ERROR {e.code} [1]: {e.text}")
        return 1
    except KeyboardInterrupt:
        OUT.error(f"{SCRIPT_NAME}: interrupted (Ctrl-C) while {_phase} -- no original was touched by the "
                  f"document in hand; run it again to go on")
        return 130
    except _Terminated:
        OUT.error(f"{SCRIPT_NAME}: stopped (SIGTERM) while {_phase} -- no original was touched by the "
                  f"document in hand; run it again to go on")
        return 143
    except OSError as e:
        OUT.error(f"ERROR 00044 [1]: while {_phase}: {e.strerror or e}" + (f": {e.filename}" if e.filename else ""))
        return 1
    except Exception as e:   # a bug: one line here, the trace in a file  # noqa: BLE001
        where = trace_file()
        try:
            where.write_text(f"{version_line()}\nargv: {list(argv)}\n\n{traceback.format_exc()}", encoding="utf-8")
        except OSError:
            where = Path("(not written)")
        OUT.error(f"ERROR 00045 [70]: unexpected {type(e).__name__} while {_phase} -- the trace: {where}")
        return 70
    finally:
        if OUT.log is not None:
            OUT.log.close()
            OUT.log = None


def _on_term(signum: int, frame: object) -> None:
    raise _Terminated()


# --- 6. --run-tests ----------------------------------------------------------
# TAP: the plan first, then "ok K - name" / "not ok K - name" as each ends.
# DEVONthink is a stub osascript that follows a script of answers; my-notify a
# stub that records its arguments; the Trash a folder of the test's own.

def t_mkpdf(path: Path, pages: int, producer: str, text: str = "Hello OCR") -> Path:
    """A small, valid PDF: `pages` pages, a Producer, a text layer or none."""
    body = f"BT /F1 24 Tf 40 100 Td ({text}) Tj ET".encode()
    objs: Dict[int, bytes] = {}
    nxt = 3
    stream_id = font_id = 0
    if text:
        stream_id, font_id, nxt = nxt, nxt + 1, nxt + 2
        objs[stream_id] = b"<< /Length %d >>\nstream\n" % len(body) + body + b"\nendstream"
        objs[font_id] = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"
    page_ids = list(range(nxt, nxt + pages))
    info_id = nxt + pages
    for pid in page_ids:
        extra = f" /Contents {stream_id} 0 R /Resources << /Font << /F1 {font_id} 0 R >> >>" if text else " /Resources << >>"
        objs[pid] = f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 200]{extra} >>".encode()
    objs[1] = b"<< /Type /Catalog /Pages 2 0 R >>"
    objs[2] = f"<< /Type /Pages /Kids [{' '.join(f'{p} 0 R' for p in page_ids)}] /Count {pages} >>".encode()
    objs[info_id] = f"<< /Producer ({producer}) >>".encode()
    out = b"%PDF-1.4\n"
    offs: Dict[int, int] = {}
    for num in sorted(objs):
        offs[num] = len(out)
        out += b"%d 0 obj\n" % num + objs[num] + b"\nendobj\n"
    x, top = len(out), max(offs) + 1
    out += b"xref\n0 %d\n0000000000 65535 f \n" % top
    for n in range(1, top):
        out += b"%010d 00000 n \n" % offs.get(n, 0)
    out += f"trailer\n<< /Size {top} /Root 1 0 R /Info {info_id} 0 R >>\nstartxref\n{x}\n%%EOF\n".encode()
    path.write_bytes(out)
    return path


# The stub osascript: reads the script on stdin, answers by its first line.
# For OCR it takes the next line of <dir>/engine.plan:
#   ok <file>       export <file> (as DEVONthink would: under the record's name)
#   err <n> <text>  answer ERR <n> <text>
#   hang            sleep long (my-ocr's timeout fires)
# For the second reader it prints <dir>/reader.plan (its JSON), "fail" fails,
# without one it read nothing. Every call is recorded in <dir>/engine.calls.
# As clip's helper (its script comes as an argument) it takes each line that is
# added to <dir>/clip.shots for a screenshot -- its message in JSON, "die" ends
# it -- and adds the answer to <dir>/clip.written.
_T_ENGINE: Final = r'''#!/usr/bin/env python3
import os, shutil, sys, time
d = os.environ["MY_OCR_T_DIR"]
if "-e" in sys.argv:
    import json
    def held(name):
        p = os.path.join(d, name)
        return open(p, encoding="utf-8").read().splitlines() if os.path.exists(p) else []
    parent = os.getppid()
    print('{"ready":true}', flush=True)
    while os.getppid() == parent:
        n, shots = len(held("clip.taken")), held("clip.shots")
        if n >= len(shots):
            time.sleep(0.02); continue
        with open(os.path.join(d, "clip.taken"), "a") as f:
            f.write("x\n")
        shot = json.loads(shots[n])
        if shot == "die":
            sys.exit(1)
        print(json.dumps(shot), flush=True)
        reply = sys.stdin.readline()
        if not reply:
            break
        with open(os.path.join(d, "clip.written"), "a", encoding="utf-8") as f:
            f.write(reply)
        if json.loads(reply)["text"] is not None:
            print('{"written":true}', flush=True)
    sys.exit(0)
script = sys.stdin.read()
op = script.splitlines()[0].split(":")[-1]
args = sys.argv[sys.argv.index("-") + 1:]
with open(os.path.join(d, "engine.calls"), "a") as f:
    f.write(op + " " + " ".join(args) + "\n")
if op == "read":
    told = os.path.join(d, "reader.plan")
    plan = open(told).read() if os.path.exists(told) else ""
    if plan == "fail":
        sys.exit("execution error: no such luck")
    print(plan or "[" + ",".join(['{"lines":[],"codes":[]}'] * len(args)) + "]"); sys.exit(0)
if op != "ocr":
    print("OK\t0"); sys.exit(0)
plan = os.path.join(d, "engine.plan")
lines = open(plan).read().splitlines()
step, rest = (lines[0], lines[1:]) if lines else ("ok", [])
open(plan, "w").write("".join(x + "\n" for x in rest))
word, _, arg = step.partition(" ")
if word == "hang":
    time.sleep(60); sys.exit(0)
if word == "err":
    n, _, text = arg.partition(" ")
    print("ERR\t" + n + "\t" + text); sys.exit(0)
src = arg or args[0]
stem = os.path.splitext(os.path.basename(args[0]))[0]
dst = os.path.join(args[1], stem + ".pdf")
shutil.copyfile(src, dst)
for left in (stem + ".pdf", stem + ".pdf 00-08-01-147.pdf"):      # as DEVONthink leaves them
    try:
        shutil.copyfile(src, os.path.join(d, "Trash", left))
    except OSError:
        pass
print("OK\t" + dst + "\tUUID-1\tdeleted")
'''

_T_NOTIFY: Final = r'''#!/bin/sh
{ printf '%s|' "$@" | tr '\n' ' '; echo; } >> "$MY_OCR_T_DIR/notify.calls"
exit "$(cat "$MY_OCR_T_DIR/notify.rc" 2>/dev/null || echo 0)"
'''

_T_PLAYER: Final = r'''#!/bin/sh
echo "$1" >> "$MY_OCR_T_DIR/sound.calls"
'''


class T:
    """One test: its folder, its stubs, what it found wrong."""

    def __init__(self, folder: Path) -> None:
        self.dir = folder
        self.bad: List[str] = []
        (folder / "Trash").mkdir()
        (folder / "failed").mkdir()
        (folder / "app").mkdir()
        (folder / "helper").mkdir()
        for name, text in (("osascript", _T_ENGINE), ("my-notify", _T_NOTIFY), ("afplay", _T_PLAYER)):
            (folder / name).write_text(text, encoding="utf-8")
            (folder / name).chmod(0o755)

    def check(self, ok: bool, what: str) -> None:
        if not ok:
            self.bad.append(what)

    def config(self, extra: str = "") -> Path:
        p = self.dir / "conf"
        p.write_text(f'STATE_DIR="{self.dir}/state"\nREVEAL_IN_FINDER="never"\nOCR_TIMEOUT="2"\n'
                     f'MUTEX_TIMEOUT="3"\nSTUCK_MARKER_DIR="{self.dir}"\nLOGFILE="{self.dir}/log"\n' + extra,
                     encoding="utf-8")
        return p

    def plan(self, *steps: str) -> None:
        (self.dir / "engine.plan").write_text("".join(x + "\n" for x in steps), encoding="utf-8")

    def calls(self, name: str) -> List[str]:
        p = self.dir / f"{name}.calls"
        return p.read_text(encoding="utf-8").splitlines() if p.is_file() else []

    def run(self, argv: Sequence[str], stdin: str = "") -> Tuple[int, str, str]:
        """The tool in-process, as from a shell: rc, stdout, stderr."""
        out, errs = io.StringIO(), io.StringIO()
        old_in = sys.stdin
        sys.stdin = io.StringIO(stdin)
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(errs):
                rc = main(list(argv))
        finally:
            sys.stdin = old_in
            OUT.__init__()
        return rc, out.getvalue(), errs.getvalue()

    def ocr(self, *args: str, stdin: str = "") -> Tuple[int, str, str]:
        return self.run(["--config", str(self.config()), *args], stdin=stdin)

    def producer(self, p: Path) -> str:
        return pdf_facts(required_tools(), p).producer

    def pages(self, p: Path) -> Optional[int]:
        return pdf_facts(required_tools(), p).pages

    def colour_at(self, p: Path, x: int, y: int) -> Tuple[int, ...]:
        """The colour of page 1 of P, x and y points from its bottom left."""
        d = subprocess.run([required_tools()["pdftoppm"], "-r", "72", "-l", "1", str(p)], capture_output=True).stdout
        size, data = d.split(b"\n", 3)[1], d.split(b"\n", 3)[3]
        wide, high = map(int, size.split())
        at = ((high - 1 - y) * wide + x) * 3
        return tuple(data[at:at + 3])

    def trashed(self) -> List[str]:
        return sorted(x.name for x in (self.dir / "Trash").iterdir())


def t_verify_result(t: T) -> None:
    """The check between a mangled OCR and a lost document."""
    tools = required_tools()
    one = t_mkpdf(t.dir / "one.pdf", 1, "")
    three = t_mkpdf(t.dir / "three.pdf", 3, "")
    five = t_mkpdf(t.dir / "five.pdf", 5, "")
    v = verify_result(tools, one, 3)
    t.check(not v.usable and "LOST pages" in v.why, f"3 in, 1 out must be refused for LOST pages: {v}")
    t.check(verify_result(tools, three, 3).usable, "equal pages are accepted")
    v = verify_result(tools, five, 3)
    t.check(v.usable and any("split" in n for n in v.notes), f"MORE pages is accepted and noted: {v}")
    (t.dir / "empty.pdf").write_bytes(b"")
    t.check(not verify_result(tools, t.dir / "empty.pdf", 3).usable, "an empty file is refused")
    (t.dir / "cut.pdf").write_bytes(three.read_bytes()[:400])
    v = verify_result(tools, t.dir / "cut.pdf", 3)
    t.check(not v.usable, f"a truncated PDF is refused: {v}")
    notext = t_mkpdf(t.dir / "notext.pdf", 3, "", text="")
    v = verify_result(tools, notext, 3)
    t.check(v.usable and v.no_text, f"NO text is accepted AND flagged, not refused: {v}")
    notext1 = t_mkpdf(t.dir / "notext1.pdf", 1, "", text="")
    v = verify_result(tools, notext1, 3)
    t.check(not v.usable and "LOST pages" in v.why, f"no text does not wave lost pages through: {v}")


def t_tag_in_place(t: T) -> None:
    tools = required_tools()
    doc = t_mkpdf(t.dir / "doc.pdf", 3, "SomeScanner", text="")
    doc.chmod(0o640)
    why = tag_producer(tools, doc, PRODUCER_NOTEXT)
    t.check(why == "", f"tagged: {why}")
    f = pdf_facts(tools, doc)
    t.check(PRODUCER_TAG in f.producer and f.pages == 3, f"Producer and pages after the tag: {f}")
    t.check(qpdf_check(tools, doc) in (0, 3), "still passes qpdf --check")
    t.check(doc.stat().st_mode & 0o777 == 0o640, f"its mode is kept: {oct(doc.stat().st_mode & 0o777)}")
    t.check(sorted(x.name for x in t.dir.iterdir() if x.name.startswith(".")) == [], "no temp file left beside it")
    noinfo = t.dir / "noinfo.pdf"
    noinfo.write_bytes(t_mkpdf(t.dir / "x.pdf", 2, "").read_bytes().replace(b" /Info ", b" /NoInfo "))
    t.check(tag_producer(tools, noinfo, PRODUCER_OCRED) == "" and PRODUCER_OCRED in t.producer(noinfo),
            "a PDF with no /Info gets one")


def t_qpdf_warnings_tagged(t: T) -> None:
    """THE REAL CASE: a PDF whose qpdf check exits 3 (warnings only, here a
    missing 'endobj' as seen in macOS-made PDFs 1.3). Both --json-output and
    --update-from-json exit 3 while succeeding; tag_producer must accept rc 3
    and still run its page/check/Producer proofs."""
    tools = required_tools()

    def missing_endobj(path: Path, text: str) -> Path:
        raw = t_mkpdf(path, 1, "SomeScanner", text=text).read_bytes()
        # Same length as b"endobj" so xref offsets stay exact and only 'expected endobj' fires
        path.write_bytes(raw.replace(b"endobj", b"      ", 1))
        t.check(qpdf_check(tools, path) == 3, f"fixture {path.name} triggers qpdf warning (rc 3): {qpdf_check(tools, path)}")
        return path

    # 1. OCRed result has a missing endobj: gets its text and its mark
    doc = t_mkpdf(t.dir / "warn.pdf", 1, "SomeScanner", text="")
    res = missing_endobj(t.dir / "res_warn.pdf", text="Hello OCR")
    t.plan("ok " + str(res))
    rc, out, errs = t.ocr(str(doc))
    t.check(rc == 0 and "1 OCRed" in out, f"OCRed despite qpdf rc 3: rc {rc} {out}{errs}")
    t.check(t.producer(doc) == PRODUCER_OCRED, f"got its Producer mark: {t.producer(doc)!r}")
    t.check(text_chars(tools, doc) > 0, "got its text layer")
    t.check(qpdf_check(tools, doc) in (0, 3), f"result survives qpdf --check: {qpdf_check(tools, doc)}")

    # 2. no-text original itself has a missing endobj: kept and marked in place
    notext = missing_endobj(t.dir / "notext_warn.pdf", text="")
    t.plan("ok " + str(t_mkpdf(t.dir / "res_notext.pdf", 1, "", text="")))
    rc, out, errs = t.ocr(str(notext))
    t.check(rc == 0 and "1 with no text" in out, f"no-text marked despite qpdf rc 3: rc {rc} {out}{errs}")
    t.check(t.producer(notext) == PRODUCER_NOTEXT, f"no-text got its mark: {t.producer(notext)!r}")


def t_ocr_replaces_in_place(t: T) -> None:
    """The everyday path, as my-scan calls it."""
    doc = t_mkpdf(t.dir / "scan.pdf", 2, "SomeScanner", text="")
    before = doc.read_bytes()
    t.plan("ok " + str(t_mkpdf(t.dir / "res.pdf", 2, "")))
    rc, out, errs = t.ocr("--move-failed-to", str(t.dir / "failed"), str(doc))
    t.check(rc == 0, f"rc {rc}: {errs}")
    t.check(PRODUCER_OCRED == t.producer(doc), f"the original's place holds the tagged result: {t.producer(doc)!r}")
    t.check(t.trashed() == ["scan.pdf"] and (t.dir / "Trash" / "scan.pdf").read_bytes() == before,
            f"the ORIGINAL bytes are in the Trash: {t.trashed()}")
    t.check(">RESULT< 1 file(s): 1 OCRed" in out, f"the summary: {out}")
    t.check(not any((t.dir / "state" / "work").iterdir()), "the work folder is gone")
    t.check(not (t.dir / "state" / "mutex").exists(), "the mutex is released")
    calls = t.calls("engine")
    t.check(calls[:1] == ["sweep "] and calls[1].startswith("ocr ") and "/state/work/" in calls[1],
            f"DEVONthink saw a COPY in the work folder, after the sweep: {calls}")


def t_preserves_metadata(t: T) -> None:
    """Finder tags (com.apple.metadata:_kMDItemUserTags), other xattrs, mode
    and modification date survive OCR replacement (install), no-text in-place
    marking (tag_producer), picture-to-PDF conversion, and read-only originals;
    a locked (uchg) original leaves no stray temp file."""
    import stat

    def set_tags(p: Path, tags: List[str]) -> None:
        raw = plistlib.dumps(tags, fmt=plistlib.FMT_BINARY)
        r = _run(["/usr/bin/xattr", "-wx", "com.apple.metadata:_kMDItemUserTags", raw.hex(), str(p)])
        t.check(r.returncode == 0, f"set Finder tags on {p.name}: {r.stderr}")

    def get_tags(p: Path) -> Optional[List[str]]:
        r = _run(["/usr/bin/xattr", "-px", "com.apple.metadata:_kMDItemUserTags", str(p)])
        if r.returncode != 0:
            return None
        loaded: object = plistlib.loads(bytes.fromhex("".join(r.stdout.split())))
        return [str(x) for x in cast(List[object], loaded)] if isinstance(loaded, list) else None

    old_mtime = 1577836800          # 2020-01-01T00:00:00Z

    # 1. OCRed PDF (install)
    doc = t_mkpdf(t.dir / "scan.pdf", 2, "SomeScanner", text="")
    set_tags(doc, ["Tax\n0", "Red\n6"])
    _run(["/usr/bin/xattr", "-w", "com.apple.metadata:kMDItemFinderComment", "keep this", str(doc)])
    doc.chmod(0o640)
    os.utime(doc, (old_mtime, old_mtime))
    t.plan("ok " + str(t_mkpdf(t.dir / "res.pdf", 2, "")))
    rc, _, errs = t.ocr(str(doc))
    t.check(rc == 0 and t.producer(doc) == PRODUCER_OCRED, f"OCRed: rc {rc} {errs}")
    t.check(get_tags(doc) == ["Tax\n0", "Red\n6"], f"OCRed PDF kept Finder tags: {get_tags(doc)!r}")
    c = _run(["/usr/bin/xattr", "-p", "com.apple.metadata:kMDItemFinderComment", str(doc)])
    t.check(c.returncode == 0 and c.stdout.strip() == "keep this", f"OCRed PDF kept Finder comment: {c.stdout!r}")
    t.check(int(doc.stat().st_mtime) == old_mtime, f"OCRed PDF kept mtime: {doc.stat().st_mtime}")
    t.check(doc.stat().st_mode & 0o777 == 0o640, f"OCRed PDF kept mode: {oct(doc.stat().st_mode & 0o777)}")
    trashed = t.dir / "Trash" / "scan.pdf"
    t.check(get_tags(trashed) == ["Tax\n0", "Red\n6"] and int(trashed.stat().st_mtime) == old_mtime,
            f"Trash backup kept Finder tags and mtime: {get_tags(trashed)!r} {trashed.stat().st_mtime}")

    # 2. no-text PDF kept and marked in place (tag_producer)
    photo = t_mkpdf(t.dir / "photo.pdf", 1, "SomeScanner", text="")
    set_tags(photo, ["Receipt\n0"])
    photo.chmod(0o640)
    os.utime(photo, (old_mtime, old_mtime))
    t.plan("ok " + str(t_mkpdf(t.dir / "res_notext.pdf", 1, "", text="")))
    rc, _, errs = t.ocr(str(photo))
    t.check(rc == 0 and t.producer(photo) == PRODUCER_NOTEXT, f"no-text marked: rc {rc} {errs}")
    t.check(get_tags(photo) == ["Receipt\n0"], f"no-text PDF kept Finder tags: {get_tags(photo)!r}")
    t.check(int(photo.stat().st_mtime) == old_mtime, f"no-text PDF kept mtime: {photo.stat().st_mtime}")
    t.check(photo.stat().st_mode & 0o777 == 0o640, f"no-text PDF kept mode: {oct(photo.stat().st_mode & 0o777)}")

    # 3. picture -> PDF (install, original != target)
    img = t_mkpng(t.dir / "pic.png")
    set_tags(img, ["Scan\n0"])
    os.utime(img, (old_mtime, old_mtime))
    t.plan("ok " + str(t_mkpdf(t.dir / "res_pic.pdf", 1, "")))
    rc, _, errs = t.ocr(str(img))
    pdf = t.dir / "pic.pdf"
    t.check(rc == 0 and pdf.is_file() and not img.exists(), f"pic.png -> pic.pdf: rc {rc} {errs}")
    t.check(get_tags(pdf) == ["Scan\n0"], f"pic.pdf kept Finder tags: {get_tags(pdf)!r}")
    t.check(int(pdf.stat().st_mtime) == old_mtime, f"pic.pdf kept mtime: {pdf.stat().st_mtime}")

    # 4. read-only (0444) PDF
    ro = t_mkpdf(t.dir / "ro.pdf", 1, "SomeScanner", text="")
    set_tags(ro, ["Archive\n0"])
    os.utime(ro, (old_mtime, old_mtime))
    ro.chmod(0o444)
    try:
        t.plan("ok " + str(t_mkpdf(t.dir / "res_ro.pdf", 1, "")))
        rc, _, errs = t.ocr(str(ro))
        t.check(rc == 0 and t.producer(ro) == PRODUCER_OCRED, f"read-only PDF OCRed: rc {rc} {errs}")
        t.check(get_tags(ro) == ["Archive\n0"], f"read-only PDF kept Finder tags: {get_tags(ro)!r}")
        t.check(int(ro.stat().st_mtime) == old_mtime, f"read-only PDF kept mtime: {ro.stat().st_mtime}")
        t.check(ro.stat().st_mode & 0o777 == 0o444, f"read-only PDF kept mode: {oct(ro.stat().st_mode & 0o777)}")
    finally:
        for p in (ro, t.dir / "Trash" / "ro.pdf"):
            if p.exists():
                p.chmod(0o644)

    # 5. locked (uchg) PDF: replacement fails cleanly with no leftover temp file
    locked = t_mkpdf(t.dir / "locked.pdf", 1, "SomeScanner", text="")
    if hasattr(os, "chflags"):
        os.chflags(str(locked), stat.UF_IMMUTABLE)
        try:
            t.plan("ok " + str(t_mkpdf(t.dir / "res_locked.pdf", 1, "")))
            rc, out, _ = t.ocr(str(locked))
            t.check(rc == 0 and "FAILED" in out, f"locked PDF reported FAILED: {out}")
            leftovers = [x.name for x in t.dir.iterdir() if x.name.startswith(".")]
            t.check(leftovers == [], f"no leftover locked temp file: {leftovers}")
        finally:
            for p in (locked, t.dir / "Trash" / "locked.pdf", *[x for x in t.dir.iterdir() if x.name.startswith(".")]):
                if p.exists():
                    with contextlib.suppress(OSError):
                        os.chflags(str(p), 0)


def t_mkpng(path: Path) -> Path:
    """A real 1x1 PNG -- `file` must recognise it."""
    import struct
    import zlib

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    path.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 0, 0, 0, 0))
                     + chunk(b"IDAT", zlib.compress(b"\0\0")) + chunk(b"IEND", b""))
    return path


def t_image_becomes_pdf(t: T) -> None:
    img = t_mkpng(t.dir / "photo.png")
    t.plan("ok " + str(t_mkpdf(t.dir / "res.pdf", 1, "")))
    rc, out, errs = t.ocr(str(img))
    t.check(rc == 0 and (t.dir / "photo.pdf").is_file() and not img.exists(), f"photo.png -> photo.pdf: {out}{errs}")
    t.check(t.trashed() == ["photo.png"], f"the picture is in the Trash: {t.trashed()}")
    t.check(t.calls("engine")[1].split()[1].endswith("-1.png"), f"DEVONthink got it as a picture: {t.calls('engine')}")
    t_mkpng(img)
    t.plan("ok " + str(t_mkpdf(t.dir / "res.pdf", 1, "")))
    rc, out, errs = t.ocr(str(img))
    t.check(rc == 0 and img.exists() and "FAILED" in out and "already exists" in out,
            f"a PDF of that name is never overwritten: {out}{errs}")


def t_refused_rolls_back(t: T) -> None:
    """A result that LOST a page: the original stays the document, untouched."""
    result = t_mkpdf(t.dir / "res.pdf", 2, "")
    failed = t.dir / "failed"
    for name, move in (("scan.pdf", False), ("quarantined.pdf", True)):
        doc = t_mkpdf(t.dir / name, 3, "SomeScanner")
        before = doc.read_bytes()
        t.plan("ok " + str(result))
        args = ["--move-failed-to", str(failed)] if move else []
        rc, out, errs = t.ocr(*args, str(doc))
        kept = failed / name if move else doc
        t.check(rc == 0 and "REFUSED" in out and "LOST pages" in out, f"{name}: refused with the reason: rc {rc} {out}{errs}")
        t.check(kept.is_file() and kept.read_bytes() == before and doc.exists() == (not move),
                f"{name}: the original should be unchanged at {kept}")
    notices = t.calls("notify")
    t.check(sum("OCR REFUSED" in c for c in notices) == 2, f"the user is told about both refusals: {notices}")
    t.check(t.trashed() == ["quarantined.my-ocr-result.pdf", "scan.my-ocr-result.pdf"],
            f"both bad results went to the Trash, named: {t.trashed()}")


def t_no_text_keeps_original(t: T) -> None:
    doc = t_mkpdf(t.dir / "photo.pdf", 1, "SomeScanner", text="")
    t.plan("ok " + str(t_mkpdf(t.dir / "res.pdf", 1, "", text="")))
    rc, out, errs = t.ocr(str(doc))
    t.check(rc == 0 and t.producer(doc) == PRODUCER_NOTEXT, f"the original is kept and marked: {t.producer(doc)!r} {errs}")
    t.check("1 with no text" in out, f"reported on its own: {out}")
    rc, out, _ = t.ocr(str(doc))
    t.check(rc == 0 and "1 already OCRed" in out and [c.split()[0] for c in t.calls("engine")] == ["sweep", "ocr", "read"],
            f"a marked original is never OCRed again: {out} {t.calls('engine')}")


_FLAT: Final = [0.1, 0.5, 0.6, 0.5, 0.1, 0.55]        # a line's three corners, level


def t_second_reader_adds_what_was_missed(t: T) -> None:
    """A label on a dark box: the OCR finds nothing, macOS reads it, and its
    code. The words go over the ORIGINAL, which goes to the Trash."""
    import json
    doc = t_mkpdf(t.dir / "box.pdf", 2, "SomeScanner", text="")
    before = doc.read_bytes()
    t.plan("ok " + str(t_mkpdf(t.dir / "res.pdf", 2, "", text="")))
    (t.dir / "reader.plan").write_text(json.dumps([
        {"lines": [], "codes": []},
        {"lines": [["Portable Speaker", *_FLAT]], "codes": [["https://example.org/setup", "", 0, .1, .1, .3, .1, .1, .3]]}]),
        encoding="utf-8")
    rc, out, errs = t.ocr(str(doc))
    text = _run(["pdftotext", str(doc), "-"]).stdout.split("\f")
    t.check(rc == 0 and "1 OCRed" in out, f"counts as OCRed: {out}{errs}")
    t.check("macOS read 1 line and 1 code the OCR had missed, on page 2" in out, f"said: {out}")
    t.check(text[0].strip() == "" and "Portable Speaker" in text[1] and "https://example.org/setup" in text[1],
            f"on its own page: {text}")
    producer = t.producer(doc)
    t.check(producer == PRODUCER_BOTH and "macOS" in producer and t.pages(doc) == 2, f"marked: {producer!r}")
    t.check(t.trashed() == ["box.pdf"] and (t.dir / "Trash" / "box.pdf").read_bytes() == before, f"Trash: {t.trashed()}")


def t_second_reader_only_for_thin_pages(t: T) -> None:
    """A page of ordinary text is never read twice; where the OCR read as much
    as macOS, only the code's words are added."""
    import json
    full = t_mkpdf(t.dir / "letter.pdf", 1, "S", text="")
    (t.dir / "r1.pdf").write_bytes(words_pdf([((3000, 2000), [Words("words " * 90, (.1, .5, .9, .5, .1, .55))])]))
    t.plan("ok " + str(t.dir / "r1.pdf"))
    t.ocr(str(full))
    t.check([c.split()[0] for c in t.calls("engine")] == ["sweep", "ocr"], f"not asked: {t.calls('engine')}")
    label = t_mkpdf(t.dir / "label.pdf", 1, "S", text="")
    t.plan("ok " + str(t_mkpdf(t.dir / "r2.pdf", 1, "", text="Parcel QR Code")))
    (t.dir / "reader.plan").write_text(json.dumps([
        {"lines": [["Parcel QR Code", *_FLAT]], "codes": [["number 4711 for Jane Doe", "", 0, .1, .1, .3, .1, .1, .3]]}]),
        encoding="utf-8")
    t.ocr(str(label))
    text = " ".join(_run(["pdftotext", str(label), "-"]).stdout.split())
    t.check(text.count("Parcel") == 1 and "number 4711 for Jane Doe" in text, f"only the code is new: {text!r}")


def t_a_picture_keeps_its_pages(t: T) -> None:
    """The real case: of a dark printed box the OCR made a grey copy a
    twentieth of its size, with mangled words. macOS read more: its words go
    over the original's own pages, the grey copy goes."""
    import json
    for name, mangled, seen, kept in (("box.pdf", "MAX PA Dor Groy", "Portable Speaker, Dark Grey", False),
                                      ("card.pdf", "Jane Doe, 1 Road", "lane D0e", True)):
        doc = t_mkpdf(t.dir / name, 1, "S", text="")
        t.plan("ok " + str(t_mkpdf(t.dir / "res.pdf", 1, "", text=mangled)))
        (t.dir / "reader.plan").write_text(json.dumps([{"lines": [[seen, *_FLAT]], "codes": []}]),
                                           encoding="utf-8")
        rc, out, errs = t.ocr(str(doc))
        text = " ".join(_run(["pdftotext", str(doc), "-"]).stdout.split())
        t.check(rc == 0 and (mangled[:8] in text) == kept, f"{name}: the OCR's copy {'stays' if kept else 'goes'}: {text!r} {out}{errs}")
        t.check((seen in text) == (not kept), f"{name}: macOS's words only where it read more: {text!r}")


def t_markings_stay(t: T) -> None:
    """The real case: an orange outline drawn into a floor plan (a stamp with
    its own picture) came back from the OCR as a black "Draft". What
    DEVONthink is given has it as part of the page, no longer over it."""
    drawn = b"1 0.5 0 rg 0 0 100 50 re f"
    doc, given = t_mkpdf(t.dir / "plan.pdf", 1, "S"), t.dir / "given.pdf"
    doc.write_bytes(doc.read_bytes().replace(b"/MediaBox [0 0 300 200]", b"""/MediaBox [0 0 300 200] /Annots [<< /Type /Annot
        /Subtype /Stamp /F 4 /Rect [50 20 150 70] /AP << /N 90 0 R >> >>]""").replace(
        b"xref\n", b"90 0 obj\n<< /Type /XObject /Subtype /Form /BBox [0 0 100 50] /Length %d >>\nstream\n%s\nendstream\nendobj\nxref\n"
        % (len(drawn), drawn), 1))
    before = t.colour_at(doc, 100, 45)
    t.plan()
    engine = Path(EXT.osascript)
    engine.write_text(engine.read_text(encoding="utf-8").replace("src = arg or args[0]", "src = arg or args[0]\nshutil.copyfile(args[0], "
                                                                  "os.path.join(d, 'given.pdf'))"), encoding="utf-8")
    rc, out, errs = t.ocr(str(doc))
    t.check(rc == 0 and before[0] > 250 and before[2] == 0 and t.colour_at(given, 100, 45) == before, f"drawn: {before} {out}{errs}")
    t.check("/Stamp" not in _run([required_tools()["qpdf"], "--qdf", "--object-streams=disable", str(given), "-"]).stdout,
            "no longer a stamp of its own")


def t_protected_is_read(t: T) -> None:
    """The real case (2026-12-30): a museum's ticket, a manual and a map that
    open for everybody, protected against changes by their publisher, were
    skipped as "ENCRYPTED, decrypt it and run again". They are OCRed; one that
    opens with its password only is left as it is, and named."""
    tools = required_tools()

    def protected(name: str, text: str, word: str) -> Path:
        plain, to = t_mkpdf(t.dir / "plain.pdf", 1, "S", text=text), t.dir / name
        _run([tools["qpdf"], "--encrypt", f"--user-password={word}", "--owner-password=publisher", "--bits=256", "--modify=none", "--", str(plain), str(to)])
        return to
    ticket, photo, letter = protected("ticket.pdf", "", ""), protected("photo.pdf", "", ""), protected("letter.pdf", "", "probe")
    t.check(pdf_facts(tools, ticket).restricted and pdf_facts(tools, letter).locked, "the fixtures are protected, and locked")
    before, sealed = ticket.read_bytes(), letter.read_bytes()
    t.plan("ok " + str(t_mkpdf(t.dir / "r1.pdf", 1, "")), "ok " + str(t_mkpdf(t.dir / "r2.pdf", 1, "", text="")))
    engine = Path(EXT.osascript)
    engine.write_text(engine.read_text(encoding="utf-8").replace("src = arg or args[0]", "src = arg or args[0]\nshutil.copyfile(args[0], "
                                                                  "os.path.join(d, 'given.pdf'))"), encoding="utf-8")
    rc, out, errs = t.ocr(str(ticket), str(photo), str(letter))
    t.check(rc == 0 and "1 OCRed, 1 with no text" in out and "1 skipped" in out, f"{out}{errs}")
    t.check(not pdf_facts(tools, t.dir / "given.pdf").restricted, "DEVONthink gets a copy it may change")
    t.check(text_chars(tools, ticket) > 0 and not pdf_facts(tools, ticket).restricted and (t.dir / "Trash" / "ticket.pdf").read_bytes() == before,
            "the ticket has its text, the original is in the Trash as it was")
    t.check(t.producer(photo) == PRODUCER_NOTEXT, f"one without a text is marked: {t.producer(photo)!r}")
    t.check(letter.read_bytes() == sealed and f"LOCKED, open it with its password and run again: {letter}" in out, f"the locked one: {out}")


def t_marked_without_text_is_read_again(t: T) -> None:
    """The real case: a scan an earlier OCR had marked as done and found
    nothing on was skipped as "no text" -- and its label was easy to read."""
    import json
    doc = t_mkpdf(t.dir / "old.pdf", 1, "ABBYY FineReader PDF 15", text="")
    t.plan("ok " + str(t_mkpdf(t.dir / "res.pdf", 1, "", text="")))
    (t.dir / "reader.plan").write_text(json.dumps([{"lines": [["Portable Speaker", *_FLAT]], "codes": []}]), encoding="utf-8")
    rc, out, errs = t.ocr(str(doc))
    t.check(rc == 0 and "1 OCRed" in out and t.producer(doc) == PRODUCER_BOTH, f"read again: {out}{errs}")
    rc, out, _ = t.ocr(str(doc), str(t_mkpdf(t.dir / "text.pdf", 1, "ABBYY FineReader PDF 15")))
    t.check("2 already OCRed" in out, f"with a text, by whichever reader, it is done: {out}")


_LIFTED: Final = "".join(chr(ord(c) - 29) if c != "\n" else c for c in "Certificat d'assurance\nLe contrat de Jane Doe est valable\n") * 3


def t_garbled(t: T) -> None:
    """What stands on real pages (2026-12-30): glyph numbers for letters, a private alphabet, a drawing's title block
    lying on its side read as level lines -- and what looks like them and is a good text."""
    block = "gggs 8 1 O Z RRRRRRNRNR 0J Xi WJ X LU t O N O b un 2000000060000066 o g 0 U 0 Z w h o r S888 5 05 A s g M 0 N un " * 2
    prose = "Rechnung vom 3. Mai: wir danken für Ihren Einkauf und liefern die Ware bis Freitag. " * 4
    table = "1 2 3 4 5 6 7 8 9 10 11 12 " * 12
    for name, page, ocred, want in (
            ("glyph numbers", _LIFTED, False, True), ("beside as much good text", _LIFTED + prose[:300], False, True),
            ("a private alphabet", "\ue012\ue013\ue014\ue015\ue016 \ue022\ue023\ue024\ue025 " * 6, False, True),
            ("a drawing the OCR read", "erstellt mit Innoplus " + block, True, True), ("prose", prose, True, False),
            ("bullets", "\uf0b7 first \uf0b7 second \uf0b7Third " * 30, False, False), ("a logo", prose + "\ue012\ue013\ue014\ue015\ue016", False, False),
            ("an author's table", table, False, False), ("a short page", "8 1 O Z", True, False), ("", "", True, False)):
        t.check(garbled(page, ocred) is want, f"{name}: {'not ' if want else ''}called garbled")
    t.check(words_read("RRRRRRNR Trier 8 \x04FH und") == ["Trier", "und"], f"{words_read('RRRRRRNR Trier 8 FH und')}")


def t_garbled_is_read_again(t: T) -> None:
    """The real cases (2026-12-30, "This is text:" of a drawing's title block): a certificate that opens and prints well,
    its text stored as glyph numbers, and a drawing the OCR had read as junk, marked as done. macOS reads the page, its
    words take that text's place, every pixel stays, DEVONthink is not asked -- and once done it is done."""
    import json
    tools = required_tools()

    def drawn(p: Path) -> bytes:
        return subprocess.run([tools["pdftoppm"], "-r", "50", str(p)], capture_output=True).stdout

    def paper(name: str, stored: str, producer: str) -> Path:
        plain, over, to = t_mkpdf(t.dir / "plain.pdf", 2, producer, text="Seen"), t.dir / "over.pdf", t.dir / name
        rows = [Words(x, (.05, .9 - k * .05, .95, .9 - k * .05, .05, .93 - k * .05)) for k, x in enumerate(stored.splitlines())]
        over.write_bytes(words_pdf([((3000, 2000), rows)]))
        _run([tools["qpdf"], str(plain), "--overlay", str(over), "--to=2", "--", str(to)])
        return to
    junk = "gggs 8 1 O Z RRRRRRNRNR 0J Xi WJ X LU t\nO N O b un 2000000060000066 o g 0 U 0 Z w\nh o r S888 5 05 A s g M 0 N un 8 9 7 J\n"
    junk += "K 1 2 7 X Y 5 8 9 O P 4 3 2 U I 7 T R\n2 8 M N B V 5 X 7 L K J 9 G F D 6 A P\n"
    letters = "".join(chr(0xE000 + ord(c)) if c not in " \n" else c for c in "Certificat d'assurance\nLe contrat de Jane Doe\nest valable en 2021\n")
    for name, stored, producer in (("certificate.pdf", letters, "Some Writer"), ("drawing.pdf", junk, PRODUCER_OCRED)):
        doc = paper(name, stored, producer)
        before, seen = doc.read_bytes(), drawn(doc)
        t.check(garbled(page_texts(tools, doc)[1], producer != "Some Writer"), f"{name}: the fixture is garbled: {page_texts(tools, doc)}")
        (t.dir / "engine.calls").unlink(missing_ok=True)
        lines = [["Schottler GmbH Energietechnik, Certificat Jane Doe valable", *_FLAT], ["Neuer Bahnhof 10", .1, .3, .6, .3, .1, .35]]
        (t.dir / "reader.plan").write_text(json.dumps([{"lines": lines, "codes": []}]), encoding="utf-8")
        rc, out, errs = t.ocr(str(doc))
        text = page_texts(tools, doc)
        t.check(rc == 0 and "0 OCRed, 1 read again, 0 with no text" in out and "macOS read 2 lines" in out and "on page 2" in out, f"{name}: said: {out}{errs}")
        t.check([c.split()[0] for c in t.calls("engine")] == ["read"], f"{name}: macOS alone, one page: {t.calls('engine')}")
        t.check("Seen" in text[0] and " ".join(text[1].split()) == "Schottler GmbH Energietechnik, Certificat Jane Doe valable Neuer Bahnhof 10",
                f"{name}: its words stand alone: {text}")
        t.check(drawn(doc) == seen and t.producer(doc) == PRODUCER_AGAIN, f"{name}: looks as it did, marked: {t.producer(doc)!r}")
        t.check((t.dir / "Trash" / name).read_bytes() == before, f"{name}: the original is in the Trash")
        rc, out, _ = t.ocr(str(doc))
        t.check("1 already OCRed" in out, f"{name}: once: {out}")


def t_garbled_keeps_the_numbers(t: T) -> None:
    """The real cases (2026-12-30, "manuals and serial numbers must be found"): a box and a drawing of parts, both garbled,
    whose OCR had read the label's X00201EBV9 and the part's 608438692 right, where macOS missed them: they went with the
    old text. They stay; what macOS has too, spaced or not, stands once, and a hatched wall's 1111111 is none."""
    import json
    tools = required_tools()
    junk = "8 1 O Z 0J Xi WJ X LU t O N O b un o g 0 U\n" * 4
    doc = t.dir / "box.pdf"
    stored = f"{junk}X00201EBV9\n2 608438692 L8 1111111\n{junk}1600A002WA-77 K\n"
    doc.write_bytes(words_pdf([((3000, 2000), [Words(x, (.05, .9 - k * .05, .95, .9 - k * .05, .05, .93 - k * .05)) for k, x in enumerate(stored.splitlines())])]))
    tag_producer(tools, doc, PRODUCER_OCRED)
    t.check(garbled(page_texts(tools, doc)[0], True), f"the fixture is garbled: {page_texts(tools, doc)}")
    lines = [["Anker Charger GanPrime Compatible with Apple and Samsung Devices", *_FLAT], ["1 600 A00 2WA 77 Zubehoer", .1, .3, .6, .3, .1, .35]]
    (t.dir / "reader.plan").write_text(json.dumps([{"lines": lines, "codes": []}]), encoding="utf-8")
    rc, out, errs = t.ocr(str(doc))
    words = page_texts(tools, doc)[0].split()
    t.check(rc == 0 and "1 read again" in out and "macOS read 2 lines" in out and "; 2 numbers only the old text had: kept" in out, f"said: {out}{errs}")
    t.check(words.count("X00201EBV9") == 1 and words.count("608438692") == 1 and "Charger" in words, f"both numbers stand beside the new words: {words}")
    t.check(not {"1111111", "1600A002WA-77", "WJ"} & set(words), f"nothing else of the old text: {words}")
    scrambled = "".join(chr(0xE000 + ord(c)) for c in "Montageanleitung fuer den Backofen") + " 5512345 0RQWDJH"
    t.check(numbers_missing(scrambled, "Montageanleitung") == [], "scrambled letters: their digits are no numbers")


def t_garbled_keeps_the_better(t: T) -> None:
    """Where macOS reads less than a garbled page has, that stays and only what it lacks is added; where it reads nothing,
    or fails, nothing is lost -- a failure moves no document and leaves no mark."""
    import json
    tools = required_tools()
    stored = "Kaufvertrag Wohnung Paulineum Karree Trier Notar\n" + "8 1 O Z 0J Xi WJ X LU t O N O b un o g 0 U\n" * 3
    said: Dict[str, object] = {"adds.pdf": [{"lines": [["Kaufvertrag Wohnung", *_FLAT], ["Tiefgarage", .1, .3, .6, .3, .1, .35]], "codes": []}], "empty.pdf": [{"lines": [], "codes": []}]}
    for name in ("adds.pdf", "empty.pdf", "fails.pdf"):
        doc = t.dir / name
        doc.write_bytes(words_pdf([((3000, 2000), [Words(x, (.05, .9 - k * .1, .95, .9 - k * .1, .05, .95 - k * .1)) for k, x in enumerate(stored.splitlines())])]))
        tag_producer(tools, doc, PRODUCER_OCRED)
        before = doc.read_bytes()
        (t.dir / "reader.plan").write_text(json.dumps(said[name]) if name in said else "fail", encoding="utf-8")
        rc, out, errs = t.run(["--config", str(t.config(f'MOVE_FAILED_TO="{t.dir}/failed"\n')), str(doc)])
        text = " ".join(page_texts(tools, doc)[0].split()) if doc.exists() else "moved away"
        t.check(rc == 0 and "Kaufvertrag Wohnung Paulineum" in text and text.count("Kaufvertrag") == 1, f"{name}: what it had stays: {text} {errs}")
        t.check(("Tiefgarage" in text) == (name == "adds.pdf"), f"{name}: {text}")
        if name == "fails.pdf":
            t.check("1 failed" in out and "no such luck" in out and doc.read_bytes() == before, f"it stays as it was: {out}")
        else:
            t.check("1 read again" in out and t.producer(doc) == PRODUCER_AGAIN, f"{name}: done: {out}")
            t.check(garbled(page_texts(tools, doc)[0], True) and "1 already OCRed" in t.ocr(str(doc))[1], f"{name}: garbled still, and read again once")


def t_garbled_after_the_ocr(t: T) -> None:
    """A new scan whose OCR gives junk, more characters of it than a page read twice before (400): macOS's words take its
    place at once, and the next run does not come back to it."""
    import json
    scan = t_mkpdf(t.dir / "plan.pdf", 1, "S", text="")
    rows = [Words("8 1 O Z 0J Xi WJ X LU t O N O b un o g 0 U 9 9 1 M N 7 K", (.05, .95 - k * .05, .95, .95 - k * .05, .05, .98 - k * .05)) for k in range(16)]
    (t.dir / "res.pdf").write_bytes(words_pdf([((3000, 2000), rows)]))
    t.check(text_chars(required_tools(), t.dir / "res.pdf") > THIN_PAGE, "more than a thin page")
    t.plan("ok " + str(t.dir / "res.pdf"))
    (t.dir / "reader.plan").write_text(json.dumps([{"lines": [["Neuer Bahnhof 10-12, Salmtal", *_FLAT]], "codes": []}]), encoding="utf-8")
    rc, out, errs = t.ocr(str(scan))
    text = " ".join(page_texts(required_tools(), scan)[0].split())
    t.check(rc == 0 and "1 OCRed" in out and text == "Neuer Bahnhof 10-12, Salmtal", f"{text!r} {out}{errs}")
    t.check(t.producer(scan) == PRODUCER_AGAIN and "1 already OCRed" in t.ocr(str(scan))[1], f"done: {t.producer(scan)!r}")


def t_second_reader_fails(t: T) -> None:
    """The OCR's text stands without the second reader; with no text at all
    nothing is marked as seen by both."""
    a = t_mkpdf(t.dir / "a.pdf", 1, "S", text="")
    b = t_mkpdf(t.dir / "b.pdf", 1, "S", text="")
    t.plan("ok " + str(t_mkpdf(t.dir / "r1.pdf", 1, "")), "ok " + str(t_mkpdf(t.dir / "r2.pdf", 1, "", text="")))
    (t.dir / "reader.plan").write_text("fail", encoding="utf-8")
    rc, out, errs = t.ocr(str(a), str(b))
    t.check(rc == 0 and t.producer(a) == PRODUCER_OCRED, f"a is OCRed: {out}{errs}")
    t.check("1 failed" in out and "no such luck" in out and t.producer(b) == "S", f"b is untouched, with the reason: {out}")


def t_macos_reader_retries_timeout_once(t: T) -> None:
    """The last page of a nine-page scan hit the 90 s limit, but read on a later try."""
    import json
    from unittest.mock import DEFAULT, patch

    doc = t_mkpdf(t.dir / "scan.pdf", 9, "S", text="")
    t.plan("ok " + str(t_mkpdf(t.dir / "res.pdf", 9, "", text="")))
    reader = [EXT.osascript, "-l", "JavaScript", "-"]
    pages = [f"page{n}.ppm" for n in range(1, 10)]
    reads: List[Tuple[List[str], object]] = []

    def time_out_page_nine(argv: List[str], **kwargs: object) -> object:
        if argv[:4] == reader:
            batch = [Path(p).name for p in argv[4:]]
            reads.append((batch, kwargs.get("timeout")))
            if batch == pages[-1:]:
                if len(reads) == 2:
                    raise subprocess.TimeoutExpired(argv, 90)
                (t.dir / "reader.plan").write_text(json.dumps([
                    {"lines": [["Final page", *_FLAT]], "codes": []},
                ]), encoding="utf-8")
        return DEFAULT

    with patch.object(subprocess, "run", wraps=subprocess.run, side_effect=time_out_page_nine):
        rc, out, errs = t.ocr(str(doc))
    t.check(reads == [(pages[:8], 300), (pages[-1:], 90), (pages[-1:], 90)], f"retried only the timed-out page: {reads}")
    t.check(out.count("macOS did not finish reading in 90s -- retrying 1 page once") == 1, f"one notice: {out}")
    t.check(rc == 0 and "1 OCRed" in out and "FAILED" not in out, f"counts as OCRed: rc {rc}\n{out}{errs}")
    text = page_texts(required_tools(), doc)
    t.check(len(text) == 9 and "Final page" in " ".join(text[-1].split()) and t.producer(doc) == PRODUCER_BOTH,
            f"all nine pages, with macOS's text on the last: {text!r}")


def t_macos_reader_gives_up_after_two_timeouts(t: T) -> None:
    from unittest.mock import patch

    timeout = subprocess.TimeoutExpired(EXT.osascript, 90)
    with patch.object(subprocess, "run", side_effect=timeout) as run, contextlib.redirect_stdout(io.StringIO()):
        try:
            read_pictures([t.dir / "page9.ppm"])
        except ValueError as e:
            t.check(str(e) == "macOS did not finish reading in 90s", f"reported the timeout: {e}")
        else:
            t.check(False, "a second timeout must fail")
        t.check(run.call_count == 2, f"one retry: {run.call_count} attempts")


def t_words_change_nothing_seen(t: T) -> None:
    """Words laid over a page leave every pixel where it was, and stand where they were read -- the real case, 2026-12-30: a
    manual's cover, its CropBox 0.3 points narrower than its paper, came back moved; a page with print marks outside its
    TrimBox lost them. Turned pages, a box off the corner, values said by the page tree, contents that end mid-drawing."""
    tools = required_tools()
    words = [Words("Turbine", (.7, .8, .9, .8, .7, .84))]
    (t.dir / "over.pdf").write_bytes(words_pdf([((1500, 1000), words)]))
    t_mkpdf(t.dir / "ink.pdf", 1, "S", text="x" * 9)
    ink_pdf = (t.dir / "ink.pdf").read_bytes()
    (t.dir / "ink.pdf").write_bytes(ink_pdf.replace(b"BT /F1 24 Tf 40 100 Td (xxxxxxxxx) Tj ET", b"1 0 0 rg 210 160 60 20 re f".ljust(40)))
    draw = "2 0 0 2 7 3 cm 0.2 0.5 0.9 rg 45 30 45 30 re f BT /F1 9 Tf 20 60 Td (Junk 4711) Tj ET 0 g 0 0 3 3 re f 140 95 9 4 re f"
    for turn in (0, 90, 180, 270):
        for boxes in ("", " /CropBox [10 20 290.28 190] /TrimBox [40 40 200 150]"):
            doc, out = t.dir / "doc.pdf", t.dir / "out.pdf"
            objs = ["<< /Type /Catalog /Pages 2 0 R >>", f"<< /Type /Pages /Kids [3 0 R] /Count 1 /Rotate {turn} /Resources 5 0 R /MediaBox 6 0 R >>",
                    f"<< /Type /Page /Parent 2 0 R /Contents 7 0 R{boxes} >>", f"<< /Length {len(draw)} >>\nstream\n{draw}\nendstream",
                    "<< /Font << /F1 << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> >> /XObject << /MyOcrWords 8 0 R >> >>", "[0 0 300 200]", "[4 0 R]",
                    "<< /Type /XObject /Subtype /Form /BBox [0 0 1 1] /Length 0 >>\nstream\n\nendstream"]
            body, at = "%PDF-1.5\n", [0]
            for n, x in enumerate(objs, 1):
                at.append(len(body))
                body += f"{n} 0 obj\n{x}\nendobj\n"
            table = "".join(f"{x:010d} 00000 n \n" for x in at[1:])
            doc.write_text(body + f"xref\n0 9\n0000000000 65535 f \n{table}trailer\n<< /Size 9 /Root 1 0 R >>\nstartxref\n{len(body)}\n%%EOF\n", encoding="latin-1")
            for instead in ([], [1]):
                what = f"turned {turn}{boxes and ', boxes'}{' instead of its text' if instead else ''}"
                lay_words(tools, doc, [1], t.dir / "over.pdf", instead, out)
                for box in ([], ["-cropbox"]):
                    seen = [subprocess.run([tools["pdftoppm"], "-r", "100", *box, str(p)], capture_output=True).stdout for p in (doc, out)]
                    t.check(seen[0] == seen[1] and len(set(seen[0][20:])) > 2, f"{what}: looks as it did")
                text = " ".join(page_texts(tools, out)[0].split())
                t.check(("Junk 4711" in text) != bool(instead) and text.count("Turbine") == 1, f"{what}: {text}")
                t.check(qpdf_check(tools, out) == 0, f"{what}: qpdf calls it clean")
            # where they stand: a box in their place, one that is seen
            lay_words(tools, doc, [1], t.dir / "ink.pdf", [], out)
            size, page = b"", [b"", b""]
            for k, p in enumerate((doc, out)):
                _, size, _, page[k] = subprocess.run([tools["pdftoppm"], "-r", "100", "-cropbox", str(p)], capture_output=True).stdout.split(b"\n", 3)
            wide, high = map(int, size.split())
            ink = [(n // 3 % wide / wide, n // 3 // wide / high) for n in range(0, len(page[0]), 3) if page[0][n:n + 3] != page[1][n:n + 3]]
            edges = [f(x[k] for x in ink) for k in (0, 1) for f in (min, max)] if ink else [0.0]
            t.check(len(edges) == 4 and all(abs(x - y) < .015 for x, y in zip(edges, (.7, .9, .1, .2))), f"turned {turn}{boxes and ', boxes'}: their place: {edges}")


def t_text_layer_reads_back(t: T) -> None:
    """As they stood on real scans: a slip lying askew came back as single
    letters, a long line in a narrow box as "MÜL ER"; and a page upside down."""
    page = [Words("Vielen Dank für Ihren Besuch", (.2, .2, .5, .5, .18, .22)),
            Words("JANE MÜLLER WOLLINER STR. 77 -- Россия 1100", (.6, .7, .7, .7, .6, .75)),
            Words("stands on its head", (.9, .1, .4, .1, .9, .07))]
    layer = t.dir / "layer.pdf"
    layer.write_bytes(words_pdf([((3000, 4000), page)]))
    text = " ".join(_run(["pdftotext", str(layer), "-"]).stdout.split())
    for one in page:
        t.check(one.text in text, f"{one.text!r} in {text!r}")
    t.check(qpdf_check(required_tools(), layer) == 0, "qpdf calls it clean")
    _run(["pdftoppm", "-r", "30", "-singlefile", str(layer), str(t.dir / "seen")])
    t.check(set((t.dir / "seen.ppm").read_bytes()[20:]) == {255}, "and nothing of it is seen")


def t_what_a_code_says(t: T) -> None:
    t.check(code_text("https://example.org", b"") == "https://example.org", "plain text as it is")
    t.check(code_text("A80", b"") == "", "under 4 characters: nothing")
    t.check(code_text("DEA\x85\0\0\0\0\x04\xa0\x06\x16=\x96\x01%l\x19\x1e\xdc\x11", b"") == "", "a stamp's own data: nothing")
    # a parcel label: fields between 0xFF, umlauts of the PC's old code page
    label = b"0\x01\xff00001111222233\xff1\xffJANE M\x9aLLER\xffWOLLINER STR. 7\xffBERLIN\xffG\x84rtnerstr. 3\xff\x04\x8e,\x11"
    bits = "0100" + f"{len(label):016b}" + "".join(f"{b:08b}" for b in label) + "0000"
    raw = bytes(int(bits[i:i + 8].ljust(8, "0"), 2) for i in range(0, len(bits), 8))
    t.check(qr_bytes(raw, 10) == label, f"the bytes of a version 10 code: {qr_bytes(raw, 10)!r}")
    said = code_text(None, qr_bytes(raw, 10))
    t.check(said == "00001111222233 JANE MÜLLER WOLLINER STR. 7 BERLIN Gärtnerstr. 3", f"its words: {said!r}")
    # digits, then capitals, in a version 1 code: 4711 / AB-7
    bits = "0001" + f"{4:010b}" + f"{471:010b}" + f"{1:04b}" + "0010" + f"{4:09b}" + f"{10 * 45 + 11:011b}" + f"{41 * 45 + 7:011b}" + "0000"
    raw = bytes(int(bits[i:i + 8].ljust(8, "0"), 2) for i in range(0, len(bits), 8))
    t.check(qr_bytes(raw, 1) == b"4711AB-7", f"digits and capitals: {qr_bytes(raw, 1)!r}")
    t.check(qr_bytes(b"\x40", 40) == b"" and qr_bytes(b"", 1) == b"", "a cut code ends, it does not crash")


def t_macos_really_reads(t: T) -> None:
    """The one test with macOS itself behind it: the stub cannot tell whether
    the script it stands for is right."""
    if sys.platform != "darwin":
        return
    EXT.osascript = "/usr/bin/osascript"
    page = t_mkpdf(t.dir / "page.pdf", 1, "S", text="Speaker 630197")
    _run(["qpdf", str(page), "--rotate=90", str(t.dir / "turned.pdf")])       # lying on its side
    pictures: List[Path] = []
    for name in ("page", "turned"):
        _run(["pdftoppm", "-singlefile", "-scale-to", "1500", str(t.dir / f"{name}.pdf"), str(t.dir / name)])
        pictures.append(t.dir / f"{name}.ppm")
    try:
        got = read_pictures(pictures)
    except ValueError as e:
        t.check(False, str(e))
        return
    for name, read in zip(("page", "turned"), got):
        t.check(any("Speaker 630197" in w.text and w.at[2] > w.at[0] and abs(w.at[3] - w.at[1]) < 0.01 for w in read.lines),
                f"{name}: read, as a level line: {read}")


def t_engine_error_is_one_document(t: T) -> None:
    a = t_mkpdf(t.dir / "a.pdf", 1, "S")
    b = t_mkpdf(t.dir / "b.pdf", 1, "S")
    t.plan("err 0 DEVONthink's OCR returned no document", "ok " + str(t_mkpdf(t.dir / "res.pdf", 1, "")))
    rc, out, errs = t.ocr("--move-failed-to", str(t.dir / "failed"), str(a), str(b))
    t.check(rc == 0 and (t.dir / "failed" / "a.pdf").is_file() and t.producer(b) == PRODUCER_OCRED,
            f"a fails alone, b is OCRed: {out}{errs}")


def t_engine_unreachable_stops_untouched(t: T) -> None:
    """No consent, no DEVONthink: the run stops and NOTHING is quarantined --
    every document is still where it was, to be retried."""
    a = t_mkpdf(t.dir / "a.pdf", 1, "S")
    b = t_mkpdf(t.dir / "b.pdf", 1, "S")
    t.plan("err -1743 Not authorized to send Apple events to DEVONthink.")
    rc, _, errs = t.ocr("--move-failed-to", str(t.dir / "failed"), str(a), str(b))
    t.check(rc == 1 and "Automation" in errs and a.is_file() and b.is_file()
            and not any((t.dir / "failed").iterdir()), f"stop, untouched: rc {rc} {errs}")
    t.check("ERROR" in errs and errs.count("\n") == 1, f"ONE error line: {errs!r}")


def t_no_addon_refuses_untouched(t: T) -> None:
    """Without the OCR add-on DEVONthink never answers: the run must refuse
    before asking it, and leave every document where it was -- not wait
    twice and file the document as FAILED."""
    a = t_mkpdf(t.dir / "a.pdf", 1, "S")
    (t.dir / "helper").rmdir()
    rc, _, errs = t.ocr("--move-failed-to", str(t.dir / "failed"), str(a))
    t.check(rc == 1 and "Install Add-ons" in errs and errs.count("\n") == 1, f"ONE error naming the fix: rc {rc} {errs!r}")
    t.check(a.is_file() and not any((t.dir / "failed").iterdir()), "the document is untouched")
    t.check(t.calls("engine") == [], "DEVONthink was not asked")
    _, out, _ = t.ocr("status")
    t.check(any(x.startswith("ADD-ON    ABBYY OCR MISSING") for x in out.splitlines()), f"status says so: {out}")


def t_timeout_retry_resolves(t: T) -> None:
    a = t_mkpdf(t.dir / "a.pdf", 1, "S")
    t.plan("hang", "ok " + str(t_mkpdf(t.dir / "res.pdf", 1, "")))
    rc, out, errs = t.ocr(str(a))
    t.check(rc == 0 and t.producer(a) == PRODUCER_OCRED, f"OCRed on the retry: {out}{errs}")
    ops = [c.split()[0] for c in t.calls("engine")]
    t.check(ops[:4] == ["sweep", "ocr", "quit", "ocr"], f"quit between the two tries: {ops}")
    subjects = [c.split("|")[1] for c in t.calls("notify")]
    t.check(subjects == [f"{SCRIPT_NAME} STUCK -- retrying", f"{SCRIPT_NAME} RESOLVED"], f"one incident: {subjects}")
    t.check(not list(t.dir.glob(",,my-ocr.STUCK.*")) and any(x.startswith(",,my-ocr.STUCK.") for x in t.trashed()),
            "the marker went to the Trash when it resolved")


def t_timeout_twice_stops(t: T) -> None:
    a = t_mkpdf(t.dir / "a.pdf", 1, "S")
    b = t_mkpdf(t.dir / "b.pdf", 1, "S")
    t.plan("hang", "hang")
    rc, _, errs = t.ocr("--move-failed-to", str(t.dir / "failed"), str(a), str(b))
    t.check(rc == 1 and "twice" in errs, f"rc 1, said: {rc} {errs}")
    t.check((t.dir / "failed" / "a.pdf").is_file() and b.is_file(), "a is FAILED, b is untouched")
    subjects = [c.split("|")[1] for c in t.calls("notify")]
    t.check(subjects == [f"{SCRIPT_NAME} STUCK -- retrying", f"{SCRIPT_NAME} STUCK -- gave up"], f"alerts: {subjects}")
    t.check(list(t.dir.glob(",,my-ocr.STUCK.*")) != [], "the marker stays: the incident is not over")
    t.check(not (t.dir / "state" / "mutex").exists(), "the mutex is released on the way out")


def t_original_never_absent(t: T) -> None:
    """ADVERSARIAL: the Trash refuses the copy. The original must still be
    there, unchanged -- a replace that trashed first and failed later lost it."""
    doc = t_mkpdf(t.dir / "scan.pdf", 1, "S")
    before = doc.read_bytes()
    (t.dir / "Trash").chmod(0o500)
    try:
        t.plan("ok " + str(t_mkpdf(t.dir / "res.pdf", 1, "")))
        rc, out, errs = t.ocr(str(doc))
    finally:
        (t.dir / "Trash").chmod(0o700)
    t.check(rc == 0 and doc.read_bytes() == before and "FAILED" in out and "nothing replaced" in out,
            f"untouched, and said: rc {rc} {out}{errs}")
    t.check(sorted(x.name for x in t.dir.iterdir() if x.name.startswith(".")) == [], "no temp file left beside it")


def t_keep_originals(t: T) -> None:
    """The user, 2026-12-30: "Keep the originals" of the documents read again. Two versions of one name are both kept, at
    the path each was called by, a picture's too; none can be kept: the document stays as it is. The Trash gets nothing."""
    doc = t_mkpdf(t.dir / "scan.pdf", 1, "S")
    kept = t.dir / "state" / "originals" / str(t.dir).lstrip("/")
    first = doc.read_bytes()
    t.plan("ok " + str(t_mkpdf(t.dir / "res.pdf", 1, "")))
    rc, out, errs = t.ocr("--keep-originals", str(doc))
    t.check(rc == 0 and "1 OCRed" in out and doc.read_bytes() != first and (kept / "scan.pdf").read_bytes() == first and t.trashed() == [],
            f"kept at its path: {out}{errs} {t.trashed()}")
    t_mkpdf(doc, 1, "another")
    second = doc.read_bytes()
    t.ocr("--keep-originals", str(doc))
    t.check((kept / "scan.pdf").read_bytes() == first and sorted(x.read_bytes() for x in kept.iterdir()) == sorted([first, second]),
            f"both versions: {[x.name for x in kept.iterdir()]}")
    t_mkpdf(doc, 1, "third")
    third, names = doc.read_bytes(), sorted(x.name for x in kept.iterdir())
    kept.chmod(0o500)
    try:
        rc, out, errs = t.ocr("--keep-originals", str(doc))
    finally:
        kept.chmod(0o700)
    t.check(doc.read_bytes() == third and "FAILED" in out and "nothing replaced" in out and sorted(x.name for x in kept.iterdir()) == names and t.trashed() == [],
            f"cannot be kept: untouched, and said: rc {rc} {out}{errs}")


def t_skips(t: T) -> None:
    done = t_mkpdf(t.dir / "done.pdf", 1, PRODUCER_OCRED)
    old = t_mkpdf(t.dir / "old.pdf", 1, "ABBYY FineReader 12")
    marked = t_mkpdf(t.dir / "no-ocr-scan1.pdf", 1, "S")
    txt = t.dir / "note.txt"
    txt.write_text("hello", encoding="utf-8")
    rc, out, errs = t.ocr("-V", str(done), str(old), str(marked), str(txt), str(t.dir / "Trash"), str(done))
    t.check(rc == 0 and "6 file(s): 0 OCRed" in out and "2 already OCRed" in out and t.calls("engine") == [],
            f"nothing for DEVONthink: {out}{errs}")
    t.check(marked.is_file() and txt.is_file(), "skipped files stay where they are")
    t.plan("ok " + str(t_mkpdf(t.dir / "res.pdf", 1, "")))
    rc, out, _ = t.ocr("-F", str(old))
    t.check(rc == 0 and t.producer(old) == PRODUCER_OCRED, f"-F OCRs it again: {out}")


def t_stdin_only_when_no_names(t: T) -> None:
    """Names given: stdin is NOT read -- an open pipe nobody closes must not
    hold the mutex for ever."""
    doc = t_mkpdf(t.dir / "scan.pdf", 1, "S")
    t.plan("ok " + str(t_mkpdf(t.dir / "res.pdf", 1, "")))
    p = subprocess.Popen([sys.executable, os.path.realpath(__file__), "--config", str(t.config()), str(doc)],
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                         env={**os.environ, "MY_OCR_T_DIR": str(t.dir), "MY_OCR_T_SEAMS": str(t.dir)})
    try:
        p.wait(timeout=60)          # stdin stays OPEN: nobody writes to it, nobody closes it
    except subprocess.TimeoutExpired:
        p.kill()
        t.check(False, "it blocked on the open stdin")
    out, errs = p.communicate()
    t.check(p.returncode == 0 and "1 OCRed" in out, f"finished without stdin: {p.returncode} {out}{errs}")
    doc2 = t_mkpdf(t.dir / "two.pdf", 1, "S")
    t.plan("ok " + str(t_mkpdf(t.dir / "res.pdf", 1, "")))
    rc, out, _ = t.ocr(stdin=f"{doc2}\n")
    t.check(rc == 0 and t.producer(doc2) == PRODUCER_OCRED, f"names from stdin when none were given: {out}")


def t_mutex(t: T) -> None:
    s_dir = t.dir / "state"
    mutex = s_dir / "mutex"
    mutex.mkdir(parents=True)
    (mutex / "owner").write_text("pid=999999 at=x doing=old\n", encoding="utf-8")
    doc = t_mkpdf(t.dir / "a.pdf", 1, "S")
    t.plan("ok " + str(t_mkpdf(t.dir / "res.pdf", 1, "")))
    rc, out, _ = t.ocr(str(doc))
    t.check(rc == 0 and "breaking a stale OCR mutex: its owner 999999 is gone" in out, f"a dead owner is broken, said: {out}")
    mutex.mkdir()
    (mutex / "owner").write_text(f"pid={os.getppid()} at=x doing=b.pdf\n", encoding="utf-8")
    rc, out, errs = t.ocr(str(doc))
    t.check(rc == 1 and "held by pid=" in errs and mutex.is_dir(), f"a LIVE owner is waited for, never broken: {errs}")
    (mutex / "owner").unlink()
    rc, out, errs = t.ocr(str(doc))
    t.check(rc == 1 and mutex.is_dir(), "an owner file not written yet is not a dead owner")
    mutex.rmdir()


# What macOS read on four real screenshots of one text in its scrolling box, and on
# a fifth of another text: [text, x, y, width, height] a line. The box cut the last
# line of A and of C and the first of D in half; B and D begin inside the one before.
_T_CLIP_A: Final[List[List[Any]]] = [
    ["cell intention worker marketing record role assistance manager analyst money significance cash problem while thing price", 0.017, 0.782, 0.968, 0.13],
    ["procedure estate condition resource work metal director excitement literature agency table introduction weakness", 0.017, 0.613, 0.908, 0.13],
    ["student freedom country funeral power weakness platform half celebration supermarket error sound performance", 0.016, 0.446, 0.916, 0.139],
    ["process mind improvement drama cheek chapter topic system web piano case answer skill news paint music access way", 0.017, 0.277, 0.955, 0.139],
    ["development worker setting product accident note frame chest passenger garden reputation proposal poet earth impact", 0.017, 0.119, 0.959, 0.129],
    ["iccule cence hottom fortline calt fire hath analvet note teacher tack antartainment curreney comnetition hand caccion", 0.016, 0.008, 0.93, 0.081],
]
_T_CLIP_B: Final[List[List[Any]]] = [
    ["development worker setting product accident note frame chest passenger garden reputation proposal poet earth impact", 0.017, 0.812, 0.959, 0.139],
    ["issue sense bottom fortune salt fire bath analyst note teacher task entertainment currency competition hand session", 0.016, 0.653, 0.93, 0.13],
    ["feature gene person mall confusion impression investment voice date suggestion address philosophy society population", 0.016, 0.483, 0.956, 0.142],
    ["cookie understanding cousin student freedom music card task topic aspect committee subject drawer soil scene", 0.017, 0.286, 0.892, 0.173],
    ["distribution storage farmer ball practice department part industry truth protection conclusion thought honey extent", 0.017, 0.149, 0.92, 0.139],
    ["performance departure focus estate tax republic agency sign friendship moment revolution revenue significance sample", 0.017, 0.008, 0.955, 0.113],
]
_T_CLIP_C: Final[List[List[Any]]] = [
    ["performance departure focus estate tax republic agency sign friendship moment revolution revenue significance sample", 0.017, 0.822, 0.955, 0.129],
    ["contribution pollution leadership night mud growth cell version topic response restaurant complaint material", 0.017, 0.657, 0.866, 0.128],
    ["improvement sympathy improvement morning school inspector disaster balance player construction historian", 0.016, 0.49, 0.878, 0.138],
    ["atmosphere contribution benefit work program engine ladder advice result fire session payment order account math", 0.017, 0.333, 0.929, 0.139],
    ["study foundation fortune source method friendship politics review growth operation sport outside note period magazine", 0.017, 0.157, 0.958, 0.137],
    ["honev fun work oizza data purpose clothes meaning confusion garbage share picture storage voice singer plaver", 0.012, 0.028, 0.9, 0.139],
]
_T_CLIP_D: Final[List[List[Any]]] = [
    ["atmospnere contribution benerit work program engine ladder aavice result tire session payment oraer account math", 0.017, 0.892, 0.927, 0.108],
    ["study foundation fortune source method friendship politics review growth operation sport outside note period magazine", 0.017, 0.725, 0.958, 0.138],
    ["honey fun work pizza data purpose clothes meaning confusion garbage share picture storage voice singer player", 0.017, 0.558, 0.894, 0.138],
    ["personality number customer security note significance river student movie trainer reaction explanation conversation", 0.017, 0.401, 0.933, 0.129],
    ["piece address class money career committee refrigerator drawer maintenance memory appointment audience life", 0.017, 0.235, 0.907, 0.128],
    ["intention king restaurant disease measurement theory celebration analysis", 0.016, 0.069, 0.597, 0.127],
]
_T_CLIP_OTHER: Final[List[List[Any]]] = [
    ["president examination energy variation method design chapter university resolution community post obligation", 0.02, 0.771, 0.887, 0.142],
    ["negotiation thanks animal outcome tennis initiative metal weakness town airport day actor importance desk problem", 0.02, 0.604, 0.93, 0.139],
    ["promotion technology lady discussion examination boat task egg speech risk solution comparison actor culture", 0.02, 0.446, 0.882, 0.139],
    ["information highway leader freedom computer week boat ladder form beer emphasis chemistry election field union", 0.017, 0.277, 0.924, 0.139],
    ["consequence life series property complaint list importance average foundation quality tax excitement recommendation", 0.02, 0.108, 0.946, 0.139],
    ["rocontion fare recommandation colrco nennla ad intarartion hottom froadom tarm rach danth noam annaaranca naint", 0.02, 0.008, 0.952, 0.071],
]
_T_CLIP_TEXT: Final = (
    "cell intention worker marketing record role assistance manager analyst money significance cash problem while thing price "
    "procedure estate condition resource work metal director excitement literature agency table introduction weakness "
    "student freedom country funeral power weakness platform half celebration supermarket error sound performance "
    "process mind improvement drama cheek chapter topic system web piano case answer skill news paint music access way "
    "development worker setting product accident note frame chest passenger garden reputation proposal poet earth impact "
    "issue sense bottom fortune salt fire bath analyst note teacher task entertainment currency competition hand session "
    "feature gene person mall confusion impression investment voice date suggestion address philosophy society population "
    "cookie understanding cousin student freedom music card task topic aspect committee subject drawer soil scene "
    "distribution storage farmer ball practice department part industry truth protection conclusion thought honey extent "
    "performance departure focus estate tax republic agency sign friendship moment revolution revenue significance sample "
    "contribution pollution leadership night mud growth cell version topic response restaurant complaint material "
    "improvement sympathy improvement morning school inspector disaster balance player construction historian "
    "atmosphere contribution benefit work program engine ladder advice result fire session payment order account math "
    "study foundation fortune source method friendship politics review growth operation sport outside note period magazine "
    "honey fun work pizza data purpose clothes meaning confusion garbage share picture storage voice singer player "
    "personality number customer security note significance river student movie trainer reaction explanation conversation "
    "piece address class money career committee refrigerator drawer maintenance memory appointment audience life "
    "intention king restaurant disease measurement theory celebration analysis"
)


def _clip_shot(raw: Sequence[Sequence[Any]]) -> Tuple[ClipLine, ...]:
    return clip_lines([Piece(r[0], r[1], r[2], r[4]) for r in raw])


def _clip_text(lines: Sequence[ClipLine]) -> str:
    return " ".join(x.text for x in lines)


def t_clip_joins_the_real_screenshots(t: T) -> None:
    """The case clip was made for: 2001 characters, exactly, whatever the box cut."""
    have: Tuple[ClipLine, ...] = ()
    links: List[int] = []
    for raw in (_T_CLIP_A, _T_CLIP_B, _T_CLIP_C, _T_CLIP_D):
        j = clip_join(have, _clip_shot(raw))
        t.check(not j.doubtful, f"screenshot {len(links) + 1}: its link is no doubtful one")
        links.append(j.link)
        have = j.lines
    t.check(_clip_text(have) == _T_CLIP_TEXT and len(_T_CLIP_TEXT) == 2001, f"the exact text: {_clip_text(have)!r}")
    t.check(links == [0, 2, 1, 3], f"each screenshot's link: {links}")
    for name, raw in (("the last once more", _T_CLIP_D), ("an earlier one once more", _T_CLIP_B), ("the first", _T_CLIP_A)):
        again = clip_join(have, _clip_shot(raw))
        t.check(_clip_text(again.lines) == _T_CLIP_TEXT and again.link > 0, f"{name}: adds nothing: {again.link}")
    other = clip_join(have, _clip_shot(_T_CLIP_OTHER))
    t.check(other.link == 0 and len(other.lines) == len(have) + len(_clip_shot(_T_CLIP_OTHER)),
            f"a screenshot of another text: no link, all of it added: {other.link}")


def t_clip_lines_of_a_screenshot(t: T) -> None:
    def said(*p: Tuple[str, float, float, float]) -> List[str]:
        return [x.text for x in clip_lines([Piece(*q) for q in p])]

    got = said(("right", 0.6, 0.51, 0.1), ("below", 0.0, 0.2, 0.1), ("left", 0.0, 0.5, 0.1))
    t.check(got == ["left right", "below"], f"one row, left to right, whatever order macOS names it in: {got}")
    got = said(("l\u0131ne", 0.0, 0.97, 0.03), ("one", 0.0, 0.7, 0.1), ("two", 0.0, 0.5, 0.1))
    t.check(got == ["one", "two"], f"a sliver of a line at the edge is dropped: {got}")
    t.check(said() == [], "a picture without text has no line")


def t_clip_join_never_guesses(t: T) -> None:
    def line(text: str, edge: bool = False, height: float = 1.0) -> ClipLine:
        return ClipLine(text, height, edge)

    text = (line("Xk29 fQ7z LLm0 aa81", True), line("p0Oq 11lI Zz3v 77Rt"), line("mN4b Vc6x 9sDf Gh2j", True))
    j = clip_join(text, (line("mN4b Vc6x 9sDf Gh2j", True), line("Qw8e Rt5y Ui1o Pa3s", True)))
    t.check(j.link == 1 and not j.doubtful and len(j.lines) == 4, f"one shared line, read alike: a link: {j}")
    j = clip_join(text, (line("mN4b Vc6x 9sDf Gh2i", True), line("Qw8e Rt5y Ui1o Pa3s", True)))
    t.check(j.link == 1 and j.doubtful, f"one shared line, read two ways: which is right nobody can say, so it is said: {j}")
    j = clip_join(text, (line("mN4b Vc6x 9s", True), line("Qw8e Rt5y Ui1o Pa3s", True)))
    t.check(j.link == 0 and len(j.lines) == 5, f"half alike is no link: everything stays, with a warning: {j}")
    j = clip_join(text, (line("p0Oq 11lI Zz3v 77Rt", True), line("mN4b Vc6x 9sDf Gh2j"), line("Qw8e", True)))
    t.check(j.link == 2 and [x.edge for x in j.lines] == [True, False, False, True], f"the uncut copy of a line stays: {j}")
    cut = (line("one two three"), line("four fjve sjx seven", True, 0.7))
    j = clip_join(cut, (line("one two three", True), line("four five six seven", True, 0.9)))
    t.check(j.lines[-1].text == "four five six seven", f"both at an edge: the taller, less cut one stays: {j}")
    twice = (line("a b c d", True), line("e f g h"), line("a b c d"), line("e f g h", True))
    j = clip_join((), twice)
    t.check(len(j.lines) == 4, f"a text that repeats itself within one screenshot is left as it is: {j}")


def t_clip_cli(t: T) -> None:
    for argv, clip, append in ((["clip"], "", False), (["clip", "start"], "start", False), (["clip", "stop"], "stop", False),
                               (["clip", "start", "--append"], "start", True), (["--append", "clip", "start"], "start", True)):
        c = parse_cli(argv)
        t.check((c.command, c.clip, c.append) == ("clip", clip, append), f"{argv}: {c}")
    for argv, says in ((["clip", "start", "--smart-append"], "you mean --append"), (["clip", "begin"], "'begin'"),
                       (["clip", "start", "stop"], "'stop'"), (["clip", "stop", "--append"], "goes with"), (["clip", "--append"], "goes with"),
                       (["--append", "x.pdf"], "goes with")):
        rc, _, errs = t.ocr(*argv)
        t.check(rc == 1 and says in errs and errs.count("\n") == 1, f"{argv}: rc {rc} {errs!r}")
    rc, out, _ = t.ocr("clip")
    t.check(rc == 0 and out.splitlines()[0] == "CLIP      not watching" and "clip start --append" in out and "clip stop" in out,
            f"clip alone: its state and what can be done: {out}")
    t.check(not (t.dir / "state").exists(), "and it creates nothing")
    rc, out, _ = t.ocr("clip", "stop")
    t.check(rc == 0 and out == " >>> not watching -- nothing to stop\n", f"stop without a watch: {out!r}")


def _clip_wait(until: Callable[[], bool], seconds: int = 20) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if until():
            return True
        time.sleep(0.05)
    return False


def _clip_end_test_watch(t: T) -> None:
    """End a test watch through its own stub, including after a failed assertion."""
    folder = t.dir / "state" / "clip"
    if folder.is_dir():
        with (t.dir / "clip.shots").open("a", encoding="utf-8") as fh:
            fh.write('"die"\n"die"\n')
        t.check(_clip_wait(lambda: not folder.exists(), 5), "the test watch stopped when its stub ended")


def t_clip_watches(t: T) -> None:
    """A real watch in the background, with a stub in the place of macOS."""
    import json
    os.environ["MY_OCR_T_SEAMS"] = str(t.dir)
    shots, told = t.dir / "clip.shots", t.dir / "clip.written"
    n = 0

    def shoot(raw: object) -> Optional[str]:
        """RAW is on the clipboard as a screenshot: what is put in its place."""
        nonlocal n
        n += 1
        with shots.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(raw) + "\n")
        t.check(_clip_wait(lambda: told.is_file() and len(told.read_text(encoding="utf-8").splitlines()) >= n),
                f"screenshot {n} is answered")
        said = told.read_text(encoding="utf-8").splitlines()
        return cast(Optional[str], json.loads(said[n - 1])["text"]) if len(said) >= n else "(no answer)"

    try:
        rc, out, errs = t.ocr("--log", "clip", "start", "--append")
        t.check(rc == 0 and re.match(r" >>> watching the clipboard, --append   \[pid \d+\]\n", out) is not None, f"start: {out}{errs}")
        rc, out, _ = t.ocr("clip")
        t.check("CLIP      watching, --append, since " in out and "TEXT      nothing yet" in out, f"status, before the first: {out}")
        rc, out, _ = t.ocr("clip", "start", "--append")
        t.check(rc == 0 and " >>> already watching, --append, since " in out, f"a second start starts nothing: {out}")
        rc, _, errs = t.ocr("clip", "start")
        t.check(rc == 1 and "already watching, --append -- 'my-ocr clip stop' first" in errs, f"another mode is refused: {errs}")
        text = ""
        for raw in (_T_CLIP_A, _T_CLIP_B, _T_CLIP_C):
            text = shoot({"lines": raw}) or ""
        t.check(shoot({"lines": []}) is None, "a picture without text stays in the clipboard")
        shots.open("a", encoding="utf-8").write('"die"\n')        # the helper dies: the next one goes on
        text = shoot({"lines": _T_CLIP_D}) or ""
        t.check(text == _T_CLIP_TEXT, f"the exact text, through a helper that died: {text!r}")
        rc, out, _ = t.ocr("clip")
        t.check("TEXT      2001 characters, 18 lines, from 4 screenshots\n" in out and "UNREAD    1 screenshot " in out
                and "LINK" not in out, f"the counts: {out}")
        shoot({"lines": _T_CLIP_OTHER})
        rc, out, _ = t.ocr("clip")
        t.check("LINK      NOT FOUND for screenshot 5 " in out, f"a missing link is said: {out}")
        t.check(_clip_wait(lambda: len(t.calls("sound")) >= 6), f"a sound for each: {t.calls('sound')}")
        # nobody waits for a sound, so they may be recorded in another order
        t.check(sorted(x.rsplit("/", 1)[-1] for x in t.calls("sound")) == ["Basso.aiff", "Sosumi.aiff"] + ["Tink.aiff"] * 4,
                f"another sound for the one without text and the one without a link: {t.calls('sound')}")
        kept = [p for p in (t.dir / "state").rglob("*") if p.is_file()] + [t.dir / "log"]
        t.check(len(kept) == 2 and not any(w in p.read_text(encoding="utf-8") for p in kept for w in ("intention", "president")),
                f"not a word of the text in a file: {kept}")
        rc, out, _ = t.ocr("clip", "stop")
        t.check(rc == 0 and out.startswith(" >>> stopped   [") and "from 5 screenshots]" in out, f"stop: {out}")
        t.check(not (t.dir / "state" / "clip").exists(), "nothing of the watch is left")
        rc, out, _ = t.ocr("clip", "start")
        first, second = shoot({"lines": _T_CLIP_A}), shoot({"lines": _T_CLIP_D})
        t.check(first == _clip_text(_clip_shot(_T_CLIP_A)) and second == _clip_text(_clip_shot(_T_CLIP_D)),
                "without --append each screenshot gives its own text")
        rc, out, _ = t.ocr("clip")
        t.check("watching, each screenshot by itself, since" in out and "the last of 2 screenshots" in out, f"its status: {out}")
        pid, _ = owner_of(t.dir / "state" / "clip")
        with shots.open("a", encoding="utf-8") as fh:
            fh.write('"die"\n"die"\n')
        t.check(_clip_wait(lambda: not (t.dir / "state" / "clip").exists()), "a helper that dies twice in a row ends the watch")
        t.check(_clip_wait(lambda: t.calls("sound")[-1].endswith("Basso.aiff")) and pid is not None, "and is heard")
    finally:
        t.ocr("clip", "stop")
        del os.environ["MY_OCR_T_SEAMS"]


def t_clip_warns_on_an_unrelated_screenshot(t: T) -> None:
    """Two overlapping screenshots, then a mail screenshot overtaken by a newer clipboard entry."""
    import json

    shots, replies = t.dir / "clip.shots", t.dir / "clip.written"
    first, shared, last = "One line of the long text", "The line shared by both shots", "The end of the long text"
    mail = "Inbox From Subject"
    plan = [{"lines": [[line, .1, .7 - n * .2, .8, .1] for n, line in enumerate(lines)]} for lines in
            ((first, shared), (shared, last), (mail,))]
    shots.write_text("".join(json.dumps(shot) + "\n" for shot in plan), encoding="utf-8")
    # The third write loses to a newer entry on this test's clipboard.
    ack = '''print('{"written":true}', flush=True)'''
    assert _T_ENGINE.count(ack) == 1, "the stub's write acknowledgement can be changed"
    Path(EXT.osascript).write_text(_T_ENGINE.replace(ack, 'print(json.dumps({"written": n < 2}), flush=True)'), encoding="utf-8")
    os.environ["MY_OCR_T_SEAMS"] = str(t.dir)
    try:
        rc, out, errs = t.ocr("clip", "start", "--append")
        t.check(rc == 0, f"the append watch starts: {out}{errs}")
        t.check(_clip_wait(lambda: replies.is_file() and len(replies.read_text(encoding="utf-8").splitlines()) == 3, 5),
                "all three screenshots are processed")
        t.check(_clip_wait(lambda: len(t.calls("sound")) == 3, 5), f"three sounds: {t.calls('sound')}")
        texts = [json.loads(line)["text"] for line in replies.read_text(encoding="utf-8").splitlines()] if replies.exists() else []
        joined = f"{first} {shared} {last}"
        t.check(texts == [f"{first} {shared}", joined, f"{joined} {mail}"], f"what was put back: {texts}")
        sounds = sorted(Path(sound).name for sound in t.calls("sound"))
        t.check(sounds == ["Sosumi.aiff", "Tink.aiff", "Tink.aiff"], f"the mail gets its own warning sound: {sounds}")
        _, owner = owner_of(t.dir / "state" / "clip")
        t.check(ClipState.parsed(owner).unlinked == "3", f"the mail is named as the unlinked screenshot: {owner}")
    finally:
        _clip_end_test_watch(t)
        del os.environ["MY_OCR_T_SEAMS"]


def t_clip_watch_ends_after_idle_timeout(t: T) -> None:
    """An unused watch expires, and even an unreadable screenshot restarts its timer."""
    os.environ["MY_OCR_T_SEAMS"] = str(t.dir)
    folder = t.dir / "state" / "clip"
    try:
        conf = t.config('CLIP_IDLE_TIMEOUT="1"\n')
        rc, out, errs = t.run(["--config", str(conf), "--log", "clip", "start"])
        t.check(rc == 0 and "after 1s without a screenshot" in out, f"the configured timeout is said: {out}{errs}")
        t.check(_clip_wait(lambda: not folder.exists(), 3), "an unused watch stops by itself")
        t.check(_clip_wait(lambda: any(p.endswith("Submarine.aiff") for p in t.calls("sound")), 2),
                f"expiration has its own sound: {t.calls('sound')}")
        _clip_end_test_watch(t)

        conf = t.config('CLIP_IDLE_TIMEOUT="4"\n')
        rc, out, errs = t.run(["--config", str(conf), "--log", "clip", "start"])
        t.check(rc == 0, f"a fresh watch starts: {out}{errs}")
        time.sleep(2)
        with (t.dir / "clip.shots").open("a", encoding="utf-8") as fh:
            fh.write('{"lines":[]}\n')
        t.check(_clip_wait(lambda: (t.dir / "clip.written").exists(), 2), "the screenshot without text was seen")
        time.sleep(2.5)
        t.check(folder.is_dir(), "the screenshot extended the watch beyond four seconds from its start")
        t.check(_clip_wait(lambda: not folder.exists(), 4), "the watch expires after the last screenshot")
        log = (t.dir / "log").read_text(encoding="utf-8")
        t.check("stopped after 4s without a screenshot" in log, f"expiration says why: {log}")
    finally:
        _clip_end_test_watch(t)
        del os.environ["MY_OCR_T_SEAMS"]


def t_clip_dead_watch(t: T) -> None:
    folder = t.dir / "state" / "clip"
    folder.mkdir(parents=True)
    (folder / "owner").write_text(f"pid={os.getpid()} at=x doing=append=1 since=2026-01-01_10:00 shots=2\n", encoding="utf-8")
    rc, out, _ = t.ocr("clip")
    t.check(rc == 0 and "not watching -- the last watch was ended from outside" in out,
            f"a pid that runs something else is no watch: {out}")
    rc, out, _ = t.ocr("clip", "stop")
    t.check(rc == 0 and "nothing to stop" in out and not folder.exists(), f"stop clears it and ends no stranger: {out}")
    folder.mkdir()
    rc, _, errs = t.ocr("clip", "stop")
    t.check(rc == 1 and "just being started" in errs and folder.is_dir(), f"a watch that has not written its name yet: {errs}")
    os.utime(folder, (time.time() - 3600, time.time() - 3600))
    rc, out, _ = t.ocr("clip", "stop")
    t.check(rc == 0 and not folder.exists(), f"one killed before it could is cleared: {out}")


# A local AppKit item supplies the real types and data. A file carries changes
# between the test and osascript even when the background session has no pasteboard.
_T_CLIP_BOARD: Final = r'''
function run([path]) {
  const textType = 'public.utf8-plain-text'
  let revision = -1, item
  watchPasteboard({
    get changeCount() {
      const current = JSON.parse(ObjC.unwrap($.NSString.stringWithContentsOfFileEncodingError(path, 4, null)))
      if (current.revision !== revision) {
        revision = current.revision
        item = $.NSPasteboardItem.alloc.init
        if (current.picture && !item.setDataForType($.NSData.dataWithContentsOfFile(current.picture), 'public.png'))
          throw Error('cannot load the test PNG')
        if (current.text && !item.setStringForType($(current.text), textType))
          throw Error('cannot load the test text')
      }
      return revision
    },
    get types() { return item.types },
    dataForType(type) { return item.dataForType(type) },
    get clearContents() { item = $.NSPasteboardItem.alloc.init },
    setStringForType(text, type) {
      if (!item.setStringForType(text, type) || Number(item.types.count) !== 1)
        throw Error('the replacement must contain only text')
      const next = {revision: revision + 1, text: ObjC.unwrap(item.stringForType(textType))}
      if (!$(JSON.stringify(next)).writeToFileAtomicallyEncodingError(path, true, 4, null))
        throw Error('cannot write the test pasteboard')
    }
  })
}
'''


def t_clip_macos_really(t: T) -> None:
    """Run the watch with AppKit data and Vision in a background session."""
    import json
    import select
    if sys.platform != "darwin":
        return
    board = t.dir / "clipboard.json"
    pending = t.dir / "clipboard.new"
    for name, text in (("one", "Speaker 630197"), ("two", "Garden 48125")):
        t_mkpdf(t.dir / f"{name}.pdf", 1, "S", text=text)
        _run(["pdftoppm", "-singlefile", "-png", "-r", "150", str(t.dir / f"{name}.pdf"), str(t.dir / name)])
    revision = 0

    def put(*, text: str = "", picture: str = "") -> None:
        nonlocal revision
        revision += 2                         # the helper uses the next revision if it writes
        pending.write_text(json.dumps({"revision": revision, "text": text,
                                       "picture": str(t.dir / f"{picture}.png") if picture else ""}), encoding="utf-8")
        pending.replace(board)

    put(picture="two")
    with (t.dir / "clip.stderr").open("w+", encoding="utf-8") as errors:
        helper = subprocess.Popen(["/usr/bin/osascript", "-l", "JavaScript", "-e", _JS_CLIP_WATCH + _T_CLIP_BOARD, str(board)],
                                  text=True, encoding="utf-8", stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors)
        assert helper.stdin is not None and helper.stdout is not None, "the helper speaks in pipes"
        reader, writer = helper.stdout, helper.stdin

        def heard(wait: float = 30) -> str:
            if not select.select([reader], [], [], wait)[0]:
                return "(nothing)"
            line = reader.readline()
            if not line:
                raise RuntimeError("osascript closed its output")
            return line.strip()

        def reply(text: str) -> None:
            writer.write(json.dumps({"text": text}) + "\n")
            writer.flush()

        try:
            said = heard()
            t.check(said == '{"ready":true}', f"the helper says when it watches: {said}")
            t.check(heard(0.6) == "(nothing)", "a picture already there at startup is passed over")
            put(text="a text")
            t.check(heard(0.6) == "(nothing)", "a text alone is passed over")
            put(text="a text with a picture", picture="two")
            t.check(heard(0.6) == "(nothing)", "a picture with text is passed over")
            put(picture="one")
            said = heard()
            t.check("Speaker 630197" in said and "Garden" not in said, f"a picture alone is read: {said}")
            replacement = "Gärtner \u201e1\u201c"
            reply(replacement)
            said = heard()
            t.check(said == '{"written":true}' and json.loads(board.read_text(encoding="utf-8")) ==
                    {"revision": revision + 1, "text": replacement}, f"its text takes its place: {said}")
            t.check(heard(0.6) == "(nothing)", "its own text is not looked at")
            put(picture="two")
            said = heard()
            t.check("Garden 48125" in said, f"the next picture is read: {said}")
            put(text="newer")
            newer = board.read_bytes()
            reply("too late")
            said = heard()
            t.check(said == '{"written":false}' and board.read_bytes() == newer, f"a newer entry is never written over: {said}")
        finally:
            helper.kill()
            reader.close()
            with contextlib.suppress(BrokenPipeError):
                writer.close()
            helper.wait(timeout=5)
            errors.seek(0)
            detail = errors.read().strip()
            t.check(not detail, f"osascript: {detail}")


def t_status(t: T) -> None:
    """my-scan reads the first line: '^OCR       BUSY' or idle."""
    rc, out, _ = t.ocr("status")
    t.check(rc == 0 and out.splitlines()[0] == "OCR       idle", f"idle: {out}")
    t.check("TYPES     PDF, JPEG, PNG, TIFF" in out.splitlines(), f"the types my-scan takes from it: {out}")
    t.check(any(x.startswith("ADD-ON    ABBYY OCR installed") for x in out.splitlines()), f"the add-on: {out}")
    t.check(not (t.dir / "state").exists(), "status creates nothing")
    m = t.dir / "state" / "mutex"
    m.mkdir(parents=True)
    (m / "owner").write_text(f"pid={os.getpid()} at=x doing=scan.pdf (1/2)\n", encoding="utf-8")
    rc, out, _ = t.ocr("--status")
    t.check(re.match(r"^OCR       BUSY -- scan\.pdf \(1/2\)", out) is not None, f"busy, with the document: {out}")
    (m / "owner").write_text("pid=999999 at=x doing=x\n", encoding="utf-8")
    rc, out, _ = t.ocr("-Q", "status")
    t.check("STALE LOCK" in out and "reset go" in out, f"a stale lock says what to do, also under -Q: {out}")
    t.check(t.calls("engine") == [], "status never asks DEVONthink")


def t_reset_two_phase(t: T) -> None:
    m = t.dir / "state" / "mutex"
    m.mkdir(parents=True)
    (m / "owner").write_text("pid=999999 at=x doing=x\n", encoding="utf-8")
    w = t.dir / "state" / "work" / "999998"
    w.mkdir(parents=True)
    live = t.dir / "state" / "work" / str(os.getpid())
    live.mkdir()
    rc, out, _ = t.ocr("reset")
    t.check(rc == 0 and m.is_dir() and w.is_dir() and "would remove" in out, f"the plain run changes nothing: {out}")
    rc, out, _ = t.ocr("reset", "go")
    t.check(rc == 0 and not m.exists() and not w.exists() and live.is_dir(), f"go: the dead run's only: {out}")
    rc, out, _ = t.ocr("reset", "go")
    t.check(rc == 0 and "nothing to reset" in out, f"a second run finds nothing: {out}")


def t_config_read_never_run(t: T) -> None:
    p = t.dir / "conf2"
    p.write_text('OCR_TIMEOUT="$(touch pwned)"\n', encoding="utf-8")
    rc, _, errs = t.run(["--config", str(p), "status"])
    t.check(rc == 1 and "never runs it" in errs and not (t.dir / "pwned").exists(), errs)
    p.write_text('OCR_TIMEOUT="soon"\n', encoding="utf-8")
    rc, _, errs = t.run(["--config", str(p), "status"])
    t.check(rc == 1 and "OCR_TIMEOUT" in errs, errs)
    p.write_text('NOPE="1"\n', encoding="utf-8")
    rc, _, errs = t.run(["--config", str(p), "status"])
    t.check(rc == 0 and "NOPE is not a my-ocr setting" in errs, f"an unknown key is warned about: {errs}")


def t_create_config(t: T) -> None:
    rc, out, _ = t.run(["--create-config"])
    names: Dict[str, str] = {"DATA_BASE_DIR": "/d", "LOG_BASE_DIR": "/l"}   # as load_settings sets them
    t.check(rc == 0 and read_config_text(out, "x", names) != [], "the default config parses")
    p = t.dir / "new.conf"
    rc, _, _ = t.run(["--create-config", str(p)])
    rc2, _, errs = t.run([f"--create-config={p}"])
    t.check(rc == 0 and p.is_file() and rc2 == 1 and "never written over" in errs, errs)


def t_site_conf_gives_the_bases_and_the_search(t: T) -> None:
    """The site file, and nothing else, moves the defaults and the search."""
    user = os.environ.get("USER") or getpass.getuser()
    empty = t.dir / "empty.conf"
    empty.write_text("", encoding="utf-8")
    os.environ["DATA_BASE_DIR"] = "/elsewhere"   # an exported name must not take the site's place
    try:
        s = load_settings(str(empty))
        t.check((str(s.state_dir), str(s.logfile)) == (f"/var/db/{user}/my-ocr", f"/var/log/{user}/my-ocr.log"),
                f"no site file: the neutral bases, the environment ignored: {s.state_dir} {s.logfile}")
        t.check(config_search_paths(read_site())[0] == Path.home() / ".my-ocr.conf", "no site file: no site directory")
        farm = t.dir / "farm"
        farm.mkdir()
        (farm / "my-ocr").write_text('OCR_TIMEOUT="7"\n', encoding="utf-8")   # the bare name counts too
        EXT.site_conf.write_text('# no $(...), no $VAR -- a comment may say so\nDATA_BASE_DIR="/srv/data"\n'
                                 f'LOG_BASE_DIR="/srv/log"\nCONFIG_SEARCH_DIR="{farm}"\nOTHER_KEY="x"\n',
                                 encoding="utf-8")
        s = load_settings(None)
        t.check(s.files == (farm / "my-ocr",) and s.ocr_timeout == 7, f"the site's search directory is read first: {s.files}")
        t.check((str(s.state_dir), str(s.logfile)) == (f"/srv/data/{user}/my-ocr", f"/srv/log/{user}/my-ocr.log"),
                f"the site's bases: {s.state_dir} {s.logfile}")
        t.check(config_search_paths(read_site())[:2] == [farm / "my-ocr.conf", farm / "my-ocr"], "<tool>.conf first")
        EXT.site_conf.write_text('DATA_BASE_DIR="$HOME/x"\n', encoding="utf-8")
        try:
            read_site()
            t.check(False, "a $NAME in a site value is refused")
        except OcrError as e:
            t.check("plain values only" in e.text, e.text)
        EXT.site_conf.chmod(0)
        try:
            read_site()
            t.check(False, "there but unreadable is an error, never the fallback")
        except OcrError as e:
            t.check("cannot read" in e.text, e.text)
    finally:
        del os.environ["DATA_BASE_DIR"]


def t_output_layers(t: T) -> None:
    def one() -> Tuple[str, str]:
        doc = t_mkpdf(t.dir / "a.pdf", 1, "S")
        skip = t_mkpdf(t.dir / "b.pdf", 1, PRODUCER_OCRED)
        t.plan("ok " + str(t_mkpdf(t.dir / "res.pdf", 1, "")))
        return str(doc), str(skip)

    plain = t.ocr(*one())
    quiet = t.ocr("-Q", "--log", *one())
    verbose = t.ocr("-V", *one())
    t.check(plain[1] != "" and quiet[1] == "", f"-Q: nothing on the terminal: {quiet[1]!r}")
    t.check(all(x in verbose[1] for x in plain[1].splitlines() if "[" not in x) and len(verbose[1]) > len(plain[1]),
            "-V adds to the default, never replaces it")
    t.check("1 OCRed" in (t.dir / "log").read_text(encoding="utf-8"), "-Q spares the terminal, not the log")
    rc, _, errs = t.run(["--nope"])
    t.check(rc == 1 and "no such option '--nope'" in errs, errs)
    rc, _, errs = t.run(["setup"])
    t.check(rc == 1 and "not needed any more" in errs, f"an old verb is answered: {errs}")
    rc, _, errs = t.run(["--move-failed-to", str(t.dir / "nowhere"), "x.pdf"])
    t.check(rc == 1 and "not a folder" in errs, errs)


def t_ctrl_c(t: T) -> None:
    """A REAL SIGINT while waiting for the mutex: rc 130, one line, the other
    run's mutex untouched."""
    m = t.dir / "state" / "mutex"
    m.mkdir(parents=True)
    (m / "owner").write_text(f"pid={os.getpid()} at=x doing=x\n", encoding="utf-8")
    doc = t_mkpdf(t.dir / "a.pdf", 1, "S")
    t.config('MUTEX_TIMEOUT="60"\n')

    def waiting() -> subprocess.Popen[str]:
        """A run that has SAID it waits for the mutex -- never one a fixed sleep
        guesses is there: a signal landing before main installs its handlers
        kills it with no line at all (rc -15 on a loaded host)."""
        p = subprocess.Popen([sys.executable, os.path.realpath(__file__), "--config", str(t.dir / "conf"), str(doc)],
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                             env={**os.environ, "MY_OCR_T_DIR": str(t.dir), "MY_OCR_T_SEAMS": str(t.dir)})
        assert p.stdout is not None, "stdout is a pipe"
        for line in p.stdout:
            if "another OCR is running" in line:
                break
        return p

    p = waiting()
    p.send_signal(signal.SIGINT)
    _, errs = p.communicate(timeout=30)
    t.check(p.returncode == 130 and "interrupted (Ctrl-C) while waiting for the OCR mutex" in errs
            and "Traceback" not in errs and len(errs.strip().splitlines()) == 1, f"rc {p.returncode}: {errs!r}")
    t.check((m / "owner").is_file(), "another run's mutex is left alone")
    p = waiting()
    p.send_signal(signal.SIGTERM)
    _, errs = p.communicate(timeout=30)
    t.check(p.returncode == 143 and "stopped (SIGTERM)" in errs and "Traceback" not in errs,
            f"SIGTERM: rc {p.returncode}: {errs!r}")


def t_bug_trace(t: T) -> None:
    def boom(*a: object, **k: object) -> Answer:
        raise ZeroDivisionError("a bug")

    g = globals()
    real = g["osa"]
    g["osa"] = boom
    try:
        rc, _, errs = t.ocr(str(t_mkpdf(t.dir / "a.pdf", 1, "S")))
    finally:
        g["osa"] = real
    m = re.search(r"the trace: (\S+)", errs)
    t.check(rc == 70 and "unexpected ZeroDivisionError" in errs and "Traceback" not in errs, errs)
    t.check(m is not None and "Traceback" in Path(m.group(1)).read_text(encoding="utf-8"), "the trace is in the file")
    t.check(not (t.dir / "state" / "mutex").exists(), "the mutex is released after a bug too")
    if m:
        Path(m.group(1)).unlink()


def t_test_mail(t: T) -> None:
    rc, out, _ = t.ocr("--test-mail")
    c = t.calls("notify")
    t.check(rc == 0 and "test mail sent" in out and len(c) == 1 and "--mail" in c[0], f"{out} {c}")
    (t.dir / "notify.rc").write_text("3", encoding="utf-8")
    rc, _, errs = t.ocr("--test-mail")
    t.check(rc == 1 and "NOT sent" in errs and "rc 3" in errs, f"a failed send is an error: {errs}")


def t_notify_cmd_is_the_configs(t: T) -> None:
    """The alert command is the config's NOTIFY_CMD -- no path of one site in the code."""
    empty = t.dir / "empty.conf"
    empty.write_text("", encoding="utf-8")
    t.check(load_settings(str(empty)).notify_cmd == "my-notify", "the default: the bare name, found on the PATH")
    other = t.dir / "other-notify"
    other.write_text(f'#!/bin/sh\necho "$# arguments" >> "{t.dir}/other.calls"\n', encoding="utf-8")
    other.chmod(0o755)
    rc, out, _ = t.run(["--config", str(t.config(f'NOTIFY_CMD="{other}"\n')), "--test-mail"])
    t.check(rc == 0 and t.calls("other") == ["6 arguments"] and t.calls("notify") == [] and f"[{other} rc 0]" in out,
            f"--test-mail goes through NOTIFY_CMD, and names it: {out} {t.calls('other')} {t.calls('notify')}")


def t_version(t: T) -> None:
    rc, out, _ = t.run(["--version"])
    t.check(rc == 0 and out.startswith((f"{SCRIPT_NAME} {SCRIPT_VERSION} (", f"{SCRIPT_NAME} {SCRIPT_VERSION}+"))
            and f"build {build_id()})" in out, out)


def t_version_counts_from_the_release(t: T) -> None:
    """THE REAL CASE (2026-12-09, sh/my-appleRAID): after the untagged v8.3
    release and one commit, --version read 'v8.3+27 (v8.2-27-g6f0cfe9: 27
    commit(s) past v8.2 ...)' -- the number from the release, the count from
    the last tag, because `my-rollout release` tags nothing. Here: 8.2 tagged,
    a commit, 8.3 released untagged, then a commit of this file and one of
    another -- the repository holds my-ocr-finereader.sh too."""
    repo = t.dir / "repo"
    repo.mkdir()
    me = repo / "my-ocr.py"
    src = Path(os.path.realpath(__file__)).read_text(encoding="utf-8")

    def git(*a: str) -> str:
        r = subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@example.invalid", "-c", "user.name=t", *a],
                           capture_output=True, text=True, timeout=30)
        t.check(r.returncode == 0, f"git {a}: {r.stderr}")
        return r.stdout.strip()

    def release(number: str) -> None:
        me.write_text(re.sub(r'(?m)^SCRIPT_VERSION: Final = "[^"]*"', f'SCRIPT_VERSION: Final = "{number}"', src),
                      encoding="utf-8")

    def version() -> str:
        r = subprocess.run([sys.executable, str(me), "--version"], capture_output=True, text=True, timeout=60)
        return r.stdout.strip()

    git("init", "-q")
    git("remote", "add", "origin", f"https://example.invalid/{REPOSITORY}.git")
    release("8.2")
    git("add", "my-ocr.py")
    git("commit", "-qm", "8.2")
    git("tag", "8.2")
    with me.open("a", encoding="utf-8") as f:
        f.write("# work\n")
    git("commit", "-qam", "work")
    src = me.read_text(encoding="utf-8")
    release("8.3")
    git("commit", "-qam", "release 8.3")
    rel = git("rev-parse", "--short", "HEAD")
    out = version()
    t.check(out.startswith(f"{SCRIPT_NAME} 8.3 ({rel}: the 8.3 release commit, build ") and "8.2" not in out,
            f"at the untagged release commit: {out}")
    with me.open("a", encoding="utf-8") as f:
        f.write("# fix\n")
    git("commit", "-qam", "fix")
    (repo / "other").write_text("x\n", encoding="utf-8")
    git("add", "other")
    git("commit", "-qm", "other")
    head = git("rev-parse", "--short", "HEAD")
    out = version()
    t.check(out.startswith(f"{SCRIPT_NAME} 8.3+1 ({rel}..{head}: 1 commit(s) of {SCRIPT_NAME} past the 8.3 release, "
                           "unreleased, build ") and "8.2" not in out, f"one commit past the untagged release: {out}")


def t_help_claims(t: T) -> None:
    """Every option the help names is one the parser takes."""
    for opt in re.findall(r"^\s+(-\w), (--[\w-]+)|^\s+(--[\w-]+)", HELP, re.MULTILINE):
        for o in opt:
            if o and o not in ("--run-tests", "--list", "--titles", "--version", "--create-config",
                               "--test-mail", "--help", "-h"):
                try:
                    parse_cli([o, "x"] if o not in ("-f", "--file", "--move-failed-to", "--config") else [o, str(t.dir)])
                except OcrError as e:
                    t.check("needs a value" not in e.text and "no such option" not in e.text, f"{o}: {e.text}")


def t_python39_grammar(t: T) -> None:
    """my-scan may start it with Apple's python3 (3.9): the source must parse there."""
    import ast
    src = Path(os.path.realpath(__file__)).read_text(encoding="utf-8")
    try:
        ast.parse(src, feature_version=(3, 9))
    except SyntaxError as e:
        t.check(False, f"not 3.9 grammar: line {e.lineno}: {e.msg}")
    old = "/usr/bin/python3"
    if os.access(old, os.X_OK):
        r = subprocess.run([old, "-c", f"import ast,sys; ast.parse(open({os.path.realpath(__file__)!r}).read())"],
                           capture_output=True, text=True, timeout=60)
        t.check(r.returncode == 0, f"{old} parses it: {r.stderr}")


def t_applescript_words(t: T) -> None:
    """Inside `tell application id "DNtp"`, AppleScript reads words through
    DEVONthink's dictionary: `tab` is one of its terms, and the answers came
    back as "OKtab0". The stub engine cannot see that -- this test can."""
    for name in ("_AS_OCR", "_AS_SWEEP", "_AS_QUIT"):
        script: str = globals()[name]
        t.check(re.search(r"\btab\b", script) is None, f"{name} uses the bare word tab")
        t.check(name == "_AS_QUIT" or "set sep to character id 9" in script.split("tell application")[0],
                f"{name}: the separator is made before the tell block")


def t_waits_for_inbox(t: T) -> None:
    """Started by the call itself, DEVONthink answers before its Inbox is open
    and the run stopped on "Can't get inbox." (2026-10-25). The stub
    engine cannot see that -- this test can: each script waits before its
    first word about the Inbox."""
    for name in ("_AS_OCR", "_AS_SWEEP"):
        script: str = globals()[name]
        body = script.split('tell application id "DNtp"', 1)[1]
        t.check(body.lstrip("\n").startswith(_AS_WAIT_INBOX), f"{name} waits for the Inbox first")


def t_sweep_reads_children_once(t: T) -> None:
    """Deleting while looping over the live `children of g` fails at the second
    leftover. The stub engine cannot see that -- this test can."""
    t.check("repeat with c in (children of g)" not in _AS_SWEEP and "set kids to get children of g" in _AS_SWEEP,
            "the sweep deletes from a list read once")


def t_err_codes_unique(t: T) -> None:
    src = Path(os.path.realpath(__file__)).read_text(encoding="utf-8")
    codes = [a or b for a, b in re.findall(r'(?:err|StopRun)\("(\d{5})"|ERROR (\d{5}) \[', src)]
    dup = sorted({c for c in codes if codes.count(c) > 1})
    t.check(dup == [], f"each code names ONE line: {dup}")
    t.check(codes == sorted(codes), "numbered in file order")


def t_suite_guard(t: T) -> None:
    src = Path(os.path.realpath(__file__)).read_text(encoding="utf-8")
    defs = [n for n in re.findall(r"^def (t_[a-z0-9_]+)\(", src, flags=re.MULTILINE)
            if n not in ("t_mkpdf", "t_mkpng")]
    listed = [f.__name__ for f in TESTS]
    titles = [test_title(f) for f in TESTS]
    dup_defs = sorted({d for d in defs if defs.count(d) > 1})
    dup_listed = sorted({x for x in listed if listed.count(x) > 1})
    dup_titles = sorted({x for x in titles if titles.count(x) > 1})
    t.check(dup_defs == [], f"no test function defined twice: {dup_defs}")
    t.check(set(defs) == set(listed) and dup_listed == [],
            f"every test function in TESTS once: diff={sorted(set(defs) ^ set(listed))} dup={dup_listed}")
    t.check(dup_titles == [], f"every test title unique: {dup_titles}")


def t_run_tests_titles(t: T) -> None:
    """The two calls my-rollout's commit gate runs my-ocr by (run_tests): `--run-tests --list` prints
    each test's title (test_title) and function, in TESTS' order; `--run-tests --titles FILE` runs
    EXACTLY FILE's titles -- t_version, never t_version_counts_from_the_release; a static title by
    its whole title -- ends with the self-test counts line, and fails when FILE names an unknown title."""
    rc, out, _ = t.run(["--run-tests", "--list"])
    lines = out.splitlines()
    t.check(rc == 0 and lines == [f"{test_title(f)}\t{f.__name__}" for f in TESTS]
            and "the suite: t_err_codes_unique\tt_err_codes_unique" in lines
            and len({x.split("\t")[0] for x in lines}) == len(TESTS),
            f"--list: a unique title and its function per test, in TESTS' order: rc {rc} {out[:300]!r}")
    rc, _, errs = t.run(["--run-tests", "--list", "extra"])
    t.check(rc == 1 and "ERROR 00046" in errs, f"--list with extra arg fails: rc {rc} {errs!r}")
    rc, _, errs = t.run(["--run-tests", "--titles"])
    t.check(rc == 1 and "ERROR 00047" in errs, f"--titles without FILE fails: rc {rc} {errs!r}")
    rc, _, errs = t.run(["--run-tests", "--titles", str(t.dir / "no-such-file")])
    t.check(rc == 1 and "ERROR 00048" in errs, f"--titles with missing FILE fails: rc {rc} {errs!r}")
    rc, _, errs = t.run(["--run-tests", "a", "b"])
    t.check(rc == 1 and "ERROR 00049" in errs, f"--run-tests with two args fails: rc {rc} {errs!r}")
    env = {k: v for k, v in os.environ.items() if not k.startswith("MY_OCR_")}

    def sub(*args: str) -> Tuple[int, List[str], str]:
        r = subprocess.run([sys.executable, os.path.realpath(__file__), "--run-tests", *args],
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, env=env, timeout=120)
        return r.returncode, [x for x in r.stdout.splitlines() if not x.startswith("#")], r.stderr

    def titles(text: str) -> Tuple[int, List[str], str]:
        p = t.dir / "titles"
        p.write_text(text, encoding="utf-8")
        return sub("--titles", str(p))

    rc, got, errs = titles("t_version\nthe suite: t_err_codes_unique\nt_no_such_test\nt_version\n")
    t.check(rc == 1 and got == [
        "1..2",
        "ok 1 - t_version",
        "ok 2 - the suite: t_err_codes_unique",
        " >>> self-test: 2 passed, 0 failed",
        " >>> --titles: 1 title(s) name no test of the run list -- 't_no_such_test'",
    ], f"--titles: exact two titles, summary, unknown said and failing: rc {rc} {got} {errs[-300:]}")
    rc, got, errs = titles("")
    t.check(rc == 0 and got == ["1..0", " >>> self-test: 0 passed, 0 failed"],
            f"--titles of an empty FILE: no test, rc 0: rc {rc} {got} {errs[-300:]}")
    rc, got, errs = sub("t_err_codes_unique")
    t.check(rc == 0 and got == ["1..1", "ok 1 - the suite: t_err_codes_unique", " >>> self-test: 1 passed, 0 failed"],
            f"FILTER finds a static test by function name and prints self-test summary: rc {rc} {got} {errs[-300:]}")


# The tests that read the source only, in seconds: their titles start "the suite: ", and my-rollout's
# commit gate runs every such title whatever the change (its README, "A tool adopts the commit gate")
SUITE_TESTS: Final = (
    t_suite_guard, t_help_claims, t_python39_grammar, t_applescript_words,
    t_waits_for_inbox, t_sweep_reads_children_once, t_err_codes_unique,
)


# my-docs names the two promises it relies on by their exact test titles.
TEST_TITLES: Final[Dict[Callable[[T], None], str]] = {
    t_refused_rolls_back: "my-ocr: a result that fails its check leaves the original as it was",
    t_second_reader_adds_what_was_missed: "my-ocr: the PDF's Producer names macOS when macOS read any of its text",
}


def test_title(test: Callable[[T], None]) -> str:
    """The title for the run list and TAP, defaulting to the function name with a prefix for static tests."""
    return TEST_TITLES.get(test, ("the suite: " if test in SUITE_TESTS else "") + test.__name__)


TESTS: Final[List[Callable[[T], None]]] = [
    t_verify_result, t_tag_in_place, t_qpdf_warnings_tagged, t_ocr_replaces_in_place, t_preserves_metadata, t_image_becomes_pdf, t_refused_rolls_back,
    t_no_text_keeps_original, t_second_reader_adds_what_was_missed, t_second_reader_only_for_thin_pages,
    t_a_picture_keeps_its_pages, t_markings_stay, t_protected_is_read, t_marked_without_text_is_read_again, t_garbled, t_garbled_is_read_again, t_garbled_keeps_the_numbers, t_garbled_keeps_the_better, t_garbled_after_the_ocr, t_second_reader_fails, t_words_change_nothing_seen, t_text_layer_reads_back, t_what_a_code_says, t_macos_really_reads,
    t_macos_reader_retries_timeout_once, t_macos_reader_gives_up_after_two_timeouts,
    t_engine_error_is_one_document, t_engine_unreachable_stops_untouched,
    t_no_addon_refuses_untouched,
    t_timeout_retry_resolves, t_timeout_twice_stops, t_original_never_absent, t_keep_originals, t_skips, t_stdin_only_when_no_names,
    t_clip_joins_the_real_screenshots, t_clip_lines_of_a_screenshot, t_clip_join_never_guesses, t_clip_cli,
    t_clip_watches, t_clip_dead_watch, t_clip_macos_really,
    t_clip_warns_on_an_unrelated_screenshot, t_clip_watch_ends_after_idle_timeout,
    t_mutex, t_status, t_reset_two_phase, t_config_read_never_run, t_create_config,
    t_site_conf_gives_the_bases_and_the_search, t_output_layers, t_ctrl_c,
    t_bug_trace, t_test_mail, t_notify_cmd_is_the_configs, t_version, t_version_counts_from_the_release, t_help_claims, t_python39_grammar, t_applescript_words, t_waits_for_inbox, t_sweep_reads_children_once,
    t_err_codes_unique, t_suite_guard, t_run_tests_titles,
]


def use_test_seams(folder: str) -> None:
    """Point every outside thing at the test's own stand-ins."""
    d = Path(folder)
    EXT.dt_app, EXT.osascript, EXT.trash_dir, EXT.osa_grace = d / "app", str(d / "osascript"), d / "Trash", 1
    EXT.dt_ocr_helper = d / "helper"
    EXT.player = str(d / "afplay")
    EXT.site_conf = d / "site.conf"     # absent unless a test writes it


def run_tests(args: Sequence[str]) -> int:
    """`--run-tests [FILTER]`: the tests whose title holds FILTER, all without it. `--run-tests --list`:
    the run list, "<title> TAB <its function>" a line, in its order -- nothing runs. `--run-tests --titles FILE`:
    exactly the tests whose titles FILE lists, a title a line, in FILE's order; a title no test has is said,
    and fails the run. --list and --titles are what my-rollout's commit gate runs a tool by."""
    defined = {n for n in globals() if re.fullmatch(r"t_[a-z0-9_]+", n) and n not in ("t_mkpdf", "t_mkpng")}
    listed = {f.__name__ for f in TESTS}
    if defined != listed:
        print(f"Bail out! test functions and TESTS differ: {sorted(defined ^ listed)}")
        return 1
    unknown: List[str] = []
    if bool(args) and args[0] == "--list":
        if len(args) > 1:
            err("00046", f"--run-tests --list takes no argument, got {len(args) - 1}")
        sys.stdout.write("".join(f"{test_title(f)}\t{f.__name__}\n" for f in TESTS))
        return 0
    if bool(args) and args[0] == "--titles":
        if len(args) != 2:
            err("00047", f"--run-tests --titles takes one FILE of test titles, got {len(args) - 1}")
        try:
            with open(args[1], encoding="utf-8", errors="replace") as fh:
                want = [ln.rstrip("\n") for ln in fh if ln.strip()]
        except OSError as e:
            err("00048", f"--run-tests --titles: {args[1]} cannot be read ({e.strerror}) -- name a file of test "
                         f"titles, one a line")
        by_title = {test_title(f): f for f in TESTS}
        unknown = [x for x in want if x not in by_title]
        chosen = [by_title[x] for x in dict.fromkeys(want) if x in by_title]
    else:
        if len(args) > 1:
            err("00049", f"--run-tests takes at most one FILTER, got {len(args)}")
        name_filter = args[0] if args else ""
        chosen = [f for f in TESTS if name_filter in test_title(f)]
    print(f"1..{len(chosen)}", flush=True)
    os.environ.pop("MY_OCR_CONFIG", None)
    saved = dataclasses.replace(EXT)
    bad, home, path = 0, Path.cwd(), os.environ.get("PATH", os.defpath)
    for k, test in enumerate(chosen, 1):
        with tempfile.TemporaryDirectory(prefix="my-ocr-tests.") as d:
            t = T(Path(d).resolve())
            os.chdir(t.dir)
            os.environ["MY_OCR_T_DIR"] = str(t.dir)
            # NOTIFY_CMD's default is a bare name: the test's stub is the first one found
            os.environ["PATH"] = f"{t.dir}{os.pathsep}{path}"
            use_test_seams(str(t.dir))
            try:
                test(t)
            except Exception as e:   # a test that crashes fails, and the next one runs  # noqa: BLE001
                t.bad.append(f"crashed: {type(e).__name__}: {e}")
                t.bad.extend(traceback.format_exc().splitlines())
            finally:
                os.chdir(home)
                os.environ["PATH"] = path
                OUT.__init__()
                for f in dataclasses.fields(EXT):
                    setattr(EXT, f.name, getattr(saved, f.name))
        print(f"{'not ok' if t.bad else 'ok'} {k} - {test_title(test)}", flush=True)
        for b in t.bad:
            print(f"#   {b}")
        bad += bool(t.bad)
    print(f" >>> self-test: {len(chosen) - bad} passed, {bad} failed", flush=True)
    if unknown:      # a gate never passes on a test it did not run
        print(f" >>> --titles: {len(unknown)} title(s) name no test of the run list -- "
              f"{'; '.join(repr(x) for x in unknown[:3])}", flush=True)
    return 1 if bad or unknown else 0


if __name__ == "__main__":
    if os.environ.get("MY_OCR_T_SEAMS"):          # a test runs this file as a subprocess
        use_test_seams(os.environ["MY_OCR_T_SEAMS"])
    signal.signal(signal.SIGINT, signal.default_int_handler)
    signal.signal(signal.SIGTERM, _on_term)
    sys.exit(main(sys.argv[1:]))
