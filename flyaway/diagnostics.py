"""Static feasibility estimates; provider availability and live fares are not inferred."""

from zoneinfo import ZoneInfo

from .search import windows


def inspect_profiles(config, airports, registry, live, instant):
    results = {}
    trial = config.evaluation
    for name, template in config.profiles.items():
        profile = template.resolved(instant)
        today = instant.astimezone(ZoneInfo(profile.departure_timezone)).date()
        pairs = len(profile.origins.resolve(airports)) * len(profile.destinations.resolve(airports))
        warnings, plans = [], {}
        if today > profile.date_through:
            warnings.append("Departure window expired")
        if profile.budget == 0:
            warnings.append("Zero fare budget")
        if profile.notifications.channel == "email":
            warnings.append("Check both SMTP nodes in n8n; FlyAway cannot inspect n8n credentials")
        providers = profile.providers or [live]
        if trial and name in trial.profiles:
            providers = [live, trial.discovery_provider]
        for key in providers:
            entry = registry.entries.get(key)
            if not entry:
                warnings.append(f"{key}: not registered")
                continue
            try:
                variants = entry.validate(profile, scheduled=True)
            except ValueError as exc:
                warnings.append(f"{key}: {exc}")
                continue
            count = pairs * sum(1 for v in variants for _ in windows(profile, today, v.get("monthly", False)))
            search = profile.search
            limits = [search.max_requests, entry.limits.per_day, entry.limits.per_month]
            cap = min(n for n in limits if n is not None)
            plans[key] = {"planned": count, "max_slots": cap}
            if count > cap or (count - 1) * search.min_interval_seconds >= search.max_seconds:
                warnings.append(f"{key}: full coverage infeasible in one run")
        results[name] = {
            "from": profile.date_from,
            "through": profile.date_through,
            "plans": plans,
            "notifications": profile.notifications.channel,
            "warnings": warnings,
        }
    return results
