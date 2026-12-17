#!/usr/bin/env python3
"""
ciber-dash - Mini web dashboard local para recordar y auditar todas las
personalizaciones declaradas en ciber-scripts para Arch Linux, cruzadas con
el estado en vivo de la maquina.

Uso:
  ciber-dash                Levanta el servidor local y abre el navegador
  ciber-dash --no-open      Levanta el servidor sin abrir el navegador
  ciber-dash --port 9000    Usa un puerto especifico
  ciber-dash --json         Imprime el inventario + estado en JSON y sale
  ciber-dash --repo RUTA    Usa otra ruta del repo ciber-scripts
"""

from __future__ import annotations

import argparse
import configparser
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from urllib.parse import parse_qs, urlparse
import webbrowser

try:
    import yaml
except ImportError:
    print(
        "Error: falta PyYAML (python-yaml). Instalalo o corre ciber-apply.",
        file=sys.stderr,
    )
    sys.exit(1)


DEFAULT_PORT = 8765


def find_repo_root(explicit: str | None) -> Path:
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit).expanduser())
    if env_repo := os.environ.get("CIBER_REPO"):
        candidates.append(Path(env_repo).expanduser())

    # Cuando se ejecuta directo desde el repo (scripts/arch/ciber-dash.py)
    script_path = Path(__file__).resolve()
    if len(script_path.parents) >= 3:
        candidates.append(script_path.parents[2])

    # Checkout administrado por ciber-apply y clon de trabajo habitual
    candidates.append(Path.home() / ".local" / "share" / "ciber-scripts")
    candidates.append(Path.home() / "ciber-scripts")

    for candidate in candidates:
        if (candidate / "ansible" / "group_vars" / "workstations_arch").is_dir():
            return candidate.resolve()

    raise FileNotFoundError(
        "No se encontro el repo ciber-scripts. Pasa --repo /ruta/a/ciber-scripts"
    )


def load_yaml_file(path: Path) -> dict:
    if not path.is_file():
        return {}
    with path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    return data if isinstance(data, dict) else {}


def load_group_vars(repo: Path) -> dict:
    """Carga group_vars/all y encima workstations_arch (igual que Ansible)."""
    merged: dict = {}
    for group in ("all", "workstations_arch"):
        gdir = repo / "ansible" / "group_vars" / group
        if not gdir.is_dir():
            continue
        for yml in sorted(gdir.glob("*.yml")):
            data = load_yaml_file(yml)
            merged.update(data)
    return merged


def run_cmd(cmd: list[str], timeout: float = 3.0) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return 1, ""


def get_installed_pacman() -> dict[str, str]:
    rc, out = run_cmd(["pacman", "-Q"], timeout=4.0)
    if rc != 0 or not out:
        return {}
    pkgs: dict[str, str] = {}
    for line in out.splitlines():
        parts = line.split(None, 1)
        if len(parts) == 2:
            pkgs[parts[0]] = parts[1]
    return pkgs


def get_explicit_pacman() -> set[str]:
    rc, out = run_cmd(["pacman", "-Qqe"], timeout=4.0)
    if rc != 0 or not out:
        return set()
    return {line.strip() for line in out.splitlines() if line.strip()}


def get_dconf_live() -> dict[str, str]:
    """Lee todas las claves dconf activas de una sola llamada."""
    if not shutil.which("dconf"):
        return {}
    rc, out = run_cmd(["dconf", "dump", "/"], timeout=3.0)
    if rc != 0 or not out:
        return {}
    values: dict[str, str] = {}
    section = ""
    for line in out.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("[") and stripped.endswith("]"):
            sec = stripped[1:-1].strip("/")
            section = f"/{sec}/" if sec else "/"
            continue
        if "=" in line and section:
            key, val = line.split("=", 1)
            values[f"{section}{key.strip()}"] = val.strip()
    return values


def get_mounts() -> list[dict]:
    if not shutil.which("findmnt"):
        return []
    rc, out = run_cmd(
        ["findmnt", "-J", "-l", "-o", "TARGET,SOURCE,FSTYPE,SIZE,USED,AVAIL,USE%"],
        timeout=3.0,
    )
    if rc != 0 or not out:
        return []
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return []

    ignored_fs = {
        "proc", "sysfs", "tmpfs", "devtmpfs", "devpts", "cgroup2",
        "efivarfs", "pstore", "bpf", "tracefs", "debugfs", "securityfs",
        "hugetlbfs", "mqueue", "ramfs", "fusectl", "configfs", "binfmt_misc",
    }
    mounts: list[dict] = []
    for fs in data.get("filesystems", []) or []:
        target = fs.get("target", "")
        fstype = fs.get("fstype", "")
        if fstype in ignored_fs and not target.startswith("/run/media/"):
            continue
        mounts.append(
            {
                "target": target,
                "source": fs.get("source", ""),
                "fstype": fstype,
                "size": fs.get("size", "") or "-",
                "used": fs.get("used", "") or "-",
                "avail": fs.get("avail", "") or "-",
                "use_pct": fs.get("use%", "") or "-",
                "is_nas": "/run/media/nas" in target or fstype in ("cifs", "nfs", "nfs4"),
            }
        )
    return mounts


def get_hide_apps_status(apps: list[str]) -> list[dict]:
    items: list[dict] = []
    for app in apps:
        local_desktop = Path(f"/usr/local/share/applications/{app}.desktop")
        sys_desktop = Path(f"/usr/share/applications/{app}.desktop")
        hidden = False
        if local_desktop.is_file():
            try:
                hidden = "Hidden=true" in local_desktop.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                pass
        items.append(
            {
                "name": app,
                "installed": sys_desktop.is_file(),
                "hidden": hidden,
            }
        )
    return items


def get_firefox_info(gvars: dict) -> dict:
    profile = gvars.get("firefox_profile_name", "jaime")
    user_js = Path.home() / ".config" / "firefoxuser.js"
    return {
        "profile_name": profile,
        "user_js_exists": user_js.is_file(),
        "mozilla_dir_exists": (Path.home() / ".mozilla" / "firefox").is_dir(),
    }


def get_systemd_states(units: list[str]) -> dict[str, dict[str, str]]:
    """Consulta is-enabled e is-active de las unidades en lote."""
    states: dict[str, dict[str, str]] = {}
    clean_units = [u for u in units if u and "{{" not in u]
    if not clean_units or not shutil.which("systemctl"):
        return states

    # Una llamada por tipo evita levantar decenas de subprocesos
    _, enabled_out = run_cmd(["systemctl", "is-enabled", *clean_units], timeout=3.0)
    _, active_out = run_cmd(["systemctl", "is-active", *clean_units], timeout=3.0)

    enabled_lines = enabled_out.splitlines() if enabled_out else []
    active_lines = active_out.splitlines() if active_out else []

    for idx, unit in enumerate(clean_units):
        states[unit] = {
            "enabled": enabled_lines[idx] if idx < len(enabled_lines) else "desconocido",
            "active": active_lines[idx] if idx < len(active_lines) else "desconocido",
        }
    return states


def get_installed_gnome_extensions() -> set[str]:
    rc, out = run_cmd(["gnome-extensions", "list"], timeout=3.0)
    if rc == 0 and out:
        return {line.strip() for line in out.splitlines() if line.strip()}
    ext_dir = Path.home() / ".local" / "share" / "gnome-shell" / "extensions"
    if ext_dir.is_dir():
        return {p.name for p in ext_dir.iterdir() if p.is_dir()}
    return set()


def parse_custom_keybindings(repo: Path) -> list[dict[str, str]]:
    path = repo / "dotfiles" / "arch" / "custom-values.dconf"
    if not path.is_file():
        return []
    cp = configparser.ConfigParser(interpolation=None)
    try:
        cp.read(path, encoding="utf-8")
    except configparser.Error:
        return []

    items: list[dict[str, str]] = []
    for section in cp.sections():
        sec = cp[section]
        items.append(
            {
                "id": section,
                "name": sec.get("name", "").strip("'\""),
                "binding": sec.get("binding", "").strip("'\""),
                "command": sec.get("command", "").strip("'\""),
            }
        )
    return items


def check_dest_exists(dest: str) -> bool:
    expanded = os.path.expanduser(dest)
    return os.path.lexists(expanded)


def get_system_summary(repo: Path, gvars: dict) -> dict:
    pretty_name = "Arch Linux"
    os_release = Path("/etc/os-release")
    if os_release.is_file():
        for line in os_release.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("PRETTY_NAME="):
                pretty_name = line.split("=", 1)[1].strip().strip('"')
                break

    _, kernel = run_cmd(["uname", "-r"])
    _, branch = run_cmd(["git", "-C", str(repo), "rev-parse", "--abbrev-ref", "HEAD"])
    _, last_commit = run_cmd(
        ["git", "-C", str(repo), "log", "-1", "--format=%h %s (%cr)"]
    )

    log_path = Path.home() / "ciber.log"
    last_apply = None
    if log_path.is_file():
        mtime = datetime.fromtimestamp(log_path.stat().st_mtime)
        last_apply = mtime.strftime("%d-%b-%Y %H:%M")

    # Revisar credenciales pendientes legibles sin escalar privilegios
    pending_creds: list[str] = []
    for cred in gvars.get("ciber_credentials", []) or []:
        dest = cred.get("dest", "")
        if not dest:
            continue
        p = Path(os.path.expanduser(dest))
        try:
            if p.is_file() and "CAMBIAME" in p.read_text(encoding="utf-8", errors="ignore"):
                pending_creds.append(dest)
        except OSError:
            pass

    return {
        "hostname": socket.gethostname(),
        "os": pretty_name,
        "kernel": kernel or "desconocido",
        "repo_path": str(repo),
        "git_branch": branch or gvars.get("ciber_branch", "main"),
        "git_commit": last_commit or "",
        "last_apply": last_apply,
        "pending_creds": pending_creds,
        "generated_at": datetime.now().strftime("%d-%b-%Y %H:%M:%S"),
    }


def collect_dashboard_data(repo: Path) -> dict:
    gvars = load_group_vars(repo)
    installed_pkgs = get_installed_pacman()
    has_pacman = bool(installed_pkgs) or bool(shutil.which("pacman"))

    # --- Paquetes ---
    pkg_groups = [
        ("pacman", "Repos oficiales (pacman)", gvars.get("pacman_packages", []) or []),
        ("chaotic", "Chaotic-AUR (binarios)", gvars.get("chaotic_packages", []) or []),
        ("aur", "AUR (compilados)", gvars.get("aur_packages", []) or []),
        ("local", "PKGBUILDs propios", gvars.get("local_packages", []) or []),
    ]
    packages: list[dict] = []
    for source_id, source_label, names in pkg_groups:
        for name in names:
            version = installed_pkgs.get(name)
            packages.append(
                {
                    "name": name,
                    "source": source_id,
                    "source_label": source_label,
                    "installed": version is not None if has_pacman else None,
                    "version": version or "",
                }
            )

    appimage_dir = Path(os.path.expanduser(gvars.get("appimage_install_path", "~/Applications")))
    local_bin = Path.home() / ".local" / "bin"
    for name in gvars.get("appimage_packages", []) or []:
        installed = (appimage_dir / name).exists() or (local_bin / name).exists()
        packages.append(
            {
                "name": name,
                "source": "appimage",
                "source_label": "AppImage (AM)",
                "installed": installed,
                "version": "AppImage",
            }
        )

    removed_pkgs: list[dict] = []
    for name in gvars.get("pacman_remove", []) or []:
        still_there = name in installed_pkgs if has_pacman else None
        removed_pkgs.append({"name": name, "still_installed": still_there})

    declared_pacman = {p["name"] for p in packages if p["source"] != "appimage"}
    explicit_pkgs = get_explicit_pacman() if has_pacman else set()
    drift_packages = [
        {"name": name, "version": installed_pkgs.get(name, "")}
        for name in sorted(explicit_pkgs - declared_pacman)
    ]

    # --- Comandos CLI ---
    cli_tools: list[dict] = []
    for tool in gvars.get("cli_tools", []) or []:
        dest = tool.get("dest", "")
        cmd_name = Path(dest).name
        cli_tools.append(
            {
                "name": cmd_name,
                "dest": dest,
                "src": tool.get("src", ""),
                "desc": tool.get("desc", "").strip(),
                "installed": bool(shutil.which(cmd_name) or check_dest_exists(dest)),
            }
        )

    # --- Systemd ---
    enabled_list = gvars.get("systemd_units_enabled", []) or []
    started_set = set(gvars.get("systemd_units_started", []) or [])
    unit_dir = repo / gvars.get("systemd_units_dir", "systemd/arch")
    repo_units = (
        sorted(
            p.name
            for p in unit_dir.iterdir()
            if p.is_file()
            and p.suffix in {".service", ".timer", ".mount", ".automount", ".socket", ".path"}
        )
        if unit_dir.is_dir()
        else []
    )
    all_unit_names = list(dict.fromkeys([*enabled_list, *repo_units]))
    live_systemd = get_systemd_states(all_unit_names)

    systemd_units: list[dict] = []
    for unit in all_unit_names:
        is_template = "{{" in unit
        state = live_systemd.get(unit, {})
        systemd_units.append(
            {
                "name": unit,
                "from_repo": unit in repo_units,
                "declared_enabled": unit in enabled_list,
                "declared_started": unit in started_set,
                "is_template": is_template,
                "enabled": state.get("enabled", "plantilla" if is_template else "desconocido"),
                "active": state.get("active", "plantilla" if is_template else "desconocido"),
            }
        )

    # --- Archivos y Dotfiles ---
    files: list[dict] = []
    for kind, key in (
        ("dotfile", "user_files"),
        ("sistema", "system_files"),
        ("nautilus", "nautilus_scripts"),
    ):
        for entry in gvars.get(key, []) or []:
            dest = entry.get("dest", "")
            files.append(
                {
                    "kind": kind,
                    "src": entry.get("src", ""),
                    "dest": dest,
                    "exists": check_dest_exists(dest),
                }
            )

    # --- GNOME ---
    installed_exts = get_installed_gnome_extensions()
    extensions: list[dict] = []
    for ext in [
        *(gvars.get("gnome_extensions", []) or []),
        *(gvars.get("gnome_extensions_git", []) or []),
    ]:
        uuid = ext.get("uuid", "")
        extensions.append(
            {
                "uuid": uuid,
                "name": ext.get("name", uuid),
                "installed": uuid in installed_exts if installed_exts else None,
            }
        )

    live_dconf = get_dconf_live()
    dconf_keys = []
    for item in gvars.get("gnome_dconf", []) or []:
        key = item.get("key", "")
        expected = str(item.get("value", ""))
        live_val = live_dconf.get(key)
        dconf_keys.append(
            {
                "key": key,
                "value": expected,
                "live": live_val,
                "matches": (live_val == expected) if live_val is not None else None,
            }
        )
    dconf_loads = [
        {"path": item.get("path", ""), "src": item.get("src", "")}
        for item in (gvars.get("gnome_dconf_loads", []) or [])
    ]
    custom_shortcuts = parse_custom_keybindings(repo)
    hide_apps = get_hide_apps_status(gvars.get("gnome_hide_apps", []) or [])
    firefox_info = get_firefox_info(gvars)
    mounts = get_mounts()

    # --- Fish / Shell ---
    aliases = [
        {"name": a.get("name", ""), "body": a.get("body", "")}
        for a in (gvars.get("fish_aliases", []) or [])
    ]
    functions = [
        {"name": f.get("name", ""), "body": f.get("body", "").strip()}
        for f in (gvars.get("fish_functions", []) or [])
    ]
    fish_plugins = list(gvars.get("fish_plugins", []) or [])

    # --- Sistema / Boot / Tags ---
    system_cfg = {
        "boot_default_entry": gvars.get("boot_default_entry", ""),
        "boot_kernel_options": gvars.get("boot_kernel_options", ""),
        "boot_entry_titles": gvars.get("boot_entry_titles", {}) or {},
        "ciber_environment": gvars.get("ciber_environment", {}) or {},
        "ciber_extra_groups": gvars.get("ciber_extra_groups", []) or [],
        "ciber_timezone": gvars.get("ciber_timezone", ""),
        "ciber_shell": gvars.get("ciber_shell", ""),
        "pacman_parallel_downloads": gvars.get("pacman_parallel_downloads"),
        "makepkg_march_native": gvars.get("makepkg_march_native"),
        "ciber_tags": gvars.get("ciber_tags", []) or [],
    }

    return {
        "summary": get_system_summary(repo, gvars),
        "cli_tools": cli_tools,
        "packages": packages,
        "drift_packages": drift_packages,
        "removed_packages": removed_pkgs,
        "systemd_units": systemd_units,
        "files": files,
        "mounts": mounts,
        "gnome": {
            "extensions": extensions,
            "dconf": dconf_keys,
            "dconf_loads": dconf_loads,
            "custom_shortcuts": custom_shortcuts,
            "hide_apps": hide_apps,
            "firefox": firefox_info,
        },
        "shell": {
            "aliases": aliases,
            "functions": functions,
            "plugins": fish_plugins,
        },
        "system": system_cfg,
    }


HTML_PAGE = r"""<!doctype html>
<html lang="es">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>ciber-dash · Arch Linux</title>
  <style>
    :root {
      --bg: #0d1117;
      --surface: #161b22;
      --surface-2: #1f2630;
      --border: #30363d;
      --text: #e6edf3;
      --muted: #8b949e;
      --accent: #58a6ff;
      --green: #3fb950;
      --yellow: #d29922;
      --red: #f85149;
      --purple: #bc8cff;
      --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      background: var(--bg);
      color: var(--text);
      font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
      line-height: 1.5;
    }
    .wrap { max-width: 1220px; margin: 0 auto; padding: 20px; }
    header {
      display: flex; flex-wrap: wrap; gap: 16px;
      align-items: center; justify-content: space-between;
      border-bottom: 1px solid var(--border); padding-bottom: 16px; margin-bottom: 18px;
    }
    h1 { margin: 0; font-size: 1.45rem; display: flex; align-items: center; gap: 10px; }
    .pill {
      font-size: 0.75rem; font-weight: 600; padding: 3px 9px;
      border-radius: 999px; border: 1px solid var(--border); background: var(--surface);
      color: var(--accent);
    }
    .meta { font-size: 0.85rem; color: var(--muted); display: flex; flex-wrap: wrap; gap: 14px; }
    .meta code { font-family: var(--mono); color: var(--text); }
    .controls {
      display: flex; flex-wrap: wrap; gap: 10px; align-items: center; margin-bottom: 18px;
    }
    input[type="search"] {
      flex: 1; min-width: 240px; padding: 10px 14px; font-size: 0.95rem;
      background: var(--surface); color: var(--text);
      border: 1px solid var(--border); border-radius: 8px; outline: none;
    }
    input[type="search"]:focus { border-color: var(--accent); }
    .btn {
      padding: 9px 14px; font-size: 0.88rem; font-weight: 600;
      background: var(--surface-2); color: var(--text);
      border: 1px solid var(--border); border-radius: 8px; cursor: pointer;
    }
    .btn:hover { border-color: var(--accent); }
    .tabs { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 18px; }
    .tab {
      padding: 7px 12px; border-radius: 8px; font-size: 0.86rem; font-weight: 600;
      background: var(--surface); color: var(--muted); border: 1px solid var(--border);
      cursor: pointer; display: inline-flex; align-items: center; gap: 6px;
    }
    .tab.active { background: #1f334d; color: var(--text); border-color: var(--accent); }
    .count {
      font-size: 0.75rem; padding: 1px 6px; border-radius: 999px;
      background: var(--surface-2); color: var(--muted);
    }
    .stats {
      display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr));
      gap: 12px; margin-bottom: 20px;
    }
    .stat {
      background: var(--surface); border: 1px solid var(--border); border-radius: 10px;
      padding: 12px 14px;
    }
    .stat .label { font-size: 0.78rem; color: var(--muted); }
    .stat .val { font-size: 1.35rem; font-weight: 700; margin-top: 2px; }
    .alert {
      background: rgba(210, 153, 34, 0.12); border: 1px solid var(--yellow);
      border-radius: 10px; padding: 12px 16px; margin-bottom: 18px; font-size: 0.9rem;
    }
    .section { margin-bottom: 24px; }
    .section h2 {
      font-size: 1.05rem; margin: 0 0 10px; color: var(--accent);
      display: flex; align-items: center; justify-content: space-between;
    }
    .grid {
      display: grid; grid-template-columns: repeat(auto-fill, minmax(330px, 1fr)); gap: 10px;
    }
    .card {
      background: var(--surface); border: 1px solid var(--border); border-radius: 10px;
      padding: 12px 14px; display: flex; flex-direction: column; gap: 6px;
    }
    .card-top { display: flex; justify-content: space-between; align-items: flex-start; gap: 8px; }
    .title { font-family: var(--mono); font-size: 0.92rem; font-weight: 700; word-break: break-word; }
    .desc { font-size: 0.85rem; color: var(--muted); white-space: pre-wrap; }
    .path { font-family: var(--mono); font-size: 0.78rem; color: var(--muted); word-break: break-all; }
    .badge {
      font-size: 0.72rem; font-weight: 600; padding: 2px 8px; border-radius: 999px;
      white-space: nowrap; border: 1px solid transparent;
    }
    .ok { background: rgba(63, 185, 80, 0.14); color: var(--green); border-color: rgba(63, 185, 80, 0.35); }
    .warn { background: rgba(210, 153, 34, 0.14); color: var(--yellow); border-color: rgba(210, 153, 34, 0.35); }
    .err { background: rgba(248, 81, 73, 0.14); color: var(--red); border-color: rgba(248, 81, 73, 0.35); }
    .neutral { background: var(--surface-2); color: var(--muted); border-color: var(--border); }
    .kbd {
      font-family: var(--mono); font-size: 0.78rem; padding: 2px 7px;
      background: var(--surface-2); border: 1px solid var(--border); border-radius: 5px;
      color: var(--purple);
    }
    table { width: 100%; border-collapse: collapse; background: var(--surface); border-radius: 10px; overflow: hidden; border: 1px solid var(--border); }
    th, td { text-align: left; padding: 9px 12px; border-bottom: 1px solid var(--border); font-size: 0.86rem; vertical-align: top; }
    th { background: var(--surface-2); color: var(--muted); font-weight: 600; }
    tr:last-child td { border-bottom: none; }
    pre.code {
      margin: 0; font-family: var(--mono); font-size: 0.8rem; color: var(--text);
      white-space: pre-wrap; word-break: break-word;
    }
    .empty { color: var(--muted); padding: 24px; text-align: center; background: var(--surface); border-radius: 10px; border: 1px dashed var(--border); }
    .clickable { cursor: pointer; }
    .clickable:hover { border-color: var(--accent); background: var(--surface-2); }
    .modal-backdrop {
      position: fixed; inset: 0; background: rgba(0, 0, 0, 0.72);
      display: none; align-items: center; justify-content: center; padding: 20px; z-index: 50;
    }
    .modal-backdrop.open { display: flex; }
    .modal-box {
      width: min(920px, 100%); max-height: 85vh; display: flex; flex-direction: column;
      background: var(--surface); border: 1px solid var(--border); border-radius: 12px; overflow: hidden;
    }
    .modal-head {
      display: flex; align-items: center; justify-content: space-between; gap: 12px;
      padding: 12px 16px; background: var(--surface-2); border-bottom: 1px solid var(--border);
    }
    .modal-body {
      margin: 0; padding: 16px; overflow: auto; font-family: var(--mono); font-size: 0.82rem;
      white-space: pre-wrap; word-break: break-word; color: var(--text);
    }
  </style>
</head>
<body>
  <div class="wrap">
    <header>
      <div>
        <h1>ciber-dash <span class="pill" id="os-pill">Arch Linux</span></h1>
        <div class="meta" id="meta-bar">Cargando estado...</div>
      </div>
      <div class="meta">
        <span>Atajo: <span class="kbd">/</span> buscar</span>
      </div>
    </header>

    <div id="alerts"></div>

    <div class="stats" id="stats"></div>

    <div class="controls">
      <input id="search" type="search" placeholder="Filtrar comandos, paquetes, servicios, atajos, alias, dotfiles..." autofocus />
      <button class="btn" id="refresh-btn">Refrescar estado</button>
    </div>

    <div class="tabs" id="tabs"></div>
    <main id="content"></main>
  </div>

  <div class="modal-backdrop" id="file-modal">
    <div class="modal-box">
      <div class="modal-head">
        <code id="modal-title">archivo</code>
        <button class="btn" id="modal-close">Cerrar (Esc)</button>
      </div>
      <pre class="modal-body" id="modal-body"></pre>
    </div>
  </div>

  <script>
    const TABS = [
      { id: "all", label: "Todo" },
      { id: "cli", label: "Comandos CLI" },
      { id: "shell", label: "Fish (Alias y Funciones)" },
      { id: "systemd", label: "Systemd" },
      { id: "gnome", label: "GNOME y Atajos" },
      { id: "packages", label: "Paquetes" },
      { id: "mounts", label: "Discos y NAS" },
      { id: "files", label: "Dotfiles y /etc" },
      { id: "system", label: "Boot y Recetas" },
    ];

    let DATA = null;
    let ACTIVE_TAB = "all";
    let QUERY = "";

    const esc = (s) => String(s ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;");

    const matches = (...fields) => {
      if (!QUERY) return true;
      const q = QUERY.toLowerCase();
      return fields.some((f) => String(f ?? "").toLowerCase().includes(q));
    };

    const badge = (text, cls = "neutral") => `<span class="badge ${cls}">${esc(text)}</span>`;

    async function loadData() {
      const res = await fetch("/api/data");
      DATA = await res.json();
      render();
    }

    function render() {
      if (!DATA) return;
      const s = DATA.summary;
      document.getElementById("os-pill").textContent = s.os;
      document.getElementById("meta-bar").innerHTML = `
        <span>Host: <code>${esc(s.hostname)}</code></span>
        <span>Kernel: <code>${esc(s.kernel)}</code></span>
        <span>Rama: <code>${esc(s.git_branch)}</code></span>
        <span>Repo: <code>${esc(s.repo_path)}</code></span>
        ${s.last_apply ? `<span>Ultimo apply: <code>${esc(s.last_apply)}</code></span>` : ""}
      `;

      const alerts = [];
      if (s.pending_creds && s.pending_creds.length) {
        alerts.push(`<strong>Credenciales con CAMBIAME:</strong> ${s.pending_creds.map((c) => `<code>${esc(c)}</code>`).join(", ")}`);
      }
      const stillRemoved = (DATA.removed_packages || []).filter((p) => p.still_installed);
      if (stillRemoved.length) {
        alerts.push(`<strong>Paquetes marcados para quitar que siguen instalados:</strong> ${stillRemoved.map((p) => `<code>${esc(p.name)}</code>`).join(", ")}`);
      }
      document.getElementById("alerts").innerHTML = alerts.map((a) => `<div class="alert">${a}</div>`).join("");

      const pkgInstalled = DATA.packages.filter((p) => p.installed === true).length;
      const driftCount = (DATA.drift_packages || []).length;
      const sysActive = DATA.systemd_units.filter((u) => u.active === "active").length;
      const filesOk = DATA.files.filter((f) => f.exists).length;

      document.getElementById("stats").innerHTML = `
        <div class="stat"><div class="label">Comandos CLI</div><div class="val">${DATA.cli_tools.length}</div></div>
        <div class="stat"><div class="label">Alias / Funciones Fish</div><div class="val">${DATA.shell.aliases.length + DATA.shell.functions.length}</div></div>
        <div class="stat"><div class="label">Unidades Systemd</div><div class="val">${sysActive}/${DATA.systemd_units.length} activas</div></div>
        <div class="stat"><div class="label">Paquetes (repo / a mano)</div><div class="val">${pkgInstalled}/${DATA.packages.length} · +${driftCount}</div></div>
        <div class="stat"><div class="label">Extensiones GNOME</div><div class="val">${DATA.gnome.extensions.length}</div></div>
        <div class="stat"><div class="label">Dotfiles y /etc</div><div class="val">${filesOk}/${DATA.files.length}</div></div>
      `;

      document.getElementById("tabs").innerHTML = TABS.map((t) =>
        `<button class="tab ${ACTIVE_TAB === t.id ? "active" : ""}" data-tab="${t.id}">${esc(t.label)}</button>`
      ).join("");

      document.querySelectorAll(".tab").forEach((el) => {
        el.onclick = () => { ACTIVE_TAB = el.dataset.tab; render(); };
      });

      const show = (id) => ACTIVE_TAB === "all" || ACTIVE_TAB === id;
      const parts = [];

      if (show("cli")) parts.push(renderCli());
      if (show("shell")) parts.push(renderShell());
      if (show("systemd")) parts.push(renderSystemd());
      if (show("gnome")) parts.push(renderGnome());
      if (show("packages")) parts.push(renderPackages());
      if (show("mounts")) parts.push(renderMounts());
      if (show("files")) parts.push(renderFiles());
      if (show("system")) parts.push(renderSystem());

      const html = parts.filter(Boolean).join("");
      document.getElementById("content").innerHTML = html || `<div class="empty">Sin resultados para "${esc(QUERY)}"</div>`;
    }

    function renderCli() {
      const items = DATA.cli_tools.filter((t) => matches(t.name, t.desc, t.dest, t.src));
      if (!items.length) return "";
      return `
        <section class="section">
          <h2>Comandos instalados (${items.length})</h2>
          <div class="grid">
            ${items.map((t) => `
              <div class="card clickable" onclick="openFile('${esc(t.src)}')">
                <div class="card-top">
                  <span class="title">${esc(t.name)}</span>
                  ${t.installed ? badge("instalado", "ok") : badge("no en PATH", "warn")}
                </div>
                <div class="desc">${esc(t.desc || "(sin descripcion)")}</div>
                <div class="path">${esc(t.src)} &rarr; ${esc(t.dest)}</div>
              </div>
            `).join("")}
          </div>
        </section>`;
    }

    function renderShell() {
      const aliases = DATA.shell.aliases.filter((a) => matches(a.name, a.body));
      const funcs = DATA.shell.functions.filter((f) => matches(f.name, f.body));
      const plugins = DATA.shell.plugins.filter((p) => matches(p));
      if (!aliases.length && !funcs.length && !plugins.length) return "";
      return `
        <section class="section">
          <h2>Fish: Alias (${aliases.length}), Funciones (${funcs.length}) y Plugins (${plugins.length})</h2>
          <div class="grid">
            ${aliases.map((a) => `
              <div class="card">
                <div class="card-top"><span class="title">${esc(a.name)}</span>${badge("alias", "neutral")}</div>
                <pre class="code">${esc(a.body)}</pre>
              </div>
            `).join("")}
            ${funcs.map((f) => `
              <div class="card">
                <div class="card-top"><span class="title">${esc(f.name)}</span>${badge("funcion", "neutral")}</div>
                <pre class="code">${esc(f.body)}</pre>
              </div>
            `).join("")}
            ${plugins.map((p) => `
              <div class="card">
                <div class="card-top"><span class="title">${esc(p)}</span>${badge("fisher", "neutral")}</div>
              </div>
            `).join("")}
          </div>
        </section>`;
    }

    function renderSystemd() {
      const items = DATA.systemd_units.filter((u) => matches(u.name, u.active, u.enabled));
      if (!items.length) return "";
      return `
        <section class="section">
          <h2>Unidades Systemd (${items.length})</h2>
          <table>
            <thead><tr><th>Unidad</th><th>Origen</th><th>Enable</th><th>Estado en vivo</th></tr></thead>
            <tbody>
              ${items.map((u) => `
                <tr>
                  <td><code>${esc(u.name)}</code></td>
                  <td>${u.from_repo ? badge("repo", "neutral") : badge("sistema", "neutral")}</td>
                  <td>${u.enabled === "enabled" ? badge("enabled", "ok") : badge(u.enabled, u.declared_enabled ? "warn" : "neutral")}</td>
                  <td>${u.active === "active" ? badge("active", "ok") : badge(u.active, "neutral")}</td>
                </tr>
              `).join("")}
            </tbody>
          </table>
        </section>`;
    }

    function renderGnome() {
      const exts = DATA.gnome.extensions.filter((e) => matches(e.name, e.uuid));
      const shortcuts = DATA.gnome.custom_shortcuts.filter((s) => matches(s.name, s.binding, s.command));
      const dconf = DATA.gnome.dconf.filter((d) => matches(d.key, d.value, d.live));
      const hideApps = (DATA.gnome.hide_apps || []).filter((a) => matches(a.name));
      const ff = DATA.gnome.firefox || {};
      const showFf = matches("firefox", ff.profile_name, "firefoxuser.js");
      if (!exts.length && !shortcuts.length && !dconf.length && !hideApps.length && !showFf) return "";
      return `
        <section class="section">
          <h2>GNOME, Firefox y Apps ocultas</h2>
          ${showFf ? `
            <div class="grid" style="margin-bottom: 12px;">
              <div class="card">
                <div class="card-top">
                  <span class="title">Firefox (perfil: ${esc(ff.profile_name || "jaime")})</span>
                  ${ff.user_js_exists ? badge("user.js presente", "ok") : badge("user.js falta", "warn")}
                </div>
                <div class="path">dotfiles/arch/firefoxuser.js &rarr; ~/.config/firefoxuser.js</div>
              </div>
            </div>` : ""}
          ${exts.length ? `
            <div class="grid" style="margin-bottom: 12px;">
              ${exts.map((e) => `
                <div class="card">
                  <div class="card-top">
                    <span class="title">${esc(e.name)}</span>
                    ${e.installed === true ? badge("instalada", "ok") : (e.installed === false ? badge("falta", "warn") : badge("extension", "neutral"))}
                  </div>
                  <div class="path">${esc(e.uuid)}</div>
                </div>
              `).join("")}
            </div>` : ""}
          ${shortcuts.length ? `
            <table style="margin-bottom: 12px;">
              <thead><tr><th>Atajo personalizado</th><th>Tecla</th><th>Comando</th></tr></thead>
              <tbody>
                ${shortcuts.map((s) => `
                  <tr>
                    <td>${esc(s.name)}</td>
                    <td><span class="kbd">${esc(s.binding)}</span></td>
                    <td><code>${esc(s.command)}</code></td>
                  </tr>
                `).join("")}
              </tbody>
            </table>` : ""}
          ${dconf.length ? `
            <table style="margin-bottom: 12px;">
              <thead><tr><th>Clave dconf</th><th>Esperado</th><th>En vivo</th></tr></thead>
              <tbody>
                ${dconf.map((d) => `
                  <tr>
                    <td><code>${esc(d.key)}</code></td>
                    <td><code>${esc(d.value)}</code></td>
                    <td>${d.matches === true ? badge("coincide", "ok") : (d.matches === false ? badge("difiere: " + (d.live ?? ""), "warn") : badge("sin sesion", "neutral"))}</td>
                  </tr>
                `).join("")}
              </tbody>
            </table>` : ""}
          ${hideApps.length ? `
            <div class="card">
              <div class="card-top"><span class="title">Apps ocultas de la rejilla (${hideApps.length})</span>${badge("hide_apps", "neutral")}</div>
              <div class="desc">${hideApps.map((a) => `${esc(a.name)} (${a.hidden ? "oculta" : (a.installed ? "sin ocultar" : "no instalada")})`).join(" · ")}</div>
            </div>` : ""}
        </section>`;
    }

    function renderPackages() {
      const items = DATA.packages.filter((p) => matches(p.name, p.source_label, p.version));
      const drift = (DATA.drift_packages || []).filter((p) => matches(p.name, p.version, "manual", "drift"));
      if (!items.length && !drift.length) return "";
      return `
        <section class="section">
          <h2>Paquetes declarados (${items.length})</h2>
          ${items.length ? `
            <table style="margin-bottom: 14px;">
              <thead><tr><th>Paquete</th><th>Origen</th><th>Estado</th></tr></thead>
              <tbody>
                ${items.map((p) => `
                  <tr>
                    <td><code>${esc(p.name)}</code></td>
                    <td>${esc(p.source_label)}</td>
                    <td>${p.installed === true ? badge(p.version || "instalado", "ok") : (p.installed === false ? badge("no instalado", "warn") : badge("sin pacman", "neutral"))}</td>
                  </tr>
                `).join("")}
              </tbody>
            </table>` : ""}
          ${drift.length ? `
            <h2>Instalados a mano (no en packages.yml: ${drift.length})</h2>
            <table>
              <thead><tr><th>Paquete (pacman -Qqe)</th><th>Version</th></tr></thead>
              <tbody>
                ${drift.map((p) => `
                  <tr><td><code>${esc(p.name)}</code></td><td>${badge(p.version || "instalado", "warn")}</td></tr>
                `).join("")}
              </tbody>
            </table>` : ""}
        </section>`;
    }

    function renderMounts() {
      const items = (DATA.mounts || []).filter((m) => matches(m.target, m.source, m.fstype, m.is_nas ? "nas" : ""));
      if (!items.length) return "";
      return `
        <section class="section">
          <h2>Discos, montajes y NAS (${items.length})</h2>
          <table>
            <thead><tr><th>Punto de montaje</th><th>Origen</th><th>FS</th><th>Uso</th></tr></thead>
            <tbody>
              ${items.map((m) => `
                <tr>
                  <td><code>${esc(m.target)}</code> ${m.is_nas ? badge("NAS", "ok") : ""}</td>
                  <td><code>${esc(m.source)}</code></td>
                  <td>${badge(m.fstype, "neutral")}</td>
                  <td>${esc(m.used)} / ${esc(m.size)} (${esc(m.use_pct)})</td>
                </tr>
              `).join("")}
            </tbody>
          </table>
        </section>`;
    }

    function renderFiles() {
      const items = DATA.files.filter((f) => matches(f.src, f.dest, f.kind));
      if (!items.length) return "";
      return `
        <section class="section">
          <h2>Dotfiles y archivos de sistema (${items.length} · clic para ver)</h2>
          <table>
            <thead><tr><th>Tipo</th><th>Origen en repo</th><th>Destino</th><th>En disco</th></tr></thead>
            <tbody>
              ${items.map((f) => `
                <tr class="clickable" onclick="openFile('${esc(f.src)}')">
                  <td>${badge(f.kind, "neutral")}</td>
                  <td><code>${esc(f.src)}</code></td>
                  <td><code>${esc(f.dest)}</code></td>
                  <td>${f.exists ? badge("presente", "ok") : badge("falta", "warn")}</td>
                </tr>
              `).join("")}
            </tbody>
          </table>
        </section>`;
    }

    function renderSystem() {
      const sys = DATA.system;
      const tags = (sys.ciber_tags || []).filter((t) => matches(t.tag, t.desc));
      const kernels = Object.entries(sys.boot_entry_titles || {}).filter(([k, v]) => matches(k, v));
      if (QUERY && !tags.length && !kernels.length && !matches(sys.boot_default_entry, sys.boot_kernel_options)) {
        return "";
      }
      return `
        <section class="section">
          <h2>Boot, Sistema y Recetas de ciber-apply</h2>
          <div class="grid">
            <div class="card">
              <div class="card-top"><span class="title">systemd-boot</span>${badge("boot", "neutral")}</div>
              <div class="desc">Default: <code>${esc(sys.boot_default_entry)}</code>\nOpciones: <code>${esc(sys.boot_kernel_options)}</code></div>
            </div>
            <div class="card">
              <div class="card-top"><span class="title">Ajustes Arch</span>${badge("sistema", "neutral")}</div>
              <div class="desc">Shell: <code>${esc(sys.ciber_shell)}</code>\nTimezone: <code>${esc(sys.ciber_timezone)}</code>\nGrupos: <code>${esc((sys.ciber_extra_groups || []).join(", "))}</code>\nPacman descargas: <code>${esc(sys.pacman_parallel_downloads)}</code></div>
            </div>
            ${tags.map((t) => `
              <div class="card">
                <div class="card-top"><span class="title">ciber-apply --tags ${esc(t.tag)}</span>${badge("receta", "neutral")}</div>
                <div class="desc">${esc(t.desc)}</div>
              </div>
            `).join("")}
          </div>
        </section>`;
    }

    async function openFile(relPath) {
      if (!relPath) return;
      document.getElementById("modal-title").textContent = relPath;
      document.getElementById("modal-body").textContent = "Cargando...";
      document.getElementById("file-modal").classList.add("open");
      try {
        const res = await fetch("/api/file?path=" + encodeURIComponent(relPath));
        if (!res.ok) throw new Error("No se pudo leer el archivo");
        document.getElementById("modal-body").textContent = await res.text();
      } catch (err) {
        document.getElementById("modal-body").textContent = String(err);
      }
    }

    function closeModal() {
      document.getElementById("file-modal").classList.remove("open");
    }

    document.getElementById("modal-close").addEventListener("click", closeModal);
    document.getElementById("file-modal").addEventListener("click", (e) => {
      if (e.target.id === "file-modal") closeModal();
    });
    document.getElementById("search").addEventListener("input", (e) => {
      QUERY = e.target.value.trim();
      render();
    });
    document.getElementById("refresh-btn").addEventListener("click", loadData);
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") closeModal();
      if (e.key === "/" && document.activeElement.id !== "search") {
        e.preventDefault();
        document.getElementById("search").focus();
      }
    });

    loadData();
  </script>
</body>
</html>
"""


def make_handler(repo: Path):
    class DashboardHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:
            return

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path in ("/", "/index.html"):
                body = HTML_PAGE.encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if parsed.path == "/api/data":
                payload = json.dumps(collect_dashboard_data(repo), ensure_ascii=False).encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return

            if parsed.path == "/api/file":
                rel = parse_qs(parsed.query).get("path", [""])[0]
                target = (repo / rel).resolve()
                repo_resolved = repo.resolve()
                if not rel or not target.is_relative_to(repo_resolved) or not target.is_file():
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                content = target.read_bytes()[:131072].decode("utf-8", errors="replace").encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)
                return

            self.send_error(HTTPStatus.NOT_FOUND)

    return DashboardHandler


def bind_server(host: str, port: int, repo: Path) -> ThreadingHTTPServer:
    handler = make_handler(repo)
    for candidate in (port, 0):
        try:
            return ThreadingHTTPServer((host, candidate), handler)
        except OSError:
            if candidate == 0:
                raise
    raise RuntimeError("No se pudo abrir un puerto local")


def get_listen_urls(host: str, port: int) -> list[str]:
    if host not in ("0.0.0.0", "::"):
        return [f"http://{host}:{port}"]
    urls = [f"http://127.0.0.1:{port}"]
    rc, out = run_cmd(["hostname", "-I"], timeout=2.0)
    if rc == 0 and out:
        for ip in out.split():
            if ":" not in ip and ip != "127.0.0.1":
                urls.append(f"http://{ip}:{port}")
    return urls


def main() -> int:
    parser = argparse.ArgumentParser(description="Dashboard web local de ciber-scripts (Arch Linux)")
    parser.add_argument("--repo", help="Ruta al repositorio ciber-scripts")
    parser.add_argument("--bind", default="0.0.0.0", help="IP de escucha (default 0.0.0.0 para LAN/Tailscale)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="Puerto local (default 8765)")
    parser.add_argument("--no-open", action="store_true", help="No abrir el navegador automaticamente")
    parser.add_argument("--json", action="store_true", help="Imprimir el JSON de estado y salir")
    args = parser.parse_args()

    try:
        repo = find_repo_root(args.repo)
    except FileNotFoundError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(collect_dashboard_data(repo), ensure_ascii=False, indent=2))
        return 0

    server = bind_server(args.bind, args.port, repo)
    actual_port = server.server_address[1]
    urls = get_listen_urls(args.bind, actual_port)
    print(f"ciber-dash escuchando en {args.bind}:{actual_port}  (repo: {repo})")
    for u in urls:
        print(f"  -> {u}")
    print("Presiona Ctrl+C para salir.")

    if not args.no_open:
        threading.Timer(0.3, lambda: webbrowser.open(urls[0])).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nCerrando ciber-dash.")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
