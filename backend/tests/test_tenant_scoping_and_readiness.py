class TestCoordinatorLogTenantScoping:
    """recent_events / recent_messages must not leak across tenants."""

    async def test_recent_events_filters_by_current_tenant(self):
        """Reading recent_events from tenant A's context returns only A's events."""

        coordinator = AgentCoordinator()

        set_tenant_id("tenant-a")
        await coordinator.publish_event(AgentEvent(
            event_type=EventType.ALERT_FIRED,
            data={"svc": "a-service"},
        ))

        set_tenant_id("tenant-b")
        await coordinator.publish_event(AgentEvent(
            event_type=EventType.ALERT_FIRED,
            data={"svc": "b-service"},
        ))

        # Tenant A reads — sees only its own event
        set_tenant_id("tenant-a")
        a_events = coordinator.recent_events()
        assert len(a_events) == 1
        assert a_events[0].data["svc"] == "a-service"
        assert a_events[0].tenant_id == "tenant-a"

        # Tenant B reads — sees only its own event
        set_tenant_id("tenant-b")
        b_events = coordinator.recent_events()
        assert len(b_events) == 1
        assert b_events[0].data["svc"] == "b-service"
        assert b_events[0].tenant_id == "tenant-b"

    async def test_recent_events_explicit_tenant_override(self):
        """Passing tenant_id explicitly overrides the ContextVar."""

        coordinator = AgentCoordinator()

        set_tenant_id("tenant-a")
        await coordinator.publish_event(AgentEvent(
            event_type=EventType.ALERT_FIRED,
            data={},
        ))

        # Read tenant A's events from tenant B's context via explicit override
        set_tenant_id("tenant-b")
        events = coordinator.recent_events(tenant_id="tenant-a")
        assert len(events) == 1
        assert events[0].tenant_id == "tenant-a"

    async def test_send_auto_fills_message_tenant_id(self):
        """AgentMessage.tenant_id is auto-filled from ContextVar on send()."""

        coordinator = AgentCoordinator()

        async def handler(msg: AgentMessage) -> dict:
            return {"ok": True}

        coordinator.register_handler("target-agent", handler)

        set_tenant_id("send-tenant")
        msg = AgentMessage(
            from_agent="caller",
            to_agent="target-agent",
            query="ping",
        )
        assert msg.tenant_id == ""

        await coordinator.send(msg)
        assert msg.tenant_id == "send-tenant"

    async def test_recent_messages_filters_by_current_tenant(self):
        """recent_messages returns only the current tenant's messages."""

        coordinator = AgentCoordinator()

        async def handler(msg: AgentMessage) -> dict:
            return {}

        coordinator.register_handler("target-agent", handler)

        set_tenant_id("tenant-a")
        await coordinator.send(AgentMessage(
            from_agent="caller",
            to_agent="target-agent",
            query="a-query",
        ))

        set_tenant_id("tenant-b")
        await coordinator.send(AgentMessage(
            from_agent="caller",
            to_agent="target-agent",
            query="b-query",
        ))

        set_tenant_id("tenant-a")
        a_msgs = coordinator.recent_messages()
        assert len(a_msgs) == 1
        assert a_msgs[0].query == "a-query"
        assert a_msgs[0].tenant_id == "tenant-a"

        set_tenant_id("tenant-b")
        b_msgs = coordinator.recent_messages()
        assert len(b_msgs) == 1
        assert b_msgs[0].query == "b-query"
        assert b_msgs[0].tenant_id == "tenant-b"


