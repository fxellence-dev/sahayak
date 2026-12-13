import os
import subprocess

import uvicorn

from .web import app


def main():
    # A sleeping Mac freezes the agent: mail checks stall and Narada drops off Slack, so messages from your phone are lost.
    # caffeinate keeps the system (not the display) awake on mains power until this process exits.
    try:
        subprocess.Popen(["caffeinate", "-i", "-s", "-w", str(os.getpid())])
    except FileNotFoundError:
        print("caffeinate not found: the computer may sleep and pause the agent", flush=True)
    # Bound to localhost only: the UI holds your mail and API keys.
    uvicorn.run(app, host="127.0.0.1", port=8765)


if __name__ == "__main__":
    main()
