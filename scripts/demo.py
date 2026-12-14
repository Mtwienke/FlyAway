"""Run a synthetic scenario through n8n's local webhook; no account or API key needed."""

import argparse
import json
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

URL = "http://127.0.0.1:5680/webhook/flyaway-demo"
SCENARIOS = (
    "normal",
    "opportunity",
    "cached",
    "offline",
    "unavailable",
    "quota",
    "partial",
    "drop",
    "duplicate",
    "failed",
    "delivery-failure",
)
local = build_opener(ProxyHandler({}))


def run(scenario):
    request = Request(
        URL, data=json.dumps({"scenario": scenario}).encode(), headers={"Content-Type": "application/json"}
    )
    with local.open(request, timeout=100) as response:
        return json.load(response)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scenario", choices=SCENARIOS, nargs="?", default="opportunity")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    try:
        result = run(args.scenario)
    except HTTPError as exc:
        raise SystemExit(
            f"n8n returned HTTP {exc.code}. Inspect Executions at http://localhost:5680/ "
            "(failed and delivery-failure intentionally fail)."
        ) from None
    except (URLError, TimeoutError, ValueError):
        raise SystemExit("Demo unavailable. Run docker compose -f compose.demo.yaml up -d --build --wait") from None
    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        print(result.get("text") or "No new work: this scenario has already been submitted.")
        print("Delivery:", result.get("delivery", "none"))
        print("Dashboard: http://localhost:8502/ · Inbox: http://localhost:8026/")
