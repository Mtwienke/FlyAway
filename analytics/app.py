import json
from datetime import datetime, timedelta
from pathlib import Path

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
    "Displayed fare €%{price:,.2f}<br>Research time %{customdata[1]}<br>"
    "Itinerary: %{customdata[2]}<extra></extra>"
)


@st.cache_data(max_entries=2)
def load_snapshot(path: Path, version: int) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def hover_data(rows: pd.DataFrame):
    return rows[["connection", "research_time", "itinerary_label"]].to_numpy()


def departure_axis(figure: go.Figure, days: pd.Index) -> None:
    figure.update_xaxes(
        title="Departure date", type="date", tickformat="%d %b",
        range=[
            datetime.fromisoformat(days[0]) - timedelta(hours=12),
            datetime.fromisoformat(days[-1]) + timedelta(hours=12),
        ],
    )
    figure.update_yaxes(title="Displayed fare (EUR)", tickprefix="€")


def show_boxplot(daily: pd.DataFrame, days: pd.Index, route_count: int) -> None:
    st.subheader("Fares across connections")
    priced = daily.dropna(subset=["price_eur"])
    coverage = pd.crosstab(daily["departure_day"], daily["status"]).reindex(
        index=days, columns=list(STATUSES), fill_value=0,
    )
    coverage["Not searched"] = route_count - coverage.sum(axis=1)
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


def show_connection(daily: pd.DataFrame, days: pd.Index) -> None:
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
            status=daily["status"].map(STATUSES).fillna("Not searched"),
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
                "search_url": st.column_config.LinkColumn("Search link", display_text="Open in Google Flights"),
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


def main() -> None:
    st.set_page_config(page_title="FlyAway Analytics", layout="wide")
    st.title("FlyAway Analytics")
    st.caption(
        "One-way economy for one adult, up to 40 hours. Displayed fares in EUR; "
        "baggage and checkout totals are unverified."
    )
    st.sidebar.button("Reload snapshot")
    try:
        snapshot = load_snapshot(SNAPSHOT, SNAPSHOT.stat().st_mtime_ns)
    except (OSError, ValueError):
        st.warning("No readable snapshot. Run `python3 analytics/refresh.py` in the FlyAway project.")
        return
    st.sidebar.caption(f"Snapshot exported: {snapshot['exported_at'][:16].replace('T', ' ')} UTC")
    if not snapshot["rows"]:
        st.info("No completed discovery attempts for one economy adult in EUR have been recorded yet.")
        return

    rows = pd.DataFrame(snapshot["rows"])
    rows["connection"] = rows["origin"] + " → " + rows["destination"]
    rows["price_eur"] = pd.to_numeric(rows["price_minor"]) / 100
    rows["itinerary_label"] = rows["flights"].where(rows["flights"] != "", rows["itinerary_id"].str[:12])
    rows["research_time"] = (
        pd.to_datetime(rows["searched_at"], format="ISO8601", utc=True)
        .dt.tz_convert("Europe/Berlin").dt.strftime("%d %b %Y %H:%M %Z")
    )
    # Default to the provider with the most recent priced history, if there is any.
    recent = rows.loc[rows["price_eur"].notna()].sort_values("research_day", ascending=False)
    providers = pd.concat([recent["provider"], rows["provider"]]).unique().tolist()
    provider = st.sidebar.selectbox("Provider", providers)
    rows = rows.loc[rows["provider"] == provider]

    first_day = pd.Timestamp(rows["departure_day"].min()).date()
    last_day = pd.Timestamp(rows["departure_day"].max()).date()
    travel = st.sidebar.date_input(
        "Departure window", value=(first_day, last_day), min_value=first_day, max_value=last_day,
    )
    if len(travel) != 2:
        st.info("Select the start and end of the departure window.")
        return
    days = pd.date_range(*travel, name="departure_day").strftime("%Y-%m-%d")
    rows = rows.loc[rows["departure_day"].isin(days)]
    if rows.empty:
        st.info("No connections have been searched in this departure window.")
        return
    research_days = sorted(rows["research_day"].unique(), reverse=True)
    research_day = st.sidebar.selectbox("Research date (Berlin)", research_days)
    daily = rows.loc[rows["research_day"] == research_day]

    connections = sorted(rows["connection"].unique())
    selected = st.sidebar.multiselect("Boxplot connections", connections, placeholder="All connections")
    box_connections = selected or connections
    connection = st.sidebar.selectbox("Connection (2D and 3D)", connections)

    box_tab, route_tab, destinations_tab, history_tab = st.tabs(
        ["Travel dates", "Connection", "Compare destinations", "3D history"],
    )
    with box_tab:
        show_boxplot(daily.loc[daily["connection"].isin(box_connections)], days, len(box_connections))
    with route_tab:
        show_connection(daily.loc[daily["connection"] == connection], days)
    with destinations_tab:
        origins = sorted(rows["origin"].unique())
        origin = st.selectbox("Departure airport", origins, index=origins.index("XIY") if "XIY" in origins else 0)
        show_destination_comparison(rows.loc[rows["origin"] == origin], research_day, days)
    with history_tab:
        show_history(rows.loc[rows["connection"] == connection])


if __name__ == "__main__":
    main()
