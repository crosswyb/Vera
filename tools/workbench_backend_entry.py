"""Frozen desktop entry; does not import capture or LiveKit runtimes."""

import sys


if __name__ == "__main__":
    from live.reference_pdf_worker import WORKER_ARG, worker_main

    if sys.argv[1:] == [WORKER_ARG]:
        raise SystemExit(worker_main())

    from live.workbench_cli import main

    main()
