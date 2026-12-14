"""Generate the importable workflow (including schedule/time zone) from the project config."""
import json
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

ROOT = Path(__file__).resolve().parents[1]
workflow_id = "FlyAwayDaily2027"
config = json.loads((ROOT / "config" / "profiles.json").read_text())
schedule = config["default_schedule"]
catch_up = schedule.get("catch_up", False)
trial = config.get("evaluation")
profiles = tuple(trial["profiles"]) if trial else ("january-core", "january-expansion")
base = "http://flyaway:8000"
nodes: list[dict] = []
connections: dict[str, dict] = {}


def node(name: str, kind: str, version: float, position: tuple[int, int], parameters: dict, **extra) -> str:
    nodes.append({
        "id": str(uuid5(NAMESPACE_URL, f"flyaway:{name}")), "name": name, "type": f"n8n-nodes-base.{kind}",
        "typeVersion": version, "position": position, "parameters": parameters, **extra,
    })
    return name


def connect(source: str, target: str, output: int = 0) -> None:
    main = connections.setdefault(source, {"main": []})["main"]
    while len(main) <= output:
        main.append([])
    main[output].append({"node": target, "type": "main", "index": 0})


def http(name: str, position: tuple[int, int], url: str, body: str | None = None) -> str:
    params = {"url": url, "options": {"timeout": 15000}}
    if body is not None:
        params.update(method="POST", sendBody=True, specifyBody="json", jsonBody=body)
    step = node(name, "httpRequest", 4.2, position, params, onError="continueErrorOutput")
    connect(step, workflow_error, 1)
    return step


def condition(name: str, position: tuple[int, int], expression: str) -> str:
    return node(name, "if", 2.2, position, {
        "conditions": {
            "options": {"caseSensitive": True, "leftValue": "", "typeValidation": "strict", "version": 2},
            "conditions": [{
                "id": str(uuid5(NAMESPACE_URL, f"flyaway:{name}:condition")), "leftValue": expression, "rightValue": "",
                "operator": {"type": "boolean", "operation": "true", "singleValue": True},
            }],
            "combinator": "and",
        },
        "options": {},
    })


intervals = [{"field": "cronExpression", "expression": schedule["cron"]}]
if catch_up:
    hour = int(schedule["cron"].split()[1])
    window = f"{hour}-23" if hour < 23 else "23"
    intervals.append({"field": "cronExpression", "expression": f"5,20,35,50 {window} * * *"})
daily = node("Daily Schedule", "scheduleTrigger", 1.2, (0, 0), {"rule": {"interval": intervals}})
manual = node("Manual Search", "manualTrigger", 1, (0, 200), {})
workflow_error = node("Workflow Error", "stopAndError", 1, (2860, 520), {
    "errorMessage": "={{ 'FlyAway workflow error: ' + ($json.error?.message || $json.message || JSON.stringify($json.error || $json)) }}"
})


def add_search(profile_id: str, row: int) -> tuple[str, str]:
    # Give each profile its own job reference and report so the second search
    # cannot accidentally poll the first profile's job.
    def label(name: str) -> str:
        return f"{name} · {profile_id}"

    profile = http(label("Load Search Profile"), (220, row), f"{base}/profiles/{profile_id}")
    start_url = f"{base}/jobs"
    body = "={{ JSON.stringify({profile: $json.id, source: $('Daily Schedule').isExecuted ? 'schedule' : 'manual'}) }}"
    if catch_up:
        start_url = f"={{{{ $('Daily Schedule').isExecuted ? '{base}/jobs/daily' : '{base}/jobs' }}}}"
        body = "={{ JSON.stringify({profile: $json.id}) }}"
    start = http(label("Start Search"), (440, row), start_url, body)
    job_url = f"={base}/jobs/{{{{ $('{start}').first().json.id }}}}"
    poll = http(label("Poll Status"), (660, row), job_url)
    running = condition(label("Job Still Running?"), (880, row), "={{ ['queued', 'running'].includes($json.state) }}")
    wait = node(
        label("Wait 10 Seconds"), "wait", 1.1, (1100, row - 280),
        {"resume": "timeInterval", "amount": 10, "unit": "seconds"},
        webhookId=str(uuid5(NAMESPACE_URL, f"flyaway:wait:{profile_id}")),
    )
    retrieve = http(label("Retrieve Report"), (1100, row), f"{job_url}/result")
    render = node(label("Format Report"), "code", 2, (1320, row), {
        "jsCode": """const result = $input.first().json;
const notificationTypes = result.notifications.map(item => item.kind);
const priority = notificationTypes.includes('verified_alert') ? 'Confirmed price alert'
  : notificationTypes.includes('summary') ? 'Daily summary' : 'Search report';
return [{json: {
  id: result.id, status: result.status, reason: result.reason,
  subject: `FlyAway ${priority.toLowerCase()} · ${result.profile}`,
  text: `${priority}\\n\\n${result.text}`,
  coverage: result.coverage, notifications: result.notifications,
  email: result.notifications.some(item => item.channel === 'email')
}}];""",
    }, onError="continueErrorOutput")
    local = node(label("Local Report"), "noOp", 1, (2660, row + 180), {})
    for source, target in [
        (profile, start), (poll, running), (running, wait), (wait, poll), (retrieve, render),
    ]:
        connect(source, target)
    if catch_up:
        submitted = condition(
            label("Search to Follow?"), (660, row - 100),
            "={{ $json.created || (!$('Daily Schedule').isExecuted && typeof $json.id === 'string') }}",
        )
        connect(start, submitted)
        connect(submitted, poll)
        connect(submitted, local, 1)
    else:
        connect(start, poll)
    connect(render, workflow_error, 1)
    connect(running, retrieve, 1)
    if config["profiles"][profile_id].get("notifications", {}).get("channel", "local") != "email":
        connect(render, local)
        return profile, local

    use_email = condition(label("Email Configured and Due?"), (1540, row), "={{ $json.email === true }}")
    claim = http(label("Claim Email Once"), (1780, row - 120), f"{job_url}/email/claim", "={{ '{}' }}")
    claimed = condition(label("Email Claimed?"), (2000, row - 120), "={{ $json.ids.length > 0 }}")
    smtp = node(label("Send Email (configure SMTP)"), "emailSend", 2.1, (2220, row - 220), {
        "fromEmail": f"={{{{ $('{profile}').first().json.profile.notifications.email_from }}}}",
        "toEmail": f"={{{{ $('{profile}').first().json.profile.notifications.email_to }}}}",
        "subject": f"={{{{ $('{render}').first().json.subject }}}}",
        "emailFormat": "text", "text": "={{ $json.text }}", "options": {"appendAttribution": False},
    }, onError="continueErrorOutput")
    email_ids = f"$('{claim}').first().json.ids"
    delivered = http(
        label("Record Delivery"), (2440, row - 320), f"{job_url}/email/outcome",
        f"={{{{ JSON.stringify({{ids: {email_ids}, status: 'delivered'}}) }}}}",
    )
    undelivered = http(
        label("Record Email Error"), (2440, row - 120), f"{job_url}/email/outcome",
        f"={{{{ JSON.stringify({{ids: {email_ids}, status: 'failed'}}) }}}}",
    )
    email_error = node(label("Email Delivery Failed"), "stopAndError", 1, (2660, row - 120), {
        "errorMessage": f"FlyAway SMTP delivery failed for {profile_id}; see the Send Email node output.",
    })
    for source, target in [
        (render, use_email), (use_email, claim), (claim, claimed), (claimed, smtp),
        (smtp, delivered), (delivered, local), (undelivered, email_error),
    ]:
        connect(source, target)
    connect(use_email, local, 1)
    connect(claimed, local, 1)
    connect(smtp, undelivered, 1)
    return profile, local


def monitor():
    # One submission holds all profile/provider IDs. No per-item .first() loss
    # and no provider requests from the poll or the catch-up skip branch.
    start = http("Submit Daily Batch", (240, 100), f"{base}/monitor",
                 "={{ JSON.stringify({source: $('Daily Schedule').isExecuted ? 'schedule' : 'manual'}) }}")
    follow = condition("New Searches?", (470, 100), "={{ $json.follow }}")
    skip = node("Nothing Due", "noOp", 1, (720, 340), {})
    poll = http("Collect All Providers", (720, 0),
                f"={base}{{{{ $('Submit Daily Batch').first().json.report_path }}}}")
    running = condition("Batch Still Running?", (960, 0), "={{ $json.provisional }}")
    wait = node("Wait for Batch", "wait", 1.1, (960, -240),
                {"resume": "timeInterval", "amount": "={{ $json.poll_seconds }}", "unit": "seconds"},
                webhookId=str(uuid5(NAMESPACE_URL, "flyaway:wait:monitor")))
    report = node("Consolidated Daily Report", "code", 2, (1220, 100), {
        "jsCode": """const result = $input.first().json;
const skipped = $('Submit Daily Batch').first().json.skipped;
return [{json: {...result, skipped, text: [result.text, ...skipped].join('\\n')}}];""",
    })
    for source, target in [(daily, start), (manual, start), (start, follow), (follow, poll),
                           (poll, running), (running, wait), (wait, poll)]:
        connect(source, target)
    connect(follow, skip, 1)
    connect(running, report, 1)


use_monitor = trial and all(config["profiles"][p].get("notifications", {}).get("channel", "local") == "local"
                            for p in profiles)
if use_monitor:
    monitor()
else:
    previous = [daily, manual]
    for index, profile_id in enumerate(profiles):
        profile, report = add_search(profile_id, 100 + 620 * index)
        for trigger in previous:
            connect(trigger, profile)
        previous = [report]

workflow = {
    "id": workflow_id, "name": "FlyAway — daily flight monitoring", "active": False,
    "nodes": nodes, "connections": connections, "pinData": {},
    "settings": {
        "executionOrder": "v1", "timezone": schedule["timezone"],
        "executionTimeout": 17 * 3600 if use_monitor else 4500,
        "saveDataErrorExecution": "all", "saveDataSuccessExecution": "all", "saveManualExecutions": True,
    },
}
target = ROOT / "n8n" / "flyaway.json"
target.parent.mkdir(exist_ok=True)
target.write_text(json.dumps(workflow, indent=2, ensure_ascii=False) + "\n")
