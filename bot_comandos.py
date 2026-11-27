#!/usr/bin/env python3
"""Escucha comandos en el bot de Telegram (/estado, /precio 1700, /pisos...) y cambia config.json.

Se queda corriendo siempre (cron lo arranca cada minuto si no está ya en marcha).
Con --una-vez (GitHub Actions) atiende los mensajes pendientes y termina.
Solo obedece a los chats configurados en secretos.json (o TELEGRAM_CHAT_IDS en GitHub).
"""
import json
import os
import subprocess
import sys
import time
import unicodedata
from datetime import datetime
from pathlib import Path

import requests

BASE = Path(__file__).resolve().parent
CONFIG_FILE = BASE / "config.json"
if os.environ.get("TELEGRAM_TOKEN"):
    SECRETS = {"token": os.environ["TELEGRAM_TOKEN"],
               "chat_ids": [c.strip() for c in os.environ.get("TELEGRAM_CHAT_IDS", "").split(",") if c.strip()]}
else:
    SECRETS = json.loads((BASE / "secretos.json").read_text())
TOKEN = SECRETS["token"]
PERMITIDOS = {str(c) for c in SECRETS["chat_ids"]}
LOG_FILE = BASE / "buscar_piso.log"
OFFSET_FILE = BASE / ".bot_offset"

AYUDA = """🤖 Comandos del buscador de pisos

📊 /estado — si está funcionando y los filtros actuales
📋 /pisos — los pisos que cumplen ahora mismo (tarda ~2 min)

💶 /precio 1700 — precio máximo (total entre los 3)
📐 /m2 65 — metros mínimos
🛏️ /habs 3 — habitaciones mínimas
🚨 /urgente 95 — m² a partir de los que avisa como URGENTE
🛋️ /amueblado si | da_igual — exigir amueblado o no

🗺️ /zonas — ver distritos (activos ✅ / quitados ❌)
➖ /quitar Usera — dejar de buscar en un distrito
➕ /poner Usera — volver a buscar en él

⏸️ /pausa — dejar de buscar
▶️ /seguir — volver a buscar"""


def log(msg):
    with open(LOG_FILE, "a") as fh:
        fh.write(f"[{datetime.now():%Y-%m-%d %H:%M}] BOT {msg}\n")


def norm(s):
    return unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower().strip()


def tg(method, **params):
    try:
        return requests.post(f"https://api.telegram.org/bot{TOKEN}/{method}", data=params, timeout=70).json()
    except Exception as e:
        log(f"error Telegram: {e}")
        return {}


def responder(chat, texto):
    tg("sendMessage", chat_id=chat, text=texto, disable_web_page_preview="true")


def leer_config():
    return json.loads(CONFIG_FILE.read_text())


def guardar_config(c):
    tmp = CONFIG_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(c, ensure_ascii=False, indent=2))
    os.replace(tmp, CONFIG_FILE)  # atómico: el buscador nunca lee un fichero a medias


def estado():
    c = leer_config()
    f = c["filtros"]
    hoy = datetime.now().strftime("%Y-%m-%d")
    lineas = [l for l in LOG_FILE.read_text().splitlines() if l.startswith(f"[{hoy}") and "BOT" not in l] \
        if LOG_FILE.exists() else []
    busquedas = [l for l in lineas if "anuncios leídos" in l]
    vistos = json.loads((BASE / "vistos.json").read_text()) if (BASE / "vistos.json").exists() else {}
    avisos = sum(1 for v in vistos.values() if (v.get("avisado") or "").startswith(hoy))
    errores = [l for l in lineas if "AVISO" in l or "ERROR" in l]
    ultima = busquedas[-1][1:17] if busquedas else "ninguna hoy"
    quitados = c.get("distritos_desactivados", [])
    return (f"{'⏸️ EN PAUSA' if c.get('pausado') else '🟢 Funcionando'}\n"
            f"Última búsqueda: {ultima}\n"
            f"Hoy: {len(busquedas)} búsquedas, {avisos} pisos avisados"
            f"{f', {len(errores)} errores' if errores else ''}\n\n"
            f"Filtros:\n"
            f"💶 {f['precio_min']}–{f['precio_max']} € ({round(f['precio_max'] / 3)} €/persona)\n"
            f"📐 ≥ {f['m2_min']} m² · 🛏️ ≥ {f['habitaciones_min']} hab\n"
            f"🚨 Urgente: céntrico ≥ {f['m2_urgente']} m²\n"
            f"🛋️ Amueblado: {'obligatorio' if f['amueblado'] != 'da_igual' else 'da igual'}\n"
            f"🗺️ Zonas quitadas: {', '.join(quitados) if quitados else 'ninguna'}")


def cambiar_numero(clave, valor, nombre, minimo, maximo):
    ejemplo = {"precio": 1700, "m2": 65, "habs": 3, "urgente": 95}[nombre]
    try:
        n = int(valor.replace(".", "").replace("€", "").strip())
    except ValueError:
        return f"❌ Pon un número, por ejemplo: /{nombre} {ejemplo}"
    if not (minimo <= n <= maximo):
        return f"❌ Tiene que estar entre {minimo} y {maximo}"
    c = leer_config()
    antes = c["filtros"][clave]
    c["filtros"][clave] = n
    guardar_config(c)
    log(f"{clave}: {antes} -> {n}")
    return f"✅ {nombre}: {antes} → {n}. Se aplica en la próxima búsqueda."


def todos_distritos(c):
    return c["distritos_centricos"] + c["distritos_ampliados"]


def zonas():
    c = leer_config()
    quitados = {norm(d) for d in c.get("distritos_desactivados", [])}
    fila = lambda d: f"{'❌' if norm(d) in quitados else '✅'} {d}"
    return ("⭐ Céntricos (dentro M-30):\n" + "\n".join(fila(d) for d in c["distritos_centricos"]) +
            "\n\n🔸 Ampliados:\n" + "\n".join(fila(d) for d in c["distritos_ampliados"]) +
            "\n\nUsa /quitar Nombre o /poner Nombre")


def quitar_poner(nombre, quitar):
    c = leer_config()
    match = [d for d in todos_distritos(c) if norm(nombre) and norm(nombre) in norm(d)]
    if len(match) != 1:
        return f"❌ No encuentro ese distrito. Mira /zonas" if not match else f"❌ ¿Cuál? {', '.join(match)}"
    d = match[0]
    lista = [x for x in c.get("distritos_desactivados", []) if norm(x) != norm(d)]
    if quitar:
        lista.append(d)
    c["distritos_desactivados"] = lista
    guardar_config(c)
    log(f"{'quitar' if quitar else 'poner'} {d}")
    return f"✅ {d} {'quitado' if quitar else 'añadido de nuevo'}."


def procesar(chat, texto):
    partes = texto.strip().split(maxsplit=1)
    cmd = partes[0].lower().split("@")[0] if partes else ""
    arg = partes[1] if len(partes) > 1 else ""

    if cmd in ("/start", "/ayuda", "/help"):
        return AYUDA
    if cmd == "/estado":
        return estado()
    if cmd == "/precio":
        return cambiar_numero("precio_max", arg, "precio", 600, 5000)
    if cmd == "/m2":
        return cambiar_numero("m2_min", arg, "m2", 30, 300)
    if cmd == "/habs":
        return cambiar_numero("habitaciones_min", arg, "habs", 1, 6)
    if cmd == "/urgente":
        return cambiar_numero("m2_urgente", arg, "urgente", 40, 400)
    if cmd == "/amueblado":
        c = leer_config()
        c["filtros"]["amueblado"] = "da_igual" if norm(arg) in ("no", "da_igual", "da igual", "igual") \
            else "obligatorio_o_desconocido"
        guardar_config(c)
        return ("✅ Ya no exijo amueblado." if c["filtros"]["amueblado"] == "da_igual"
                else "✅ Solo pisos amueblados (o que no lo digan).")
    if cmd == "/zonas":
        return zonas()
    if cmd == "/quitar":
        return quitar_poner(arg, True)
    if cmd == "/poner":
        return quitar_poner(arg, False)
    if cmd in ("/pausa", "/seguir"):
        c = leer_config()
        c["pausado"] = cmd == "/pausa"
        guardar_config(c)
        log(cmd)
        return "⏸️ En pausa. Escribe /seguir para volver." if c["pausado"] else "▶️ ¡Buscando otra vez!"
    if cmd == "/pisos":
        responder(chat, "🔎 Buscando en todas las webs, tarda 1-2 minutos…")
        if UNA_VEZ:  # en GitHub el proceso muere al acabar el job: lo hacemos aquí mismo
            subprocess.run([sys.executable, str(BASE / "buscar_piso.py"), "--listar", str(chat)], cwd=BASE)
            return None
        subprocess.Popen([sys.executable, str(BASE / "buscar_piso.py"), "--listar", str(chat)],
                         cwd=BASE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return None
    return "🤔 No entiendo ese comando. Escribe /ayuda"


def registrar_menu():
    cmds = [("estado", "¿Funciona? y filtros actuales"), ("pisos", "Pisos que cumplen ahora"),
            ("precio", "Precio máximo, ej: /precio 1700"), ("m2", "Metros mínimos, ej: /m2 65"),
            ("habs", "Habitaciones mínimas"), ("urgente", "m² para aviso urgente"),
            ("amueblado", "si / da_igual"), ("zonas", "Ver distritos"), ("quitar", "Quitar distrito"),
            ("poner", "Volver a poner distrito"), ("pausa", "Dejar de buscar"), ("seguir", "Volver a buscar"),
            ("ayuda", "Lista de comandos")]
    tg("setMyCommands", commands=json.dumps([{"command": c, "description": d} for c, d in cmds]))


UNA_VEZ = "--una-vez" in sys.argv


def main():
    registrar_menu()
    offset = int(OFFSET_FILE.read_text()) if OFFSET_FILE.exists() else 0
    if not UNA_VEZ:
        log("escuchando comandos")
    while True:
        r = tg("getUpdates", offset=offset, timeout=0 if UNA_VEZ else 50)
        for u in r.get("result", []):
            offset = u["update_id"] + 1
            OFFSET_FILE.write_text(str(offset))
            m = u.get("message") or {}
            chat, texto = str((m.get("chat") or {}).get("id", "")), m.get("text") or ""
            if not texto:
                continue
            if chat not in PERMITIDOS:
                log(f"ignorado mensaje de chat no autorizado {chat}")
                continue
            try:
                resp = procesar(chat, texto)
            except Exception as e:
                resp = f"⚠️ Error: {e}"
                log(f"error procesando '{texto}': {e}")
            if resp:
                responder(chat, resp)
        if UNA_VEZ:
            if not r.get("result"):
                # confirmar a Telegram lo ya leído para que no lo vuelva a dar
                tg("getUpdates", offset=offset, timeout=0)
                return
            continue
        if not r.get("ok"):
            time.sleep(10)


if __name__ == "__main__":
    main()
