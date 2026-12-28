# Explainer: Docker and the public demo (v2 Stage 3)

## The pieces

| File | What it does |
|---|---|
| `Dockerfile` | builds ONE image: Python 3.12, git, the packages (CPU-only torch), the embedding model, the code |
| `.dockerignore` | keeps `.env`, `.git`, the Windows `.venv` and `runtime/` out of the image |
| `docker-compose.yml` | starts that image twice, with two different commands: `api` and `ui` |
| `scripts/docker_check.py` | plays Scenario 1 against the running containers, through the UI's own `ApiClient` |
| `packages.txt` | the system packages Streamlit Community Cloud installs (git) |
| `ui/demo.py` | the public demo: data per visitor, one run at a time, cleanup |

```
browser -> 127.0.0.1:8501 -> ui container  (streamlit, UI_MODE=api, no database)
                                 | http://api:8000   (compose gives every service its name as a host name)
                                 v
browser -> 127.0.0.1:8000 -> api container (uvicorn) -> /app/runtime = the "runtime" volume
                                 |-- app.db, rag_index/
                                 '-- workspaces/<session>/   git copy of sandbox_app, pytest runs here
```

## What happens on `docker compose up --build`

1. Docker sends the folder to the builder, without the files in `.dockerignore`.
2. `requirements.txt` is copied and installed BEFORE the code. Each instruction is a cached layer, so changing
   a Python file does not reinstall torch.
3. The embedding model is downloaded into the image, so a container starts without internet access.
4. The code is copied as root and the image switches to the user `app`. The running program can write only to
   `runtime/` and its home folder: it cannot change its own code.
5. `api` starts. If no `JWT_SECRET` was given, its command creates a random one.
6. The health check calls `GET /health` inside the container and also requires `"database": "ok"`.
7. `ui` waits for `condition: service_healthy`, so it never starts against an API that is still loading.

## The public demo in one minute

`PUBLIC_DEMO=true` makes `ui/app.py` use `DemoVisitors` (`ui/demo.py`), created once per server:

- **Separate data:** each browser session gets a random id and its own folder with its own SQLite file, search
  index and workspaces. Being "admin" there means admin of your own copy.
- **Replay only:** the Groq key is removed from the settings and the client is always built with the recorded
  answers. The switch is not just hidden; there is nothing behind it.
- **One heavy run at a time:** a lock. Others see "Please wait" and start automatically.
- **Cleanup:** when a new visitor arrives, folders idle for more than 2 hours are deleted, except those whose
  run is active or waiting. "Mark as in use" and "delete" take the same lock, so they cannot overlap.

## Interview questions

1. **Why one image for two services?** The API and the UI share the code and the packages. One image means one
   build and no version mismatch. The cost: the UI container also carries torch, which it does not load in api
   mode.
2. **How do you keep secrets out of the image?** `.dockerignore` excludes `.env`, and the Dockerfile has no
   secret in `ARG` or `ENV` (those stay visible in `docker history`). Compose passes them as environment
   variables when the container starts.
3. **Why a non-root user?** The bug agent runs test code that an LLM wrote. If that code misbehaves, it has a
   normal user's rights: it cannot change the application code or install system packages. It limits damage; it
   is not a sandbox.
4. **What does a patch test see of the server's environment?** Only an allowlist (`ALLOWED_ENV` in
   `workspace.py`: PATH, home, temp folder, language). An allowlist is safer than removing known keys, because a
   new secret is hidden by default. A test sets three fake secrets and proves the patch test cannot see them,
   and that the same test fails with the full environment. Limit: both processes are the same Linux user, so
   hostile code could still try to read `/proc/<pid>/environ`.
5. **Why not start a new container for every patch test?** That would be the right isolation, but the API would
   need to start containers, and the simple way is mounting the Docker socket. Whoever controls that socket
   controls the host as root, which is worse than the problem. The next step would be a separate runner service
   with no secrets and no network.
6. **What survives a restart?** Everything in the `runtime` volume. `docker compose down` keeps it, `down -v`
   deletes it. A turn that was running is marked failed at the next start, because there is no durable queue.
7. **How did you check that it fits a small free server?** The container got a hard memory limit with swap
   disabled, because swap would hide a problem. Real browser sessions then ran Scenario 1, Scenario 5, and two
   visitors at the same time, while the script read the kernel's memory numbers and its out-of-memory counter.
8. **How can cleanup never delete a running visitor's data?** Before a run starts or waits, the visitor is added
   to `_in_use` under a lock. Cleanup checks `_in_use` and deletes under the same lock, one folder at a time. A
   test moves the clock 24 hours ahead during an active and a waiting run and checks that both folders are
   still there.
