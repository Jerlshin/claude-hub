"""Keep version checks and the hot launcher path independent of the router stack."""

import sys


def main():
    if sys.argv[1:] in (["-V"], ["--version"]):
        from . import __version__

        print(f"claude-hub {__version__}")
        return 0
    if sys.argv[1:2] in (["launch"], ["exec"]):
        from .launcher import main as launch

        return launch(sys.argv[2:])
    from .cli import main as cli

    return cli()
