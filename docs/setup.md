# One-time setup

Free, about 10 minutes. You only do this once.

> **Using the desktop app (or the .exe)?** You don't need to follow these steps by hand. The first time it starts it opens
> a guided setup by itself: a button for every Google page you need, a drop zone for the `client_secret` file (it also
> finds the file in your Downloads folder, or takes pasted text), and the sign-in. Every step is checked live.
> Reopen it from **Setup → Guided setup** or **Settings → Replay welcome tour**.

1. Install dependencies: `pip install -r requirements.txt`
2. Create a free Google Cloud project: <https://console.cloud.google.com/>
3. Enable the YouTube Data API: <https://console.cloud.google.com/apis/library/youtube.googleapis.com> → **Enable**
4. **OAuth consent screen:** choose **External**, add an app name and your email, and add yourself under **Test users**.
5. **Credentials → Create Credentials → OAuth client ID → Desktop app.** Download the JSON and save it as
   `secrets/client_secret.json`.
6. Run `python yt_chrono_archive.py doctor`. It checks everything and tells you what is missing.

Google shows an "app isn't verified" warning for your own private project: click **Advanced → Go to (app name)**.
`apply` asks once for the **write** permission; dry runs only ever use the read-only one.

## Troubleshooting

- **Sign-in stops working after about a week.** Google expires sign-ins of apps left in *Testing* status after
  7 days. Run `python yt_chrono_archive.py auth` again.
- **`400 manualSortRequired`.** Open the playlist on youtube.com, use the sort dropdown and choose **Manual**.
  The API can't change this setting. Plain appends at the end don't need it.
- **Quota exceeded.** The daily limit is 10,000 units (about 200 writes) and resets at midnight Pacific Time. Run
  `apply` again later; it continues where it stopped.
- **A leaked credential.** Revoke the app at <https://myaccount.google.com/permissions> and create a new client secret.

## Standalone .exe (no Python needed to run it)

Double-click `build\build_exe.bat` (Python 3.10+ is needed on the building PC only). It creates
`build\output\YT Chrono Archive.exe`, which contains Python and every library, and tests itself with Python hidden
before it finishes. Run `build\verify_exe.bat` any time to re-test an exe. Details: `build\README.md`.
