    events = coordinator.recent_events()
    actions = agent.recent_actions_for_tenant()
    total = len(actions)
    successful = sum(1 for a in actions if a.status in ("executed", "approved"))
    overall = round(successful / total * 100, 1) if total > 0 else None
    for a in actions:
