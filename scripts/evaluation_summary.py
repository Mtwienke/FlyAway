"""Summarize saved /evaluation and /evaluation/results JSON without a database or network."""

import argparse
import json
from collections import Counter
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from statistics import median

from flyaway.config import CURRENCY_DIGITS


def exclusion(report, expected, budgets):
    """Keep the same comparison days for every arm, including days with unknown prices."""
    jobs = Counter((job["profile"], job["provider"]) for job in report["jobs"])
    if jobs != expected:
        return "missing or repeated provider job"
    if report.get("unscored_profiles"):
        return "unscored manual work"
    for budget in budgets:
        arm = report["shadow"].get(str(budget))
        if not arm or arm["selected"] != budget:
            return "incomplete shadow plan"
        if arm["observed"] + arm["unknown"] != budget:
            raise ValueError(f"Inconsistent selections on {report['day']}")
        if arm["target_queries"] + arm["missed_observed_target_queries"] != report["live_target_queries"]:
            raise ValueError(f"Inconsistent target counts on {report['day']}")
    return None


def summarize(evaluation, reports):
    config = evaluation["configuration"]
    start = date.fromisoformat(config["start"])
    days = [(start + timedelta(days=i)).isoformat() for i in range(config["days"])]
    if days[-1] != evaluation["end"] or not set(reports).issubset(days):
        raise ValueError("The exports do not cover the same evaluation window")
    live, cache = evaluation["live_provider"], config["discovery_provider"]
    synthetic = live == "demo-live"
    budgets = sorted(config["shadow_budgets"])
    expected = Counter((p, provider) for p in config["profiles"] for provider in [live, cache])
    settled = {}
    excluded = {}
    for day in days:
        report = reports.get(day)
        if not report:
            excluded[day] = "upcoming" if day > evaluation["today"] else "no report"
        elif report["provisional"]:
            excluded[day] = "in progress"
        else:
            if report["day"] != day or report.get("synthetic", False) != synthetic:
                raise ValueError(f"Date or data source mismatch on {day}")
            settled[day] = report
            reason = exclusion(report, expected, budgets)
            if reason:
                excluded[day] = reason
    comparable = [r for day, r in settled.items() if day not in excluded]
    lines = [
        "# FlyAway evaluation" + (" · SYNTHETIC DEMO" if synthetic else ""),
        "",
        f"{days[0]} to {days[-1]} · {evaluation['schedule']['timezone']} · as of {evaluation['today']}",
        "",
        f"Finished reports: **{len(settled)}/{len(days)}**. Shared shadow comparison days: **{len(comparable)}**.",
        "",
    ]
    if excluded:
        lines += ["Excluded from shadow comparison:", ""]
        lines += [f"- {day}: {reason}" for day, reason in excluded.items()]
        lines.append("")
    if not settled:
        return "\n".join(lines + ["No finished reports. No provider or strategy conclusions are available."])

    (currency,) = {r["currency"] for r in settled.values() if r.get("currency")} or {"EUR"}
    digits = CURRENCY_DIGITS[currency]

    def amount(value):
        return "—" if value is None else f"{Decimal(value).scaleb(-digits):.{digits}f}"

    lines += [
        "## Recorded jobs",
        "",
        "| Provider | Jobs | Requests | Valid / planned | Empty | Invalid | Deferred | Connection delays |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for provider in [live, cache]:
        jobs = [job for r in settled.values() for job in r["jobs"] if job["provider"] == provider]
        counts = Counter()
        for job in jobs:
            counts.update(
                {
                    k: job["coverage"][k]
                    for k in ("provider_requests", "successful", "planned", "empty", "invalid", "deferred")
                }
            )
        lines.append(
            f"| {provider} | {len(jobs)} | {counts['provider_requests']} | {counts['successful']} / "
            f"{counts['planned']} | {counts['empty']} | {counts['invalid']} | {counts['deferred']} | "
            f"{sum(j['connection_delays'] for j in jobs)} |"
        )
    lines += [
        "",
        "Live coverage counts route/date searches. Cache coverage counts market/window queries. "
        "Missing jobs contribute no planned slots to this table.",
        "",
        f"| Day | Best live ({currency}) | Live budget hits | Cache indications | Same route/date/price | Corroborated |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for day, report in settled.items():
        counts = report.get("offer_counts", {})
        lines.append(
            f"| {day} | {amount(report['best_live_minor'])} | {report['live_target_queries']} | "
            f"{counts.get('cached', 0)} | {counts.get('same_price', 0)} | {counts.get('corroborated', 0)} |"
        )
    if comparable:
        lines += [
            "",
            "## Shadow plans on shared days",
            "",
            f"| Slots/day | Selected | Unknown | Observed hits | Missed hits | Days with price gap | Median gap ({currency}) |",
            "|---:|---:|---:|---:|---:|---:|---:|",
        ]
        for budget in budgets:
            arms = [r["shadow"][str(budget)] for r in comparable]
            gaps = [a["regret_minor"] for a in arms if a["regret_minor"] is not None]
            lines.append(
                f"| {budget} | {sum(a['selected'] for a in arms)} | {sum(a['unknown'] for a in arms)} | "
                f"{sum(a['target_queries'] for a in arms)} | {sum(a['missed_observed_target_queries'] for a in arms)} | "
                f"{len(gaps)} | {amount(median(gaps) if gaps else None)} |"
            )
    lines += [
        "",
        "Hits count route/date searches with a displayed fare within budget. A gap is the plan minimum minus "
        "the observed live minimum, including ties. Days without both prices have no measurable gap. "
        "Invalid or missing answers can hide cheaper fares. No additional queries were issued for the plans. "
        "Neither equal prices nor itinerary matches confirm baggage, availability or checkout.",
    ]
    return "\n".join(lines)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("evaluation", type=Path)
    parser.add_argument("results", type=Path)
    args = parser.parse_args()
    print(summarize(json.loads(args.evaluation.read_text()), json.loads(args.results.read_text())))
