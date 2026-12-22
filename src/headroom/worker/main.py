"""LiveKit Worker entrypoint for unified headroom-voice (agent_name=headroom-voice, :8085)."""

from __future__ import annotations

import logging
import os

from headroom.worker.session import handle_job

log = logging.getLogger("headroom.worker.main")


def prewarm(proc: object) -> None:
    """Preload Silero VAD and heavy plugin modules once per child process to avoid answer-time stalls."""
    try:
        from livekit.plugins import openai as _openai_plugin  # noqa: F401
        from livekit.plugins.openai import utils as _openai_utils  # noqa: F401
        from livekit.plugins import silero
        from livekit.plugins import smallestai as _smallest_plugin  # noqa: F401

        userdata = getattr(proc, "userdata", None)
        if isinstance(userdata, dict):
            userdata["vad"] = silero.VAD.load(
                min_silence_duration=0.30,
                min_speech_duration=0.25,
                activation_threshold=0.76,
                deactivation_threshold=0.56,
                prefix_padding_duration=0.30,
                force_cpu=True,
            )
        try:
            from livekit.plugins.hush._hush_model import _get_shared_model

            _get_shared_model()
        except Exception:
            log.debug("Hush neural denoiser prewarm skipped")
    except Exception:
        log.warning("Worker prewarm partially skipped", exc_info=True)


def main() -> None:
    from livekit.agents import WorkerOptions, cli

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    opts = WorkerOptions(
        entrypoint_fnc=handle_job,
        prewarm_fnc=prewarm,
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
