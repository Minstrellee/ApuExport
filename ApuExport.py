#!/usr/bin/env python
import multiprocessing
import sys

from MSStaff import CStaff
from MSLogging import CLoggingError, logError


def main(argv=None):

    try:
        return CStaff(sys.argv[1:] if argv is None else argv).start()
    except SystemExit as error:
        return int(error.code or 0)
    except CLoggingError:
        return 1
    except Exception as error:
        logError(f"<ApuExport> {error}")
        return 1


if __name__ == "__main__":
    multiprocessing.freeze_support()
    raise SystemExit(main())

