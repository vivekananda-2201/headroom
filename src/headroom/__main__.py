"""Headroom CLI entrypoint and async service runner."""

import argparse
import asyncio
import logging
import os
from pathlib import Path
import ssl
from typing import Any

from aiohttp import web

from .api import create_app
from .config import Config
from .controller import FleetController
from .store import create_store

log = logging.getLogger(__name__)


def _build_ssl_context(config: Config) -> ssl.SSLContext | None:
    tls = config.server.tls
    if not tls.cert_file or not tls.key_file:
        return None
    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ctx.load_cert_chain(certfile=str(tls.cert_file), keyfile=str(tls.key_file))
    return ctx


async def serve(config: Config) -> None:
    """Start HTTP Control API and single-leader controller loop."""
    store = create_store(config)
    await asyncio.to_thread(store.ensure_schema)
    locked = await asyncio.to_thread(store.try_acquire_leader)
    if not locked:
        store.close()
        raise RuntimeError("Another headroom orchestrator instance holds the leader lock")

    runtime_state: dict[str, Any] = {"running": False, "is_leader": True, "in_service": False, "ready_nodes": 0}
    controller = FleetController(config, store)
    app = create_app(config, store, controller, runtime_state)
    runner = web.AppRunner(app)
    await runner.setup()
    ssl_ctx = _build_ssl_context(config)
    site = web.TCPSite(runner, config.server.host, config.server.port, ssl_context=ssl_ctx)
    await site.start()

    try:
        await controller.restore()
        while True:
            healthy_lock = await asyncio.to_thread(store.keepalive_leader)
            if not healthy_lock:
                runtime_state.update(running=False, is_leader=False)
                raise RuntimeError("Lost advisory leader lock")
            try:
                live = await controller.tick()
                runtime_state.update(running=True, is_leader=True, **live)
            except Exception:
                runtime_state.update(running=False)
                log.exception("Headroom controller tick failed")
            await controller.wait_next_tick(config.server.tick_seconds)
    finally:
        await controller.shutdown()
        await controller.nodes.close()
        await runner.cleanup()
        await asyncio.to_thread(store.close)


def main() -> None:
    parser = argparse.ArgumentParser(prog="headroom", description="Elastic voice fleet and slot orchestrator")
    parser.add_argument(
        "--config",
        type=Path,
        default=Path(os.getenv("HEADROOM_CONFIG", "config.yaml")),
        help="Path to headroom YAML configuration",
    )
    parser.add_argument(
        "--validate",
        action="store_true",
        help="Validate configuration and exit without starting the server",
    )
    parser.add_argument(
        "--init-db",
        action="store_true",
        help="Initialize database schema and sync configured nodes, then exit",
    )
    args = parser.parse_args()

    config = Config.read(args.config)
    if args.validate:
        print(f"Configuration valid. {len(config.nodes)} node(s) configured.")
        return
    if args.init_db:
        store = create_store(config)
        try:
            store.ensure_schema()
        finally:
            store.close()
        print(f"Initialized {config.store.backend} schema successfully.")
        return

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        asyncio.run(serve(config))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
