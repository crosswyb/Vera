"""Frozen desktop entry; does not import capture or LiveKit runtimes."""

import sys


_PDF_WORKER_ARG = "--vera-pdf-worker-v1"


if __name__ == "__main__":
    if sys.argv[1:] == [_PDF_WORKER_ARG]:
        from live.reference_pdf_worker import WORKER_ARG, worker_main

        if WORKER_ARG != _PDF_WORKER_ARG:
            raise RuntimeError("PDF worker argument mismatch")
        raise SystemExit(worker_main())

    from live.workbench_cli import main

    main()
