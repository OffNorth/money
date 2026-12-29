"""Lance le scanner en mode PAPIER, le relance s'il plante et empêche la mise en veille de Windows. Utilisé par lancer.bat.

Jamais en mode réel : après un ordre au résultat inconnu, le bot reste bloqué jusqu'à un redémarrage fait par TOI, après vérification
de tes positions. Une relance automatique supprimerait cette protection.
"""
from __future__ import annotations
import pathlib
import socket
import subprocess
import sys
import time

SCAN = pathlib.Path(__file__).resolve().parent / "scan.py"
PORT = 8766
FIRST_WAIT, MAX_WAIT = 10, 300          # secondes avant relance : doublées à chaque plantage rapide
STABLE = 600                            # a tourné plus de 10 min : on repart du délai le plus court


def keep_awake(on: bool = True) -> bool:
    """Windows : bloque la veille du PC et l'extinction de l'écran tant que ce programme tourne. Sans effet ailleurs."""
    if sys.platform != "win32":
        return False
    import ctypes
    continuous, system, display = 0x80000000, 0x1, 0x2
    flags = continuous | (system | display if on else 0)
    return bool(ctypes.windll.kernel32.SetThreadExecutionState(ctypes.c_uint(flags)))


def already_running(port: int = PORT) -> bool:
    with socket.socket() as s:
        s.settimeout(1)
        return s.connect_ex(("127.0.0.1", port)) == 0


def supervise(args: list[str], run=subprocess.call, sleep=time.sleep, now=time.monotonic, out=print) -> int:
    wait = FIRST_WAIT
    while True:
        t0 = now()
        code = run([sys.executable, str(SCAN), *args])
        if code in (0, 2):                     # 0 = arrêt normal, 2 = option incorrecte : relancer ne servirait à rien
            return code
        if now() - t0 > STABLE:
            wait = FIRST_WAIT
        args = [a for a in args if not a.startswith("--res")]      # --reset-bankroll : une seule fois, pas à chaque relance
        out(f"\n[lanceur] Le bot s'est arrêté (code {code}). Relance dans {wait} s. Ctrl+C pour arrêter.\n")
        sleep(wait)
        wait = min(wait * 2, MAX_WAIT)


def main(args: list[str]) -> int:
    if sys.version_info < (3, 11):
        print("Il faut Python 3.11 ou plus : https://www.python.org/downloads/")
        return 1
    if any(a.startswith("--live") for a in args):
        print("Ce lanceur est réservé au mode papier. Pour l'argent réel, lance scan.py toi-même (voir README).")
        return 1
    if "--port" not in " ".join(args) and already_running():
        print("Le bot tourne déjà dans une autre fenêtre.")
        return 1
    awake = keep_awake()
    print("[lanceur] Mode papier. " + ("Mise en veille bloquée. " if awake else "") + "Ctrl+C pour arrêter.\n")
    try:
        return supervise(args)
    except KeyboardInterrupt:
        print("\n[lanceur] Arrêté.")
        return 0
    finally:
        keep_awake(False)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
