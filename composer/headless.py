"""m00Dr without the window, for the phone. See moodr/headless.py."""

import sys

from moodr.headless import main

if __name__ == "__main__":
    sys.exit(main())
