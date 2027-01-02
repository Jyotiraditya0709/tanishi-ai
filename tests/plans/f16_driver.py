"""Run tanishi.plans.cli.main in its own process over a file-backed probe: argv = probe_path, then the CLI arguments."""
import sys

import f16_fakes as fk

from tanishi.plans.cli import main

if __name__ == "__main__":
    probe = fk.Probe(sys.argv[1])
    sys.exit(main(sys.argv[2:], registry=fk.make_registry(probe)))
