# `runpod_now` — Personal Cloud Gaming System (macOS & Windows)

A cross-platform orchestrator that runs Steam/Proton games on **ephemeral RunPod GPU pods**, streams low-latency video to your local machine via **Moonlight**, and backs up game saves (**Steam Cloud** + **local vault / Ludusavi**) with SHA-256 verification so every new session picks up right where you left off.

---

## Key Features

- **\$0/mo Storage Cost (Ephemeral Disk):** Games download at datacenter speeds (1–10 Gbps) onto an ephemeral NVMe disk (`/workspace`) when a session starts. When the session ends, the pod is terminated completely and billing stops immediately.
- **Pick Up Where You Left Off (Dual-Layer Save & Pairing Persistence):**
  - On shutdown, Steam exits cleanly (`steam -shutdown`) and waits for **Steam Cloud** sync to finish.
  - Non-Steam-Cloud games, custom paths, and Proton prefix saves are backed up via **Ludusavi**, transferred over pure-Python **SFTP**, and verified with **SHA-256**.
  - **Per-Session Sunshine Credentials & Persistent Moonlight Pairing:** Each session generates a unique Sunshine Web UI password (displayed in the UI and CLI). After your first PIN pairing, `sunshine_state.json` and `credentials/` certificates are stored in your local vault and restored automatically onto subsequent ephemeral pods.
  - If backup or SHA-256 verification fails, the pod is **intentionally kept alive** to prevent data loss.
  - Keeps up to 10 versioned local snapshots with one-click rollback (`runpod-now saves rollback <id>`).
- **Truly Cross-Platform (macOS & Windows):** Requires no external `rsync` or WSL; pure Python (`paramiko` SFTP) runs identically on macOS and Windows 10/11.
- **GeForce NOW-Style Native Desktop App (`runpod-now ui`):**
  - **Game Library:** Steam cover art with deterministic offline geometric SVG fallbacks, Ludusavi save matching, pinning/add/edit/delete, and one-click **Play** launch.
  - **5-Stage Live Rig Lifecycle:** Real-time visibility across `GPU Selection -> Ephemeral Pod -> SSH Tunnel -> Save Sync -> Moonlight Stream` with live duration and estimated USD cost counters.
  - **GPU Market, Save Vault & Spend Analytics:** Per-session and cumulative spend SVG charts, SHA-256-verified rollback controls, and orphan pod auditing (active sessions are protected).
  - **Hardened Local Control Server:** Strictly bound to `127.0.0.1` with `Host` (DNS rebinding), `Origin` (CSRF), and `Content-Type: application/json` enforcement. RunPod API keys are sent via `Authorization: Bearer` headers and scrubbed from error messages.
  - **Keyboard & Accessibility:** Instant search via `/` or `Cmd/Ctrl+K`, accessible custom select menus, full keyboard navigation, and a high-contrast True-Black Flat design system ([DESIGN.md](DESIGN.md)).
- **One-Click Install & Launch:** Pressing **Play** queues the game before Steam starts, installs it, selects the bundled Proton build and launches it. The app shows login, download speed, remaining time and launch state live.
- **Low-Latency Stream Relay:** RunPod forwards TCP only. UDP is spread over 16 parallel TCP connections, so one lost packet delays about 6 % of a frame, which forward error correction rebuilds, instead of freezing the whole stream. Input and audio are sent twice on different connections.
- **Optional Tailscale 1:1 UDP:** When `tailscale_auth_key` is configured, the container joins your Tailscale mesh network and streams directly over `100.x.y.z` with zero NAT port remapping.
- **Cost Safety (Watchdog & Pre-Flight Checks):** Validates prerequisites before launching billed pods, automatically terminates half-booted pods on startup failures, and runs an in-container watchdog that backs up saves and self-terminates idle pods (default: 15 min; a running game download counts as activity). RunPod itself also deletes the pod 30 minutes after the maximum session time, even if the container has crashed.

---

## Zero External Setup (Standalone Desktop App & Installer)

End users do **not** need Docker, Python, Homebrew, or a separate Moonlight installation on their computer:

- **Prebuilt Public Cloud Image:** Uses `ghcr.io/mertcanureten/runpod-now:latest` by default — RunPod pulls the streaming container directly in the cloud.
- **Embedded Moonlight:** The official Moonlight streaming client is bundled inside the installer (`vendor/`), or automatically downloaded into the app's own data directory on first launch in dev mode (no `sudo` on macOS, no UAC prompt on Windows).
- **Embedded SSH Keys:** Generates an app-internal `Ed25519` keypair in pure Python on first launch without requiring `ssh-keygen`.
- **Native Brand Icons:** Generates macOS (`.icns`) and Windows (`.ico`) icons in pure Python with zero external image dependencies.
- **In-App Onboarding:** Enter your RunPod API key on the first screen, verify your connection, and start playing.

### Build a Standalone Installer (`.dmg` / `Setup.exe`)

Bundle Python, the UI, icons, and Moonlight into a single self-contained installer:

```bash
# macOS: produces signed dist/runpod_now.app and dist/runpod_now-macOS-Installer.dmg
# Windows: produces dist/runpod_now-Windows-Setup.exe (or a one-click .zip if Inno Setup is absent)
.venv/bin/runpod-now build-installer
```

### Automated GitHub Actions Workflows

Three workflows live under [`.github/workflows/`](.github/workflows):

- **`ci.yml`:** Runs the full `pytest` suite across `ubuntu-latest`, `macos-latest`, and `windows-latest`.
- **`docker-image.yml`:** Builds `docker/Dockerfile` for `linux/amd64` and pushes it to `ghcr.io/mertcanureten/runpod-now:latest`.
- **`release-installers.yml`:** On `v*` tags (`git tag v0.1.0 && git push --tags`), builds the standalone macOS `.dmg` and Windows `Setup.exe` installers and attaches them to the GitHub Release.

---

## First-Time Steam Login

You never enter your Steam password into `runpod_now`. Once connected over Moonlight:

1. Start a session with **Steam Big Picture** (or click **Play** on any game).
2. Moonlight pairs automatically and opens Steam's sign-in screen.
3. Scan the QR code with the Steam Mobile app. The game you picked then downloads and starts by itself. Windows games run through the bundled Proton build; no Steam setting has to be changed.
4. Close sessions with **Save & Shut Down**. Steam login files and Sunshine pairing certificates are saved locally and restored on future sessions. Treat the local vault like a password: it contains your Steam login token.

---

## Known Limits

- **Gamepads do not work.** RunPod containers have no `/dev/uinput`, which Sunshine needs to create a virtual controller. Keyboard and mouse work.
- **Games with kernel-level anti-cheat do not run** (for example Valorant, Fortnite, recent Call of Duty and Battlefield titles), because they reject Linux.
- **SteamVR and HDR are not supported.**

---

## How Steam Runs on RunPod

RunPod blocks user namespaces, which Steam's client, its web UI and Proton's container runtime all require. The image works around this in three places:

| Component | Solution | Code |
|---|---|---|
| Steam client and `steamwebhelper` | A mirror of Valve's runtime whose entry points start programs directly | `src/runpod_now/agent/steam_env.py` |
| Proton | A bundled GE-Proton build that does not request the container runtime | `docker/Dockerfile`, `docker/proton/` |
| Native Linux games | Entry points of `SteamLinuxRuntime_*` are replaced after Steam downloads them | `patch_runtime_depots()` |

`src/runpod_now/agent/game_agent.py` supervises Steam inside the pod. Its state is in `/tmp/runpod_now/game_status.json` and its logs are in `/tmp/runpod_now/`.

Every image is smoke-tested under the same restrictions (`docker/smoke-test.sh`) before `latest` is updated.

---

## Developer Setup (macOS & Windows)

### 1. Install Dependencies
```bash
uv sync --extra dev
```

### 2. Run Diagnostics & Version Check
```bash
.venv/bin/runpod-now --version
.venv/bin/runpod-now doctor
```

### 3. Launch the Desktop App
```bash
.venv/bin/runpod-now ui
# or the consoleless GUI entry point:
.venv/bin/runpod-now-app
# or open in your default browser:
.venv/bin/runpod-now ui --browser
```

### 4. Create a Double-Clickable Desktop Launcher
```bash
.venv/bin/runpod-now install-desktop
```
- **macOS:** Creates `~/Applications/runpod_now.app` with the native brand icon.
- **Windows:** Creates a consoleless `runpod_now.vbs` launcher on the Desktop.

---

## Building the Container Image Locally (Optional)

RunPod pods run on `linux/amd64`. If building on Apple Silicon, pass `--platform linux/amd64`:

```bash
docker buildx build \
  --platform linux/amd64 \
  -f docker/Dockerfile \
  -t ghcr.io/mertcanureten/runpod-now:latest \
  --push .
```

---

## CLI Usage

```bash
# 0. Check configuration, SSH keys, Moonlight, local save vault, and RunPod API access
runpod-now doctor
runpod-now --version

# 1. List available EU GPUs and hourly rates
runpod-now gpus

# 2. Start a gaming session (rent GPU -> restore saves -> launch Moonlight)
runpod-now up

# View active pod details, Sunshine Web UI URL, and generated credentials
runpod-now status

# 3. Take an incremental checkpoint save mid-session
runpod-now sync --note "before-boss"

# 4. Shut down safely (wait for Steam Cloud -> download & verify saves -> terminate pod)
runpod-now down

# 5. Inspect local save snapshots / roll back to an earlier snapshot
runpod-now saves list
runpod-now saves rollback <SNAPSHOT_ID>

# 6. Check for any orphaned runpod-now pods (protects active session)
runpod-now recover
```

---

## Running Tests

```bash
pytest -v
```

---

## License

Licensed under the [MIT License](LICENSE).
