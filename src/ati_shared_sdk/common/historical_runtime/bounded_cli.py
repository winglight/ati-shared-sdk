"""Fixed resource envelope for native historical replay (POSIX only)."""

import resource
import sys
from .local_cli import main


def bounded_main():
    resource.setrlimit(resource.RLIMIT_CPU, (110, 115))
    if sys.platform.startswith("linux"):
        resource.setrlimit(resource.RLIMIT_AS, (4 * 1024**3, 4 * 1024**3))
    resource.setrlimit(resource.RLIMIT_FSIZE, (16 * 1024**2, 16 * 1024**2))
    resource.setrlimit(resource.RLIMIT_NOFILE, (256, 256))
    main()


if __name__ == "__main__":
    bounded_main()
