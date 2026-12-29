# Minutes / Obsidian UI ⇄ local backend contract test

At the integrated worktree root, run the ordinary frontend test/build first. To exercise the local Flask handlers from real React components as well, use:

    cd frontend
    VERA_TEST_PYTHON=/absolute/path/to/Vera/venv/bin/python pnpm run test:minutes-local

Use a Python environment with this repository's existing Flask/test dependencies. The opt-in suite uses a disposable synthetic SQLite database, synthetic owner, meeting, attachments, and vault under /tmp. No HTTP port, network, cloud, microphone, login keychain, real vault, or installed application is needed. A private temporary directory carries JSON requests and responses for Flask's WSGI test client. The pipes carry readiness signals only. Knowledge-extraction inputs and the first draft are synthetic.

The document scenario substitutes a temporary directory for the native folder chooser. It exercises the actual vault registration and permissions, previews both writes, compares each preview byte for byte with its Markdown file, checks the preserved previous version and shared series, then closes and reopens the Flask app and SQLite store without reseeding.

For development only, `VERA_TEST_SOURCE` may name a second worktree. Use the same worktree for both client and server to verify the integrated code. Native App acceptance is separate.
