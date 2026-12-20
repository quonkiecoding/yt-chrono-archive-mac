# Contributing

Thanks for helping out. This tool touches people's YouTube playlists, so the bar for anything that writes is high.

## The one rule

**Nothing may write to YouTube without the user's explicit approval** (the approval code from a dry run). Don't add
write calls, widen OAuth scopes, or add anything like the removed `sync --auto`. Changes that touch `apply`,
the reorder engine or the approval code need tests.

## Development setup

```bash
git clone https://github.com/quonkiecoding/yt-chrono-archive.git
cd yt-chrono-archive
python -m venv venv && venv\Scripts\activate     # macOS/Linux: source venv/bin/activate
pip install -r requirements.txt pytest
python -m pytest tests
```

Tests are offline (fake YouTube API). You never need credentials to develop or run them.

## Pull requests

1. Open an issue first for anything large.
2. Keep PRs focused; add or update tests for behavior changes.
3. Make sure `python -m pytest tests` passes. CI runs it on Windows and Linux.
4. Never commit anything from `secrets/` or `data/`, or any `client_secret*.json` / `token_*.json`.
5. If you change the plan or approval-code format, say so clearly in the PR description.

## Working with Claude

The repo includes a [`CLAUDE.md`](CLAUDE.md) so [Claude Code](https://claude.com/product/claude-code) picks up the
project's commands and safety invariants automatically. Contributors are welcome to use it; you remain responsible
for what you submit, and AI-assisted changes are held to the same rule above and the same tests.

If the maintainer has enabled the optional workflow (`.github/workflows/claude.yml`), you can tag `@claude` in an
issue or pull request comment to ask for help.

## Reporting bugs

Use the issue templates. Please attach the relevant part of `data/logs/` (credentials are redacted automatically, but
check before posting) and never post your client secret or token files.
