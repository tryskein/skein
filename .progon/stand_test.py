"""Keeps a disposable Skein stack (a "stand") running on a test machine.

The stand is for checks by hand or by agents against a live Skein: it is not
a test of its own, and its verdict says only whether the stack came up. The
python adapter of progon runs this file because progon has no adapter for
plain scripts.

What it does, in order:

1. Takes the images: `STAND_IMAGES=build` builds skein-api, skein-web and
   skein-frontend from the snapshot (`projects/<service>`, the working trees
   the run recorded with their HEADs); `STAND_IMAGES=published` uses the
   release pinned in versions.env.
2. Starts docker-compose.local.yml (with .progon/stand.compose.yml) through
   the run's Docker broker. The broker publishes the stack's ports on the
   loopback of the test machine; the lines `stand: port ...` name them.
3. Waits until skein-api and skein-frontend are healthy and the MCP endpoint
   of the entry point answers, prints the image of every service container
   (in build mode it must be the image built in step 1) and the line
   `stand: ready`.
4. Holds the stack for `STAND_HOLD_SECONDS`, then takes it down; it also
   takes it down when a step fails or the test timeout ends it. `progon
   cancel <run>` removes it earlier, and not through this file: cancel stops
   the whole runner container, whose first process is progon's shell, so this
   process gets no signal to act on. The stack goes with the grant: the
   broker labels every container, volume and network the run creates with
   `progon.grant`, and releasing the grant removes them all.

Every `stand:` line goes to stderr at once, so it can be read while the run
is still going; the unittest result line comes last on stdout.
"""
import json
import os
import signal
import subprocess
import sys
import time
import types
import unittest
from typing import NoReturn

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SERVICES = ("skein-api", "skein-web", "skein-frontend")
HEALTH_TIMEOUT_SECONDS = 900
MCP_TIMEOUT_SECONDS = 120
BUILD_TAG = "worktree"
BUILD_REGISTRY = "skein-stand"


def say(message: str) -> None:
    sys.stderr.write("stand: %s\n" % message)
    sys.stderr.flush()


def required_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError("%s is not set (the stand kind of .progon/skein.toml sets it)" % name)
    return value


def run(args: list[str], env: dict[str, str], capture: bool = False) -> str:
    result = subprocess.run(
        args,
        cwd=ROOT,
        env=env,
        stdout=subprocess.PIPE if capture else sys.stderr,
        stderr=sys.stderr,
        text=True,
    )
    if result.returncode != 0:
        raise RuntimeError("%s exited with %d" % (" ".join(args), result.returncode))
    return result.stdout.strip() if capture else ""


def stop_on_sigterm(signum: int, frame: types.FrameType | None) -> NoReturn:
    # The test timeout of the kind (timeout(1) around this process) ends it
    # with SIGTERM; turning that into SystemExit lets the finally block take
    # the stack down. progon cancel does not come this way (see the module
    # docstring).
    raise SystemExit("stand: stopped by signal %d" % signum)


class Stand(unittest.TestCase):
    def test_stand(self) -> None:
        mode = required_env("STAND_IMAGES")
        if mode not in ("build", "published"):
            self.fail("STAND_IMAGES=%s, expected build or published" % mode)
        public_url = required_env("STAND_PUBLIC_URL")
        hold_seconds = int(required_env("STAND_HOLD_SECONDS"))
        grant = required_env("PROGON_GRANT_ID")

        env = dict(os.environ)
        env["STAND_NETWORK"] = "skein-stand-%s" % grant
        env["SKEIN_AGENT_PUBLIC_URL"] = public_url
        # The browser opens the stand at the forwarded public URL, so that is
        # the origin the bucket's CORS rule must allow for attachments.
        env["S3_CORS_ALLOWED_ORIGINS"] = public_url
        if mode == "build":
            # The shell environment wins over --env-file, so the image names of
            # the base file resolve to the images built below.
            env["SKEIN_REGISTRY"] = BUILD_REGISTRY
            env["SKEIN_VERSION"] = BUILD_TAG
        compose = [
            "docker", "compose",
            "--env-file", "versions.env",
            "-f", "docker-compose.local.yml",
            "-f", ".progon/stand.compose.yml",
            "-p", "skein-stand-%s" % grant,
        ]

        signal.signal(signal.SIGTERM, stop_on_sigterm)
        built: dict[str, str] = {}
        try:
            if mode == "build":
                for service in SERVICES:
                    tag = "%s/%s:skein-%s" % (BUILD_REGISTRY, service, BUILD_TAG)
                    say("building %s from projects/%s" % (tag, service))
                    run(["docker", "build", "-t", tag, "projects/%s" % service], env)
                    built[service] = run(["docker", "image", "inspect", "-f", "{{.Id}}", tag], env, capture=True)

            say("starting the stack (images: %s, agent public URL: %s)" % (mode, public_url))
            run(compose + ["up", "-d"], env)
            self.wait_healthy(compose, env, ("skein-api", "skein-frontend"))
            self.wait_mcp(compose, env)

            for service in SERVICES:
                container = run(compose + ["ps", "-q", service], env, capture=True)
                image_id = run(["docker", "inspect", "-f", "{{.Image}}", container], env, capture=True)
                image_ref = run(["docker", "inspect", "-f", "{{.Config.Image}}", container], env, capture=True)
                say("image %s %s %s" % (service, image_ref, image_id))
                if mode == "build":
                    self.assertEqual(image_id, built[service],
                                     "%s runs an image other than the one built from the snapshot" % service)
            for service, port in (("skein-frontend", "5102"), ("skein-api", "5103"), ("garage", "3900")):
                published = run(compose + ["port", service, port], env, capture=True)
                say("port %s %s -> %s" % (service, port, published))

            say("ready; held for %d s or until progon cancel" % hold_seconds)
            time.sleep(hold_seconds)
            say("hold time is over")
        finally:
            say("taking the stack down")
            down = subprocess.run(compose + ["down", "-v", "--remove-orphans"], cwd=ROOT, env=env,
                                  stdout=sys.stderr, stderr=sys.stderr)
            if down.returncode != 0:
                raise RuntimeError("docker compose down exited with %d: the stack may be left on the test machine"
                                   % down.returncode)

    def wait_healthy(self, compose: list[str], env: dict[str, str], services: tuple[str, ...]) -> None:
        # Every service of the stack restarts unless stopped, so a container
        # that is exited or restarting may still come up: only the budget ends
        # the wait. `ps -a` also lists a stopped container.
        deadline = time.monotonic() + HEALTH_TIMEOUT_SECONDS
        pending = list(services)
        last_state: dict[str, str] = {}
        while pending:
            for service in list(pending):
                container = run(compose + ["ps", "-a", "-q", service], env, capture=True)
                if not container:
                    self.fail("%s has no container" % service)
                state = json.loads(run(["docker", "inspect", "-f", "{{json .State}}", container], env, capture=True))
                restarts = run(["docker", "inspect", "-f", "{{.RestartCount}}", container], env, capture=True)
                health = (state.get("Health") or {}).get("Status")
                if health == "healthy":
                    say("%s is healthy" % service)
                    pending.remove(service)
                else:
                    last_state[service] = "status %s, health %s, restarts %s" % (state.get("Status"), health, restarts)
            if pending and time.monotonic() > deadline:
                for service in pending:
                    run(compose + ["logs", "--no-color", "--tail", "100", service], env)
                self.fail("not healthy within %d s: %s" % (
                    HEALTH_TIMEOUT_SECONDS, "; ".join("%s (%s)" % (name, last_state[name]) for name in pending)))
            if pending:
                time.sleep(5)

    def wait_mcp(self, compose: list[str], env: dict[str, str]) -> None:
        # Healthy services answer /healthz, which checks none of their
        # dependencies. The stand is for MCP clients, so it is ready only when
        # the MCP endpoint of the entry point (frontend nginx -> the MCP
        # listener of skein-api) answers: without an API key that answer is 401.
        deadline = time.monotonic() + MCP_TIMEOUT_SECONDS
        probe = compose + [
            "exec", "-T", "skein-frontend",
            "curl", "-sS", "-o", "/dev/null", "-w", "%{http_code}", "-X", "POST",
            "-H", "Content-Type: application/json", "-H", "Accept: application/json, text/event-stream",
            "--data-raw", "{}", "http://localhost:5102/mcp",
        ]
        while True:
            answer = subprocess.run(probe, cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    text=True)
            code = answer.stdout.strip()
            if code == "401":
                say("MCP endpoint answers (401 without an API key)")
                return
            if time.monotonic() > deadline:
                self.fail("the MCP endpoint did not answer 401 within %d s: HTTP %s, %s"
                          % (MCP_TIMEOUT_SECONDS, code or "none", answer.stderr.strip()))
            time.sleep(5)


if __name__ == "__main__":
    unittest.main()
