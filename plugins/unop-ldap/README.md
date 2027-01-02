# unop-ldap

LDAP for `unop`: OpenLDAP, Active Directory, and other directories. Search users and groups. Change them after an approval, and with an undo.

It uses only the standard library of Python.

## Quick start

Paste this into an empty directory. It sends nothing: the answers come from `fixtures.json`. The last command shows the plan again: answer `y` to accept this version.

```bash
cat > config.toml <<'EOF'
[workflow]
name = "try-ldap"

[connections.directory]
type = "ldap"
base_url = "ldaps://ldap.example.com"
methods = ["SEARCH", "GROUP_ADD", "GROUP_REMOVE"]
paths = ["ou=people,dc=example,dc=com", "cn=vpn,ou=groups,dc=example,dc=com"]
secret_ref = "env://LDAP_LOGIN"
EOF
cat > workflow.py <<'EOF'
# /// script
# requires-python = ">=3.12"
# dependencies = ["unop", "unop-ldap"]
# ///
from unop import StepContext, Workflow

wf = Workflow()
PEOPLE = "ou=people,dc=example,dc=com"
VPN = "cn=vpn,ou=groups,dc=example,dc=com"


@wf.undo("remove_member")
async def remove_member(ctx: StepContext, member: str) -> None:
    await ctx.request("directory", "GROUP_REMOVE", VPN, member=member)


@wf.step("give_vpn")
async def give_vpn(ctx: StepContext) -> str:
    found = await ctx.request("directory", "SEARCH", PEOPLE, where={"mail": "ann@example.com"}, attributes=["cn", "mail"])
    [person] = found.body["entries"]
    added = await ctx.request("directory", "GROUP_ADD", VPN, member=person["dn"], undo="remove_member")
    if added.body["changed"]:
        ctx.record_undo(added.call_id, person["dn"])
    return person["dn"]
EOF
cat > fixtures.json <<'EOF'
{
  "SEARCH *": {"body": {"entries": [{"dn": "uid=ann,ou=people,dc=example,dc=com", "attributes": {"cn": ["Ann"]}}], "complete": true}},
  "GROUP_ADD *": {"body": {"changed": true}}
}
EOF
unop check workflow.py
unop run workflow.py --dry-run --fixtures fixtures.json
```

For a real run, set your own `base_url` and names, and put `USER:PASSWORD` into the variable `LDAP_LOGIN`. Then use `unop run workflow.py`.

`USER` is a name such as `cn=unop,ou=services,dc=example,dc=com`. For Active Directory, `unop@example.com` also works. Give this user only the rights that the workflow needs.

## Requests

The path is the name (DN) of an entry.

| Request | Arguments | Answer (`.body`) |
| --- | --- | --- |
| `SEARCH` a name and all below it | `where` or `filter`, `scope`, `attributes`, `limit` | `entries`: a list with `dn` and `attributes`, and `complete` |
| `ADD` an entry | `attributes` | `dn` |
| `MODIFY` an entry | `replace`, `add`, `remove` | `dn`, and `before`: the values from before |
| `DELETE` an entry | None | `dn`, and `before` |
| `GROUP_ADD`, `GROUP_REMOVE` | `member`, `attribute` (default `member`) | `changed`: `False` if the group already was as you want it |

- `SEARCH` only reads. All others ask a person.
- `where={"mail": address}` compares one or more values, and each character in them is only a character. For more, use `filter="(&(objectClass=person)(mail=*@example.com))"`.
- `scope` is `sub` (default), `one`, or `base`. `limit` is 1000 by default. `complete` is `False` if there are more entries.
- Each attribute is a list of texts. A value that is not a text is `{"base64": "..."}`, and you can write it in the same way.
- `replace={"title": []}` removes an attribute.

A value from a different system can have special characters. Use the functions for it, then it cannot change the place or the filter:

```python
from unop_ldap import escape, escape_dn

name = f"uid={escape_dn('smith, ann')},ou=people,dc=example,dc=com"
query = f"(|(uid={escape('a*b')})(mail=*@example.com))"
```

## Undo

Use `before` as it is. This handler puts back each `MODIFY`:

```python
from unop import StepContext, Workflow

wf = Workflow()


@wf.undo("put_back")
async def put_back(ctx: StepContext, data: dict) -> None:
    await ctx.request("directory", "MODIFY", data["dn"], replace=data["before"])


@wf.step("new_title")
async def new_title(ctx: StepContext) -> None:
    changed = await ctx.request("directory", "MODIFY", "uid=ann,ou=people,dc=example,dc=com", replace={"title": "Engineer"}, undo="put_back")
    ctx.record_undo(changed.call_id, {"dn": changed.body["dn"], "before": changed.body["before"]})
```

A `DELETE` cannot be undone completely: a new entry has no password, no groups, and a different ID. It is better to disable a user with `MODIFY`.

## What a workflow can reach

```toml
[connections.directory]
type = "ldap"
base_url = "ldaps://ldap.example.com"
methods = ["SEARCH", "MODIFY"]
paths = ["ou=people,dc=example,dc=com", "*,ou=people,dc=example,dc=com"]
secret_ref = "env://LDAP_LOGIN"

[plugins.ldap]
read = ["cn", "mail", "title", "memberOf"]
write = ["title", "description"]
```

- `paths` has the places. `*,ou=people,dc=example,dc=com` permits all entries below `people`. Write the attributes in small letters (`ou=`, not `OU=`), and no space after a comma: unop changes each name to this form before it looks at the rule. The values stay as they are, thus `ou=People` and `ou=people` are different for a rule.
- `read` has the attributes that a workflow can see. A filter can use only these too. The default has the usual ones, such as `cn`, `mail`, `memberOf`, and `sAMAccountName`.
- `write` has the attributes for `ADD` and `MODIFY`. It is empty by default. For `ADD`, it also needs `objectClass`. A workflow also sees the old value of an attribute that it changes.
- `GROUP_ADD` and `GROUP_REMOVE` change only the members, and do not need `write`.
- unop never reads or changes a password, because its journal would keep it.

The operator writes these tables into `policy.toml` to fix them for all workflows.

## TLS

| `base_url` | Connection |
| --- | --- |
| `ldaps://HOST` | TLS from the start, port 636 |
| `ldap://HOST` | Port 389, then StartTLS. Without TLS, unop sends no login |

unop checks the certificate and the name of the server. For a private CA, set `ca_file`. A directory on this computer can work without TLS: `starttls = false`. For your own network, the operator must also set `allow_insecure_ldap = true`.

## Reference

| Key in `[plugins.ldap]` | Default |
| --- | --- |
| `read` | The usual attributes of users and groups |
| `write` | Empty |
| `ca_file` | None. A PEM file for a private CA |
| `starttls` | `true`, for `ldap://` |
| `allow_insecure_ldap` | `false`. In an operator file only |

- unop reads page by page, thus it gets more than the 1000 entries that Active Directory gives in one answer.
- Active Directory gives at most 1500 members of a large group in one answer, under the name `member;range=0-1499`. For all members, search the users: `filter="(memberOf=cn=vpn,ou=groups,dc=example,dc=com)"`.
- unop does not follow a reference to a different server. The answer has it in `elsewhere`.
- If the connection breaks during a change, the result is `unknown`, and the run stops for a person.
- Not supported: Kerberos, a login with a certificate, a move to a different place (`MODDN`), and names with more than one attribute in a part (`cn=ann+uid=7`).
