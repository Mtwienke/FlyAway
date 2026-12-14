"""End-to-end check for a freshly started, disposable compose.demo.yaml stack."""

import json
import subprocess
import time
from urllib.error import HTTPError

from demo import local, run


def inbox():
    with local.open("http://127.0.0.1:8026/api/v1/messages", timeout=5) as response:
        return [message["Subject"] for message in json.load(response)["messages"]]


def api(path):
    return json.loads(
        subprocess.check_output(
            [
                "docker",
                "compose",
                "-f",
                "compose.demo.yaml",
                "exec",
                "-T",
                "flyaway",
                "python",
                "-m",
                "flyaway.cli",
                "get",
                path,
            ]
        )
    )


def check():
    assert not inbox() and not api("/outbox"), "Use a fresh demo project"
    expected = {
        "normal": "completed",
        "opportunity": "completed",
        "cached": "completed",
        "partial": "partial",
        "offline": "completed",
        "quota": "degraded",
        "unavailable": "degraded",
        "drop": "completed",
    }
    for index, (case, status) in enumerate(expected.items(), 1):
        report = run(case)
        assert report["synthetic"] and report["scenario"] == case, case
        assert report["delivery"] == "delivered" and report["status"] == status, report
        live = [job["coverage"] for job in report["jobs"] if job["mode"] == "live"]
        cache = [job["coverage"] for job in report["jobs"] if job["mode"] == "cached"]
        assert [c["provider_requests"] for c in live] == [108, 144], case
        assert [c["successful"] for c in live] == ([72, 144] if case == "partial" else [108, 144]), case
        assert sum(c["provider_requests"] for c in cache) == (0 if case in {"quota", "unavailable"} else 56), case
        messages = inbox()
        assert len(messages) == index, messages
        subject = messages[0]
        if case == "normal":
            assert [job["coverage"]["successful"] for job in report["jobs"]] == [24, 108, 32, 144]
            assert set(report["shadow"]) == {"25", "50", "100", "150"}
        if case == "opportunity":
            assert report["best_live_minor"] == 34000 and "check bags" in subject
            assert report["live_target_queries"] == 1 and report["signals"]["verified"] == 0
            assert report["offers"]["live"][0]["change_minor"] == -9000
            before = api("/jobs")
            duplicate = run("duplicate")
            assert not duplicate["follow"] and not duplicate["recover"]
            assert before == api("/jobs") and inbox() == messages
        if case == "cached":
            assert report["offers"]["cached"][0]["price_minor"] == 32000
            assert not report["live_target_queries"] and "Daily summary" in subject
        if case == "partial":
            assert "Partial coverage" in subject and live[0]["invalid"] == 36 and live[0]["empty"] == 1
        if case == "quota":
            assert [c["deferred"] for c in cache] == [24, 32] and not report["skipped"]
        if case == "unavailable":
            assert not cache and len(report["skipped"]) == 2
        if case == "offline":
            assert sum(job["connection_delays"] for job in report["jobs"]) == 2
        if case == "drop":
            assert report["signals"]["material_drops"] and "Significant price drop" in subject
        print(case, status, subject, flush=True)

    for case in ("failed", "delivery-failure"):
        try:
            run(case)
        except HTTPError as exc:
            assert exc.code == 500, exc
        else:
            raise AssertionError(f"{case} must fail visibly in n8n")
    # The Error Trigger runs after n8n closes the webhook response.
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline and not any("operator action" in s for s in inbox()):
        time.sleep(0.5)
    messages = inbox()
    assert sum("operator action" in s for s in messages) == 1, messages
    assert sum("Monitoring failed" in s for s in messages) == 1
    outbox = api("/outbox")
    assert [row["status"] for row in outbox] == ["failed"]
    report = api(f"/batches/{outbox[0]['id']}")
    assert report["scenario"] == "delivery-failure" and report["status"] == "completed"
    print("Both failure paths escalated; uncertain delivery is held for reconciliation.")


if __name__ == "__main__":
    check()
