"""Generate the three linked n8n graphs. The demo changes ingress and transport only."""

from uuid import NAMESPACE_URL, uuid5

BASE = "http://flyaway:8000"
NOTIFY = "FlyAwayNotify"
ERROR = "FlyAwayErrors"


def uid(name):
    return str(uuid5(NAMESPACE_URL, f"flyaway:{name}"))


def expression(value):
    return "={{ " + value + " }}"


def rule(left, right=None):
    operator = (
        {"type": "boolean", "operation": "true", "singleValue": True}
        if right is None
        else {"type": "string", "operation": "equals"}
    )
    return {
        "options": {"caseSensitive": True, "leftValue": "", "typeValidation": "strict", "version": 2},
        "conditions": [
            {
                "id": uid(f"{left}:{right}"),
                "leftValue": expression(left),
                "rightValue": right or "",
                "operator": operator,
            }
        ],
        "combinator": "and",
    }


class Graph:
    def __init__(self, identifier, title, timezone, demo, **settings):
        self.demo = demo
        self.nodes = []
        self.edges = {}
        self.workflow = {
            "id": identifier,
            "name": ("FlyAway DEMO · " if demo else "FlyAway · ") + title,
            "active": False,
            "nodes": self.nodes,
            "connections": self.edges,
            "pinData": {},
            "settings": {
                "executionOrder": "v1",
                "timezone": timezone,
                "executionTimeout": 120,
                "saveDataErrorExecution": "all",
                "saveDataSuccessExecution": "all",
                "saveManualExecutions": True,
                **settings,
            },
        }

    def node(self, name, kind, version, x, y, params=None, **options):
        self.nodes.append(
            {
                "id": uid(name),
                "name": name,
                "type": "n8n-nodes-base." + kind,
                "typeVersion": version,
                "position": [x, y],
                "parameters": params or {},
                **options,
            }
        )
        return name

    def link(self, source, *targets):
        self.edges[source] = {"main": [[{"node": target, "type": "main", "index": 0}] for target in targets]}

    def note(self, title, text, x, width, color=5, y=-460):
        self.node(
            title,
            "stickyNote",
            1,
            x,
            y,
            {"content": f"### {title}\n{text}", "width": width, "height": 140, "color": color},
        )

    def http(self, name, x, y, path, body=None, retry=False):
        url = f"={BASE}{path}" if "{{" in path else BASE + path
        params = {"url": url, "options": {"timeout": 15000}}
        if body:
            params.update(
                method="POST", sendBody=True, specifyBody="json", jsonBody=expression("JSON.stringify(" + body + ")")
            )
        options = {"retryOnFail": True, "maxTries": 3, "waitBetweenTries": 3000} if retry else {}
        return self.node(name, "httpRequest", 4.2, x, y, params, **options)

    def branch(self, name, x, y, test):
        return self.node(name, "if", 2.2, x, y, {"conditions": rule(test), "options": {}})

    def edit(self, name, x, y, **values):
        return self.node(
            name,
            "set",
            3.4,
            x,
            y,
            {
                "assignments": {
                    "assignments": [
                        {"id": uid(name + key), "name": key, "type": "string", "value": val}
                        for key, val in values.items()
                    ]
                },
                "includeOtherFields": True,
                "options": {},
            },
        )

    def email(self, name, x, y, subject, text, *, fail_branch=False):
        options = {}
        if self.demo:
            options["credentials"] = {"smtp": {"id": "FlyAwayMailpit", "name": "Demo inbox"}}
        if fail_branch:
            options["onError"] = "continueErrorOutput"
        return self.node(
            name,
            "emailSend",
            2.1,
            x,
            y,
            {
                "fromEmail": expression("$json.email_from"),
                "toEmail": expression("$json.email_to"),
                "subject": expression(subject),
                "emailFormat": "text",
                "text": expression(text),
                "options": {"appendAttribution": False},
            },
            **options,
        )


def monitoring(intervals, zone, demo):
    g = Graph(
        "FlyAwayDaily2027",
        "Daily monitoring",
        zone,
        demo,
        errorWorkflow=ERROR,
        executionTimeout=180 if demo else 17 * 3600,
    )
    if demo:
        trigger = g.node(
            "Run Scenario",
            "webhook",
            2.1,
            0,
            -100,
            {
                "httpMethod": "POST",
                "path": "flyaway-demo",
                "responseMode": "lastNode",
                "options": {},
            },
            webhookId=uid("demo"),
        )
        body = "{source:'schedule', scenario:$json.body?.scenario || 'opportunity'}"
    else:
        trigger = g.node("Daily Schedule", "scheduleTrigger", 1.2, 0, -100, {"rule": {"interval": intervals}})
        body = "{source: $('Daily Schedule').isExecuted ? 'schedule' : 'manual'}"
    manual = g.node("Manual Search", "manualTrigger", 1, 0, 120)
    submit = g.http("Submit Daily Batch", 220, 0, "/monitor", body)
    follow = g.branch("Report Due?", 440, 0, "$json.follow || $json.recover")
    skip = g.node("Nothing Due", "noOp", 1, 660, 240)
    poll = g.http("Collect All Providers", 660, 0, "{{ $('Submit Daily Batch').first().json.report_path }}", retry=True)
    running = g.branch("Batch Still Running?", 880, 0, "$json.provisional")
    wait = g.node(
        "Wait for Batch",
        "wait",
        1.1,
        880,
        -220,
        {
            "resume": "timeInterval",
            "amount": expression("$json.poll_seconds"),
            "unit": "seconds",
        },
        webhookId=uid("wait:monitor"),
    )
    switch = g.node(
        "Monitoring Outcome",
        "switch",
        3.2,
        1120,
        0,
        {
            "rules": {
                "values": [
                    {"conditions": rule("$json.status", status), "renameOutput": True, "outputKey": status}
                    for status in ("completed", "partial", "degraded")
                ]
            },
            "options": {"fallbackOutput": "extra", "renameFallbackOutput": "Escalate"},
        },
    )
    opportunity = g.branch(
        "Worth Checking?", 1350, -180, "$json.live_target_queries > 0 || $json.signals.material_drops > 0"
    )
    deal = g.edit(
        "Fare Opportunity",
        1580,
        -240,
        headline=expression(
            "$json.signals.verified ? 'Verified match' : $json.live_target_queries ? "
            "'Displayed fare within budget · check bags and checkout' : 'Significant price drop'"
        ),
    )
    summary = g.edit("Daily Summary", 1580, -60, headline="Daily summary")
    warning = g.edit(
        "Coverage Warning",
        1580,
        120,
        headline=expression(
            "($json.status === 'partial' ? 'Partial coverage' : 'Provider degraded') + "
            "($json.live_target_queries ? ' · fare to check' : '')"
        ),
    )
    escalation = g.edit("Operational Alert", 1580, 300, headline=expression("'Monitoring ' + $json.status"))
    prepare = g.node(
        "Prepare Notification",
        "code",
        2,
        1820,
        0,
        {
            "jsCode": """const r = $input.first().json;
const batch = $('Submit Daily Batch').first().json;
const prefix = r.synthetic ? '[DEMO] ' : '';
const subject = `${prefix}FlyAway · ${r.headline} · ${r.day}`;
const text = `${subject}\\n\\n${r.text}\\n\\nReport ${batch.batch_id}`;
return [{json: {batch_id: batch.batch_id, subject, text, status: r.status, report: r}}];"""
        },
    )
    send = g.node(
        "Notify Once",
        "executeWorkflow",
        1.3,
        2040,
        0,
        {
            "workflowId": {"__rl": True, "value": NOTIFY, "mode": "id"},
            "options": {"waitForSubWorkflow": True},
        },
    )
    failed = g.branch(
        "Escalation Required?",
        2260,
        0,
        "$json.status === 'delivered' && !['completed','partial','degraded'].includes("
        "$('Prepare Notification').first().json.status)",
    )
    error = g.node(
        "Monitoring Failed",
        "stopAndError",
        1,
        2480,
        -160,
        {"errorMessage": expression("$('Prepare Notification').first().json.subject")},
    )
    report = g.node(
        "Consolidated Daily Report",
        "code",
        2,
        2480,
        100,
        {
            "jsCode": """const delivery = $input.first().json;
const report = $('Prepare Notification').first().json.report;
return [{json: {...report, delivery: delivery.status}}];"""
        },
    )
    for source, targets in [
        (trigger, [submit]),
        (manual, [submit]),
        (submit, [follow]),
        (follow, [poll, skip]),
        (poll, [running]),
        (running, [wait, switch]),
        (wait, [poll]),
        (switch, [opportunity, warning, warning, escalation]),
        (opportunity, [deal, summary]),
        (deal, [prepare]),
        (summary, [prepare]),
        (warning, [prepare]),
        (escalation, [prepare]),
        (prepare, [send]),
        (send, [failed]),
        (failed, [error, report]),
    ]:
        g.link(source, *targets)
    g.note(
        "01 · Start once",
        "Synthetic providers only. POST a scenario or run the €340 example manually."
        if demo
        else "08:00 Shanghai + catch-up checks. Manual runs use live profiles only.",
        -40,
        610,
    )
    g.note("02 · Wait safely", "Poll the saved batch ID. During an outage the worker sets the next check.", 610, 460, 4)
    g.note(
        "03 · Decide",
        "A cached quote is never a confirmed offer. Missing coverage always gets a warning.",
        1110,
        620,
        6,
    )
    g.note(
        "04 · Deliver", "Claim once in a sub-workflow. Technical errors trigger the operator workflow.", 1770, 870, 3
    )
    return g.workflow


def notifications(zone, demo, smtp):
    g = Graph(NOTIFY, "Notifications", zone, demo)
    start = g.node("Report", "executeWorkflowTrigger", 1.1, 0, 0, {"inputSource": "passthrough"})
    claim = g.http("Claim Once", 220, 0, "/batches/{{ $json.batch_id }}/claim", "{}")
    claimed = g.branch("Claimed?", 440, 0, "$json.claimed")
    skip = g.edit("Already Handled", 660, 220, status="duplicate")
    path = "/batches/{{ $('Report').first().json.batch_id }}/outcome"

    def outcome(status, y):
        return g.http(
            "Record " + status.title(),
            1100,
            y,
            path,
            "{claim: $('Claim Once').first().json.claim, status: '" + status + "'}",
            retry=True,
        )

    delivered = outcome("delivered", -120)
    local = g.branch("Local Report?", 660, -60, "$json.channel === 'local'")
    if smtp:
        send = g.email(
            "Send Summary",
            880,
            80,
            "$('Report').first().json.subject",
            "$('Report').first().json.text",
            fail_branch=True,
        )
        failure = outcome("failed", 160)
        stop = g.node(
            "Delivery Failed",
            "stopAndError",
            1,
            1320,
            160,
            {"errorMessage": "SMTP delivery uncertain. Check the outbox and mail receipts before retrying."},
        )
        g.link(send, delivered, failure)
        g.link(failure, stop)
    else:
        send = g.node(
            "SMTP Not Configured",
            "stopAndError",
            1,
            880,
            120,
            {"errorMessage": "Generate the SMTP workflow and configure the n8n credential."},
        )
    g.link(start, claim)
    g.link(claim, claimed)
    g.link(claimed, local, skip)
    g.link(local, delivered, send)
    g.note(
        "One claim per batch",
        "A second poller cannot send twice. Inspect unresolved claims in /outbox.",
        -20,
        650,
        y=-300,
    )
    g.note(
        "Delivery receipt",
        "Only the receipt can be retried automatically. Never repeat an uncertain SMTP send.",
        660,
        750,
        4,
        y=-350,
    )
    return g.workflow


def errors(zone, demo, smtp):
    g = Graph(ERROR, "Error handler", zone, demo)
    start = g.node("Workflow Error", "errorTrigger", 1, 0, 0)
    incident = g.edit(
        "Operator Incident",
        240,
        0,
        incident=expression(
            "`FlyAway · ${$json.workflow?.name ?? 'Monitoring'} · execution ${$json.execution?.id ?? 'trigger'}"
            " · ${$json.execution?.lastNodeExecuted ?? 'startup'} failed. Inspect n8n and /outbox.`"
        ),
    )
    g.link(start, incident)
    if smtp:
        needs_mail = g.branch("Technical Failure?", 460, 0, "$json.execution?.lastNodeExecuted !== 'Monitoring Failed'")
        settings = g.http("Operator Settings", 680, 0, "/monitor-delivery", retry=True)
        send = g.email(
            "Notify Operator",
            900,
            0,
            "'FlyAway · operator action required'",
            "$('Operator Incident').first().json.incident",
        )
        saved = g.node("Already Notified", "noOp", 1, 680, 190)
        g.link(incident, needs_mail)
        g.link(needs_mail, settings, saved)
        g.link(settings, send)
    g.note(
        "Incident response",
        "Automatic executions only. Send a short reference, not the upstream payload.",
        -20,
        650,
        3,
        y=-250,
    )
    return g.workflow


def generate(intervals, zone, demo, email):
    return {
        "errors": errors(zone, demo, demo or email),
        "notifications": notifications(zone, demo, demo or email),
        "flyaway": monitoring(intervals, zone, demo),
    }
