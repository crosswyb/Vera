# Minutes / Obsidian UI ⇄ local backend contract test

At the integrated worktree root, run the ordinary frontend test/build first. To exercise the local Flask handlers from real React components as well, use:

    cd frontend
    VERA_TEST_PYTHON=/absolute/path/to/Vera/venv/bin/python pnpm run test:minutes-local

Use a Python environment with this repository's existing Flask/test dependencies. The opt-in suite uses a disposable synthetic SQLite database, synthetic owner, meeting, attachments, and vault under /tmp. No HTTP port, network, cloud, microphone, login keychain, real vault, or installed application is needed. Stdio transports requests to Flask's WSGI test client. Knowledge-extraction inputs/provider are fixture data. For development only, VERA_TEST_SOURCE may name a second worktree; such a run is explicitly not proof of same-code integration. A full same-commit native App check is separate.
