import json
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

SNAPSHOT = Path("/snapshot/fares.json")
STATUSES = {
    "priced": "Priced",
    "empty": "No offers returned",
    "no_eligible_fare": "No eligible fare",
    "failed": "Search failed",
    "invalid": "Invalid response",
    "blocked": "Search blocked",
    "interrupted": "Interrupted",
}
FARE_HOVER = (
    "<b>%{customdata[0]}</b><br>Departs %{x|%d %b %Y}<br>"
    "%{customdata[3]} €%{price:,.2f}<br>Research time %{customdata[1]}<br>"
    "Itinerary: %{customdata[2]}<extra></extra>"
)


@st.cache_data(max_entries=2)
def load_snapshot(path: Path, version: int) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


@st.fragment(run_every="15s")
def watch_snapshot(version: int | None):
    try:
        current = SNAPSHOT.stat().st_mtime_ns
    except OSError:
        return
    if current != version:
        st.rerun()


def hover_data(rows: pd.DataFrame):
    return rows[["connection", "research_time", "itinerary_label", "price_label"]].to_numpy()


def departure_axis(figure: go.Figure, days: pd.Index) -> None:
    figure.update_xaxes(
        title="Departure date", type="date", tickformat="%d %b",
        range=[
            datetime.fromisoformat(days[0]) - timedelta(hours=12),
            datetime.fromisoformat(days[-1]) + timedelta(hours=12),
        ],
    )
    figure.update_yaxes(title="Displayed fare (EUR)", tickprefix="€")


def show_boxplot(daily: pd.DataFrame, days: pd.Index, route_count: int, missing: str) -> None:
    st.subheader("Fares across connections")
    priced = daily.dropna(subset=["price_eur"])
    coverage = pd.crosstab(daily["departure_day"], daily["status"]).reindex(
        index=days, columns=list(STATUSES), fill_value=0,
    )
    coverage[missing] = route_count - coverage.sum(axis=1)
    if priced.empty:
        st.info("No eligible fares for these connections on the selected research day.")
    else:
        figure = go.Figure(go.Box(
            name="Cheapest fares", x=priced["departure_day"], y=priced["price_eur"],
            customdata=hover_data(priced), boxpoints="all", jitter=0.35, pointpos=0,
            hovertemplate=FARE_HOVER.replace("{price:", "{y:"),
        ))
        departure_axis(figure, days)
        if len(days) <= 21:
            figure.update_xaxes(
                tickmode="array", tickvals=days,
                ticktext=[
                    f"{pd.Timestamp(day):%d %b}<br>{count}/{route_count} priced"
                    for day, count in coverage["priced"].items()
                ],
            )
        st.plotly_chart(figure, width="stretch")
    st.caption(
        "Each point is the cheapest fare for one selected connection on that departure date. "
        "Check coverage: dates with different connections represented may have different price distributions."
    )
    with st.expander("Coverage by departure date"):
        st.caption(
            f"{route_count} selected connections, drawn from searches in this departure window across all research days."
        )
        st.dataframe(
            coverage.rename(columns=STATUSES).rename_axis("Departure date"), width="stretch",
        )


def show_connection(daily: pd.DataFrame, days: pd.Index, missing: str) -> None:
    st.subheader("Fare by departure date")
    daily = daily.set_index("departure_day").reindex(days)
    if daily["price_eur"].notna().any():
        figure = go.Figure(go.Scatter(
            x=days, y=daily["price_eur"], mode="lines+markers", connectgaps=False,
            customdata=hover_data(daily), hovertemplate=FARE_HOVER.replace("{price:", "{y:"),
        ))
        departure_axis(figure, days)
        figure.add_hline(y=350, line_dash="dash", annotation_text="€350 budget")
        st.plotly_chart(figure, width="stretch")
    else:
        st.info("No eligible fare for this connection on the selected research day.")
    with st.expander("Departure dates and search results"):
        details = daily.assign(
            status=daily["status"].map(STATUSES).fillna(missing),
            latest_attempt_state=daily["latest_attempt_state"].fillna("—"),
        )
        st.dataframe(
            details[["status", "price_eur", "flights", "duration_minutes", "research_time",
                     "latest_attempt_state", "profile", "search_url"]].rename_axis("Departure date"),
            column_config={
                "status": "Result used",
                "price_eur": st.column_config.NumberColumn("Displayed fare", format="€%.2f"),
                "flights": "Flights",
                "duration_minutes": st.column_config.NumberColumn("Duration (min)", format="%d"),
                "research_time": "Research time (Berlin)",
                "latest_attempt_state": "Latest attempt",
                "profile": "Search profile",
                "search_url": st.column_config.LinkColumn("Search link", display_text="Open search"),
            },
            width="stretch",
        )


def show_destination_comparison(history: pd.DataFrame, research_day: str, days: pd.Index) -> None:
    daily = history.loc[history["research_day"] == research_day]
    priced_destinations = set(daily.loc[daily["price_eur"].notna(), "destination"])
    if not priced_destinations:
        st.info("No eligible fares from this airport on the selected research day.")
        return

    keys = ["destination", "departure_day"]
    prior = history.loc[history["research_day"] < research_day].groupby(keys)["price_eur"].mean()
    current = daily.set_index(keys)["price_eur"]
    changes = current.sub(prior).groupby(level="destination").mean()

    destinations = sorted(history["destination"].unique())
    figure = go.Figure()
    for index, destination in enumerate(destinations):
        if destination not in priced_destinations:
            continue
        route = daily.loc[daily["destination"] == destination].set_index("departure_day").reindex(days)
        change = changes.get(destination)
        label = "no comparable history"
        if pd.notna(change):
            rounded = round(change, 2) or 0.0
            label = f"{rounded:+,.2f} €"
        figure.add_trace(go.Scatter(
            name=f"{destination} ({label})", x=days, y=route["price_eur"],
            mode="lines+markers", connectgaps=False, line={"color": f"hsl({index * 137.508 % 360:.1f}, 68%, 46%)"},
            customdata=hover_data(route), hovertemplate=FARE_HOVER.replace("{price:", "{y:"),
        ))
    departure_axis(figure, days)
    figure.update_layout(showlegend=True, legend_title_text="Destination (vs. its prior average)")
    st.plotly_chart(figure, width="stretch")
    st.caption(
        "Each legend value averages the difference between the selected day’s fare and the route’s "
        "earlier average for the same departure date. Only dates with both prices count. "
        "Positive means more expensive; negative means cheaper."
    )
    unpriced = sorted(set(destinations) - priced_destinations)
    if unpriced:
        st.caption(f"No eligible fares on this research day: {', '.join(unpriced)}.")


def show_history(route: pd.DataFrame) -> None:
    st.subheader("3D price history")
    priced = route.dropna(subset=["price_eur"])
    if priced.empty:
        st.info("No eligible fares have been recorded for this connection in the departure window.")
        return
    day_count = priced["research_day"].nunique()
    if day_count == 1:
        st.caption("One research day has priced results for this connection so far.")
    figure = go.Figure(go.Scatter3d(
        x=priced["departure_day"], y=priced["research_day"], z=priced["price_eur"],
        mode="markers", marker={
            "size": 6, "color": priced["price_eur"], "colorscale": "Viridis",
            "colorbar": {"title": "EUR"},
        },
        customdata=hover_data(priced), hovertemplate=FARE_HOVER.replace("{price:", "{z:"),
    ))
    figure.update_layout(
        height=600, margin={"l": 0, "r": 0, "t": 12, "b": 0},
        scene={
            "xaxis": {"title": "Departure date", "type": "date", "tickformat": "%d %b"},
            "yaxis": {"title": "Research date", "type": "date", "tickformat": "%d %b"},
            "zaxis": {"title": "Displayed fare (EUR)", "tickprefix": "€"},
        },
    )
    st.plotly_chart(figure, width="stretch")
    st.caption("Shows all research days in the current departure window. Missing fares are left blank.")


def euros(minor):
    return "—" if minor is None else f"€{minor / 100:,.2f}"


def show_latest_live(snapshot, profiles):
    rows = [r for r in snapshot["rows"] if r["profile"] in profiles]
    if not rows:
        return
    day = max(r["research_day"] for r in rows)
    st.subheader(f"Latest Fast Flights searches · {day}")
    summary = []
    for profile in profiles:
        batch = [r for r in rows if r["profile"] == profile and r["research_day"] == day]
        priced = [r for r in batch if r["price_minor"] is not None]
        best = min(priced, key=lambda r: r["price_minor"], default=None)
        summary.append({
            "Profile": profile, "Searched": len(batch), "Priced": len(priced),
            "Invalid": sum(r["latest_attempt_state"] == "invalid" for r in batch),
            "Failed": sum(r["latest_attempt_state"] in {"failed", "blocked", "interrupted"} for r in batch),
            "Lowest": euros(best["price_minor"]) if best else "—",
            "Connection": f"{best['origin']} → {best['destination']} · {best['departure_day']}" if best else "—",
        })
    st.dataframe(summary, hide_index=True, width="stretch")
    st.caption("Distinct route/date searches on the latest Berlin research day, including catch-ups. "
               "A failed or invalid response means the fare is unknown.")


def show_monitor(snapshot):
    monitor = snapshot.get("monitor")
    if not monitor:
        st.info("No scheduled evaluation is configured in this snapshot.")
        return
    zone = ZoneInfo(monitor["timezone"])
    for pending in monitor["pending"]:
        label = f"{pending['profile']} · {pending['provider']}"
        if pending["retry_at"]:
            retry = datetime.fromisoformat(pending["retry_at"]).astimezone(zone)
            st.warning(f"{label} · {pending['reason']} · Retry at {retry:%H:%M} {zone}")
        else:
            st.info(f"{label} · {pending['state']}")
    show_latest_live(snapshot, monitor["profiles"])
    st.subheader("Dual-provider evaluation")
    budgets = ", ".join(map(str, monitor["budgets"]))
    st.caption(f"{monitor['start']} – {monitor['end']} · {monitor['time']} {zone} daily · "
               f"Simulated live budgets: {budgets}. Shadow plans make no extra searches.")
    reports = monitor["reports"]
    if not reports:
        st.info("The first scheduled evaluation report will appear here automatically.")
        return
    day = st.selectbox(f"Evaluation day ({zone})", sorted(reports, reverse=True))
    report = reports[day]
    if report["provisional"]:
        st.info("Batch in progress. Comparisons will appear when the remaining jobs finish.")
        return
    cached = report["offers"]["cached"]
    live_col, cache_col, target_col = st.columns(3)
    live_col.metric("Lowest live fare", euros(report["best_live_minor"]))
    cache_col.metric("Lowest cached indication", euros(cached[0]["price_minor"] if cached else None))
    target_col.metric("Live searches within budget", report["live_target_queries"])
    st.dataframe([{
        "Profile": job["profile"], "Provider": job["provider"], "Status": job["state"],
        "Requests": job["coverage"]["provider_requests"],
        "Valid / planned": f"{job['coverage']['successful']} / {job['coverage']['planned']}",
        "Empty": job["coverage"]["empty"], "Failed": job["coverage"]["failed"],
        "Deferred": job["coverage"]["deferred"], "Connection delays": job["connection_delays"],
    } for job in report["jobs"]], hide_index=True, width="stretch")
    st.caption("Aviasales counts market/month lookups. Missing cached data does not rule out flights. "
               "Cached prices are indicative, even when a live price matches.")
    if report["shadow"]:
        st.markdown("#### Shadow budgets")
        st.dataframe([{
            "Budget": int(budget), "Selected": arm["selected"], "Unknown": arm["unknown"],
            "Lowest observed": euros(arm["best_minor"]), "Above live minimum": euros(arm["regret_minor"]),
            "Budget hits": arm["target_queries"], "Missed observed hits": arm["missed_observed_target_queries"],
        } for budget, arm in report["shadow"].items()], hide_index=True, width="stretch")
        st.caption("Unknown means the selected lookup had no valid response. Only observed fares are scored.")
    with st.expander("Consolidated daily report · fares, comparisons and price drops"):
        st.text(report["text"])
        for budget, arm in report["shadow"].items():
            for warning in arm["warnings"]:
                st.caption(f"Shadow {budget} · {warning}")


def show_charts(snapshot, tabs):
    st.sidebar.subheader("Fare chart filters")
    series = {}
    for row in snapshot["rows"] + snapshot.get("cached", []):
        source = row["provider"]
        if row.get("market"):
            source += f" · cached ({row['market']})"
        series.setdefault(source, []).append(row)
    if not series:
        st.sidebar.info("No fare history yet.")
        return
    def newest_price(name):
        return max((r["research_day"] for r in series[name] if r["price_minor"] is not None), default="")

    sources = sorted(series, key=newest_price, reverse=True)
    sources.sort(key=lambda name: bool(series[name][0].get("market")))
    provider = st.sidebar.selectbox("Provider", sources)
    cached = bool(series[provider][0].get("market"))
    missing = "No cached quote" if cached else "Not searched"
    if cached:
        st.sidebar.info("Aviasales · cached prices only. Missing quotes are gaps in the cache.")

    rows = pd.DataFrame(series[provider])
    rows["price_label"] = "Cached indication" if cached else "Displayed fare"
    rows["connection"] = rows["origin"] + " → " + rows["destination"]
    rows["price_eur"] = pd.to_numeric(rows["price_minor"]) / 100
    rows["itinerary_label"] = rows["flights"].where(rows["flights"] != "", rows["itinerary_id"].str[:12])
    rows["research_time"] = (
        pd.to_datetime(rows["searched_at"], format="ISO8601", utc=True)
        .dt.tz_convert("Europe/Berlin").dt.strftime("%d %b %Y %H:%M %Z")
    )
    first_day = pd.Timestamp(rows["window_start" if cached else "departure_day"].min()).date()
    last_day = pd.Timestamp(rows["window_end" if cached else "departure_day"].max()).date()
    travel = st.sidebar.date_input(
        "Departure window", value=(first_day, last_day), min_value=first_day, max_value=last_day,
    )
    if len(travel) != 2:
        st.sidebar.info("Select the start and end of the departure window.")
        return
    days = pd.date_range(*travel, name="departure_day").strftime("%Y-%m-%d")
    rows = rows.loc[rows["departure_day"].isin(days)]
    if rows.empty:
        st.sidebar.info("No connections have been recorded in this departure window.")
        return
    research_days = sorted(rows["research_day"].unique(), reverse=True)
    research_day = st.sidebar.selectbox("Research date (Berlin)", research_days)
    daily = rows.loc[rows["research_day"] == research_day]

    connections = sorted(rows["connection"].unique())
    selected = st.sidebar.multiselect("Boxplot connections", connections, placeholder="All connections")
    box_connections = selected or connections
    priced = daily.dropna(subset=["price_eur"]).sort_values("price_eur")
    preferred = priced.loc[priced["origin"] == "XIY"]
    defaults = preferred if not preferred.empty else priced
    index = connections.index(defaults.iloc[0]["connection"]) if not defaults.empty else 0
    connection = st.sidebar.selectbox("Connection (2D and 3D)", connections, index=index)

    box_tab, route_tab, destinations_tab, history_tab = tabs
    with box_tab:
        show_boxplot(daily.loc[daily["connection"].isin(box_connections)], days, len(box_connections), missing)
    with route_tab:
        show_connection(daily.loc[daily["connection"] == connection], days, missing)
    with destinations_tab:
        origins = sorted(rows["origin"].unique())
        origin = st.selectbox("Departure airport", origins, index=origins.index("XIY") if "XIY" in origins else 0)
        show_destination_comparison(rows.loc[rows["origin"] == origin], research_day, days)
    with history_tab:
        show_history(rows.loc[rows["connection"] == connection])


def main() -> None:
    st.set_page_config(page_title="FlyAway Analytics", layout="wide")
    st.title("FlyAway Analytics")
    st.caption("One-way economy for one adult, up to 40 hours. Displayed fares in EUR; "
               "baggage and checkout totals are unverified.")
    st.sidebar.button("Reload snapshot")
    version = None
    try:
        version = SNAPSHOT.stat().st_mtime_ns
        snapshot = load_snapshot(SNAPSHOT, version)
    except (OSError, ValueError):
        st.warning("Waiting for a readable FlyAway snapshot.")
        watch_snapshot(version)
        return
    watch_snapshot(version)
    st.sidebar.caption(f"Updated {snapshot['exported_at'][:16].replace('T', ' ')} UTC · automatic refresh")
    labels = ["Travel dates", "Connection", "Compare destinations", "3D history"]
    if snapshot.get("monitor"):
        monitor, *charts = st.tabs(["Daily monitor", *labels])
        with monitor:
            show_monitor(snapshot)
    else:
        charts = st.tabs(labels)
    show_charts(snapshot, charts)


if __name__ == "__main__":
    main()
