#!/usr/bin/env python3
"""
PRUEBA del modelo WRF del SMN (datos abiertos en Amazon, bucket público smn-ar-wrf, licencia CC BY 2.5 AR).
No manda nada a ningún lado ni usa claves: solo muestra en el registro
  - cuál es la última corrida disponible y a qué hora quedó lista,
  - cuántos archivos horarios tiene y cuánto pesan,
  - qué variables traen los archivos y cómo están guardados,
  - cuánto tarda en bajar cada archivo,
  - los datos de las próximas horas en tres lugares de prueba.
Fuente: Servicio Meteorológico Nacional (SMN), https://registry.opendata.aws/smn-ar-wrf-dataset/
"""
import datetime as dt
import math
import os
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

BUCKET = "https://smn-ar-wrf.s3.us-west-2.amazonaws.com"
NS = "{http://s3.amazonaws.com/doc/2006-03-01/}"
LUGARES = [("Mar del Plata", -38.00, -57.55), ("Necochea", -38.57, -58.73), ("Laguna de Bragado", -35.08, -60.48)]
HORAS_PRUEBA = 6
TMP = "/tmp/wrf_prueba.nc"


def log(*a):
    print(*a, flush=True)


def pedir(url, intentos=3):
    for i in range(intentos):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "pesca-mdp-prueba-wrf"})
            with urllib.request.urlopen(req, timeout=120) as r:
                return r.read()
        except Exception as e:
            log("  reintento", i + 1, "por:", e)
            time.sleep(3 * (i + 1))
    return None


def listar(prefijo):
    """Lista los archivos de una carpeta del bucket (pedido anónimo, sin cuenta)."""
    out, token = [], None
    while True:
        q = {"list-type": "2", "prefix": prefijo, "max-keys": "1000"}
        if token:
            q["continuation-token"] = token
        x = pedir(BUCKET + "/?" + urllib.parse.urlencode(q))
        if not x:
            return out
        raiz = ET.fromstring(x)
        for c in raiz.findall(NS + "Contents"):
            out.append({"k": c.find(NS + "Key").text, "b": int(c.find(NS + "Size").text), "t": c.find(NS + "LastModified").text})
        tok = raiz.find(NS + "NextContinuationToken")
        if tok is None:
            return out
        token = tok.text


def ultima_corrida():
    hoy = dt.datetime.utcnow()
    for d in range(0, 3):
        f = hoy - dt.timedelta(days=d)
        for hh in ("18", "12", "06", "00"):
            pref = "DATA/WRF/DET/%04d/%02d/%02d/%s/" % (f.year, f.month, f.day, hh)
            arch = [a for a in listar(pref) if "_01H_" in a["k"] and a["k"].endswith(".nc")]
            if len(arch) >= 60:
                return pref, sorted(arch, key=lambda a: a["k"])
            if arch:
                log("Corrida incompleta todavía:", pref, len(arch), "archivos")
    return None, []


def nombres(ds):
    return {v.lower(): v for v in ds.variables}


def ubicar(ds, lat, lon):
    """Celda más cercana: por latitud/longitud 2D si vienen en el archivo; si no, por la proyección Lambert."""
    import numpy as np
    n = nombres(ds)
    la = next((n[k] for k in ("lat", "latitude", "xlat", "latitud") if k in n), None)
    lo = next((n[k] for k in ("lon", "longitude", "xlong", "longitud") if k in n), None)
    if la and lo:
        LA = np.array(ds.variables[la][:]).squeeze()
        LO = np.array(ds.variables[lo][:]).squeeze()
        if LA.ndim == 2:
            d = (LA - lat) ** 2 + ((LO - lon) * math.cos(math.radians(lat))) ** 2
            j, i = np.unravel_index(np.argmin(d), d.shape)
            return int(j), int(i), float(LA[j, i]), float(LO[j, i]), "lat/lon del archivo"
        if LA.ndim == 1:
            j = int(np.argmin(abs(LA - lat))); i = int(np.argmin(abs(LO - lon)))
            return j, i, float(LA[j]), float(LO[i]), "lat/lon 1D"
    gm = None
    for v in ds.variables.values():
        if getattr(v, "grid_mapping_name", None):
            gm = v
            break
    if gm is not None and "x" in n and "y" in n:
        import pyproj
        attrs = {k: gm.getncattr(k) for k in gm.ncattrs()}
        log("Proyección del archivo:", attrs)
        crs = pyproj.CRS.from_cf(attrs)
        tr = pyproj.Transformer.from_crs("EPSG:4326", crs, always_xy=True)
        X, Y = tr.transform(lon, lat)
        xs = np.array(ds.variables[n["x"]][:]); ys = np.array(ds.variables[n["y"]][:])
        i = int(np.argmin(abs(xs - X))); j = int(np.argmin(abs(ys - Y)))
        return j, i, None, None, "proyección Lambert"
    return None


def valor(ds, var, j, i):
    v = ds.variables[var]
    a = v[:]
    import numpy as np
    a = np.array(a).squeeze()
    if a.ndim == 2:
        return float(a[j, i])
    return None


def main():
    t0 = time.time()
    pref, arch = ultima_corrida()
    if not pref:
        log("No encontré una corrida completa en los últimos 3 días.")
        sys.exit(1)
    total = sum(a["b"] for a in arch)
    log("Corrida:", pref, "| archivos horarios:", len(arch), "| peso total: %.0f MB" % (total / 1e6),
        "| promedio por archivo: %.1f MB" % (total / 1e6 / len(arch)))
    log("Primer archivo:", arch[0]["k"], "subido", arch[0]["t"], "| último:", arch[-1]["k"], "subido", arch[-1]["t"])

    import netCDF4
    series = {nom: [] for nom, _, _ in LUGARES}
    celdas = {}
    tiempos = []
    for n_a, a in enumerate(arch[1:1 + HORAS_PRUEBA]):
        t1 = time.time()
        datos = pedir(BUCKET + "/" + a["k"])
        if not datos:
            log("No pude bajar", a["k"])
            continue
        with open(TMP, "wb") as f:
            f.write(datos)
        tb = time.time() - t1
        tiempos.append(tb)
        ds = netCDF4.Dataset(TMP)
        if n_a == 0:
            log("Formato:", ds.data_model, "| dimensiones:", {k: len(v) for k, v in ds.dimensions.items()})
            for k, v in ds.variables.items():
                extra = ""
                try:
                    extra = " | trozos: %s | compresión: %s" % (v.chunking(), v.filters())
                except Exception:
                    pass
                log("  variable", k, v.dimensions, getattr(v, "units", ""), getattr(v, "long_name", getattr(v, "description", "")), extra)
            for nom, la, lo in LUGARES:
                c = ubicar(ds, la, lo)
                celdas[nom] = c
                log("Celda para", nom, "->", c)
        n = nombres(ds)
        hora = os.path.basename(a["k"])
        for nom, _, _ in LUGARES:
            c = celdas.get(nom)
            if not c:
                continue
            j, i = c[0], c[1]
            fila = {"archivo": hora}
            for clave, cand in (("temp", ("t2",)), ("viento_ms", ("magviento10",)), ("dir", ("dirviento10",)),
                                ("lluvia_mm", ("pp",)), ("hum", ("hr2",)), ("pres", ("psfc", "slp"))):
                var = next((n[k] for k in cand if k in n), None)
                if var:
                    try:
                        fila[clave] = round(valor(ds, var, j, i), 2)
                    except Exception as e:
                        fila[clave] = "error: %s" % e
            if "viento_ms" in fila and isinstance(fila["viento_ms"], float):
                fila["viento_kmh"] = round(fila["viento_ms"] * 3.6, 1)
            series[nom].append(fila)
        ds.close()
        log("Bajado %s en %.1f s (%.1f MB)" % (hora, tb, len(datos) / 1e6))

    for nom, filas in series.items():
        log("")
        log("== " + nom + " ==")
        for f in filas:
            log("  ", f)
    if tiempos:
        prom = sum(tiempos) / len(tiempos)
        log("")
        log("Tiempo promedio por archivo: %.1f s -> la corrida completa (%d archivos) tardaría unos %.1f minutos en bajar." % (prom, len(arch), prom * len(arch) / 60))
    log("Duración total de la prueba: %.1f s" % (time.time() - t0))


if __name__ == "__main__":
    main()
