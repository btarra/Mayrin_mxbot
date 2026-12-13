import copy
import json
import logging
import math
import os
import re
import socket
import tempfile
import threading
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import Query
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

logger = logging.getLogger("Mayrin.DashboardWeb")

BASE_DIR = Path(__file__).resolve().parent
ARCHIVO_ULTIMO_SENSOR = BASE_DIR / "dashboard_ultimo_sensor.json"
EXTENSIONES_FOTO = {".jpg", ".jpeg", ".png", ".webp"}
REF_DESCONECTADO_MV = 142.0
TOL_TRANSITORIO_DESCONEXION_MV = 16.0

NOMBRES_FORMULAS = {
    "steinhart_hart": "Steinhart-Hart (steinhart_hart)",
    "lineal": "Lineal (lineal)",
    "polinomica": "Polinómica (polinomica)",
    "exponencial": "Exponencial (exponencial)",
    "logaritmica": "Logarítmica (logaritmica)",
    "por_tramos": "Por tramos (por_tramos)",
    "tabla": "Tabla de interpolación (tabla)",
    "umbral_binario": "Umbral binario (umbral_binario)",
    "compuesta": "Compuesta (compuesta)",
}


def _obtener_ip_local() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"


def obtener_url_dashboard(config=None) -> str:
    url_env = str(os.getenv("DASHBOARD_URL") or "").strip()
    if url_env:
        return url_env.rstrip("/")
    if isinstance(config, dict):
        for seccion in ("dashboard", "api", "servidor", "admin_api"):
            sub = config.get(seccion)
            if isinstance(sub, dict) and sub.get("dashboard_url"):
                return str(sub["dashboard_url"]).strip().rstrip("/")
    puerto = 8000
    if isinstance(config, dict):
        api_cfg = config.get("api") or config.get("admin_api") or {}
        if isinstance(api_cfg, dict) and api_cfg.get("puerto"):
            try:
                puerto = int(api_cfg["puerto"])
            except Exception:
                puerto = 8000
    ip = _obtener_ip_local()
    return f"http://{ip}:{puerto}/dashboard"


def _a_float_seguro(valor):
    if valor is None or isinstance(valor, bool):
        return None
    try:
        f = float(valor)
        return f if math.isfinite(f) else None
    except Exception:
        return None


def _normalizar_clave(texto: str) -> str:
    txt = str(texto or "").strip().lower()
    txt = re.sub(r"[^a-z0-9]+", "_", txt)
    return txt.strip("_")


def _normalizar_voltaje(raw_val, raw_uni=""):
    val = _a_float_seguro(raw_val)
    if val is None:
        return None, None
    uni = str(raw_uni or "").strip().lower()
    if uni in {"mv", "milivolt", "milivolts", "milivoltio", "milivoltios"}:
        v = val / 1000.0
    elif uni in {"uv", "µv", "microvolt", "microvolts"}:
        v = val / 1_000_000.0
    elif uni in {"v", "volt", "volts", "voltio", "voltios"}:
        v = val
    else:
        v = val / 1000.0 if abs(val) > 20.0 else val
    return round(v, 4), round(v * 1000.0, 2)


def _parsear_fecha_iso(texto: str):
    if not texto:
        return None
    s = str(texto).strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.now().astimezone().tzinfo)
        return dt
    except Exception:
        return None


def _es_lectura_en_referencia(lectura: dict, v_mv) -> bool:
    if isinstance(lectura, dict):
        meta = lectura.get("metadata") if isinstance(lectura.get("metadata"), dict) else {}
        for fuente in (lectura, meta):
            if fuente.get("en_referencia") is True:
                return True
            if str(fuente.get("clasificacion_electrica") or "").strip().lower() == "en_referencia":
                return True
            if fuente.get("presencia_fisica_detectada") is False:
                return True
            if fuente.get("senal_detectada") is False:
                return True
            ev = str(fuente.get("evento") or "").strip().lower()
            if ev in {"canal_en_referencia", "sensor_desconectado", "sensor_canal_desconectado"}:
                return True
    return False


def _guardar_json_seguro(ruta: Path, datos: dict):
    temporal = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=ruta.parent,
            prefix=f"{ruta.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            temporal = Path(fh.name)
            json.dump(datos, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(temporal, ruta)
    except Exception:
        logger.exception("No se pudo persistir %s", ruta.name)
        if temporal and temporal.exists():
            try:
                temporal.unlink()
            except OSError:
                pass


def _cargar_ultimo_sensor() -> dict:
    if not ARCHIVO_ULTIMO_SENSOR.is_file():
        return {}
    try:
        data = json.loads(ARCHIVO_ULTIMO_SENSOR.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _buscar_archivo_foto(nombre_o_ruta: str):
    if not nombre_o_ruta:
        return None
    norm = str(nombre_o_ruta).strip().replace("\\", "/")
    nombre = Path(norm).name
    if Path(nombre).suffix.lower() not in EXTENSIONES_FOTO:
        return None
    candidatos = [
        Path(norm),
        BASE_DIR / norm,
        BASE_DIR / "evidencias_sensores" / nombre,
        BASE_DIR / "data" / "evidencias_sensores" / nombre,
    ]
    for cand in candidatos:
        try:
            if cand.is_file():
                return cand
        except OSError:
            continue
    return None


def _extraer_foto_item(item, telegram_manager=None) -> str:
    if telegram_manager is not None and callable(getattr(telegram_manager, "_resolver_ruta_foto_sensor", None)):
        try:
            ruta = telegram_manager._resolver_ruta_foto_sensor(item)
            if ruta and Path(ruta).is_file():
                return Path(ruta).name
        except Exception:
            pass

    def _scan(obj, depth=0):
        if depth > 5 or obj is None:
            return ""
        if isinstance(obj, str):
            found = _buscar_archivo_foto(obj)
            return found.name if found else ""
        if isinstance(obj, list):
            for el in obj:
                res = _scan(el, depth + 1)
                if res:
                    return res
            return ""
        if isinstance(obj, dict):
            for k in ("foto_referencia", "foto", "imagen", "archivo", "ruta", "path"):
                if obj.get(k):
                    res = _scan(obj.get(k), depth + 1)
                    if res:
                        return res
            for k in ("ficha", "identificacion", "evidencias", "adjuntos", "archivos", "imagenes"):
                if k in obj:
                    res = _scan(obj.get(k), depth + 1)
                    if res:
                        return res
        return ""

    return _scan(item)


def _sintetizar_ecuacion(modelo: dict) -> str:
    if not isinstance(modelo, dict):
        return ""
    eq = str(modelo.get("ecuacion") or modelo.get("formula") or "").strip()
    if eq:
        return eq
    tipo = str(modelo.get("tipo_funcion") or modelo.get("tipo") or "").strip().lower()
    p = modelo.get("parametros") if isinstance(modelo.get("parametros"), dict) else {}
    if tipo == "steinhart_hart":
        return "T(°C) = 1 / (A + B·ln(R) + C·ln(R)³) − 273.15"
    if tipo == "lineal":
        m = p.get("m", p.get("pendiente", p.get("sensibilidad")))
        b = p.get("b", p.get("intercepto", p.get("offset", 0)))
        if m is not None:
            return f"y = ({m})·x + ({b})"
    if tipo == "umbral_binario":
        u = p.get("umbral")
        if u is not None:
            return f"Estado binario respecto a umbral {u} {modelo.get('unidad_entrada', 'V')}"
    return ""


def _etiqueta_tipo_formula(modelo: dict) -> str:
    if not isinstance(modelo, dict):
        return ""
    raw = str(modelo.get("tipo_funcion") or modelo.get("tipo") or "").strip().lower()
    if not raw or raw in {"temperatura", "presion", "humedad", "proximidad", "voltaje"}:
        return ""
    return NOMBRES_FORMULAS.get(raw, raw)


def _resolver_info_sensor(sensor_id="", referencia="", activo=None, telegram_manager=None) -> dict:
    """Resuelve ficha, referencia, magnitud, unidad y modelo de conversión haciendo salto sensor_id -> referencia -> clave."""
    activo = activo if isinstance(activo, dict) else {}
    sid = str(sensor_id or activo.get("sensor_id") or "").strip()
    ref = str(referencia or activo.get("referencia") or "").strip()
    magnitud = str(activo.get("magnitud") or "").strip()
    unidad_salida = str(activo.get("unidad_salida") or "").strip()
    pin = str(activo.get("canal_id") or activo.get("channel_id") or activo.get("pin") or "GPIO32").strip()
    modelo = copy.deepcopy(activo.get("modelo_conversion")) if isinstance(activo.get("modelo_conversion"), dict) else None

    fichas = {}
    if telegram_manager is not None:
        raw_f = getattr(telegram_manager, "fichas_sensores", None)
        if isinstance(raw_f, dict):
            fichas = raw_f

    candidatas = []
    if sid and sid in fichas and isinstance(fichas[sid], dict):
        candidatas.append(fichas[sid])
        if not ref:
            ref = str(fichas[sid].get("referencia") or fichas[sid].get("nombre") or "").strip()

    ref_norm = _normalizar_clave(ref)
    if ref_norm:
        for k, f in fichas.items():
            if not isinstance(f, dict):
                continue
            k_norm = _normalizar_clave(k)
            f_ref = _normalizar_clave(f.get("referencia") or f.get("nombre") or "")
            f_sid = str(f.get("sensor_id") or "").strip()
            if (sid and f_sid == sid) or k_norm == ref_norm or (f_ref and f_ref == ref_norm):
                if f not in candidatas:
                    candidatas.append(f)

    if telegram_manager is not None and callable(getattr(telegram_manager, "_listar_sensores_registrados_disponibles", None)):
        try:
            for item in telegram_manager._listar_sensores_registrados_disponibles() or []:
                if not isinstance(item, dict):
                    continue
                i_sid = str(item.get("sensor_id") or "").strip()
                i_ref = str(item.get("referencia") or "").strip()
                if (sid and i_sid == sid) or (ref_norm and _normalizar_clave(i_ref) == ref_norm):
                    if not ref and i_ref:
                        ref = i_ref
                    if not magnitud and item.get("magnitud"):
                        magnitud = str(item["magnitud"]).strip()
                    for sub_k in ("ficha", "perfil_tecnico"):
                        sub = item.get(sub_k)
                        if isinstance(sub, dict) and sub not in candidatas:
                            candidatas.append(sub)
        except Exception:
            pass

    for cand in candidatas:
        if not ref and cand.get("referencia"):
            ref = str(cand["referencia"]).strip()
        if not magnitud:
            magnitud = str(cand.get("magnitud") or cand.get("tipo") or "").strip()
        if not unidad_salida and cand.get("unidad_salida"):
            unidad_salida = str(cand["unidad_salida"]).strip()
        if modelo is None:
            for mk in ("modelo_conversion", "modelo_conversion_experimental"):
                mc = cand.get(mk)
                if isinstance(mc, dict) and (mc.get("tipo_funcion") or mc.get("tipo")):
                    modelo = copy.deepcopy(mc)
                    break
            if modelo is None and isinstance(cand.get("perfil_tecnico"), dict):
                mc = cand["perfil_tecnico"].get("modelo_conversion")
                if isinstance(mc, dict) and (mc.get("tipo_funcion") or mc.get("tipo")):
                    modelo = copy.deepcopy(mc)

    if isinstance(modelo, dict):
        if not magnitud and modelo.get("magnitud"):
            magnitud = str(modelo["magnitud"]).strip()
        if not unidad_salida and modelo.get("unidad_salida"):
            unidad_salida = str(modelo["unidad_salida"]).strip()

    return {
        "sensor_id": sid,
        "referencia": ref,
        "magnitud": magnitud,
        "unidad_salida": unidad_salida,
        "pin": pin or "GPIO32",
        "modelo": modelo or {},
        "formula_tipo": _etiqueta_tipo_formula(modelo or {}),
        "ecuacion": _sintetizar_ecuacion(modelo or {}),
    }


def _convertir_con_modelo(raw_val, raw_uni, modelo, telegram_manager=None):
    if raw_val is None or not isinstance(modelo, dict) or not (modelo.get("tipo_funcion") or modelo.get("tipo")):
        return None, "", False
    if telegram_manager is not None and callable(getattr(telegram_manager, "_convertir_lectura_fisica", None)):
        try:
            res = telegram_manager._convertir_lectura_fisica(raw_val, raw_uni or "V", modelo)
            if isinstance(res, dict) and res.get("ok"):
                val_sal = _a_float_seguro(res.get("valor_salida"))
                uni_sal = str(res.get("unidad_salida") or modelo.get("unidad_salida") or "").strip()
                if val_sal is not None:
                    if callable(getattr(telegram_manager, "_formatear_valor_fisico", None)):
                        txt = telegram_manager._formatear_valor_fisico(val_sal, uni_sal)
                    else:
                        txt = f"{val_sal:.3f} {uni_sal}".strip()
                    return round(val_sal, 4), txt, True
                txt_estado = str(res.get("texto_salida") or res.get("estado") or "").strip()
                if txt_estado:
                    return None, txt_estado, True
        except Exception:
            pass
    return None, "", False


def _detectar_senal_canal(estados_canales: dict):
    """Inspecciona estados MQTT de canales para distinguir señal sin identificar vs canal en referencia."""
    senal_activa = False
    canal_en_ref = False
    canal_nombre = "GPIO32"
    voltaje_estado_mv = None
    fecha_estado = ""

    if not isinstance(estados_canales, dict):
        return senal_activa, canal_en_ref, canal_nombre, voltaje_estado_mv, fecha_estado

    mas_reciente = None
    mas_reciente_dt = None
    for k, est in estados_canales.items():
        if not isinstance(est, dict):
            continue
        dt = _parsear_fecha_iso(
            est.get("ultima_actualizacion") or est.get("fecha_recepcion") or est.get("timestamp") or ""
        )
        if mas_reciente is None or (dt and (mas_reciente_dt is None or dt >= mas_reciente_dt)):
            mas_reciente = est
            mas_reciente_dt = dt

    if isinstance(mas_reciente, dict):
        canal_nombre = str(mas_reciente.get("channel_id") or mas_reciente.get("canal_id") or "GPIO32")
        fecha_estado = str(
            mas_reciente.get("ultima_actualizacion")
            or mas_reciente.get("fecha_recepcion")
            or mas_reciente.get("timestamp")
            or ""
        )
        voltaje_estado_mv = _a_float_seguro(mas_reciente.get("voltaje_mV"))
        clasif = str(mas_reciente.get("clasificacion_electrica") or "").strip().lower()
        ev = str(mas_reciente.get("evento") or "").strip().lower()
        if (
            mas_reciente.get("presencia_fisica_detectada") is True
            or mas_reciente.get("senal_detectada") is True
            or mas_reciente.get("presente") is True
            or clasif == "fuera_de_referencia"
            or ev in {"canal_fuera_de_referencia", "sensor_conectado", "canal_activo"}
        ):
            senal_activa = True
        if (
            mas_reciente.get("presencia_fisica_detectada") is False
            or mas_reciente.get("senal_detectada") is False
            or clasif == "en_referencia"
            or ev in {"canal_en_referencia", "sensor_desconectado", "sensor_canal_desconectado"}
        ):
            canal_en_ref = True
            if mas_reciente.get("presencia_fisica_detectada") is False or clasif == "en_referencia":
                senal_activa = False

    return senal_activa, canal_en_ref, canal_nombre, voltaje_estado_mv, fecha_estado


def montar_dashboard(
    app,
    sensor_manager=None,
    telegram_manager=None,
    mqtt_manager=None,
    config=None,
    **kwargs,
):
    buffer_lock = threading.Lock()
    estado_vivo = {
        "buffer": deque(maxlen=600),
        "ultima_firma": "",
        "sensor_id_trazo": "",
        "grafica_congelada": False,
        "meta_trazo": {},
        "ultimo_sensor": _cargar_ultimo_sensor(),
        "prev_presencia": False,
    }

    @app.get("/dashboard", response_class=HTMLResponse, include_in_schema=False)
    async def pagina_dashboard():
        return HTMLResponse(content=DASHBOARD_HTML, headers={"Cache-Control": "no-store"})

    @app.get("/api/dashboard/foto/{nombre}", include_in_schema=False)
    async def obtener_foto_dashboard(nombre: str):
        seguro = Path(nombre).name
        ruta = _buscar_archivo_foto(seguro)
        if ruta is None:
            return JSONResponse({"error": "Foto no encontrada"}, status_code=404)
        return FileResponse(str(ruta))

    @app.get("/api/dashboard/sensor/{sensor_id}/historial")
    async def historial_sensor_dashboard(
        sensor_id: str,
        desde: str = Query(default=""),
        hasta: str = Query(default=""),
        rango: str = Query(default=""),
        gap_seg: int = Query(default=45, ge=5, le=3600),
    ):
        sid = str(sensor_id or "").strip()
        info = _resolver_info_sensor(sensor_id=sid, telegram_manager=telegram_manager)
        modelo = info["modelo"]
        raw_hist = []

        if sensor_manager is not None and callable(getattr(sensor_manager, "obtener_historial", None)):
            try:
                raw_hist = sensor_manager.obtener_historial(sid) or []
            except Exception:
                logger.exception("Error leyendo historial de %s", sid)

        # Unir puntos en RAM si corresponden al mismo sensor
        puntos_brutos = []
        fechas_vistas = set()
        for h in raw_hist:
            if not isinstance(h, dict):
                continue
            v_v, v_mv = _normalizar_voltaje(h.get("valor"), h.get("unidad"))
            if v_v is None:
                continue
            if _es_lectura_en_referencia(h, v_mv):
                continue
            fecha_str = str(h.get("fecha") or h.get("timestamp") or "").strip()
            dt = _parsear_fecha_iso(fecha_str)
            if dt is None:
                continue
            fechas_vistas.add(fecha_str)
            puntos_brutos.append((dt, fecha_str, h.get("valor"), h.get("unidad") or "V", v_v, v_mv, None, None))

        with buffer_lock:
            if estado_vivo["sensor_id_trazo"] == sid:
                for bp in estado_vivo["buffer"]:
                    f_bp = str(bp.get("fecha") or "").strip()
                    if not f_bp or f_bp in fechas_vistas:
                        continue
                    dt = _parsear_fecha_iso(f_bp)
                    if dt is None:
                        continue
                    fechas_vistas.add(f_bp)
                    puntos_brutos.append((
                        dt,
                        f_bp,
                        bp.get("voltaje_v"),
                        "V",
                        bp.get("voltaje_v"),
                        bp.get("voltaje_mv"),
                        bp.get("convertido_num"),
                        bp.get("convertido_texto"),
                    ))

        puntos_brutos.sort(key=lambda x: x[0])

        # Calcular ventana de filtrado temporal
        ahora_local = datetime.now().astimezone()
        dt_desde = _parsear_fecha_iso(desde) if desde else None
        dt_hasta = _parsear_fecha_iso(hasta) if hasta else None

        rango_norm = str(rango or "").strip().lower()
        if not dt_desde and not dt_hasta and rango_norm:
            if rango_norm == "15m":
                dt_desde = ahora_local - timedelta(minutes=15)
            elif rango_norm == "1h":
                dt_desde = ahora_local - timedelta(hours=1)
            elif rango_norm == "hoy":
                dt_desde = ahora_local.replace(hour=0, minute=0, second=0, microsecond=0)

        filtrados = []
        for item in puntos_brutos:
            dt = item[0]
            if dt_desde and dt < dt_desde:
                continue
            if dt_hasta and dt > dt_hasta:
                continue
            filtrados.append(item)

        # Agrupar en sesiones de conexión por brecha temporal
        sesiones = []
        puntos_salida = []
        sesion_actual = None
        dt_anterior = None
        conversion_disponible = False

        for dt, fecha_str, raw_v, raw_u, v_v, v_mv, pre_cnum, pre_ctxt in filtrados:
            if sesion_actual is None or (dt_anterior and (dt - dt_anterior).total_seconds() > gap_seg):
                sesion_id = len(sesiones) + 1
                sesion_actual = {
                    "sesion_id": sesion_id,
                    "inicio": fecha_str,
                    "fin": fecha_str,
                    "muestras": 0,
                    "duracion_seg": 0,
                    "min_v": v_v,
                    "max_v": v_v,
                    "min_mag": None,
                    "max_mag": None,
                    "_dt_ini": dt,
                }
                sesiones.append(sesion_actual)

            if pre_cnum is not None or pre_ctxt:
                c_num, c_txt, c_ok = pre_cnum, pre_ctxt or "", pre_cnum is not None
            else:
                c_num, c_txt, c_ok = _convertir_con_modelo(raw_v, raw_u, modelo, telegram_manager)
            if c_ok and c_num is not None:
                conversion_disponible = True

            sesion_actual["fin"] = fecha_str
            sesion_actual["muestras"] += 1
            sesion_actual["duracion_seg"] = max(0, int((dt - sesion_actual["_dt_ini"]).total_seconds()))
            sesion_actual["min_v"] = min(sesion_actual["min_v"], v_v)
            sesion_actual["max_v"] = max(sesion_actual["max_v"], v_v)
            if c_num is not None:
                sesion_actual["min_mag"] = c_num if sesion_actual["min_mag"] is None else min(sesion_actual["min_mag"], c_num)
                sesion_actual["max_mag"] = c_num if sesion_actual["max_mag"] is None else max(sesion_actual["max_mag"], c_num)

            puntos_salida.append({
                "fecha": fecha_str,
                "sesion_id": sesion_actual["sesion_id"],
                "voltaje_v": v_v,
                "voltaje_mv": v_mv,
                "convertido_num": c_num,
                "convertido_texto": c_txt,
            })
            dt_anterior = dt

        for s in sesiones:
            s.pop("_dt_ini", None)
            s["min_v"] = round(s["min_v"], 4)
            s["max_v"] = round(s["max_v"], 4)
            if s["min_mag"] is not None:
                s["min_mag"] = round(s["min_mag"], 3)
            if s["max_mag"] is not None:
                s["max_mag"] = round(s["max_mag"], 3)

        # Limitar tamaño máximo para mantener fluidez en navegador (conservando últimos 3500 pts)
        recortado = False
        if len(puntos_salida) > 3500:
            puntos_salida = puntos_salida[-3500:]
            recortado = True

        return JSONResponse({
            "sensor_id": sid,
            "referencia": info["referencia"] or sid,
            "magnitud": info["magnitud"] or "Magnitud física",
            "unidad_salida": info["unidad_salida"] or "",
            "formula_tipo": info["formula_tipo"],
            "ecuacion": info["ecuacion"],
            "conversion_disponible": conversion_disponible,
            "total_puntos": len(puntos_salida),
            "recortado": recortado,
            "sesiones": list(reversed(sesiones)),
            "puntos": puntos_salida,
        })

    @app.get("/api/dashboard/estado")
    async def estado_dashboard():
        ahora_local = datetime.now().astimezone()
        ahora_iso = ahora_local.isoformat()

        mqtt_ok = False
        if mqtt_manager is not None and callable(getattr(mqtt_manager, "esta_conectado", None)):
            try:
                mqtt_ok = bool(mqtt_manager.esta_conectado())
            except Exception:
                mqtt_ok = False

        dispositivos = {}
        estados_canales = {}
        eventos = []
        if sensor_manager is not None:
            try:
                if callable(getattr(sensor_manager, "obtener_estados_dispositivos", None)):
                    dispositivos = sensor_manager.obtener_estados_dispositivos() or {}
            except Exception:
                pass
            try:
                if callable(getattr(sensor_manager, "obtener_estados_sensores", None)):
                    estados_canales = sensor_manager.obtener_estados_sensores() or {}
            except Exception:
                pass
            try:
                if callable(getattr(sensor_manager, "obtener_eventos_recientes", None)):
                    ev_raw = sensor_manager.obtener_eventos_recientes(limite=25) or []
                    for e in ev_raw[-25:]:
                        if isinstance(e, dict):
                            eventos.append({
                                "fecha": str(e.get("fecha") or e.get("timestamp") or ""),
                                "evento": str(e.get("evento") or e.get("tipo") or "evento"),
                                "detalle": str(e.get("detalle") or e.get("motivo") or e.get("estado") or ""),
                                "origen": str(e.get("sensor_id") or e.get("canal_id") or e.get("device_id") or ""),
                            })
                    eventos.reverse()
            except Exception:
                pass

        senal_canal, canal_en_ref, canal_nombre, v_estado_mv, fecha_estado = _detectar_senal_canal(estados_canales)

        activo = {}
        verificado = False
        experimental = False
        presencia_fisica = False
        if telegram_manager is not None:
            try:
                lock_tm = getattr(telegram_manager, "lock", None)
                if lock_tm is not None:
                    with lock_tm:
                        activo = copy.deepcopy(getattr(telegram_manager, "sensor_activo", {}) or {})
                else:
                    activo = copy.deepcopy(getattr(telegram_manager, "sensor_activo", {}) or {})
                if callable(getattr(telegram_manager, "_opcion_tiempo_real_disponible", None)):
                    verificado = bool(telegram_manager._opcion_tiempo_real_disponible())
                if callable(getattr(telegram_manager, "_conversion_experimental_disponible", None)):
                    experimental = bool(telegram_manager._conversion_experimental_disponible())
                if callable(getattr(telegram_manager, "_hay_presencia_fisica_activa", None)):
                    presencia_fisica = bool(telegram_manager._hay_presencia_fisica_activa())
            except Exception:
                logger.exception("Error leyendo TelegramManager para dashboard.")

        # Combinar evidencia física del controlador
        presencia_real = bool(presencia_fisica or (senal_canal and not canal_en_ref))
        identidad_confirmada = bool(
            verificado
            and activo.get("identificacion_confirmada")
            and str(activo.get("sensor_id") or "").strip()
        )

        # Estado UI estricto de 3 niveles (Req 5)
        if presencia_real and identidad_confirmada:
            estado_ui = "sensor_confirmado"
            estado_ui_texto = "Sensor confirmado"
        elif presencia_real:
            estado_ui = "senal_sin_identificar"
            estado_ui_texto = "Señal sin identificar"
        else:
            estado_ui = "sin_sensor"
            estado_ui_texto = "Sin sensor"

        # Resolver datos del sensor SOLO si está confirmado en esta sesión (Req 1)
        sensor_id_activo = str(activo.get("sensor_id") or "").strip() if identidad_confirmada else ""
        info_activo = (
            _resolver_info_sensor(sensor_id=sensor_id_activo, activo=activo, telegram_manager=telegram_manager)
            if identidad_confirmada
            else {
                "sensor_id": "",
                "referencia": "No asignado",
                "magnitud": "Sin definir",
                "unidad_salida": "",
                "pin": canal_nombre or "GPIO32",
                "modelo": {},
                "formula_tipo": "",
                "ecuacion": "",
            }
        )

        # Obtener lectura viva SOLO cuando hay presencia física real (Req 2)
        raw_val = None
        raw_uni = ""
        fecha_lectura = ""
        origen_lectura = "ninguno"

        if estado_ui == "sensor_confirmado" and telegram_manager is not None:
            try:
                if callable(getattr(telegram_manager, "_obtener_lectura_actual_raw", None)):
                    rv, ru, meta = telegram_manager._obtener_lectura_actual_raw(incluir_metadata=True)
                    if rv is not None:
                        raw_val = rv
                        raw_uni = str(ru or "V")
                        fecha_lectura = str((meta or {}).get("fecha") or activo.get("ultima_lectura_fecha") or ahora_iso)
                        origen_lectura = str((meta or {}).get("origen") or "tiempo_real")
            except Exception:
                pass
            if raw_val is None and sensor_id_activo and sensor_manager is not None:
                try:
                    if callable(getattr(sensor_manager, "obtener_ultima_lectura", None)):
                        ul = sensor_manager.obtener_ultima_lectura(sensor_id_activo)
                        if isinstance(ul, dict) and not _es_lectura_en_referencia(ul, None):
                            raw_val = ul.get("valor")
                            raw_uni = str(ul.get("unidad") or "V")
                            fecha_lectura = str(ul.get("fecha") or ahora_iso)
                            origen_lectura = "sensor_manager_ultima"
                except Exception:
                    pass
        elif estado_ui == "senal_sin_identificar":
            if v_estado_mv is not None:
                raw_val = v_estado_mv
                raw_uni = "mV"
                fecha_lectura = fecha_estado or ahora_iso
                origen_lectura = "canal_sin_identificar"
            elif sensor_manager is not None and callable(getattr(sensor_manager, "obtener_lecturas_sin_asignar", None)):
                try:
                    pends = sensor_manager.obtener_lecturas_sin_asignar(limite=1) or []
                    if pends and isinstance(pends[-1], dict):
                        raw_val = pends[-1].get("valor")
                        raw_uni = str(pends[-1].get("unidad") or "V")
                        fecha_lectura = str(pends[-1].get("fecha") or ahora_iso)
                        origen_lectura = "pendientes_sin_identificar"
                except Exception:
                    pass

        voltaje_v, voltaje_mv = _normalizar_voltaje(raw_val, raw_uni)
        conv_num, conv_texto, conv_ok = (
            _convertir_con_modelo(raw_val, raw_uni, info_activo["modelo"], telegram_manager)
            if estado_ui == "sensor_confirmado"
            else (None, "", False)
        )

        # Catálogo unificado de sensores registrados + sensores en DB
        sensores_catalogo = []
        ids_en_catalogo = set()
        foto_activo_nombre = ""
        ref_activa = info_activo["referencia"] if identidad_confirmada else ""

        if telegram_manager is not None and callable(getattr(telegram_manager, "_listar_sensores_registrados_disponibles", None)):
            try:
                disponibles = telegram_manager._listar_sensores_registrados_disponibles() or []
                for idx, item in enumerate(disponibles, start=1):
                    if not isinstance(item, dict):
                        continue
                    foto_nom = _extraer_foto_item(item, telegram_manager=telegram_manager)
                    sid = str(item.get("sensor_id") or "").strip()
                    ref = str(item.get("referencia") or item.get("clave") or f"Sensor {idx}").strip()
                    if not foto_activo_nombre and foto_nom and identidad_confirmada:
                        if (sensor_id_activo and sid == sensor_id_activo) or (
                            ref_activa and ref.lower() == ref_activa.lower()
                        ):
                            foto_activo_nombre = foto_nom
                    lect_db = item.get("lectura_db") if isinstance(item.get("lectura_db"), dict) else {}
                    ficha = item.get("ficha") if isinstance(item.get("ficha"), dict) else {}
                    perfil = item.get("perfil_tecnico") if isinstance(item.get("perfil_tecnico"), dict) else {}
                    info_cat = _resolver_info_sensor(sensor_id=sid, referencia=ref, telegram_manager=telegram_manager)
                    if sid:
                        ids_en_catalogo.add(sid)
                    sensores_catalogo.append({
                        "indice": idx,
                        "sensor_id": sid,
                        "fuente": str(item.get("fuente") or "ficha_modelo"),
                        "referencia": ref,
                        "fabricante": str(item.get("fabricante") or ficha.get("fabricante") or ""),
                        "magnitud": info_cat["magnitud"] or str(item.get("magnitud") or ""),
                        "unidad_salida": info_cat["unidad_salida"],
                        "pin": str(item.get("pin") or ficha.get("canal_id") or "GPIO32"),
                        "ultima_lectura": lect_db.get("valor"),
                        "unidad": str(lect_db.get("unidad") or item.get("unidad") or ""),
                        "fecha_ultima_lectura": str(lect_db.get("fecha") or ""),
                        "foto_url": f"/api/dashboard/foto/{foto_nom}" if foto_nom else "",
                        "formula_tipo": info_cat["formula_tipo"],
                        "ecuacion": info_cat["ecuacion"],
                        "justificacion": str(perfil.get("justificacion") or ficha.get("descripcion") or "")[:450],
                    })
            except Exception:
                logger.exception("Error listando catálogo de sensores para dashboard.")

        # Añadir sensores presentes en SensorManager con historial que no estuvieran en el catálogo
        if sensor_manager is not None and callable(getattr(sensor_manager, "obtener_sensores", None)):
            try:
                todos_db = sensor_manager.obtener_sensores() or {}
                if isinstance(todos_db, dict):
                    for sid_db, reg_db in todos_db.items():
                        sid_clean = str(sid_db or "").strip()
                        if not sid_clean or sid_clean in ids_en_catalogo:
                            continue
                        info_db = _resolver_info_sensor(sensor_id=sid_clean, telegram_manager=telegram_manager)
                        sensores_catalogo.append({
                            "indice": len(sensores_catalogo) + 1,
                            "sensor_id": sid_clean,
                            "fuente": "sensor_db",
                            "referencia": info_db["referencia"] or sid_clean,
                            "fabricante": "",
                            "magnitud": info_db["magnitud"] or "",
                            "unidad_salida": info_db["unidad_salida"],
                            "pin": info_db["pin"] or "GPIO32",
                            "ultima_lectura": reg_db.get("valor") if isinstance(reg_db, dict) else None,
                            "unidad": str(reg_db.get("unidad") or "") if isinstance(reg_db, dict) else "",
                            "fecha_ultima_lectura": str(reg_db.get("fecha") or "") if isinstance(reg_db, dict) else "",
                            "foto_url": "",
                            "formula_tipo": info_db["formula_tipo"],
                            "ecuacion": info_db["ecuacion"],
                            "justificacion": "",
                        })
            except Exception:
                pass

        # Gestión del buffer vivo y congelación total de AMBAS curvas (Req 2)
        with buffer_lock:
            if estado_ui == "sensor_confirmado":
                # Si cambió de sensor confirmado o arranca nueva sesión, reiniciar trazo vivo
                if estado_vivo["sensor_id_trazo"] != sensor_id_activo or estado_vivo["grafica_congelada"]:
                    estado_vivo["buffer"].clear()
                    estado_vivo["ultima_firma"] = ""
                    estado_vivo["sensor_id_trazo"] = sensor_id_activo
                    estado_vivo["grafica_congelada"] = False
                    # Precargar solo los últimos puntos recientes de hoy (< 10 min) de este sensor para continuidad
                    if sensor_manager is not None and callable(getattr(sensor_manager, "obtener_historial", None)):
                        try:
                            hist_rec = sensor_manager.obtener_historial(sensor_id_activo) or []
                            corte = ahora_local - timedelta(minutes=10)
                            for h in hist_rec[-120:]:
                                if not isinstance(h, dict):
                                    continue
                                hv_v, hv_mv = _normalizar_voltaje(h.get("valor"), h.get("unidad"))
                                if hv_v is None or _es_lectura_en_referencia(h, hv_mv):
                                    continue
                                f_h = str(h.get("fecha") or h.get("timestamp") or "")
                                dt_h = _parsear_fecha_iso(f_h)
                                if dt_h is None or dt_h < corte:
                                    continue
                                hc_n, hc_t, _ = _convertir_con_modelo(
                                    h.get("valor"), h.get("unidad") or "V", info_activo["modelo"], telegram_manager
                                )
                                estado_vivo["buffer"].append({
                                    "fecha": f_h,
                                    "voltaje_v": hv_v,
                                    "voltaje_mv": hv_mv,
                                    "convertido_num": hc_n,
                                    "convertido_texto": hc_t,
                                })
                        except Exception:
                            pass

                # Agregar punto nuevo SOLO si es válido y no está en banda de referencia de desconexión
                if voltaje_v is not None and not canal_en_ref:
                    firma = f"{fecha_lectura}|{voltaje_v}|{conv_texto}"
                    if firma != estado_vivo["ultima_firma"] or len(estado_vivo["buffer"]) == 0:
                        estado_vivo["ultima_firma"] = firma
                        punto_nuevo = {
                            "fecha": fecha_lectura or ahora_iso,
                            "voltaje_v": voltaje_v,
                            "voltaje_mv": voltaje_mv,
                            "convertido_num": conv_num,
                            "convertido_texto": conv_texto,
                        }
                        estado_vivo["buffer"].append(punto_nuevo)
                        estado_vivo["meta_trazo"] = {
                            "sensor_id": sensor_id_activo,
                            "referencia": info_activo["referencia"],
                            "magnitud": info_activo["magnitud"],
                            "unidad_salida": info_activo["unidad_salida"],
                            "pin": info_activo["pin"],
                            "formula_tipo": info_activo["formula_tipo"],
                            "ecuacion": info_activo["ecuacion"],
                            "foto_url": f"/api/dashboard/foto/{foto_activo_nombre}" if foto_activo_nombre else "",
                            "ultimo_punto": copy.deepcopy(punto_nuevo),
                        }
                        # Actualizar «Último sensor conectado» persistente (Req 5)
                        nuevo_ultimo = {
                            "sensor_id": sensor_id_activo,
                            "referencia": info_activo["referencia"] or sensor_id_activo,
                            "magnitud": info_activo["magnitud"] or "",
                            "unidad_salida": info_activo["unidad_salida"] or "",
                            "voltaje_v": voltaje_v,
                            "voltaje_mv": voltaje_mv,
                            "valor_convertido_num": conv_num,
                            "valor_convertido_texto": conv_texto,
                            "fecha": fecha_lectura or ahora_iso,
                        }
                        cambio_ultimo = (
                            estado_vivo["ultimo_sensor"].get("sensor_id") != nuevo_ultimo["sensor_id"]
                            or estado_vivo["ultimo_sensor"].get("fecha") != nuevo_ultimo["fecha"]
                        )
                        estado_vivo["ultimo_sensor"] = nuevo_ultimo
                        if cambio_ultimo:
                            _guardar_json_seguro(ARCHIVO_ULTIMO_SENSOR, nuevo_ultimo)

            else:
                # Si había un trazo previo activo y se desconectó (o aún no se identifica nuevo sensor), CONGELAR AMBAS CURVAS
                if len(estado_vivo["buffer"]) > 0 and not estado_vivo["grafica_congelada"]:
                    # Depurar posible transitorio de desconexión (~142 mV) en los últimos 2 puntos
                    for _ in range(2):
                        if not estado_vivo["buffer"]:
                            break
                        ult = estado_vivo["buffer"][-1]
                        ult_mv = _a_float_seguro(ult.get("voltaje_mv"))
                        if ult_mv is not None and abs(ult_mv - REF_DESCONECTADO_MV) <= TOL_TRANSITORIO_DESCONEXION_MV:
                            estado_vivo["buffer"].pop()
                        else:
                            break
                    if len(estado_vivo["buffer"]) > 0:
                        estado_vivo["grafica_congelada"] = True
                        estado_vivo["meta_trazo"]["ultimo_punto"] = copy.deepcopy(estado_vivo["buffer"][-1])

            estado_vivo["prev_presencia"] = presencia_real
            historial_vivo = list(estado_vivo["buffer"])
            grafica_congelada = bool(estado_vivo["grafica_congelada"] and len(historial_vivo) > 0)
            meta_trazo = copy.deepcopy(estado_vivo["meta_trazo"]) if grafica_congelada else {}
            ultimo_sensor_info = copy.deepcopy(estado_vivo["ultimo_sensor"])

        # Si está congelada, conservar metadatos del trazo para que los ejes y unidades no se rompan
        ult_pt_congelado = meta_trazo.get("ultimo_punto") if isinstance(meta_trazo, dict) else None
        if grafica_congelada and isinstance(ult_pt_congelado, dict):
            grafica_magnitud = meta_trazo.get("magnitud") or "Magnitud física"
            grafica_unidad = meta_trazo.get("unidad_salida") or ""
            grafica_referencia = meta_trazo.get("referencia") or "Sensor anterior"
            grafica_pin = meta_trazo.get("pin") or "GPIO32"
        else:
            grafica_magnitud = info_activo["magnitud"] or "Magnitud física"
            grafica_unidad = info_activo["unidad_salida"] or ""
            grafica_referencia = info_activo["referencia"]
            grafica_pin = info_activo["pin"] or "GPIO32"

        # En KPI de voltaje: si está desconectado, no contaminar la gráfica; mostrar último valor congelado o pin en referencia
        kpi_voltaje_v = voltaje_v
        kpi_voltaje_mv = voltaje_mv
        if estado_ui == "sin_sensor":
            if grafica_congelada and isinstance(ult_pt_congelado, dict):
                kpi_voltaje_v = ult_pt_congelado.get("voltaje_v")
                kpi_voltaje_mv = ult_pt_congelado.get("voltaje_mv")
            else:
                kpi_voltaje_v = None
                kpi_voltaje_mv = v_estado_mv

        return JSONResponse({
            "timestamp_utc": ahora_iso,
            "dashboard_url": obtener_url_dashboard(config),
            "mqtt_conectado": mqtt_ok,
            "dispositivos": dispositivos,
            "canales": estados_canales,
            "ultimo_sensor_conectado": ultimo_sensor_info,
            "sensor_activo": {
                "estado_ui": estado_ui,
                "estado_ui_texto": estado_ui_texto,
                "modo": "verificado" if estado_ui == "sensor_confirmado" else ("sin_identificar" if estado_ui == "senal_sin_identificar" else "en_espera"),
                "verificado": estado_ui == "sensor_confirmado",
                "experimental": False,
                "conectado": presencia_real,
                "presencia_fisica": presencia_real,
                "grafica_congelada": grafica_congelada,
                "origen_lectura": origen_lectura,
                "sensor_id": sensor_id_activo,
                "referencia": info_activo["referencia"] if identidad_confirmada else ("Señal sin identificar" if estado_ui == "senal_sin_identificar" else "No asignado"),
                "magnitud": info_activo["magnitud"] if identidad_confirmada else "Sin definir",
                "unidad_salida": info_activo["unidad_salida"] if identidad_confirmada else "",
                "pin": info_activo["pin"] or "GPIO32",
                "formula_tipo": info_activo["formula_tipo"] if identidad_confirmada else "",
                "ecuacion": info_activo["ecuacion"] if identidad_confirmada else "",
                "valor_raw": _a_float_seguro(raw_val),
                "unidad_raw": raw_uni,
                "voltaje_v": kpi_voltaje_v,
                "voltaje_mv": kpi_voltaje_mv,
                "voltaje_canal_mv": v_estado_mv,
                "valor_convertido_num": (
                    conv_num
                    if estado_ui == "sensor_confirmado"
                    else (ult_pt_congelado.get("convertido_num") if grafica_congelada and isinstance(ult_pt_congelado, dict) else None)
                ),
                "valor_convertido_texto": (
                    conv_texto
                    if estado_ui == "sensor_confirmado"
                    else (ult_pt_congelado.get("convertido_texto") or "" if grafica_congelada and isinstance(ult_pt_congelado, dict) else "")
                ),
                "conversion_ok": bool(
                    conv_ok
                    if estado_ui == "sensor_confirmado"
                    else (grafica_congelada and isinstance(ult_pt_congelado, dict) and ult_pt_congelado.get("convertido_num") is not None)
                ),
                "fecha_lectura": (
                    fecha_lectura
                    if estado_ui == "sensor_confirmado"
                    else (ult_pt_congelado.get("fecha") or "" if grafica_congelada and isinstance(ult_pt_congelado, dict) else fecha_lectura)
                ),
                "foto_url": f"/api/dashboard/foto/{foto_activo_nombre}" if foto_activo_nombre else "",
                "grafica_meta": {
                    "referencia": grafica_referencia,
                    "magnitud": grafica_magnitud,
                    "unidad_salida": grafica_unidad,
                    "pin": grafica_pin,
                },
                "historial": historial_vivo,
            },
            "sensores_registrados": sensores_catalogo,
            "eventos": eventos,
        })

    logger.info("Dashboard web de Mayrin v2 montado en /dashboard (API: /api/dashboard/estado)")


DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="es">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Mayrin — Panel de Instrumentación</title>
  <script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.4/dist/chart.umd.min.js"></script>
  <style>
    :root {
      --bg: #0b1120;
      --panel: #111827;
      --panel-2: #172033;
      --border: #243047;
      --text: #e5e7eb;
      --muted: #94a3b8;
      --accent: #38bdf8;
      --accent-2: #a78bfa;
      --ok: #22c55e;
      --warn: #f59e0b;
      --err: #ef4444;
      --radius: 14px;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Inter, sans-serif;
      background: radial-gradient(circle at top right, #16223a 0%, var(--bg) 52%);
      color: var(--text);
      min-height: 100vh;
    }
    .wrap { max-width: 1400px; margin: 0 auto; padding: 18px 20px 44px; }

    /* Topbar */
    .topbar {
      display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
      gap: 12px; padding: 14px 18px; background: rgba(17, 24, 39, 0.92);
      border: 1px solid var(--border); border-radius: var(--radius);
      backdrop-filter: blur(8px); margin-bottom: 16px;
    }
    .brand { display: flex; align-items: center; gap: 12px; }
    .brand-icon {
      width: 38px; height: 38px; border-radius: 10px;
      background: linear-gradient(135deg, #0ea5e9, #6366f1);
      display: grid; place-items: center; font-weight: 800; font-size: 18px; color: #fff;
    }
    .brand h1 { margin: 0; font-size: 18px; letter-spacing: 0.2px; }
    .brand p { margin: 2px 0 0; font-size: 12px; color: var(--muted); }
    .status-pills { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
    .pill {
      display: inline-flex; align-items: center; gap: 7px; padding: 6px 11px;
      border-radius: 999px; background: var(--panel-2); border: 1px solid var(--border);
      font-size: 12px; font-weight: 600; color: var(--text);
    }
    .dot { width: 9px; height: 9px; border-radius: 50%; background: #64748b; }
    .dot.ok { background: var(--ok); box-shadow: 0 0 8px rgba(34,197,94,0.65); }
    .dot.warn { background: var(--warn); box-shadow: 0 0 8px rgba(245,158,11,0.7); animation: pulseDot 1.6s infinite; }
    .dot.err { background: var(--err); box-shadow: 0 0 8px rgba(239,68,68,0.65); }
    @keyframes pulseDot { 0%,100% { opacity: 1; } 50% { opacity: 0.4; } }

    /* Toast lateral */
    .toast-container {
      position: fixed; top: 18px; right: 18px; z-index: 9999;
      display: flex; flex-direction: column; gap: 10px; max-width: 340px; pointer-events: none;
    }
    .toast {
      pointer-events: auto; background: rgba(15, 23, 42, 0.96);
      border: 1px solid var(--border); border-left: 4px solid var(--accent);
      border-radius: 12px; padding: 11px 13px 13px; box-shadow: 0 12px 30px rgba(0,0,0,0.45);
      display: flex; flex-direction: column; gap: 4px; position: relative; overflow: hidden;
      animation: toastIn 0.28s ease-out forwards;
    }
    .toast.ok { border-left-color: var(--ok); }
    .toast.warn { border-left-color: var(--warn); }
    .toast.err { border-left-color: var(--err); }
    .toast.closing { animation: toastOut 0.28s ease-in forwards; }
    .toast-head { display: flex; justify-content: space-between; align-items: center; gap: 8px; }
    .toast-title { font-size: 13px; font-weight: 700; color: #f8fafc; }
    .toast-close {
      background: transparent; border: none; color: var(--muted); cursor: pointer;
      font-size: 16px; line-height: 1; padding: 0 2px;
    }
    .toast-body { font-size: 12px; color: #cbd5e1; line-height: 1.35; }
    .toast-bar {
      position: absolute; bottom: 0; left: 0; height: 3px; width: 100%;
      background: rgba(56, 189, 248, 0.65); transform-origin: left;
      animation: toastBar 6.5s linear forwards;
    }
    .toast.ok .toast-bar { background: var(--ok); }
    .toast.warn .toast-bar { background: var(--warn); }
    .toast.err .toast-bar { background: var(--err); }
    @keyframes toastIn { from { opacity: 0; transform: translateX(30px); } to { opacity: 1; transform: translateX(0); } }
    @keyframes toastOut { from { opacity: 1; transform: translateX(0); } to { opacity: 0; transform: translateX(30px); } }
    @keyframes toastBar { from { transform: scaleX(1); } to { transform: scaleX(0); } }

    /* Grids & Cards */
    .kpi-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 14px; margin-bottom: 16px; }
    .main-grid { display: grid; grid-template-columns: 2fr 1fr; gap: 16px; margin-bottom: 16px; }
    .bottom-grid { display: grid; grid-template-columns: 1.25fr 1fr; gap: 16px; margin-top: 16px; }
    @media (max-width: 1120px) {
      .kpi-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
      .main-grid, .bottom-grid { grid-template-columns: 1fr; }
    }
    @media (max-width: 620px) { .kpi-grid { grid-template-columns: 1fr; } }

    .card {
      background: var(--panel); border: 1px solid var(--border);
      border-radius: var(--radius); padding: 16px;
    }
    .card-head {
      display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
      gap: 10px; margin-bottom: 12px;
    }
    .card-title { margin: 0; font-size: 14px; font-weight: 700; color: #f8fafc; }
    .kpi-label { font-size: 11px; text-transform: uppercase; letter-spacing: 0.6px; color: var(--muted); font-weight: 700; }
    .kpi-value { font-size: 26px; font-weight: 800; margin: 6px 0 4px; color: #fff; line-height: 1.15; }
    .kpi-sub { font-size: 12px; color: var(--muted); line-height: 1.35; }

    .badge {
      display: inline-flex; align-items: center; gap: 5px; padding: 3px 9px;
      border-radius: 999px; font-size: 11px; font-weight: 700;
    }
    .badge.ok { background: rgba(34,197,94,0.16); color: #86efac; border: 1px solid rgba(34,197,94,0.35); }
    .badge.warn { background: rgba(245,158,11,0.16); color: #fcd34d; border: 1px solid rgba(245,158,11,0.38); }
    .badge.info { background: rgba(148,163,184,0.16); color: #cbd5e1; border: 1px solid rgba(148,163,184,0.35); }
    .badge.freeze { background: rgba(56,189,248,0.14); color: #7dd3fc; border: 1px solid rgba(56,189,248,0.4); }

    .progress-track { width: 100%; height: 7px; border-radius: 999px; background: #1e293b; overflow: hidden; margin-top: 8px; }
    .progress-fill { height: 100%; width: 0%; background: linear-gradient(90deg, #38bdf8, #a78bfa); transition: width 0.25s ease; }

    /* Controls & Buttons */
    .toolbar { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }
    .btn {
      background: var(--panel-2); color: var(--text); border: 1px solid var(--border);
      border-radius: 9px; padding: 6px 11px; font-size: 12px; font-weight: 600;
      cursor: pointer; transition: all 0.15s ease; display: inline-flex; align-items: center; gap: 5px;
    }
    .btn:hover { border-color: var(--accent); color: #fff; }
    .btn.active { background: rgba(56,189,248,0.18); border-color: var(--accent); color: #e0f2fe; }
    .btn.primary { background: #0284c7; border-color: #38bdf8; color: #fff; }
    .btn.primary:hover { background: #0369a1; }
    .btn.icon { padding: 5px 9px; min-width: 30px; justify-content: center; font-weight: 700; }
    .btn.highlight { background: rgba(245,158,11,0.2); border-color: var(--warn); color: #fde68a; }

    select, input[type="datetime-local"] {
      background: var(--panel-2); color: var(--text); border: 1px solid var(--border);
      border-radius: 9px; padding: 6px 10px; font-size: 12px; outline: none;
    }
    select:focus, input[type="datetime-local"]:focus { border-color: var(--accent); }

    .freeze-banner {
      display: none; align-items: center; justify-content: space-between; gap: 10px;
      padding: 8px 12px; border-radius: 10px; margin-bottom: 10px;
      background: rgba(56,189,248,0.1); border: 1px solid rgba(56,189,248,0.35);
      color: #bae6fd; font-size: 12px;
    }
    .freeze-banner.show { display: flex; }

    .chart-box { position: relative; height: 305px; width: 100%; }
    .chart-box.hist { height: 290px; }
    .chart-overlay-empty {
      position: absolute; inset: 0; display: none; align-items: center; justify-content: center;
      color: var(--muted); font-size: 13px; background: rgba(11,17,32,0.55); border-radius: 10px;
      text-align: center; padding: 16px;
    }
    .chart-overlay-empty.show { display: flex; }

    /* Ficha técnica */
    .foto-activo {
      width: 100%; max-height: 155px; object-fit: cover; border-radius: 10px;
      border: 1px solid var(--border); margin-bottom: 10px; display: none;
    }
    .meta-list { list-style: none; padding: 0; margin: 0; }
    .meta-list li {
      display: flex; justify-content: space-between; align-items: flex-start; gap: 10px;
      padding: 7px 0; border-bottom: 1px dashed rgba(148,163,184,0.16); font-size: 12.5px;
    }
    .meta-list li:last-child { border-bottom: none; }
    .meta-list li > span:first-child { color: var(--muted); flex-shrink: 0; }
    .meta-list code {
      background: #0f172a; padding: 2px 6px; border-radius: 6px; color: #bae6fd;
      font-size: 11.5px; word-break: break-word; text-align: right;
    }

    /* Historial controls */
    .hist-filters {
      display: flex; flex-wrap: wrap; gap: 8px; align-items: center;
      padding: 10px 12px; background: rgba(23, 32, 51, 0.7);
      border: 1px solid var(--border); border-radius: 11px; margin-bottom: 10px;
    }
    .hist-summary {
      display: flex; flex-wrap: wrap; gap: 14px; font-size: 12px; color: var(--muted);
      margin: 6px 0 10px;
    }
    .hist-summary strong { color: #f8fafc; }

    /* Catálogo y Eventos */
    .catalog-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(225px, 1fr)); gap: 10px; }
    .sensor-card {
      background: var(--panel-2); border: 1px solid var(--border); border-radius: 11px;
      padding: 11px; cursor: pointer; transition: border-color 0.15s ease, transform 0.12s ease;
    }
    .sensor-card:hover { border-color: var(--accent); transform: translateY(-1px); }
    .sensor-card img { width: 100%; height: 95px; object-fit: cover; border-radius: 8px; margin-bottom: 8px; }
    .sensor-card h4 { margin: 0 0 4px; font-size: 13.5px; color: #f8fafc; }
    .sensor-card .sub { font-size: 11.5px; color: var(--muted); margin-bottom: 6px; }
    .event-list { max-height: 310px; overflow-y: auto; display: flex; flex-direction: column; gap: 7px; }
    .event-item {
      padding: 8px 10px; border-radius: 9px; background: var(--panel-2);
      border: 1px solid var(--border); font-size: 12px;
    }
    .event-item .ev-top { display: flex; justify-content: space-between; gap: 8px; margin-bottom: 3px; }
    .event-item .ev-time { color: var(--muted); font-size: 11px; }
    .empty { color: var(--muted); font-size: 12.5px; padding: 14px; text-align: center; }

    /* Modal */
    .modal-bg {
      position: fixed; inset: 0; background: rgba(2, 6, 23, 0.72);
      display: none; align-items: center; justify-content: center; z-index: 9000; padding: 16px;
    }
    .modal-bg.open { display: flex; }
    .modal-box {
      background: var(--panel); border: 1px solid var(--border); border-radius: 14px;
      width: 100%; max-width: 560px; max-height: 88vh; overflow-y: auto; padding: 18px;
    }
  </style>
</head>
<body>
  <div class="toast-container" id="toastContainer"></div>

  <div class="wrap">
    <header class="topbar">
      <div class="brand">
        <div class="brand-icon">M</div>
        <div>
          <h1>Mayrin — Panel de Instrumentación</h1>
          <p>Monitoreo físico en vivo, congelación por desconexión e historial por sesiones</p>
        </div>
      </div>
      <div class="status-pills">
        <span class="pill"><span id="dotMqtt" class="dot"></span><span id="txtMqtt">MQTT ...</span></span>
        <span class="pill"><span id="dotEsp" class="dot"></span><span id="txtEsp">ESP32 ...</span></span>
        <span class="pill"><span id="dotEstadoSensor" class="dot"></span><span id="txtEstadoSensor">Sin sensor</span></span>
        <span class="pill" id="relojVivo">--:--:--</span>
      </div>
    </header>

    <section class="kpi-grid">
      <div class="card">
        <div class="card-head" style="margin-bottom:4px;">
          <span class="kpi-label">Magnitud Física</span>
          <span id="badgeEstadoSensor" class="badge info">SIN SENSOR</span>
        </div>
        <div class="kpi-value" id="kpiMagnitud">—</div>
        <div class="kpi-sub" id="kpiMagnitudSub">Esperando sensor confirmado en Telegram</div>
      </div>

      <div class="card">
        <div class="card-head" style="margin-bottom:4px;">
          <span class="kpi-label">Señal Eléctrica ADC</span>
          <span class="badge info" id="kpiPin">GPIO32</span>
        </div>
        <div class="kpi-value" id="kpiVoltaje">—</div>
        <div class="kpi-sub" id="kpiVoltajeSub">Referencia desconectado ~142 mV</div>
        <div class="progress-track"><div id="barVoltaje" class="progress-fill"></div></div>
      </div>

      <div class="card">
        <div class="kpi-label">Sensor Activo (Sesión actual)</div>
        <div class="kpi-value" id="kpiSensor" style="font-size:21px;">No asignado</div>
        <div class="kpi-sub" id="kpiSensorSub">Al reiniciar arranca en No asignado hasta confirmar en Telegram</div>
      </div>

      <div class="card">
        <div class="kpi-label">Último Sensor Conectado</div>
        <div class="kpi-value" id="kpiUltimoSensor" style="font-size:20px;">Ninguno aún</div>
        <div class="kpi-sub" id="kpiUltimoHora">Hora: —</div>
        <div class="kpi-sub" id="kpiUltimoLectura" style="color:#bae6fd;margin-top:2px;">Última lectura válida: —</div>
      </div>
    </section>

    <section class="main-grid">
      <div class="card">
        <div class="card-head">
          <div>
            <h2 class="card-title">Gráfica Principal en Tiempo Real</h2>
            <span id="badgeZoomVivo" class="badge info" style="margin-top:4px;">En vivo · Auto-seguimiento</span>
          </div>
          <div class="toolbar">
            <button id="btnSerieMag" class="btn active" onclick="cambiarSerieVivo('magnitud')">Magnitud física</button>
            <button id="btnSerieVolt" class="btn" onclick="cambiarSerieVivo('voltaje')">Voltaje (V)</button>
            <button class="btn icon" title="Acercar" onclick="zoomVivo(+1)">+</button>
            <button class="btn icon" title="Alejar" onclick="zoomVivo(-1)">−</button>
            <button class="btn icon" title="Desplazar atrás" onclick="panVivo(-1)">◀</button>
            <button class="btn icon" title="Desplazar adelante" onclick="panVivo(+1)">▶</button>
            <button id="btnZoomReset" class="btn" onclick="resetZoomVivo()">Restablecer / Seguir en vivo</button>
            <button class="btn" onclick="exportarCsvVivo()">⬇ CSV</button>
          </div>
        </div>

        <div id="bannerCongelado" class="freeze-banner">
          <span>⏸ <strong>Gráfica congelada (sensor desconectado):</strong> tanto Magnitud física como Voltaje se mantienen en la última lectura válida; el voltaje de referencia (~142 mV) no entra en las curvas.</span>
        </div>

        <div class="chart-box">
          <canvas id="graficaViva"></canvas>
          <div id="vivoEmpty" class="chart-overlay-empty">Sin lecturas en esta sesión. Conecta un sensor y confírmalo en Telegram para iniciar la gráfica.</div>
        </div>
      </div>

      <div class="card">
        <div class="card-head">
          <h2 class="card-title">Ficha Técnica del Sensor Activo</h2>
        </div>
        <img id="fotoActivo" class="foto-activo" alt="Foto del sensor activo" />
        <ul id="metaActivo" class="meta-list"></ul>
      </div>
    </section>

    <section class="card">
      <div class="card-head">
        <div>
          <h2 class="card-title">Historial de Gráficas Pasadas</h2>
          <span id="badgeZoomHist" class="badge info" style="margin-top:4px;">Vista completa del tramo</span>
        </div>
        <div class="toolbar">
          <button id="btnHistMag" class="btn active" onclick="cambiarSerieHist('magnitud')">Magnitud física</button>
          <button id="btnHistVolt" class="btn" onclick="cambiarSerieHist('voltaje')">Voltaje (V)</button>
          <button class="btn icon" title="Acercar historial" onclick="zoomHist(+1)">+</button>
          <button class="btn icon" title="Alejar historial" onclick="zoomHist(-1)">−</button>
          <button class="btn icon" title="Desplazar atrás" onclick="panHist(-1)">◀</button>
          <button class="btn icon" title="Desplazar adelante" onclick="panHist(+1)">▶</button>
          <button class="btn" onclick="resetZoomHist()">Restablecer</button>
          <button class="btn primary" onclick="exportarCsvHistorial()">⬇ Exportar CSV del tramo</button>
        </div>
      </div>

      <div class="hist-filters">
        <label style="font-size:12px;color:var(--muted);">Sensor:</label>
        <select id="histSensorSelect" onchange="cargarHistorial()"></select>

        <button class="btn hist-rango active" data-rango="15m" onclick="seleccionarRangoRapido('15m')">15 min</button>
        <button class="btn hist-rango" data-rango="1h" onclick="seleccionarRangoRapido('1h')">1 h</button>
        <button class="btn hist-rango" data-rango="hoy" onclick="seleccionarRangoRapido('hoy')">Hoy</button>
        <button class="btn hist-rango" data-rango="todo" onclick="seleccionarRangoRapido('todo')">Todo</button>

        <label style="font-size:12px;color:var(--muted);">Desde:</label>
        <input id="histDesde" type="datetime-local" />
        <label style="font-size:12px;color:var(--muted);">Hasta:</label>
        <input id="histHasta" type="datetime-local" />
        <button class="btn" onclick="aplicarRangoFechas()">Aplicar fechas</button>

        <label style="font-size:12px;color:var(--muted);">Sesión:</label>
        <select id="histSesionSelect" onchange="aplicarFiltroSesion()" style="max-width:340px;">
          <option value="todas">Todas las sesiones del filtro</option>
        </select>
      </div>

      <div id="histResumen" class="hist-summary">Selecciona un sensor registrado para consultar sus sesiones anteriores.</div>

      <div class="chart-box hist">
        <canvas id="graficaHistorial"></canvas>
        <div id="histEmpty" class="chart-overlay-empty show">No hay lecturas en el rango seleccionado. Prueba cambiar el filtro rápido (ej. «Todo») o seleccionar otro sensor.</div>
      </div>
    </section>

    <section class="bottom-grid">
      <div class="card">
        <div class="card-head">
          <h2 class="card-title">Sensores Registrados en Memoria</h2>
          <span class="badge info" id="countCatalogo">0</span>
        </div>
        <div id="catalogoSensores" class="catalog-grid"></div>
      </div>

      <div class="card">
        <div class="card-head">
          <h2 class="card-title">Eventos Recientes</h2>
        </div>
        <div id="listaEventos" class="event-list"></div>
      </div>
    </section>
  </div>

  <div id="modalSensor" class="modal-bg" onclick="if(event.target===this) cerrarModal()">
    <div class="modal-box">
      <div class="card-head">
        <h3 id="modalTitulo" class="card-title">Detalle del sensor</h3>
        <button class="btn" onclick="cerrarModal()">Cerrar</button>
      </div>
      <img id="modalFoto" class="foto-activo" alt="Foto del sensor" />
      <ul id="modalMeta" class="meta-list"></ul>
      <div style="margin-top:12px;display:flex;justify-content:flex-end;">
        <button id="btnVerEnHistorial" class="btn primary">Ver historial en el explorador</button>
      </div>
    </div>
  </div>

  <script>
    let chartVivo = null;
    let chartHist = null;
    let ultimoEstado = null;
    let serieVivo = 'magnitud';
    let serieHist = 'magnitud';
    let rangoHistActual = 'hoy';

    // Estado de zoom persistente (no se pierde al refrescar cada 2 s)
    let datosVivosCompletos = [];
    let metaVivoActual = { referencia: '', magnitud: 'Magnitud física', unidad_salida: '', pin: 'GPIO32' };
    let zoomVivoState = { followLive: true, startIdx: 0, endIdx: 0 };

    // Estado del explorador histórico
    let histRespuesta = null;
    let histPuntosFiltrados = [];
    let zoomHistState = { zoomed: false, startIdx: 0, endIdx: 0 };
    let historialInicialCargado = false;

    // Detección de transiciones para Toast lateral
    let prevEstadoUi = null;
    let prevSensorConfirmadoId = '';

    function escHtml(v) {
      return String(v ?? '')
        .replace(/&/g, '&amp;').replace(/</g, '&lt;')
        .replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#39;');
    }

    function fmtHora(iso) {
      if (!iso) return '—';
      const d = new Date(iso);
      if (Number.isNaN(d.getTime())) return String(iso);
      return d.toLocaleTimeString('es-CO', { hour: 'numeric', minute: '2-digit', second: '2-digit', hour12: true });
    }

    function fmtFechaHora(iso) {
      if (!iso) return '—';
      const d = new Date(iso);
      if (Number.isNaN(d.getTime())) return String(iso);
      return d.toLocaleString('es-CO', {
        day: '2-digit', month: 'short', hour: 'numeric', minute: '2-digit', second: '2-digit', hour12: true
      });
    }

    function fmtDuracion(seg) {
      const s = Math.max(0, Math.round(seg || 0));
      if (s < 60) return `${s} s`;
      const m = Math.floor(s / 60);
      const r = s % 60;
      if (m < 60) return `${m} min ${r} s`;
      const h = Math.floor(m / 60);
      return `${h} h ${m % 60} min`;
    }

    function actualizarReloj() {
      document.getElementById('relojVivo').textContent = new Date().toLocaleTimeString('es-CO', {
        hour: 'numeric', minute: '2-digit', second: '2-digit', hour12: true
      });
    }

    // Notificación emergente lateral con autocierre tras 6.5 s (Req 5)
    function mostrarToast(titulo, mensaje, tipo = 'info', duracionMs = 6500) {
      const cont = document.getElementById('toastContainer');
      const el = document.createElement('div');
      el.className = `toast ${tipo}`;
      el.innerHTML = `
        <div class="toast-head">
          <span class="toast-title">${escHtml(titulo)}</span>
          <button class="toast-close" aria-label="Cerrar">&times;</button>
        </div>
        <div class="toast-body">${escHtml(mensaje)}</div>
        <div class="toast-bar" style="animation-duration:${duracionMs}ms;"></div>
      `;
      const cerrar = () => {
        if (el.classList.contains('closing')) return;
        el.classList.add('closing');
        setTimeout(() => el.remove(), 290);
      };
      el.querySelector('.toast-close').onclick = cerrar;
      cont.appendChild(el);
      setTimeout(cerrar, duracionMs);
    }

    function crearChartBase(canvasId, color) {
      if (typeof Chart === 'undefined') return null;
      const ctx = document.getElementById(canvasId).getContext('2d');
      return new Chart(ctx, {
        type: 'line',
        data: {
          labels: [],
          datasets: [{
            label: '',
            data: [],
            borderColor: color,
            backgroundColor: 'rgba(56,189,248,0.14)',
            borderWidth: 2,
            fill: true,
            tension: 0.22,
            pointRadius: 2,
            pointHoverRadius: 5,
            spanGaps: true,
          }]
        },
        options: {
          responsive: true,
          maintainAspectRatio: false,
          animation: false,
          interaction: { mode: 'index', intersect: false },
          plugins: {
            legend: { display: false },
            tooltip: {
              backgroundColor: 'rgba(15, 23, 42, 0.94)',
              borderColor: '#334155',
              borderWidth: 1,
            }
          },
          scales: {
            x: {
              ticks: { color: '#94a3b8', maxTicksLimit: 9, font: { size: 11 } },
              grid: { color: 'rgba(148,163,184,0.08)' },
              title: { display: true, text: 'Hora (AM / PM)', color: '#94a3b8', font: { size: 11 } }
            },
            y: {
              ticks: { color: '#94a3b8', font: { size: 11 } },
              grid: { color: 'rgba(148,163,184,0.10)' },
              title: { display: true, text: 'Valor', color: '#cbd5e1', font: { size: 12, weight: '600' } }
            }
          }
        }
      });
    }

    function pintarVentanaChart(chart, puntos, modoSerie, meta, startIdx, endIdx, mostrarFecha) {
      if (!chart) return;
      const n = puntos.length;
      if (n === 0) {
        chart.data.labels = [];
        chart.data.datasets[0].data = [];
        chart.update('none');
        return;
      }
      const s = Math.max(0, Math.min(startIdx, n - 1));
      const e = Math.max(s, Math.min(endIdx, n - 1));
      const slice = puntos.slice(s, e + 1);

      const tieneMag = slice.some(p => p.convertido_num !== null && p.convertido_num !== undefined);
      const usarMag = (modoSerie === 'magnitud') && tieneMag;

      const labels = slice.map(p => mostrarFecha ? fmtFechaHora(p.fecha) : fmtHora(p.fecha));
      const valores = slice.map(p => usarMag ? p.convertido_num : p.voltaje_v);

      const tituloY = usarMag
        ? `${meta.magnitud || 'Magnitud física'}${meta.unidad_salida ? ' (' + meta.unidad_salida + ')' : ''}`
        : `Voltaje ADC ${meta.pin || 'GPIO32'} (V)`;

      const ds = chart.data.datasets[0];
      ds.label = tituloY;
      ds.data = valores;
      ds.borderColor = usarMag ? '#38bdf8' : '#a78bfa';
      ds.backgroundColor = usarMag ? 'rgba(56,189,248,0.14)' : 'rgba(167,139,250,0.15)';
      ds.pointRadius = slice.length > 90 ? 0 : 2.2;

      chart.data.labels = labels;
      chart.options.scales.y.title.text = tituloY;
      chart.update('none');
    }

    // ---- Controles de Zoom Gráfica Viva (Req 4) ----
    function actualizarBadgeZoomVivo() {
      const badge = document.getElementById('badgeZoomVivo');
      const btnReset = document.getElementById('btnZoomReset');
      const n = datosVivosCompletos.length;
      if (zoomVivoState.followLive || n <= 1) {
        badge.className = 'badge info';
        badge.textContent = ultimoEstado && ultimoEstado.sensor_activo && ultimoEstado.sensor_activo.grafica_congelada
          ? 'Congelada · Vista completa'
          : 'En vivo · Auto-seguimiento';
        btnReset.classList.remove('highlight');
      } else {
        const win = Math.max(1, zoomVivoState.endIdx - zoomVivoState.startIdx + 1);
        const factor = (n / win).toFixed(1);
        badge.className = 'badge warn';
        badge.textContent = `Zoom ${factor}x · Ventana fija (${win}/${n} pts)`;
        btnReset.classList.add('highlight');
      }
    }

    function zoomVivo(dir) {
      const n = datosVivosCompletos.length;
      if (n < 4) return;
      if (zoomVivoState.followLive) {
        zoomVivoState.startIdx = 0;
        zoomVivoState.endIdx = n - 1;
      }
      const curWin = zoomVivoState.endIdx - zoomVivoState.startIdx + 1;
      const center = Math.floor((zoomVivoState.startIdx + zoomVivoState.endIdx) / 2);
      const nuevoWin = dir > 0
        ? Math.max(5, Math.floor(curWin * 0.65))
        : Math.min(n, Math.ceil(curWin * 1.5));

      let s = Math.max(0, center - Math.floor(nuevoWin / 2));
      let e = s + nuevoWin - 1;
      if (e >= n) { e = n - 1; s = Math.max(0, e - nuevoWin + 1); }

      zoomVivoState.followLive = false;
      zoomVivoState.startIdx = s;
      zoomVivoState.endIdx = e;
      actualizarBadgeZoomVivo();
      pintarVentanaChart(chartVivo, datosVivosCompletos, serieVivo, metaVivoActual, s, e, false);
    }

    function panVivo(dir) {
      const n = datosVivosCompletos.length;
      if (n < 4 || zoomVivoState.followLive) return;
      const win = zoomVivoState.endIdx - zoomVivoState.startIdx + 1;
      const paso = Math.max(2, Math.floor(win * 0.25)) * dir;
      let s = zoomVivoState.startIdx + paso;
      let e = zoomVivoState.endIdx + paso;
      if (s < 0) { s = 0; e = Math.min(n - 1, win - 1); }
      if (e >= n) { e = n - 1; s = Math.max(0, e - win + 1); }
      zoomVivoState.startIdx = s;
      zoomVivoState.endIdx = e;
      actualizarBadgeZoomVivo();
      pintarVentanaChart(chartVivo, datosVivosCompletos, serieVivo, metaVivoActual, s, e, false);
    }

    function resetZoomVivo() {
      zoomVivoState.followLive = true;
      zoomVivoState.startIdx = 0;
      zoomVivoState.endIdx = Math.max(0, datosVivosCompletos.length - 1);
      actualizarBadgeZoomVivo();
      pintarVentanaChart(chartVivo, datosVivosCompletos, serieVivo, metaVivoActual, 0, zoomVivoState.endIdx, false);
    }

    function cambiarSerieVivo(nueva) {
      serieVivo = nueva;
      document.getElementById('btnSerieMag').classList.toggle('active', nueva === 'magnitud');
      document.getElementById('btnSerieVolt').classList.toggle('active', nueva === 'voltaje');
      const s = zoomVivoState.followLive ? 0 : zoomVivoState.startIdx;
      const e = zoomVivoState.followLive ? Math.max(0, datosVivosCompletos.length - 1) : zoomVivoState.endIdx;
      pintarVentanaChart(chartVivo, datosVivosCompletos, serieVivo, metaVivoActual, s, e, false);
    }

    // ---- Render Principal ----
    function procesarNotificacionesTransicion(sa) {
      const estadoActual = sa.estado_ui || 'sin_sensor';
      const sidActual = sa.sensor_id || '';
      if (prevEstadoUi === null) {
        prevEstadoUi = estadoActual;
        prevSensorConfirmadoId = sidActual;
        return;
      }
      if (estadoActual !== prevEstadoUi) {
        if (estadoActual === 'senal_sin_identificar') {
          mostrarToast('Sensor conectado', `Señal detectada en ${sa.pin || 'GPIO32'}. Confirma el modelo en Telegram.`, 'warn');
        } else if (estadoActual === 'sensor_confirmado') {
          mostrarToast('Sensor confirmado', `${sa.referencia} (${sa.sensor_id}) activo en tiempo real.`, 'ok');
        } else if (estadoActual === 'sin_sensor' && (prevEstadoUi === 'sensor_confirmado' || prevEstadoUi === 'senal_sin_identificar')) {
          mostrarToast('Sensor desconectado', 'Ambas curvas quedaron congeladas en la última lectura válida.', 'err');
        }
      } else if (estadoActual === 'sensor_confirmado' && sidActual && prevSensorConfirmadoId && sidActual !== prevSensorConfirmadoId) {
        mostrarToast('Cambio de sensor', `Nuevo sensor activo: ${sa.referencia} (${sidActual}).`, 'ok');
      }
      prevEstadoUi = estadoActual;
      prevSensorConfirmadoId = sidActual;
    }

    function renderEstado(data) {
      ultimoEstado = data;
      const sa = data.sensor_activo || {};
      const ult = data.ultimo_sensor_conectado || {};
      procesarNotificacionesTransicion(sa);

      // Barra superior
      document.getElementById('dotMqtt').className = 'dot ' + (data.mqtt_conectado ? 'ok' : 'err');
      document.getElementById('txtMqtt').textContent = data.mqtt_conectado ? 'MQTT Conectado' : 'MQTT Desconectado';

      const devs = Object.values(data.dispositivos || {});
      const espOk = devs.some(d => String(d.estado || '').toLowerCase() === 'conectado');
      document.getElementById('dotEsp').className = 'dot ' + (espOk ? 'ok' : 'warn');
      document.getElementById('txtEsp').textContent = espOk ? 'ESP32 En línea' : 'ESP32 Sin reporte';

      const dotS = document.getElementById('dotEstadoSensor');
      const txtS = document.getElementById('txtEstadoSensor');
      const badgeS = document.getElementById('badgeEstadoSensor');
      if (sa.estado_ui === 'sensor_confirmado') {
        dotS.className = 'dot ok'; txtS.textContent = 'Sensor confirmado';
        badgeS.className = 'badge ok'; badgeS.textContent = 'SENSOR CONFIRMADO';
      } else if (sa.estado_ui === 'senal_sin_identificar') {
        dotS.className = 'dot warn'; txtS.textContent = 'Señal sin identificar';
        badgeS.className = 'badge warn'; badgeS.textContent = 'SEÑAL SIN IDENTIFICAR';
      } else {
        dotS.className = 'dot'; txtS.textContent = 'Sin sensor';
        badgeS.className = sa.grafica_congelada ? 'badge freeze' : 'badge info';
        badgeS.textContent = sa.grafica_congelada ? 'SIN SENSOR · CONGELADA' : 'SIN SENSOR';
      }

      // KPI 1: Magnitud física
      document.getElementById('kpiMagnitud').textContent = sa.conversion_ok ? sa.valor_convertido_texto : '—';
      if (sa.estado_ui === 'sensor_confirmado') {
        document.getElementById('kpiMagnitudSub').textContent = `${sa.magnitud || '—'} · Última act.: ${fmtHora(sa.fecha_lectura)}`;
      } else if (sa.grafica_congelada) {
        document.getElementById('kpiMagnitudSub').textContent = `Última lectura congelada · ${fmtHora(sa.fecha_lectura)}`;
      } else if (sa.estado_ui === 'senal_sin_identificar') {
        document.getElementById('kpiMagnitudSub').textContent = 'Confirma qué sensor conectaste en Telegram';
      } else {
        document.getElementById('kpiMagnitudSub').textContent = 'Sin sensor conectado';
      }

      // KPI 2: Voltaje
      document.getElementById('kpiPin').textContent = sa.pin || 'GPIO32';
      if (sa.voltaje_v !== null && sa.voltaje_v !== undefined) {
        document.getElementById('kpiVoltaje').textContent = `${Number(sa.voltaje_v).toFixed(3)} V`;
        const suf = sa.grafica_congelada ? ' (congelado · pin en ~142 mV)' : ' (ref. desconectado ~142 mV)';
        document.getElementById('kpiVoltajeSub').textContent = `${Number(sa.voltaje_mv).toFixed(1)} mV${suf}`;
        const pct = Math.max(0, Math.min(100, (Number(sa.voltaje_v) / 3.3) * 100));
        document.getElementById('barVoltaje').style.width = pct.toFixed(1) + '%';
      } else {
        document.getElementById('kpiVoltaje').textContent = 'Sin señal';
        const refMv = sa.voltaje_canal_mv !== null && sa.voltaje_canal_mv !== undefined ? `${Number(sa.voltaje_canal_mv).toFixed(0)} mV` : '~142 mV';
        document.getElementById('kpiVoltajeSub').textContent = `Canal en referencia (${refMv}) · excluido de gráfica`;
        document.getElementById('barVoltaje').style.width = '0%';
      }

      // KPI 3: Sensor activo en sesión
      document.getElementById('kpiSensor').textContent = sa.referencia || 'No asignado';
      if (sa.estado_ui === 'sensor_confirmado') {
        document.getElementById('kpiSensorSub').textContent = `ID físico: ${sa.sensor_id} · Presencia activa`;
      } else if (sa.estado_ui === 'senal_sin_identificar') {
        document.getElementById('kpiSensorSub').textContent = 'Señal física detectada · pendiente de confirmación en Telegram';
      } else {
        document.getElementById('kpiSensorSub').textContent = 'No asignado hasta confirmar en Telegram';
      }

      // KPI 4: Último sensor conectado (con hora y última lectura válida)
      if (ult && (ult.referencia || ult.sensor_id)) {
        const nomUlt = ult.referencia ? `${ult.referencia}${ult.sensor_id ? ' (' + ult.sensor_id + ')' : ''}` : ult.sensor_id;
        document.getElementById('kpiUltimoSensor').textContent = nomUlt;
        document.getElementById('kpiUltimoHora').textContent = `Hora: ${fmtFechaHora(ult.fecha)}`;
        const txtLect = ult.valor_convertido_texto
          ? `${ult.valor_convertido_texto}${ult.voltaje_v != null ? ' · ' + Number(ult.voltaje_v).toFixed(3) + ' V' : ''}`
          : (ult.voltaje_v != null ? `${Number(ult.voltaje_v).toFixed(3)} V` : '—');
        document.getElementById('kpiUltimoLectura').textContent = `Última lectura válida: ${txtLect}`;
      } else {
        document.getElementById('kpiUltimoSensor').textContent = 'Ninguno aún';
        document.getElementById('kpiUltimoHora').textContent = 'Hora: —';
        document.getElementById('kpiUltimoLectura').textContent = 'Última lectura válida: —';
      }

      // Ficha técnica derecha
      const foto = document.getElementById('fotoActivo');
      if (sa.foto_url) {
        foto.src = sa.foto_url; foto.style.display = 'block';
      } else {
        foto.style.display = 'none';
      }
      document.getElementById('metaActivo').innerHTML = `
        <li><span>Estado</span><strong>${escHtml(sa.estado_ui_texto || 'Sin sensor')}</strong></li>
        <li><span>Modelo</span><strong>${escHtml(sa.referencia || 'No asignado')}</strong></li>
        <li><span>ID físico</span><code>${escHtml(sa.sensor_id || 'No asignado')}</code></li>
        <li><span>Magnitud</span><span>${escHtml(sa.magnitud || '—')}</span></li>
        <li><span>Unidad salida</span><code>${escHtml(sa.unidad_salida || '—')}</code></li>
        <li><span>Tipo fórmula</span><code>${escHtml(sa.formula_tipo || 'No configurada')}</code></li>
        <li><span>Ecuación</span><code>${escHtml(sa.ecuacion || '—')}</code></li>
        <li><span>Gráfica</span><span>${sa.grafica_congelada ? '⏸ Congelada' : (sa.estado_ui === 'sensor_confirmado' ? '▶ En vivo' : '⚪ En espera')}</span></li>
      `;

      // Gráfica viva (respetando congelación y zoom fijo!)
      document.getElementById('bannerCongelado').classList.toggle('show', Boolean(sa.grafica_congelada));
      const hist = Array.isArray(sa.historial) ? sa.historial : [];
      const prevLen = datosVivosCompletos.length;
      datosVivosCompletos = hist;
      metaVivoActual = sa.grafica_meta || metaVivoActual;

      document.getElementById('vivoEmpty').classList.toggle('show', hist.length === 0);

      if (hist.length < prevLen) {
        // Hubo cambio de sensor/sesión -> restablecer ventana
        zoomVivoState.followLive = true;
      }
      if (zoomVivoState.followLive) {
        zoomVivoState.startIdx = 0;
        zoomVivoState.endIdx = Math.max(0, hist.length - 1);
      } else {
        // Mantener exactamente la ventana que el usuario acercó sin moverla
        zoomVivoState.startIdx = Math.max(0, Math.min(zoomVivoState.startIdx, Math.max(0, hist.length - 1)));
        zoomVivoState.endIdx = Math.max(zoomVivoState.startIdx, Math.min(zoomVivoState.endIdx, Math.max(0, hist.length - 1)));
      }
      actualizarBadgeZoomVivo();
      pintarVentanaChart(chartVivo, datosVivosCompletos, serieVivo, metaVivoActual, zoomVivoState.startIdx, zoomVivoState.endIdx, false);

      // Catálogo de sensores registrados + selector del explorador histórico
      const cat = data.sensores_registrados || [];
      document.getElementById('countCatalogo').textContent = cat.length;
      poblarSelectorHistorial(cat, sa.sensor_id || ult.sensor_id || '');

      const contCat = document.getElementById('catalogoSensores');
      if (!cat.length) {
        contCat.innerHTML = '<div class="empty">Todavía no hay sensores guardados en memoria.</div>';
      } else {
        contCat.innerHTML = cat.map((s, i) => `
          <div class="sensor-card" onclick="abrirSensor(${i})">
            ${s.foto_url ? `<img src="${escHtml(s.foto_url)}" alt="${escHtml(s.referencia)}" />` : ''}
            <h4>${escHtml(s.referencia)}</h4>
            <div class="sub">${escHtml(s.magnitud || 'Magnitud no definida')} · ${escHtml(s.pin || 'GPIO32')}</div>
            <div style="display:flex;flex-wrap:wrap;gap:5px;">
              ${s.sensor_id ? `<span class="badge ok">${escHtml(s.sensor_id)}</span>` : '<span class="badge info">Ficha modelo</span>'}
              ${s.formula_tipo ? `<span class="badge freeze">${escHtml(s.formula_tipo.split(' ')[0])}</span>` : ''}
            </div>
          </div>
        `).join('');
      }

      // Eventos recientes
      const evs = data.eventos || [];
      const contEv = document.getElementById('listaEventos');
      if (!evs.length) {
        contEv.innerHTML = '<div class="empty">Sin eventos registrados recientemente.</div>';
      } else {
        contEv.innerHTML = evs.map(e => `
          <div class="event-item">
            <div class="ev-top">
              <strong>${escHtml(e.evento)}</strong>
              <span class="ev-time">${fmtFechaHora(e.fecha)}</span>
            </div>
            <div style="color:#cbd5e1;">${escHtml(e.detalle || '—')} ${e.origen ? `<code>${escHtml(e.origen)}</code>` : ''}</div>
          </div>
        `).join('');
      }
    }

    // ---- Explorador de Historial de Gráficas Pasadas (Req 3) ----
    function poblarSelectorHistorial(catalogo, preferidoId) {
      const sel = document.getElementById('histSensorSelect');
      const conId = catalogo.filter(s => s.sensor_id);
      const firmaNueva = conId.map(s => `${s.sensor_id}:${s.referencia}`).join('|');
      if (sel.dataset.firma === firmaNueva) return;
      sel.dataset.firma = firmaNueva;
      const valorPrevio = sel.value;

      if (!conId.length) {
        sel.innerHTML = '<option value="">Sin sensores físicos registrados</option>';
        return;
      }
      sel.innerHTML = conId.map(s =>
        `<option value="${escHtml(s.sensor_id)}">${escHtml(s.referencia)} (${escHtml(s.sensor_id)})</option>`
      ).join('');

      if (valorPrevio && conId.some(s => s.sensor_id === valorPrevio)) {
        sel.value = valorPrevio;
      } else if (preferidoId && conId.some(s => s.sensor_id === preferidoId)) {
        sel.value = preferidoId;
      }
      if (!historialInicialCargado && sel.value) {
        historialInicialCargado = true;
        cargarHistorial();
      }
    }

    function seleccionarRangoRapido(rango) {
      rangoHistActual = rango;
      document.getElementById('histDesde').value = '';
      document.getElementById('histHasta').value = '';
      document.querySelectorAll('.hist-rango').forEach(b => {
        b.classList.toggle('active', b.dataset.rango === rango);
      });
      cargarHistorial();
    }

    function aplicarRangoFechas() {
      rangoHistActual = '';
      document.querySelectorAll('.hist-rango').forEach(b => b.classList.remove('active'));
      cargarHistorial();
    }

    async function cargarHistorial() {
      const sid = document.getElementById('histSensorSelect').value;
      if (!sid) return;
      const params = new URLSearchParams();
      const desde = document.getElementById('histDesde').value;
      const hasta = document.getElementById('histHasta').value;
      if (desde) params.set('desde', desde);
      if (hasta) params.set('hasta', hasta);
      if (!desde && !hasta && rangoHistActual) params.set('rango', rangoHistActual);

      try {
        const res = await fetch(`/api/dashboard/sensor/${encodeURIComponent(sid)}/historial?${params.toString()}`, { cache: 'no-store' });
        if (!res.ok) throw new Error('HTTP ' + res.status);
        histRespuesta = await res.json();

        const selSes = document.getElementById('histSesionSelect');
        const sesiones = histRespuesta.sesiones || [];
        selSes.innerHTML = `<option value="todas">Todas las sesiones (${sesiones.length}) · ${histRespuesta.total_puntos || 0} pts</option>` +
          sesiones.map(s =>
            `<option value="${s.sesion_id}">Sesión #${s.sesion_id} · ${fmtFechaHora(s.inicio)} → ${fmtHora(s.fin)} (${s.muestras} pts · ${fmtDuracion(s.duracion_seg)})</option>`
          ).join('');

        aplicarFiltroSesion();
      } catch (err) {
        document.getElementById('histResumen').textContent = 'Error consultando el historial: ' + err.message;
      }
    }

    function aplicarFiltroSesion() {
      if (!histRespuesta) return;
      const sesVal = document.getElementById('histSesionSelect').value;
      const todos = histRespuesta.puntos || [];
      histPuntosFiltrados = sesVal === 'todas'
        ? todos
        : todos.filter(p => String(p.sesion_id) === String(sesVal));

      zoomHistState = { zoomed: false, startIdx: 0, endIdx: Math.max(0, histPuntosFiltrados.length - 1) };
      actualizarBadgeZoomHist();

      const emptyEl = document.getElementById('histEmpty');
      emptyEl.classList.toggle('show', histPuntosFiltrados.length === 0);

      // Resumen estadístico del tramo
      if (histPuntosFiltrados.length > 0) {
        const vs = histPuntosFiltrados.map(p => p.voltaje_v).filter(v => v != null);
        const ms = histPuntosFiltrados.map(p => p.convertido_num).filter(v => v != null);
        const minV = Math.min(...vs).toFixed(3), maxV = Math.max(...vs).toFixed(3);
        const uni = histRespuesta.unidad_salida || '';
        const magResumen = ms.length
          ? ` · <strong>${escHtml(histRespuesta.magnitud)}:</strong> ${Math.min(...ms).toFixed(2)} a ${Math.max(...ms).toFixed(2)} ${escHtml(uni)}`
          : '';
        document.getElementById('histResumen').innerHTML =
          `<span><strong>Sensor:</strong> ${escHtml(histRespuesta.referencia)} (${escHtml(histRespuesta.sensor_id)})</span>` +
          `<span><strong>Muestras:</strong> ${histPuntosFiltrados.length}</span>` +
          `<span><strong>Tramo:</strong> ${fmtFechaHora(histPuntosFiltrados[0].fecha)} → ${fmtFechaHora(histPuntosFiltrados[histPuntosFiltrados.length - 1].fecha)}</span>` +
          `<span><strong>Voltaje:</strong> ${minV}–${maxV} V${magResumen}</span>`;
      } else {
        document.getElementById('histResumen').textContent =
          `Sin muestras para ${histRespuesta.referencia} en este filtro temporal.`;
      }

      pintarVentanaChart(
        chartHist,
        histPuntosFiltrados,
        serieHist,
        {
          magnitud: histRespuesta.magnitud,
          unidad_salida: histRespuesta.unidad_salida,
          pin: 'GPIO32',
        },
        0,
        Math.max(0, histPuntosFiltrados.length - 1),
        true
      );
    }

    function actualizarBadgeZoomHist() {
      const b = document.getElementById('badgeZoomHist');
      const n = histPuntosFiltrados.length;
      if (!zoomHistState.zoomed || n <= 1) {
        b.className = 'badge info';
        b.textContent = `Vista completa del tramo (${n} pts)`;
      } else {
        const win = zoomHistState.endIdx - zoomHistState.startIdx + 1;
        b.className = 'badge warn';
        b.textContent = `Zoom ${(n / win).toFixed(1)}x (${win}/${n} pts)`;
      }
    }

    function zoomHist(dir) {
      const n = histPuntosFiltrados.length;
      if (n < 4) return;
      const curWin = zoomHistState.endIdx - zoomHistState.startIdx + 1;
      const center = Math.floor((zoomHistState.startIdx + zoomHistState.endIdx) / 2);
      const nuevoWin = dir > 0
        ? Math.max(5, Math.floor(curWin * 0.65))
        : Math.min(n, Math.ceil(curWin * 1.5));
      let s = Math.max(0, center - Math.floor(nuevoWin / 2));
      let e = s + nuevoWin - 1;
      if (e >= n) { e = n - 1; s = Math.max(0, e - nuevoWin + 1); }
      zoomHistState = { zoomed: nuevoWin < n, startIdx: s, endIdx: e };
      actualizarBadgeZoomHist();
      pintarVentanaChart(chartHist, histPuntosFiltrados, serieHist, histRespuesta || {}, s, e, true);
    }

    function panHist(dir) {
      const n = histPuntosFiltrados.length;
      if (n < 4 || !zoomHistState.zoomed) return;
      const win = zoomHistState.endIdx - zoomHistState.startIdx + 1;
      const paso = Math.max(2, Math.floor(win * 0.25)) * dir;
      let s = zoomHistState.startIdx + paso;
      let e = zoomHistState.endIdx + paso;
      if (s < 0) { s = 0; e = Math.min(n - 1, win - 1); }
      if (e >= n) { e = n - 1; s = Math.max(0, e - win + 1); }
      zoomHistState.startIdx = s; zoomHistState.endIdx = e;
      actualizarBadgeZoomHist();
      pintarVentanaChart(chartHist, histPuntosFiltrados, serieHist, histRespuesta || {}, s, e, true);
    }

    function resetZoomHist() {
      zoomHistState = { zoomed: false, startIdx: 0, endIdx: Math.max(0, histPuntosFiltrados.length - 1) };
      actualizarBadgeZoomHist();
      pintarVentanaChart(chartHist, histPuntosFiltrados, serieHist, histRespuesta || {}, 0, zoomHistState.endIdx, true);
    }

    function cambiarSerieHist(nueva) {
      serieHist = nueva;
      document.getElementById('btnHistMag').classList.toggle('active', nueva === 'magnitud');
      document.getElementById('btnHistVolt').classList.toggle('active', nueva === 'voltaje');
      pintarVentanaChart(chartHist, histPuntosFiltrados, serieHist, histRespuesta || {}, zoomHistState.startIdx, zoomHistState.endIdx, true);
    }

    // ---- Exportación CSV (UTF-8 BOM para Excel) ----
    function descargarCsv(nombreArchivo, filas) {
      const contenido = '\uFEFF' + filas.map(f => f.join(',')).join('\r\n');
      const blob = new Blob([contenido], { type: 'text/csv;charset=utf-8;' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url; a.download = nombreArchivo;
      document.body.appendChild(a); a.click(); a.remove();
      URL.revokeObjectURL(url);
    }

    function exportarCsvVivo() {
      if (!datosVivosCompletos.length) {
        mostrarToast('Sin datos', 'No hay muestras en la gráfica principal para exportar.', 'warn', 4000);
        return;
      }
      const filas = [['fecha', 'voltaje_v', 'voltaje_mv', 'valor_convertido', 'texto_convertido']];
      datosVivosCompletos.forEach(p => filas.push([
        p.fecha || '',
        p.voltaje_v ?? '',
        p.voltaje_mv ?? '',
        p.convertido_num ?? '',
        `"${String(p.convertido_texto || '').replace(/"/g, '""')}"`
      ]));
      descargarCsv(`mayrin_vivo_${new Date().toISOString().slice(0,19).replace(/[:T]/g,'-')}.csv`, filas);
    }

    function exportarCsvHistorial() {
      if (!histPuntosFiltrados.length || !histRespuesta) {
        mostrarToast('Tramo vacío', 'No hay muestras en el tramo histórico consultado para exportar.', 'warn', 4000);
        return;
      }
      const filas = [['sensor_id', 'referencia', 'sesion_id', 'fecha', 'voltaje_v', 'voltaje_mv', 'magnitud', 'valor_convertido', 'unidad', 'texto_convertido']];
      histPuntosFiltrados.forEach(p => filas.push([
        histRespuesta.sensor_id || '',
        `"${String(histRespuesta.referencia || '').replace(/"/g, '""')}"`,
        p.sesion_id ?? '',
        p.fecha || '',
        p.voltaje_v ?? '',
        p.voltaje_mv ?? '',
        `"${String(histRespuesta.magnitud || '').replace(/"/g, '""')}"`,
        p.convertido_num ?? '',
        `"${String(histRespuesta.unidad_salida || '').replace(/"/g, '""')}"`,
        `"${String(p.convertido_texto || '').replace(/"/g, '""')}"`
      ]));
      const sid = histRespuesta.sensor_id || 'sensor';
      descargarCsv(`mayrin_historial_${sid}_${new Date().toISOString().slice(0,10)}.csv`, filas);
    }

    // ---- Modal de detalle de sensor ----
    function abrirSensor(indice) {
      const cat = (ultimoEstado && ultimoEstado.sensores_registrados) || [];
      const s = cat[indice];
      if (!s) return;
      document.getElementById('modalTitulo').textContent = `${s.referencia} ${s.sensor_id ? '(' + s.sensor_id + ')' : ''}`;
      const mf = document.getElementById('modalFoto');
      if (s.foto_url) { mf.src = s.foto_url; mf.style.display = 'block'; } else { mf.style.display = 'none'; }

      document.getElementById('modalMeta').innerHTML = `
        <li><span>ID físico</span><code>${escHtml(s.sensor_id || 'Ficha de modelo')}</code></li>
        ${s.fabricante ? `<li><span>Fabricante</span><span>${escHtml(s.fabricante)}</span></li>` : ''}
        <li><span>Magnitud</span><span>${escHtml(s.magnitud || '—')}</span></li>
        <li><span>Pin</span><code>${escHtml(s.pin || 'GPIO32')}</code></li>
        <li><span>Tipo fórmula</span><code>${escHtml(s.formula_tipo || 'No configurada')}</code></li>
        <li><span>Ecuación</span><code>${escHtml(s.ecuacion || '—')}</code></li>
        ${s.justificacion ? `<li style="display:block;"><span>Notas técnicas</span><p style="margin:6px 0 0;color:#cbd5e1;line-height:1.4;">${escHtml(s.justificacion)}</p></li>` : ''}
      `;
      const btnHist = document.getElementById('btnVerEnHistorial');
      btnHist.style.display = s.sensor_id ? 'inline-flex' : 'none';
      btnHist.onclick = () => {
        cerrarModal();
        const sel = document.getElementById('histSensorSelect');
        sel.value = s.sensor_id;
        seleccionarRangoRapido('todo');
        sel.scrollIntoView({ behavior: 'smooth', block: 'center' });
      };
      document.getElementById('modalSensor').classList.add('open');
    }

    function cerrarModal() {
      document.getElementById('modalSensor').classList.remove('open');
    }

    async function actualizar() {
      try {
        const r = await fetch('/api/dashboard/estado', { cache: 'no-store' });
        if (!r.ok) return;
        const data = await r.json();
        renderEstado(data);
      } catch (err) {
        console.error('Error refrescando estado:', err);
      }
    }

    chartVivo = crearChartBase('graficaViva', '#38bdf8');
    chartHist = crearChartBase('graficaHistorial', '#38bdf8');
    actualizarReloj();
    setInterval(actualizarReloj, 1000);
    actualizar();
    setInterval(actualizar, 2000);
  </script>
</body>
</html>
"""

registrar_rutas_dashboard = montar_dashboard
