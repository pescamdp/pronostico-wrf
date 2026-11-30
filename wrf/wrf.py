#!/usr/bin/env python3
"""
Modelo WRF del SMN para Pesca MDP.

- Fuente: pronóstico WRF de 4 km del Servicio Meteorológico Nacional, datos abiertos en Amazon
  (bucket público smn-ar-wrf, sin cuenta). Licencia CC BY 2.5 AR: se cita al SMN.
- Corre cada hora: busca la última corrida completa y, si ya la mandó, termina en segundos.
- Puntos: las localidades costeras (puntos.json), las lagunas, lagos y embalses más importantes (espejos.json)
  y los aeropuertos de Argentina que publican METAR (las coordenadas se leen en el momento, así coinciden con donde se mide).
- Por cada punto manda, hora por hora (72 h): temperatura, viento (km/h), dirección, lluvia (mm en la hora) y humedad.
  No trae ráfagas ni nubosidad. La presión del archivo es la de superficie (no la de nivel del mar): no se manda.
- Lo manda firmado al worker de Pesca (pizarron-api, /api/interno/wrf). Sin claves en el código:
  RELEVO_SECRET y WORKER_URL las carga GitHub como secretos del repositorio.
- Al terminar deja anotada la corrida en estado/ultima-corrida.txt (así el repositorio tiene actividad
  y GitHub no apaga el horario a los 60 días).
"""
import datetime as dt
import hashlib
import hmac
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

import numpy as np
import netCDF4

BUCKET = os.environ.get("WRF_BUCKET", "https://smn-ar-wrf.s3.us-west-2.amazonaws.com").rstrip("/")
NS = "{http://s3.amazonaws.com/doc/2006-03-01/}"
METAR_URL = "https://aviationweather.gov/api/data/metar?bbox=-56,-76,-21,-53&format=json&hours=6"
SECRET = os.environ.get("RELEVO_SECRET", "")
WORKER = os.environ.get("WORKER_URL", "").rstrip("/")
SIN_ENVIO = os.environ.get("WRF_SIN_ENVIO") == "1"
FORZAR = os.environ.get("WRF_FORZAR") == "1"
AQUI = os.path.dirname(os.path.abspath(__file__))
ESTADO = os.path.join(AQUI, "..", "estado", "ultima-corrida.txt")
TMP = "/tmp/wrf_actual.nc"
UA = {"User-Agent": "PescaMDP-wrf/1.0 (+https://pescamardelplata.app)"}
HORAS = 72
# (variable del archivo, clave de salida, factor, decimales)
VARS = [("T2", "temp", 1.0, 1), ("magViento10", "viento", 3.6, 1), ("dirViento10", "dir", 1.0, 0),
        ("PP", "lluvia", 1.0, 1), ("HR2", "hum", 1.0, 0)]


def log(*a):
    print(*a, flush=True)


def pedir(url, intentos=4, timeout=120):
    for k in range(intentos):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code in (403, 404):
                return None
            time.sleep(2 + 3 * k)
        except Exception:
            time.sleep(2 + 3 * k)
    return None


# ---------------------------------------------------------------- corridas
def listar(prefijo):
    out, token = [], None
    while True:
        q = {"list-type": "2", "prefix": prefijo, "max-keys": "1000"}
        if token:
            q["continuation-token"] = token
        x = pedir(BUCKET + "/?" + urllib.parse.urlencode(q), timeout=60)
        if not x:
            return out
        raiz = ET.fromstring(x)
        for c in raiz.findall(NS + "Contents"):
            out.append({"k": c.find(NS + "Key").text, "b": int(c.find(NS + "Size").text)})
        tok = raiz.find(NS + "NextContinuationToken")
        if tok is None:
            return out
        token = tok.text


def plazo(k):
    m = re.search(r"_(\d{3})\.nc$", k)
    return int(m.group(1)) if m else None


def ultima_corrida():
    """La corrida completa más nueva (hoy o ayer, de las 18 a las 00 UTC)."""
    hoy = dt.datetime.now(dt.timezone.utc)
    for d in range(0, 2):
        f = hoy - dt.timedelta(days=d)
        for hh in ("18", "12", "06", "00"):
            ini = dt.datetime(f.year, f.month, f.day, int(hh), tzinfo=dt.timezone.utc)
            if ini > hoy:
                continue
            pref = "DATA/WRF/DET/%04d/%02d/%02d/%s/" % (f.year, f.month, f.day, hh)
            arch = [a for a in listar(pref) if "_01H_" in a["k"] and a["k"].endswith(".nc") and plazo(a["k"]) is not None]
            pl = {plazo(a["k"]) for a in arch}
            if all(h in pl for h in range(1, HORAS + 1)):
                arch = sorted([a for a in arch if 1 <= plazo(a["k"]) <= HORAS], key=lambda a: plazo(a["k"]))
                return ini, arch
            if arch:
                log("Corrida %s%s incompleta todavía: %d de %d horas" % (ini.strftime("%Y%m%d"), hh, len(pl), HORAS + 1))
    return None, []


def leer_estado():
    try:
        with open(ESTADO, encoding="utf-8") as f:
            return f.read().split()[0].strip()
    except Exception:
        return ""


def escribir_estado(corrida, puntos):
    os.makedirs(os.path.dirname(ESTADO), exist_ok=True)
    with open(ESTADO, "w", encoding="utf-8") as f:
        f.write("%s\nmandada %s UTC · %d puntos\n" % (corrida, dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M"), puntos))


# ---------------------------------------------------------------- puntos
def cargar_puntos():
    pts = []
    with open(os.path.join(AQUI, "puntos.json"), encoding="utf-8") as f:
        for p in json.load(f):
            pts.append({"id": p["id"], "nombre": p["nombre"], "lat": p["lat"], "lon": p["lon"], "tipo": "costa"})
    # Lagunas, lagos y embalses más importantes del país (por superficie), para que el clima sirva tierra adentro.
    ruta = os.path.join(AQUI, "espejos.json")
    if os.path.exists(ruta):
        with open(ruta, encoding="utf-8") as f:
            esp = json.load(f)
        for p in esp:
            pts.append({"id": p["id"], "nombre": p["nombre"], "lat": p["lat"], "lon": p["lon"], "tipo": "espejo"})
        log("Lagunas, lagos y embalses:", len(esp))
    # Puntos propios (uso personal, no figuran en el buscador de la app): se abren con un enlace.
    ruta = os.path.join(AQUI, "puntos_extra.json")
    if os.path.exists(ruta):
        with open(ruta, encoding="utf-8") as f:
            ext = json.load(f)
        for p in ext:
            pts.append({"id": p["id"], "nombre": p["nombre"], "lat": p["lat"], "lon": p["lon"], "tipo": "propio"})
        log("Puntos propios:", len(ext))
    try:
        t = pedir(METAR_URL, timeout=60)
        est = json.loads(t.decode("utf-8")) if t else []
        vistos = set()
        for e in est:
            icao = str(e.get("icaoId") or "")
            la, lo = e.get("lat"), e.get("lon")
            if not icao.startswith("SA") or icao in vistos or la is None or lo is None:
                continue
            vistos.add(icao)
            nombre = re.sub(r",\s*[A-Z]{1,2}\s*,\s*[A-Z]{2}$", "", str(e.get("name") or icao))
            pts.append({"id": icao, "nombre": nombre, "lat": float(la), "lon": float(lo), "tipo": "aeropuerto"})
        log("Aeropuertos:", len(vistos))
    except Exception as e:
        log("No se pudo leer la lista de aeropuertos:", e)
    return pts


def celdas(ds, puntos):
    """Celda más cercana de cada punto, con la latitud y longitud que trae el archivo."""
    LA = np.array(ds.variables["lat"][:], dtype="float64")
    LO = np.array(ds.variables["lon"][:], dtype="float64")
    out = []
    for p in puntos:
        d = (LA - p["lat"]) ** 2 + ((LO - p["lon"]) * math.cos(math.radians(p["lat"]))) ** 2
        j, i = np.unravel_index(np.argmin(d), d.shape)
        km = math.sqrt(float(d[j, i])) * 111.2
        out.append((int(j), int(i), round(float(LA[j, i]), 4), round(float(LO[j, i]), 4), km))
    return out


def r(x, d):
    if x is None or not np.isfinite(x):
        return None
    return round(float(x), d) if d else int(round(float(x)))


# ---------------------------------------------------------------- principal
def main():
    t0 = time.time()
    if not SIN_ENVIO and (not SECRET or not WORKER):
        log("Faltan los secretos RELEVO_SECRET o WORKER_URL en el repositorio.")
        sys.exit(1)
    ini, arch = ultima_corrida()
    if not ini:
        log("Todavía no hay una corrida completa nueva. Nada que hacer.")
        return
    corrida = ini.strftime("%Y%m%d%H")
    if leer_estado() == corrida and not FORZAR:
        log("La corrida %s ya se mandó. Nada nuevo." % corrida)
        return
    log("Corrida WRF:", corrida, "| archivos:", len(arch), "| %.0f MB" % (sum(a["b"] for a in arch) / 1e6))
    puntos = cargar_puntos()
    log("Puntos:", len(puntos))

    J = I = None
    datos = {clave: np.full((HORAS, len(puntos)), np.nan) for _, clave, _, _ in VARS}
    horas = []
    faltan = 0
    for n, a in enumerate(arch):
        fh = plazo(a["k"])
        b = pedir(BUCKET + "/" + a["k"])
        if not b:
            faltan += 1
            log("No se pudo bajar el plazo", fh)
            horas.append((ini + dt.timedelta(hours=fh) - dt.timedelta(hours=3)).strftime("%Y-%m-%dT%H:00"))
            continue
        with open(TMP, "wb") as f:
            f.write(b)
        ds = netCDF4.Dataset(TMP)
        try:
            if J is None:
                cs = celdas(ds, puntos)
                J = np.array([c[0] for c in cs]); I = np.array([c[1] for c in cs])
                lejos = [(p["nombre"], round(c[4], 1)) for p, c in zip(puntos, cs) if c[4] > 5]
                log("Celdas listas. Puntos a más de 5 km de su celda:", lejos[:10] or "ninguno")
                for p, c in zip(puntos, cs):
                    p["celda"] = [c[2], c[3]]
            for var, clave, fac, _ in VARS:
                if var in ds.variables:
                    campo = np.array(ds.variables[var][0], dtype="float64")
                    datos[clave][fh - 1, :] = campo[J, I] * fac
        finally:
            ds.close()
        horas.append((ini + dt.timedelta(hours=fh) - dt.timedelta(hours=3)).strftime("%Y-%m-%dT%H:00"))
    if faltan > HORAS * 0.2:
        log("Faltaron demasiados plazos (%d): no se manda nada." % faltan)
        sys.exit(1)

    # Lluvia: según la documentación es lo que cae en la hora; si viniera acumulada desde el inicio, se pasa a horaria.
    pp = datos["lluvia"]
    dif = np.diff(pp, axis=0)
    if np.nanmax(pp) > 0 and not (dif < -0.01).any():
        log("La lluvia viene acumulada desde el inicio: se pasa a mm por hora.")
        datos["lluvia"] = np.clip(np.diff(np.vstack([np.zeros((1, pp.shape[1])), pp]), axis=0), 0, None)
    else:
        log("La lluvia viene por hora (como dice la documentación).")
    datos["lluvia"] = np.clip(datos["lluvia"], 0, None)

    # Control de calidad: lo que está fuera de lo posible se descarta. Si a la corrida le falta la temperatura o el viento
    # en la mayoría de los datos (por ejemplo, porque el SMN cambió el formato), no se manda nada: queda la corrida anterior
    # y la app la va dejando de lado sola a medida que envejece (pesa la mitad después de 24 h y se deja de usar a las 36 h).
    RANGOS = {"temp": (-30, 50), "viento": (0, 250), "dir": (0, 360), "lluvia": (0, 300), "hum": (0, 100)}
    with np.errstate(invalid="ignore"):
        for clave, (lo, hi) in RANGOS.items():
            m = datos[clave]
            fuera = (m < lo) | (m > hi)
            if fuera.any():
                log("Valores imposibles en %s: %d (se descartan)" % (clave, int(fuera.sum())))
                m[fuera] = np.nan
    for clave in ("temp", "viento"):
        cub = float(np.mean(~np.isnan(datos[clave])))
        if cub < 0.5:
            log("La corrida trae %s en solo el %.0f %% de los datos: no se manda nada (queda la anterior)." % (clave, cub * 100))
            sys.exit(1)

    salida = []
    for k, p in enumerate(puntos):
        serie = {clave: [r(datos[clave][h, k], dec) for h in range(HORAS)] for _, clave, _, dec in VARS}
        if not any(v is not None for v in serie["viento"]):
            continue
        salida.append({"id": p["id"], "nombre": p["nombre"], "lat": p["lat"], "lon": p["lon"], "tipo": p["tipo"],
                       "datos": {"horas": horas, "serie": serie, "celda": p.get("celda")}})
    log("Puntos con datos:", len(salida))
    ej = next((s for s in salida if s["id"].startswith("mar-del-plata")), salida[0] if salida else None)
    if ej:
        log("Ejemplo", ej["nombre"], "primeras 6 horas:", {c: ej["datos"]["serie"][c][:6] for c in ("temp", "viento", "dir", "lluvia")})

    if SIN_ENVIO:
        with open("salida-wrf.json", "w", encoding="utf-8") as f:
            json.dump({"modelo": "WRF-SMN", "corrida": corrida, "puntos": salida}, f, ensure_ascii=False)
        log("Guardado en salida-wrf.json (sin enviar).")
        return

    ok = True
    for i in range(0, len(salida), 40):
        tanda = salida[i:i + 40]
        cuerpo = json.dumps({"modelo": "WRF-SMN", "corrida": corrida, "puntos": tanda, "total": len(salida)},
                            ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        firma = hmac.new(SECRET.encode("utf-8"), cuerpo, hashlib.sha256).hexdigest()
        req = urllib.request.Request(WORKER + "/api/interno/wrf", data=cuerpo, method="POST",
                                     headers={"Content-Type": "application/json", "X-Firma": firma, **UA})
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                log("Respuesta del worker:", resp.status, "(%d puntos)" % len(tanda), resp.read()[:120])
        except urllib.error.HTTPError as e:
            ok = False
            log("Respuesta del worker:", e.code, e.read()[:200])
        except Exception as e:
            ok = False
            log("No se pudo enviar:", e)
    if not ok:
        sys.exit(1)
    escribir_estado(corrida, len(salida))
    log("Listo en %.0f s." % (time.time() - t0))


if __name__ == "__main__":
    main()
