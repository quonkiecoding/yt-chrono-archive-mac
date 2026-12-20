# PyInstaller spec for the macOS app.  Run from the project root ON A MAC (or a macOS CI runner):
#     pyinstaller build/yt_chrono_archive_mac.spec --noconfirm --distpath dist --workpath build/work
# PyInstaller cannot cross-compile, so this file does nothing useful on Windows.
from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files, collect_submodules, copy_metadata

ROOT = Path(SPECPATH).parent
ICON = ROOT / "build" / "work" / "app_icon.icns"          # made by build/build_mac.sh
APP_NAME = "YT Chrono Archive"

datas = [(str(ROOT / "assets"), "assets")]
# The Google API client ships its API descriptions as data files; without them it cannot build the YouTube client.
datas += collect_data_files("googleapiclient", includes=["discovery_cache/documents/*.json"])
datas += collect_data_files("certifi")
datas += collect_data_files("google_auth_oauthlib")
# The engine's doctor and the GUI read installed-package versions (importlib.metadata); that needs the .dist-info folders.
for _pkg in ("google-api-python-client", "google-auth", "google-auth-oauthlib", "google-auth-httplib2"):
    datas += copy_metadata(_pkg)

hiddenimports = (["yt_chrono_archive", "yt_chrono_updater", "photo_toolkit",
                  "google_auth_httplib2", "google_auth_oauthlib.flow"]
                 + collect_submodules("googleapiclient")
                 + collect_submodules("google.auth"))

# The GUI uses QtCore, QtGui and QtWidgets only. Leaving WebEngine and friends out saves several hundred MB.
excludes = ["PySide6.QtWebEngineCore", "PySide6.QtWebEngineWidgets", "PySide6.QtWebEngineQuick", "PySide6.QtPdf",
            "PySide6.QtPdfWidgets", "PySide6.QtQuick", "PySide6.QtQml", "PySide6.QtMultimedia", "PySide6.Qt3DCore",
            "PySide6.QtCharts", "PySide6.QtDataVisualization", "tkinter.test", "pytest"]

a = Analysis([str(ROOT / "yt_chrono_archive_gui.py")], pathex=[str(ROOT)], datas=datas,
             hiddenimports=hiddenimports, excludes=excludes, noarchive=False)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name=APP_NAME, console=False, argv_emulation=False)
coll = COLLECT(exe, a.binaries, a.datas, name=APP_NAME)
app = BUNDLE(coll, name=APP_NAME + ".app", icon=str(ICON) if ICON.exists() else None,
             bundle_identifier="io.github.yt-chrono-archive",
             info_plist={"CFBundleName": APP_NAME, "CFBundleDisplayName": APP_NAME,
                         "CFBundleShortVersionString": "2.0.0", "NSHighResolutionCapable": True,
                         "LSMinimumSystemVersion": "12.0"})
