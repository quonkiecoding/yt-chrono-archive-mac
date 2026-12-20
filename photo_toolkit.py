#!/usr/bin/env python3
"""
PHOTO & VIDEO TOOLKIT
  1) Remove duplicate photos (identical content + metadata, any file name)
  2) Fix "(2)" names: "0001 (2)" -> "0001" (next free number if taken)
  3) Rename by date: "2026-12-10 18-37-09" (date modified, or date created)
  4) Add date to name: keeps the name, adds the modified date: "holiday (2025-01-24)"

Run without arguments for the interactive app (arrow keys + Enter).
Command line (does one task and exits):

    python remove_duplicates.py FOLDER                  (duplicates -> delete)
    python remove_duplicates.py FOLDER --move           (duplicates -> FOLDER/duplicates)
    python remove_duplicates.py FOLDER --rename         ("0001 (2)" -> "0001")
    python remove_duplicates.py FOLDER --date-rename [--type images|videos|both]
                                [--date-source modified|created]
    python remove_duplicates.py FOLDER --add-date [--type images|videos|both]
    options: -r subfolders | --dry-run preview | -y skip confirmation | --plain no colors

No third-party libraries needed.
"""

import argparse
import hashlib
import os
import re
import shutil
import subprocess
import sys
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path

PHOTO_EXTENSIONS = {
    ".png", ".jpg", ".jpeg", ".gif", ".bmp",
    ".tif", ".tiff", ".webp", ".heic", ".heif",
}
VIDEO_EXTENSIONS = {
    ".mp4", ".mkv", ".mov", ".avi", ".flv", ".wmv",
    ".webm", ".m4v", ".mpg", ".mpeg", ".ts", ".3gp",
}
KRITA_EXTENSIONS = {".kra"}
# What "Which files?" can mean in the date options (3 and 4)
EXTENSION_SETS = {
    "images": PHOTO_EXTENSIONS,
    "videos": VIDEO_EXTENSIONS,
    "both": PHOTO_EXTENSIONS | VIDEO_EXTENSIONS,
    "png-jpg-krita": {".png", ".jpg", ".jpeg"} | KRITA_EXTENSIONS,
    "krita": KRITA_EXTENSIONS,
}
DUPLICATES_DIR_NAME = "duplicates"


# ==========================================================================
# Terminal UI
# ==========================================================================
RESET, BOLD, DIM, REV = "\033[0m", "\033[1m", "\033[2m", "\033[7m"
CYAN, GREEN, RED, YELLOW, GRAY, WHITE = "\033[36m", "\033[32m", "\033[31m", "\033[33m", "\033[90m", "\033[97m"

UNI = dict(tl="╭", tr="╮", bl="╰", br="╯", h="─", v="│", arrow="→", ptr="❯",
           ok="✔", bad="✘", info="●", full="█", empty="░", dot="•", up_down="↑/↓")
ASC = dict(tl="+", tr="+", bl="+", br="+", h="-", v="|", arrow="->", ptr=">",
           ok="+", bad="x", info="*", full="#", empty="-", dot="*", up_down="Up/Down")
SYM = UNI
COLOR = False
INTERACTIVE = False
ANSI_RE = re.compile(r"\033\[[0-9;?]*[A-Za-z]")


def setup_terminal(plain: bool = False):
    """Enable colors / unicode where the terminal supports them."""
    global COLOR, INTERACTIVE, SYM
    tty = sys.stdout.isatty()
    if os.name == "nt" and tty:
        os.system("")                      # turns on ANSI colors in Windows 10/11 cmd
        os.system("chcp 65001 >nul")       # UTF-8 for the box-drawing characters
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    COLOR = tty and not plain and not os.environ.get("NO_COLOR")
    INTERACTIVE = tty and sys.stdin.isatty() and not plain
    SYM = UNI if (not plain and "utf" in (sys.stdout.encoding or "").lower()) else ASC


def style(text, *codes):
    if not COLOR or not codes:
        return str(text)
    return "".join(codes) + str(text) + RESET


def vlen(s: str) -> int:
    return len(ANSI_RE.sub("", s))


def term_width() -> int:
    return max(60, min(shutil.get_terminal_size((80, 24)).columns, 100))


def shorten(s: str, width: int) -> str:
    if len(s) <= width:
        return s
    if width < 8:
        return s[:width]
    keep = width - 1
    head = keep // 2
    return s[:head] + "…" + s[-(keep - head):] if SYM is UNI else s[:head] + "~" + s[-(keep - head):]


def clear():
    if sys.stdout.isatty():
        print("\033[2J\033[3J\033[H", end="")


def panel(lines, title="", color=CYAN, width=None):
    width = min(width or term_width() - 4, 76)
    inner = width - 2
    t = f" {style(title, BOLD, color)} " if title else ""
    top = style(SYM["tl"] + SYM["h"], color) + t + style(SYM["h"] * (inner - 1 - vlen(t)) + SYM["tr"], color)
    print("  " + top)
    for line in lines:
        pad = " " * max(0, inner - 2 - vlen(line))
        print("  " + style(SYM["v"], color) + " " + line + pad + " " + style(SYM["v"], color))
    print("  " + style(SYM["bl"] + SYM["h"] * inner + SYM["br"], color))


def banner(heading: str = ""):
    clear()
    print()
    panel([style("PHOTO & VIDEO TOOLKIT", BOLD, CYAN),
           style(f"Duplicates {SYM['dot']} Name fixer {SYM['dot']} Date renaming", DIM)])
    print()
    if heading:
        print("  " + style(f"{SYM['ptr']} {heading}", BOLD, CYAN) + "\n")


def ok(msg):    print("  " + style(SYM["ok"], GREEN, BOLD) + " " + msg)
def bad(msg):   print("  " + style(SYM["bad"], RED, BOLD) + " " + msg)
def info(msg):  print("  " + style(SYM["info"], CYAN) + " " + msg)
def note(msg):  print("  " + style("!", YELLOW, BOLD) + " " + style(msg, YELLOW))


def badge(text, color):
    return style(f" {text} ", REV, color) if COLOR else f"[{text}]"


def rows_panel(rows, title, color=CYAN):
    w = max(len(k) for k, _ in rows)
    panel([f"{style(k.ljust(w), DIM)}   {style(v, BOLD)}" for k, v in rows], title=title, color=color)


def progress(done, total, label=""):
    if not sys.stdout.isatty() or not COLOR:
        return
    width = 26
    frac = (done / total) if total else 1
    filled = int(width * frac)
    bar = style(SYM["full"] * filled, CYAN) + style(SYM["empty"] * (width - filled), GRAY)
    room = max(8, term_width() - width - 24)
    print(f"\r\033[2K  {bar} {int(frac * 100):3d}%  {style(f'{done}/{total}', DIM)}  "
          f"{style(shorten(label, room), GRAY)}", end="", flush=True)


def progress_end():
    if sys.stdout.isatty() and COLOR:
        print("\r\033[2K", end="", flush=True)


def read_key() -> str:
    """Read one key press: 'up', 'down', 'enter', 'esc' or a lowercase character."""
    if os.name == "nt":
        import msvcrt
        ch = msvcrt.getwch()
        if ch in ("\x00", "\xe0"):
            return {"H": "up", "P": "down", "K": "left", "M": "right"}.get(msvcrt.getwch(), "")
        if ch == "\x03":
            raise KeyboardInterrupt
        return {"\r": "enter", "\x1b": "esc"}.get(ch, ch.lower())
    import select as _select, termios, tty
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        ch = os.read(fd, 1).decode("utf-8", "ignore")   # raw read: no buffering surprises
        if ch == "\x1b":
            if _select.select([fd], [], [], 0.05)[0]:
                seq = os.read(fd, 2).decode("utf-8", "ignore")
                return {"[A": "up", "[B": "down", "[C": "right", "[D": "left"}.get(seq, "")
            return "esc"
        if ch == "\x03":
            raise KeyboardInterrupt
        return {"\r": "enter", "\n": "enter"}.get(ch, ch.lower())
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


def choose(question, options, default=0):
    """Arrow-key menu. options = [(label, description)]. Returns index, or None on Esc/Q."""
    if not INTERACTIVE:
        print(f"  {question}")
        for i, (label, desc) in enumerate(options, 1):
            print(f"    {i}) {label}" + (f"  -  {desc}" if desc else ""))
        while True:
            raw = input(f"  Choose 1-{len(options)} [{default + 1}] (q = back): ").strip().lower()
            if raw == "":
                return default
            if raw == "q":
                return None
            if raw.isdigit() and 1 <= int(raw) <= len(options):
                return int(raw) - 1

    n = len(options)
    labw = max(len(label) for label, _ in options)
    descw = max(0, term_width() - labw - 14)
    idx = default
    print(f"  {style(question, BOLD)}\n")

    def render(first):
        if not first:
            print(f"\033[{n + 2}A", end="")
        for i, (label, desc) in enumerate(options):
            d = style(shorten(desc, descw), DIM)
            if i == idx:
                row = (f"  {style(SYM['ptr'], CYAN, BOLD)} {style(i + 1, CYAN, BOLD)}  "
                       f"{style(label.ljust(labw), BOLD, CYAN)}  {d}")
            else:
                row = f"    {style(i + 1, GRAY)}  {label.ljust(labw)}  {d}"
            print("\033[2K" + row)
        print("\033[2K")
        print("\033[2K  " + style(f"{SYM['up_down']} move    Enter select    Esc back", GRAY))

    print("\033[?25l", end="")
    try:
        render(True)
        while True:
            key = read_key()
            if key == "up":
                idx = (idx - 1) % n
            elif key == "down":
                idx = (idx + 1) % n
            elif key == "enter":
                result = idx
                break
            elif key in ("esc", "q"):
                result = None
                break
            elif key.isdigit() and 1 <= int(key) <= n:
                result = int(key) - 1
                break
            else:
                continue
            render(False)
    finally:
        print("\033[?25h", end="")
    print(f"\033[{n + 4}A\033[J", end="")          # wipe the menu, keep a one-line answer
    if result is not None:
        ok(f"{question}  {style(options[result][0], BOLD, CYAN)}")
    return result


def ask_folder(last: str):
    default = last or os.getcwd()
    print("  " + style("Which folder?", BOLD))
    print("  " + style("Paste or drag a folder here, or press Enter to use:", DIM))
    print("  " + style(default, CYAN) + "\n")
    while True:
        raw = input("  " + style("›", CYAN, BOLD) + " ").strip().strip('"').strip("'")
        if raw.lower() == "q" and not Path("q").is_dir():
            return None
        p = Path(raw or default).expanduser()
        if p.is_dir():
            print()
            return p.resolve()
        bad("That folder doesn't exist. Try again (or type q to go back).")


def pause(msg="Press any key to return to the menu"):
    print("\n  " + style(msg + " ...", GRAY))
    if INTERACTIVE:
        read_key()
    else:
        try:
            input()
        except EOFError:
            pass


def show_changes(folder: Path, plan, limit=22):
    avail = term_width() - 10
    colw = (avail - len(SYM["arrow"]) - 2) // 2
    for old, new in plan[:limit]:
        o = shorten(str(old.relative_to(folder)), colw)
        n = shorten(str(new.relative_to(folder)), colw)
        print(f"  {style(o.ljust(colw), GRAY)} {style(SYM['arrow'], YELLOW)} {style(n, GREEN)}")
    if len(plan) > limit:
        print("  " + style(f"{SYM['dot']} ... and {len(plan) - limit} more", DIM))


def confirm(question, yes_label, yes_hint, default_yes=True):
    res = choose(question, [(yes_label, yes_hint), ("Cancel", "Leave everything as it is")],
                 default=0 if default_yes else 1)
    return res == 0


# ==========================================================================
# Shared helpers
# ==========================================================================
def find_files(folder: Path, recursive: bool, extensions=None):
    extensions = extensions or PHOTO_EXTENSIONS
    pattern = "**/*" if recursive else "*"
    for p in sorted(folder.glob(pattern)):
        if not p.is_file():
            continue
        if DUPLICATES_DIR_NAME in p.relative_to(folder).parts[:-1]:
            continue  # never rescan the duplicates folder
        if p.name.startswith("."):
            continue  # hidden files, e.g. Krita autosaves like ".name.kra-autosave.kra"
        if p.suffix.lower() in extensions:
            yield p


def human_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def apply_plan(folder: Path, plan, args, title, empty_msg, notes=(), scanned=None):
    """Show a rename plan, ask for confirmation, apply it, show a summary."""
    t0 = time.time()
    if not plan:
        ok(empty_msg)
        return
    show_changes(folder, plan)
    print()
    for n in notes:
        note(n)
    info(f"{style(len(plan), BOLD)} file(s) will be renamed"
         + (f" (out of {scanned} scanned)" if scanned is not None else ""))
    print()

    if args.dry_run:
        info("Dry run: nothing was changed.")
        return
    if not args.yes and not confirm("Rename these files?", "Rename now",
                                    f"Apply {len(plan)} rename(s)", default_yes=True):
        note("Cancelled. Nothing was changed.")
        return

    done = skipped = 0
    for i, (old, new) in enumerate(plan, 1):
        progress(i, len(plan), old.name)
        try:
            if new.exists():  # safety net, never overwrite
                skipped += 1
                continue
            old.rename(new)
            done += 1
        except OSError:
            skipped += 1
    progress_end()
    print()
    rows = [("Renamed", f"{done} file(s)")]
    if skipped:
        rows.append(("Skipped", f"{skipped} file(s)"))
    rows.append(("Time", f"{time.time() - t0:.1f} s"))
    rows_panel(rows, f"{SYM['ok']} Done", GREEN)


# ==========================================================================
# 1) Duplicate remover
# ==========================================================================
def file_hash(path: Path, chunk_size: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(chunk_size):
            h.update(chunk)
    return h.hexdigest()


QUICK_CHUNK = 1024 * 1024


def quick_hash(path: Path, size: int) -> str:
    """Cheap fingerprint: size + first and last MB. For files up to 2 MB this covers the whole file."""
    h = hashlib.sha256(str(size).encode())
    with open(path, "rb") as f:
        h.update(f.read(QUICK_CHUNK))
        if size > QUICK_CHUNK * 2:
            f.seek(-QUICK_CHUNK, 2)
            h.update(f.read(QUICK_CHUNK))
        else:
            h.update(f.read())
    return h.hexdigest()


def find_duplicates(folder: Path, recursive: bool, on_progress=None, extensions=None):
    """Return ([(original, [duplicates...])], number_of_files_scanned).

    Files are compared by content, never by name or date, so renamed copies are still found. `extensions` picks
    what is scanned (default: photos; pass EXTENSION_SETS["videos"] for videos). To stay fast on big videos, only
    files with the same size AND the same quick fingerprint are ever fully hashed.
    """
    by_size = defaultdict(list)
    scanned = 0
    for p in find_files(folder, recursive, extensions):
        try:
            by_size[p.stat().st_size].append(p)
            scanned += 1
        except OSError:
            continue

    # pass 1: quick fingerprint of same-size files
    candidates = [(sz, p) for sz, files in by_size.items() if len(files) > 1 for p in files]
    buckets, done = defaultdict(list), 0
    for sz, p in candidates:
        try:
            buckets[(sz, quick_hash(p, sz))].append(p)
        except OSError:
            pass
        done += 1
        if on_progress:
            on_progress(done, len(candidates), p.name)

    # pass 2: full hash, only where the quick fingerprint matched and the file is bigger than the fingerprint
    full = [(sz, p) for (sz, _q), files in buckets.items() if len(files) > 1 and sz > QUICK_CHUNK * 2 for p in files]
    hashes, done = {}, 0
    for _sz, p in full:
        try:
            hashes[p] = file_hash(p)
        except OSError:
            hashes[p] = None
        done += 1
        if on_progress:
            on_progress(done, len(full), p.name)

    groups = []
    for (sz, _q), files in buckets.items():
        if len(files) < 2:
            continue
        by_hash = defaultdict(list)
        for p in files:
            if sz > QUICK_CHUNK * 2 and hashes.get(p) is None:
                continue                                    # unreadable: leave it alone
            by_hash[hashes.get(p)].append(p)
        for same in by_hash.values():
            if len(same) > 1:
                same.sort(key=lambda x: (x.stat().st_mtime, x.name))
                groups.append((same[0], same[1:]))
    return groups, scanned


def unique_destination(dest_dir: Path, name: str) -> Path:
    dest = dest_dir / name
    stem, suffix, i = Path(name).stem, Path(name).suffix, 1
    while dest.exists():
        dest = dest_dir / f"{stem}_{i}{suffix}"
        i += 1
    return dest


def run_dedupe(folder: Path, args):
    t0 = time.time()
    info("Scanning and comparing files ...")
    groups, scanned = find_duplicates(folder, args.recursive, progress,
                                      EXTENSION_SETS.get(getattr(args, "type", "images"), PHOTO_EXTENSIONS))
    progress_end()
    total = sum(len(d) for _, d in groups)

    if not groups:
        print()
        rows_panel([("Files scanned", scanned), ("Duplicates", "none found")],
                   f"{SYM['ok']} All clean", GREEN)
        return

    saved = sum(d.stat().st_size for _, dupes in groups for d in dupes)
    shown, limit = 0, 20
    for original, dupes in groups:
        if shown >= limit:
            break
        print(f"  {badge('KEEP', GREEN)} {style(original.relative_to(folder), BOLD)}")
        shown += 1
        for d in dupes:
            if shown >= limit:
                break
            print(f"  {badge(' DUP', RED)} {style(d.relative_to(folder), GRAY)}")
            shown += 1
    if total + len(groups) > shown:
        print("  " + style(f"{SYM['dot']} ... and more", DIM))
    print()

    action = "move" if args.move else "delete"
    rows_panel([("Files scanned", scanned), ("Duplicate groups", len(groups)),
                ("Extra copies", total), ("Space to free", human_size(saved)),
                ("Action", "Move to 'duplicates' folder" if args.move else "Delete permanently")],
               "Scan result", YELLOW)
    print()

    if args.dry_run:
        info("Dry run: nothing was changed.")
        return
    if not args.yes and not confirm(
            f"{action.capitalize()} {total} duplicate file(s)?",
            "Move them" if args.move else "Delete them",
            "Originals (KEEP) stay untouched" if args.move else "This cannot be undone",
            default_yes=args.move):
        note("Cancelled. Nothing was changed.")
        return

    dest_dir = folder / DUPLICATES_DIR_NAME
    if args.move:
        dest_dir.mkdir(exist_ok=True)

    done = failed = 0
    items = [d for _, dupes in groups for d in dupes]
    for i, d in enumerate(items, 1):
        progress(i, len(items), d.name)
        try:
            if args.move:
                shutil.move(str(d), str(unique_destination(dest_dir, d.name)))
            else:
                d.unlink()
            done += 1
        except OSError:
            failed += 1
    progress_end()
    print()
    rows = [("Moved" if args.move else "Deleted", f"{done} file(s)"),
            ("Space freed" if not args.move else "Moved size", human_size(saved)),
            ("Time", f"{time.time() - t0:.1f} s")]
    if failed:
        rows.insert(1, ("Failed", f"{failed} file(s)"))
    rows_panel(rows, f"{SYM['ok']} Done", GREEN)


# ==========================================================================
# 2) "0001 (2)" -> "0001"
# ==========================================================================
COPY_SUFFIX = re.compile(r"^(?P<base>.+?)\s*\((?P<n>\d+)\)$")
TRAILING_NUMBER = re.compile(r"^(?P<prefix>.*?)(?P<digits>\d+)$")


def candidate_names(base: str):
    """Yield 'base', then the next names in line: 0001 -> 0002 -> 0003 ..."""
    yield base
    m = TRAILING_NUMBER.match(base)
    if m:
        width, num = len(m["digits"]), int(m["digits"])
        while True:
            num += 1
            yield f"{m['prefix']}{str(num).zfill(width)}"
    else:
        i = 2
        while True:
            yield f"{base}_{i}"
            i += 1


def plan_renames(folder: Path, recursive: bool):
    photos = list(find_files(folder, recursive))
    taken = defaultdict(set)
    for d in {p.parent for p in photos}:
        taken[d] = {x.name.lower() for x in d.iterdir()}

    plan = []
    for p in photos:
        m = COPY_SUFFIX.match(p.stem)
        if not m:
            continue
        for name in candidate_names(m["base"].rstrip()):
            new_name = name + p.suffix
            if new_name.lower() not in taken[p.parent]:
                taken[p.parent].add(new_name.lower())
                plan.append((p, p.with_name(new_name)))
                break
    return plan, len(photos)


def run_rename(folder: Path, args):
    info("Looking for \"(2)\"-style names ...")
    plan, scanned = plan_renames(folder, args.recursive)
    print()
    apply_plan(folder, plan, args, "Fix names",
               'No files with a "(2)"-style name found.', scanned=scanned)


# ==========================================================================
# 3) Rename to file date (modified by default)
# ==========================================================================
def creation_time(path: Path):
    """Return (datetime, is_real_creation_date). Falls back to modified time if the
    system cannot provide a creation date."""
    st = path.stat()
    ts = getattr(st, "st_birthtime", None)          # Windows (3.12+), macOS
    if ts is None and sys.platform.startswith("win"):
        ts = st.st_ctime                             # Windows: creation time
    if ts is None and sys.platform.startswith("linux"):
        try:                                         # Linux: birth time via `stat`
            out = subprocess.run(["stat", "-c", "%W", str(path)],
                                 capture_output=True, text=True, timeout=10).stdout.strip()
            if out.isdigit() and int(out) > 0:
                ts = int(out)
        except Exception:
            pass
    if ts is not None:
        return datetime.fromtimestamp(ts), True
    return datetime.fromtimestamp(st.st_mtime), False


def file_time(path: Path, source: str):
    """Return (datetime, is_exact). source is 'modified' or 'created'."""
    if source == "created":
        return creation_time(path)
    return datetime.fromtimestamp(path.stat().st_mtime), True


def plan_date_renames(folder: Path, recursive: bool, kind: str, source: str = "modified"):
    """Return (plan, files_without_creation_date, files_scanned)."""
    extensions = EXTENSION_SETS[kind]
    files = list(find_files(folder, recursive, extensions))
    taken = defaultdict(set)
    for d in {p.parent for p in files}:
        taken[d] = {x.name.lower() for x in d.iterdir()}

    times = {p: file_time(p, source) for p in files}
    fallbacks = sum(1 for _, real in times.values() if not real)

    plan = []
    for p in sorted(files, key=lambda x: (times[x][0], x.name)):
        stamp = times[p][0].strftime("%Y-%m-%d %H-%M-%S")
        if p.stem == stamp:
            continue  # already named correctly
        n, new_name = 1, f"{stamp}{p.suffix}"
        while new_name.lower() in taken[p.parent]:
            n += 1
            new_name = f"{stamp}_{n}{p.suffix}"
        taken[p.parent].add(new_name.lower())
        plan.append((p, p.with_name(new_name)))
    return plan, fallbacks, len(files)


def run_date_rename(folder: Path, args):
    info(f"Reading the {args.date_source} date of your files ({args.type}) ...")
    plan, fallbacks, scanned = plan_date_renames(folder, args.recursive, args.type, args.date_source)
    print()
    notes = []
    if fallbacks:
        notes.append(f"No creation date available for {fallbacks} file(s): modified date used for those.")
    apply_plan(folder, plan, args, "Rename by date", "Nothing to rename: all files already have date names.",
               notes=notes, scanned=scanned)


# ==========================================================================
# 4) Keep the name, add the modified date: "name (2025-01-24)"
# ==========================================================================
HAS_DATE_SUFFIX = re.compile(r"\(\d{4}-\d{2}-\d{2}\)$")


def plan_add_date(folder: Path, recursive: bool, kind: str, source: str = "modified"):
    """Return (plan, files_scanned). Files that already end in '(YYYY-MM-DD)' are skipped."""
    extensions = EXTENSION_SETS[kind]
    files = list(find_files(folder, recursive, extensions))
    taken = defaultdict(set)
    for d in {p.parent for p in files}:
        taken[d] = {x.name.lower() for x in d.iterdir()}

    plan = []
    for p in files:
        if HAS_DATE_SUFFIX.search(p.stem):
            continue  # already has a date in its name
        day = file_time(p, source)[0].strftime("%Y-%m-%d")
        base = f"{p.stem} ({day})"
        n, new_name = 1, f"{base}{p.suffix}"
        while new_name.lower() in taken[p.parent]:
            n += 1
            new_name = f"{base}_{n}{p.suffix}"
        taken[p.parent].add(new_name.lower())
        plan.append((p, p.with_name(new_name)))
    return plan, len(files)


def run_add_date(folder: Path, args):
    info(f"Adding the {args.date_source} date to your file names ({args.type}) ...")
    plan, scanned = plan_add_date(folder, args.recursive, args.type, args.date_source)
    print()
    apply_plan(folder, plan, args, "Add date", "Nothing to rename: all files already have a date in their name.",
               scanned=scanned)


# ==========================================================================
# App
# ==========================================================================
TASKS = {
    "dedupe": "Remove duplicate photos/videos",
    "rename": 'Fix "(2)" file names',
    "date": "Rename files by date",
    "adddate": "Add date to file names",
}


def run_task(folder: Path, args):
    if args.add_date:
        run_add_date(folder, args)
    elif args.date_rename:
        run_date_rename(folder, args)
    elif args.rename:
        run_rename(folder, args)
    else:
        run_dedupe(folder, args)


def settings_panel(folder, args):
    rows = [("Folder", shorten(str(folder), 54)),
            ("Subfolders", "included" if args.recursive else "this folder only")]
    if args.add_date:
        rows += [("Files", args.type), ("Date used", args.date_source),
                 ("Result", 'name (2025-01-24).ext')]
    elif args.date_rename:
        rows += [("Files", args.type), ("Date used", args.date_source)]
    elif not args.rename:
        rows += [("Files", args.type), ("Duplicates", "move to 'duplicates' folder" if args.move else "delete permanently")]
    rows_panel(rows, "Settings", CYAN)
    print()


def dashboard():
    last_folder = ""
    menu = [(TASKS["dedupe"], "Find identical photos or videos (by content), move or delete the extras"),
            (TASKS["rename"], 'Turn "0001 (2)" back into "0001"'),
            (TASKS["date"], 'Name files like "2026-12-10 18-37-09"'),
            (TASKS["adddate"], 'Keep the name, add the date: "holiday (2025-01-24)"'),
            ("Quit", "")]
    while True:
        banner()
        pick = choose("What do you want to do?", menu)
        if pick is None or pick == 4:
            clear()
            print("\n  " + style("Goodbye!", BOLD, CYAN) + "\n")
            return

        args = argparse.Namespace(rename=pick == 1, date_rename=pick == 2, add_date=pick == 3, move=True,
                                  type="images", date_source="modified", recursive=False,
                                  dry_run=False, yes=False)
        banner(list(TASKS.values())[pick])
        try:
            folder = ask_folder(last_folder)
            if folder is None:
                continue
            last_folder = str(folder)

            if pick == 0:
                t = choose("Scan for duplicate ...", [("Photos", "png, jpg, gif, webp, heic ..."),
                                                      ("Videos", "mp4, mkv, mov, avi ..."),
                                                      ("Photos and videos", "both kinds")])
                if t is None:
                    continue
                args.type = ["images", "videos", "both"][t]
                a = choose("What to do with duplicates?",
                           [("Move to 'duplicates' folder", "Safe: nothing is lost"),
                            ("Delete permanently", "Cannot be undone")])
                if a is None:
                    continue
                args.move = a == 0
            if pick in (2, 3):
                t = choose("Which files?", [("Images", "png, jpg, gif, webp, heic ..."),
                                            ("Videos", "mp4, mkv, mov, avi ..."),
                                            ("Images and videos", "everything above"),
                                            ("PNG + JPG + Krita", ".png, .jpg and .kra files together"),
                                            ("Krita only", ".kra files")])
                if t is None:
                    continue
                args.type = list(EXTENSION_SETS)[t]
            if pick == 2:
                s = choose("Which date?", [("Date modified", "Last time the file was changed"),
                                           ("Date created", "When the file was created")])
                if s is None:
                    continue
                args.date_source = ["modified", "created"][s]
            r = choose("Include subfolders?", [("No", "Only this folder"),
                                               ("Yes", "This folder and everything inside it")])
            if r is None:
                continue
            args.recursive = r == 1

            print()
            settings_panel(folder, args)
            run_task(folder, args)
        except KeyboardInterrupt:
            print()
            note("Cancelled.")
        except Exception as e:  # keep the app alive and show what went wrong
            print()
            bad(f"Something went wrong: {e}")
        pause()


def main():
    parser = argparse.ArgumentParser(description="Photo & video toolkit.")
    parser.add_argument("folder", nargs="?", help="Folder to scan (omit for the interactive app)")
    parser.add_argument("--rename", action="store_true",
                        help='Rename "0001 (2)" to "0001" (next free number if taken)')
    parser.add_argument("--date-rename", action="store_true",
                        help='Rename files to their date, e.g. "2026-12-10 18-37-09"')
    parser.add_argument("--add-date", action="store_true",
                        help='Keep the file name and add the modified date: "name (2025-01-24)"')
    parser.add_argument("--type", choices=list(EXTENSION_SETS), default="images",
                        help="Which files the duplicate scan / --date-rename / --add-date handle: images, videos, both, png-jpg-krita (.png + .jpg + .kra), krita (.kra only)")
    parser.add_argument("--date-source", choices=["modified", "created"], default="modified",
                        help="Which date --date-rename uses (default: modified)")
    parser.add_argument("--move", action="store_true",
                        help=f'Move duplicates to a "{DUPLICATES_DIR_NAME}" folder instead of deleting')
    parser.add_argument("-r", "--recursive", action="store_true", help="Also scan subfolders")
    parser.add_argument("--dry-run", action="store_true",
                        help="Show what would happen without changing anything")
    parser.add_argument("-y", "--yes", action="store_true", help="Skip the confirmation prompt")
    parser.add_argument("--plain", action="store_true", help="No colors or special characters")
    args = parser.parse_args()
    setup_terminal(args.plain)

    if args.folder is None:
        try:
            dashboard()
        except (KeyboardInterrupt, EOFError):
            print("\033[?25h")
        return

    folder = Path(args.folder).expanduser().resolve()
    if not folder.is_dir():
        sys.exit(f"Not a folder: {folder}")
    banner()
    settings_panel(folder, args)
    try:
        run_task(folder, args)
    except KeyboardInterrupt:
        print()
        note("Cancelled.")


if __name__ == "__main__":
    main()
