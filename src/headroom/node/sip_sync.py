"""Isolated LiveKit SIP trunk and dispatch rule manager (touches ONLY headroom-* objects)."""

from __future__ import annotations

import logging
from typing import Any

log = logging.getLogger("headroom.node.sip_sync")

INBOUND_TRUNK_NAME = "headroom-inbound-sip"
INBOUND_RULE_NAME = "headroom-dispatch-inbound"
OUTBOUND_TRUNK_NAME = "headroom-outbound-sip"


def _expand_slot_numbers(slots: list[str]) -> list[str]:
    expanded: list[str] = []
    seen: set[str] = set()
    for raw in slots:
        bare = str(raw).strip().lstrip("+")
        if not bare:
            continue
        for candidate in (bare, f"+{bare}"):
            if candidate not in seen:
                seen.add(candidate)
                expanded.append(candidate)
    return expanded


class HeadroomSipManager:
    """Safely creates/updates ONLY headroom-* LiveKit trunks and dispatch rules."""

    def __init__(self, lk_api: Any) -> None:
        self._lk = lk_api

    async def sync(
        self,
        *,
        routing_slots: list[str],
        outbound_numbers: list[str],
        agent_name: str = "headroom-voice",
        outbound_address: str = "",
        outbound_username: str = "",
        outbound_password: str = "",
    ) -> dict[str, Any]:
        slot_patterns = _expand_slot_numbers(routing_slots)
        inbound_id = await self._ensure_inbound_trunk(slot_patterns)
        rule_id = await self._ensure_dispatch_rule(inbound_id, agent_name=agent_name)
        outbound_id = ""
        if outbound_address and outbound_numbers:
            outbound_id = await self._ensure_outbound_trunk(
                numbers=outbound_numbers,
                address=outbound_address,
                username=outbound_username,
                password=outbound_password,
            )
        return {
            "inbound_trunk_id": inbound_id,
            "dispatch_rule_id": rule_id,
            "outbound_trunk_id": outbound_id,
            "routing_slot_count": len(routing_slots),
            "outbound_number_count": len(outbound_numbers),
        }

    async def _ensure_inbound_trunk(self, numbers: list[str]) -> str:
        from livekit import api

        existing_list = await self._lk.sip.list_inbound_trunk(api.ListSIPInboundTrunkRequest())
        match = next((t for t in existing_list.items if t.name == INBOUND_TRUNK_NAME), None)
        if match is not None:
            if set(match.numbers) != set(numbers):
                info = api.SIPInboundTrunkInfo(
                    sip_trunk_id=match.sip_trunk_id,
                    name=INBOUND_TRUNK_NAME,
                    numbers=numbers,
                    krisp_enabled=False,
                )
                await self._lk.sip.update_inbound_trunk(match.sip_trunk_id, info)
            return str(match.sip_trunk_id)

        req = api.CreateSIPInboundTrunkRequest(
            trunk=api.SIPInboundTrunkInfo(
                name=INBOUND_TRUNK_NAME,
                numbers=numbers,
                krisp_enabled=False,
            )
        )
        created = await self._lk.sip.create_inbound_trunk(req)
        log.info("Created %s (%s) with %d slot entries", INBOUND_TRUNK_NAME, created.sip_trunk_id, len(numbers))
        return str(created.sip_trunk_id)

    async def _ensure_dispatch_rule(self, inbound_trunk_id: str, *, agent_name: str) -> str:
        from livekit import api

        existing_rules = await self._lk.sip.list_dispatch_rule(api.ListSIPDispatchRuleRequest())
        match = next((r for r in existing_rules.items if r.name == INBOUND_RULE_NAME), None)
        rule_spec = api.SIPDispatchRule(
            dispatch_rule_individual=api.SIPDispatchRuleIndividual(room_prefix="hrc-in-")
        )
        room_cfg = api.RoomConfiguration(
            agents=[api.RoomAgentDispatch(agent_name=agent_name)]
        )
        if match is not None:
            cur_agents = [a.agent_name for a in match.room_config.agents] if match.HasField("room_config") else []
            if set(match.trunk_ids) != {inbound_trunk_id} or cur_agents != [agent_name]:
                await self._lk.sip.update_dispatch_rule(
                    match.sip_dispatch_rule_id,
                    api.SIPDispatchRuleInfo(
                        sip_dispatch_rule_id=match.sip_dispatch_rule_id,
                        name=INBOUND_RULE_NAME,
                        trunk_ids=[inbound_trunk_id],
                        rule=rule_spec,
                        room_config=room_cfg,
                    ),
                )
            return str(match.sip_dispatch_rule_id)

        created = await self._lk.sip.create_dispatch_rule(
            api.CreateSIPDispatchRuleRequest(
                name=INBOUND_RULE_NAME,
                trunk_ids=[inbound_trunk_id],
                rule=rule_spec,
                room_config=room_cfg,
            )
        )
        log.info("Created %s (%s) -> agent_name=%s", INBOUND_RULE_NAME, created.sip_dispatch_rule_id, agent_name)
        return str(created.sip_dispatch_rule_id)

    async def _ensure_outbound_trunk(
        self,
        *,
        numbers: list[str],
        address: str,
        username: str,
        password: str,
    ) -> str:
        from livekit import api

        existing_list = await self._lk.sip.list_outbound_trunk(api.ListSIPOutboundTrunkRequest())
        match = next((t for t in existing_list.items if t.name == OUTBOUND_TRUNK_NAME), None)
        info = api.SIPOutboundTrunkInfo(
            name=OUTBOUND_TRUNK_NAME,
            address=address,
            numbers=list(numbers),
            auth_username=username,
            auth_password=password,
        )
        if match is not None:
            if (
                set(match.numbers) != set(numbers)
                or match.address != address
                or match.auth_username != username
                or match.auth_password != password
            ):
                info.sip_trunk_id = match.sip_trunk_id
                await self._lk.sip.update_outbound_trunk(match.sip_trunk_id, info)
            return str(match.sip_trunk_id)

        created = await self._lk.sip.create_outbound_trunk(api.CreateSIPOutboundTrunkRequest(trunk=info))
        log.info("Created %s (%s) for %d outbound numbers", OUTBOUND_TRUNK_NAME, created.sip_trunk_id, len(numbers))
        return str(created.sip_trunk_id)
