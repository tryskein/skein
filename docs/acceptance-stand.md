# Acceptance stand on the test machines

A stand is a disposable Skein stack held on a test machine for checks by hand
or by agents against a live Skein: an agent connects to its MCP server, a
person opens its UI. It runs as a progon kind of `.progon/skein.toml`, so the
stack lives on the test machine and nothing is started where the agents run.

| Kind | Images |
|---|---|
| `progon skein stand` | built in the run from the working trees of skein-api, skein-web and skein-frontend (`projects/<service>`) |
| `progon skein stand-published` | the release pinned in `versions.env`, nothing is built |

The wrapper test `.progon/stand_test.py` starts `docker-compose.local.yml`
(with the overlay `.progon/stand.compose.yml`) through the run's Docker broker,
waits until skein-api and skein-frontend are healthy and the MCP endpoint
answers, prints what it started and holds the stack. Its verdict says only whether the stack came up.

The broker publishes the stack's ports on the loopback of the test machine
only: `127.0.0.1:8080` (UI, MCP, `/agent/v1`), `127.0.0.1:5103` (public REST
API) and `127.0.0.1:3900` (S3, presigned attachment URLs). The ports are fixed
by the compose file, so **one stand per test machine at a time**.

The commands below use `<run>` for the run id progon prints at start,
`<vm>` for the SSH address of the test machine the run took (as in the progon
client configuration), `<vm-root>` for its progon-server root and `<grant>` for
the run's grant id.

## 1. Record the revisions

The snapshot of a run is the working trees as they are, committed or not. A
stand that must match given commits starts from clean trees:

```bash
for r in . projects/skein-api projects/skein-web projects/skein-frontend; do
  echo "$r $(git -C "$r" rev-parse HEAD) changes=$(git -C "$r" status --porcelain | wc -l)"
done
```

Every line must show `changes=0`. Keep the four hashes.

## 2. Start

```bash
progon skein stand --background            # or: progon skein stand-published --background
progon status <run>                        # names the test machine and the grant
```

The run records the HEAD of each tree and whether it was dirty in
`~/.cache/progon/runs/<run>/plan.json`, key `snapshot.repositories`
(`head`, `dirty`), before it copies the files. So do not change the four
trees (no commit, checkout or edit) until the run has printed
`stand: ready` (step 3). Then run the loop of step 1 again: it must still
print the same hashes with `changes=0`, and they must equal `head` with
`dirty` false. Otherwise the stand is not the one asked for: remove it
(step 6).

## 3. Wait for `stand: ready`

The wrapper writes its `stand:` lines while the run goes on; progon keeps them
on the test machine:

```bash
ssh <vm> "grep '^stand:' <vm-root>/runs/<grant>/results/python/stream.log"
```

`progon status <run>` shows the last of them. The stand is up when
`stand: ready` appears. The lines before it name:

- `stand: image <service> <image> <image id>` — the image each service
  container runs (with `stand`, `<image>` is the name the broker gave the
  build; the id is what counts). With `stand` the wrapper fails the run if a
  container runs any image other than the one it built from the snapshot, so
  together with step 2 the stand runs the recorded commits.
- `stand: port <service> <port> -> <address>` — where the broker published
  the port on the test machine.

A run that ends before `stand: ready` failed to bring the stack up:
`progon wait <run>` and `progon show <run> --failed` show why.

## 4. Reach the stand

From the machine where the agent or the person works, forward a local port to
the stand over SSH (`-f` puts ssh in the background once the forward is up;
step 6 ends that ssh process):

```bash
ssh -f -N -o ExitOnForwardFailure=yes -L 127.0.0.1:18080:127.0.0.1:8080 <vm>
curl -fsS http://127.0.0.1:18080/healthz          # → 200
```

Keep the local port **18080**: the stand's `SKEIN_AGENT_PUBLIC_URL` is
`http://127.0.0.1:18080` (`STAND_PUBLIC_URL` in the kind), and the task
monitor's bootstrap points agents to that address. Attachments need a second
forward, `-L 127.0.0.1:3900:127.0.0.1:3900`, because presigned URLs name
`localhost:3900`.

## 5. Get an API key and check MCP

The stand starts with an empty database and the seeded admin
(`admin@test.com`, the development password of `docker-compose.local.yml`).
Sign in and create a key through the forwarded port. The session cookie and
the key are kept in a private temporary directory, never in the working tree
and never printed:

```bash
secrets="$(mktemp -d)"      # mode 700; removed in step 6
curl -sS -o /dev/null -w 'login %{http_code}\n' -c "$secrets/cookies" \
  -H 'Content-Type: application/json' \
  -d '{"email":"admin@test.com","password":"qwerty12qwerty"}' \
  http://127.0.0.1:18080/api/auth/login                           # login 200
curl -sS -o "$secrets/key.json" -w 'key %{http_code}\n' -b "$secrets/cookies" \
  -H 'Content-Type: application/json' \
  -d '{"label":"acceptance stand","permissions":{"level":"manage","admin":false},"scope":{"mode":"all"}}' \
  http://127.0.0.1:18080/api/v1/me/api-keys                       # key 201
```

`$secrets/key.json` holds the key in `plainKey` (the `ska_` key, shown only
once).

Register the stand in the agent's MCP client as a server of its own
(`http://127.0.0.1:18080/mcp`, header `X-Skein-Api-Key: <key>`), next to any
other Skein server it has, and call `skein_whoami`: it answers with the user
`admin`. The key lives and dies with the stand's database.

Where the server is registered:

- Only in a new, empty working folder made for the acceptance agent, never in
  an existing working folder (its own configuration would be overwritten and
  then deleted in step 6) and never in the client's user-wide or otherwise
  shared configuration. For Claude Code the folder gets a `.mcp.json` with the
  server and a `.claude/settings.local.json` that enables it, so it is used
  without an approval prompt. The key goes from `$secrets/key.json` into the
  file, not through a command line:

  ```bash
  agent_dir=<a new folder the agent's client may open>
  mkdir -m 700 "$agent_dir" "$agent_dir/.claude"
  python3 - "$secrets/key.json" "$agent_dir" <<'EOF'
  import json, os, sys
  key = json.load(open(sys.argv[1]))["plainKey"]
  os.umask(0o077)
  server = {"type": "http", "url": "http://127.0.0.1:18080/mcp",
            "headers": {"X-Skein-Api-Key": key}}
  json.dump({"mcpServers": {"skein-stand": server}},
            open(os.path.join(sys.argv[2], ".mcp.json"), "w"), indent=2)
  json.dump({"enabledMcpjsonServers": ["skein-stand"]},
            open(os.path.join(sys.argv[2], ".claude", "settings.local.json"), "w"), indent=2)
  EOF
  ```

- The folder is not in any repository, and it is removed together with the
  stand (step 6).
- A client that cannot take an MCP server from its working folder without a
  change to its shared configuration is not connected to a stand: ask the
  owner of the check instead of editing that configuration.
- The acceptance agent is started the standard way of the environment it
  works in, where its client is already signed in, with `$agent_dir` as its
  working folder. When that environment is an agent orchestrator such as
  Zavod, the agent is started only by the orchestrator's own launch, into a
  place where the agent is already signed in. No new environment (container,
  machine, account) is set up for a stand, no credentials are copied, and the
  check takes as few steps as it needs: one task, one answer, then the agent
  is stopped.

## 6. Remove

```bash
progon cancel <run>
progon wait <run>      # returns once the run has ended and its grant is released
```

The broker labels every container, volume and network of the run with
`progon.grant=<grant>`, and releasing the grant removes them. Check that
nothing of the stand is left and that its ports are free; the command exits
non-zero and prints what it found when something is left:

```bash
ssh <vm> 'g=<grant>
left="$(docker ps -aq --filter label=progon.grant=$g)
$(docker volume ls -q --filter label=progon.grant=$g)
$(docker network ls -q --filter label=progon.grant=$g)
$(ss -Hltn "src 127.0.0.1 and ( sport = :8080 or sport = :5103 or sport = :3900 )")"
left="$(printf "%s\n" "$left" | sed "/^$/d")"
[ -z "$left" ] || { printf "left on the test machine:\n%s\n" "$left"; exit 1; }'
```

Stop the agents that used the stand, delete `$agent_dir` and `$secrets` of
step 5, and close the SSH forwards. Without `progon cancel` the stand goes
down by itself after `STAND_HOLD_SECONDS` (13200 s); the run's timeout
(14400 s) is the upper bound. A stand needed for longer is started again from step 1: the new stand
has a new, empty database.
