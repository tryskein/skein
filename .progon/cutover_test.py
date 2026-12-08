"""Switches a live Skein stack from the pinned release to the working trees.

One test, one ordered sequence: the steps share a monitor token, its cursor
and the switch of the stack, so no step runs on its own. The python adapter
of progon runs this file; the kind `cutover` of .progon/skein.toml starts it.

The stack is docker-compose.local.yml with .progon/cutover.compose.yml, in a
compose project of its own, on a network the test creates. The test process
and the monitor runner it starts reach the stack only through the nginx of
skein-frontend, at the public URL http://skein-frontend:5102.

Preconditions, each printed as a `cutover:` line:
- a unique compose project and a network of the run: a free /24 with
  dynamic addresses (see STACK_NETWORK_BLOCK);
- one public URL (SKEIN_AGENT_PUBLIC_URL), the address of nginx;
- the images of the release (versions.env) and the built ones differ;
- the volumes of the project are the same before and after the switch;
- skein-frontend runs as 101:101, read-only, with a tmpfs /tmp;
- no service of the rendered docker-compose.local.yml and
  docker-compose.production.yml publishes port 5104 on the host, nor maps
  any host port to it.

Steps:
 1. Release: an administrator and a user log in through nginx -> skein-web;
    the user makes an API key and asks MCP for a task monitor; the monitor
    starts from that command, polls and delivers a comment, and saves the
    cursor past it. Then the monitor is paused (SIGSTOP), and a comment is
    made past that cursor while the release still runs.
 2. Built images on the same volumes: MCP initialize, tools/list and DELETE
    through nginx.
 3. The loader and the runner of the new entry have the digests of the
    command, with no redirect; the same command started again reaches the
    paused monitor's lock (already_running).
 4. The monitor of step 1 resumes on the new stack and delivers the comment
    made while it was paused exactly once, and nothing from before its
    cursor again: it went on from the cursor it saved on the release.
 5. Postgres stopped: a poll with the monitor's token gets skein-api's own
    JSON 500 through nginx, never 401 or 403; the runner meets a 500 too
    and keeps its token and cursor. The monitor is paused, Postgres comes
    back, a comment is made, and the resumed monitor delivers it exactly
    once.
 6. A GET stream of MCP through nginx gets a heartbeat ping before the
    request ends.
 7. Discovery: 401 through nginx, then the document at the challenge's URL,
    whose `resource` is the public URL plus /mcp.
 8. skein-api recreated (`up --no-deps`) with another address (see
    STACK_NETWORK_BLOCK): the address changed, skein-frontend kept its
    container and start time, and MCP and the monitor work through the same
    nginx within the resolver's `valid=` and a margin.
 9. A second network where skein-api is reachable only as
    skein-api.<domain>, and a separate nginx of the new image whose
    resolv.conf searches that domain (the broker refuses --dns-search; see
    search_domain_check): DNS from that container sees `skein-web`, does not see
    the bare `skein-api`, sees `skein-api.<domain>`; MCP passes through it.
10. Before it: the rendered stop window of skein-api is longer than its
    graceful shutdown. Then `docker compose stop skein-api` with a GET stream
    open when the stop begins and a POST in progress: the stream ends with a
    normal EOF after the stop began, the POST is answered, skein-api exits 0
    within the window with no error in its log.
11. skein-api starts again and the monitor delivers again.
12. The user loses the project: the monitor stops with visibility_lost and
    removes its token file.

Every `cutover:` line goes to stderr at once, `cutover: step N: ...` when a
step begins; the unittest result line comes last on stdout.
"""
import hashlib
import http.client
import http.cookiejar
import ipaddress
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import types
import unittest
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, NoReturn

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SERVICES = ("skein-api", "skein-web", "skein-frontend")
# The built images are tagged <BUILD_REGISTRY>-<grant>/skein-<service>:skein-<BUILD_TAG>,
# so no other run on a shared machine rebuilds them; teardown removes them.
BUILD_REGISTRY = "skein-cutover"
BUILD_TAG = "worktree"

# The entry point: nginx of skein-frontend on the request network of the run.
PUBLIC_HOST = "skein-frontend"
PUBLIC_PORT = 5102
PUBLIC_URL = "http://%s:%d" % (PUBLIC_HOST, PUBLIC_PORT)
MCP_PORT = 5104

# The networks of the run: the first free 10.212.N.0/24, as
# scripts/e2e-test.sh looks for one; a network of another run on the same
# machine only makes N larger. The Docker broker of the test machines accepts
# only 10.211.N.0/24 and 10.212.N.0/24 subnets, without --ip-range, and
# refuses static container addresses, so every address is dynamic. Step 8
# asserts the change of skein-api's address in `docker inspect` (no change
# fails the run); a holder container that joins the network between the
# removal of the old container and the creation of the new one only makes
# the reuse of the old address unlikely.
STACK_NETWORK_BLOCK = "10.212"
SEARCH_NETWORK_BLOCK = "10.212"
# The holder: the image of the runner, present on the machine.
HOLDER_IMAGE = "python:3.12-bookworm"
SEARCH_DOMAIN = "cutover.test"
# Returned by progon with the run; the only other place a bind may come from.
RESULTS_DIR = "/work/results"

# The graceful shutdown of skein-api: shutdownTimeout
# (cmd/api/main.go#shutdownTimeout) plus the ceiling of the teardown that
# follows it (cmd/api/main.go#runTeardown: every leg is bounded by
# runnerShutdownTimeout or natsDrainTimeout). The stop window of the overlay
# must be strictly longer (compose has no preStop).
SHUTDOWN_TIMEOUT_SECONDS = 25
TEARDOWN_CEILING_SECONDS = 10

ADMIN = {"email": "admin@test.com", "password": "qwerty12qwerty"}
USER_PASSWORD = "Cutover-Live-Check-9!"

HEALTH_TIMEOUT_SECONDS = 900
ENTRY_TIMEOUT_SECONDS = 180
DELIVERY_TIMEOUT_SECONDS = 120
HEARTBEAT_TIMEOUT_SECONDS = 20
RESOLVE_MARGIN_SECONDS = 20
MCP_PROTOCOL_VERSION = "2025-03-26"


def say(message: str) -> None:
    sys.stderr.write("cutover: %s\n" % message)
    sys.stderr.flush()


def required_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError("%s is not set (progon sets it for a kind with the broker)" % name)
    return value


def run(args: list[str], env: dict[str, str] | None = None, capture: bool = False,
        check: bool = True, label: str = "") -> str:
    """Runs a command; a failure names `label` instead of the command when
    the command carries a secret."""
    result = subprocess.run(
        args, cwd=ROOT, env=env,
        stdout=subprocess.PIPE if capture else sys.stderr,
        stderr=subprocess.PIPE if capture else sys.stderr,
        text=True,
    )
    if check and result.returncode != 0:
        detail = (result.stderr or "").strip() if capture else ""
        raise RuntimeError("%s exited with %d %s" % (label or " ".join(args), result.returncode, detail))
    return result.stdout.strip() if capture else ""


def inspect(target: str, kind: str = "container") -> dict[str, Any]:
    return json.loads(run(["docker", kind, "inspect", target], capture=True))[0]


def comment_body(marker: str) -> str:
    return "cutover comment %s" % marker


def container_logs(target: str) -> list[str]:
    """Every line of `docker logs`, stdout and stderr together; a failed read
    fails the check that needs them."""
    result = subprocess.run(["docker", "logs", target], cwd=ROOT, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True)
    if result.returncode != 0:
        raise AssertionError("docker logs %s exited with %d: %s"
                             % (target, result.returncode, result.stdout.strip()[-500:]))
    return result.stdout.splitlines()


def parse_duration(value: str) -> float:
    """Seconds of a compose duration as `config --format json` renders it
    (`45s`, `1m30s`, `1m0.5s`, `500ms`)."""
    units = {"h": 3600.0, "m": 60.0, "s": 1.0, "ms": 0.001, "us": 0.000001, "ns": 0.000000001}
    parts = re.findall(r"([0-9]+(?:\.[0-9]+)?)(h|ms|us|ns|m|s)", value)
    if not parts or "".join(n + u for n, u in parts) != value:
        raise ValueError("not a duration: %r" % value)
    return sum(float(n) * units[u] for n, u in parts)


def free_network(name: str, block: str) -> str:
    """Creates the bridge network `name` on the first free <block>.N.0/24;
    returns the subnet."""
    last_error = ""
    for n in range(256):
        subnet = "%s.%d.0/24" % (block, n)
        created = subprocess.run(
            ["docker", "network", "create", "--driver", "bridge", "--subnet", subnet, name],
            cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        if created.returncode == 0:
            return subnet
        last_error = created.stderr.strip()
    raise RuntimeError("no free %s.N.0/24 for %s: %s" % (block, name, last_error))


def http_request(method: str, path: str, headers: dict[str, str] | None = None,
                 body: bytes | None = None, timeout: float = 30) -> tuple[int, http.client.HTTPMessage, bytes]:
    """One request to nginx; redirects are not followed."""
    conn = http.client.HTTPConnection(PUBLIC_HOST, PUBLIC_PORT, timeout=timeout)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        return resp.status, resp.headers, resp.read()
    finally:
        conn.close()


class Rest:
    """The browser's path: a cookie session through nginx -> skein-web."""

    def __init__(self) -> None:
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

    def call(self, method: str, path: str, data: Any = None) -> Any:
        body = None if data is None else json.dumps(data).encode()
        req = urllib.request.Request(PUBLIC_URL + path, data=body, method=method,
                                     headers={"Content-Type": "application/json", "Accept": "application/json"})
        try:
            with self.opener.open(req, timeout=30) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            raise AssertionError("%s %s: HTTP %d %s" % (method, path, exc.code, exc.read()[:500])) from None
        return json.loads(raw) if raw.strip() else None


def sse_messages(raw: bytes) -> list[dict[str, Any]]:
    out = []
    for line in raw.decode().splitlines():
        if line.startswith("data:"):
            data = line[5:].strip()
            if data:
                out.append(json.loads(data))
    return out


class Mcp:
    """A Streamable-HTTP MCP client over nginx with an API key."""

    def __init__(self, key: str, timeout: float = 60) -> None:
        self.key = key
        self.session = ""
        self.next_id = 1
        # The socket timeout of every request of this client.
        self.timeout = timeout

    def headers(self) -> dict[str, str]:
        h = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
             "X-Skein-Api-Key": self.key}
        if self.session:
            h["Mcp-Session-Id"] = self.session
        return h

    def post(self, message: dict[str, Any]) -> tuple[int, http.client.HTTPMessage, bytes]:
        return http_request("POST", "/mcp", self.headers(), json.dumps(message).encode(), timeout=self.timeout)

    def rpc(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        rid = self.next_id
        self.next_id += 1
        status, headers, raw = self.post({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        if status != 200:
            raise AssertionError("MCP %s: HTTP %d %s" % (method, status, raw[:500]))
        if method == "initialize":
            self.session = headers.get("Mcp-Session-Id", "")
            if not self.session:
                raise AssertionError("MCP initialize answered without Mcp-Session-Id")
        if (headers.get("Content-Type") or "").startswith("text/event-stream"):
            replies = [m for m in sse_messages(raw) if m.get("id") == rid]
            if not replies:
                raise AssertionError("MCP %s: no reply in the event stream %r" % (method, raw[:500]))
            reply = replies[0]
        else:
            reply = json.loads(raw)
        if "error" in reply:
            raise AssertionError("MCP %s: %r" % (method, reply["error"]))
        return reply["result"]

    def initialize(self) -> None:
        self.rpc("initialize", {"protocolVersion": MCP_PROTOCOL_VERSION, "capabilities": {},
                                "clientInfo": {"name": "cutover-check", "version": "1"}})
        status, _, raw = self.post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        if status not in (200, 202):
            raise AssertionError("MCP notifications/initialized: HTTP %d %s" % (status, raw[:300]))

    def tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        result = self.rpc("tools/call", {"name": name, "arguments": arguments})
        if result.get("isError"):
            raise AssertionError("tool %s failed: %r" % (name, result))
        texts = [c.get("text", "") for c in result.get("content", []) if c.get("type") == "text"]
        if not texts:
            raise AssertionError("tool %s: no text content in %r" % (name, result))
        return json.loads(texts[0])

    def delete(self) -> int:
        status, _, _ = http_request("DELETE", "/mcp", self.headers(), timeout=self.timeout)
        return status


class EventStream:
    """A GET stream of an MCP session, read on a thread: the first heartbeat
    ping, and the time and outcome of the end of the stream (`eof` for a
    normal end, else the error)."""

    def __init__(self, mcp: Mcp) -> None:
        self.conn = http.client.HTTPConnection(PUBLIC_HOST, PUBLIC_PORT, timeout=600)
        headers = mcp.headers()
        headers["Accept"] = "text/event-stream"
        del headers["Content-Type"]
        self.conn.request("GET", "/mcp", headers=headers)
        self.resp = self.conn.getresponse()
        self.status = self.resp.status
        self.content_type = self.resp.headers.get("Content-Type") or ""
        self.first_ping = threading.Event()
        self.ended = threading.Event()
        self.ended_at = 0.0
        self.outcome = ""
        self.thread = threading.Thread(target=self.read, daemon=True)
        self.thread.start()

    def read(self) -> None:
        outcome = "eof"
        try:
            while True:
                line = self.resp.readline()
                if not line:
                    break
                text = line.decode(errors="replace").strip()
                if text.startswith("data:"):
                    try:
                        message = json.loads(text[5:].strip())
                    except ValueError:
                        continue
                    if message.get("method") == "ping":
                        self.first_ping.set()
        except (OSError, http.client.HTTPException) as exc:
            outcome = "error: %s: %s" % (type(exc).__name__, exc)
        finally:
            self.outcome = outcome
            self.ended_at = time.monotonic()
            self.ended.set()

    def close(self) -> None:
        self.conn.close()


class Monitor:
    """The monitor runner, started from the bootstrap of the MCP tool as an
    agent starts it, as a child process of this test."""

    def __init__(self, tool_answer: dict[str, Any]) -> None:
        self.bootstrap = tool_answer["bootstrap"]
        self.token = tool_answer["token"]
        self.token_file = tool_answer["tokenFilePath"]
        self.lines: list[dict[str, Any]] = []
        self.stderr: list[str] = []
        self.changed = threading.Condition()
        run(["sh", "-c", tool_answer["prepare"]])
        fd = os.open(self.token_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(self.token)
        self.proc = self.start()
        threading.Thread(target=self.pump_stdout, daemon=True).start()
        threading.Thread(target=self.pump_stderr, daemon=True).start()

    def start(self) -> subprocess.Popen[str]:
        return subprocess.Popen(["sh", "-c", self.bootstrap], cwd="/tmp", stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, start_new_session=True)

    def pump_stdout(self) -> None:
        assert self.proc.stdout is not None
        for raw in self.proc.stdout:
            raw = raw.strip()
            if not raw:
                continue
            try:
                line = json.loads(raw)
            except ValueError:
                line = {"event": "unparsed", "text": raw}
            say("monitor: %s" % raw[:300])
            with self.changed:
                self.lines.append(line)
                self.changed.notify_all()
        with self.changed:
            self.changed.notify_all()

    def pump_stderr(self) -> None:
        assert self.proc.stderr is not None
        for raw in self.proc.stderr:
            self.stderr.append(raw.rstrip())

    def wait_line(self, match: Callable[[dict[str, Any]], bool], timeout: float, what: str) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        with self.changed:
            while True:
                for line in self.lines:
                    if match(line):
                        return line
                left = deadline - time.monotonic()
                if left <= 0:
                    raise AssertionError("monitor: no %s within %d s; stderr tail: %s"
                                         % (what, timeout, self.stderr[-10:]))
                self.changed.wait(min(left, 1.0))

    def delivered(self, marker: str) -> list[dict[str, Any]]:
        """The notification lines of the comment `comment_body(marker)`."""
        with self.changed:
            return [line for line in self.lines if line.get("event") == "notification"
                    and ((line.get("notification") or {}).get("bodyPreview") or "").strip()
                    == comment_body(marker)]

    def stop_lines(self) -> list[dict[str, Any]]:
        with self.changed:
            return [line for line in self.lines
                    if line.get("event") in ("closed", "paused", "duplicate")]

    def cursor_resets(self) -> int:
        with self.changed:
            return len([line for line in self.lines
                        if line.get("event") == "degraded" and line.get("cause") == "cursor_reset"])

    def cursor(self) -> dict[str, Any] | None:
        path = os.path.join(os.path.dirname(self.token_file), "state.json")
        try:
            with open(path, encoding="utf-8") as f:
                cursor = json.load(f).get("cursor")
        except (OSError, ValueError):
            return None
        return cursor if isinstance(cursor, dict) else None

    def token_on_disk(self) -> str | None:
        try:
            with open(self.token_file, encoding="utf-8") as f:
                return f.read()
        except FileNotFoundError:
            return None

    def wait_cursor(self, timeout: float) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            cursor = self.cursor()
            if cursor is not None:
                return cursor
            time.sleep(1)
        raise AssertionError("the monitor saved no cursor within %d s" % timeout)

    def wait_cursor_after(self, earlier: dict[str, Any] | None, timeout: float) -> dict[str, Any]:
        """The saved cursor once it differs from `earlier`: the runner saves
        it after it has handled a page."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            cursor = self.cursor()
            if cursor is not None and cursor != earlier:
                return cursor
            time.sleep(0.5)
        raise AssertionError("the monitor's cursor did not move past %s within %d s" % (earlier, timeout))

    def pause(self) -> None:
        """Stops every process of the monitor (SIGSTOP to its group): it
        sends no poll until resume()."""
        os.killpg(self.proc.pid, signal.SIGSTOP)

    def resume(self) -> None:
        os.killpg(self.proc.pid, signal.SIGCONT)

    def stderr_mark(self) -> int:
        return len(self.stderr)

    def wait_stderr(self, mark: int, pattern: str, timeout: float, what: str) -> list[str]:
        """The stderr lines after `mark` that match `pattern`, once there is one."""
        deadline = time.monotonic() + timeout
        while True:
            found = [line for line in list(self.stderr)[mark:] if re.search(pattern, line)]
            if found:
                return found
            if time.monotonic() > deadline:
                raise AssertionError("monitor: no %s within %d s; stderr since then: %s"
                                     % (what, timeout, list(self.stderr)[mark:][-10:]))
            time.sleep(0.5)

    def kill(self) -> None:
        """Ends the monitor and every process of its group; a monitor that is
        already gone counts as ended. The group is killed even when its first
        process has exited: a child of it may still run."""
        try:
            os.killpg(self.proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        self.proc.wait()


def stop_on_sigterm(signum: int, frame: types.FrameType | None) -> NoReturn:
    # The test timeout of the kind ends this process with SIGTERM; SystemExit
    # lets the finally block take the stack down.
    raise SystemExit("cutover: stopped by signal %d" % signum)


class Cutover(unittest.TestCase):
    def setUp(self) -> None:
        grant = required_env("PROGON_GRANT_ID")
        self.request_network = required_env("PROGON_NETWORK")
        self.project = "skein-cutover-%s" % grant
        self.stack_network = "%s-net" % self.project
        self.search_network = "%s-search" % self.project
        self.search_nginx = "%s-nginx-search" % self.project
        self.holder = "%s-address-holder" % self.project
        self.build_registry = "%s-%s" % (BUILD_REGISTRY, grant)
        self.built_tags: list[str] = []
        self.resolv_dir = os.path.join(RESULTS_DIR, "cutover-dns")
        self.env = dict(os.environ)
        self.env["CUTOVER_NETWORK"] = self.stack_network
        self.env["SKEIN_AGENT_PUBLIC_URL"] = PUBLIC_URL
        self.compose_base = ["docker", "compose", "--env-file", "versions.env",
                             "-f", "docker-compose.local.yml", "-f", ".progon/cutover.compose.yml",
                             "-p", self.project]
        self.steps: list[int] = []
        self.monitors: list[Monitor] = []
        self.created_networks: list[str] = []
        self.grace_checked = False

    # ---- the stack ----

    def compose(self, *args: str, capture: bool = False, check: bool = True) -> str:
        return run(self.compose_base + list(args), env=self.env, capture=capture, check=check)

    def container(self, service: str) -> str:
        cid = self.compose("ps", "-a", "-q", service, capture=True)
        if not cid:
            self.fail("%s has no container" % service)
        return cid

    def wait_healthy(self, services: tuple[str, ...]) -> None:
        deadline = time.monotonic() + HEALTH_TIMEOUT_SECONDS
        pending = list(services)
        while pending:
            crashing = []
            for service in list(pending):
                info = inspect(self.container(service))
                if (info["State"].get("Health") or {}).get("Status") == "healthy":
                    pending.remove(service)
                elif info["RestartCount"] >= 3:
                    crashing.append(service)
            if not pending:
                return
            if crashing or time.monotonic() > deadline:
                for service in pending:
                    self.compose("logs", "--no-color", "--tail", "80", service, check=False)
                self.fail("not healthy (restarting: %s; budget %d s): %s"
                          % (crashing, HEALTH_TIMEOUT_SECONDS, pending))
            time.sleep(3)

    def wait_entry(self) -> None:
        """nginx forwards /mcp to a live MCP endpoint: without a key the answer is 401."""
        deadline = time.monotonic() + ENTRY_TIMEOUT_SECONDS
        last = ""
        while time.monotonic() < deadline:
            try:
                status, _, _ = http_request("POST", "/mcp", {"Content-Type": "application/json",
                                                             "Accept": "application/json, text/event-stream"}, b"{}")
                if status == 401:
                    return
                last = "HTTP %d" % status
            except OSError as exc:
                last = str(exc)
            time.sleep(2)
        self.fail("the MCP entry did not answer 401 within %d s: %s" % (ENTRY_TIMEOUT_SECONDS, last))

    def address_on(self, cid: str, network: str) -> str:
        return inspect(cid)["NetworkSettings"]["Networks"][network]["IPAddress"]

    def images(self) -> dict[str, str]:
        return {s: inspect(self.container(s))["Image"] for s in SERVICES}

    def volumes(self) -> dict[str, str]:
        names = run(["docker", "volume", "ls", "-q", "--filter",
                     "label=com.docker.compose.project=%s" % self.project], capture=True).split()
        return {n: inspect(n, "volume").get("CreatedAt", "") for n in names}

    def step(self, n: int, title: str) -> None:
        self.assertEqual(self.steps, list(range(1, n)), "steps out of order")
        self.steps.append(n)
        say("step %d: %s" % (n, title))

    # ---- the test ----

    def test_cutover(self) -> None:
        signal.signal(signal.SIGTERM, stop_on_sigterm)
        try:
            self.cutover()
        except BaseException:
            # The failure of the test is the verdict; a teardown error after it
            # is only reported.
            try:
                self.teardown_all()
            except Exception as exc:
                say("teardown after the failure: %s" % exc)
            raise
        self.teardown_all()

    def cutover(self) -> None:
        say("compose project %s" % self.project)
        say("public URL %s (SKEIN_AGENT_PUBLIC_URL)" % PUBLIC_URL)
        self.check_port_not_published()

        subnet = free_network(self.stack_network, STACK_NETWORK_BLOCK)
        self.created_networks.append(self.stack_network)
        self.subnet = ipaddress.ip_network(subnet)
        say("network %s subnet %s (no --ip-range and no static addresses: the broker refuses both)"
            % (self.stack_network, subnet))
        self.check_grace_period()

        built = {}
        for service in SERVICES:
            tag = "%s/%s:skein-%s" % (self.build_registry, service, BUILD_TAG)
            say("building %s from projects/%s" % (tag, service))
            self.built_tags.append(tag)
            run(["docker", "build", "-t", tag, "projects/%s" % service], env=self.env)
            built[service] = inspect(tag, "image")["Id"]

        # ---- step 1: the release ----
        self.step(1, "the release of versions.env; key and monitor command through nginx -> skein-web")
        self.compose("pull", *SERVICES)
        self.compose("up", "-d")
        self.wait_healthy(("skein-api", "skein-web", "skein-frontend"))
        self.wait_entry()
        old_images = self.images()
        for service, image in old_images.items():
            say("release image %s %s %s" % (service, inspect(self.container(service))["Config"]["Image"], image))
        self.check_frontend_runtime()
        first_address = self.address_on(self.container("skein-api"), self.stack_network)
        self.assertIn(ipaddress.ip_address(first_address), self.subnet)
        say("skein-api address %s" % first_address)

        admin = Rest()
        admin.call("POST", "/api/auth/login", ADMIN)
        tag = "%x" % int(time.time())
        common = [s for s in admin.call("GET", "/api/v1/me/spaces")["items"] if s.get("kind") == "common"]
        self.assertTrue(common, "the stack has no common space")
        user = admin.call("POST", "/api/v1/users", {
            "email": "cutover-%s@test.com" % tag, "username": "cutover%s" % tag, "name": "Cutover %s" % tag,
            "password": USER_PASSWORD, "role": "user"})
        project = admin.call("POST", "/api/v1/projects", {
            "name": "cutover %s" % tag, "idPrefix": "cut%s" % tag, "spaceId": common[0]["id"],
            "visibility": "members"})
        project_id = project["id"]
        admin.call("PUT", "/api/v1/projects/%s/members/%s" % (project_id, user["id"]), {"role": "member"})
        issue = admin.call("POST", "/api/v1/projects/%s/issues" % project_id,
                           {"title": "cutover watched issue", "type": "task"})
        issue_id = issue["id"]

        def comment(marker: str) -> None:
            admin.call("POST", "/api/v1/projects/%s/issues/%s/comments" % (project_id, issue_id),
                       {"body": comment_body(marker)})

        member = Rest()
        member.call("POST", "/api/auth/login", {"email": user["email"], "password": USER_PASSWORD})
        key = member.call("POST", "/api/v1/me/api-keys", {
            "label": "cutover", "permissions": {"level": "write", "admin": False},
            "scope": {"mode": "all"}})["plainKey"]

        mcp = Mcp(key)
        mcp.initialize()
        answer = mcp.tool("skein_get_monitor_script", {"id": issue_id})
        mcp.delete()
        bootstrap = answer["bootstrap"]
        self.assertIn("SKEIN_PUBLIC_URL='%s'" % PUBLIC_URL, bootstrap)
        loader_sha = re.search(r"SKEIN_LOADER_SHA256='([0-9a-f]{64})'", bootstrap)
        runner_sha = re.search(r"SKEIN_RUNNER_SHA256='([0-9a-f]{64})'", bootstrap)
        self.assertTrue(loader_sha and runner_sha, "the command carries no digests: %s" % bootstrap[:300])
        assert loader_sha is not None and runner_sha is not None

        monitor = Monitor(answer)
        self.monitors.append(monitor)
        monitor.wait_line(lambda line: line.get("event") == "monitor_started", 60, "monitor_started")
        cursor_anchor = monitor.wait_cursor(60)
        comment("c1")
        monitor.wait_line(lambda line: bool(monitor.delivered("c1")), DELIVERY_TIMEOUT_SECONDS, "delivery of c1")
        # The page that carried c1 is saved after it is handled: the cursor
        # moves past the anchor.
        monitor.wait_cursor_after(cursor_anchor, 30)
        monitor.pause()
        cursor_saved = monitor.cursor()
        self.assertIsNotNone(cursor_saved)
        self.assertNotEqual(cursor_saved, cursor_anchor)
        self.assertEqual(monitor.token_on_disk(), monitor.token)
        say("monitor paused with its token and the cursor past c1 %s" % cursor_saved)
        # Past that cursor, while the monitor cannot poll and the release
        # still runs.
        comment("c2")
        volumes_before = self.volumes()
        say("volumes before the switch %s" % volumes_before)

        # ---- the switch ----
        say("switching to the built images")
        self.env["SKEIN_REGISTRY"] = self.build_registry
        self.env["SKEIN_VERSION"] = BUILD_TAG
        self.compose("up", "-d")
        self.wait_healthy(("skein-api", "skein-web", "skein-frontend"))
        self.wait_entry()
        new_images = self.images()
        for service in SERVICES:
            say("built image %s %s" % (service, new_images[service]))
            self.assertEqual(new_images[service], built[service], "%s runs another image" % service)
            self.assertNotEqual(new_images[service], old_images[service],
                                "%s: the built image is the release image" % service)
        volumes_after = self.volumes()
        say("volumes after the switch %s" % volumes_after)
        self.assertEqual(volumes_after, volumes_before)
        self.assertTrue(volumes_after, "the project has no volume")
        self.check_frontend_runtime()

        # ---- step 2 ----
        self.step(2, "MCP initialize, tools/list and DELETE through nginx")
        mcp = Mcp(key)
        mcp.initialize()
        tools = [t["name"] for t in mcp.rpc("tools/list", {}).get("tools", [])]
        self.assertIn("skein_get_monitor_script", tools)
        status = mcp.delete()
        # Sessions are checked by form only (D7): DELETE succeeds; a later
        # request with the same id is not expected to fail.
        self.assertIn(status, (200, 202, 204), "DELETE /mcp: HTTP %d" % status)

        # ---- step 3 ----
        self.step(3, "loader and runner digests through the new entry, no redirect")
        status, headers, body = http_request("GET", "/agent/v1/monitor-loader")
        self.assertEqual(status, 200)
        self.assertIsNone(headers.get("Location"))
        self.assertEqual(hashlib.sha256(body).hexdigest(), loader_sha.group(1))
        status, headers, body = http_request("GET", "/agent/v1/monitor-script",
                                             {"X-Skein-Api-Key": monitor.token})
        self.assertEqual(status, 200)
        self.assertIsNone(headers.get("Location"))
        self.assertEqual(hashlib.sha256(body).hexdigest(), runner_sha.group(1))
        # The command itself, started again: the starter and the loader check
        # both digests and refuse a redirect; only then does the runner meet
        # the lock the paused monitor holds.
        self.assert_second_start(bootstrap)

        # ---- step 4 ----
        self.step(4, "the paused monitor resumes on the new stack from its saved cursor")
        self.assertIsNone(monitor.proc.poll(), "the monitor of step 1 has stopped")
        self.assertEqual(monitor.token_on_disk(), monitor.token)
        self.assertEqual(monitor.cursor(), cursor_saved, "the paused monitor's cursor changed")
        self.assertEqual(monitor.delivered("c2"), [], "c2 was delivered while the monitor was paused")
        monitor.resume()
        monitor.wait_line(lambda line: bool(monitor.delivered("c2")), DELIVERY_TIMEOUT_SECONDS, "delivery of c2")
        monitor.wait_cursor_after(cursor_saved, 30)
        self.assertEqual(len(monitor.delivered("c1")), 1, "c1 was delivered again")
        self.assertEqual(len(monitor.delivered("c2")), 1, "c2 was delivered more than once")
        self.assertEqual(monitor.cursor_resets(), 0)
        self.assertEqual(monitor.stop_lines(), [])
        say("c2, made past the saved cursor while the monitor was paused, delivered once after the switch")

        # ---- step 5 ----
        self.step(5, "Postgres stopped: skein-api's 500, token and cursor kept, delivery resumes")
        self.outage_check(monitor)
        cursor_outage = monitor.cursor()
        # A comment made after Postgres is back, past the cursor the monitor
        # kept through the outage, while it cannot poll.
        monitor.pause()
        self.assertEqual(monitor.cursor(), cursor_outage)
        self.compose("start", "postgres")
        self.wait_healthy(("postgres",))
        comment("c3")
        monitor.resume()
        monitor.wait_line(lambda line: bool(monitor.delivered("c3")), DELIVERY_TIMEOUT_SECONDS, "delivery of c3")
        self.assertEqual(len(monitor.delivered("c3")), 1, "c3 was delivered more than once")
        self.assertEqual(len(monitor.delivered("c2")), 1, "c2 was delivered again")
        self.assertEqual(monitor.cursor_resets(), 0)
        self.assertEqual(monitor.token_on_disk(), monitor.token)
        say("c3, made after the outage while the monitor was paused, delivered once")

        # ---- step 6 ----
        self.step(6, "heartbeat of a GET stream through nginx")
        mcp = Mcp(key)
        mcp.initialize()
        stream = EventStream(mcp)
        try:
            self.assertEqual(stream.status, 200)
            self.assertTrue(stream.content_type.startswith("text/event-stream"), stream.content_type)
            self.assertTrue(stream.first_ping.wait(HEARTBEAT_TIMEOUT_SECONDS), "no heartbeat ping")
            self.assertFalse(stream.ended.is_set(), "the stream ended before the heartbeat")
        finally:
            stream.close()
        mcp.delete()

        # ---- step 7 ----
        self.step(7, "discovery: 401, then the document at the challenge's URL")
        status, headers, _ = http_request("POST", "/mcp", {"Content-Type": "application/json",
                                                           "Accept": "application/json, text/event-stream"},
                                          json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                                      "params": {}}).encode())
        self.assertEqual(status, 401)
        challenge = headers.get("WWW-Authenticate") or ""
        found = re.search(r'resource_metadata="([^"]+)"', challenge)
        self.assertTrue(found, "no resource_metadata in %r" % challenge)
        assert found is not None
        url = urllib.parse.urlsplit(found.group(1))
        self.assertEqual("%s://%s" % (url.scheme, url.netloc), PUBLIC_URL)
        status, headers, body = http_request("GET", url.path)
        self.assertEqual(status, 200)
        self.assertTrue((headers.get("Content-Type") or "").startswith("application/json"))
        self.assertEqual(json.loads(body)["resource"], PUBLIC_URL + "/mcp")

        # ---- step 8 ----
        self.step(8, "skein-api recreated with another address, nginx not restarted")
        api_before = self.container("skein-api")
        address_before = self.address_on(api_before, self.stack_network)
        frontend = inspect(self.container("skein-frontend"))
        valid = self.resolver_valid()
        self.compose("rm", "--stop", "--force", "skein-api")
        run(["docker", "run", "-d", "--name", self.holder, "--network", self.stack_network,
             HOLDER_IMAGE, "sleep", "infinity"])
        holder_address = self.address_on(self.holder, self.stack_network)
        say("holder container at %s" % holder_address)
        self.compose("up", "-d", "--no-deps", "skein-api")
        self.wait_healthy(("skein-api",))
        healthy_at = time.monotonic()
        api_after = self.container("skein-api")
        address_after = self.address_on(api_after, self.stack_network)
        say("skein-api %s at %s -> %s at %s" % (api_before[:12], address_before, api_after[:12], address_after))
        self.assertNotEqual(api_after, api_before)
        self.assertIn(ipaddress.ip_address(address_after), self.subnet)
        self.assertNotEqual(address_after, address_before, "skein-api came back with the same address")
        budget = valid + RESOLVE_MARGIN_SECONDS
        deadline = healthy_at + budget
        last_error = ""
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                self.fail("MCP through nginx did not work within %d s after the recreation: %s"
                          % (budget, last_error))
            # Every request of the attempt is bounded by what is left of the budget.
            mcp = Mcp(key, timeout=left)
            try:
                mcp.initialize()
            except (AssertionError, OSError) as exc:
                last_error = str(exc)
                time.sleep(min(1.0, max(deadline - time.monotonic(), 0)))
                continue
            recovered = time.monotonic() - healthy_at
            break
        say("MCP through nginx works %.1f s after the recreation (budget %d s)" % (recovered, budget))
        self.assertLessEqual(recovered, budget, "MCP through nginx recovered after the budget")
        mcp.timeout = 60
        mcp.delete()
        comment("c4")
        monitor.wait_line(lambda line: bool(monitor.delivered("c4")), DELIVERY_TIMEOUT_SECONDS, "delivery of c4")
        frontend_now = inspect(self.container("skein-frontend"))
        self.assertEqual(frontend_now["Id"], frontend["Id"])
        self.assertEqual(frontend_now["State"]["StartedAt"], frontend["State"]["StartedAt"])
        self.assertEqual(frontend_now["RestartCount"], frontend["RestartCount"])

        # ---- step 9 ----
        self.step(9, "a name only through the search domain, in a separate nginx")
        self.search_domain_check(api_after, key, built["skein-frontend"])

        # ---- step 10 ----
        self.assertTrue(self.grace_checked, "the stop window was not checked before step 10")
        self.step(10, "SIGTERM of skein-api with an open GET stream and a POST in progress")
        self.sigterm_check(key)

        # ---- step 11 ----
        self.step(11, "skein-api starts again; the monitor goes on")
        self.compose("start", "skein-api")
        self.wait_healthy(("skein-api",))
        self.wait_entry()
        self.assertEqual(monitor.token_on_disk(), monitor.token)
        comment("c5")
        monitor.wait_line(lambda line: bool(monitor.delivered("c5")), DELIVERY_TIMEOUT_SECONDS, "delivery of c5")
        self.assertEqual(monitor.cursor_resets(), 0)
        for marker in ("c1", "c2", "c3", "c4", "c5"):
            self.assertEqual(len(monitor.delivered(marker)), 1, "%s delivered %d times"
                             % (marker, len(monitor.delivered(marker))))

        # ---- step 12 ----
        self.step(12, "the user loses the project: 403, the monitor stops and removes its token")
        admin.call("DELETE", "/api/v1/projects/%s/members/%s" % (project_id, user["id"]))
        stop = monitor.wait_line(lambda line: line.get("event") == "closed", DELIVERY_TIMEOUT_SECONDS,
                                 "stop line")
        self.assertEqual(stop.get("reason"), "visibility_lost")
        self.assertEqual(monitor.proc.wait(timeout=30), 0)
        self.assertIsNone(monitor.token_on_disk(), "the token file is still there")

        self.assertEqual(self.steps, list(range(1, 13)))
        say("all 12 steps executed")

    # ---- checks ----

    def assert_second_start(self, bootstrap: str) -> None:
        """The monitor command started a second time ends with
        duplicate/already_running. On its time limit every process it started
        is killed, as its own group."""
        proc = subprocess.Popen(["sh", "-c", bootstrap], cwd="/tmp", stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, start_new_session=True)
        try:
            out, err = proc.communicate(timeout=120)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            out, err = proc.communicate()
            self.fail("the second start did not end within 120 s; stderr: %s" % err[-500:])
        self.assertTrue(out.strip(), "the command printed nothing; stderr: %s" % err[-500:])
        last = json.loads(out.strip().splitlines()[-1])
        say("the same command again: %s" % last)
        self.assertEqual((last.get("event"), last.get("reason")), ("duplicate", "already_running"))
        self.assertEqual(proc.returncode, 0)

    def outage_check(self, monitor: Monitor) -> None:
        """Postgres stopped: through nginx a poll with the monitor's token gets
        skein-api's own answer, a JSON 500 `internal_error` (never 401 or 403,
        which would end the monitor), and the runner meets a 500 and keeps its
        token and cursor. Postgres stays stopped; the caller starts it."""
        mark = monitor.stderr_mark()
        api = inspect(self.container("skein-api"))
        self.compose("stop", "postgres")
        cursor = monitor.cursor()
        assert cursor is not None
        query = urllib.parse.urlencode({"since_ts": cursor["ts"], "since_id": cursor["id"]})
        deadline = time.monotonic() + 60
        seen: list[str] = []
        answer: dict[str, Any] | None = None
        while answer is None:
            status, headers, body = http_request("GET", "/agent/v1/notifications/poll?" + query,
                                                 {"X-Skein-Api-Key": monitor.token})
            seen.append(str(status))
            self.assertNotIn(status, (401, 403), "a poll during the outage got HTTP %d: %s" % (status, body[:300]))
            if status == 500 and (headers.get("Content-Type") or "").startswith("application/json"):
                try:
                    parsed = json.loads(body)
                except ValueError:
                    parsed = None
                if isinstance(parsed, dict) and parsed.get("error") == "internal_error":
                    answer = parsed
                    break
            if time.monotonic() > deadline:
                self.fail("no JSON 500 internal_error from skein-api within 60 s; statuses %s" % seen)
            time.sleep(2)
        say("a poll with the monitor token while Postgres is down: HTTP 500 %s (statuses seen %s)"
            % (json.dumps(answer), seen))
        # The answer is skein-api's: the same container kept running.
        api_now = inspect(api["Id"])
        self.assertTrue(api_now["State"]["Running"])
        self.assertEqual((api_now["State"]["StartedAt"], api_now["RestartCount"]),
                         (api["State"]["StartedAt"], api["RestartCount"]))
        # From the first 500 on no poll can succeed: the cursor read now must
        # stay. The runner retries on a 500 of its own after `mark`.
        cursor = monitor.cursor()
        retries = monitor.wait_stderr(mark, r"transient poll failure status=500;", 60, "retry after a 500")
        say("cursor during the outage %s; the monitor retried after %d 500 answers" % (cursor, len(retries)))
        refused = [line for line in list(monitor.stderr)[mark:] if re.search(r"status=40[13]\b", line)]
        self.assertEqual(refused, [], "the monitor got 401/403 during the outage")
        self.assertIsNone(monitor.proc.poll(), "the monitor stopped while Postgres was down")
        self.assertEqual(monitor.token_on_disk(), monitor.token)
        self.assertEqual(monitor.cursor(), cursor)
        self.assertEqual(monitor.stop_lines(), [])

    def check_port_not_published(self) -> None:
        """No service of the rendered local and production compose files
        publishes port 5104 on the host or maps a host port to it."""
        placeholders = dict(self.env, POSTGRES_PASSWORD="placeholder", SKEIN_INTERNAL_SECRET="placeholder",
                            SKEIN_AGENT_PUBLIC_URL="https://mcp.example.com")
        for name in ("docker-compose.local.yml", "docker-compose.production.yml"):
            rendered = json.loads(run(["docker", "compose", "--env-file", "versions.env", "-f", name,
                                       "config", "--format", "json"], env=placeholders, capture=True))
            published = [(service, port) for service, spec in rendered["services"].items()
                         for port in spec.get("ports") or []
                         if int(port.get("target", 0)) == MCP_PORT
                         or str(port.get("published", "")) == str(MCP_PORT)]
            self.assertEqual(published, [], "%s publishes %d: %s" % (name, MCP_PORT, published))
            say("%s publishes no port %d" % (name, MCP_PORT))

    def check_frontend_runtime(self) -> None:
        info = inspect(self.container("skein-frontend"))
        self.assertEqual(info["Config"]["User"], "101:101")
        self.assertTrue(info["HostConfig"]["ReadonlyRootfs"])
        self.assertIn("/tmp", info["HostConfig"].get("Tmpfs") or {})
        say("skein-frontend runs as 101:101, read-only, tmpfs /tmp")

    def check_grace_period(self) -> None:
        rendered = json.loads(self.compose("config", "--format", "json", capture=True))
        window = rendered["services"]["skein-api"].get("stop_grace_period")
        self.assertIsNotNone(window, "the overlay sets no stop_grace_period for skein-api")
        bound = SHUTDOWN_TIMEOUT_SECONDS + TEARDOWN_CEILING_SECONDS
        self.assertGreater(parse_duration(window), bound,
                           "stop_grace_period %s is not longer than shutdownTimeout + teardown (%d s)"
                           % (window, bound))
        self.grace_seconds = parse_duration(window)
        self.grace_checked = True
        say("stop_grace_period of skein-api %s > %d s (shutdownTimeout %d s + teardown %d s)"
            % (window, bound, SHUTDOWN_TIMEOUT_SECONDS, TEARDOWN_CEILING_SECONDS))

    def resolver_valid(self) -> int:
        """How long nginx keeps the address of skein-api, as the start-up
        step of the running frontend reported it."""
        logs = container_logs(self.container("skein-frontend"))
        found = re.findall(r"MCP upstream \S+, resolver .* valid=([0-9]+)s", "\n".join(logs))
        self.assertTrue(found, "skein-frontend did not log its MCP upstream")
        say("nginx resolver valid=%ss" % found[-1])
        return int(found[-1])

    def search_domain_check(self, api: str, key: str, frontend_image: str) -> None:
        subnet = free_network(self.search_network, SEARCH_NETWORK_BLOCK)
        self.created_networks.append(self.search_network)
        say("network %s subnet %s, search domain %s" % (self.search_network, subnet, SEARCH_DOMAIN))
        run(["docker", "network", "connect", "--alias", "skein-api.%s" % SEARCH_DOMAIN,
             self.search_network, api])
        run(["docker", "network", "connect", "--alias", "skein-web", self.search_network,
             self.container("skein-web")])
        # The broker of the test machines refuses --dns-search. What that option
        # does is a `search` line in the container's resolv.conf, so the
        # container gets that file: the one Docker writes for a container of a
        # user network (its embedded name server and options, read from the
        # running frontend), with the search line set to the domain. A bind
        # may come only from /work/repo or /work/results.
        generated = run(["docker", "exec", self.container("skein-frontend"), "cat", "/etc/resolv.conf"],
                        capture=True).splitlines()
        kept = [line for line in generated if line.split()[:1] in (["nameserver"], ["options"])]
        self.assertTrue([line for line in kept if line.startswith("nameserver")],
                        "no nameserver in the resolv.conf Docker wrote: %s" % generated)
        os.makedirs(self.resolv_dir, exist_ok=True)
        resolv_conf = os.path.join(self.resolv_dir, "resolv.conf")
        with open(resolv_conf, "w", encoding="utf-8") as f:
            f.write("\n".join(["search %s" % SEARCH_DOMAIN] + kept) + "\n")
        os.chmod(resolv_conf, 0o644)
        say("resolv.conf of the search-domain nginx: %s" % " | ".join(["search %s" % SEARCH_DOMAIN] + kept))
        run(["docker", "run", "-d", "--name", self.search_nginx, "--network", self.search_network,
             "-v", "%s:/etc/resolv.conf:ro" % resolv_conf,
             "--user", "101:101", "--read-only", "--tmpfs", "/tmp", frontend_image])

        def in_nginx(*args: str, label: str = "") -> str:
            return run(["docker", "exec", self.search_nginx] + list(args), capture=True, label=label)

        deadline = time.monotonic() + 120
        while True:
            healthy = subprocess.run(["docker", "exec", self.search_nginx, "curl", "-fsS", "-o", "/dev/null",
                                      "http://127.0.0.1:5102/healthz"], stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE)
            if healthy.returncode == 0:
                break
            if time.monotonic() > deadline:
                run(["docker", "logs", self.search_nginx], check=False)
                self.fail("the nginx with the search domain did not start")
            time.sleep(2)

        def resolved(name: str) -> str:
            return in_nginx("dig", "+short", "+nosearch", name, "A")

        bare_web = resolved("skein-web")
        bare_api = resolved("skein-api")
        qualified_api = resolved("skein-api.%s" % SEARCH_DOMAIN)
        say("DNS in the search-domain nginx: skein-web %r, skein-api %r, skein-api.%s %r"
            % (bare_web, bare_api, SEARCH_DOMAIN, qualified_api))
        self.assertTrue(bare_web, "skein-web does not resolve")
        self.assertEqual(bare_api, "", "the bare skein-api resolves")
        self.assertTrue(qualified_api, "skein-api.%s does not resolve" % SEARCH_DOMAIN)

        def curl_mcp(body: dict[str, Any], session: str = "") -> tuple[str, str]:
            args = ["curl", "-sS", "-i", "-X", "POST", "http://127.0.0.1:5102/mcp",
                    "-H", "Content-Type: application/json",
                    "-H", "Accept: application/json, text/event-stream",
                    "-H", "X-Skein-Api-Key: %s" % key]
            if session:
                args += ["-H", "Mcp-Session-Id: %s" % session]
            # The command carries the API key: a failure names the request only.
            raw = in_nginx(*(args + ["--data-raw", json.dumps(body)]),
                           label="curl POST /mcp %s in the search-domain nginx" % body.get("method"))
            head, _, payload = raw.replace("\r\n", "\n").partition("\n\n")
            return head, payload

        head, payload = curl_mcp({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                  "params": {"protocolVersion": MCP_PROTOCOL_VERSION, "capabilities": {},
                                             "clientInfo": {"name": "cutover-check", "version": "1"}}})
        self.assertTrue(head.startswith("HTTP/1.1 200"), head)
        session = re.search(r"(?im)^mcp-session-id:\s*(\S+)", head)
        self.assertTrue(session, "no Mcp-Session-Id through the search-domain nginx")
        assert session is not None
        head, payload = curl_mcp({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                                 session.group(1))
        self.assertTrue(head.startswith("HTTP/1.1 200"), head)
        replies = sse_messages(payload.encode()) or [json.loads(payload)]
        tools = [t["name"] for t in replies[0]["result"]["tools"]]
        self.assertIn("skein_get_monitor_script", tools)
        self.assertIn("MCP upstream skein-api.%s:%d" % (SEARCH_DOMAIN, MCP_PORT),
                      "\n".join(container_logs(self.search_nginx)))
        say("MCP initialize and tools/list through the search-domain nginx")

        run(["docker", "rm", "-f", self.search_nginx])
        run(["docker", "network", "disconnect", self.search_network, api])
        run(["docker", "network", "disconnect", self.search_network, self.container("skein-web")])
        run(["docker", "network", "rm", self.search_network])
        self.created_networks.remove(self.search_network)
        # The file served only this container; it is not a result of the run.
        os.remove(resolv_conf)
        os.rmdir(self.resolv_dir)

    def sigterm_check(self, key: str) -> None:
        api = self.container("skein-api")
        log_lines_before = len(container_logs(api))
        mcp = Mcp(key)
        mcp.initialize()
        stream = EventStream(mcp)
        self.assertEqual(stream.status, 200)
        self.assertTrue(stream.first_ping.wait(HEARTBEAT_TIMEOUT_SECONDS), "no heartbeat before the stop")

        # A POST whose body is still on its way: nginx forwards it unbuffered,
        # so skein-api has admitted the request and waits for the rest.
        body = json.dumps({"jsonrpc": "2.0", "id": 99, "method": "tools/list", "params": {}}).encode()
        post = http.client.HTTPConnection(PUBLIC_HOST, PUBLIC_PORT, timeout=120)
        post.putrequest("POST", "/mcp")
        for name, value in mcp.headers().items():
            post.putheader(name, value)
        post.putheader("Content-Length", str(len(body)))
        post.endheaders()
        post.send(body[:10])
        time.sleep(2)

        # The stream must still be open when the stop begins: its end then
        # belongs to the stop, not to anything before it.
        self.assertFalse(stream.ended.is_set(), "the GET stream ended before the stop: %s" % stream.outcome)
        started = time.monotonic()
        stopper = subprocess.Popen(self.compose_base + ["stop", "skein-api"], cwd=ROOT, env=self.env,
                                   stdout=sys.stderr, stderr=sys.stderr)
        self.assertTrue(stream.ended.wait(self.grace_seconds), "the GET stream was not closed")
        say("GET stream ended %.1f s after the stop began: %s" % (stream.ended_at - started, stream.outcome))
        self.assertGreaterEqual(stream.ended_at, started)
        self.assertEqual(stream.outcome, "eof", "the GET stream did not end with a normal EOF")
        post.send(body[10:])
        response = post.getresponse()
        answer = response.read()
        say("the POST in progress got HTTP %d" % response.status)
        self.assertEqual(response.status, 200, answer[:300])
        if (response.headers.get("Content-Type") or "").startswith("text/event-stream"):
            reply = [m for m in sse_messages(answer) if m.get("id") == 99][0]
        else:
            reply = json.loads(answer)
        self.assertIn("tools", reply.get("result", {}), reply)
        post.close()
        stream.close()

        self.assertEqual(stopper.wait(timeout=self.grace_seconds + 30), 0)
        elapsed = time.monotonic() - started
        state = inspect(api)["State"]
        say("skein-api stopped in %.1f s with exit code %d" % (elapsed, state["ExitCode"]))
        self.assertLess(elapsed, self.grace_seconds)
        self.assertEqual(state["ExitCode"], 0)
        logs = container_logs(api)[log_lines_before:]
        errors = []
        for line in logs:
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict) and str(record.get("level", "")).upper() in ("ERROR", "FATAL"):
                errors.append(line)
        self.assertEqual(errors, [], "skein-api logged errors while stopping")

    # ---- teardown ----

    def teardown_all(self) -> None:
        """Every cleanup action runs on its own. A resource that is already
        gone counts as cleaned; any other failure is collected and raised at
        the end (test_cutover only reports it when the test already failed)."""
        failures: list[str] = []

        def attempt(what: str, action: Callable[[], object]) -> None:
            try:
                action()
            except Exception as exc:
                failures.append("%s: %s" % (what, exc))

        def docker(what: str, args: list[str], env: dict[str, str] | None = None) -> None:
            result = subprocess.run(args, cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    text=True)
            gone = re.search(r"(?i)no such|not found", result.stderr or "")
            if result.returncode != 0 and not gone:
                failures.append("%s exited with %d: %s" % (what, result.returncode, (result.stderr or "").strip()[-300:]))

        for monitor in self.monitors:
            if monitor.stderr:
                say("monitor stderr tail: %s" % monitor.stderr[-15:])
            attempt("kill the monitor", monitor.kill)
        if self.stack_network in self.created_networks:
            if len(self.steps) < 12:
                attempt("stack logs", lambda: self.compose("logs", "--no-color", "--tail", "60", *SERVICES,
                                                           check=False))
                if self.search_network in self.created_networks:
                    attempt("search-domain nginx logs",
                            lambda: run(["docker", "logs", self.search_nginx], check=False))
            for name in (self.search_nginx, self.holder):
                docker("docker rm -f %s" % name, ["docker", "rm", "-f", name])
            say("taking the stack down")
            docker("docker compose down", self.compose_base + ["down", "-v", "--remove-orphans"], env=self.env)
        for network in reversed(self.created_networks):
            docker("docker network rm %s" % network, ["docker", "network", "rm", network])
        for tag in self.built_tags:
            docker("docker rmi %s" % tag, ["docker", "rmi", tag])
        resolv_conf = os.path.join(self.resolv_dir, "resolv.conf")
        for path, remove in ((resolv_conf, os.remove), (self.resolv_dir, os.rmdir)):
            if os.path.exists(path):
                attempt("remove %s" % path, lambda p=path, r=remove: r(p))
        if failures:
            raise RuntimeError("teardown: %s" % "; ".join(failures))


if __name__ == "__main__":
    unittest.main()
