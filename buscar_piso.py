#!/usr/bin/env python3
"""Busca pisos de alquiler en Madrid (Fotocasa + pisos.com) y avisa por Telegram.

Uso:
  python3 buscar_piso.py            # ejecución normal (la llama cron)
  python3 buscar_piso.py --dry-run  # busca e imprime, sin avisar ni guardar estado
  python3 buscar_piso.py --setup-telegram  # detecta tu chat y lo guarda
  python3 buscar_piso.py --test            # manda un mensaje de prueba
"""
import email
import email.header
import html
import imaplib
import json
import math
import os
import random
import re
import sys
import time
import unicodedata
import urllib.parse
from datetime import datetime
from pathlib import Path

import requests
from bs4 import BeautifulSoup

BASE = Path(__file__).resolve().parent
CONFIG = json.loads((BASE / "config.json").read_text())
# Token del bot: en local de secretos.json (no se sube a git); en GitHub de variables de entorno
SECRETS_FILE = BASE / "secretos.json"
if os.environ.get("TELEGRAM_TOKEN"):
    CONFIG["telegram"] = {"token": os.environ["TELEGRAM_TOKEN"],
                          "chat_ids": [c.strip() for c in os.environ.get("TELEGRAM_CHAT_IDS", "").split(",") if c.strip()]}
elif SECRETS_FILE.exists():
    CONFIG["telegram"] = json.loads(SECRETS_FILE.read_text())
else:
    CONFIG["telegram"] = {"token": "", "chat_ids": []}
GMAIL = {"usuario": os.environ.get("GMAIL_USER") or CONFIG["telegram"].get("gmail_usuario", ""),
         "password": os.environ.get("GMAIL_APP_PASSWORD") or CONFIG["telegram"].get("gmail_app_password", "")}
SEEN_FILE = BASE / "vistos.json"
LOG_FILE = BASE / "buscar_piso.log"

F = CONFIG["filtros"]
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130.0 Safari/537.36")
S = requests.Session()
S.headers.update({"User-Agent": UA, "Accept-Language": "es-ES,es;q=0.9"})


def log(msg):
    line = f"[{datetime.now():%Y-%m-%d %H:%M}] {msg}"
    print(line)
    with open(LOG_FILE, "a") as fh:
        fh.write(line + "\n")


def norm(s):
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()
    return s.lower()


def num(s):
    d = re.sub(r"[^\d]", "", str(s or ""))
    return int(d) if d else None


def get(url):
    time.sleep(random.uniform(1.5, 3.5))
    r = S.get(url, timeout=30)
    r.raise_for_status()
    return r.text


# --------------------------------------------------------------- Fotocasa
def fotocasa(district_slug, pages):
    out = []
    q = urllib.parse.urlencode({
        "maxPrice": F["precio_max"], "minRooms": F["habitaciones_min"],
        "minSurface": F["m2_min"], "sortType": "publicationDate"})
    for p in range(1, pages + 1):
        path = f"/es/alquiler/viviendas/madrid-capital/{district_slug}/l"
        url = f"https://www.fotocasa.es{path}{'' if p == 1 else '/' + str(p)}?{q}"
        h = get(url)
        m = re.search(r'<script type="application/json" id="__initial_props__"[^>]*>(.*?)</script>', h, re.S)
        if not m:
            raise RuntimeError("Fotocasa: no encuentro __initial_props__ (¿bloqueo?)")
        ads = _find_list(json.loads(m.group(1)), "realEstates") or []
        for e in ads:
            feats = e.get("features") or {}
            if isinstance(feats, list):
                feats = {f.get("key"): f.get("value") for f in feats}
            a = e.get("address") or {}
            detail = e.get("detail") or {}
            link = detail.get("es-ES") if isinstance(detail, dict) else detail
            out.append({
                "id": f"fc-{e.get('id')}",
                "fuente": "Fotocasa",
                "precio": e.get("rawPrice") or num(e.get("price")),
                "habs": feats.get("rooms"),
                "m2": feats.get("surface"),
                "banos": feats.get("bathrooms"),
                "distrito": a.get("district") or "",
                "barrio": a.get("neighborhood") or "",
                "texto": (e.get("description") or "") + " " + (e.get("clientAlias") or ""),  # incluye anunciante
                "inmobiliaria": (e.get("clientAlias") or "").strip() if e.get("clientType") == "professional"
                                else "Particular",
                "temporal": bool(e.get("isTemporaryRental")),
                "amueblado": "si" if "furnished" in feats else "no" if "not_furnished" in feats else None,
                "url": "https://www.fotocasa.es" + (link or ""),
                "publicado": ((e.get("dateOriginal") or e.get("date") or {}).get("timestamp") or 0) / 1000 or None,
                "lat": (e.get("coordinates") or {}).get("latitude"),
                "lon": (e.get("coordinates") or {}).get("longitude"),
            })
        if len(ads) < 20:
            break
    return out


def _find_list(o, key):
    if isinstance(o, dict):
        if isinstance(o.get(key), list) and o[key]:
            return o[key]
        o = o.values()
    if isinstance(o, (list, type({}.values()))):
        for v in o:
            r = _find_list(v, key)
            if r:
                return r
    return None


# --------------------------------------------------------------- pisos.com
def pisoscom(district_slug, pages):
    out = []
    for p in range(1, pages + 1):
        url = (f"https://www.pisos.com/alquiler/pisos-{district_slug}/"
               f"desde-{F['m2_min']}-m2/desde-{F['habitaciones_min']}/hasta-{F['precio_max']}/"
               f"fecharecientedesde-desc/{'' if p == 1 else str(p) + '/'}")
        soup = BeautifulSoup(get(url), "html.parser")
        ads = soup.select("div.ad-preview[data-lnk-href]")
        for ad in ads:
            chars = [c.get_text(" ", strip=True) for c in ad.select(".ad-preview__char")]
            habs = next((num(c) for c in chars if "hab" in c), None)
            m2 = next((num(c) for c in chars if "m²" in c or "m2" in c), None)
            banos = next((num(c) for c in chars if "baño" in c), None)
            sub = ad.select_one(".ad-preview__subtitle")
            sub = sub.get_text(" ", strip=True) if sub else ""
            mm = re.search(r"Distrito ([^.]+)\.", sub)
            desc = ad.select_one(".ad-preview__description")
            logo = ad.select_one(".ad-preview__logo img")
            title = ad.select_one(".ad-preview__title")
            # el logo enlaza a /inmobiliaria-<nombre>/; sin logo suele ser particular
            enlace = ad.select_one(".ad-preview__logo [data-lnk-href]")
            mi = re.search(r"/inmobiliaria-([^/]+)/", enlace.get("data-lnk-href", "")) if enlace else None
            inmo = mi.group(1).replace("_", " ").replace("-", " ").title() if mi else None
            out.append({
                "id": f"pc-{ad.get('id')}",
                "fuente": "pisos.com",
                "precio": num((ad.select_one(".ad-preview__price") or {}).get_text() if ad.select_one(".ad-preview__price") else None),
                "habs": habs, "m2": m2, "banos": banos,
                "distrito": mm.group(1) if mm else district_slug,
                "barrio": sub.split("(")[0].strip(),
                "texto": (title.get_text(" ", strip=True) if title else "") + " " +
                         (desc.get_text(" ", strip=True) if desc else "") + " " +
                         (logo.get("alt", "") if logo else "") + " " + (inmo or ""),
                "inmobiliaria": inmo,
                "temporal": False,
                "url": "https://www.pisos.com" + ad["data-lnk-href"],
            })
        if len(ads) < 20:
            break
    return out


# --------------------------------------------------------------- Idealista (vía emails de alerta)
GEO_CACHE_FILE = BASE / "geocache.json"


def geocodificar(direccion):
    """Dirección -> (lat, lon, distrito) con OpenStreetMap (Nominatim). Cacheado."""
    cache = json.loads(GEO_CACHE_FILE.read_text()) if GEO_CACHE_FILE.exists() else {}
    if direccion in cache:
        return cache[direccion]
    time.sleep(1.1)  # Nominatim pide máx 1 petición/segundo
    try:
        r = requests.get("https://nominatim.openstreetmap.org/search", timeout=30,
                         headers={"User-Agent": "buscador-pisos-personal/1.0"},
                         params={"q": direccion, "format": "json", "addressdetails": 1, "limit": 1,
                                 "countrycodes": "es", "viewbox": "-3.89,40.56,-3.52,40.31", "bounded": 1})
        res = r.json()
    except Exception as e:
        log(f"AVISO geocodificar '{direccion}': {e}")
        return None
    out = None
    if res:
        a = res[0].get("address", {})
        out = [float(res[0]["lat"]), float(res[0]["lon"]),
               a.get("city_district") or a.get("borough") or a.get("suburb") or ""]
    cache[direccion] = out
    GEO_CACHE_FILE.write_text(json.dumps(cache, ensure_ascii=False, indent=1))
    return out


def _texto_mail(msg):
    partes = []
    for part in msg.walk():
        if part.get_content_type() in ("text/html", "text/plain"):
            raw = part.get_payload(decode=True) or b""
            partes.append((part.get_content_type(), raw.decode(part.get_content_charset() or "utf-8", "replace")))
    return partes


def parsear_idealista(html_txt):
    """Saca los pisos de un email de alerta de Idealista."""
    soup = BeautifulSoup(html_txt, "html.parser")
    pisos = {}
    for a in soup.find_all("a", href=True):
        m = re.search(r"idealista\.com/(?:[a-z]+/)?inmueble/(\d+)", urllib.parse.unquote(a["href"]))
        if not m:
            continue
        pid = m.group(1)
        # subir por el HTML hasta el bloque que contiene precio y características
        bloque = a
        for _ in range(8):
            if bloque.parent is None:
                break
            bloque = bloque.parent
            t = bloque.get_text(" ", strip=True)
            if "€" in t and re.search(r"m²|m2", t):
                break
        t = bloque.get_text(" ", strip=True)
        if t.count("€") > 3:  # hemos subido demasiado (bloque con varios pisos)
            t = a.get_text(" ", strip=True)
        p = pisos.setdefault(pid, {"id": f"id-{pid}", "fuente": "Idealista", "texto": "",
                                   "url": f"https://www.idealista.com/inmueble/{pid}/", "temporal": False})
        p["texto"] = max(p["texto"], t, key=len)
    out = []
    for p in pisos.values():
        t = p["texto"]
        precio = re.search(r"(\d{1,2}\.?\d{3})\s*€", t)
        habs = re.search(r"(\d+)\s*hab", t)
        m2 = re.search(r"(\d{2,4})\s*m(?:²|2)", t)
        titulo = re.search(r"((?:Piso|Ático|Atico|Dúplex|Duplex|Casa|Chalet|Estudio|Apartamento)[^€]{5,120}?)(?=\s+\d{1,2}\.?\d{3}\s*€|$)", t)
        p.update(precio=num(precio.group(1)) if precio else None,
                 habs=int(habs.group(1)) if habs else None,
                 m2=int(m2.group(1)) if m2 else None, banos=None,
                 barrio=(titulo.group(1).strip() if titulo else ""), distrito="")
        out.append(p)
    return out


def idealista_emails(seen):
    if not (GMAIL["usuario"] and GMAIL["password"]):
        return []
    out = []
    M = imaplib.IMAP4_SSL("imap.gmail.com")
    M.login(GMAIL["usuario"], GMAIL["password"])
    try:
        M.select("INBOX", readonly=True)  # solo lectura: no marca los emails como leídos
        desde = time.strftime("%d-%b-%Y", time.localtime(time.time() - 3 * 86400))
        _, ids = M.search(None, f'(FROM "idealista" SINCE {desde})')
        for mid in ids[0].split():
            _, data = M.fetch(mid, "(BODY.PEEK[])")
            msg = email.message_from_bytes(data[0][1])
            for tipo, contenido in _texto_mail(msg):
                if tipo == "text/html":
                    out += parsear_idealista(contenido)
    finally:
        M.logout()
    # geolocalizar solo los nuevos (para saber distrito y poner mapa)
    for p in out:
        if p["id"] in seen or not p["barrio"]:
            continue
        direccion = re.sub(r"^(Piso|Ático|Atico|Dúplex|Duplex|Casa|Chalet|Estudio|Apartamento)\s+en\s+", "", p["barrio"])
        g = geocodificar(direccion if "madrid" in norm(direccion) else direccion + ", Madrid")
        if g:
            p["lat"], p["lon"], p["distrito"] = g
        p["barrio"] = direccion
    return out


# --------------------------------------------------------------- filtro
def amueblado(p):
    """'si', 'semi', 'no' o '?' según datos de la web o el texto del anuncio."""
    if p.get("amueblado"):
        return p["amueblado"]
    t = norm(p["texto"])
    if any(k in t for k in ["sin amueblar", "no amueblado", "no esta amueblado", "sin muebles", "vacio de muebles"]):
        return "no"
    if any(k in t for k in ["semi-amueblado", "semiamueblado", "semi amueblado"]):
        return "semi"
    if any(k in t for k in ["amueblado", "amueblada", "con muebles"]):
        return "si"
    return "?"


def es_bueno(p):
    if not (p["precio"] and p["habs"] and p["m2"]):
        return False, "faltan datos"
    if not (F["precio_min"] <= p["precio"] <= F["precio_max"]):
        return False, f"precio {p['precio']}"
    if p["habs"] < F["habitaciones_min"] or p["m2"] < F["m2_min"]:
        return False, "pequeño"
    dist = norm(p["distrito"])
    if not any(norm(d) in dist for d in CONFIG["distritos_centricos"] + CONFIG["distritos_ampliados"]):
        return False, f"distrito {p['distrito']}"
    if any(norm(d) in dist for d in CONFIG.get("distritos_desactivados", [])):
        return False, f"distrito desactivado {p['distrito']}"
    if any(norm(b) in norm(p["barrio"]) for b in CONFIG["barrios_excluidos"]):
        return False, f"barrio {p['barrio']}"
    if p["temporal"] and F["excluir_temporada"]:
        return False, "temporada"
    t = norm(p["texto"])
    for kw in CONFIG["palabras_excluidas"]:
        if norm(kw) in t:
            return False, f"palabra '{kw}'"
    a = amueblado(p)
    if a == "no" or (a == "?" and F["amueblado"] == "obligatorio"):
        return False, f"amueblado={a}"
    return True, ""


def puntuar(p):
    # más m2 por habitación y por euro = mejor
    return round(p["m2"] / p["habs"] + 100 * p["m2"] / p["precio"], 1)


def es_centrico(p):
    return any(norm(d) in norm(p["distrito"]) for d in CONFIG["distritos_centricos"])


def posible_estafa(p):
    """Precio por m² muy por debajo de mercado para la zona."""
    limite = F.get("eur_m2_estafa_centrico", 12) if es_centrico(p) else F.get("eur_m2_estafa_ampliado", 9)
    return p["precio"] / p["m2"] < limite


def es_urgente(p):
    return es_centrico(p) and p["m2"] >= F["m2_urgente"] and not posible_estafa(p)


# Sitios conocidos para orientarse (coordenadas aproximadas)
REFERENCIAS = {
    "Sol": (40.4169, -3.7035), "Atocha": (40.4066, -3.6892), "La Latina": (40.4115, -3.7088),
    "Gran Vía": (40.4199, -3.7018), "Retiro": (40.4200, -3.6887), "Chueca": (40.4229, -3.6976),
    "Malasaña": (40.4268, -3.7041), "Lavapiés": (40.4089, -3.7010), "Plaza de España": (40.4234, -3.7122),
    "Bilbao": (40.4289, -3.7020), "Alonso Martínez": (40.4277, -3.6957), "Nuevos Ministerios": (40.4460, -3.6920),
    "Cuatro Caminos": (40.4469, -3.7038), "Moncloa": (40.4351, -3.7189), "Argüelles": (40.4302, -3.7155),
    "Goya": (40.4243, -3.6754), "Bernabéu": (40.4530, -3.6883), "Plaza de Castilla": (40.4669, -3.6890),
    "Embajadores": (40.4040, -3.7024), "Legazpi": (40.3910, -3.6950), "Príncipe Pío": (40.4210, -3.7206),
    "Avenida de América": (40.4380, -3.6770), "Pacífico": (40.4013, -3.6750), "Delicias": (40.4000, -3.6936),
    "Tetuán": (40.4605, -3.6981), "Ópera": (40.4180, -3.7092), "Colón": (40.4252, -3.6905),
}


def metros(a, b):
    la1, lo1, la2, lo2 = map(math.radians, (*a, *b))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 6371000 * 2 * math.asin(math.sqrt(h))


def andando(m):
    return max(1, round(m * 1.3 / 80))  # calles no son línea recta; ~80 m/min


def ubicacion(p):
    if not (p.get("lat") and p.get("lon")):
        return ""
    pos = (p["lat"], p["lon"])
    cerca = sorted((metros(pos, c), n) for n, c in REFERENCIAS.items())
    trozos = [f"{n} {andando(d)} min" for d, n in cerca[:3] if n != "Sol"]
    return (f"🚶 A Sol: {andando(metros(pos, REFERENCIAS['Sol']))} min andando\n"
            f"🧭 Cerca de: {', '.join(trozos[:2])}\n")


def coords_pisoscom(p):
    try:
        h = get(p["url"])
        m = re.search(r"latitude=(-?[\d.]+)&(?:amp;)?longitude=(-?[\d.]+)", h)
        if m:
            p["lat"], p["lon"] = float(m.group(1)), float(m.group(2))
        ficha = BeautifulSoup(h, "html.parser")
        n = ficha.select_one(".owner-info__name")
        if ficha.select_one(".owner-info__private-advertiser"):
            p["inmobiliaria"] = "Particular"
        elif n and n.get_text(strip=True):
            p["inmobiliaria"] = n.get_text(" ", strip=True).rstrip(".")
        d = re.search(r"actualizado el (\d{2})/(\d{2})/(\d{4})", h)
        if d:
            p["actualizado"] = datetime(int(d.group(3)), int(d.group(2)), int(d.group(1))).timestamp()
    except Exception as e:
        log(f"AVISO coords {p['url']}: {e}")


def hace(ts):
    seg = time.time() - ts
    if seg < 3600:
        return f"hace {max(1, int(seg // 60))} min"
    if seg < 86400:
        return f"hace {int(seg // 3600)} h"
    dias = int(seg // 86400)
    return f"hace {dias} día{'s' if dias > 1 else ''}"


def fecha(p):
    if p.get("publicado"):
        return f"🕒 Publicado {hace(p['publicado'])} ({datetime.fromtimestamp(p['publicado']):%d/%m %H:%M})\n"
    if p.get("actualizado"):
        a = p["actualizado"]
        cuando = "hoy" if time.time() - a < 86400 else hace(a)
        return f"🕒 Actualizado el {datetime.fromtimestamp(a):%d/%m} ({cuando})\n"
    return ""


def inmobiliaria(p):
    nombre = p.get("inmobiliaria")
    if nombre == "Particular":
        return "👤 Particular (sin inmobiliaria)\n"
    if nombre:
        return f"🏢 Inmobiliaria: {nombre}\n"
    if p["fuente"] == "Idealista":
        return "🏢 Inmobiliaria: no viene en el email de Idealista, mirad el anuncio\n"
    return "🏢 Inmobiliaria: no indicada\n"


def formatear(p):
    urg = ("🚨🚨 URGENTE: ¡ESTE ES MUY BUENO! 🚨🚨\n"
           f"{p['m2']} m² céntrico por {p['precio']}€. ¡Llamad YA!\n\n") if es_urgente(p) else ""
    if posible_estafa(p):
        urg = ("⚠️⚠️ POSIBLE ESTAFA ⚠️⚠️\n"
               f"{p['precio'] / p['m2']:.1f} €/m², muy por debajo de mercado para la zona. "
               "No paguéis nada sin ver el piso en persona.\n\n")
    zona = "⭐ IMPORTANTE · CÉNTRICO (dentro M-30)\n" if es_centrico(p) else "🔸 No céntrico (fuera M-30)\n"
    return urg + zona + (f"🏠 {p['precio']}€ · {p['habs']} hab · {p['m2']} m²"
            f"{' · ' + str(p['banos']) + ' baños' if p.get('banos') else ''}\n"
            f"📍 {p['barrio']} ({p['distrito']}) · {round(p['precio'] / 3)}€/persona\n"
            f"{inmobiliaria(p)}"
            f"{fecha(p)}"
            f"{ubicacion(p)}"
            f"{ {'si': '🛋️ Amueblado', 'semi': '🛋️ Semi-amueblado', '?': '❓ Amueblado: no lo dice, preguntad'}.get(amueblado(p), '') }\n"
            f"{p['url']}")


# --------------------------------------------------------------- Telegram
def tg(method, **params):
    token = CONFIG["telegram"]["token"]
    r = requests.post(f"https://api.telegram.org/bot{token}/{method}", data=params, timeout=30)
    return r.json()


def avisar(texto, piso=None, silencioso=False):
    """Envía el mensaje (+ mapa). Devuelve [[chat, message_id], ...] para poder borrarlos luego."""
    enviados = []
    for chat in CONFIG["telegram"]["chat_ids"]:
        r = tg("sendMessage", chat_id=chat, text=texto, disable_web_page_preview="true",
               disable_notification=str(silencioso).lower())
        if r.get("ok"):
            enviados.append([chat, r["result"]["message_id"]])
        if r.get("ok") and piso and piso.get("lat") and piso.get("lon"):
            # mapa con chincheta debajo del mensaje (se puede abrir en Google Maps)
            r = tg("sendVenue", chat_id=chat, latitude=piso["lat"], longitude=piso["lon"],
                   title=f"{piso['precio']}€ · {piso['m2']} m² · {piso['habs']} hab",
                   address=f"{piso['barrio']} ({piso['distrito']})",
                   reply_to_message_id=r["result"]["message_id"],
                   disable_notification=str(silencioso).lower())
            if r.get("ok"):
                enviados.append([chat, r["result"]["message_id"]])
        if not r.get("ok"):
            log(f"ERROR Telegram ({chat}): {r.get('description')}")
    return enviados


# --------------------------------------------------------------- retirados
def sigue_publicado(url):
    """True/False, o None si no se puede saber (error de red, etc.)."""
    try:
        time.sleep(random.uniform(1, 2.5))
        r = S.get(url, timeout=30, allow_redirects=True)
    except Exception:
        return None
    if r.status_code in (404, 410):
        return False
    if r.status_code != 200:
        return None
    if "fotocasa" in url:
        return "propertyNotFound" not in r.url and "/d" in r.url
    return "/alquilar/" in r.url


def revisar_retirados(seen):
    cada = CONFIG["comprobar_retirados_cada_min"] * 60
    for pid, info in seen.items():
        if not info.get("msgs") or info.get("retirado") or "idealista" in info["url"]:
            continue
        if time.time() - info.get("comprobado", 0) < cada:
            continue
        info["comprobado"] = time.time()
        if sigue_publicado(info["url"]) is not False:
            continue
        info["retirado"] = datetime.now().isoformat(timespec="minutes")
        log(f"Retirado: {info['url']}")
        for chat, mid in info["msgs"]:
            if tg("deleteMessage", chat_id=chat, message_id=mid).get("ok"):
                continue
            # Telegram no deja a los bots borrar mensajes de más de 48 h: lo tachamos
            tg("editMessageText", chat_id=chat, message_id=mid, parse_mode="HTML",
               text=f"❌ RETIRADO ({info['precio']}€)\n<s>{html.escape(info['url'])}</s>")


def setup_telegram():
    """Busca los chats que han escrito al bot y los guarda en config.json."""
    r = tg("getUpdates")
    if not r.get("ok"):
        print("Token incorrecto:", r.get("description"))
        return
    chats = {}
    for u in r["result"]:
        m = u.get("message") or u.get("my_chat_member") or {}
        c = m.get("chat")
        if c:
            chats[c["id"]] = c.get("title") or c.get("first_name") or c.get("username")
    if not chats:
        print("No encuentro mensajes. Escribe algo al bot (o en el grupo donde esté) y repite.")
        return
    CONFIG["telegram"]["chat_ids"] = list(chats)
    SECRETS_FILE.write_text(json.dumps(CONFIG["telegram"], indent=2))
    print("Guardado. Chats:", chats)
    avisar("✅ Buscador de pisos conectado. Os avisaré aquí.")


# --------------------------------------------------------------- main
def recoger(seen, pages=1):
    todos, errores = [], []
    for slug in CONFIG["fotocasa_distritos"]:
        try:
            todos += fotocasa(slug, pages)
        except Exception as e:
            errores.append(f"fotocasa/{slug}: {e}")
    for slug in CONFIG["pisoscom_distritos"]:
        try:
            todos += pisoscom(slug, pages)
        except Exception as e:
            errores.append(f"pisos.com/{slug}: {e}")
    try:
        ide = idealista_emails(seen)
        if ide:
            log(f"Idealista (emails): {len(ide)} anuncios")
        todos += ide
    except Exception as e:
        errores.append(f"idealista/gmail: {e}")
    return todos, errores


def deduplicar(pisos):
    """Mismo piso publicado en varias webs -> uno solo. Ordena: urgentes y mejores primero."""
    unicos, firmas = [], set()
    for p in sorted(pisos, key=lambda p: (es_urgente(p), puntuar(p)), reverse=True):
        firma = (p["precio"], p["m2"], p["habs"], norm(p["barrio"])[:10])
        if firma not in firmas:
            firmas.add(firma)
            unicos.append(p)
    return unicos


def listar(chat_ids):
    """Comando /pisos del bot: manda los pisos que cumplen ahora mismo."""
    seen = json.loads(SEEN_FILE.read_text()) if SEEN_FILE.exists() else {}
    todos, _ = recoger(seen, 1)
    buenos = deduplicar([p for p in {p["id"]: p for p in todos}.values() if es_bueno(p)[0]])
    CONFIG["telegram"]["chat_ids"] = chat_ids
    if not buenos:
        avisar("🤷 Ahora mismo no hay ningún piso que cumpla los filtros.")
        return
    avisar(f"📋 Hay {len(buenos)} pisos que cumplen ahora mismo"
           f"{' (te enseño los 15 mejores)' if len(buenos) > 15 else ''}:")
    for p in buenos[:15]:
        avisar(formatear(p), silencioso=True)
        time.sleep(0.5)



def main():
    dry = "--dry-run" in sys.argv
    if "--setup-telegram" in sys.argv:
        setup_telegram()
        return
    if "--test" in sys.argv:
        print("OK" if avisar("✅ Prueba del buscador de pisos: ¡funciona!") else "FALLO, mira buscar_piso.log")
        return

    if "--listar" in sys.argv:
        listar(sys.argv[sys.argv.index("--listar") + 1].split(","))
        return

    if not dry and CONFIG.get("pausado"):
        log("En pausa (/seguir en el bot para reactivar)")
        return

    if not dry and not CONFIG["telegram"]["chat_ids"]:
        log("Falta configurar Telegram (python3 buscar_piso.py --setup-telegram); no hago nada")
        return

    seen = json.loads(SEEN_FILE.read_text()) if SEEN_FILE.exists() else {}
    first_run = not seen
    pages = 4 if first_run else 1

    todos, errores = recoger(seen, pages)
    for e in errores:
        log(f"AVISO {e}")

    nuevos = []
    for p in {p["id"]: p for p in todos}.values():
        ok, motivo = es_bueno(p)
        previo = seen.get(p["id"])
        # nuevo, o antes no cumplía y ahora sí (p.ej. has subido el precio desde el bot)
        if ok and (previo is None or (not previo["ok"] and not previo.get("msgs"))):
            nuevos.append(p)
        if previo is None or not previo["ok"]:
            seen[p["id"]] = {**(previo or {}), "visto": (previo or {}).get("visto") or datetime.now().isoformat(timespec="minutes"),
                             "ok": ok, "motivo": motivo, "precio": p["precio"], "url": p["url"]}

    unicos = deduplicar(nuevos)

    for p in unicos:
        if p["fuente"] == "pisos.com" and not p.get("lat"):
            coords_pisoscom(p)

    log(f"{len(todos)} anuncios leídos, {len(unicos)} nuevos que cumplen"
        f"{' (primera ejecución)' if first_run else ''}")
    for p in unicos:
        print("\n" + formatear(p) + f"\n   puntuación {puntuar(p)}")

    if dry:
        return

    if "--silencioso" in sys.argv:  # solo registrar lo que hay, sin avisar
        SEEN_FILE.write_text(json.dumps(seen, ensure_ascii=False, indent=1))
        log("Modo silencioso: registrados sin avisar")
        return

    if first_run:
        cabecera = (f"🔎 Buscador de pisos activado. Ahora mismo hay {len(unicos)} pisos que cumplen."
                    + (" Los mejores:" if unicos else " Te aviso cuando salga alguno nuevo."))
        avisar(cabecera)
        n = CONFIG["max_avisos_primera_vez"]
        unicos = [p for i, p in enumerate(unicos) if i < n or es_urgente(p)]
    for p in unicos:
        msgs = avisar(("🆕 " if not first_run else "") + formatear(p), p, silencioso=not es_centrico(p))
        seen[p["id"]]["msgs"] = msgs
        seen[p["id"]]["avisado"] = datetime.now().isoformat(timespec="minutes")
        time.sleep(1)

    revisar_retirados(seen)

    if not todos:
        log("Todas las fuentes han fallado; no guardo estado")
        return
    SEEN_FILE.write_text(json.dumps(seen, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
