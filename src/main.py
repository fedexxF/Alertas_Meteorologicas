import os
import io
import re
import json
import html
import hashlib
import urllib3
import requests
import numpy as np
from PIL import Image, ImageDraw
from datetime import datetime, timedelta
from shapely.geometry import Point, Polygon
from bs4 import BeautifulSoup

# --- CONFIGURACIÓN GLOBAL Y CONSTANTES ---
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# Visualización de zonas de radar
DIBUJAR_ANILLOS = True        # Superpone las 3 zonas y el centro de Varela sobre la imagen
ENVIAR_PREVIEW_RADAR = False   # Envía la imagen dibujada en cada corrida (cambiar a False tras verificar)

# Credenciales Bot 1: ALERTAS OFICIALES (SMN, SHN, ACP)
TOKEN_ALERTAS = os.environ.get('TELEGRAM_TOKEN_ALERTAS') or os.environ.get('TELEGRAM_TOKEN')
CHAT_ID_ALERTAS = os.environ.get('CHAT_ID_ALERTAS') or os.environ.get('CHAT_ID')

# Credenciales Bot 2: VIGILANCIA RADAR (Si no existen, usa el Bot 1 por defecto)
TOKEN_RADAR = os.environ.get('TELEGRAM_TOKEN_RADAR') or TOKEN_ALERTAS
CHAT_ID_RADAR = os.environ.get('CHAT_ID_RADAR') or CHAT_ID_ALERTAS

# Credenciales Gist (Puente SMN desde PC local/Android + Cartel ESP32)
GIST_ID = (os.environ.get('GIST_ID') or '').strip()
GH_TOKEN = (os.environ.get('GH_TOKEN') or '').strip()

URL_SMN_AREA_PUBLICA = 'https://www.smn.gob.ar/alertas_area?loc=766'
URL_ALERTA_CAP_RSS = 'https://ssl.smn.gob.ar/feeds/CAP/rss_alertaCAP_nuevo_2026.xml'
URL_ACP = 'https://ssl.smn.gob.ar/feeds/CAP/avisocortoplazo/rss_acpCAP.xml'
URL_SHN_XML = 'https://www.hidro.gob.ar/cap/CapRP_xml.asp'

EVENTOS_SMN = {
    37: "LLUVIAS",
    39: "VIENTOS",
    40: "NEVADAS",
    41: "TORMENTAS",
    42: "VIENTO ZONDA",
    45: "TEMPERATURAS EXTREMAS: CALOR",
    46: "TEMPERATURAS EXTREMAS: FRÍO",
    47: "GRANIZO",
    54: "NIEBLA",
}

RANGOS_TURNOS_SMN = {
    "early_morning": ("00:01", "06:00"),
    "morning": ("06:00", "11:59"),
    "afternoon": ("12:00", "18:00"),
    "night": ("18:00", "23:59"),
}

MAPA_NIVELES = {
    3: ("amarillo", "🟡", "Riesgo meteorológico leve"),
    4: ("naranja", "🟠", "Riesgo meteorológico moderado"),
    5: ("rojo", "🔴", "Riesgo meteorológico alto"),
}

# Fuentes alternativas de Radar Ezeiza (RMA2) sin bloqueo de Cloudflare
URL_RADAR_CLIMASUR = "https://www.climasurgba.com.ar/radar/ezeiza"
URL_RADAR_METEOGBA = "https://meteogba.com.ar/radar"

NOMBRE_LOCALIDAD = "Varela"
PUNTO_INTERES = Point(-58.27, -34.79)
AREA_INTERES = PUNTO_INTERES.buffer(0.054)  # Equivalente exacto a 6 km de radio

ARCHIVO_MEMORIA = "data/memoria_bot.txt"

# Sesión HTTP con cabecera de navegador estándar
sesion = requests.Session()
sesion.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept-Language": "es-AR,es;q=0.9,en;q=0.8"
})

# Sesión limpia estándar para Telegram
telegram_sesion = requests.Session()

# ==========================================
# MÓDULOS DE MEMORIA Y HELPERS
# ==========================================
def cargar_memoria():
    tiempo_actual = int(datetime.now().timestamp())
    if os.path.exists(ARCHIVO_MEMORIA):
        with open(ARCHIVO_MEMORIA, 'r') as f:
            lineas = f.read().splitlines()
        
        for linea in lineas:
            if linea.startswith("INIT_"):
                tiempo_init = int(linea.split("_")[1])
                if tiempo_actual - tiempo_init > 259200:
                    with open(ARCHIVO_MEMORIA, 'w') as f:
                        f.write(f"INIT_{tiempo_actual}\n")
                    return set([f"INIT_{tiempo_actual}"])
        
        if not any(l.startswith("INIT_") for l in lineas):
            with open(ARCHIVO_MEMORIA, 'a') as f:
                f.write(f"INIT_{tiempo_actual}\n")
            lineas.append(f"INIT_{tiempo_actual}")
        return set(lineas)
        
    os.makedirs(os.path.dirname(ARCHIVO_MEMORIA), exist_ok=True)
    with open(ARCHIVO_MEMORIA, 'w') as f:
        f.write(f"INIT_{tiempo_actual}\n")
    return set([f"INIT_{tiempo_actual}"])

def guardar_memoria(id_alerta, memoria_set):
    memoria_set.add(id_alerta)
    with open(ARCHIVO_MEMORIA, 'a') as f:
        f.write(f"{id_alerta}\n")

def obtener_estado_previo_smn(memoria_set):
    for linea in memoria_set:
        if linea.startswith("ESTADO_SMN_ACTUAL="):
            return linea.split("=", 1)[1].strip()
    return "DESCONOCIDO"

def actualizar_estado_smn(nuevo_estado, memoria_set):
    viejas = [l for l in memoria_set if l.startswith("ESTADO_SMN_ACTUAL=")]
    for v in viejas:
        memoria_set.discard(v)
    memoria_set.add(f"ESTADO_SMN_ACTUAL={nuevo_estado}")
    os.makedirs(os.path.dirname(ARCHIVO_MEMORIA), exist_ok=True)
    with open(ARCHIVO_MEMORIA, 'w') as f:
        for l in sorted(memoria_set):
            f.write(f"{l}\n")
        
def limpiar_cdata(texto):
    texto = re.sub(r'<!\[CDATA\[(.*?)\]\]>', r'\1', texto or "", flags=re.DOTALL)
    return html.unescape(texto).strip()

def tg_safe(texto):
    texto = re.sub(r'<[^>]+>', '', texto)
    return texto.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')

def parsear_fecha(fecha_iso, sumar_minuto=False, restar_horas=3):
    try:
        dt = datetime.strptime(limpiar_cdata(fecha_iso)[:19], "%Y-%m-%dT%H:%M:%S") - timedelta(hours=restar_horas)
        if sumar_minuto:
            dt += timedelta(minutes=1)
        dias = ["LUN", "MAR", "MIE", "JUE", "VIE", "SAB", "DOM"]
        return f"{dias[dt.weekday()]} {dt.strftime('%d/%m')}", dt.strftime('%H:%M')
    except Exception:
        return "N/A", "XX:XX"

def parsear_fecha_cap_smart(fecha_iso):
    """Los XML CAP del SMN publican las horas en UTC: siempre resta 3h para pasar a hora Argentina."""
    raw = limpiar_cdata(fecha_iso)
    if not raw:
        return "N/A", "XX:XX", ""
    try:
        dt = datetime.strptime(raw[:19], "%Y-%m-%dT%H:%M:%S") - timedelta(hours=3)
        dias = ["LUN", "MAR", "MIE", "JUE", "VIE", "SAB", "DOM"]
        return f"{dias[dt.weekday()]} {dt.strftime('%d/%m')}", dt.strftime('%H:%M'), dt.strftime("%Y-%m-%d")
    except Exception:
        return "N/A", "XX:XX", raw[:10]

def formatear_fecha_solo_dia(fecha_str):
    try:
        dt = datetime.strptime(fecha_str[:10], "%Y-%m-%d")
        dias = ["LUN", "MAR", "MIE", "JUE", "VIE", "SAB", "DOM"]
        return f"{dias[dt.weekday()]} {dt.strftime('%d/%m')}"
    except Exception:
        return fecha_str

def normalizar_evento_clave(nombre_ev):
    t = (nombre_ev or "").upper().strip()
    t = re.sub(r'[^A-Z0-9]+', '_', t).strip('_')
    if t.endswith('S') and len(t) > 5:
        t = t[:-1]
    return t or "ALERTA"

def hora_a_turno(hora_str):
    try:
        h = int(hora_str.split(":")[0])
        if h < 6:
            return "early_morning"
        if h < 12:
            return "morning"
        if h < 18:
            return "afternoon"
        return "night"
    except Exception:
        return "all"

def obtener_link(item_xml):
    match = re.search(r'<link[^>]*href=["\'](.*?)["\']', item_xml, re.I) or re.search(r'<link>\s*(.*?)\s*</link>', item_xml, re.I | re.DOTALL)
    return match.group(1).strip() if match else None

def extraer_tag(xml_txt, tag):
    m = re.search(rf'<{tag}[^>]*>(.*?)</{tag}>', xml_txt, re.I | re.DOTALL)
    return limpiar_cdata(m.group(1)) if m else ""

def detectar_nivel_cap(texto_busqueda):
    t = (texto_busqueda or "").lower()
    if "rojo" in t or "extreme" in t or "nivel 5" in t or "alerta roja" in t:
        return 5
    if "naranja" in t or "severe" in t or "nivel 4" in t or "alerta naranja" in t:
        return 4
    if "amarillo" in t or "moderate" in t or "nivel 3" in t or "alerta amarilla" in t:
        return 3
    return 1

# ==========================================
# MÓDULOS DE TELEGRAM Y GIST
# ==========================================
def enviar_mensaje(mensaje, tipo="alerta"):
    token = TOKEN_ALERTAS if tipo == "alerta" else TOKEN_RADAR
    chat_id = CHAT_ID_ALERTAS if tipo == "alerta" else CHAT_ID_RADAR
    if not token or not chat_id:
        print(f"⚠️ Faltan credenciales de Telegram para tipo='{tipo}'")
        return
    
    try:
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        res = telegram_sesion.post(url, data={'chat_id': chat_id, 'text': mensaje, 'parse_mode': 'HTML'}, timeout=10)
        if res.status_code != 200:
            texto_plano = re.sub(r'<[^>]+>', '', mensaje) 
            telegram_sesion.post(url, data={'chat_id': chat_id, 'text': texto_plano}, timeout=10)
    except Exception as e:
        print(f"Error Telegram MSG ({tipo}): {e}")

def enviar_foto(caption, photo_url=None, img_bytes=None, tipo="alerta"):
    token = TOKEN_ALERTAS if tipo == "alerta" else TOKEN_RADAR
    chat_id = CHAT_ID_ALERTAS if tipo == "alerta" else CHAT_ID_RADAR
    if not token or not chat_id: return
    
    try:
        url = f"https://api.telegram.org/bot{token}/sendPhoto"
        
        if not img_bytes and photo_url:
            try:
                r_img = sesion.get(photo_url, timeout=20)
                if r_img.status_code == 200 and 'image' in r_img.headers.get('content-type', '').lower():
                    img_bytes = r_img.content
            except Exception:
                pass
                
        if img_bytes:
            ext = "png" if img_bytes[:8] == b'\x89PNG\r\n\x1a\n' else "webp"
            mime = f"image/{ext}"
            files = {'photo': (f'radar.{ext}', img_bytes, mime)}
            data = {'chat_id': chat_id, 'caption': caption, 'parse_mode': 'HTML'}
            res = telegram_sesion.post(url, data=data, files=files, timeout=30)
        elif photo_url:
            data = {'chat_id': chat_id, 'caption': caption, 'photo': photo_url, 'parse_mode': 'HTML'}
            res = telegram_sesion.post(url, data=data, timeout=15)
        else:
            return
            
        if res.status_code != 200:
            data['caption'] = re.sub(r'<[^>]+>', '', caption)
            data.pop('parse_mode', None)
            if img_bytes:
                ext = "png" if img_bytes[:8] == b'\x89PNG\r\n\x1a\n' else "webp"
                telegram_sesion.post(url, data=data, files={'photo': (f'radar.{ext}', img_bytes, f'image/{ext}')}, timeout=30)
            else:
                telegram_sesion.post(url, data=data, timeout=15)
    except Exception as e:
        print(f"Error Telegram FOTO ({tipo}): {e}")

def actualizar_cartel(color, texto):
    if not GH_TOKEN or not GIST_ID:
        return
    url = f"https://api.github.com/gists/{GIST_ID}"
    headers = {
        "Authorization": f"token {GH_TOKEN}",
        "Accept": "application/vnd.github.v3+json"
    }
    texto_limpio = texto.replace('\n', '  ').strip()
    data = {"files": {"estado.txt": {"content": f"{color}|{texto_limpio}"}}}
    try:
        sesion.patch(url, headers=headers, json=data, timeout=10)
    except Exception as e:
        print(f"Error actualizando Gist: {e}")

# ==========================================
# RECOLECCIÓN DE RADAR (CLIMASURGBA + METEOGBA)
# ==========================================
def obtener_desde_climasurgba():
    try:
        print("Consultando fuente principal: ClimaSurGBA...")
        res = sesion.get(URL_RADAR_CLIMASUR, headers={"Referer": "https://www.climasurgba.com.ar/"}, timeout=15)
        if res.status_code != 200:
            print(f"⚠️ ClimaSurGBA devolvió status {res.status_code}")
            return None, None

        soup = BeautifulSoup(res.text, 'html.parser')
        candidatos = []

        for img in soup.find_all('img'):
            src = img.get('src', '')
            if 'ezeiza-' in src and src.endswith('.png'):
                candidatos.append(src)

        if not candidatos:
            candidatos = re.findall(r'["\']([^"\']*ezeiza-\d{8}-\d{6}\.png)["\']', res.text)

        if not candidatos:
            print("⚠️ No se encontraron URLs de Ezeiza en ClimaSurGBA.")
            return None, None

        ultima_rel = sorted(set(candidatos), reverse=True)[0]
        if ultima_rel.startswith('http'):
            url_img = ultima_rel
        elif ultima_rel.startswith('/'):
            url_img = f"https://www.climasurgba.com.ar{ultima_rel}"
        else:
            url_img = f"https://www.climasurgba.com.ar/radar/{ultima_rel.lstrip('/')}"

        r_img = sesion.get(url_img, headers={"Referer": URL_RADAR_CLIMASUR}, timeout=20)
        if r_img.status_code == 200 and 'image' in r_img.headers.get('content-type', '').lower() and len(r_img.content) > 5000:
            print(f"✅ Imagen PNG descargada desde ClimaSurGBA: {url_img}")
            return url_img, r_img.content

        print(f"⚠️ ClimaSurGBA falló al bajar la imagen (Status: {r_img.status_code})")
        return None, None
    except Exception as e:
        print(f"⚠️ Error consultando ClimaSurGBA: {e}")
        return None, None

def obtener_desde_meteogba():
    try:
        print("Consultando respaldo: MeteoGBA...")
        headers_mgba = {"Referer": "https://meteogba.com.ar/radar"}
        res = sesion.get(URL_RADAR_METEOGBA, headers=headers_mgba, timeout=15)
        if res.status_code != 200:
            print(f"⚠️ MeteoGBA devolvió status {res.status_code}")
            return None, None

        texto_busqueda = res.text
        try:
            res_lista = sesion.get("https://meteogba.com.ar/radares", headers=headers_mgba, timeout=10)
            if res_lista.status_code == 200:
                texto_busqueda += "\n" + res_lista.text
        except Exception:
            pass

        archivos = re.findall(r'(rma2_\d{8}_\d{6}\.(?:webp|png|jpg))', texto_busqueda, re.I)
        if not archivos:
            print("⚠️ No se encontraron archivos rma2_ en MeteoGBA.")
            return None, None

        ultimo_archivo = sorted(set(archivos), reverse=True)[0]
        rutas_posibles = [
            f"https://meteogba.com.ar/radar/{ultimo_archivo}",
            f"https://meteogba.com.ar/{ultimo_archivo}",
            f"https://meteogba.com.ar/imagenes/{ultimo_archivo}"
        ]

        for url_img in rutas_posibles:
            r_img = sesion.get(url_img, headers=headers_mgba, timeout=20)
            if r_img.status_code == 200 and 'image' in r_img.headers.get('content-type', '').lower() and len(r_img.content) > 5000:
                print(f"✅ Imagen descargada desde MeteoGBA: {url_img}")
                return url_img, r_img.content

        print("⚠️ Ninguna ruta de imagen en MeteoGBA devolvió datos válidos.")
        return None, None
    except Exception as e:
        print(f"⚠️ Error consultando MeteoGBA: {e}")
        return None, None

def obtener_radar_disponible():
    url_img, img_bytes = obtener_desde_climasurgba()
    if img_bytes:
        return url_img, img_bytes
    return obtener_desde_meteogba()

# ==========================================
# DIBUJO DE MÁSCARAS Y PROCESAMIENTO RADAR
# ==========================================
def obtener_borde_mascara(mask, grosor=3):
    interior = mask.copy()
    for _ in range(grosor):
        eroded = np.zeros_like(interior)
        eroded[1:-1, 1:-1] = (
            interior[:-2, 1:-1] & interior[2:, 1:-1] &
            interior[1:-1, :-2] & interior[1:-1, 2:]
        )
        interior = eroded
    return mask & ~interior

def dibujar_zonas_radar(img_base, centro_x, centro_y, anillo_25, anillo_60, anillo_100):
    base_rgba = img_base.convert("RGBA")
    overlay = np.zeros((base_rgba.height, base_rgba.width, 4), dtype=np.uint8)

    zonas = [
        (anillo_100, (255, 220, 0)),   # 60-100 km: Amarillo
        (anillo_60,  (0, 190, 255)),   # 25-60 km: Celeste
        (anillo_25,  (230, 0, 255)),   # 0-25 km: Magenta
    ]

    for mask, (r, g, b) in zonas:
        overlay[mask] = [r, g, b, 32]
        borde = obtener_borde_mascara(mask, grosor=3)
        overlay[borde] = [r, g, b, 240]

    combinada = Image.alpha_composite(base_rgba, Image.fromarray(overlay, mode="RGBA"))
    draw = ImageDraw.Draw(combinada)

    # Cruz central en Florencio Varela (centro_x, centro_y)
    largo = 14
    draw.line([(centro_x - largo, centro_y), (centro_x + largo, centro_y)], fill=(255, 50, 50, 255), width=3)
    draw.line([(centro_x, centro_y - largo), (centro_x, centro_y + largo)], fill=(255, 50, 50, 255), width=3)
    draw.ellipse([(centro_x - 4, centro_y - 4), (centro_x + 4, centro_y + 4)], fill=(255, 255, 255, 255), outline=(255, 0, 0, 255), width=2)

    salida = io.BytesIO()
    combinada.convert("RGB").save(salida, format="PNG")
    return salida.getvalue()

def intercepta_varela(xml_raw):
    poly_matches = re.findall(r'<[^>]*polygon[^>]*>(.*?)</[^>]*polygon>', xml_raw, re.I | re.DOTALL)
    for poly_str in poly_matches:
        valores = limpiar_cdata(poly_str).replace(',', ' ').split()
        coords = []
        for j in range(0, len(valores)-1, 2):
            try: coords.append((float(valores[j+1]), float(valores[j])))
            except ValueError: pass
        if len(coords) >= 3 and Polygon(coords).intersects(AREA_INTERES):
            return True
    return NOMBRE_LOCALIDAD.lower() in xml_raw.lower()

def procesar_radar(memoria, url_imagen_radar, img_bytes):
    if not img_bytes:
        print("⚠️ Sin imagen de radar disponible para analizar en este ciclo.")
        return
    
    fecha_actual = datetime.now() - timedelta(hours=3)
    bloque_30 = "00" if fecha_actual.minute < 30 else "30"
    base_id = f"ECOS_{fecha_actual.strftime('%Y-%m-%d_%H')}_{bloque_30}"
    
    id_25, id_60, id_100 = f"{base_id}_25", f"{base_id}_60", f"{base_id}_100"
    
    try:
        img = Image.open(io.BytesIO(img_bytes)).convert('RGB')
        arr = np.array(img)
        alto, ancho, _ = arr.shape
        print(f"Analizando matriz de radar ({ancho}x{alto} px) | Bloque memoria: {base_id}")
        
        # Escala proporcional respecto a la imagen estándar SMN (1341x1336)
        escala_x = ancho / 1341.0
        escala_y = alto / 1336.0
        centro_x = (ancho // 2) - int(round(65 * escala_x))
        centro_y = (alto // 2) + int(round(45 * escala_y))
        radio_max = min(alto // 2, ancho // 2) * 0.95
        
        r_100, r_60, r_25 = radio_max * (100 / 240), radio_max * (60 / 240), radio_max * (25 / 240)
        
        Y, X = np.ogrid[:alto, :ancho]
        dist_sq = (X - centro_x)**2 + (Y - centro_y)**2
        
        # Recta oriental compartida por ambos semi-anillos: une las puntas del celeste con el amarillo
        # y abarca solo la mitad occidental del Río de la Plata (sin Uruguay)
        F_PEND_ESTE, F_OFF_ESTE = 0.65, 0.46
        mask_corte_este = X <= (centro_x + r_100 * F_OFF_ESTE + (Y - centro_y) * F_PEND_ESTE)
        mask_techo_norte = Y >= (centro_y - r_100 * 0.90)
        
        anillo_25 = (dist_sq <= r_25**2)
        anillo_60 = (dist_sq > r_25**2) & (dist_sq <= r_60**2) & mask_corte_este
        anillo_100 = (dist_sq > r_60**2) & (dist_sq <= r_100**2) & mask_corte_este & mask_techo_norte
        
        # Detección sobre la imagen original sin dibujar
        r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
        es_35dbz = (r > 180) & (g < 160)
        
        px_25 = int(np.sum(es_35dbz & anillo_25))
        px_60 = int(np.sum(es_35dbz & anillo_60))
        px_100 = int(np.sum(es_35dbz & anillo_100))
        print(f"DEBUG PÍXELES -> 0-25km: {px_25} | 25-60km (recortado): {px_60} | 60-100km (recortado): {px_100}")
        
        img_salida = dibujar_zonas_radar(img, centro_x, centro_y, anillo_25, anillo_60, anillo_100) if DIBUJAR_ANILLOS else img_bytes
        
        mensajes = []
        if px_25 > 30 and id_25 not in memoria:
            mensajes.append("🟣 <b>¡ALERTA CERCANA! ECOS EN ZONA NÚCLEO (de <b>*Florencio Varela*</b>)</b> 🟣\nSe detectan celdas fuertes (>35 dBZ) a menos de <b>25 km</b>.\n<i>(Silenciado x 30m)</i>")
            guardar_memoria(id_25, memoria)
            actualizar_cartel("VIOLETA", "¡PELIGRO EXTREMO! ECOS EN ZONA NÚCLEO A MENOS DE 25 KM.")
            
        if px_60 > 30 and id_60 not in memoria:
            mensajes.append("🚨 <b>¡PELIGRO! ECOS FUERTES/SEVEROS CERCA</b> 🚨\nSe detectan celdas fuertes (>35 dBZ) en el anillo de <b>25 a 60 km</b> de <b>*Florencio Varela*</b>.\n<i>(Silenciado x 30m)</i>")
            guardar_memoria(id_60, memoria)
            actualizar_cartel("AZUL", "ATENCION: ECOS FUERTES CERCA (25 a 60 km).")
            
        if px_100 > 30 and id_100 not in memoria:
            mensajes.append("🟡 <b>AVISO: ECOS EN APROXIMACIÓN</b> 🟡\nSe detectan celdas fuertes (>35 dBZ) en el anillo de <b>60 a 100 km</b> de <b>*Florencio Varela*</b>.\n<i>(Silenciado x 30m)</i>")
            guardar_memoria(id_100, memoria)
            actualizar_cartel("CELESTE", "AVISO RADAR: Ecos detectados en aproximación (60 a 100 km).")
            
        if mensajes:
            for m in mensajes: enviar_mensaje(m, tipo="radar")
            enviar_foto(caption="📡 Radar del momento", photo_url=url_imagen_radar, img_bytes=img_salida, tipo="radar")
        elif ENVIAR_PREVIEW_RADAR:
            caption_debug = (
                f"🧭 <b>Vista de calibración (Florencio Varela)</b>\n"
                f"🟣 0–25 km: <code>{px_25} px</code>\n"
                f"🔵 25–60 km: <code>{px_60} px</code>\n"
                f"🟡 60–100 km: <code>{px_100} px</code>"
            )
            enviar_foto(caption=caption_debug, photo_url=url_imagen_radar, img_bytes=img_salida, tipo="radar")
            
    except Exception as e:
        print(f"Error procesando matriz de radar: {e}")
        err_id = f"ERR_RADAR_{hashlib.md5(str(e).encode()).hexdigest()[:8]}"
        if err_id not in memoria:
            enviar_mensaje(f"⚠️ <b>ALERTA DE SISTEMA:</b> Fallo escaneando Radar. Error: <code>{tg_safe(str(e))}</code>", tipo="radar")
            guardar_memoria(err_id, memoria)

def procesar_cap(memoria, url_radar, img_bytes):
    if not GIST_ID or not GH_TOKEN:
        print("⚠️ Faltan GIST_ID o GH_TOKEN para leer el puente SMN.")
        return False

    try:
        url_gist = f"https://api.github.com/gists/{GIST_ID}"
        headers_gh = {
            "Authorization": f"token {GH_TOKEN}",
            "Accept": "application/vnd.github.v3+json",
        }
        res = sesion.get(url_gist, headers=headers_gh, timeout=15)
        if res.status_code != 200:
            print(f"⚠️ No se pudo leer el Gist SMN (Status {res.status_code}).")
            return False

        archivos = res.json().get("files", {})
        if "smn_766.json" not in archivos:
            print("⚠️ El archivo smn_766.json aún no existe en el Gist (ejecutá puente_smn.py en tu PC/Android).")
            return False

        contenido = archivos["smn_766.json"].get("content", "")
        data = json.loads(contenido)
        if "warnings" not in data:
            print("⚠️ smn_766.json todavía no tiene datos cargados.")
            return False

        updated = data.get("updated", "")
        print(f"✅ Alertas SMN área 766 leídas desde Gist (updated: {updated}).")
        # El campo 'updated' del SMN ya viene en hora local Argentina (ART)
        dt_emis = parsear_fecha(updated, restar_horas=0)
        warnings = data.get("warnings", [])
        reports = data.get("reports", [])

        # Mapa de descripciones oficiales: (event_id, level) -> description
        descripciones = {}
        for rep in reports:
            ev_id = rep.get("event_id")
            for lv in rep.get("levels", []):
                descripciones[(ev_id, lv.get("level"))] = lv.get("description", "")

        hay_alerta = False
        nivel_max_global = 1
        resumen_cartel = ""

        for dia_info in warnings:
            fecha_dia = dia_info.get("date", "")
            dia_legible = formatear_fecha_solo_dia(fecha_dia)

            for ev in dia_info.get("events", []):
                ev_id = ev.get("id")
                ev_max = ev.get("max_level") or 1
                if ev_max not in MAPA_NIVELES:
                    continue

                hay_alerta = True
                nivel_txt, emoji, riesgo = MAPA_NIVELES[ev_max]
                nombre_ev = EVENTOS_SMN.get(ev_id, f"FENÓMENO ({ev_id})")

                levels_dict = ev.get("levels", {})
                orden_turnos = ("early_morning", "morning", "afternoon", "night")
                activos_bool = [(levels_dict.get(k) or 1) >= 3 for k in orden_turnos]
                turnos_activos = [k for k, activo in zip(orden_turnos, activos_bool) if activo]

                bloques = []
                i = 0
                while i < len(orden_turnos):
                    if activos_bool[i]:
                        inicio = RANGOS_TURNOS_SMN[orden_turnos[i]][0]
                        while i + 1 < len(orden_turnos) and activos_bool[i + 1]:
                            i += 1
                        fin = RANGOS_TURNOS_SMN[orden_turnos[i]][1]
                        bloques.append((inicio, fin))
                    i += 1

                if not bloques:
                    bloques = [("00:01", "23:59")]

                if len(bloques) == 1:
                    h_ini, h_fin = bloques[0]
                    ventana_txt = f"desde <b>{tg_safe(dia_legible)} {h_ini}hs</b> hasta <b>{tg_safe(dia_legible)} {h_fin} hs</b>"
                    franjas_resumen = f"{h_ini}-{h_fin}hs"
                    clave_franjas = f"{h_ini}_{h_fin}"
                else:
                    partes = [f"de <b>{h_ini} a {h_fin} hs</b>" for h_ini, h_fin in bloques]
                    if len(partes) == 2:
                        franjas_html = f"{partes[0]} y {partes[1]}"
                    else:
                        franjas_html = ", ".join(partes[:-1]) + f" y {partes[-1]}"
                    ventana_txt = f"para el <b>{tg_safe(dia_legible)}</b> {franjas_html}"
                    franjas_resumen = " / ".join([f"{h_ini}-{h_fin}hs" for h_ini, h_fin in bloques])
                    clave_franjas = "_".join([f"{h_ini}-{h_fin}" for h_ini, h_fin in bloques])

                if ev_max > nivel_max_global:
                    nivel_max_global = ev_max
                    resumen_cartel = f"ALERTA NIVEL {nivel_txt.upper()} POR {nombre_ev} ({dia_legible} {franjas_resumen})."

                ev_norm = normalizar_evento_clave(nombre_ev)
                emis_key = re.sub(r'[^0-9]', '', updated)[:12]
                clave_alerta = f"SMN766_{fecha_dia}_{ev_id}_L{ev_max}_{updated}"
                clave_compartida = f"ALERTA_ACTIVA_{emis_key}_{fecha_dia}_{clave_franjas}_{ev_norm}_{nivel_txt.upper()}"
                claves_turnos = [
                    f"ALERTA_TURNO_{emis_key}_{fecha_dia}_{t}_{ev_norm}_{nivel_txt.upper()}"
                    for t in turnos_activos
                ]

                if clave_alerta in memoria or clave_compartida in memoria:
                    print(f"ℹ️ [GIST] Omitida por memoria: {clave_compartida}")
                    continue

                guardar_memoria(clave_alerta, memoria)
                guardar_memoria(clave_compartida, memoria)
                for ct in claves_turnos:
                    guardar_memoria(ct, memoria)

                desc_oficial = descripciones.get((ev_id, ev_max), "").strip()

                msg = (
                    f"⚠️ El SMN actualizó su sistema a las {dt_emis[1]} hs.\n\n"
                    f"‼️⚠️ Alerta por \"{tg_safe(nombre_ev)}\" {ventana_txt} - nivel <b>{nivel_txt}</b> para <b>*Florencio Varela*</b>.\n\n"
                    f"{tg_safe(desc_oficial)}\n\n"
                    f"{emoji} <i>{riesgo}</i>\n\n"
                    f"🔗 <b>ID:</b> <code>SMN-766-{fecha_dia}-EV{ev_id}-L{ev_max}</code>   URL: {URL_SMN_AREA_PUBLICA}"
                )

                enviar_mensaje(msg, tipo="alerta")
                if img_bytes or url_radar:
                    enviar_foto("📡 Radar del momento", photo_url=url_radar, img_bytes=img_bytes, tipo="alerta")

        id_update = f"SAT_UPDATE_{hashlib.md5(updated.encode()).hexdigest()}"
        if id_update not in memoria:
            estado_previo = obtener_estado_previo_smn(memoria)
            if hay_alerta and nivel_max_global in MAPA_NIVELES:
                nivel_top = MAPA_NIVELES[nivel_max_global][0].upper()
                actualizar_cartel(nivel_top, resumen_cartel)
                actualizar_estado_smn("ALERTA", memoria)
            else:
                if estado_previo == "ALERTA":
                    msg_cese = (
                        f"🟢 <b>CESE DE ALERTA</b> — El SMN actualizó su sistema a las {dt_emis[1]} hs.\n\n"
                        f"Ya no hay alertas meteorológicas vigentes para <b>*Florencio Varela*</b>.\n\n"
                        f"✅ <i>Condiciones normales / nivel verde.</i>\n\n"
                        f"🔗 URL: {URL_SMN_AREA_PUBLICA}"
                    )
                    enviar_mensaje(msg_cese, tipo="alerta")
                actualizar_cartel("VERDE", "Clima tranquilo. Sin alertas vigentes.")
                actualizar_estado_smn("VERDE", memoria)
            guardar_memoria(id_update, memoria)

        return True

    except Exception as e:
        print(f"Error en procesar_cap: {e}")
        return False

def procesar_cap_rss(memoria, url_radar, img_bytes):
    """Fuente de respaldo (RSS CAP 2026) que solo corre si el Gist no está disponible."""
    try:
        headers_anticache = {
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0",
        }
        res = sesion.get(URL_ALERTA_CAP_RSS, headers=headers_anticache, timeout=15)
        if res.status_code != 200:
            print(f"⚠️ RSS Alertas CAP devolvió status {res.status_code}.")
            return

        res.encoding = 'utf-8'
        items = re.findall(r'<item>(.*?)</item>', res.text, re.DOTALL | re.I)
        if not items:
            print("ℹ️ RSS Alertas CAP operativo pero sin items activos.")
            return

        print(f"✅ RSS Alertas CAP consultado ({len(items)} items).")
        for item in items:
            url_xml = obtener_link(item)
            if not url_xml:
                continue

            id_xml = url_xml.split('/')[-1]
            if f"CAPRSS_SI_{id_xml}" in memoria or f"CAPRSS_NO_{id_xml}" in memoria:
                continue

            titulo_item = limpiar_cdata(extraer_tag(item, "title"))
            try:
                r_xml = sesion.get(url_xml, headers=headers_anticache, timeout=15)
                if r_xml.status_code != 200:
                    print(f"ℹ️ [RSS] No se pudo descargar {id_xml} (Status {r_xml.status_code}).")
                    continue
                r_xml.encoding = 'utf-8'
                xml_raw = re.sub(r'<(/?)[a-zA-Z0-9_]+:([a-zA-Z0-9_]+)', r'<\1\2', r_xml.text)
            except Exception as e:
                print(f"ℹ️ [RSS] Error descargando {id_xml}: {e}")
                continue

            if not intercepta_varela(xml_raw):
                guardar_memoria(f"CAPRSS_NO_{id_xml}", memoria)
                continue

            info_txt = extraer_tag(xml_raw, "info") or xml_raw
            sent_raw = extraer_tag(xml_raw, "sent")
            onset_raw = extraer_tag(info_txt, "onset") or extraer_tag(info_txt, "effective")
            expires_raw = extraer_tag(info_txt, "expires")

            _, hora_emis, _ = parsear_fecha_cap_smart(sent_raw)
            dia_ini, hora_ini, fecha_ini_iso = parsear_fecha_cap_smart(onset_raw)
            dia_fin, hora_fin, _ = parsear_fecha_cap_smart(expires_raw)

            nombre_ev = (extraer_tag(info_txt, "event") or titulo_item or "ALERTA METEOROLÓGICA").upper()
            desc_oficial = extraer_tag(info_txt, "description")
            desc_oficial = re.sub(r'<br\s*/?>', '\n', desc_oficial, flags=re.I)
            headline = extraer_tag(info_txt, "headline")
            severity = extraer_tag(info_txt, "severity")

            nivel_num = detectar_nivel_cap(f"{titulo_item} {headline} {severity} {desc_oficial}")
            if nivel_num not in MAPA_NIVELES:
                print(f"ℹ️ [RSS] Descartada por nivel no reconocido ({id_xml}): severity='{severity}'")
                guardar_memoria(f"CAPRSS_NO_{id_xml}", memoria)
                continue

            nivel_txt, emoji, riesgo = MAPA_NIVELES[nivel_num]
            identifier = extraer_tag(xml_raw, "identifier") or id_xml.replace(".xml", "")

            ev_norm = normalizar_evento_clave(nombre_ev)
            turno_ini = hora_a_turno(hora_ini)
            emis_key = f"{fecha_ini_iso.replace('-', '')}{hora_emis.replace(':', '')}"
            clave_turno = f"ALERTA_TURNO_{emis_key}_{fecha_ini_iso}_{turno_ini}_{ev_norm}_{nivel_txt.upper()}"
            clave_compartida = f"ALERTA_ACTIVA_{emis_key}_{fecha_ini_iso}_{hora_ini}_{hora_fin}_{ev_norm}_{nivel_txt.upper()}"
            guardar_memoria(f"CAPRSS_SI_{id_xml}", memoria)

            if clave_compartida in memoria or clave_turno in memoria:
                print(f"ℹ️ [RSS] Omitida por memoria: {clave_turno}")
                continue

            guardar_memoria(clave_compartida, memoria)
            guardar_memoria(clave_turno, memoria)
            ventana_txt = f"desde <b>{tg_safe(dia_ini)} {hora_ini}hs</b> hasta <b>{tg_safe(dia_fin)} {hora_fin} hs</b>"

            msg = (
                f"⚠️ El SMN actualizó su sistema a las {hora_emis} hs.\n\n"
                f"‼️⚠️ Alerta por \"{tg_safe(nombre_ev)}\" {ventana_txt} - nivel <b>{nivel_txt}</b> para <b>*Florencio Varela*</b>.\n\n"
                f"{tg_safe(desc_oficial)}\n\n"
                f"{emoji} <i>{riesgo}</i>\n\n"
                f"🔗 <b>ID:</b> <code>{tg_safe(identifier)}</code>   URL: {url_xml}"
            )

            enviar_mensaje(msg, tipo="alerta")
            actualizar_cartel(nivel_txt.upper(), f"ALERTA NIVEL {nivel_txt.upper()} POR {nombre_ev} ({dia_ini} {hora_ini}-{hora_fin}hs).")
            if img_bytes or url_radar:
                enviar_foto("📡 Radar del momento", photo_url=url_radar, img_bytes=img_bytes, tipo="alerta")

    except Exception as e:
        print(f"Error en procesar_cap_rss: {e}")

def procesar_acp(memoria, url_radar, img_bytes):
    try:
        headers_anticache = {"Cache-Control": "no-cache, no-store, must-revalidate", "Pragma": "no-cache", "Expires": "0"}
        res = sesion.get(URL_ACP, headers=headers_anticache, timeout=10)
        if res.status_code != 200: return
            
        items = re.findall(r'<item>(.*?)</item>', res.text, re.DOTALL | re.I)
        for item in items:
            url_xml = obtener_link(item)
            if not url_xml: continue
                
            id_xml = url_xml.split('/')[-1]
            if f"ACP_SI_{id_xml}" in memoria or id_xml in memoria: continue
            if f"ACP_NO_{id_xml}" in memoria: continue
            
            titulo_match = re.search(r'<title>(.*?)</title>', item, re.I | re.DOTALL)
            fenomeno_full = limpiar_cdata(titulo_match.group(1)) if titulo_match else "TORMENTAS FUERTES"
            
            try:
                xml_raw = sesion.get(url_xml, headers=headers_anticache, timeout=15).text
                xml_raw = re.sub(r'<(/?)[a-zA-Z0-9_]+:([a-zA-Z0-9_]+)', r'<\1\2', xml_raw)
            except Exception:
                continue
            
            if intercepta_varela(xml_raw):
                guardar_memoria(f"ACP_SI_{id_xml}", memoria)
                info = re.search(r'<info[^>]*>(.*?)</info>', xml_raw, re.DOTALL | re.I)
                info_txt = info.group(1) if info else xml_raw
                
                area_match = re.search(r'<areaDesc[^>]*>(.*?)</areaDesc>', info_txt, re.I)
                if not area_match:
                    area_match = re.search(r'<description[^>]*>(.*?)</description>', info_txt, re.I)
                
                zonas_raw = limpiar_cdata(area_match.group(1)) if area_match else "Ver detalle en SMN"
                zonas_raw = re.sub(r'(?i)Afectando parcialmente los siguientes [^:]+:\s*', '', zonas_raw).strip()
                zonas_raw = zonas_raw.title()
                
                dt_fin = parsear_fecha((re.search(r'<expires[^>]*>(.*?)</expires>', info_txt, re.I) or type('obj', (object,), {'group': lambda x: None})).group(1))
                
                evento_safe = tg_safe(fenomeno_full.upper())
                zonas_safe = tg_safe(zonas_raw)
                zonas_formateadas = re.sub(r'(?i)(florencio varela)', r'<b>*\1*</b>', zonas_safe)
                
                msg = (f"‼️ <b>*Aviso a corto plazo del SMN por {evento_safe}.* Que afecta a *Florencio Varela*</b>\n\n"
                       f"📍 Zonas:\n"
                       f"{zonas_formateadas}\n\n"
                       f"⏳ Validez hasta las {dt_fin[1]}hs del {dt_fin[0]}.")
                
                enviar_mensaje(msg, tipo="alerta")
                actualizar_cartel("NARANJA", f"AVISO A CORTO PLAZO: {evento_safe}. Válido hasta {dt_fin[1]}hs.")
                
                if img_bytes or url_radar:
                    enviar_foto("📡 Radar (ACP)", photo_url=url_radar, img_bytes=img_bytes, tipo="alerta")
            else:
                guardar_memoria(f"ACP_NO_{id_xml}", memoria)
                
    except Exception as e:
        print(f"Error en procesar_acp: {e}")

def procesar_shn(memoria):
    try:
        tiempo_actual = int(datetime.now().timestamp())
        try:
            res = sesion.get(f"{URL_SHN_XML}?nocache={tiempo_actual}", timeout=10)
        except Exception:
            res = sesion.get(f"{URL_SHN_XML.replace('https://', 'http://')}?nocache={tiempo_actual}", timeout=10)
        
        if res.status_code != 200: return
        
        res.encoding = 'utf-8'
        xml_raw = re.sub(r'<(/?)[a-zA-Z0-9_]+:([a-zA-Z0-9_]+)', r'<\1\2', res.text)
        alertas = re.findall(r'<alert[^>]*>(.*?)</alert>', xml_raw, re.DOTALL | re.I)
        if not alertas and "<description" in xml_raw.lower(): alertas = [xml_raw]
            
        for alerta in alertas:
            desc = limpiar_cdata((re.search(r'<description[^>]*>(.*?)</description>', alerta, re.I | re.DOTALL) or type('obj', (object,), {'group': lambda x: ""})).group(1))
            if len(desc) < 5: continue
            
            id_alerta = limpiar_cdata((re.search(r'<identifier[^>]*>(.*?)</identifier>', alerta, re.I | re.DOTALL) or type('obj', (object,), {'group': lambda x: "SHN_"+hashlib.md5(desc.encode()).hexdigest()[:12]})).group(1))
            if id_alerta in memoria: continue
            
            head = limpiar_cdata((re.search(r'<headline[^>]*>(.*?)</headline>', alerta, re.I | re.DOTALL) or type('obj', (object,), {'group': lambda x: "Aviso Hidrológico"})).group(1))
            
            desc_texto = re.sub(r'<br\s*/?>', '\n', desc, flags=re.I)
            desc_texto = tg_safe(desc_texto).replace('&nbsp;', ' ')
            desc_texto = '\n\n'.join([linea.string.strip() if hasattr(linea, 'string') else linea.strip() for linea in desc_texto.split('\n') if linea.strip()])
            
            enviar_mensaje(f"⚠️ <b>Aviso de crecida del SHN</b>\n\n‼️ <b>{tg_safe(head.upper())}</b>\n\n{desc_texto}", tipo="alerta")
            guardar_memoria(id_alerta, memoria)
            
    except Exception as e:
        print(f"Error en procesar_shn: {e}")

# ==========================================
# PUNTO DE ENTRADA MAIN
# ==========================================
if __name__ == '__main__':
    print("--- INICIANDO SCRIPT METEOROLÓGICO ---")
    memoria_actual = cargar_memoria()
    print(f"Memoria cargada. Registros: {len(memoria_actual)}")
    
    radar_url, radar_bytes = obtener_radar_disponible()
    print(f"URL del radar detectada: {radar_url}")
    
    print("Procesando Alertas CAP (SMN - Gist PC)...")
    gist_ok = procesar_cap(memoria_actual, radar_url, radar_bytes)

    if not gist_ok:
        print("Gist no disponible; activando respaldo RSS CAP...")
        procesar_cap_rss(memoria_actual, radar_url, radar_bytes)
    else:
        print("ℹ️ [RSS] Omitido porque el Gist respondió correctamente.")
    
    print("Procesando Avisos a Corto Plazo (ACP)...")
    procesar_acp(memoria_actual, radar_url, radar_bytes)
    
    print("Procesando Avisos Hidrológicos (SHN)...")
    procesar_shn(memoria_actual)
    
    print("Procesando Escaneo de Radar...")
    procesar_radar(memoria_actual, radar_url, radar_bytes)
    
    print("--- EJECUCIÓN FINALIZADA ---")
