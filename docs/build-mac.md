# Building the Mac app

PyInstaller cannot build a Mac app on Windows: the app has to be built on macOS. You do not need a Mac, because GitHub
builds it for you on a Mac runner.

## From Windows (no Mac needed)

1. Push the project to your GitHub repository (including `.github/workflows/build-mac.yml` and the `build/` folder).
2. On GitHub open **Actions → Build macOS app → Run workflow**.
3. After a few minutes, open the finished run and download the **YT-Chrono-Archive-macOS-arm64** artifact
   (Apple Silicon: every Mac from late 2020) and/or **YT-Chrono-Archive-macOS-intel** (older Intel Macs).
   Each holds a `.zip` and a `.dmg`.

The workflow runs the offline tests, builds the app, and runs the app's own `--selftest` before it uploads anything, so a
broken build fails instead of being published.

## On a Mac

```
./build/build_mac.sh
```

## Installing and first launch

The app is ad-hoc signed, not notarised (that needs a paid Apple Developer account). The first time, right-click the
app, choose **Open**, then **Open** again. If macOS still refuses, run once:

```
xattr -dr com.apple.quarantine "/Applications/YT Chrono Archive.app"
```

## Where your files live

Settings, `secrets/` and `data/` are kept in `~/Library/Application Support/YT Chrono Archive/` (never inside the app).
The in-app updater does not replace the Mac app: its Update button opens the release page, where you download the new
build.
