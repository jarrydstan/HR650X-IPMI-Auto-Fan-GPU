"""Read-only, single-poll diagnostic using the controller's sensor and fan logic."""
import sys

from ipmi_manager import main


if __name__ == "__main__":
    sys.exit(main(diagnostic=True))
