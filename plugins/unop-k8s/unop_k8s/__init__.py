"""Kubernetes ConnectionDriver. It uses the kubectl program and the kubeconfig of the operator, or a kubeconfig from secret_ref."""

import asyncio
import contextlib
import json
import os
import re
import tempfile
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from unop.contracts import BlockedRequest, Json, Request, Response, Risk
from unop.defaults.secrets import Redactor

READS: Mapping[str, set[str]] = {"GET": set(), "LIST": {"selector"}, "LOGS": {"container", "tail"}}
WRITES: Mapping[str, set[str]] = {"SCALE": {"replicas"}, "RESTART": set(), "APPLY": {"manifest"}, "PATCH": {"patch"}, "DELETE": set()}
OPS = {**READS, **WRITES}
NAME = re.compile(r"[a-z0-9]([a-z0-9.-]*[a-z0-9])?")
KIND = re.compile(r"[a-z][a-z0-9]*(\.[a-z0-9.-]*[a-z0-9])?")
CONTEXT = re.compile(r"k8s://[A-Za-z0-9_][A-Za-z0-9_.@:-]*")
# With these answers the server changed nothing. Each other error of a change can be after its effect
REFUSED = re.compile(r"Error from server \((NotFound|Forbidden|Invalid|Conflict|BadRequest|AlreadyExists|MethodNotAllowed|Unauthorized)\)"
                     r"|admission webhook .* denied|^The .* is invalid:", re.M)
SELECTOR = re.compile(r"[A-Za-z0-9_./=!, ()-]+")
# The usual kinds without a namespace, for an early answer. For each other kind, the object of the server decides: see _check_place
CLUSTER = {"node", "nodes", "no", "namespace", "namespaces", "ns", "persistentvolume", "persistentvolumes", "pv", "storageclass", "storageclasses", "sc",
           "clusterrole", "clusterroles", "clusterrolebinding", "clusterrolebindings", "customresourcedefinition", "customresourcedefinitions", "crd", "crds",
           "priorityclass", "priorityclasses", "pc", "ingressclass", "ingressclasses"}
GRACE_S = 5
MAX_OUTPUT = 8 * 1024 * 1024


class K8sDriver:
    """The target is k8s://CONTEXT/NAMESPACE/KIND/NAME. For a kind without a namespace, NAMESPACE is _."""

    idempotent = False  # RESTART has its effect two times
    operations = tuple(OPS)

    def __init__(self, *, program: str = "kubectl", options: Sequence[str] = ()) -> None:
        self._program, self._options = program, list(options)

    def canonicalize(self, raw: Request) -> Request:
        op = raw.op.upper()
        where = f"{raw.connection}:"
        if op not in OPS:
            raise BlockedRequest(f"{where} the operations are {', '.join(OPS)}")
        context, namespace, kind, name = _parts(raw.target, op == "LIST")
        if not CONTEXT.fullmatch(context) or not (namespace == "_" or NAME.fullmatch(namespace)) or not KIND.fullmatch(kind):
            raise BlockedRequest(f"{where} the target is k8s://CONTEXT/NAMESPACE/KIND{'' if op == 'LIST' else '/NAME'}, in small letters")
        if op != "LIST" and not NAME.fullmatch(name):
            raise BlockedRequest(f"{where} {name[:80]!r} is not a name")
        short = kind.partition(".")[0]
        if namespace != "_" and short in CLUSTER:
            raise BlockedRequest(f"{where} {short} has no namespace. Use the namespace _")
        if namespace == "_" and short not in CLUSTER and "." not in kind:  # kubectl would use the default namespace, which no rule names
            raise BlockedRequest(f"{where} the namespace _ is for objects of the cluster: {', '.join(sorted(CLUSTER))}. Write each other one with its group, such as zone.example.com")
        if short in ("secret", "secrets", "list", "all"):
            raise BlockedRequest(f"{where} the kind {short} is not permitted: the journal would keep its content")
        if op == "LOGS" and (short not in ("pod", "pods") or namespace == "_"):
            raise BlockedRequest(f"{where} LOGS needs a namespace and the kind pod")
        args: dict[str, Any] = dict(raw.args)
        if unknown := args.keys() - OPS[op]:
            raise BlockedRequest(f"{where} {op} does not take {', '.join(sorted(unknown))}")
        if op in WRITES and (missing := OPS[op] - args.keys()):
            raise BlockedRequest(f"{where} {op} needs {', '.join(missing)}")
        if "replicas" in args and (type(args["replicas"]) is not int or args["replicas"] < 0):
            raise BlockedRequest(f"{where} replicas must be a number, 0 or more")
        if "tail" in args and (type(args["tail"]) is not int or args["tail"] < 1):
            raise BlockedRequest(f"{where} tail must be a number, 1 or more")
        if "container" in args and not NAME.fullmatch(str(args["container"])):
            raise BlockedRequest(f"{where} container is not a name")
        if "selector" in args and not SELECTOR.fullmatch(str(args["selector"])):
            raise BlockedRequest(f"{where} selector is not a label selector")
        if "patch" in args and not isinstance(args["patch"], dict):
            raise BlockedRequest(f"{where} patch must be an object")
        if "manifest" in args:
            _check_manifest(where, args["manifest"], namespace, kind, name)
        return raw._replace(op=op)

    def classify(self, req: Request) -> Risk:
        return "read" if req.op.upper() in READS else "mutate"

    async def send(self, req: Request, secret: str | None, external_key: str, timeout_s: float) -> Response:
        context, namespace, kind, name = _parts(req.target, req.op == "LIST")
        args: dict[str, Any] = dict(req.args)
        base = [self._program, *self._options, f"--context={context.removeprefix('k8s://')}", f"--request-timeout={max(1, int(timeout_s))}s"]
        base += [] if namespace == "_" else [f"--namespace={namespace}"]
        clean = Redactor([secret or ""]).redact
        config = None
        try:
            if secret:
                descriptor, config = tempfile.mkstemp()  # mode 0600
                with os.fdopen(descriptor, "w", encoding="utf-8") as file:
                    file.write(secret)
            before: Json = None
            if req.op in WRITES:  # the object before the change is the data for an undo. The probe also shows that the server answers
                code, output, error = await self._execute([*base, "get", kind, name, "-o", "json", "--ignore-not-found"], None, config, timeout_s)
                if code != 0:
                    raise BlockedRequest(f"{req.connection}: {clean(error).strip()[-300:]}")
                before = _object(json.loads(output)) if output.strip() else None
                if before is None and req.op == "APPLY":  # only the server knows if this kind has a namespace
                    code, output, error = await self._execute([*base, "apply", "--dry-run=server", "-f", "-", "-o", "json"], json.dumps(args["manifest"]), config, timeout_s)
                    if code != 0:
                        return Response("", "none", None, clean(error).strip()[-2000:])
                    _check_place(req.connection, namespace, json.loads(output))
                _check_place(req.connection, namespace, before)
            command, data = _command(req.op, kind, name, args)
            code, output, error = await self._execute([*base, *command], data, config, timeout_s)
        finally:
            if config:
                os.unlink(config)
        if code != 0:
            effect: Literal["none", "unknown"] = "none" if req.op in READS or REFUSED.search(error) else "unknown"
            absent = 404 if req.op in READS and "(NotFound)" in error else None  # the workflow can read this answer
            return Response("", effect, absent, clean(error).strip()[-2000:])
        text = clean(output)
        if req.op == "LOGS":
            return Response("", "applied", 200, text)
        body: Json = _object(json.loads(text)) if req.op != "DELETE" and req.op != "RESTART" else {}
        if req.op in READS:
            _check_place(req.connection, namespace, body)
        return Response("", "applied", 200, body if req.op in READS else {"object": body, "before": before})

    async def _execute(self, argv: list[str], data: str | None, config: str | None, timeout_s: float) -> tuple[int | None, str, str]:
        try:
            process = await asyncio.create_subprocess_exec(
                *argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                env={**os.environ, "KUBECONFIG": config} if config else None)
        except OSError as failed:
            raise BlockedRequest(f"cannot start the program {self._program}: {failed.strerror}. Install kubectl, or set program in [plugins.k8s]") from None
        try:
            output, error, _, _ = await asyncio.wait_for(asyncio.gather(
                _read(process.stdout, MAX_OUTPUT), _read(process.stderr, MAX_OUTPUT), _write(process.stdin, (data or "").encode()), process.wait()), timeout_s + GRACE_S)
        except TimeoutError:
            return None, "", f"no result in {timeout_s} s"
        finally:  # also when the run is killed
            if process.returncode is None:
                process.kill()
                await process.wait()
        if len(output) > MAX_OUTPUT:
            return None, "", f"kubectl gave more than {MAX_OUTPUT} bytes. Use a selector"
        return process.returncode, output.decode(errors="replace"), error.decode(errors="replace")


async def _read(stream: asyncio.StreamReader | None, limit: int) -> bytes:
    """Read to the end, and keep a little more than limit at most. A program can write without an end."""
    kept = bytearray()
    while stream and (part := await stream.read(65536)):
        if len(kept) <= limit:
            kept += part
    return bytes(kept)


async def _write(stream: asyncio.StreamWriter | None, data: bytes) -> None:
    if stream:
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            stream.write(data)
            await stream.drain()
        stream.close()


def _check_place(connection: str, namespace: str, found: Any) -> None:
    """kubectl ignores the namespace for a kind of the cluster, and uses the default one if there is none. The policy saw only the target."""
    for item in found["items"] if isinstance(found, dict) and "items" in found else [found] if found else []:
        place = item.get("metadata", {}).get("namespace") or "_"
        if place != namespace:
            raise BlockedRequest(f"{connection}: this {item.get('kind', 'object')} is in the namespace {place}, not in {namespace}."
                                 + (" It is an object of the cluster: use the namespace _" if place == "_" else ""))


def _parts(target: str, collection: bool) -> tuple[str, str, str, str]:
    scheme, _, rest = target.partition("://")
    parts = rest.split("/")
    if len(parts) != (3 if collection else 4):
        return "", "", "", ""
    return f"{scheme}://{parts[0]}", parts[1], parts[2], "" if collection else parts[3]


def _check_manifest(where: str, manifest: Any, namespace: str, kind: str, name: str) -> None:
    """The object must be the one in the target: the policy saw only the target."""
    try:
        meta, group = manifest["metadata"], str(manifest["apiVersion"]).rpartition("/")[0]
        same = (str(manifest["kind"]).lower() == kind.partition(".")[0] and meta["name"] == name
                and meta.get("namespace", namespace) == namespace and kind.partition(".")[2] in ("", group))
    except (KeyError, TypeError, AttributeError):
        same = False
    if not same:
        raise BlockedRequest(f"{where} the manifest must have the kind, name, and namespace of the target. The kind in the target is singular")


def _command(op: str, kind: str, name: str, args: Mapping[str, Any]) -> tuple[list[str], str | None]:
    if op == "GET":
        return ["get", kind, name, "-o", "json"], None
    if op == "LIST":
        return ["get", kind, "-o", "json", *([f"--selector={args['selector']}"] if args.get("selector") else [])], None
    if op == "LOGS":
        return ["logs", name, f"--tail={args.get('tail', 200)}", *([f"--container={args['container']}"] if args.get("container") else [])], None
    if op == "SCALE":
        return ["patch", kind, name, "--subresource=scale", "--type=merge", "-p", json.dumps({"spec": {"replicas": args["replicas"]}}), "-o", "json"], None
    if op == "RESTART":
        return ["rollout", "restart", f"{kind}/{name}"], None
    if op == "PATCH":
        return ["patch", kind, name, "--type=merge", "-p", json.dumps(args["patch"]), "-o", "json"], None
    if op == "DELETE":
        return ["delete", kind, name, "--wait=false"], None
    return ["apply", "-f", "-", "-o", "json"], json.dumps(args["manifest"])


def _object(value: Any) -> Any:
    """Remove the fields that the server sets, so that APPLY can put the object back."""
    if "items" in value:
        return {**value, "items": [_object(item) for item in value["items"]]}
    meta = {key: item for key, item in value.get("metadata", {}).items()
            if key not in ("managedFields", "resourceVersion", "uid", "creationTimestamp", "generation", "selfLink")}
    if "annotations" in meta:
        meta["annotations"] = {key: item for key, item in meta["annotations"].items() if key != "kubectl.kubernetes.io/last-applied-configuration"}
    return {**value, "metadata": meta}
