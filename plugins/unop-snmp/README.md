# unop-snmp

SNMP for `unop`. Read values of switches, routers, printers, and power supplies, change one value after an approval, and start a run from a trap.

It has version 3 with SHA-2 and AES-128, and version 2c. It needs no MIB files and no other program.

## Quick start

Paste this into an empty directory. It sends nothing: the answers come from `fixtures.json`. The last command shows the plan again: answer `y` to accept this version.

```bash
cat > config.toml <<'EOF'
[workflow]
name = "try-snmp"

[connections.switch]
type = "snmp"
base_url = "snmp://switch-1.example.com"
methods = ["GET", "SET"]
paths = ["1.3.6.1.2.1.2.2.1.7.*", "1.3.6.1.2.1.2.2.1.8.*"]
secret_ref = "env://SNMP_LOGIN"
EOF
cat > workflow.py <<'EOF'
# /// script
# requires-python = ">=3.12"
# dependencies = ["unop", "unop-snmp"]
# ///
from unop import StepContext, Workflow

wf = Workflow()
ADMIN = "1.3.6.1.2.1.2.2.1.7.12"  # ifAdminStatus of port 12: 1 is up, 2 is down
STATUS = "1.3.6.1.2.1.2.2.1.8.12"  # ifOperStatus of port 12


@wf.undo("put_back")
async def put_back(ctx: StepContext, before: dict) -> None:
    await ctx.request("switch", "SET", before["oid"], type=before["type"], value=before["value"])


@wf.step("port_up")
async def port_up(ctx: StepContext) -> str:
    if (await ctx.request("switch", "GET", STATUS)).body["value"] == 1:
        return "port 12 works"
    changed = await ctx.request("switch", "SET", ADMIN, type="int", value=1, undo="put_back")
    ctx.record_undo(changed.call_id, changed.body["before"])
    return "port 12 is on"
EOF
cat > fixtures.json <<'EOF'
{
  "GET *": {"body": {"oid": "1.3.6.1.2.1.2.2.1.8.12", "type": "int", "value": 2}},
  "SET *": {"body": {"before": {"oid": "1.3.6.1.2.1.2.2.1.7.12", "type": "int", "value": 2}}}
}
EOF
unop check workflow.py
unop run workflow.py --dry-run --fixtures fixtures.json
```

For a real run, set your own `base_url`, and put `USER:AUTH_PASSWORD:AES_PASSWORD` into the variable `SNMP_LOGIN`. Then use `unop run workflow.py`.

## Read and set values

| Request | Arguments | Answer (`.body`) |
| --- | --- | --- |
| `GET` an OID | None | `oid`, `type`, `value`. If the device has no such value: the type `missing` |
| `WALK` a part of the tree | `limit` (default 1000) | `values`, a list of such rows, and `complete`: `False` if `limit` stopped it |
| `SET` an OID | `value`, `type` | `oid`, `type`, `value`, and `before`, the row from before the change |

- Write an OID as numbers. The documents of the device have them, and `snmptranslate -On NAME` shows them.
- `GET` and `WALK` only read. `SET` asks a person.
- In `paths`, end a part of the tree with `.*`: `1.3.6.1.2.1.2.*` permits all values of the interfaces. Without the last dot, `1.3.6.1.2.1.2*` also permits `1.3.6.1.2.1.25`.
- `WALK` never returns a value outside of its OID. To permit it, `paths` must have the start: `"1.3.6.1.2.1.2.2"`, or `"1.3.6.1.2.1.2.*"` for all below `1.3.6.1.2.1.2`.
- Types: `int`, `string`, `hex`, `oid`, `ip`, `counter`, `gauge`, `ticks`, `counter64`, `opaque`. A text that is not plain is `hex`, such as the MAC address `"001a2b3c4d5e"`.

A read asks again if no answer comes, because UDP can lose a packet. unop sends a `SET` one time only. If its answer is lost, unop reads the value: is it the new one, the change is done. If not, the result is `unknown`, and the run stops for a person.

## The login

| Version | `secret_ref` has | On the network |
| --- | --- | --- |
| `"3"` (default) | `USER:AUTH_PASSWORD:AES_PASSWORD` | Signed and encrypted |
| `"3"` | `USER:AUTH_PASSWORD` | Signed. All can read the values |
| `"2c"` | The community | All can read the community, and then use it |

```toml
[plugins.snmp]
version = "3"
auth = "sha256"
```

`auth` can be `sha256`, `sha512`, `sha384`, `sha224`, `sha`, or `md5`. It must be the one of the device. Each password has 8 characters or more. The part `AUTH_PASSWORD` cannot have a colon.

Version 2c sends its community as plain text. unop refuses that, except to this computer. For your own network, the operator permits it in `policy.toml`:

```toml
[plugins.snmp]
version = "2c"
allow_insecure_snmp = true
```

## Start a run for each trap

```toml
trigger = "snmp-trap"

[workflow]
name = "link-down"

[plugins.snmp-trap]
listen = "0.0.0.0:1162"
sources = ["10.0.5.0/24"]
traps = ["1.3.6.1.6.3.1.1.5.3"]
secret_ref = "env://TRAP_LOGIN"
```

```bash
unop listen workflow.py
```

The workflow gets the trap as `ctx.vars["event"]`:

| Key | Example |
| --- | --- |
| `trap`, `name` | `"1.3.6.1.6.3.1.1.5.3"`, `"linkDown"`. `name` is `None` for a trap that is not one of the six standard ones |
| `values` | `[{"oid": "1.3.6.1.2.1.2.2.1.1.12", "type": "int", "value": 12}]` |
| `uptime` | Hundredths of a second since the device started |
| `sender` | The address that sent it |

- unop accepts a trap only from an address in `sources`, with the correct user or community, and with an OID in `traps`. An empty list `traps` permits all.
- With version 3, unop also refuses a trap that somebody recorded and sends again. With version 2c, an address in a UDP packet can be false. Use version 3 for a workflow that changes something important.
- `version = "2c"` also accepts traps of version 1, and it answers an inform. An inform of version 3 is not supported: let the device send traps.
- A trap starts only a workflow that you accepted, and it never approves an action.
- One run works at a time, and 1000 traps can wait. If more come, unop drops them and shows the number. A trap is lost while `unop listen` does not run.
- A user without special rights cannot open port 162. Use 1162, and let the devices or the firewall send the traps there.

## Reference

| Key in `[plugins.snmp]` | Default |
| --- | --- |
| `version`, `auth` | `"3"`, `"sha256"` |
| `allow_insecure_snmp` | `false`. In an operator file only |

| Key in `[plugins.snmp-trap]` | Default |
| --- | --- |
| `listen` | `127.0.0.1:1162` |
| `sources`, `traps` | Empty. `sources` is necessary if other computers can send to the address |
| `version`, `auth`, `secret_ref` | `"3"`, `"sha256"`, none |

Not supported: version 1 for `GET` and `SET`, DES, AES with 192 or 256 bits, context names, and IPv6 addresses in `base_url`.
