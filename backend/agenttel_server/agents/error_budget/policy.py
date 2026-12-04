"""Graduated deployment policy — maps budget zones to deployment rules,
evaluates exception requests, and computes downstream freeze impact."""

from __future__ import annotations

from collections.abc import Mapping

# ---------------------------------------------------------------------------
# Policy definitions per budget zone (Google SRE-inspired)
# ---------------------------------------------------------------------------

DEPLOYMENT_POLICIES: dict[str, dict[str, object]] = {
    "green": {
        "can_deploy": True,
        "requires_approval": False,
        "fixes_only": False,
        "description": "Deploy freely",
    },
    "yellow": {
        "can_deploy": True,
        "requires_approval": True,
        "fixes_only": False,
        "description": "Deploy with approval",
    },
    "orange": {
        "can_deploy": True,
        "requires_approval": True,
        "fixes_only": True,
        "description": "Bug fixes only",
    },
    "red": {
        "can_deploy": False,
        "requires_approval": True,
        "fixes_only": True,
        "description": "Deployment freeze",
    },
}


# The agent's answer to "Can I deploy?" for one service, by its zone: safe, with care, fixes only, hold, the
# nuance in the verb. Its page and its card on Home headline the service that needs care first with it (the
# insights' service_budgets carry it), and Ask Agent answers a question about deploying a service with it.
DEPLOY_HEADLINES: dict[str, str] = {
    "green": "Safe to deploy {service}",
    "yellow": "Deploy {service} with care",
    "orange": "Deploy fixes only to {service}",
    "red": "Hold deploys to {service}",
}


def deploy_headline(service: str, zone: str, *, frozen: bool = False) -> str:
    """The agent's answer to "Can I deploy?" for ``service``: "Safe to deploy checkout", "Hold deploys to
    checkout". A frozen service's is to hold deploys, whatever its zone; a zone it doesn't know, too, as
    ``get_deployment_policy`` reads one."""
    template = DEPLOY_HEADLINES["red"] if frozen else DEPLOY_HEADLINES.get(zone, DEPLOY_HEADLINES["red"])
    return template.replace("{service}", service)


def get_deployment_policy(zone: str) -> dict[str, object]:
    """Get the deployment policy for a given budget zone.

    Args:
        zone: One of "green", "yellow", "orange", "red".

    Returns:
        A dict with ``can_deploy``, ``requires_approval``,
        ``fixes_only``, and ``description`` keys.
    """
    return dict(DEPLOYMENT_POLICIES.get(zone, DEPLOYMENT_POLICIES["red"]))


def zone_recommendation(zone: str, forecast: Mapping[str, object]) -> str:
    """The deployment recommendation the agent's heuristics give a service in ``zone``: its policy, with
    its forecast when that's critical (``forecasting.service_forecast``)."""
    policy = str(get_deployment_policy(zone)["description"])
    return f"{policy}. CRITICAL: {forecast.get('summary', '')}" if forecast.get("is_critical") else policy


def evaluate_exception_request(
    zone: str,
    request_type: str,
    incident_id: str = "",
) -> dict[str, object]:
    """Evaluate whether an exception to the current deployment policy
    should be granted.

    Emergency fixes for active incidents are allowed even in the red zone.
    Feature deployments in the red zone are always denied.

    Args:
        zone: Current budget zone ("green", "yellow", "orange", "red").
        request_type: Type of deployment ("emergency_fix", "bug_fix",
            "feature", "rollback").
        incident_id: Optional incident ID that the fix addresses.

    Returns:
        A dict with ``exception_granted``, ``reason``, and
        ``conditions`` (list of strings the deployer must follow).
    """
    # Green zone: everything is allowed, no exception needed
    if zone == "green":
        return {
            "exception_granted": True,
            "reason": "Budget is healthy; no restrictions apply",
            "conditions": [],
        }

    # Rollbacks are always allowed regardless of zone
    if request_type == "rollback":
        return {
            "exception_granted": True,
            "reason": "Rollbacks are always permitted to restore reliability",
            "conditions": [
                "Rollback must target a known-good version",
                "Verify rollback resolves the reliability issue",
            ],
        }

    # Emergency fixes with an incident ID are allowed in any zone
    if request_type == "emergency_fix" and incident_id:
        conditions = [
            f"Must fix only the specific incident ({incident_id})",
            "No unrelated changes in the deployment",
            "Requires post-deploy verification within 30 minutes",
        ]
        if zone == "red":
            conditions.append(
                "Deployment must be paired with a rollback plan"
            )
        return {
            "exception_granted": True,
            "reason": (
                f"Emergency fix for active incident {incident_id} "
                f"is allowed even in {zone} zone"
            ),
            "conditions": conditions,
        }

    # Emergency fix without incident ID: allowed with conditions in
    # yellow/orange, denied in red
    if request_type == "emergency_fix" and not incident_id:
        if zone in ("yellow", "orange"):
            return {
                "exception_granted": True,
                "reason": (
                    "Emergency fix allowed in the yellow/orange zone, "
                    "but an incident ID should be provided"
                ),
                "conditions": [
                    "Associate this fix with an incident or tracking issue",
                    "Verify the fix does not introduce regressions",
                ],
            }
        return {
            "exception_granted": False,
            "reason": (
                "Emergency fixes in the red zone require an active incident ID"
            ),
            "conditions": [],
        }

    # Bug fixes in yellow/orange zones
    if request_type == "bug_fix":
        if zone == "yellow":
            return {
                "exception_granted": True,
                "reason": "Bug fixes are allowed in the yellow zone with approval",
                "conditions": [
                    "Requires team lead approval",
                    "Must include regression tests",
                ],
            }
        if zone == "orange":
            return {
                "exception_granted": True,
                "reason": (
                    "Bug fixes are allowed in the orange zone but must "
                    "directly improve reliability"
                ),
                "conditions": [
                    "Fix must reduce error rate or improve latency",
                    "Requires SRE approval",
                    "Must include regression tests",
                ],
            }
        # Red zone: bug fixes only with incident
        return {
            "exception_granted": False,
            "reason": (
                "Bug fixes in the red zone require an active incident ID; "
                "use request_type='emergency_fix' with an incident_id"
            ),
            "conditions": [],
        }

    # Feature deployments
    if request_type == "feature":
        if zone == "yellow":
            return {
                "exception_granted": True,
                "reason": (
                    "Feature deployments are allowed in the yellow zone "
                    "with approval"
                ),
                "conditions": [
                    "Requires team lead approval",
                    "Deploy during low-traffic window if possible",
                    "Monitor error budget for 1 hour post-deploy",
                ],
            }
        # Orange or red: deny features
        return {
            "exception_granted": False,
            "reason": (
                f"Feature deployments are not allowed in the {zone} zone; "
                "focus on reliability improvements until budget recovers"
            ),
            "conditions": [],
        }

    # Unknown request type: deny by default in non-green zones
    return {
        "exception_granted": False,
        "reason": f"Unknown request type '{request_type}' denied in {zone} zone",
        "conditions": [],
    }


def compute_dependency_freeze_impact(
    frozen_service: str,
    dependencies: list[dict[str, object]],
) -> list[dict[str, object]]:
    """Compute which services are affected when a service enters deployment
    freeze.

    Examines dependency relationships and determines:
    - Services that *depend on* the frozen service (upstream callers that
      should be warned about potential impact).
    - Services that the frozen service *depends on* (downstream services
      whose deployments could further destabilize the frozen service).

    Args:
        frozen_service: Name of the service under deployment freeze.
        dependencies: List of dependency dicts, each with ``source``
            (caller), ``target`` (callee), and optionally ``error_rate``.

    Returns:
        List of impact dicts per affected service, each containing
        ``service``, ``relationship``, ``warning``, and
        ``should_also_freeze``.
    """
    if not dependencies:
        return []

    results: list[dict[str, object]] = []
    seen: set = set()

    for dep in dependencies:
        source = str(dep.get("source", ""))
        target = str(dep.get("target", ""))
        error_rate = float(dep.get("error_rate", 0.0))

        # Services that *call* the frozen service (source -> frozen_service)
        if target == frozen_service and source not in seen:
            seen.add(source)
            # High error rate on this edge means the caller is already
            # affected and may need to freeze too
            should_freeze = error_rate > 0.05
            warning = (
                f"{source} depends on {frozen_service} which is under "
                f"deployment freeze. "
            )
            if should_freeze:
                warning += (
                    f"Error rate on this dependency is {error_rate * 100:.1f}% "
                    f"-- consider freezing {source} as well."
                )
            else:
                warning += "Monitor for cascading failures."
            results.append({
                "service": source,
                "relationship": "depends_on",
                "warning": warning,
                "should_also_freeze": should_freeze,
            })

        # Services that the frozen service *calls* (frozen_service -> target)
        if source == frozen_service and target not in seen:
            seen.add(target)
            warning = (
                f"{frozen_service} depends on {target}. Deployments to "
                f"{target} could further destabilize {frozen_service}."
            )
            # Downstream services should be warned but not auto-frozen
            # unless they have a high error rate on that dependency
            should_freeze = error_rate > 0.10
            results.append({
                "service": target,
                "relationship": "depended_by",
                "warning": warning,
                "should_also_freeze": should_freeze,
            })

    return results
