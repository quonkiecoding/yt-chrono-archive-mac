"""Self-updater for YT Chrono Archive.

Checks the latest GitHub *release* of the project and, on request, installs it.

    * running from source (.py files)  -> the release's source is copied over the project folder
    * running the packaged .exe        -> the release's Windows .zip is downloaded and the .exe is swapped for the new
                                          one (the running .exe is renamed to ``*.exe.old``, which Windows allows)

Update checks first use the GitHub API and, if that is rate-limited or blocked, fall back to GitHub's public release
feed, which has no rate limit. Downloads never touch the API, so they cannot be rate-limited either.

It is deliberately separate from the engine and the GUI logic: it never imports Qt or the engine, and it never
edits them. It only replaces files with the ones shipped in the release.

What is never touched (your information stays exactly as it is):
    data/, secrets/, yt_chrono_gui_settings.json, client_secret*.json, token_*.json, overrides.csv, logs, .git

Safety:
    * downloads only from GitHub over HTTPS, with a size cap and zip-slip protection
    * the release is extracted to a temp folder and sanity-checked before anything is replaced
    * every file that gets replaced is first copied to ``.update_backup/<timestamp>/``; if anything fails
      half-way, the already-replaced files are restored
    * files that exist locally but not in the release are left alone (nothing is ever deleted)
"""
from __future__ import annotations

import fnmatch
import functools
import html
import json
import os
import re
import shutil
import ssl
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

REPO = "quonkiecoding/yt-chrono-archive"
API_RELEASES = f"https://api.github.com/repos/{REPO}/releases?per_page=20"
ATOM_RELEASES = f"https://github.com/{REPO}/releases.atom"
ATOM_TAGS = f"https://github.com/{REPO}/tags.atom"
RELEASES_PAGE = f"https://github.com/{REPO}/releases"
INSTALLED_FILE = "installed_release.json"          # remembers which release was installed last
BACKUP_DIR = ".update_backup"
MAX_DOWNLOAD = 400 * 1024 * 1024                    # the standalone .exe zip is large (Qt + Google libraries)
MAX_BACKUPS = 3
REQUIRED_FILES = ("yt_chrono_archive.py", "yt_chrono_archive_gui.py")
# The only hosts an update may talk to, including after redirects (GitHub serves files from the CDN hosts).
ALLOWED_HOSTS = ("api.github.com", "github.com", "codeload.github.com", "objects.githubusercontent.com",
                 "release-assets.githubusercontent.com", "github-releases.githubusercontent.com")

# Paths (relative to the app folder, forward slashes) that an update must never overwrite.
PROTECTED = (
    "data", "secrets", "yt_chrono_gui_settings.json", "overrides.csv", "client_secret*.json", "token_*.json",
    "*.token", "*.pickle", "*.log", ".git", ".update_backup", INSTALLED_FILE, "venv", ".venv", "__pycache__",
    "*.old",
)


class UpdateError(Exception):
    """Anything that stops an update; the message is safe to show to the user."""


@dataclass
class ReleaseInfo:
    tag: str
    version: str
    name: str = ""
    notes: str = ""
    page: str = RELEASES_PAGE
    zip_url: str = ""                                    # source code of the tag (for running from .py files)
    asset_url: str = ""                                  # the Windows .zip attached to the release (for the .exe)
    asset_names: list = field(default_factory=list)
    assets: list = field(default_factory=list)           # [(name, download_url)]


@dataclass
class CheckResult:
    state: str                      # "up_to_date" | "available" | "no_release"
    current: str
    latest: Optional[ReleaseInfo] = None


# ------------------------------------------------------------------------------------------------ versions
def parse_version(text: str) -> tuple:
    """'v2.1.0' -> (2, 1, 0, 1); a pre-release suffix ('-beta') sorts before the final release."""
    m = re.match(r"^\s*[vV]?(\d+(?:\.\d+)*)(.*)$", str(text or ""))
    if not m:
        return (0, 1)
    nums = [int(x) for x in m.group(1).split(".")]
    while len(nums) > 1 and nums[-1] == 0:             # 2.0 == 2.0.0
        nums.pop()
    pre = 0 if re.match(r"^[-+.]?(a|b|rc|alpha|beta|pre|dev)", m.group(2).strip(), re.I) else 1
    return tuple(nums) + (pre,)


def is_newer(latest: str, current: str) -> bool:
    a, b = list(parse_version(latest)), list(parse_version(current))
    n = max(len(a), len(b))
    a = a[:-1] + [0] * (n - len(a)) + a[-1:]           # pad the numeric part, keep the pre-release flag last
    b = b[:-1] + [0] * (n - len(b)) + b[-1:]
    return a > b


def installed_version(app_dir: Path, code_version: str) -> str:
    """The newer of the version written in the code and the last release this updater installed.
    (So an update still counts as installed even if the maintainer forgot to bump the version in the code.)
    ``code_version`` must be the *engine* version: that is the number the GitHub releases are tagged with."""
    best = code_version
    try:
        rec = json.loads((app_dir / INSTALLED_FILE).read_text(encoding="utf-8"))
        v = str(rec.get("version", ""))
        if v and is_newer(v, best):
            best = v
    except (OSError, ValueError, AttributeError):
        pass
    return best


# ------------------------------------------------------------------------------------------------ network
def _ssl_context() -> ssl.SSLContext:
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


def _check_url(url: str) -> None:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme.lower() != "https":
        raise UpdateError("Refusing to use a non-HTTPS address.")
    if (parts.hostname or "").lower() not in ALLOWED_HOSTS:
        raise UpdateError("The update points outside GitHub; refusing to continue.")


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    """Follows GitHub's redirects (to codeload / the release CDN) but never to anything that isn't GitHub over HTTPS."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _check_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open(url: str, user_agent: str, timeout: int, accept: str = "application/vnd.github+json"):
    _check_url(url)
    req = urllib.request.Request(url, headers={"User-Agent": user_agent, "Accept": accept,
                                               "X-GitHub-Api-Version": "2022-11-28"})
    opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=_ssl_context()), _SafeRedirect)
    try:
        return opener.open(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        if e.code in (403, 429):
            raise UpdateError("GitHub is rate-limiting update checks right now. Try again in a few minutes.") from e
        if e.code == 404:
            raise UpdateError("GitHub doesn't have that page (404).") from e
        raise UpdateError(f"GitHub answered with an error ({e.code}).") from e
    except UpdateError:
        raise
    except (urllib.error.URLError, OSError, ssl.SSLError) as e:
        raise UpdateError("Couldn't reach GitHub. Check your internet connection.") from e


def _get(url: str, user_agent: str, timeout: int, accept: str = "application/vnd.github+json") -> bytes:
    with _open(url, user_agent, timeout, accept) as resp:
        return resp.read(3_000_000)


def _strip_html(text: str) -> str:
    text = re.sub(r"(?i)<br\s*/?>|</p>|</li>|</h\d>", "\n", text or "")
    text = re.sub(r"(?i)<li[^>]*>", "\u2022 ", text)
    text = html.unescape(re.sub(r"<[^>]+>", "", text))
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _make_info(tag: str, name: str = "", notes: str = "", page: str = "", assets: Optional[list] = None) -> ReleaseInfo:
    tag = tag.strip()
    q = urllib.parse.quote(tag, safe="")
    assets = assets or []
    return ReleaseInfo(
        tag=tag, version=tag.lstrip("vV"), name=name or tag, notes=notes or "",
        page=page or f"{RELEASES_PAGE}/tag/{q}",
        zip_url=f"https://github.com/{REPO}/archive/refs/tags/{q}.zip",     # plain download: no API, no rate limit
        asset_url=pick_asset(assets) or "", asset_names=[n for n, _ in assets], assets=assets)


def _from_api(user_agent: str, timeout: int) -> list:
    data = json.loads(_get(API_RELEASES, user_agent, timeout).decode("utf-8"))
    out = []
    for r in data if isinstance(data, list) else [data]:
        if not isinstance(r, dict) or r.get("draft") or r.get("prerelease") or not str(r.get("tag_name") or "").strip():
            continue
        assets = [(str(a.get("name", "")), str(a.get("browser_download_url", ""))) for a in r.get("assets") or []
                  if a.get("browser_download_url")]
        out.append(_make_info(str(r["tag_name"]), str(r.get("name") or ""), str(r.get("body") or ""),
                              str(r.get("html_url") or ""), assets))
    return out


def _from_atom(url: str, user_agent: str, timeout: int) -> list:
    """GitHub's public release/tag feed: works without the API (so no rate limit) for any public repository."""
    root = ET.fromstring(_get(url, user_agent, timeout, "application/atom+xml"))
    ns = {"a": "http://www.w3.org/2005/Atom"}
    out = []
    for e in root.findall("a:entry", ns):
        link = e.find("a:link", ns)
        href = link.get("href", "") if link is not None else ""
        m = re.search(r"/releases/tag/([^/?#]+)$", href)
        tag = urllib.parse.unquote(m.group(1)) if m else (e.findtext("a:title", "", ns) or "").strip()
        if not tag or parse_version(tag) == (0, 1):
            continue
        out.append(_make_info(tag, (e.findtext("a:title", "", ns) or "").strip(),
                              _strip_html(e.findtext("a:content", "", ns) or ""), href))
    return out


def _newest(infos: list) -> Optional[ReleaseInfo]:
    infos = [i for i in infos if parse_version(i.tag)[-1] == 1 and parse_version(i.tag) != (0, 1)]   # finals only
    if not infos:
        return None
    return functools.reduce(lambda a, b: b if is_newer(b.tag, a.tag) else a, infos)


def latest_release(user_agent: str = "yt-chrono-archive", timeout: int = 12) -> Optional[ReleaseInfo]:
    """Newest published release (highest version, not just the most recently created one), or None if there is none.
    API first (it carries the attached files); if that fails for any reason, the public feeds."""
    first_error: Optional[UpdateError] = None
    answered = False                                     # at least one source replied (even if it listed no release)
    for fetch in (lambda: _from_api(user_agent, timeout), lambda: _from_atom(ATOM_RELEASES, user_agent, timeout),
                  lambda: _from_atom(ATOM_TAGS, user_agent, timeout)):
        try:
            best = _newest(fetch())
        except UpdateError as e:
            first_error = first_error or e
            continue
        except (ValueError, ET.ParseError):
            first_error = first_error or UpdateError("GitHub sent an answer that couldn't be read.")
            continue
        answered = True
        if best:
            return best
    if not answered and first_error is not None:
        raise first_error
    return None


def check_for_update(current_version: str, user_agent: str = "yt-chrono-archive", timeout: int = 12) -> CheckResult:
    """Ask GitHub for the newest release and compare it with ``current_version`` (the engine version)."""
    info = latest_release(user_agent, timeout)
    if info is None:
        return CheckResult("no_release", current_version)
    state = "available" if is_newer(info.tag, current_version) else "up_to_date"
    return CheckResult(state, current_version, info)


# ------------------------------------------------------------------------------------------------ assets (.exe)
def pick_asset(assets: list) -> Optional[str]:
    """Choose the Windows .zip from a release's attached files [(name, url)]; GitHub's own source archives don't count."""
    best, best_score = None, 0
    for name, url in assets:
        n = name.lower()
        if not n.endswith(".zip") or "source" in n or "macos" in n or "darwin" in n:
            continue
        score = 1 + (3 if "win" in n else 0) + (1 if any(k in n for k in ("standalone", "portable", "exe")) else 0)
        if score > best_score:
            best, best_score = url, score
    return best


def resolve_assets(release: ReleaseInfo, user_agent: str = "yt-chrono-archive") -> str:
    """The Windows .zip of ``release``. When the release came from the public feed (no file list), read the
    release's file list from its public page instead of the API."""
    if release.asset_url:
        return release.asset_url
    q = urllib.parse.quote(release.tag, safe="")
    page = _get(f"https://github.com/{REPO}/releases/expanded_assets/{q}", user_agent, 15, "text/html").decode("utf-8", "replace")
    assets = []
    for href in re.findall(r'href="(/' + re.escape(REPO) + r'/releases/download/[^"]+)"', page):
        href = html.unescape(href)
        assets.append((urllib.parse.unquote(href.rsplit("/", 1)[-1]), "https://github.com" + href))
    release.assets, release.asset_names = assets, [n for n, _ in assets]
    release.asset_url = pick_asset(assets) or ""
    return release.asset_url


# ------------------------------------------------------------------------------------------------ install
def is_protected(rel: str) -> bool:
    parts = rel.replace("\\", "/").strip("/").split("/")
    for pat in PROTECTED:
        if fnmatch.fnmatch(parts[0], pat) or fnmatch.fnmatch(parts[-1], pat):
            return True
    return False


def _download(url: str, dest: Path, user_agent: str, progress: Optional[Callable[[float], None]]) -> None:
    _check_url(url)
    with _open(url, user_agent, 60, accept="application/octet-stream") as resp:
        total = int(resp.headers.get("Content-Length") or 0)
        if total > MAX_DOWNLOAD:
            raise UpdateError("The release download is unexpectedly large; refusing to continue.")
        got = 0
        with open(dest, "wb") as f:
            while True:
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                got += len(chunk)
                if got > MAX_DOWNLOAD:
                    raise UpdateError("The release download is unexpectedly large; refusing to continue.")
                f.write(chunk)
                if progress and total:
                    progress(min(0.9, got / total * 0.9))


def _extract(zip_path: Path, dest: Path) -> Path:
    """Extract safely and return the folder that holds the project (GitHub wraps it in one top-level folder)."""
    root = dest.resolve()
    try:
        with zipfile.ZipFile(zip_path) as z:
            for m in z.infolist():
                target = (dest / m.filename).resolve()
                if root != target and root not in target.parents:
                    raise UpdateError("The download contains an unsafe path; refusing to continue.")
            z.extractall(dest)
    except zipfile.BadZipFile as e:
        raise UpdateError("The downloaded file is not a valid zip.") from e
    entries = [p for p in dest.iterdir()]
    base = entries[0] if len(entries) == 1 and entries[0].is_dir() else dest
    if (base / "repo" / REQUIRED_FILES[0]).exists() and not (base / REQUIRED_FILES[0]).exists():
        base = base / "repo"
    return base


def _validate(src: Path) -> None:
    for name in REQUIRED_FILES:
        f = src / name
        if not f.is_file():
            raise UpdateError(f"The release is missing {name}; nothing was changed.")
        try:
            compile(f.read_bytes(), str(f), "exec")          # syntax check only; never executes the file
        except (SyntaxError, ValueError) as e:
            raise UpdateError(f"{name} in the release doesn't compile; nothing was changed.") from e


def _find_exe(src: Path) -> Path:
    """The program inside a downloaded Windows package: the shallowest .exe, preferring the app's own name."""
    exes = sorted((p for p in src.rglob("*.exe") if p.is_file()), key=lambda p: (len(p.relative_to(src).parts), -p.stat().st_size))
    if not exes:
        raise UpdateError("The release's Windows package contains no program (.exe); nothing was changed.")
    for p in exes:
        if "chrono" in p.name.lower():
            return p
    return exes[0]


def _validate_exe(exe: Path) -> None:
    try:
        with open(exe, "rb") as f:
            magic = f.read(2)
    except OSError as e:
        raise UpdateError("The downloaded program couldn't be read; nothing was changed.") from e
    if magic != b"MZ" or exe.stat().st_size < 1_000_000:
        raise UpdateError("The downloaded program doesn't look like a valid Windows program; nothing was changed.")


def _plan(src: Path) -> list:
    files = []
    for p in sorted(src.rglob("*")):
        if p.is_file() and not p.is_symlink():
            rel = p.relative_to(src).as_posix()
            if not is_protected(rel):
                files.append(rel)
    return files


def _install(app_dir: Path, src: Path, files: list, exe_map: dict, stamp: str,
             progress: Optional[Callable[[float], None]]) -> Path:
    """Copy ``files`` into ``app_dir`` (each replaced file backed up first) and put the new program in place for every
    ``{relative path in src: destination}`` in ``exe_map``. Any failure restores everything already replaced."""
    backup = app_dir / BACKUP_DIR / stamp
    done: list = []                                      # (kind, path, flag)
    total = max(1, len(files) + len(exe_map))
    try:
        for i, rel in enumerate(files):
            dst = app_dir / rel
            existed = dst.exists()
            if existed:
                (backup / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(dst, backup / rel)
            dst.parent.mkdir(parents=True, exist_ok=True)
            part = dst.with_name(dst.name + ".updating")
            shutil.copy2(src / rel, part)
            os.replace(part, dst)
            done.append(("file", rel, existed))
            if progress:
                progress(0.92 + 0.07 * (i + 1) / total)
        for rel, dst in exe_map.items():
            old = dst.with_name(dst.name + ".old")
            try:
                old.unlink()
            except OSError:
                pass
            moved = dst.exists()
            if moved:                                    # a running .exe can be renamed, just not overwritten
                os.replace(dst, old)
            done.append(("exe", dst, moved))
            shutil.copy2(src / rel, dst)
            if progress:
                progress(0.99)
    except Exception as e:                               # roll back everything we already replaced
        for kind, a, flag in reversed(done):
            try:
                if kind == "file":
                    if flag:
                        shutil.copy2(backup / a, app_dir / a)
                    else:
                        (app_dir / a).unlink()
                else:
                    if a.exists():
                        a.unlink()
                    if flag:
                        os.replace(a.with_name(a.name + ".old"), a)
            except OSError:
                pass
        raise UpdateError(f"Update failed and was rolled back ({e.__class__.__name__}). Nothing was lost.") from e
    return backup


def apply_update(app_dir: Path, release: ReleaseInfo, user_agent: str = "yt-chrono-archive",
                 progress: Optional[Callable[[float], None]] = None, frozen: bool = False,
                 exe_path: Optional[Path] = None) -> dict:
    """Download ``release`` and install it into ``app_dir``. Returns a summary. Raises UpdateError on failure.
    ``frozen=True`` (running as the packaged .exe) installs the release's Windows package instead of its source."""
    app_dir = Path(app_dir).resolve()
    if frozen:
        url = resolve_assets(release, user_agent)
        if not url:
            raise UpdateError("This release has no Windows download attached, so it can't be installed from inside the "
                              "program. Download it from the release page instead.")
    else:
        url = release.zip_url
        if not url:
            raise UpdateError("This release has no downloadable package.")
    with tempfile.TemporaryDirectory(prefix="ytchrono_update_") as tmp:
        tmp_dir = Path(tmp)
        zpath = tmp_dir / "release.zip"
        _download(url, zpath, user_agent, progress)
        if progress:
            progress(0.92)
        src = _extract(zpath, tmp_dir / "x")
        exe_map: dict = {}
        if frozen:
            new_exe = _find_exe(src)
            _validate_exe(new_exe)
            exe_map = {new_exe.relative_to(src).as_posix(): Path(exe_path or sys.executable).resolve()}
        else:
            _validate(src)
        files = [f for f in _plan(src) if f not in exe_map and not (frozen and f.lower().endswith(".exe"))]
        stamp = time.strftime("%Y%m%d-%H%M%S")
        backup = _install(app_dir, src, files, exe_map, stamp, progress)
        (app_dir / INSTALLED_FILE).write_text(
            json.dumps({"version": release.version, "tag": release.tag, "installed_at": stamp}, indent=2) + "\n",
            encoding="utf-8")
        _prune_backups(app_dir / BACKUP_DIR)
    if progress:
        progress(1.0)
    return {"version": release.version, "files": len(files) + len(exe_map), "backup": str(backup)}


def _prune_backups(root: Path) -> None:
    try:
        old = sorted(p for p in root.iterdir() if p.is_dir())[:-MAX_BACKUPS]
        for p in old:
            shutil.rmtree(p, ignore_errors=True)
    except OSError:
        pass


def cleanup_old_exe(exe_path: Optional[Path] = None) -> None:
    """Remove the ``*.exe.old`` left behind by the last self-update (call once at start-up)."""
    try:
        exe = Path(exe_path or sys.executable)
        exe.with_name(exe.name + ".old").unlink()
    except OSError:
        pass


def restart_app() -> None:
    """Start a fresh copy of the app (the caller then quits this one)."""
    import subprocess
    frozen = getattr(sys, "frozen", False)
    args = [sys.executable] + ([] if frozen else [str(Path(sys.argv[0]).resolve())] + sys.argv[1:])
    env = os.environ.copy()
    if frozen:                                           # make the new one-file exe unpack itself afresh
        env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
        env.pop("_MEIPASS2", None)
    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = 0x00000008 | 0x00000200      # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    subprocess.Popen(args, close_fds=True, env=env, **kwargs)
