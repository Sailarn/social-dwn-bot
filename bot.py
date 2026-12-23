"""Entry point.

Deliberately tiny and left at the repo root: the Dockerfile runs
`python bot.py`, so the code can be reorganised underneath without touching it.
"""

from src.app import run

if __name__ == "__main__":
    run()
