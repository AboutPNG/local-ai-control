# Local AI Control

A lightweight Linux desktop application (Qt6 / PySide6) for managing local AI services (`llama.cpp`, `OpenClaw`, `Ollama`), monitoring GPU VRAM and system RAM/swap usage, loading/unloading `llama.cpp` router models, and safely cleaning up leftover local AI processes.

## Features

- **Systemd Service Controls**: Start, stop, and restart installed AI services (`llama-server.service`, `openclaw-gateway.service`, `ollama.service`), plus one-click **Start all** / **Stop all**, live RAM usage, and crash-loop detection with recent journal logs.
- **llama.cpp Model Management**: View models served by the `llama.cpp` router (`http://127.0.0.1:8080` by default) and load or unload them directly from the UI.
- **Live GPU & Memory Monitoring**: Uses NVML (`libnvidia-ml.so.1`) directly via `ctypes` with automatic fallback to `nvidia-smi` (zero CUDA/GL context overhead, supports multi-GPU setups), alongside RAM and swap usage bars.
- **Safe Leftover Cleanup**: Detects orphaned local AI runtime processes (`llama-server`, `llama-cli`, `ollama`, `koboldcpp`, `lms`, `vllm`, etc.) that are not owned by a running systemd unit, plus crash-looping services and loaded models, and lets you confirm before cleaning up. Non-AI GPU processes (desktop compositor, browsers, Discord, games) are shown for visibility and **never touched**.
- **Low Overhead**: Polls every 3s while focused, slows to 10s in the background, and pauses polling completely when minimized or hidden (or disable auto-refresh for manual-only mode).

## Quick Install (Any Linux Distro)

Clone the repository and run the universal installer:

```bash
git clone https://github.com/<your-username>/local-ai-control.git
cd local-ai-control
./install.sh
```

`install.sh` automatically detects your Linux distribution and package manager, installs Python 3 / Qt6 / `psutil` dependencies (or creates an isolated virtual environment when needed), installs the `local-ai-control` command, and registers a desktop application menu entry.

### Supported Distributions

| Distribution Family | Package Manager | How Dependencies Are Installed |
|---|---|---|
| Debian, Ubuntu, Linux Mint, Pop!_OS, Kali | `apt-get` | Installs Python 3 + `venv` + Qt6 runtime libs, then `PySide6` & `psutil` in a local venv |
| Arch Linux, Manjaro, EndeavourOS, CachyOS | `pacman` | Installs native `python`, `pyside6`, and `python-psutil` |
| Fedora, RHEL, CentOS Stream, Rocky, Alma, Nobara | `dnf` / `yum` | Installs native `python3-pyside6` & `python3-psutil`, or falls back to venv |
| openSUSE Tumbleweed / Leap | `zypper` | Installs native `python3-pyside6` & `python3-psutil`, or falls back to venv |
| Alpine Linux | `apk` | Installs `python3`, `py3-psutil`, `py3-pyside6` (or falls back to venv) |
| Void Linux | `xbps-install` | Installs Python 3 + Qt6 runtime libs + venv |
| Immutable / Other Linux (Silverblue, NixOS, Gentoo, etc.) | Automatic fallback | Uses existing Python 3 + isolated per-user virtual environment |

### Installer Options

```bash
./install.sh                    # Per-user install in ~/.local (default, no root needed for app files)
./install.sh --system           # System-wide install in /usr/local (requires sudo/root)
./install.sh --prefix /opt/app  # Install to a custom prefix
./install.sh --venv             # Force creating an isolated Python virtual environment
./install.sh --no-deps          # Skip distro package manager installs
./install.sh --no-desktop       # Skip creating the .desktop application menu entry
./install.sh -y                 # Non-interactive package manager prompts
./uninstall.sh                  # Remove the per-user installation (use --system for system-wide)
```

## Usage

Launch **Local AI Control** from your desktop application menu, or run it from a terminal:

```bash
# Open the GUI
local-ai-control

# Print detected services, models, GPUs, RAM, processes, and cleanup plan (no GUI)
local-ai-control --check

# Point to a custom llama.cpp server URL
local-ai-control --llama-url http://127.0.0.1:8081
# or via environment variable:
LOCAL_AI_CONTROL_LLAMA_URL=http://127.0.0.1:8081 local-ai-control

# Render an offscreen screenshot
QT_QPA_PLATFORM=offscreen local-ai-control --screenshot preview.png
```

## Supported Services

Local AI Control automatically hides any service that is not installed on your system:

| Unit | Scope | Default Port | Notes |
|---|---|---|---|
| `llama-server.service` | User (`--user`) | `8080` | `llama.cpp` server / router |
| `openclaw-gateway.service` | User (`--user`) | `18789` | OpenClaw web GUI & agents |
| `ollama.service` | System | `11434` | Uses `pkexec` (polkit) when starting/stopping |

## Requirements

- Linux with Python 3.9+
- `PySide6 >= 6.5`
- `psutil >= 5.9`
- Optional:
  - `systemd` (`systemctl` / `journalctl`) for service management
  - `polkit` (`pkexec`) for managing system-wide units like `ollama.service`
  - NVIDIA driver (`libnvidia-ml.so.1` or `nvidia-smi`) for GPU VRAM, utilization, and temperature monitoring

## Development & Testing

Run the unit test suite (no GPU or systemd changes required):

```bash
python3 -m unittest discover -s tests -v
```

Syntax-check the installer scripts:

```bash
bash -n install.sh uninstall.sh
```

## License

MIT License — see [LICENSE](LICENSE).
