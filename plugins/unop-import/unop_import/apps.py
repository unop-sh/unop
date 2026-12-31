"""The usual operations of known products as HTTP requests. The importers use them for the ready-made nodes of a source.

In a path and a body, {name} is a value of the node. A key of a body without a value goes away. In an undo, <name> is a value of the answer.
"""

from typing import Any, NamedTuple


class Action(NamedTuple):
    connection: str
    method: str
    path: str
    body: Any = None
    needs: tuple[str, ...] = ()
    undo: tuple[str, str, str] | None = None  # the method, the path, and more arguments
    query: Any = None
    form: bool = False
    irreversible: bool = False


BASES = {"slack": "https://slack.com", "jira": "https://your-site.atlassian.net", "github": "https://api.github.com", "gitlab": "https://gitlab.com", "teams": "https://graph.microsoft.com",
         "discord": "https://discord.com", "pagerduty": "https://api.pagerduty.com", "servicenow": "https://your-instance.service-now.com", "zendesk": "https://your-subdomain.zendesk.com",
         "notion": "https://api.notion.com", "airtable": "https://api.airtable.com", "google-sheets": "https://sheets.googleapis.com", "hubspot": "https://api.hubapi.com",
         "twilio": "https://api.twilio.com", "todoist": "https://api.todoist.com", "datadog": "https://api.datadoghq.com", "pagerduty-events": "https://events.pagerduty.com", "asana": "https://app.asana.com",
         "trello": "https://api.trello.com"}


def _document(name: str) -> dict[str, Any]:
    """A plain text in the document format of Jira Cloud."""
    return {"type": "doc", "version": 1, "content": [{"type": "paragraph", "content": [{"type": "text", "text": name}]}]}


ACTIONS = {
    "slack.message": Action("slack", "POST", "/api/chat.postMessage", {"channel": "{channel}", "text": "{text}"}, ("channel", "text"),
                            ("POST", "/api/chat.delete", ', json={"channel": data["channel"], "ts": data["ts"]}')),
    "jira.issue": Action("jira", "POST", "/rest/api/3/issue", {"fields": {"project": {"key": "{project}"}, "issuetype": {"name": "{kind}"}, "summary": "{summary}", "description": _document("{text}")}},
                         ("project", "summary"), ("DELETE", "/rest/api/3/issue/<key>", "")),
    "jira.comment": Action("jira", "POST", "/rest/api/3/issue/{issue}/comment", {"body": _document("{text}")}, ("issue", "text")),
    "jira.edit": Action("jira", "PUT", "/rest/api/3/issue/{issue}", {"fields": "{fields}"}, ("issue", "fields")),
    "jira.assign": Action("jira", "PUT", "/rest/api/3/issue/{issue}/assignee", {"accountId": "{user}"}, ("issue", "user")),
    "jira.get": Action("jira", "GET", "/rest/api/3/issue/{issue}", None, ("issue",)),
    "github.issue": Action("github", "POST", "/repos/{owner}/{repo}/issues", {"title": "{title}", "body": "{text}", "labels": "{labels}"}, ("owner", "repo", "title"),
                           ("PATCH", "/repos/{owner}/{repo}/issues/<number>", ', json={"state": "closed"}')),
    "github.comment": Action("github", "POST", "/repos/{owner}/{repo}/issues/{issue}/comments", {"body": "{text}"}, ("owner", "repo", "issue", "text"),
                             ("DELETE", "/repos/{owner}/{repo}/issues/comments/<id>", "")),
    "github.file": Action("github", "GET", "/repos/{owner}/{repo}/contents/{file}", None, ("owner", "repo", "file")),
    "teams.message": Action("teams", "POST", "/v1.0/teams/{team}/channels/{channel}/messages", {"body": {"content": "{text}"}}, ("team", "channel", "text")),
    "discord.message": Action("discord", "POST", "/api/v10/channels/{channel}/messages", {"content": "{text}"}, ("channel", "text"), ("DELETE", "/api/v10/channels/{channel}/messages/<id>", "")),
    "pagerduty.event": Action("pagerduty-events", "POST", "/v2/enqueue", {"event_action": "trigger", "routing_key": "{key}", "payload": {"summary": "{text}", "source": "unop", "severity": "{severity}"}}, ("text",)),
    "servicenow.create": Action("servicenow", "POST", "/api/now/table/{table}", "{fields}", ("table", "fields"), ("DELETE", "/api/now/table/{table}/<sys_id>", "")),
    "zendesk.update": Action("zendesk", "PUT", "/api/v2/tickets/{ticket}.json", {"ticket": "{fields}"}, ("ticket", "fields")),
    "zendesk.create": Action("zendesk", "POST", "/api/v2/tickets.json", {"ticket": "{fields}"}, ("fields",)),
    "notion.page": Action("notion", "POST", "/v1/pages", {"parent": {"database_id": "{database}"}, "properties": "{fields}"}, ("database", "fields"), ("PATCH", "/v1/pages/<id>", ', json={"archived": True}')),
    "airtable.create": Action("airtable", "POST", "/v0/{base}/{table}", {"fields": "{fields}"}, ("base", "table", "fields"), ("DELETE", "/v0/{base}/{table}/<id>", "")),
    "sheets.append": Action("google-sheets", "POST", "/v4/spreadsheets/{document}/values/{sheet}:append", {"values": ["{row}"]}, ("document", "sheet", "row"), query={"valueInputOption": "USER_ENTERED"}),
    "sheets.read": Action("google-sheets", "GET", "/v4/spreadsheets/{document}/values/{sheet}", None, ("document", "sheet")),
    "hubspot.contact": Action("hubspot", "POST", "/crm/v3/objects/contacts", {"properties": "{fields}"}, ("fields",), ("DELETE", "/crm/v3/objects/contacts/<id>", "")),
    "twilio.sms": Action("twilio", "POST", "/2010-04-01/Accounts/{account}/Messages.json", {"To": "{to}", "From": "{sender}", "Body": "{text}"}, ("account", "to", "text"), form=True, irreversible=True),
    "todoist.create": Action("todoist", "POST", "/api/v1/tasks", {"content": "{text}", "description": "{details}", "project_id": "{project}"}, ("text",), ("DELETE", "/api/v1/tasks/<id>", "")),
    "todoist.list": Action("todoist", "GET", "/api/v1/tasks", None, (), query={"project_id": "{project}", "label": "{label}"}),
    "todoist.close": Action("todoist", "POST", "/api/v1/tasks/{task}/close", None, ("task",), ("POST", "/api/v1/tasks/{task}/reopen", "")),
    "datadog.event": Action("datadog", "POST", "/api/v1/events", {"title": "{title}", "text": "{text}"}, ("title", "text")),
    "mail.send": Action("mail", "SEND", "", None, ("to",)),
}
