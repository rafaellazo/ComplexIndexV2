"""Inicio local de ComplexIndex. No actualiza software ni aplica migraciones."""
import datetime
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DB = ROOT / "db.sqlite3"
ADDRESS = ("127.0.0.1", 8000)


def backup():
    folder = Path(os.environ["LOCALAPPDATA"]) / "ComplexIndex_Respaldos"
    folder.mkdir(exist_ok=True)
    if not DB.is_file() or not (ROOT / "media").is_dir():
        raise RuntimeError("Faltan la base de datos o los documentos. Compruebe la carpeta.")
    # El almacén conserva también los archivos retirados desde el último inicio.
    subprocess_result = subprocess.run([
        "robocopy", str(ROOT / "media"), str(folder / "media"), "/E",
        "/XJ", "/R:1", "/W:1", "/NFL", "/NDL", "/NJH", "/NJS", "/NP",
    ])
    if subprocess_result.returncode >= 8:
        raise RuntimeError("No se pudo respaldar la carpeta media.")
    target = folder / f'{datetime.date.today()}.sqlite3'
    if not target.exists():
        if shutil.disk_usage(folder).free < DB.stat().st_size * 2:
            raise RuntimeError("Espacio insuficiente para el respaldo diario.")
        tmp = folder / (uuid.uuid4().hex + ".tmp")
        source = sqlite3.connect(DB.as_uri() + "?mode=ro", uri=True)
        try:
            dest = sqlite3.connect(tmp)
            try:
                source.backup(dest)
                if dest.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                    raise RuntimeError("La copia no pasó la verificación.")
            finally:
                dest.close()
        finally:
            source.close()
        tmp.replace(target)
    print("Respaldo local:", target, flush=True)


def open_when_ready():
    for _ in range(120):
        try:
            with socket.create_connection(ADDRESS, timeout=0.5):
                pass
        except OSError:
            time.sleep(0.5)
        else:
            webbrowser.open("http://127.0.0.1:8000/")
            return


def main():
    os.chdir(ROOT)
    with socket.socket() as sock:
        if sock.connect_ex(ADDRESS) == 0:
            raise RuntimeError("Puerto 8000 ocupado. Compruebe si ComplexIndex ya está abierto.")
    backup()
    subprocess.run([sys.executable, "manage.py", "migrate", "--check"], check=True)
    print("Mantenga esta ventana abierta. Para terminar pulse Ctrl+C.", flush=True)
    threading.Thread(target=open_when_ready, daemon=True).start()
    subprocess.run([sys.executable, "manage.py", "runserver", "127.0.0.1:8000", "--noreload"], check=True)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except Exception as error:
        print("No se pudo iniciar:", error)
        input("Pulse Entrar para cerrar.")
        sys.exit(1)
