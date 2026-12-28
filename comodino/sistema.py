"""Funzioni di sistema per il pannello: Wi-Fi (NetworkManager), IP, ora, riavvio."""
import os
import shutil
import socket
import subprocess
import time

# Output dei comandi sempre in inglese: con il sistema in italiano nmcli risponde
# "sì"/"connesso" invece di "yes"/"connected" e il parsing fallirebbe.
_ENV = dict(os.environ, LC_ALL="C", LANG="C", LANGUAGE="C")


def _run(args, timeout=20):
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout, env=_ENV)
        return r.returncode, r.stdout, r.stderr
    except FileNotFoundError:
        return 127, "", f"{args[0]} non disponibile"
    except subprocess.TimeoutExpired:
        return 124, "", "tempo scaduto"


def split_terse(line):
    """Divide una riga `nmcli -t` sui ':' non preceduti da backslash."""
    fields, cur, esc = [], [], False
    for ch in line:
        if esc:
            cur.append(ch)
            esc = False
        elif ch == "\\":
            esc = True
        elif ch == ":":
            fields.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    fields.append("".join(cur))
    return fields


def parse_wifi_list(text):
    nets = {}
    for line in text.splitlines():
        f = split_terse(line)
        if len(f) < 4 or not f[1]:
            continue
        in_use, ssid, signal, security = f[0], f[1], f[2], f[3]
        try:
            sig = int(signal)
        except ValueError:
            sig = 0
        prev = nets.get(ssid)
        if prev is None or sig > prev["segnale"] or in_use == "*":
            nets[ssid] = {
                "ssid": ssid,
                "segnale": sig,
                "sicurezza": security if security not in ("", "--") else "aperta",
                "protetta": security not in ("", "--"),
                "attiva": in_use == "*" or (prev or {}).get("attiva", False),
            }
    return sorted(nets.values(), key=lambda n: (not n["attiva"], -n["segnale"]))


def wifi_scan():
    if not shutil.which("nmcli"):
        return {"ok": False, "errore": "NetworkManager (nmcli) non disponibile", "reti": []}
    code, out, err = _run(["nmcli", "-t", "-f", "IN-USE,SSID,SIGNAL,SECURITY",
                           "device", "wifi", "list", "--rescan", "yes"], timeout=40)
    if code != 0:
        return {"ok": False, "errore": err.strip() or "scansione fallita", "reti": []}
    salvate = ssid_salvati()
    return {"ok": True, "reti": [dict(n, salvata=n["ssid"] in salvate) for n in parse_wifi_list(out)]}


def _profili_ssid():
    """[(uuid, ssid)] dei profili Wi-Fi salvati in NetworkManager."""
    code, out, _ = _run(["nmcli", "-t", "-f", "UUID,TYPE", "connection", "show"], timeout=10)
    if code != 0:
        return []
    coppie = []
    for line in out.splitlines():
        f = split_terse(line)
        if len(f) >= 2 and f[1] == "802-11-wireless":
            c, s, _ = _run(["nmcli", "-e", "no", "-g", "802-11-wireless.ssid", "connection", "show", f[0]], timeout=10)
            if c == 0:
                coppie.append((f[0], s.rstrip("\n")))
    return coppie


def profili_wifi(ssid):
    """UUID dei profili salvati per questa rete."""
    return [u for u, s in _profili_ssid() if s == ssid]


def ssid_salvati():
    return {s for _, s in _profili_ssid()}


def dimentica_rete(ssid):
    for uuid in profili_wifi(ssid):
        _run(["nmcli", "connection", "delete", "uuid", uuid], timeout=15)


MANUALE_MAX_S = 120


def _file_manuale():
    from . import config
    return config.state_dir() / "wifi_manuale"


def connessione_manuale_in_corso():
    """True mentre l'utente si collega dal pannello: la sorveglianza (rete.py) non interferisce."""
    try:
        return 0 <= time.time() - _file_manuale().stat().st_mtime < MANUALE_MAX_S
    except OSError:
        return False


def wifi_connect(ssid, password=""):
    try:
        _file_manuale().touch()
    except OSError:
        pass
    try:
        return _collega(ssid, password)
    finally:
        try:
            _file_manuale().unlink()
        except OSError:
            pass


def _collega(ssid, password):
    salvati = profili_wifi(ssid)
    if salvati:
        # Rete già salvata: il profilo NON si cancella mai. Con una password nuova la si prova,
        # e se il collegamento non riesce si rimette quella di prima.
        uuid, vecchia = salvati[0], None
        if password:
            c, out, _ = _run(["nmcli", "-s", "-e", "no", "-g", "802-11-wireless-security.psk",
                              "connection", "show", uuid], timeout=10)
            vecchia = out.rstrip("\n") if c == 0 else None
            c, _, err = _run(["nmcli", "connection", "modify", uuid,
                              "802-11-wireless-security.psk", password], timeout=15)
            if c != 0:
                return {"ok": False, "errore": _spiega_wifi(c, err)}
        code, out, err = _run(["nmcli", "--wait", "45", "connection", "up", "uuid", uuid], timeout=60)
        if code != 0 and vecchia and vecchia != password:
            _run(["nmcli", "connection", "modify", uuid, "802-11-wireless-security.psk", vecchia], timeout=15)
    else:
        args = ["nmcli", "--wait", "45", "device", "wifi", "connect", ssid]
        if password:
            args += ["password", password]
        code, out, err = _run(args, timeout=60)
        if code != 0:
            dimentica_rete(ssid)      # rete nuova: niente profili "rotti" per il prossimo tentativo
    if code == 0:
        return {"ok": True, "messaggio": f"Connesso a {ssid}"}
    return {"ok": False, "errore": _spiega_wifi(code, err or out)}


def _spiega_wifi(code, testo):
    msg = testo.strip().replace("Error: ", "")
    if "Secrets were required" in msg or "802-11-wireless-security" in msg:
        return "Password errata, oppure il router ha rifiutato il collegamento: riprova tra un minuto"
    if code == 124:
        return "Tempo scaduto: la rete non risponde"
    return msg or "connessione fallita"


def wifi_status():
    code, out, _ = _run(["nmcli", "-t", "-f", "ACTIVE,SSID,SIGNAL", "device", "wifi"], timeout=10)
    if code == 0:
        for line in out.splitlines():
            f = split_terse(line)
            if len(f) >= 3 and f[0] == "yes":
                return {"connesso": True, "ssid": f[1], "segnale": int(f[2] or 0)}
    return {"connesso": False, "ssid": "", "segnale": 0}


def local_ip():
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("1.1.1.1", 53))     # nessun pacchetto inviato: serve solo a scegliere l'interfaccia
            return s.getsockname()[0]
    except OSError:
        return ""


def ntp_synced():
    code, out, _ = _run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"], timeout=5)
    if code != 0:
        return None
    return out.strip() == "yes"


def reboot():
    _run(["systemctl", "reboot"], timeout=10)


def poweroff():
    _run(["systemctl", "poweroff"], timeout=10)


def temperature(base="/sys/class/thermal"):
    """[(tipo, °C)] delle zone termiche (processore, ACPI...)."""
    from pathlib import Path
    out = []
    b = Path(base)
    for z in sorted(b.glob("thermal_zone*")) if b.is_dir() else []:
        try:
            t = int((z / "temp").read_text().strip()) / 1000
            tipo = (z / "type").read_text().strip()
        except (OSError, ValueError):
            continue
        if -20 < t < 130:
            out.append((tipo, round(t, 1)))
    return out


def temperatura_processore(base="/sys/class/thermal"):
    """La più alta tra le zone del processore (o di tutte, se non si riconoscono)."""
    t = temperature(base)
    cpu = [v for k, v in t if any(x in k.lower() for x in ("soc", "cpu", "x86_pkg", "core"))]
    valori = cpu or [v for _, v in t]
    return max(valori) if valori else None
