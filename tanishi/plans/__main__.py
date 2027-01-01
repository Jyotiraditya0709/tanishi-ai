"""`python -m tanishi.plans` is `tanishi.plans.cli.main`."""
import sys

from tanishi.plans.cli import main

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
