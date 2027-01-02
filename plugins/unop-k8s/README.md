# unop-k8s

`connection:k8s` changes a Kubernetes cluster with rules for each namespace, kind, name, and verb. It uses your `kubectl`.

## Quick start

Paste this into an empty directory. It sends nothing: the answers come from `fixtures.json`. The last command shows the plan again: answer `y` to accept this version.

```bash
cat > config.toml <<'EOF'
[workflow]
name = "try-k8s"

[connections.cluster]
type = "k8s"
base_url = "k8s://prod"
methods = ["GET"]
paths = ["shop/deployment/web"]
EOF
cat > workflow.py <<'EOF'
# /// script
# requires-python = ">=3.12"
# dependencies = ["unop", "unop-k8s"]
# ///
from unop import StepContext, Workflow

wf = Workflow()


@wf.step("replicas")
async def replicas(ctx: StepContext) -> int:
    reply = await ctx.request("cluster", "GET", "shop/deployment/web")
    return int(reply.body["spec"]["replicas"])
EOF
echo '{"GET *": {"body": {"spec": {"replicas": 3}}}}' > fixtures.json
unop check workflow.py
unop run workflow.py --dry-run --fixtures fixtures.json
```

For a real run, replace `prod` with a context of `kubectl config get-contexts`, then use `unop run workflow.py`.

## Reference

```toml
# ~/.config/unop/policy.toml
[connections.cluster]
type = "k8s"
base_url = "k8s://prod"
methods = ["GET", "LIST", "LOGS", "SCALE"]
paths = ["shop/deployment/web", "shop/pod/*", "shop/pods"]
```

`prod` is a context of your kubeconfig. The name can contain letters, digits, `.`, `_`, and `-`: use `kubectl config rename-context` for another name.
To use a separate kubeconfig, set `secret_ref` to a secret that contains the complete file.

```python
@wf.undo("unscale")
async def unscale(ctx, data):
    await ctx.request("cluster", "SCALE", "shop/deployment/web", replicas=data["before"]["spec"]["replicas"], irreversible=True)

@wf.step("scale")
async def scale(ctx) -> int:
    reply = await ctx.request("cluster", "SCALE", "shop/deployment/web", undo="unscale", replicas=3)
    return reply.body["object"]["spec"]["replicas"]
```

| Operation | Path | Arguments |
| --- | --- | --- |
| `GET` | `NAMESPACE/KIND/NAME` | |
| `LIST` | `NAMESPACE/KIND` | `selector` |
| `LOGS` | `NAMESPACE/pod/NAME` | `container`, `tail` (200) |
| `SCALE` | `NAMESPACE/KIND/NAME` | `replicas` |
| `RESTART` | `NAMESPACE/KIND/NAME` | |
| `PATCH` | `NAMESPACE/KIND/NAME` | `patch`, a merge patch |
| `APPLY` | `NAMESPACE/KIND/NAME` | `manifest`, one object with the same kind, name, and namespace as the path |
| `DELETE` | `NAMESPACE/KIND/NAME` | |

- Nodes, namespaces, cluster roles, and other objects of the cluster have no namespace. Their paths start with `_`, for example `_/nodes`. Write a kind of your own with its
  group, for example `_/zone.example.com`.
- The object of the server must be in the namespace of the path. The driver looks at it before a change, and refuses the request if it is in a different one.
- `GET`, `LIST`, and `LOGS` are reads. Each other operation asks for an approval if the operator does not lower the gate.
- The result of a change has `object`, and `before`: the object before the change. An undo handler can `APPLY` the object `before`.
- Secrets are not permitted, because the journal would keep them.
- If `kubectl` stops without a clear answer from the server, the effect is unknown, and the run waits for the operator.
- `DELETE` does not wait for the end. An undo with `APPLY` makes a new object: it does not bring back data of a deleted volume.

The rights of the kubeconfig still apply. Use a service account with only the rights that you need.
