# Security

## Your credentials

- `secrets/client_secret.json` and `secrets/token_*.json` give access to your YouTube account. Never share, upload
  or commit them. They are listed in `.gitignore`.
- If you exposed them, revoke the app at <https://myaccount.google.com/permissions> and create a new client secret in
  Google Cloud Console.
- Logs redact tokens, client secrets and API keys automatically, but review a log before posting it publicly.

## Reporting a vulnerability

Please **don't open a public issue** for a security problem. Use GitHub's private reporting:
**Security → Report a vulnerability** on <https://github.com/quonkiecoding/yt-chrono-archive>.
Include steps to reproduce and what you think the impact is.

Things I'd especially like to hear about: any path that writes to YouTube without an approval code, credential
leakage into logs or reports, or anything that could remove or lose a video from a playlist.
