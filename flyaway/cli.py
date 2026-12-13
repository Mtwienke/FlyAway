import argparse
import json
import time

import httpx


def main() -> None:
    parser = argparse.ArgumentParser(description="Manage jobs via the FlyAway REST API")
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    commands = parser.add_subparsers(dest="command", required=True)
    search = commands.add_parser("search")
    search.add_argument("--profile", default="default")
    search.add_argument("--max-requests", type=int)
    search.add_argument("--mode", choices=["prioritized", "comprehensive"])
    search.add_argument("--wait", action="store_true")
    report = commands.add_parser("report")
    report.add_argument("job")
    report.add_argument("--json", action="store_true")
    inspect = commands.add_parser("get")
    inspect.add_argument("path", help="GET a JSON API path, such as /provider or /jobs/ID/queries")
    args = parser.parse_args()
    try:
        with httpx.Client(base_url=args.url, timeout=20) as client:
            if args.command == "search":
                response = client.post("/jobs", json={
                    "profile": args.profile, "max_requests": args.max_requests, "mode": args.mode,
                })
                response.raise_for_status()
                job = response.json()
                print(json.dumps(job), flush=True)
                if args.wait:
                    for submitted in job.get("jobs", [job]):
                        while True:
                            response = client.get(f"/jobs/{submitted['id']}/result")
                            response.raise_for_status()
                            data = response.json()
                            if not data.get("provisional"):
                                print(data["text"])
                                break
                            time.sleep(5)
            else:
                path = f"/jobs/{args.job}/result" if args.command == "report" else args.path
                response = client.get(path)
                response.raise_for_status()
                data = response.json()
                if args.command == "report" and not args.json and "text" in data:
                    print(data["text"])
                else:
                    print(json.dumps(data, ensure_ascii=False, indent=2))
    except (httpx.HTTPError, KeyboardInterrupt) as error:
        raise SystemExit(str(error) or "Stopped waiting; the job persists on the service") from error


if __name__ == "__main__":
    main()
