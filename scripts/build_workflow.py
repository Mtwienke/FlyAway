"""Generate the importable workflow (including schedule/time zone) from the project config."""
import json
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

ROOT = Path(__file__).resolve().parents[1]
workflow_id = "FlyAwayDaily2027"
schedule = json.loads((ROOT / "config" / "profiles.json").read_text())["default_schedule"]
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


daily = node("Daily Schedule", "scheduleTrigger", 1.2, (0, 0), {
    "rule": {"interval": [{"field": "cronExpression", "expression": schedule["cron"]}]},
})
manual = node("Manual Test", "manualTrigger", 1, (0, 200), {})
workflow_error = node("Workflow Error", "stopAndError", 1, (1480, 520), {
    "errorMessage": "={{ 'FlyAway workflow error: ' + ($json.error?.message || $json.message || JSON.stringify($json.error || $json)) }}"
})
profile = http("Load Search Profile", (220, 100), f"{base}/profiles/default")
start = http("Start Search", (440, 100), f"{base}/jobs",
             "={{ JSON.stringify({profile: $json.id, source: $('Daily Schedule').isExecuted ? 'schedule' : 'manual', "
             "...($('Daily Schedule').isExecuted ? {} : {max_requests: 2})}) }}")
job = "{{ $('Start Search').first().json.id }}"
poll = http("Poll Status", (660, 100), f"={base}/jobs/{job}")
running = condition("Job Still Running?", (880, 100), "={{ ['queued', 'running'].includes($json.state) }}")
wait = node("Wait 10 Seconds", "wait", 1.1, (1100, -180), {"resume": "timeInterval", "amount": 10, "unit": "seconds"}, webhookId=str(uuid5(NAMESPACE_URL, "flyaway:wait")))
retrieve = http("Retrieve Report", (1100, 100), f"={base}/jobs/{job}/result")
render = node("Evaluate Notifications and Format Report", "code", 2, (1320, 100), {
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
connect(render, workflow_error, 1)
use_email = condition("Email Configured and Due?", (1540, 100), "={{ $json.email === true }}")
local = node("Local Report", "noOp", 1, (1780, 300), {})
claim = http("Claim Email Once", (1780, -20), f"={base}/jobs/{job}/email/claim", "={{ '{}' }}")
claimed = condition("Email Claimed?", (2000, -20), "={{ $json.ids.length > 0 }}")
smtp = node("Send Email (configure SMTP)", "emailSend", 2.1, (2220, -120), {
    "fromEmail": "={{ $('Load Search Profile').first().json.profile.notifications.email_from }}",
    "toEmail": "={{ $('Load Search Profile').first().json.profile.notifications.email_to }}",
    "subject": "={{ $('Evaluate Notifications and Format Report').first().json.subject }}",
    "emailFormat": "text", "text": "={{ $json.text }}", "options": {"appendAttribution": False},
}, onError="continueErrorOutput")
delivered = http("Record Delivery", (2440, -220), f"={base}/jobs/{job}/email/outcome",
                 "={{ JSON.stringify({ids: $('Claim Email Once').first().json.ids, status: 'delivered'}) }}")
undelivered = http("Record Email Error", (2440, -20), f"={base}/jobs/{job}/email/outcome",
                   "={{ JSON.stringify({ids: $('Claim Email Once').first().json.ids, status: 'failed'}) }}")
email_error = node("Email Delivery Failed", "stopAndError", 1, (2660, -20), {
    "errorMessage": "FlyAway SMTP delivery failed; see the Send Email node output.",
})
for source, target in [
    (daily, profile), (manual, profile), (profile, start), (start, poll), (poll, running), (running, wait),
    (wait, poll), (retrieve, render), (render, use_email), (use_email, claim), (claim, claimed), (claimed, smtp),
    (smtp, delivered), (delivered, local), (undelivered, email_error),
]:
    connect(source, target)
connect(running, retrieve, 1)
connect(use_email, local, 1)
connect(claimed, local, 1)
connect(smtp, undelivered, 1)

workflow = {
    "id": workflow_id, "name": "FlyAway — daily flight monitoring", "active": False,
    "nodes": nodes, "connections": connections, "pinData": {},
    "settings": {
        "executionOrder": "v1", "timezone": schedule["timezone"], "executionTimeout": 4500,
        "saveDataErrorExecution": "all", "saveDataSuccessExecution": "all", "saveManualExecutions": True,
    },
}
target = ROOT / "n8n" / "flyaway.json"
target.parent.mkdir(exist_ok=True)
target.write_text(json.dumps(workflow, indent=2, ensure_ascii=False) + "\n")
