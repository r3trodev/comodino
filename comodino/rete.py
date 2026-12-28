"""Sorveglianza del Wi-Fi: se cade e non torna, lo ricollega da sola.

Serve perché NetworkManager, senza un desktop che possa chiedere la password, dopo un
handshake rifiutato (router che si riavvia, spostamento tra i punti di un mesh) blocca la
riconnessione automatica; e perché il driver r8723bs (Chuwi e simili) a volte si pianta e
torna a funzionare solo se ricaricato.

Rimedi, dal più leggero al più pesante, contando da quando la rete è caduta:
  1. dopo 30 s, poi ogni minuto:  nmcli connection up (supera il blocco)
  2. dopo 3 min, poi ogni 10:     spegne e riaccende la radio Wi-Fi
  3. dopo 5 min, poi ogni 10:     ricarica il driver (comodino-wifi-reset.service, di root,
                                  installato da system/installa-rete.sh)
  4. dopo 25 min, solo se attivato dal pannello: riavvia il tablet, al massimo ogni 6 ore e
                                  mai vicino a una sveglia

Gira nel demone della sveglia: funziona anche se l'interfaccia è ferma. Ogni intervento
finisce in ~/.local/state/comodino/rete.log.
"""
import errno
import logging
import os
import re
import socket
import threading
import time
from datetime import datetime
from pathlib import Path

from . import config, sistema

log = logging.getLogger("rete")
SERVIZIO_RESET = "comodino-wifi-reset.service"
UNITA_RESET = Path("/etc/systemd/system") / SERVIZIO_RESET
LOG_MAX = 200 * 1024


def leggi_dispositivo(testo):
    """Da `nmcli -t -f DEVICE,TYPE,STATE device`: stato del Wi-Fi e di un'eventuale altra rete."""
    wifi, altra = None, False
    for riga in testo.splitlines():
        f = sistema.split_terse(riga)
        if len(f) < 3:
            continue
        if f[1] == "wifi" and wifi is None:
            wifi = {"nome": f[0], "stato": f[2].split(" ")[0]}
        elif f[1] == "ethernet" and f[2] == "connected":
            altra = True
    return wifi, altra


def profili(testo):
    """UUID dei profili Wi-Fi da `nmcli -t -f UUID,TYPE,TIMESTAMP,AUTOCONNECT connection show`,
    dal più usato di recente."""
    out = []
    for riga in testo.splitlines():
        f = sistema.split_terse(riga)
        if len(f) >= 4 and f[1] == "802-11-wireless" and f[3] == "yes":
            out.append((int(f[2] or 0), f[0]))
    return [u for _, u in sorted(out, reverse=True)]


def gateway(testo=None):
    """Indirizzo IPv4 del router dalla tabella di instradamento del kernel, o None."""
    if testo is None:
        try:
            testo = Path("/proc/net/route").read_text()
        except OSError:
            return None
    for riga in testo.splitlines()[1:]:
        c = riga.split()
        if len(c) > 3 and c[1] == "00000000" and re.fullmatch(r"[0-9A-Fa-f]{8}", c[2]) and c[2] != "00000000":
            return ".".join(str(b) for b in bytes.fromhex(c[2])[::-1])
    return None


def router_vivo(ip, porte=(53, 80), timeout=3):
    """False solo se il router è di certo irraggiungibile (nessuna risposta ARP). Una porta
    chiusa o filtrata non è una prova: meglio non toccare una rete che funziona."""
    for p in porte:
        try:
            socket.create_connection((ip, p), timeout=timeout).close()
            return True
        except ConnectionRefusedError:
            return True
        except OSError as e:
            if e.errno not in (errno.EHOSTUNREACH, errno.EHOSTDOWN):
                return True
    return False


class Sorvegliante:
    INTERVALLO = 30

    def __init__(self, alarm=None, esegui=None, orologio=time.monotonic, vivo=None, dorme=time.sleep,
                 unita=UNITA_RESET, riavvia=None):
        self.alarm = alarm
        self._run = esegui or sistema._run
        self._ora = orologio
        self._vivo = vivo or self._router_ok
        self._dorme = dorme
        self._unita = Path(unita)
        self._riavvia = riavvia or sistema.reboot
        self.caduta = None              # istante (monotonic) in cui è caduta
        self._morti = 0
        self._ultimo = {}               # rimedio -> istante dell'ultimo tentativo
        self.stato = {"gestita": False, "connesso": None, "da": "", "azione": ""}

    @staticmethod
    def _router_ok():
        ip = gateway()
        return True if ip is None else router_vivo(ip)

    def run(self):
        while True:
            try:
                self.tick()
            except Exception as e:      # non deve mai fermare il demone della sveglia
                log.exception("rete: %s", e)
            self._dorme(self.INTERVALLO)

    # ------------------------------------------------------------
    def _annota(self, testo):
        log.info(testo)
        try:
            p = config.state_dir() / "rete.log"
            if p.exists() and p.stat().st_size > LOG_MAX:
                os.replace(p, p.with_suffix(".log.1"))
            with open(p, "a", encoding="utf-8") as f:
                f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {testo}\n")
        except OSError:
            pass

    def _tocca(self, nome, dopo, ogni, fermo):
        """True se è ora di applicare il rimedio `nome`."""
        if fermo < dopo:
            return False
        u = self._ultimo.get(nome)
        if u is not None and self._ora() - u < ogni:
            return False
        self._ultimo[nome] = self._ora()
        return True

    def tick(self):
        if sistema.connessione_manuale_in_corso():
            return
        codice, out, _ = self._run(["nmcli", "-t", "-f", "DEVICE,TYPE,STATE", "device"], timeout=15)
        if codice == 127:
            return                                      # niente NetworkManager (PC di sviluppo)
        wifi, altra = leggi_dispositivo(out) if codice == 0 else (None, False)
        c2, elenco, _ = self._run(["nmcli", "-t", "-f", "UUID,TYPE,TIMESTAMP,AUTOCONNECT",
                                   "connection", "show"], timeout=15)
        reti = profili(elenco) if c2 == 0 else []
        if altra or (c2 == 0 and not reti):             # via cavo, o nessuna rete salvata
            self.caduta, self._ultimo = None, {}
            self.stato = {"gestita": False, "connesso": altra or None, "da": "", "azione": ""}
            return

        su = bool(wifi) and wifi["stato"] == "connected"
        if su:
            self._morti = 0 if self._vivo() else self._morti + 1
            su = self._morti < 3                        # "connesso" ma il router non risponde da 3 giri
        if su:
            if self.caduta is not None:
                self._annota(f"Wi-Fi di nuovo collegato dopo {round((self._ora() - self.caduta) / 60, 1)} min"
                             + (f" (ultimo rimedio: {self.stato['azione']})" if self.stato["azione"] else ""))
            self.caduta, self._ultimo = None, {}
            self.stato = {"gestita": True, "connesso": True, "da": "", "azione": ""}
            return

        if self.caduta is None:
            self.caduta = self._ora()
            self._annota("Wi-Fi caduto: " + ("il router non risponde" if self._morti >= 3 else
                                             f"stato {wifi['stato']}" if wifi else "scheda Wi-Fi assente"))
            self.stato = {"gestita": True, "connesso": False, "da": datetime.now().strftime("%H:%M"), "azione": ""}
            return
        self._rimedia(wifi, reti, self._ora() - self.caduta)

    def _rimedia(self, wifi, reti, fermo):
        if wifi and wifi["stato"] == "unavailable":     # radio rimasta spenta
            self._run(["nmcli", "radio", "wifi", "on"], timeout=20)
        if self._riavvio_permesso() and self._tocca("riavvio", 25 * 60, 6 * 3600, fermo):
            self._segna_riavvio()
            self._azione("riavvio del tablet")
            self._riavvia()
            return
        if self._unita.exists() and self._tocca("driver", 5 * 60, 10 * 60, fermo):
            self._azione("ricarico il driver")
            c, _, err = self._run(["systemctl", "start", "--no-ask-password", SERVIZIO_RESET], timeout=120)
            if c != 0:
                self._annota(f"  ricarica del driver non riuscita: {err.strip()[:200]}")
            self._dorme(5)
        elif self._tocca("radio", 3 * 60, 10 * 60, fermo):
            self._azione("riaccendo la radio")
            self._run(["nmcli", "radio", "wifi", "off"], timeout=20)
            self._dorme(3)
            self._run(["nmcli", "radio", "wifi", "on"], timeout=20)
            self._dorme(5)
        elif (wifi and wifi["stato"] == "connecting" and fermo < 120) or not self._tocca("collega", 30, 60, fermo):
            return
        else:
            self._azione("mi ricollego")
        for uuid in reti[:3]:
            c, _, err = self._run(["nmcli", "--wait", "30", "connection", "up", "uuid", uuid], timeout=45)
            if c == 0:
                return          # se il router risponde davvero lo si vede al prossimo giro
            self._annota(f"  tentativo non riuscito: {err.strip()[:200]}")

    def _azione(self, testo):
        self._annota(testo)
        self.stato = dict(self.stato, azione=testo)

    # ------------------------------------------------ riavvio (ultima risorsa, facoltativo)
    def _file_riavvio(self):
        return config.state_dir() / "riavvio_rete"

    def _riavvio_permesso(self):
        if not self.alarm or not config.load()["rete"]["riavvio_auto"]:
            return False
        try:
            if time.time() - float(self._file_riavvio().read_text()) < 6 * 3600:
                return False
        except (OSError, ValueError):
            pass
        return not self.alarm.sveglia_vicina(60)

    def _segna_riavvio(self):
        try:
            self._file_riavvio().write_text(str(time.time()))
        except OSError:
            pass


def avvia(alarm):
    s = Sorvegliante(alarm)
    threading.Thread(target=s.run, daemon=True, name="rete").start()
    return s
