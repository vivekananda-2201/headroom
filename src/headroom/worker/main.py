"""LiveKit Worker entrypoint for unified headroom-voice (agent_name=headroom-voice, :8085)."""

from __future__ import annotations

import logging
import os

from headroom.worker.session import handle_job

log = logging.getLogger("headroom.worker.main")


def main() -> None:
    from livekit.agents import WorkerOptions, cli

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    opts = WorkerOptions(
        entrypoint_fnc=handle_job,
        agent_name=os.getenv("HEADROOM_AGENT_NAME", "headroom-voice"),
        port=int(os.getenv("HEADROOM_WORKER_PORT", "8085")),
        ws_url=os.getenv("LIVEKIT_URL", "ws://127.0.0.1:7880"),
        api_key=os.environ["LIVEKIT_API_KEY"],
        api_secret=os.environ["LIVEKIT_API_SECRET"],
        num_idle_processes=int(os.getenv("HEADROOM_NUM_IDLE_PROCESSES", "2")),
        load_threshold=float(os.getenv("HEADROOM_LOAD_THRESHOLD", "0.95")),
    )
    cli.run_app(opts)


if __name__ == "__main__":
    main()
