"""One-click host setup for the Venix SQL API.

Run host_setup.bat (or: py -3 setup_host.py). It does:

  1. Makes the HTTPS certificate if it is missing.
  2. Asks for each colleague: a short name and their PC IPv4 address.
  3. Creates one API key per colleague (stored hashed; full key goes to
     logs/API_CREDENTIALS.txt and into that colleague's client folder only).
  4. Builds a ready-to-copy folder clients/<name>/ with the client UI,
     the certificate and START_HERE.bat (installs the cert and opens the UI).
  5. Opens TCP 8443 in Windows Firewall for the listed IPs only (asks for admin).
  6. Writes allowed_ips.txt and starts the API server if you say yes.

Options (for scripted use):
    --name NAME --ip IP     add one colleague without prompts
    --no-firewall           skip the firewall step
    --no-start              do not start the server
"""
from __future__ import annotations

import ipaddress
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))

import auth  # noqa: E402

BIND_HOST = os.environ.get("API_BIND_HOST", "192.168.22.106").strip()
BIND_PORT = "8443"
USERNAME = os.environ.get("VENIX_SETUP_USER", "venix.admin").strip()
CERT_FILE = BASE_DIR / "certs" / "api.crt"
KEY_FILE = BASE_DIR / "certs" / "api.key"
ALLOWED_FILE = BASE_DIR / "allowed_ips.txt"
CLIENTS_DIR = BASE_DIR / "clients"
CRED_FILE = BASE_DIR / "logs" / "API_CREDENTIALS.txt"
TEMPLATE = BASE_DIR / "client_ui.html"

CLIENT_START_BAT = """@echo off
REM One-click client start: trust the server certificate (admin, once), then open the UI.
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install_cert.ps1"
start "" "%~dp0client_ui.html"
"""

CLIENT_CERT_PS1 = """param([string]$CertPath = "")
# Add this server's certificate to Trusted Root so the browser trusts HTTPS.
# Needs admin once; Windows shows the UAC prompt.
if (-not $CertPath) { $CertPath = Join-Path $PSScriptRoot "api.crt" }
if (-not (Test-Path $CertPath)) { Write-Host "api.crt is missing next to this script."; exit 1 }
$thumb = (Get-PfxCertificate $CertPath).Thumbprint
$found = Get-ChildItem Cert:\\LocalMachine\\Root | Where-Object { $_.Thumbprint -eq $thumb }
if ($found) { Write-Host "Certificate already trusted."; exit 0 }
Write-Host "Installing the server certificate. Click Yes on the Windows prompt."
$cmd = "Import-Certificate -FilePath '$CertPath' -CertStoreLocation Cert:\\LocalMachine\\Root | Out-Null"
Start-Process powershell -Verb RunAs -Wait -ArgumentList @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-Command', $cmd)
$ok = Get-ChildItem Cert:\\LocalMachine\\Root | Where-Object { $_.Thumbprint -eq $thumb }
if ($ok) { Write-Host "Certificate installed." } else { Write-Host "Certificate was NOT installed. Run this file as Administrator." }
"""


def _ask(question: str, default: str = "") -> str:
    tail = f" [{default}]" if default else ""
    try:
        value = input(f"{question}{tail}: ").strip()
    except EOFError:
        return default
    return value or default


def _safe_folder(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", name.strip()).strip("._-")
    return cleaned.lower() or "client"


def _valid_ip(value: str) -> bool:
    try:
        return ipaddress.IPv4Address(value.strip()) is not None
    except ValueError:
        return False


def ensure_cert() -> bool:
    if CERT_FILE.exists() and KEY_FILE.exists():
        print(f"[1/5] Certificate found: {CERT_FILE}")
        return True
    print("[1/5] Certificate missing. Creating it with make_cert.bat ...")
    bat = BASE_DIR / "make_cert.bat"
    if bat.exists():
        subprocess.run(["cmd", "/c", str(bat)], cwd=str(BASE_DIR), check=False)
    if not (CERT_FILE.exists() and KEY_FILE.exists()):
        print("      Could not create the certificate. Run make_cert.bat from Git Bash once, then retry.")
        return False
    print(f"      Created {CERT_FILE}")
    return True


def cert_thumbprint() -> str:
    if os.name == "nt":
        try:
            out = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 f"(Get-PfxCertificate '{CERT_FILE}').Thumbprint"],
                capture_output=True, text=True, timeout=30, check=False,
            )
            tp = (out.stdout or "").strip()
            if tp:
                return tp
        except Exception:
            pass
    return ""


def read_allowed() -> list[str]:
    if not ALLOWED_FILE.exists():
        return []
    raw = ALLOWED_FILE.read_text(encoding="utf-8").strip()
    return [ip.strip() for ip in raw.replace("\n", ",").split(",") if ip.strip()]


def write_allowed(ips: list[str]) -> None:
    ALLOWED_FILE.write_text(",".join(ips) + "\n", encoding="utf-8")


def create_key(name: str) -> str:
    users = auth.list_users()
    user = next((u for u in users if u.get("username") == USERNAME), None)
    if not user:
        raise SystemExit(f"No user named {USERNAME!r} in the console database. Set VENIX_SETUP_USER.")
    if not user.get("is_active"):
        raise SystemExit(f"User {USERNAME!r} is inactive.")
    key = auth.create_api_key(user["id"], name=name)
    CRED_FILE.parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().isoformat(timespec="seconds")
    with CRED_FILE.open("a", encoding="utf-8") as fh:
        fh.write(
            f"\n[{stamp}] API key for {USERNAME} / {name}\n"
            f"   API key : {key['api_key']}\n"
            f"   prefix  : {key['prefix']}\n"
            f"   key id  : {key['id']}\n"
        )
    return str(key["api_key"])


def build_client_package(name: str, ip: str, api_key: str, thumbprint: str) -> Path:
    folder = CLIENTS_DIR / _safe_folder(name)
    folder.mkdir(parents=True, exist_ok=True)
    html = TEMPLATE.read_text(encoding="utf-8")
    html = html.replace("__SERVER_URL__", f"https://{BIND_HOST}:{BIND_PORT}").replace("__API_KEY__", api_key)
    (folder / "client_ui.html").write_text(html, encoding="utf-8")
    shutil.copy2(CERT_FILE, folder / "api.crt")
    (folder / "START_HERE.bat").write_text(CLIENT_START_BAT, encoding="utf-8")
    (folder / "install_cert.ps1").write_text(CLIENT_CERT_PS1, encoding="utf-8")
    (folder / "HOW_TO_USE.txt").write_text(
        "Venix SQL Assistant - client setup\n"
        "=================================\n\n"
        f"Colleague : {name}\n"
        f"PC IP    : {ip}\n\n"
        "On the colleague PC:\n"
        "  1. Copy this whole folder to the Desktop.\n"
        "  2. Double-click START_HERE.bat.\n"
        "  3. Click Yes on the Windows prompt (once) to trust the server certificate.\n"
        "  4. The browser opens the SQL Assistant. Type a question and click Ask.\n\n"
        "Do not share the API key in this folder with other people.\n"
        "If the key is lost, ask the host to make a new one.\n\n"
        f"Server address: https://{BIND_HOST}:{BIND_PORT}\n"
        f"Certificate thumbprint: {thumbprint or '(see certs/api.crt on the host)'}\n",
        encoding="utf-8",
    )
    return folder


def apply_firewall(ips: list[str]) -> None:
    script = BASE_DIR / "allow-client.ps1"
    ip_list = ",".join(ips)
    print(f"[4/5] Opening firewall port 8443 for: {ip_list}")
    if os.name != "nt":
        print("      Skipped: not Windows.")
        return
    inner = f'-NoProfile -ExecutionPolicy Bypass -File "{script}" -ClientIP "{ip_list}"'
    cmd = f"Start-Process powershell -Verb RunAs -Wait -ArgumentList '{inner}'"
    try:
        subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", cmd],
            timeout=180, check=False,
        )
    except Exception as exc:
        print(f"      Firewall step failed: {exc}")
        return
    check = subprocess.run(
        ["powershell", "-NoProfile", "-Command",
         "(Get-NetFirewallRule -DisplayName 'Venix SQL API 8443' -ErrorAction SilentlyContinue | "
         "Get-NetFirewallAddressFilter).RemoteAddress"],
        capture_output=True, text=True, timeout=30, check=False,
    )
    shown = (check.stdout or "").strip().replace("\r", " ").replace("\n", " ")
    if shown:
        print(f"      Firewall rule is on. Allowed addresses: {shown}")
    else:
        print("      WARNING: the firewall rule was not found. Run allow-client.ps1 in an admin PowerShell.")


def start_server() -> None:
    bat = BASE_DIR / "start_api_network.bat"
    print("[6/6] Starting the API server in a new window. Keep that window open.")
    if os.name == "nt":
        os.startfile(str(bat))  # type: ignore[attr-defined]
    else:
        subprocess.Popen(["cmd", "/c", "start", "", str(bat)], cwd=str(BASE_DIR))


def main(argv: list[str]) -> int:
    if "--help" in argv or "-h" in argv:
        print(__doc__)
        return 0
    add_name = add_ip = ""
    no_firewall = "--no-firewall" in argv
    no_start = "--no-start" in argv
    if "--name" in argv:
        add_name = argv[argv.index("--name") + 1].strip()
    if "--ip" in argv:
        add_ip = argv[argv.index("--ip") + 1].strip()

    print("=" * 70)
    print("  VENIX SQL API - HOST SETUP")
    print("=" * 70)
    print(f"  Server address for clients: https://{BIND_HOST}:{BIND_PORT}")
    if not TEMPLATE.exists():
        print("  client_ui.html is missing next to this script.")
        return 1
    if not ensure_cert():
        return 1
    thumb = cert_thumbprint()

    allowed = read_allowed()
    new_clients: list[tuple[str, str]] = []

    if add_name and add_ip:
        if not _valid_ip(add_ip):
            print(f"  {add_ip!r} is not an IPv4 address.")
            return 2
        new_clients.append((add_name, add_ip))
    else:
        print("\n[2/5] Add a colleague. Their PC must reach this computer on the office LAN.")
        while True:
            name = _ask("  Colleague name (for example Atif)").strip()
            if not name:
                print("  Enter a name, or press Ctrl+C to stop.")
                continue
            ip = _ask(f"  IPv4 address of {name}'s PC (ipconfig on that PC)").strip()
            if not _valid_ip(ip):
                print(f"  {ip!r} is not an IPv4 address. Example: 192.168.23.253")
                continue
            new_clients.append((name, ip))
            more = _ask("  Add another colleague? (y/N)", "N").lower()
            if more not in ("y", "yes"):
                break
        if not new_clients:
            print("  No colleague added.")
            return 1

    for name, ip in new_clients:
        if ip not in allowed:
            allowed.append(ip)

    print("\n[3/5] Creating API keys and client folders ...")
    packages: list[tuple[str, Path]] = []
    for name, ip in new_clients:
        key = create_key(name)
        folder = build_client_package(name, ip, key, thumb)
        packages.append((name, folder))
        print(f"      {name}: key {key[:11]}... created, folder {folder}")

    write_allowed(allowed)

    if no_firewall:
        print("[4/5] Firewall step skipped (--no-firewall).")
    else:
        apply_firewall(allowed)

    print("\n[5/5] Allowed client IPs: " + ", ".join(allowed))
    print("      Ready-to-copy client folders:")
    for name, folder in packages:
        print(f"        {name}: {folder}")
    print("      Copy each folder to that colleague's PC. They double-click START_HERE.bat.")
    print("      Full API keys are saved in logs\\API_CREDENTIALS.txt (keep private).")

    if no_start:
        print("\nDone. Start later by double-clicking start_api_network.bat.")
        return 0
    answer = _ask("\nStart the API server now? (Y/n)", "Y").lower()
    if answer in ("y", "yes", ""):
        start_server()
    else:
        print("Done. Double-click start_api_network.bat when you want to start it.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
