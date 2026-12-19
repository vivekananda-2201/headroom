"""Headroom CLI entrypoint and unified async service runner."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
from pathlib import Path
import ssl
import sys
from typing import Any

from aiohttp import web

from .ai import AiService
from .api import create_app
from .calls import CallOrchestrator
from .config import Config
from .controller import FleetController
from .log_stream import LogRingBufferHandler
from .pacing import GlobalPacer
from .platform_store import PlatformStore
from .policy import RuntimePolicyManager
from .recordings import RecordingStore
from .security import generate_app_credentials, normalize_e164
from .store import create_store
from .webhooks import WebhookDispatcher

log = logging.getLogger(__name__)


def _build_ssl_context(config: Config) -> ssl.SSLContext | None:
    tls = config.server.tls
    if not tls.cert_file or not tls.key_file:
        return None
    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ctx.load_cert_chain(certfile=str(tls.cert_file), keyfile=str(tls.key_file))
    return ctx


async def serve(config: Config) -> None:
    """Start single-worker HTTP Control + Unified Voice/AI API and fleet controller loop."""
    store = create_store(config)
    await asyncio.to_thread(
        store.ensure_schema,
        slot_start=config.platform.routing_slot_start,
        slot_count=config.platform.routing_slot_count,
    )
    locked = await asyncio.to_thread(store.try_acquire_leader)
    if not locked:
        store.close()
        raise RuntimeError("Another headroom orchestrator instance holds the leader lock")

    runtime_state: dict[str, Any] = {"running": False, "is_leader": True, "in_service": False, "ready_nodes": 0}
    log_handler = LogRingBufferHandler()
    log_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logging.getLogger().addHandler(log_handler)

    policy_manager = RuntimePolicyManager(config, store)
    await asyncio.to_thread(policy_manager.refresh)
    controller = FleetController(config, store, policy_manager=policy_manager)

    platform_services: dict[str, Any] | None = None
    webhooks: WebhookDispatcher | None = None
    ai_service: AiService | None = None
    calls: CallOrchestrator | None = None
    if config.platform.enabled:
        pstore = PlatformStore(store)
        pacer = GlobalPacer(
            max_cps=policy_manager.current.pacing.vobiz_max_cps,
            max_concurrent=policy_manager.current.pacing.vobiz_max_concurrent_calls,
        )
        policy_manager.attach_pacer(pacer)
        webhooks = WebhookDispatcher(
            pstore,
            webhook_timeout_seconds=config.platform.webhook_timeout_seconds,
            inbound_context_timeout_seconds=config.platform.inbound_context_timeout_seconds,
        )
        recordings = RecordingStore(config.platform)
        ai_service = AiService(config.ai, config.pricing, pstore)
        calls = CallOrchestrator(
            config, pstore, controller, pacer, webhooks, recordings, policy_manager=policy_manager
        )
        platform_services = {
            "pstore": pstore,
            "calls": calls,
            "webhooks": webhooks,
            "recordings": recordings,
            "ai_service": ai_service,
            "policy_manager": policy_manager,
            "log_handler": log_handler,
        }

    app = create_app(config, store, controller, runtime_state, platform_services=platform_services)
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
                if calls is not None:
                    await calls.reconcile_background()
                runtime_state.update(running=True, is_leader=True, **live)
            except Exception:
                runtime_state.update(running=False)
                log.exception("Headroom controller tick failed")
            await controller.wait_next_tick(config.server.tick_seconds)
    finally:
        await controller.shutdown()
        if webhooks is not None:
            await webhooks.close()
        if ai_service is not None:
            await ai_service.close()
        await controller.nodes.close()
        await runner.cleanup()
        logging.getLogger().removeHandler(log_handler)
        await asyncio.to_thread(store.close)


def _run_app_admin(config: Config, args: argparse.Namespace) -> None:
    store = create_store(config)
    store.ensure_schema(
        slot_start=config.platform.routing_slot_start,
        slot_count=config.platform.routing_slot_count,
    )
    pstore = PlatformStore(store)
    try:
        if args.admin_cmd == "create-app":
            api_key, prefix, key_hash, wh_secret = generate_app_credentials(args.app_id)
            row = pstore.upsert_app(
                app_id=args.app_id,
                name=args.name or args.app_id,
                api_key_prefix=prefix,
                api_key_hash=key_hash,
                webhook_secret=wh_secret,
                allowed_webhook_hosts=list(args.allow_host or []),
                default_complete_url=args.complete_url or "",
                rate_limit_cps=args.cps,
                max_concurrent_calls=args.max_concurrent,
                trai_enforce=not args.no_trai,
            )
            print(json.dumps({"app": row, "api_key": api_key, "webhook_secret": wh_secret}, indent=2))
        elif args.admin_cmd == "upsert-number":
            e164 = normalize_e164(args.e164)
            row = pstore.upsert_number(
                e164=e164,
                app_id=args.app_id,
                label=args.label or "",
                direction=args.direction,
                daily_limit=args.daily_limit,
                context_webhook_url=args.context_url or "",
                vobiz_app_id=args.vobiz_app_id or "",
                active=not args.inactive,
            )
            print(json.dumps({"number": row}, indent=2))
        elif args.admin_cmd == "list-apps":
            print(json.dumps({"apps": pstore.list_apps()}, indent=2))
        elif args.admin_cmd == "list-slots":
            print(json.dumps({"slots": pstore.list_routing_slots()}, indent=2))
    finally:
        store.close()


def main() -> None:
    argv = sys.argv[1:]
    # Preserve legacy CLI invocations: `headroom --config ... [--validate|--init-db]`
    if argv and argv[0] in {"node", "worker", "app-admin"}:
        sub = argv[0]
        if sub == "node":
            from .node.server import main as node_main

            sys.argv = [sys.argv[0], *argv[1:]]
            node_main()
            return
        if sub == "worker":
            from .worker.main import main as worker_main

            sys.argv = [sys.argv[0], *argv[1:]]
            worker_main()
            return
        if sub == "app-admin":
            parser = argparse.ArgumentParser(prog="headroom app-admin")
            parser.add_argument("--config", type=Path, default=Path(os.getenv("HEADROOM_CONFIG", "config.yaml")))
            sp = parser.add_subparsers(dest="admin_cmd", required=True)
            ca = sp.add_parser("create-app")
            ca.add_argument("--app-id", required=True)
            ca.add_argument("--name", default="")
            ca.add_argument("--allow-host", action="append", default=[])
            ca.add_argument("--complete-url", default="")
            ca.add_argument("--cps", type=float, default=1.0)
            ca.add_argument("--max-concurrent", type=int, default=3)
            ca.add_argument("--no-trai", action="store_true")
            un = sp.add_parser("upsert-number")
            un.add_argument("--e164", required=True)
            un.add_argument("--app-id", required=True)
            un.add_argument("--label", default="")
            un.add_argument("--direction", default="both", choices=("inbound", "outbound", "both"))
            un.add_argument("--daily-limit", type=int, default=250)
            un.add_argument("--context-url", default="")
            un.add_argument("--vobiz-app-id", default="")
            un.add_argument("--inactive", action="store_true")
            sp.add_parser("list-apps")
            sp.add_parser("list-slots")
            args = parser.parse_args(argv[1:])
            _run_app_admin(Config.read(args.config), args)
            return

    parser = argparse.ArgumentParser(prog="headroom", description="Unified voice fleet and AI control platform")
    parser.add_argument(
        "--config",
        type=Path,
        default=Path(os.getenv("HEADROOM_CONFIG", "config.yaml")),
        help="Path to headroom YAML configuration",
    )
    parser.add_argument("--validate", action="store_true", help="Validate configuration and exit")
    parser.add_argument("--init-db", action="store_true", help="Initialize database schema and exit")
    args = parser.parse_args(argv)

    config = Config.read(args.config)
    if args.validate:
        print(f"Configuration valid. {len(config.nodes)} node(s) configured.")
        return
    if args.init_db:
        store = create_store(config)
        try:
            store.ensure_schema(
                slot_start=config.platform.routing_slot_start,
                slot_count=config.platform.routing_slot_count,
            )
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
