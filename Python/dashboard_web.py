import re
import copy
import json
import logging
import math
import os
import socket
import threading
from collections import deque
from datetime import datetime, timezone, timedelta
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi import Query as _DashQuery
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

logger = logging.getLogger("Mayrin.DashboardWeb")

_EXTENSIONES_IMG = {".jpg", ".jpeg", ".png", ".webp"}


def detectar_ip_local() -> str:
    """Obtiene la IP LAN preferida de esta máquina para enlaces en red local."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            if ip and not ip.startswith("127."):
                return ip
    except Exception:
        pass
    try:
        host = socket.gethostname()
        ip = socket.gethostbyname(host)
        if ip:
            return ip
    except Exception:
        pass
    return "127.0.0.1"


def obtener_puerto_api(config=None) -> int:
    if isinstance(config, dict):
        for seccion in ("api", "admin_api", "server", "http"):
            sub = config.get(seccion)
            if isinstance(sub, dict) and sub.get("port"):
                try:
                    return int(sub["port"])
                except (TypeError, ValueError):
                    pass
        if config.get("api_port"):
            try:
                return int(config["api_port"])
            except (TypeError, ValueError):
                pass
    for env_key in ("API_PORT", "ADMIN_API_PORT", "PORT"):
        val = os.getenv(env_key, "").strip()
        if val.isdigit():
            return int(val)
    return 8000


def obtener_url_dashboard(config=None) -> str:
    url_env = os.getenv("DASHBOARD_URL", "").strip()
    if url_env:
        return url_env
    puerto = obtener_puerto_api(config)
    ip = detectar_ip_local()
    return f"http://{ip}:{puerto}/dashboard"


def _a_float_seguro(valor):
    try:
        num = float(valor)
        return num if math.isfinite(num) else None
    except (TypeError, ValueError):
        return None


def _normalizar_voltaje(valor_raw, unidad_raw):
    val = _a_float_seguro(valor_raw)
    if val is None:
        return None, None
    u = str(unidad_raw or "").strip().lower()
    if u in {"mv", "milivoltios", "milivolts"}:
        return round(val / 1000.0, 4), round(val, 2)
    if u in {"uv", "microvoltios"}:
        return round(val / 1_000_000.0, 6), round(val / 1000.0, 3)
    if u in {"v", "volt", "volts", "voltios"}:
        return round(val, 4), round(val * 1000.0, 2)
    # Heurística si falta la unidad
    if val > 10.0:
        return round(val / 1000.0, 4), round(val, 2)
    return round(val, 4), round(val * 1000.0, 2)


def _resolver_nombre_foto(ruta_raw) -> str:
    if not ruta_raw:
        return ""
    nombre = Path(str(ruta_raw).replace("\\", "/")).name
    if Path(nombre).suffix.lower() not in _EXTENSIONES_IMG:
        return ""
    base_dir = Path(__file__).resolve().parent
    candidatos = [
        Path(str(ruta_raw)),
        base_dir / "evidencias_sensores" / nombre,
        Path.cwd() / "evidencias_sensores" / nombre,
    ]
    for p in candidatos:
        try:
            if p.is_file():
                return nombre
        except OSError:
            continue
    return ""


def _extraer_foto_item(item, telegram_manager=None) -> str:
    if telegram_manager is not None and callable(getattr(telegram_manager, "_resolver_ruta_foto_sensor", None)):
        try:
            p = telegram_manager._resolver_ruta_foto_sensor(item)
            if p is not None and Path(p).is_file():
                return Path(p).name
        except Exception:
            pass
    for fuente in (item.get("ficha"), item.get("identificacion"), item):
        if not isinstance(fuente, dict):
            continue
        nombre = _resolver_nombre_foto(fuente.get("foto_referencia"))
        if nombre:
            return nombre
        ev = fuente.get("evidencias")
        if isinstance(ev, dict):
            for adj in (ev.get("adjuntos") or []):
                if isinstance(adj, dict):
                    nombre = _resolver_nombre_foto(adj.get("ruta"))
                    if nombre:
                        return nombre
    return ""


def registrar_rutas_dashboard(
    app: FastAPI,
    sensor_manager=None,
    telegram_manager=None,
    mqtt_manager=None,
    identificador_sensores=None,
    config=None,
):
    """Monta el dashboard web y sus endpoints JSON directamente sobre la app FastAPI existente."""
    if getattr(app.state, "_mayrin_dashboard_registrado", False):
        return
    app.state._mayrin_dashboard_registrado = True

    buffer_vivo = deque(maxlen=180)
    buffer_lock = threading.Lock()
    ultimo_punto_firma = {"firma": ""}

    estado_sesion_dash = {
        'prev_presencia': None,
        'grafica_congelada': False,
        'ts_inicio_sesion': 0.0,
        'ultimo_sensor_id': '',
        'ultimo_conectado_info': {},
        'ts_arranque_dash': datetime.now(timezone.utc).timestamp(),
    }

    def _obtener_modelo_y_conversion(activo, raw_val, raw_uni):
        modelo = activo.get("modelo_conversion")
        if raw_val is None or not isinstance(modelo, dict):
            return None, "", False
        if telegram_manager is None or not callable(getattr(telegram_manager, "_convertir_lectura_fisica", None)):
            return None, "", False
        try:
            conv = telegram_manager._convertir_lectura_fisica(raw_val, raw_uni, modelo)
            if not isinstance(conv, dict) or not conv.get("ok"):
                return None, "", False
            val_sal = conv.get("valor_salida")
            uni_sal = conv.get("unidad_salida") or activo.get("unidad_salida") or ""
            if callable(getattr(telegram_manager, "_formatear_valor_fisico", None)):
                txt = telegram_manager._formatear_valor_fisico(val_sal, uni_sal)
            else:
                txt = f"{val_sal} {uni_sal}".strip()
            return _a_float_seguro(val_sal), str(txt), True
        except Exception:
            return None, "", False

    @app.get("/dashboard", response_class=HTMLResponse, include_in_schema=False)
    async def vista_dashboard():
        return HTMLResponse(content=DASHBOARD_HTML)

    @app.get("/api/dashboard/foto/{nombre}", include_in_schema=False)
    async def servir_foto_dashboard(nombre: str):
        if Path(nombre).name != nombre or Path(nombre).suffix.lower() not in _EXTENSIONES_IMG:
            raise HTTPException(status_code=400, detail="Nombre de archivo no válido.")
        base_dir = Path(__file__).resolve().parent
        for carpeta in (base_dir / "evidencias_sensores", Path.cwd() / "evidencias_sensores"):
            ruta = carpeta / nombre
            if ruta.is_file():
                return FileResponse(str(ruta))
        raise HTTPException(status_code=404, detail="Fotografía no encontrada.")

    def _buscar_modelo_por_referencia(ref_nombre, sid_val=""):
        import glob as _glob_m
        ref_norm = re.sub(r"[^a-z0-9]+", "", str(ref_nombre or "").lower())
        sid_norm = str(sid_val or "").strip()
        cand_objs = []

        if telegram_manager is not None:
            if callable(getattr(telegram_manager, "_listar_sensores_registrados_disponibles", None)):
                try:
                    cand_objs.extend(telegram_manager._listar_sensores_registrados_disponibles() or [])
                except Exception:
                    pass
            mm = getattr(telegram_manager, "memory_manager", None)
            if mm is not None:
                for fn_n in ("obtener_sensores_registrados", "listar_sensores", "obtener_todos_los_sensores"):
                    fn = getattr(mm, fn_n, None)
                    if callable(fn):
                        try:
                            res = fn()
                            if isinstance(res, dict):
                                cand_objs.extend(res.values())
                            elif isinstance(res, list):
                                cand_objs.extend(res)
                        except Exception:
                            pass

        for it in cand_objs:
            if not isinstance(it, dict):
                continue
            mc = it.get("modelo_conversion")
            if not (isinstance(mc, dict) and mc):
                continue
            it_sid = str(it.get("sensor_id") or "").strip()
            it_ref = re.sub(r"[^a-z0-9]+", "", str(it.get("referencia") or "").lower())
            if (sid_norm and it_sid == sid_norm) or (ref_norm and it_ref == ref_norm):
                return copy.deepcopy(mc)

        base_dir_m = os.path.dirname(os.path.abspath(__file__))
        rutas_m = [os.path.join(base_dir_m, "fichas_sensores.json")] + _glob_m.glob(
            os.path.join(base_dir_m, "datasheets", "perfiles", "*.json")
        )
        for ruta_f in rutas_m:
            if not os.path.exists(ruta_f):
                continue
            try:
                data_f = json.load(open(ruta_f, "r", encoding="utf-8"))
                if isinstance(data_f, dict):
                    if isinstance(data_f.get("modelo_conversion"), dict) and data_f["modelo_conversion"]:
                        f_ref = re.sub(r"[^a-z0-9]+", "", str(data_f.get("referencia") or "").lower())
                        if ref_norm and f_ref == ref_norm:
                            return copy.deepcopy(data_f["modelo_conversion"])
                    for k_f, v_f in data_f.items():
                        if isinstance(v_f, dict) and isinstance(v_f.get("modelo_conversion"), dict) and v_f["modelo_conversion"]:
                            k_norm = re.sub(r"[^a-z0-9]+", "", str(k_f).lower())
                            v_ref = re.sub(r"[^a-z0-9]+", "", str(v_f.get("referencia") or "").lower())
                            if (sid_norm and str(k_f).strip() == sid_norm) or (ref_norm and (k_norm == ref_norm or v_ref == ref_norm)):
                                return copy.deepcopy(v_f["modelo_conversion"])
            except Exception:
                pass
        return None

    def _safe_float_dash(val, default=None):
        if val is None or isinstance(val, bool):
            return default
        if isinstance(val, (int, float)):
            fv = float(val)
            return fv if (fv == fv and abs(fv) != float("inf")) else default
        txt = str(val).strip().replace(",", ".")
        if not txt:
            return default
        m_num = re.search(r"[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?", txt)
        if not m_num:
            return default
        try:
            fv = float(m_num.group(0))
            return fv if (fv == fv and abs(fv) != float("inf")) else default
        except Exception:
            return default

    def _clasificar_y_convertir_universal(sensor_dict, raw_v, raw_u, v_volt):
        import math as _m_sh
        try:
            ref_s = str(sensor_dict.get("referencia") or "").strip()
            sid_s = str(sensor_dict.get("sensor_id") or "").strip()
            mag_s = str(sensor_dict.get("magnitud") or "").strip()
            uni_s = str(sensor_dict.get("unidad_salida") or "").strip()
            mc = sensor_dict.get("modelo_conversion")
            if not (isinstance(mc, dict) and mc) and not sensor_dict.get("_mc_buscado"):
                sensor_dict["_mc_buscado"] = True
                mc_found = _buscar_modelo_por_referencia(ref_s, sid_s)
                if mc_found:
                    mc = mc_found
                    sensor_dict["modelo_conversion"] = mc
                    if not uni_s and mc.get("unidad_salida"):
                        uni_s = str(mc["unidad_salida"]).strip()
                        sensor_dict["unidad_salida"] = uni_s
                    if (not mag_s or mag_s in ("Magnitud física", "Voltaje")) and mc.get("magnitud"):
                        mag_s = str(mc["magnitud"]).strip()
                        sensor_dict["magnitud"] = mag_s

            tf = str((mc or {}).get("tipo_funcion") or (mc or {}).get("tipo") or "").strip().lower()
            es_bin = (
                tf in ("umbral_binario", "binario", "digital", "comparador", "discreto", "logico", "lógico", "conmutacion", "interruptor")
                or uni_s.lower() in ("estado", "binario", "logico", "lógico", "bool", "booleano", "on/off", "alto/bajo")
                or any(k in mag_s.lower() for k in (
                    "obstáculo", "obstaculo", "detección", "deteccion", "presencia", "movimiento",
                    "binari", "digital", "proximidad", "flanco", "vibración", "vibracion",
                    "inclinación", "inclinacion", "contacto", "lluvia", "sonido", "llama", "hall", "pulso"
                ))
                or any(k in ref_s.lower() for k in (
                    "fc-51", "fc51", "hc-sr501", "hcsr501", "pir", "ky-033", "ky033", "ky-032", "ky032",
                    "ky-003", "ky003", "ky-021", "ky021", "ky-024", "ky024", "ky-025", "ky025",
                    "ky-031", "ky031", "ky-036", "ky036", "ky-037", "ky037", "ky-038", "ky038",
                    "ky-020", "ky020", "ky-010", "ky010", "sw-420", "sw420", "sw-18010", "reed", "hall"
                ))
            )
            es_temp = (
                tf == "steinhart_hart"
                or (
                    tf not in ("lineal", "polinomica", "exponencial", "logaritmica", "por_tramos", "tabla", "compuesta")
                    and (
                        ("temp" in mag_s.lower() and not any(k in ref_s.lower() for k in ("lm35", "tmp36", "dht", "ds18b20")))
                        or any(k in ref_s.lower() for k in ("ky-028", "ky028", "ky-013", "ky013", "ntc", "termistor"))
                    )
                )
            )

            if es_bin and not tf:
                tf = "umbral_binario"
            elif es_temp and not tf:
                tf = "steinhart_hart"

            v_num = _safe_float_dash(v_volt, None)
            c_num, c_txt, c_ok = None, "", False

            # Ruta rápida directa para sensores binarios (0 = sin obstáculo, 1 = obstáculo)
            if es_bin and v_num is not None:
                params = (mc or {}).get("parametros") if isinstance((mc or {}).get("parametros"), dict) else (mc or {})
                umbral = _safe_float_dash(params.get("umbral"), 1.465)
                ab_raw = params.get("activo_bajo", True)
                activo_bajo = ab_raw if isinstance(ab_raw, bool) else (str(ab_raw).strip().lower() not in ("false", "0", "no"))
                est_act = str(params.get("estado_activo") or "Obstáculo detectado")
                est_ina = str(params.get("estado_inactivo") or "Sin obstáculo")
                activo = (v_num <= umbral) if activo_bajo else (v_num >= umbral)
                c_num = 1.0 if activo else 0.0
                c_txt = f"{int(c_num)} ({est_act if activo else est_ina})"
                c_ok = True
            # Ruta rápida directa Steinhart-Hart para termistores NTC (KY-028 / KY-013)
            elif es_temp and v_num is not None and 0.05 < v_num < 3.25:
                mc_h = mc or {}
                coefs = mc_h.get("coeficientes") if isinstance(mc_h.get("coeficientes"), dict) else (
                    mc_h.get("parametros") if isinstance(mc_h.get("parametros"), dict) else mc_h
                )
                r_fija = _safe_float_dash(mc_h.get("R_fija") or mc_h.get("r_fija") or coefs.get("R_fija"), 9077.0)
                vcc = _safe_float_dash(mc_h.get("vcc") or coefs.get("vcc"), 3.3)
                a_c = _safe_float_dash(coefs.get("A") or coefs.get("a"), 0.001129148)
                b_c = _safe_float_dash(coefs.get("B") or coefs.get("b"), 0.000234125)
                c_c = _safe_float_dash(coefs.get("C") or coefs.get("c"), 0.0000000876741)
                if vcc > v_num and r_fija > 0:
                    r_ntc = r_fija * ((vcc / v_num) - 1.0)
                    if r_ntc > 0:
                        ln_r = _m_sh.log(r_ntc)
                        inv_t = a_c + b_c * ln_r + c_c * (ln_r ** 3)
                        if inv_t > 0:
                            t_c = round((1.0 / inv_t) - 273.15, 4)
                            c_num = t_c
                            c_txt = f"{t_c:.2f} °C"
                            c_ok = True

            # Resto de modelos (lineal, polinómica, por tramos, etc.)
            if not c_ok or c_num is None:
                try:
                    c_num, c_txt, c_ok = _obtener_modelo_y_conversion(sensor_dict, raw_v, raw_u)
                except Exception:
                    c_num, c_txt, c_ok = None, "", False
                if (not c_ok or c_num is None) and v_num is not None:
                    try:
                        c_num, c_txt, c_ok = _obtener_modelo_y_conversion(sensor_dict, v_num, "V")
                    except Exception:
                        c_num, c_txt, c_ok = None, "", False
                if c_num is not None:
                    c_num = _safe_float_dash(c_num, None)
                    if c_num is None:
                        c_ok = False

            if es_bin and not uni_s:
                uni_s = "estado"
            elif es_temp and (not uni_s or uni_s == "V"):
                uni_s = "°C"

            return c_num, c_txt, c_ok, tf, es_bin, uni_s
        except Exception:
            logger.exception("Fallo controlado en _clasificar_y_convertir_universal")
            return None, "", False, "", False, ""

    @app.get("/api/dashboard/sensor/{sensor_id}/historial")
    async def historial_sensor_dashboard(
        sensor_id: str,
        desde: str = _DashQuery(default=""),
        hasta: str = _DashQuery(default=""),
        rango: str = _DashQuery(default=""),
        gap_seg: int = _DashQuery(default=45, ge=5, le=3600),
    ):
        sid = str(sensor_id or "").strip()

        def _parse_iso_hist(val):
            if val is None:
                return None
            if isinstance(val, (int, float)):
                fv = float(val)
                if fv > 1e12:
                    fv /= 1000.0
                if fv < 1577836800:
                    return None
                try:
                    return datetime.fromtimestamp(fv, tz=timezone.utc)
                except Exception:
                    return None
            txt = str(val).strip()
            if not txt:
                return None
            try:
                dt = datetime.fromisoformat(txt.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone(timedelta(hours=-5)))
                if dt.year < 2020:
                    return None
                return dt.astimezone(timezone.utc)
            except Exception:
                return None

        sensor_obj = {"sensor_id": sid}
        if telegram_manager is not None:
            try:
                lock_tm = getattr(telegram_manager, "lock", None)
                if lock_tm is not None:
                    with lock_tm:
                        sa_tm = copy.deepcopy(getattr(telegram_manager, "sensor_activo", {}) or {})
                else:
                    sa_tm = copy.deepcopy(getattr(telegram_manager, "sensor_activo", {}) or {})
                if str(sa_tm.get("sensor_id") or "").strip() == sid:
                    sensor_obj.update(sa_tm)
            except Exception:
                pass

            if callable(getattr(telegram_manager, "_listar_sensores_registrados_disponibles", None)):
                try:
                    for it in (telegram_manager._listar_sensores_registrados_disponibles() or []):
                        if isinstance(it, dict) and str(it.get("sensor_id") or "").strip() == sid:
                            for k_m, v_m in it.items():
                                if sensor_obj.get(k_m) in (None, "", {}, []) and v_m not in (None, "", {}, []):
                                    sensor_obj[k_m] = copy.deepcopy(v_m)
                            break
                except Exception:
                    pass

            mm = getattr(telegram_manager, "memory_manager", None)
            if mm is not None:
                if callable(getattr(mm, "obtener_ficha_tecnica_sensor", None)):
                    try:
                        ft = mm.obtener_ficha_tecnica_sensor(sid)
                        if isinstance(ft, dict):
                            for k_m, v_m in ft.items():
                                if sensor_obj.get(k_m) in (None, "", {}, []) and v_m not in (None, "", {}, []):
                                    sensor_obj[k_m] = copy.deepcopy(v_m)
                    except Exception:
                        pass
                for fn_mm in ("obtener_sensores_registrados", "listar_sensores", "obtener_todos_los_sensores"):
                    fn = getattr(mm, fn_mm, None)
                    if callable(fn):
                        try:
                            res_mm = fn()
                            items_mm = res_mm.values() if isinstance(res_mm, dict) else (res_mm if isinstance(res_mm, list) else [])
                            for it in items_mm:
                                if isinstance(it, dict) and str(it.get("sensor_id") or "").strip() == sid:
                                    for k_m, v_m in it.items():
                                        if sensor_obj.get(k_m) in (None, "", {}, []) and v_m not in (None, "", {}, []):
                                            sensor_obj[k_m] = copy.deepcopy(v_m)
                        except Exception:
                            pass

        if sensor_manager is not None:
            for attr_sm in ("sensores", "sensores_registrados", "catalogo"):
                cat_sm = getattr(sensor_manager, attr_sm, None)
                if isinstance(cat_sm, dict) and sid in cat_sm and isinstance(cat_sm[sid], dict):
                    for k_s, v_s in cat_sm[sid].items():
                        if sensor_obj.get(k_s) in (None, "", {}, []) and v_s not in (None, "", {}, []):
                            sensor_obj[k_s] = copy.deepcopy(v_s)

        referencia_h = str(sensor_obj.get("referencia") or sid or "Sensor").strip()
        sensor_obj["referencia"] = referencia_h
        magnitud_h = str(sensor_obj.get("magnitud") or "Magnitud física").strip()
        unidad_h = str(sensor_obj.get("unidad_salida") or "").strip()

        raw_hist = []
        if sensor_manager is not None and callable(getattr(sensor_manager, "obtener_historial", None)):
            try:
                raw_hist = sensor_manager.obtener_historial(sid) or []
            except Exception:
                logger.exception("Error leyendo historial de %s", sid)

        puntos_brutos = []
        fechas_vistas = set()
        for h in raw_hist:
            if not isinstance(h, dict):
                continue
            v_v, v_mv = _normalizar_voltaje(h.get("valor"), h.get("unidad"))
            if v_v is None:
                continue
            f_str = ""
            dt_obj = None
            for k_f in ("fecha_recepcion", "fecha", "timestamp"):
                cand_f = h.get(k_f)
                dt_c = _parse_iso_hist(cand_f)
                if dt_c is not None:
                    dt_obj = dt_c
                    f_str = str(cand_f)
                    break
            if dt_obj is None or f_str in fechas_vistas:
                continue
            fechas_vistas.add(f_str)
            puntos_brutos.append((dt_obj, f_str, h.get("valor"), h.get("unidad") or "V", v_v, v_mv, None, None))

        with buffer_lock:
            if estado_sesion_dash.get("ultimo_sensor_id") == sid:
                for bp in buffer_vivo:
                    f_bp = str(bp.get("fecha") or "").strip()
                    if not f_bp or f_bp in fechas_vistas:
                        continue
                    dt_bp = _parse_iso_hist(f_bp)
                    if dt_bp is None:
                        continue
                    fechas_vistas.add(f_bp)
                    puntos_brutos.append((
                        dt_bp,
                        f_bp,
                        bp.get("voltaje_v"),
                        "V",
                        bp.get("voltaje_v"),
                        bp.get("voltaje_mv"),
                        bp.get("convertido_num"),
                        bp.get("convertido_texto"),
                    ))

        puntos_brutos.sort(key=lambda x: x[0])

        tz_col = timezone(timedelta(hours=-5))
        ahora_utc_h = datetime.now(timezone.utc)
        dt_desde = _parse_iso_hist(desde) if desde else None
        dt_hasta = _parse_iso_hist(hasta) if hasta else None
        rango_norm = str(rango or "").strip().lower()
        if not dt_desde and not dt_hasta and rango_norm:
            if rango_norm == "15m":
                dt_desde = ahora_utc_h - timedelta(minutes=15)
            elif rango_norm == "1h":
                dt_desde = ahora_utc_h - timedelta(hours=1)
            elif rango_norm == "hoy":
                ini_col = ahora_utc_h.astimezone(tz_col).replace(hour=0, minute=0, second=0, microsecond=0)
                dt_desde = ini_col.astimezone(timezone.utc)

        filtrados = []
        for item in puntos_brutos:
            dt_i = item[0]
            if dt_desde and dt_i < dt_desde:
                continue
            if dt_hasta and dt_i > dt_hasta:
                continue
            filtrados.append(item)

        sesiones = []
        puntos_salida = []
        sesion_actual = None
        dt_ant = None
        conv_disponible = False
        es_binario_hist = False
        tipo_funcion_hist = ""

        for dt_i, f_str, raw_v, raw_u, v_v, v_mv, pre_cnum, pre_ctxt in filtrados:
            if sesion_actual is None or (dt_ant and (dt_i - dt_ant).total_seconds() > gap_seg):
                sesion_actual = {
                    "sesion_id": len(sesiones) + 1,
                    "inicio": f_str,
                    "fin": f_str,
                    "muestras": 0,
                    "duracion_seg": 0,
                    "min_v": v_v,
                    "max_v": v_v,
                    "min_mag": None,
                    "max_mag": None,
                    "_dt_ini": dt_i,
                }
                sesiones.append(sesion_actual)

            c_num, c_txt, c_ok, tf_h, es_bin_h, uni_res_h = _clasificar_y_convertir_universal(
                sensor_obj, raw_v, raw_u, v_v
            )
            if pre_cnum is not None and c_num is None:
                c_num, c_txt, c_ok = pre_cnum, pre_ctxt or "", True
            if es_bin_h:
                es_binario_hist = True
            if tf_h and not tipo_funcion_hist:
                tipo_funcion_hist = tf_h
            if uni_res_h and (not unidad_h or unidad_h == "V"):
                unidad_h = uni_res_h
            if sensor_obj.get("magnitud") and (not magnitud_h or magnitud_h == "Magnitud física"):
                magnitud_h = str(sensor_obj["magnitud"]).strip()

            if c_ok and c_num is not None:
                conv_disponible = True

            sesion_actual["fin"] = f_str
            sesion_actual["muestras"] += 1
            sesion_actual["duracion_seg"] = max(0, int((dt_i - sesion_actual["_dt_ini"]).total_seconds()))
            sesion_actual["min_v"] = min(sesion_actual["min_v"], v_v)
            sesion_actual["max_v"] = max(sesion_actual["max_v"], v_v)
            if c_num is not None:
                sesion_actual["min_mag"] = c_num if sesion_actual["min_mag"] is None else min(sesion_actual["min_mag"], c_num)
                sesion_actual["max_mag"] = c_num if sesion_actual["max_mag"] is None else max(sesion_actual["max_mag"], c_num)

            puntos_salida.append({
                "fecha": f_str,
                "sesion_id": sesion_actual["sesion_id"],
                "valor": v_v,
                "unidad": "V",
                "voltaje_v": v_v,
                "voltaje_mv": v_mv,
                "convertido_num": c_num,
                "convertido_texto": c_txt,
            })
            dt_ant = dt_i

        for s in sesiones:
            s.pop("_dt_ini", None)
            s["min_v"] = round(s["min_v"], 4)
            s["max_v"] = round(s["max_v"], 4)
            if s["min_mag"] is not None:
                s["min_mag"] = round(s["min_mag"], 3)
            if s["max_mag"] is not None:
                s["max_mag"] = round(s["max_mag"], 3)

        recortado = False
        if len(puntos_salida) > 3500:
            puntos_salida = puntos_salida[-3500:]
            recortado = True

        return JSONResponse({
            "sensor_id": sid,
            "referencia": referencia_h,
            "magnitud": magnitud_h,
            "unidad_salida": unidad_h,
            "conversion_disponible": conv_disponible,
            "tipo_funcion": tipo_funcion_hist,
            "es_binario": es_binario_hist,
            "total_puntos": len(puntos_salida),
            "recortado": recortado,
            "sesiones": list(reversed(sesiones)),
            "puntos": puntos_salida,
            "historial": puntos_salida,
        })

    @app.get("/api/dashboard/estado")
    async def estado_dashboard():
        ahora_utc = datetime.now(timezone.utc).isoformat()

        mqtt_ok = False
        if mqtt_manager is not None and callable(getattr(mqtt_manager, "esta_conectado", None)):
            try:
                mqtt_ok = bool(mqtt_manager.esta_conectado())
            except Exception:
                mqtt_ok = False

        # Dispositivos y canales desde SensorManager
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

        # Sensor activo en memoria desde TelegramManager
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
                logger.exception("Error leyendo estado de TelegramManager para dashboard.")

        # Lectura en vivo (comparando todas las fuentes por timestamp real)
        import unicodedata
        from datetime import timedelta

        def _parse_ts_utc(valor_ts):
            if not valor_ts:
                return None
            s = str(valor_ts).strip()
            if not s:
                return None
            try:
                if s.endswith("Z"):
                    s = s[:-1] + "+00:00"
                dt = datetime.fromisoformat(s)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt.astimezone(timezone.utc)
            except Exception:
                return None

        def _norm_key(texto):
            s = unicodedata.normalize("NFKD", str(texto or "")).encode("ascii", "ignore").decode("ascii").lower()
            out = []
            prev_sep = False
            for ch in s:
                if ch.isalnum():
                    out.append(ch)
                    prev_sep = False
                elif not prev_sep:
                    out.append("_")
                    prev_sep = True
            return "".join(out).strip("_")

        def _norm_compact(texto):
            return _norm_key(texto).replace("_", "")

        def _tokens_modelo(texto):
            toks = set()
            for part in _norm_key(texto).split("_"):
                if len(part) >= 3 and any(c.isalpha() for c in part) and any(c.isdigit() for c in part):
                    toks.add(part)
            return toks

        def _modelo_tiene_datos(mc):
            if not isinstance(mc, dict) or not mc:
                return False
            claves_clave = (
                "tipo_funcion", "tipo", "modelo_conversion", "funcion",
                "ecuacion_legible", "ecuacion", "formula", "expresion",
                "ecuacion_conversion", "formula_conversion", "parametros",
            )
            for k in claves_clave:
                v = mc.get(k)
                if isinstance(v, dict) and any(val not in (None, "", [], {}, 0, 0.0, False) for val in v.values()):
                    return True
                if isinstance(v, str) and v.strip():
                    return True
            return False

        def _extraer_info_formula(modelo_dict, es_modelo=True):
            if not isinstance(modelo_dict, dict) or not modelo_dict:
                return "", ""
            tipo_raw = str(
                modelo_dict.get("tipo_funcion")
                or (modelo_dict.get("tipo") if es_modelo else "")
                or (modelo_dict.get("modelo_conversion") if isinstance(modelo_dict.get("modelo_conversion"), str) else "")
                or modelo_dict.get("tipo_conversion")
                or modelo_dict.get("tipo_formula")
                or modelo_dict.get("funcion")
                or ""
            ).strip()
            nombres_tipo = {
                "steinhart_hart": "Steinhart-Hart (steinhart_hart)",
                "umbral_binario": "Umbral binario (umbral_binario)",
                "lineal": "Lineal (lineal)",
                "polinomica": "Polinómica (polinomica)",
                "exponencial": "Exponencial (exponencial)",
                "logaritmica": "Logarítmica (logaritmica)",
                "por_tramos": "Por tramos (por_tramos)",
                "tabla": "Tabla / interpolación (tabla)",
                "compuesta": "Compuesta (compuesta)",
                "discreto": "Discreto / umbral (discreto)",
            }
            tipo_fmt = nombres_tipo.get(tipo_raw.lower(), tipo_raw)
            ecuacion_txt = str(
                modelo_dict.get("ecuacion_legible")
                or modelo_dict.get("ecuacion_conversion")
                or modelo_dict.get("formula_conversion")
                or modelo_dict.get("ecuacion_sugerida")
                or modelo_dict.get("ecuacion")
                or modelo_dict.get("formula")
                or modelo_dict.get("expresion")
                or ""
            ).strip()
            if not ecuacion_txt and tipo_raw:
                p = modelo_dict.get("parametros") if isinstance(modelo_dict.get("parametros"), dict) else {}
                tl = tipo_raw.lower()
                if tl == "steinhart_hart":
                    rf = p.get("r_fija", 10000)
                    vcc = p.get("v_cc", 3.3)
                    ecuacion_txt = (
                        f"R_ntc = {rf} * ({vcc} / V_out - 1); "
                        "1/T = A + B*ln(R_ntc) + C*(ln(R_ntc))^3; T(°C) = T(K) - 273.15"
                    )
                elif tl == "umbral_binario":
                    umb = p.get("umbral")
                    uni_in = modelo_dict.get("unidad_entrada") or "V"
                    est_act = p.get("estado_activo") or "activo"
                    est_ina = p.get("estado_inactivo") or "inactivo"
                    activo_bajo = bool(p.get("activo_bajo", False))
                    if umb is not None:
                        op_act = "<=" if activo_bajo else ">="
                        op_ina = ">" if activo_bajo else "<"
                        ecuacion_txt = (
                            f"Estado = 1 ({est_act}) si V_in {op_act} {umb} {uni_in}; "
                            f"Estado = 0 ({est_ina}) si V_in {op_ina} {uni_in}"
                        )
                elif tl == "lineal":
                    m = p.get("pendiente") or p.get("sensibilidad")
                    b = p.get("offset_salida", 0.0)
                    x0 = p.get("offset_entrada", 0.0)
                    if m not in (None, 0, 0.0):
                        if x0 not in (None, 0, 0.0):
                            ecuacion_txt = f"y = {m} * (x - {x0}) + {b}"
                        else:
                            ecuacion_txt = f"y = {m} * x + {b}"
                elif tl == "polinomica":
                    coefs = p.get("coeficientes") or []
                    if isinstance(coefs, list) and coefs:
                        terminos = [f"{c}*x^{idx}" if idx > 0 else f"{c}" for idx, c in enumerate(coefs)]
                        ecuacion_txt = "y = " + " + ".join(terminos)
                elif tl in ("por_tramos", "tabla"):
                    pts = p.get("puntos") or []
                    if isinstance(pts, list) and pts:
                        ecuacion_txt = f"Interpolación por tramos ({len(pts)} puntos de calibración)"
            return tipo_fmt, ecuacion_txt

        def _formatear_rango(r_obj):
            if not isinstance(r_obj, dict):
                return ""
            rmin = r_obj.get("min")
            rmax = r_obj.get("max")
            runi = str(r_obj.get("unidad") or "").strip()
            if rmin is None and rmax is None:
                return ""
            return f"{rmin} a {rmax} {runi}".strip()

        # Cargar siempre registros actualizados desde memoria y disco
        base_dir = Path(__file__).resolve().parent
        fichas_todas = {}
        if telegram_manager is not None and callable(getattr(telegram_manager, "_obtener_fichas", None)):
            try:
                f_mem = telegram_manager._obtener_fichas()
                if isinstance(f_mem, dict):
                    fichas_todas = f_mem
            except Exception:
                pass
        if not fichas_todas:
            fp_fichas = base_dir / "fichas_sensores.json"
            if fp_fichas.exists():
                try:
                    f_disk = json.loads(fp_fichas.read_text(encoding="utf-8"))
                    if isinstance(f_disk, dict):
                        fichas_todas = f_disk
                except Exception:
                    pass

        perfiles_todos = {}
        if telegram_manager is not None and callable(getattr(telegram_manager, "_obtener_datasheet_manager", None)):
            try:
                ds_mod = telegram_manager._obtener_datasheet_manager()
                if ds_mod is not None and callable(getattr(ds_mod, "listar_perfiles", None)):
                    p_mem = ds_mod.listar_perfiles()
                    if isinstance(p_mem, dict):
                        perfiles_todos = p_mem
            except Exception:
                pass
        perfiles_dir = base_dir / "datasheets" / "perfiles"
        if perfiles_dir.is_dir():
            for pf in perfiles_dir.glob("*.json"):
                try:
                    pd = json.loads(pf.read_text(encoding="utf-8"))
                    if isinstance(pd, dict):
                        k_p = str(pd.get("referencia") or pd.get("clave_perfil") or pf.stem).strip()
                        if k_p and k_p not in perfiles_todos:
                            perfiles_todos[k_p] = pd
                except Exception:
                    pass

        def _buscar_registros_relacionados(ref_txt, sid_txt="", clave_txt=""):
            resultados = []
            vistas = set()
            objetivos_norm = {_norm_key(x) for x in (ref_txt, sid_txt, clave_txt) if str(x or "").strip()}
            objetivos_norm.discard("")
            objetivos_comp = {_norm_compact(x) for x in (ref_txt, sid_txt, clave_txt) if str(x or "").strip()}
            objetivos_comp.discard("")
            objetivos_tok = set()
            for x in (ref_txt, clave_txt):
                objetivos_tok |= _tokens_modelo(x)

            def _coincide(k_item, d_item):
                if not isinstance(d_item, dict):
                    return False
                cands = [
                    k_item,
                    d_item.get("referencia"),
                    d_item.get("modelo"),
                    d_item.get("nombre"),
                    d_item.get("sensor_id"),
                ]
                for c in cands:
                    if not c:
                        continue
                    cn = _norm_key(c)
                    cc = _norm_compact(c)
                    if cn in objetivos_norm or cc in objetivos_comp:
                        return True
                if objetivos_tok:
                    toks_d = set()
                    for c in cands:
                        toks_d |= _tokens_modelo(c)
                    if objetivos_tok & toks_d:
                        return True
                return False

            for origen_dict in (fichas_todas, perfiles_todos):
                if not isinstance(origen_dict, dict):
                    continue
                for k_item, d_item in origen_dict.items():
                    if _coincide(k_item, d_item) and id(d_item) not in vistas:
                        vistas.add(id(d_item))
                        resultados.append(d_item)
            return resultados

        def _resolver_info_tecnica(ref_txt, sid_txt="", clave_txt="", ficha_item=None, perfil_item=None, ident_item=None, modelo_extra=None):
            fuentes = []
            for obj in (ficha_item, perfil_item):
                if isinstance(obj, dict) and obj:
                    fuentes.append(obj)
            if isinstance(ident_item, dict):
                conf = ident_item.get("identificacion_confirmada")
                if isinstance(conf, dict) and isinstance(conf.get("datos"), dict):
                    fuentes.append(conf["datos"])
                if isinstance(ident_item.get("datos"), dict):
                    fuentes.append(ident_item["datos"])
                fuentes.append(ident_item)
            fuentes.extend(_buscar_registros_relacionados(ref_txt, sid_txt, clave_txt))
            # Segundo salto: si se encontro referencia/modelo via sensor_id, buscar tambien su ficha/perfil de modelo
            refs_extra = set()
            for f_tmp in list(fuentes):
                if isinstance(f_tmp, dict):
                    for ck in ("referencia", "modelo"):
                        rv = str(f_tmp.get(ck) or "").strip()
                        if rv and _norm_key(rv) != _norm_key(ref_txt):
                            refs_extra.add(rv)
            for rx in refs_extra:
                for reg_rx in _buscar_registros_relacionados(rx):
                    if all(id(reg_rx) != id(x) for x in fuentes):
                        fuentes.append(reg_rx)

            # Expandir sub-bloques tecnicos anidados
            expandidas = []
            for f in fuentes:
                if not isinstance(f, dict):
                    continue
                expandidas.append(f)
                for sub_k in ("datos_tecnicos_datasheet", "perfil_tecnico", "veredicto_preliminar", "veredicto_preliminar_foto"):
                    sub = f.get(sub_k)
                    if isinstance(sub, dict) and sub:
                        expandidas.append(sub)

            modelo_res = {}
            if _modelo_tiene_datos(modelo_extra):
                modelo_res = modelo_extra
            else:
                for f in expandidas:
                    mc = f.get("modelo_conversion")
                    if _modelo_tiene_datos(mc):
                        modelo_res = mc
                        break

            f_tipo, f_ecu = _extraer_info_formula(modelo_res)

            # Si no hay modelo calibrado, buscar formula/tipo documental o preliminar
            if not f_tipo or not f_ecu:
                for f in expandidas:
                    t_alt, e_alt = _extraer_info_formula(f, es_modelo=False)
                    if not f_tipo and t_alt:
                        f_tipo = t_alt
                    if not f_ecu and e_alt:
                        f_ecu = e_alt
                    if f_tipo and f_ecu:
                        break

            def _primer_texto(*claves):
                for f in expandidas:
                    for ck in claves:
                        v = f.get(ck)
                        if isinstance(v, str) and v.strip():
                            return v.strip()
                return ""

            unidad_sal = (
                str((modelo_res or {}).get("unidad_salida") or "").strip()
                or _primer_texto("unidad_salida", "unidad_magnitud", "unidad")
            )
            rango_in = _formatear_rango((modelo_res or {}).get("rango_entrada"))
            rango_out = _formatear_rango((modelo_res or {}).get("rango_salida"))
            if not rango_out:
                rango_out = _primer_texto("rango_medicion", "rango_operacion")

            return {
                "modelo": modelo_res,
                "referencia": _primer_texto("referencia", "modelo"),
                "formula_tipo": f_tipo,
                "ecuacion": f_ecu,
                "calibrado": bool(_modelo_tiene_datos(modelo_res)),
                "fabricante": _primer_texto("fabricante"),
                "magnitud": str((modelo_res or {}).get("magnitud") or "").strip() or _primer_texto("magnitud", "tipo"),
                "unidad_salida": unidad_sal,
                "tipo_senal": _primer_texto("tipo_senal", "interfaz"),
                "rango_entrada": rango_in,
                "rango_salida": rango_out,
                "justificacion": _primer_texto("justificacion", "descripcion", "observaciones")[:450],
            }

        sensor_id_activo = str(activo.get("sensor_id") or "").strip()
        dev_activo = str(activo.get("device_id") or activo.get("dispositivo_id") or "").strip()
        ch_activo = str(activo.get("channel_id") or activo.get("canal_id") or "").strip()

        def _parse_ts_valido(val_ts):
            if val_ts is None:
                return None
            if isinstance(val_ts, (int, float)):
                fv = float(val_ts)
                if fv > 1e12:
                    fv /= 1000.0
                if fv < 1577836800:
                    return None
                try:
                    return datetime.fromtimestamp(fv, tz=timezone.utc)
                except Exception:
                    return None
            dt_ok = _parse_ts_utc(val_ts)
            if dt_ok is not None and dt_ok.year >= 2020:
                return dt_ok
            return None

        def _extraer_fecha_reg(d_obj):
            if not isinstance(d_obj, dict):
                return ""
            for k_f in ("fecha_recepcion", "fecha", "ultima_actualizacion", "timestamp"):
                v_f = d_obj.get(k_f)
                if _parse_ts_valido(v_f) is not None:
                    return str(v_f)
            return ""

        canal_con_senal = False
        canal_en_ref = False
        canal_v_mv = None
        canal_fecha = ""
        canales_vistos = 0
        for ch_obj in (estados_canales or {}).values():
            if not isinstance(ch_obj, dict):
                continue
            canales_vistos += 1
            ev_ch = str(ch_obj.get("evento") or "").strip().lower()
            est_ch = str(ch_obj.get("estado_canal") or "").strip().lower()
            pres_ch = ch_obj.get("presencia_fisica_detectada")
            ref_ch = ch_obj.get("referencia_desconexion_detectada")
            fuera_ch = ch_obj.get("senal_fuera_referencia")
            vmv_c = _a_float_seguro(ch_obj.get("voltaje_mV") if ch_obj.get("voltaje_mV") is not None else ch_obj.get("voltaje_mv"))
            if vmv_c is not None:
                canal_v_mv = vmv_c
            f_c = _extraer_fecha_reg(ch_obj)
            if f_c:
                canal_fecha = f_c
            if pres_ch is True or (fuera_ch is True and ref_ch is not True) or est_ch == "senal_detectada":
                canal_con_senal = True
            elif ref_ch is True or pres_ch is False or ev_ch == "canal_en_referencia" or est_ch in ("sin_sensor", "canal_en_referencia", "desconectado"):
                canal_en_ref = True

        if canales_vistos > 0:
            presencia_real = bool(canal_con_senal or (presencia_fisica and not canal_en_ref))
        else:
            presencia_real = bool(presencia_fisica)

        # Q1: Al reiniciar Mayrin, mantener "No asignado" hasta que exista confirmación explícita en esta sesión
        confirmado_en_sesion = bool(verificado and sensor_id_activo)
        if not confirmado_en_sesion:
            sensor_id_activo = ""

        # Clasificación de estado (Q5): Sin sensor / Señal sin identificar / Sensor confirmado
        if not presencia_real:
            estado_deteccion_texto = "Sin sensor"
        elif confirmado_en_sesion:
            estado_deteccion_texto = "Sensor confirmado"
        else:
            estado_deteccion_texto = "Señal sin identificar"

        ahora_ts_now = datetime.now(timezone.utc).timestamp()
        with buffer_lock:
            prev_p = estado_sesion_dash.get("prev_presencia")
            prev_sid = estado_sesion_dash.get("ultimo_sensor_id") or ""
            if not presencia_real:
                # Q2: Congelar ambas curvas al desconectar sin borrar las muestras válidas ya graficadas
                estado_sesion_dash["grafica_congelada"] = True
            else:
                if prev_p is False or (sensor_id_activo and prev_sid and sensor_id_activo != prev_sid):
                    buffer_vivo.clear()
                    ultimo_punto_firma["firma"] = ""
                    estado_sesion_dash["ts_inicio_sesion"] = ahora_ts_now - 2.0
                estado_sesion_dash["grafica_congelada"] = False
            estado_sesion_dash["prev_presencia"] = presencia_real
            if sensor_id_activo:
                estado_sesion_dash["ultimo_sensor_id"] = sensor_id_activo
            grafica_congelada = bool(estado_sesion_dash.get("grafica_congelada"))
            ts_inicio_sesion = float(estado_sesion_dash.get("ts_inicio_sesion") or 0.0)

        candidatos = []

        def _agregar_candidato(val, uni, fecha_str, prioridad, origen, flag_vivo=False):
            if val is None:
                return
            v_v, _ = _normalizar_voltaje(val, uni)
            if v_v is None:
                return
            ts_dt = _parse_ts_valido(fecha_str)
            ts_ord = ts_dt.timestamp() if ts_dt is not None else 0.0
            candidatos.append((ts_ord, prioridad, val, str(uni or ""), str(fecha_str or ""), origen, bool(flag_vivo)))

        if confirmado_en_sesion:
            _agregar_candidato(
                activo.get("ultima_lectura_raw"),
                activo.get("ultima_unidad_raw"),
                activo.get("ultima_lectura_fecha"),
                3,
                "telegram_activo",
                flag_vivo=True,
            )

        if telegram_manager is not None:
            try:
                if confirmado_en_sesion and callable(getattr(telegram_manager, "_obtener_lectura_actual_raw", None)):
                    rv, ru, meta = telegram_manager._obtener_lectura_actual_raw(incluir_metadata=True)
                    _agregar_candidato(
                        rv,
                        ru,
                        _extraer_fecha_reg(meta or {}),
                        2,
                        str((meta or {}).get("origen") or "lectura_actual_raw"),
                        flag_vivo=bool((meta or {}).get("en_vivo")),
                    )
            except Exception:
                pass
            try:
                dev_exp, ch_exp = dev_activo, ch_activo
                if (not dev_exp or not ch_exp) and callable(getattr(telegram_manager, "_datos_canal_experimental", None)):
                    dev_exp, ch_exp = telegram_manager._datos_canal_experimental()
                if callable(getattr(telegram_manager, "_obtener_telemetria_pendiente_reciente", None)):
                    pend = telegram_manager._obtener_telemetria_pendiente_reciente(
                        device_id=dev_exp or None, channel_id=ch_exp or None
                    )
                    if isinstance(pend, dict):
                        _agregar_candidato(
                            pend.get("valor"),
                            pend.get("unidad"),
                            _extraer_fecha_reg(pend),
                            5,
                            "telemetria_pendiente_reciente",
                            flag_vivo=True,
                        )
            except Exception:
                pass

        pends_canal = []
        if sensor_manager is not None:
            try:
                if dev_activo and ch_activo and callable(getattr(sensor_manager, "obtener_ultima_lectura_canal", None)):
                    reg = sensor_manager.obtener_ultima_lectura_canal(dev_activo, ch_activo)
                    if isinstance(reg, dict):
                        _agregar_candidato(
                            reg.get("valor"),
                            reg.get("unidad"),
                            _extraer_fecha_reg(reg),
                            1,
                            "sm_canal",
                        )
            except Exception:
                pass
            try:
                if callable(getattr(sensor_manager, "obtener_lecturas_sin_asignar", None)):
                    pends = sensor_manager.obtener_lecturas_sin_asignar(limite=120) or []
                    dev_low = dev_activo.lower()
                    ch_low = ch_activo.lower()
                    estrictos = []
                    por_canal = []
                    for p in pends:
                        if not isinstance(p, dict):
                            continue
                        p_dev = str(p.get("dispositivo_id") or p.get("device_id") or "").strip().lower()
                        p_ch = str(p.get("canal_id") or p.get("channel_id") or "").strip().lower()
                        ok_dev = (not dev_low) or (not p_dev) or (p_dev == dev_low)
                        ok_ch = (not ch_low) or (not p_ch) or (p_ch == ch_low)
                        if ok_dev and ok_ch:
                            estrictos.append(p)
                        elif ok_ch:
                            por_canal.append(p)
                    pends_canal = estrictos if estrictos else por_canal
                    for p in pends_canal[-40:]:
                        _agregar_candidato(
                            p.get("valor"),
                            p.get("unidad"),
                            _extraer_fecha_reg(p),
                            6,
                            "sm_pendiente_vivo",
                            flag_vivo=True,
                        )
            except Exception:
                pass

        raw_val = None
        raw_uni = ""
        fecha_lectura = ""
        en_vivo = False
        origen_lectura = "sin_lectura"
        if candidatos:
            candidatos.sort(key=lambda c: (c[0], c[1]))
            ts_ord, _, raw_val, raw_uni, fecha_lectura, origen_lectura, flag_v = candidatos[-1]
            en_vivo = bool(flag_v or (ts_ord > 0 and (ahora_ts_now - ts_ord) <= 120))

        # Q2: Al desconectar, mostrar solo el voltaje de referencia en el KPI ADC y no inyectarlo en las curvas
        if not presencia_real:
            en_vivo = False
            if canal_v_mv is not None:
                raw_val = canal_v_mv
                raw_uni = "mV"
                fecha_lectura = canal_fecha or fecha_lectura
                origen_lectura = "canal_en_referencia"

        voltaje_v, voltaje_mv = _normalizar_voltaje(raw_val, raw_uni)
        ref_activa_pre = str(activo.get("referencia") or "").strip() if confirmado_en_sesion else ""
        info_activa_pre = _resolver_info_tecnica(
            ref_txt=ref_activa_pre,
            sid_txt=sensor_id_activo,
            ficha_item=activo if confirmado_en_sesion else {},
            perfil_item=activo.get("perfil_tecnico") if confirmado_en_sesion else None,
            modelo_extra=activo.get("modelo_conversion") if confirmado_en_sesion else None,
        )
        puede_convertir = bool(confirmado_en_sesion or experimental)
        activo_conv = dict(activo) if puede_convertir else {}
        if puede_convertir:
            if not activo_conv.get("referencia") and info_activa_pre.get("referencia"):
                activo_conv["referencia"] = info_activa_pre["referencia"]
            if not activo_conv.get("sensor_id") and sensor_id_activo:
                activo_conv["sensor_id"] = sensor_id_activo
            if not _modelo_tiene_datos(activo_conv.get("modelo_conversion")) and _modelo_tiene_datos(info_activa_pre.get("modelo")):
                activo_conv["modelo_conversion"] = info_activa_pre["modelo"]
            if not activo_conv.get("unidad_salida") and info_activa_pre.get("unidad_salida"):
                activo_conv["unidad_salida"] = info_activa_pre["unidad_salida"]
            if not activo_conv.get("magnitud") and info_activa_pre.get("magnitud"):
                activo_conv["magnitud"] = info_activa_pre["magnitud"]

        tipo_func_vivo = ""
        es_binario_vivo = False
        if presencia_real and puede_convertir:
            conv_num, conv_texto, conv_ok, tipo_func_vivo, es_binario_vivo, uni_vivo_res = _clasificar_y_convertir_universal(
                activo_conv, raw_val, raw_uni, voltaje_v
            )
            if uni_vivo_res and not activo_conv.get("unidad_salida"):
                activo_conv["unidad_salida"] = uni_vivo_res
        else:
            conv_num, conv_texto, conv_ok = (None, "", False)

        # Q5: Guardar última lectura válida mientras haya presencia física real
        if presencia_real and voltaje_v is not None:
            with buffer_lock:
                estado_sesion_dash["ultimo_conectado_info"] = {
                    "sensor_id": sensor_id_activo or "sin_asignar",
                    "referencia": (str(activo.get("referencia") or "").strip() if confirmado_en_sesion else "Señal sin identificar"),
                    "hora": fecha_lectura or ahora_utc,
                    "voltaje_v": round(voltaje_v, 4),
                    "convertido_texto": conv_texto if confirmado_en_sesion else "",
                }

        # Q2: Solo agregar puntos al buffer cuando hay presencia real (congelado total al desconectar)
        if presencia_real and not grafica_congelada and voltaje_v is not None and (confirmado_en_sesion or experimental or en_vivo):
            firma = f"{fecha_lectura}|{round(voltaje_v, 4)}|{conv_texto}"
            with buffer_lock:
                if firma != ultimo_punto_firma["firma"] or len(buffer_vivo) == 0:
                    ultimo_punto_firma["firma"] = firma
                    buffer_vivo.append({
                        "fecha": fecha_lectura or ahora_utc,
                        "voltaje_v": voltaje_v,
                        "voltaje_mv": voltaje_mv,
                        "convertido_num": conv_num if confirmado_en_sesion else None,
                        "convertido_texto": conv_texto if confirmado_en_sesion else "",
                    })

        historial_activo = []
        max_ts_persistido = 0.0
        if confirmado_en_sesion and sensor_id_activo and sensor_manager is not None and callable(getattr(sensor_manager, "obtener_historial", None)):
            try:
                hist_raw = sensor_manager.obtener_historial(sensor_id_activo) or []
                for h in hist_raw[-120:]:
                    if not isinstance(h, dict):
                        continue
                    hv_v, hv_mv = _normalizar_voltaje(h.get("valor"), h.get("unidad"))
                    if hv_v is None:
                        continue
                    f_h = _extraer_fecha_reg(h)
                    dt_h = _parse_ts_valido(f_h)
                    if dt_h is not None:
                        if ts_inicio_sesion > 0 and dt_h.timestamp() < ts_inicio_sesion:
                            continue
                        max_ts_persistido = max(max_ts_persistido, dt_h.timestamp())
                    h_cnum, h_ctxt, _, _, _, _ = _clasificar_y_convertir_universal(activo_conv, h.get("valor"), h.get("unidad"), hv_v)
                    historial_activo.append({
                        "fecha": f_h,
                        "voltaje_v": hv_v,
                        "voltaje_mv": hv_mv,
                        "convertido_num": h_cnum,
                        "convertido_texto": h_ctxt,
                    })
            except Exception:
                pass

        fechas_vistas = {p["fecha"] for p in historial_activo if p.get("fecha")}
        if presencia_real and pends_canal:
            for p in pends_canal[-120:]:
                f_p = _extraer_fecha_reg(p)
                if not f_p or f_p in fechas_vistas:
                    continue
                dt_p = _parse_ts_valido(f_p)
                if dt_p is None:
                    continue
                ts_p = dt_p.timestamp()
                if ts_inicio_sesion > 0 and ts_p < ts_inicio_sesion:
                    continue
                if max_ts_persistido > 0 and ts_p < max_ts_persistido:
                    continue
                pv_v, pv_mv = _normalizar_voltaje(p.get("valor"), p.get("unidad"))
                if pv_v is None:
                    continue
                if puede_convertir:
                    p_cnum, p_ctxt, _, _, _, _ = _clasificar_y_convertir_universal(activo_conv, p.get("valor"), p.get("unidad"), pv_v)
                else:
                    p_cnum, p_ctxt = (None, "")
                fechas_vistas.add(f_p)
                historial_activo.append({
                    "fecha": f_p,
                    "voltaje_v": pv_v,
                    "voltaje_mv": pv_mv,
                    "convertido_num": p_cnum,
                    "convertido_texto": p_ctxt,
                })

        with buffer_lock:
            for bp in buffer_vivo:
                f_bp = bp.get("fecha") or ""
                if not f_bp or f_bp not in fechas_vistas:
                    fechas_vistas.add(f_bp)
                    p_copy = copy.deepcopy(bp)
                    if not puede_convertir:
                        p_copy["convertido_num"] = None
                        p_copy["convertido_texto"] = ""
                    elif p_copy.get("convertido_num") is None and p_copy.get("voltaje_v") is not None:
                        b_cnum, b_ctxt, _, _, _, _ = _clasificar_y_convertir_universal(
                            activo_conv, p_copy.get("voltaje_v"), "V", p_copy.get("voltaje_v")
                        )
                        p_copy["convertido_num"] = b_cnum
                        p_copy["convertido_texto"] = b_ctxt
                    historial_activo.append(p_copy)
            ultimo_conectado_snapshot = copy.deepcopy(estado_sesion_dash.get("ultimo_conectado_info") or {})

        historial_activo.sort(
            key=lambda p: (_parse_ts_valido(p.get("fecha")).timestamp() if _parse_ts_valido(p.get("fecha")) else 0.0)
        )
        tz_col = timezone(timedelta(hours=-5))
        ult_dt = _parse_ts_valido(historial_activo[-1].get("fecha")) if historial_activo else None
        if ult_dt is not None:
            dia_reciente = ult_dt.astimezone(tz_col).date()
            solo_hoy = [
                p for p in historial_activo
                if (_parse_ts_valido(p.get("fecha")) is not None and _parse_ts_valido(p.get("fecha")).astimezone(tz_col).date() == dia_reciente)
            ]
            if solo_hoy:
                historial_activo = solo_hoy
        historial_activo = historial_activo[-120:]

        # Resolver informacion tecnica actualizada del sensor activo
        ref_activa = str(activo.get("referencia") or "").strip()
        info_activa = _resolver_info_tecnica(
            ref_txt=ref_activa,
            sid_txt=sensor_id_activo,
            ficha_item=activo,
            perfil_item=activo.get("perfil_tecnico"),
            modelo_extra=activo.get("modelo_conversion"),
        )

        # Catalogo de sensores registrados (siempre actualizado desde todos los registros)
        sensores_catalogo = []
        foto_activo_nombre = ""
        if telegram_manager is not None and callable(getattr(telegram_manager, "_listar_sensores_registrados_disponibles", None)):
            try:
                disponibles = telegram_manager._listar_sensores_registrados_disponibles() or []
                for idx, item in enumerate(disponibles, start=1):
                    if not isinstance(item, dict):
                        continue
                    foto_nom = _extraer_foto_item(item, telegram_manager=telegram_manager)
                    sid = str(item.get("sensor_id") or "").strip()
                    ref = str(item.get("referencia") or item.get("clave") or f"Sensor {idx}").strip()
                    es_el_activo = bool(
                        (sensor_id_activo and sid == sensor_id_activo)
                        or (ref_activa and _norm_compact(ref) == _norm_compact(ref_activa))
                    )
                    if not foto_activo_nombre and foto_nom and es_el_activo:
                        foto_activo_nombre = foto_nom

                    lect_db = item.get("lectura_db") if isinstance(item.get("lectura_db"), dict) else {}
                    ficha = item.get("ficha") if isinstance(item.get("ficha"), dict) else {}
                    perfil = item.get("perfil_tecnico") if isinstance(item.get("perfil_tecnico"), dict) else {}
                    ident = item.get("identificacion") if isinstance(item.get("identificacion"), dict) else {}

                    info_tec = _resolver_info_tecnica(
                        ref_txt=ref,
                        sid_txt=sid,
                        clave_txt=str(item.get("clave") or ""),
                        ficha_item=ficha,
                        perfil_item=perfil,
                        ident_item=ident,
                        modelo_extra=(info_activa["modelo"] if es_el_activo else None),
                    )

                    ult_val = lect_db.get("valor")
                    ult_uni = str(lect_db.get("unidad") or item.get("unidad") or "")
                    ult_fecha = str(lect_db.get("fecha") or "")
                    if es_el_activo and raw_val is not None:
                        ult_val = _a_float_seguro(raw_val)
                        ult_uni = raw_uni or ult_uni
                        ult_fecha = fecha_lectura or ult_fecha

                    sensores_catalogo.append({
                        "indice": idx,
                        "sensor_id": sid,
                        "fuente": str(item.get("fuente") or "ficha_modelo"),
                        "referencia": ref,
                        "fabricante": str(item.get("fabricante") or info_tec["fabricante"] or ""),
                        "magnitud": str(item.get("magnitud") or info_tec["magnitud"] or ""),
                        "unidad_salida": info_tec["unidad_salida"],
                        "tipo_senal": info_tec["tipo_senal"],
                        "rango_entrada": info_tec["rango_entrada"],
                        "rango_salida": info_tec["rango_salida"],
                        "pin": str(item.get("pin") or ficha.get("canal_id") or "No indicado"),
                        "ultima_lectura": ult_val,
                        "unidad": ult_uni,
                        "fecha_ultima_lectura": ult_fecha,
                        "foto_url": f"/api/dashboard/foto/{foto_nom}" if foto_nom else "",
                        "formula_tipo": info_tec["formula_tipo"],
                        "ecuacion": info_tec["ecuacion"],
                        "calibrado": info_tec["calibrado"],
                        "justificacion": info_tec["justificacion"],
                    })
            except Exception:
                logger.exception("Error listando catálogo de sensores para dashboard.")

        ficha_valida = bool(presencia_real and (confirmado_en_sesion or experimental))
        modo = (
            "verificado"
            if (verificado and presencia_real)
            else ("experimental" if (experimental and presencia_real) else "en_espera")
        )

        return JSONResponse({
            "timestamp_utc": ahora_utc,
            "dashboard_url": obtener_url_dashboard(config),
            "mqtt_conectado": mqtt_ok,
            "dispositivos": dispositivos,
            "canales": estados_canales,
            "sensor_activo": {
                "modo": modo,
                "verificado": bool(confirmado_en_sesion and presencia_real),
                "experimental": bool(experimental and presencia_real),
                "conectado": bool(presencia_real),
                "presencia_fisica": bool(presencia_real),
                "grafica_congelada": bool(grafica_congelada),
                "confirmado_en_sesion": bool(confirmado_en_sesion and presencia_real),
                "estado_deteccion": estado_deteccion_texto,
                "ultimo_conectado": ultimo_conectado_snapshot,
                "sensor_id": sensor_id_activo if ficha_valida else "",
                "referencia": (ref_activa or info_activa.get("referencia") or "No asignado") if ficha_valida else "No asignado",
                "magnitud": (str(activo.get("magnitud") or info_activa["magnitud"] or "No asignada")) if ficha_valida else "No asignada",
                "unidad_salida": (str(activo_conv.get("unidad_salida") or activo.get("unidad_salida") or info_activa["unidad_salida"] or "No asignada")) if ficha_valida else "No asignada",
                "es_binario": bool(es_binario_vivo and ficha_valida),
                "pin": str(activo.get("canal_id") or activo.get("pin") or "GPIO32"),
                "formula_tipo": (info_activa["formula_tipo"] or tipo_func_vivo or "No asignada") if ficha_valida else "No asignada",
                "ecuacion": info_activa["ecuacion"] if ficha_valida else "",
                "rango_salida": info_activa["rango_salida"] if ficha_valida else "",
                "origen_lectura": origen_lectura,
                "valor_raw": _a_float_seguro(raw_val),
                "unidad_raw": raw_uni,
                "voltaje_v": voltaje_v,
                "voltaje_mv": voltaje_mv,
                "valor_convertido_num": conv_num if ficha_valida else None,
                "valor_convertido_texto": conv_texto if ficha_valida else "",
                "conversion_ok": bool(conv_ok and ficha_valida),
                "fecha_lectura": fecha_lectura,
                "foto_url": (f"/api/dashboard/foto/{foto_activo_nombre}" if foto_activo_nombre else "") if ficha_valida else "",
                "historial": historial_activo,
            },
            "sensores_registrados": sensores_catalogo,
            "eventos": eventos,
        })

    # MAYRIN_LAB_API_START
    import asyncio as _dash_asyncio
    import inspect as _dash_inspect
    from fastapi import Request as _DashRequest

    def _lab_diagnostico_local(payload: dict, motivo: str = "") -> str:
        sensor = payload.get("sensor") or "Sensor activo"
        serie = payload.get("serie_activa") or "lectura"
        ventana = payload.get("ventana_texto") or "ventana actual"
        st = payload.get("stats") or {}
        n = st.get("n") or 0
        if n == 0:
            return "No hay muestras suficientes en la ventana seleccionada para emitir un diagnóstico."
        media = st.get("media_txt") or "—"
        moda = st.get("moda_txt") or "—"
        std = st.get("std_txt") or "—"
        rango = st.get("rango_txt") or "—"
        tasa = st.get("tasa_txt") or "—"
        hz = st.get("hz_txt") or "—"
        ruido = st.get("ruido_mv_txt") or "—"
        alerta = payload.get("alerta_estado") or "Normal"
        lineas = [
            f"• Resumen ({sensor} · {serie} · {ventana}, N={n}): media {media}, moda {moda}, desviación estándar {std} y rango {rango}.",
            f"• Tendencia y dinámica: tasa de cambio {tasa} con muestreo efectivo de {hz}.",
            f"• Estabilidad eléctrica (GPIO32): dispersión ADC de {ruido}. Estado de umbrales: {alerta}.",
        ]
        if motivo:
            lineas.append(f"• Nota: respuesta generada por motor estadístico local ({motivo}).")
        return "\n".join(lineas)

    def _lab_llamar_gemini_sync(tm, prompt: str):
        ai_mgr = getattr(tm, "ai_manager", None) if tm is not None else None
        if ai_mgr is None:
            return None, "AIManager no conectado"
        gen_fn = getattr(ai_mgr, "generar_contenido", None)
        if callable(gen_fn):
            try:
                sig = _dash_inspect.signature(gen_fn)
                params = list(sig.parameters.keys())
                if len(params) == 0:
                    res = gen_fn()
                elif "prompt" in params:
                    res = gen_fn(prompt=prompt)
                elif "contents" in params:
                    res = gen_fn(contents=prompt)
                elif "contenido" in params:
                    res = gen_fn(contenido=prompt)
                else:
                    res = gen_fn(prompt)
                if isinstance(res, str) and res.strip():
                    return res.strip(), ""
                if isinstance(res, dict):
                    for k in ("texto", "respuesta", "text", "contenido"):
                        if res.get(k):
                            return str(res[k]).strip(), ""
                txt_res = getattr(res, "text", None)
                if txt_res and str(txt_res).strip():
                    return str(txt_res).strip(), ""
            except Exception as e:
                err_primary = str(e)
        else:
            err_primary = "generar_contenido no disponible"

        client = getattr(ai_mgr, "client", None)
        modelo = getattr(ai_mgr, "modelo_principal", None) or getattr(ai_mgr, "modelo_alternativo", None) or "gemini-2.5-flash"
        if client is not None and hasattr(client, "models"):
            try:
                resp = client.models.generate_content(model=modelo, contents=prompt)
                txt_res = getattr(resp, "text", None)
                if txt_res and str(txt_res).strip():
                    return str(txt_res).strip(), ""
            except Exception as e:
                return None, str(e)[:120]
        return None, err_primary[:120]

    @app.post("/api/dashboard/analizar")
    async def analizar_tendencia_dashboard(request: _DashRequest):
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        if payload.get("ping"):
            return {"ok": True, "origen": "ping", "analisis": "Endpoint listo."}

        st = payload.get("stats") or {}
        if not st.get("n"):
            return {
                "ok": True,
                "origen": "local",
                "analisis": "Aún no hay muestras suficientes en la ventana activa para analizar la tendencia.",
            }

        etiquetas = payload.get("etiquetas") or []
        muestras = payload.get("muestras_recientes") or []
        prompt = (
            "Eres Mayrin, asistente de instrumentación electrónica y metrología. "
            "Analiza la siguiente ventana de mediciones del dashboard en vivo y entrega un diagnóstico técnico breve y claro en español.\n\n"
            f"- Sensor: {payload.get('sensor') or 'Desconocido'} (ID: {payload.get('sensor_id') or 'N/A'})\n"
            f"- Serie analizada: {payload.get('serie_activa') or 'N/A'}\n"
            f"- Ventana temporal: {payload.get('ventana_texto') or 'N/A'}\n"
            f"- Ecuación activa: {payload.get('ecuacion') or 'N/A'}\n"
            f"- Estadísticas: N={st.get('n')}, Media={st.get('media_txt')}, Moda={st.get('moda_txt')}, "
            f"Desv. estándar={st.get('std_txt')}, Mediana={st.get('mediana_txt')}, "
            f"Mín={st.get('min_txt')}, Máx={st.get('max_txt')}, Rango={st.get('rango_txt')}, "
            f"Tasa de cambio={st.get('tasa_txt')}\n"
            f"- Salud de señal: Muestreo={st.get('hz_txt')}, Ruido ADC GPIO32={st.get('ruido_mv_txt')}\n"
            f"- Estado de umbrales: {payload.get('alerta_estado') or 'Sin umbrales'}\n"
            f"- Etiquetas del experimento: {etiquetas[-8:]}\n"
            f"- Últimas muestras (hora, valor): {muestras[-12:]}\n\n"
            "Instrucciones de formato: responde en máximo 4 viñetas breves (sin Markdown complejo ni tablas): "
            "1) Comportamiento y tendencia, 2) Dispersión y ruido del ADC, 3) Interpretación física / anomalías (y relación con etiquetas o umbrales si existen), "
            "4) Recomendación práctica breve."
        )

        try:
            texto_ia, err_ia = await _dash_asyncio.wait_for(
                _dash_asyncio.to_thread(_lab_llamar_gemini_sync, telegram_manager, prompt),
                timeout=25.0,
            )
        except Exception as e:
            texto_ia, err_ia = None, f"Tiempo de espera/error IA: {str(e)[:80]}"

        if texto_ia:
            return {"ok": True, "origen": "ia", "analisis": texto_ia}
        return {
            "ok": True,
            "origen": "local",
            "analisis": _lab_diagnostico_local(payload, err_ia or "IA no disponible"),
        }
    # MAYRIN_LAB_API_END

    logger.info("Dashboard web de Mayrin montado en /dashboard (API: /api/dashboard/estado)")


DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="es">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Mayrin — Dashboard de Instrumentación IoT</title>
  <script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.4/dist/chart.umd.min.js"></script>
  <link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/katex.min.css" onerror="this.onerror=null;this.href='https://cdnjs.cloudflare.com/ajax/libs/KaTeX/0.16.11/katex.min.css';" />
  <script src="https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/katex.min.js" onload="if(window.aplicarFormatoFormulasDOM){window.aplicarFormatoFormulasDOM();}" onerror="var s=document.createElement('script');s.src='https://cdnjs.cloudflare.com/ajax/libs/KaTeX/0.16.11/katex.min.js';s.onload=function(){if(window.aplicarFormatoFormulasDOM){window.aplicarFormatoFormulasDOM();}};document.head.appendChild(s);"></script>
<style>
    :root {
      --bg: #0b1120;
      --card: #111827;
      --card-border: #1f2937;
      --text: #f3f4f6;
      --muted: #9ca3af;
      --accent: #38bdf8;
      --accent-2: #a78bfa;
      --ok: #22c55e;
      --warn: #f59e0b;
      --err: #ef4444;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
      background: radial-gradient(circle at top right, #172554 0%, var(--bg) 42%);
      color: var(--text);
      min-height: 100vh;
    }
    header {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      padding: 16px 24px;
      background: rgba(17, 24, 39, 0.88);
      border-bottom: 1px solid var(--card-border);
      backdrop-filter: blur(8px);
      position: sticky;
      top: 0;
      z-index: 20;
    }
    .brand { display: flex; align-items: center; gap: 12px; }
    .brand h1 { margin: 0; font-size: 1.25rem; letter-spacing: 0.3px; }
    .brand small { color: var(--muted); display: block; font-size: 0.78rem; }
    .controls { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
    .pill {
      display: inline-flex; align-items: center; gap: 6px;
      padding: 6px 11px; border-radius: 999px; font-size: 0.78rem; font-weight: 600;
      background: #1f2937; border: 1px solid #374151;
    }
    .dot { width: 8px; height: 8px; border-radius: 50%; background: var(--muted); }
    .dot.ok { background: var(--ok); box-shadow: 0 0 8px var(--ok); }
    .dot.warn { background: var(--warn); box-shadow: 0 0 8px var(--warn); }
    .dot.err { background: var(--err); box-shadow: 0 0 8px var(--err); }
    select, button {
      background: #1f2937; color: var(--text); border: 1px solid #374151;
      border-radius: 8px; padding: 7px 12px; font-size: 0.82rem; cursor: pointer;
    }
    button:hover, select:hover { border-color: var(--accent); }
    button.primary { background: #0284c7; border-color: #0369a1; font-weight: 600; }
    main { max-width: 1320px; margin: 0 auto; padding: 20px; display: grid; gap: 18px; }
    .grid-top { display: grid; grid-template-columns: repeat(auto-fit, minmax(230px, 1fr)); gap: 14px; }
    .grid-mid { display: grid; grid-template-columns: 2fr 1fr; gap: 16px; }
    .grid-bot { align-items: start;  display: grid; grid-template-columns: 1.5fr 1fr; gap: 16px; }
    @media (max-width: 960px) { .grid-mid, .grid-bot { grid-template-columns: 1fr; } }
    .card {
      background: rgba(17, 24, 39, 0.92);
      border: 1px solid var(--card-border);
      border-radius: 14px;
      padding: 16px 18px;
      box-shadow: 0 6px 24px rgba(0,0,0,0.28);
    }
    .card h2 {
      margin: 0 0 10px 0; font-size: 0.92rem; text-transform: uppercase;
      letter-spacing: 0.6px; color: var(--muted); display: flex;
      justify-content: space-between; align-items: center;
    }
    .kpi-val { font-size: 2rem; font-weight: 700; color: var(--accent); line-height: 1.15; }
    .kpi-sub { margin-top: 6px; font-size: 0.82rem; color: var(--muted); }
    .bar-wrap {
      margin-top: 10px; background: #1f2937; height: 10px; border-radius: 999px;
      position: relative; overflow: hidden;
    }
    .bar-fill {
      height: 100%; width: 0%; background: linear-gradient(90deg, #38bdf8, #a78bfa);
      transition: width 0.35s ease;
    }
    .bar-ref {
      position: absolute; top: 0; bottom: 0; left: 4.3%; width: 2px; background: var(--warn);
    }
    .chart-box { position: relative; height: 310px; }
    .sensor-photo {
      width: 100%; max-height: 210px; object-fit: cover; border-radius: 10px;
      border: 1px solid #374151; margin-bottom: 10px; background: #0f172a;
    }
    .meta-list { list-style: none; padding: 0; margin: 0; display: grid; gap: 7px; font-size: 0.86rem; }
    .meta-list li { display: flex; justify-content: space-between; gap: 10px; border-bottom: 1px dashed #1f2937; padding-bottom: 5px; }
    .meta-list span:first-child { color: var(--muted); }
    code { background: #1e293b; padding: 2px 6px; border-radius: 5px; font-size: 0.82rem; color: #7dd3fc; }
    .catalog { display: grid; grid-template-columns: repeat(auto-fill, minmax(230px, 1fr)); gap: 12px; }
    .sensor-tile {
      background: #0f172a; border: 1px solid #1f2937; border-radius: 11px;
      padding: 12px; cursor: pointer; transition: transform 0.15s, border-color 0.15s;
    }
    .sensor-tile:hover { transform: translateY(-2px); border-color: var(--accent); }
    .sensor-tile img {
      width: 100%; height: 115px; object-fit: cover; border-radius: 8px; margin-bottom: 8px;
    }
    .sensor-tile .title { font-weight: 700; font-size: 0.95rem; }
    .sensor-tile .sub { font-size: 0.78rem; color: var(--muted); margin-top: 3px; }
    .badge {
      display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 0.72rem; font-weight: 600;
    }
    .badge.ok { background: rgba(34,197,94,0.18); color: #86efac; }
    .badge.warn { background: rgba(245,158,11,0.18); color: #fde68a; }
    .badge.err { background: rgba(239,68,68,0.18); color: #fca5a5; }
    .badge.info { background: rgba(56,189,248,0.18); color: #7dd3fc; }
    .events-list {
      max-height: 330px; overflow-y: auto; display: grid; gap: 8px; font-size: 0.81rem;
    }
    .ev-row {
      background: #0f172a; border: 1px solid #1f2937; border-radius: 8px; padding: 8px 10px;
    }
    .ev-row time { color: var(--muted); font-size: 0.73rem; }
    .tabs { display: flex; gap: 6px; }
    .tabs button.active { background: #0284c7; border-color: #38bdf8; }
    .empty { color: var(--muted); font-size: 0.85rem; text-align: center; padding: 18px; }
    .modal-bg {
      position: fixed; inset: 0; background: rgba(0,0,0,0.68); display: none;
      align-items: center; justify-content: center; padding: 18px; z-index: 50;
    }
    .modal-bg.open { display: flex; }
    .modal {
      background: #111827; border: 1px solid #374151; border-radius: 14px;
      max-width: 680px; width: 100%; max-height: 88vh; overflow-y: auto; padding: 20px;
    }
  
    #modalFoto {
      width: 100% !important;
      height: auto !important;
      max-height: 75vh !important;
      object-fit: contain !important;
      background: rgba(2, 6, 23, 0.78);
      border-radius: 10px;
      cursor: zoom-in;
    }
    #fotoActivo {
      cursor: zoom-in;
    }
    .modal-box, .modal-content, .modal-card {
      max-width: min(860px, 94vw) !important;
    }
    .meta-formula {
      display: block !important;
    }
    .formula-math {
      margin-top: 8px;
      padding: 10px 14px;
      background: rgba(15, 23, 42, 0.82);
      border: 1px solid rgba(148, 163, 184, 0.22);
      border-radius: 8px;
      overflow-x: auto;
      color: #f8fafc;
      font-size: 1.02rem;
    }
    .formula-math .katex-display {
      margin: 0.25em 0 !important;
      text-align: left !important;
    }
    .formula-math .katex {
      font-size: 1.05em;
    }
    #lightboxFoto {
      position: fixed;
      inset: 0;
      background: rgba(2, 6, 23, 0.94);
      display: none;
      align-items: center;
      justify-content: center;
      z-index: 9999;
      padding: 20px;
      cursor: zoom-out;
    }
    #lightboxFoto.open {
      display: flex;
    }
    #lightboxFoto img {
      max-width: 96vw;
      max-height: 94vh;
      width: auto;
      height: auto;
      object-fit: contain;
      border-radius: 10px;
      box-shadow: 0 20px 60px rgba(0, 0, 0, 0.65);
    }

  
    .formula-line {
      margin: 4px 0;
    }
    .formula-line + .formula-line {
      border-top: 1px dashed rgba(148, 163, 184, 0.22);
      padding-top: 6px;
    }

  
    /* MAYRIN_LAB_CSS_START */
    .lab-toolbar {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      margin: 8px 0 10px;
      padding: 7px 10px;
      border-radius: 10px;
      background: rgba(15, 23, 42, 0.65);
      border: 1px solid rgba(148, 163, 184, 0.18);
    }
    .lab-toolbar-group {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 6px;
    }
    .lab-toolbar label {
      font-size: 0.78rem;
      color: #9ca3af;
    }
    .lab-select, .lab-input {
      background: #0f172a;
      color: #e5e7eb;
      border: 1px solid rgba(148, 163, 184, 0.28);
      border-radius: 8px;
      padding: 5px 9px;
      font-size: 0.8rem;
      outline: none;
    }
    .lab-select:focus, .lab-input:focus {
      border-color: #38bdf8;
    }
    .lab-btn {
      background: rgba(30, 41, 59, 0.9);
      color: #e5e7eb;
      border: 1px solid rgba(148, 163, 184, 0.28);
      border-radius: 8px;
      padding: 5px 10px;
      font-size: 0.8rem;
      cursor: pointer;
      transition: all 0.15s ease;
    }
    .lab-btn:hover {
      border-color: #38bdf8;
      background: rgba(56, 189, 248, 0.14);
    }
    .lab-btn.active, .lab-btn.warn {
      border-color: #f59e0b;
      background: rgba(245, 158, 11, 0.18);
      color: #fde68a;
    }
    .lab-btn.primary {
      border-color: #38bdf8;
      background: rgba(56, 189, 248, 0.2);
      color: #e0f2fe;
      font-weight: 600;
    }
    .lab-btn.ai {
      border-color: #a78bfa;
      background: linear-gradient(135deg, rgba(167, 139, 250, 0.22), rgba(56, 189, 248, 0.2));
      color: #f3e8ff;
      font-weight: 600;
    }
    .lab-btn:disabled {
      opacity: 0.55;
      cursor: wait;
    }
    .lab-below-chart {
      margin-top: 12px;
      padding-top: 10px;
      border-top: 1px solid rgba(148, 163, 184, 0.16);
    }
    .lab-card-head {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      margin-bottom: 10px;
    }
    .lab-card-title {
      font-size: 0.94rem;
      font-weight: 700;
      color: #f1f5f9;
      margin: 0;
    }
    .lab-context-pill {
      font-size: 0.75rem;
      padding: 3px 9px;
      border-radius: 999px;
      font-weight: 600;
      border: 1px solid rgba(56, 189, 248, 0.45);
      background: rgba(56, 189, 248, 0.14);
      color: #bae6fd;
    }
    .lab-context-pill.volt {
      border-color: rgba(167, 139, 250, 0.5);
      background: rgba(167, 139, 250, 0.16);
      color: #ddd6fe;
    }
    .lab-context-pill.paused {
      border-color: rgba(245, 158, 11, 0.55);
      background: rgba(245, 158, 11, 0.18);
      color: #fde68a;
    }
    .lab-stats-grid {
      display: grid;
      grid-template-columns: repeat(4, minmax(0, 1fr));
      gap: 8px;
    }
    @media (max-width: 980px) {
      .lab-stats-grid {
        grid-template-columns: repeat(2, minmax(0, 1fr));
      }
    }
    .lab-stat-box {
      background: rgba(30, 41, 59, 0.62);
      border: 1px solid rgba(148, 163, 184, 0.16);
      border-radius: 9px;
      padding: 8px 10px;
      cursor: pointer;
      transition: border-color 0.16s ease, background 0.16s ease, transform 0.14s ease, box-shadow 0.16s ease;
      position: relative;
      user-select: none;
    }
    .lab-stat-box:hover, .lab-stat-box:focus-visible {
      border-color: rgba(56, 189, 248, 0.65);
      background: rgba(30, 41, 59, 0.92);
      transform: translateY(-1px);
      box-shadow: 0 4px 14px rgba(14, 165, 233, 0.16);
      outline: none;
    }
    .lab-stat-lbl {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 6px;
      font-size: 0.69rem;
      color: #9ca3af;
      text-transform: uppercase;
      letter-spacing: 0.04em;
    }
    .lab-stat-info-ic {
      font-size: 0.78rem;
      color: #64748b;
      transition: color 0.15s ease;
    }
    .lab-stat-box:hover .lab-stat-info-ic {
      color: #38bdf8;
    }
    .lab-stat-val {
      font-size: 1.02rem;
      font-weight: 700;
      color: #f8fafc;
      margin-top: 2px;
      word-break: break-word;
    }
    .lab-stat-sub {
      font-size: 0.71rem;
      color: #94a3b8;
      margin-top: 2px;
    }
    .lab-tools-row {
      margin-top: 14px;
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(320px, 1fr));
      gap: 14px;
    }
    .lab-card {
      background: rgba(15, 23, 42, 0.78);
      border: 1px solid rgba(148, 163, 184, 0.18);
      border-radius: 14px;
      padding: 14px 16px;
    }
    .lab-row {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 8px;
      margin-bottom: 9px;
    }
    .lab-alert-badge {
      display: inline-block;
      padding: 3px 9px;
      border-radius: 999px;
      font-size: 0.74rem;
      font-weight: 600;
      background: rgba(148, 163, 184, 0.16);
      color: #cbd5e1;
    }
    .lab-alert-badge.ok {
      background: rgba(16, 185, 129, 0.18);
      color: #6ee7b7;
    }
    .lab-alert-badge.danger {
      background: rgba(239, 68, 68, 0.24);
      color: #fecaca;
      border: 1px solid rgba(239, 68, 68, 0.6);
    }
    .lab-sound-lbl {
      font-size: 0.78rem;
      color: #cbd5e1;
      display: inline-flex;
      align-items: center;
      gap: 5px;
      cursor: pointer;
      padding: 4px 8px;
      border-radius: 8px;
      border: 1px solid transparent;
      transition: all 0.18s ease;
    }
    .lab-sound-lbl.ringing {
      background: rgba(239, 68, 68, 0.25);
      border-color: rgba(239, 68, 68, 0.75);
      color: #fecaca;
      font-weight: 700;
      animation: labPulseAlarm 0.75s infinite alternate;
    }
    @keyframes labPulseAlarm {
      from { box-shadow: 0 0 0 0 rgba(239, 68, 68, 0.55); }
      to { box-shadow: 0 0 12px 2px rgba(239, 68, 68, 0.35); }
    }
    .lab-kpi-alert {
      border-color: #ef4444 !important;
      box-shadow: 0 0 0 2px rgba(239, 68, 68, 0.35), 0 0 18px rgba(239, 68, 68, 0.25) !important;
    }
    .lab-chip {
      font-size: 0.74rem;
      padding: 3px 8px;
      border-radius: 999px;
      background: rgba(56, 189, 248, 0.12);
      border: 1px solid rgba(56, 189, 248, 0.28);
      color: #bae6fd;
      cursor: pointer;
    }
    .lab-chip:hover {
      background: rgba(56, 189, 248, 0.25);
    }
    .lab-tags-list {
      list-style: none;
      margin: 8px 0 0;
      padding: 0;
      max-height: 140px;
      overflow-y: auto;
      display: flex;
      flex-direction: column;
      gap: 6px;
    }
    .lab-tags-list li {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      font-size: 0.8rem;
      padding: 6px 9px;
      border-radius: 8px;
      background: rgba(30, 41, 59, 0.55);
      border: 1px solid rgba(148, 163, 184, 0.14);
    }
    .lab-ai-box {
      background: rgba(15, 23, 42, 0.72);
      border: 1px solid rgba(167, 139, 250, 0.28);
      border-radius: 10px;
      padding: 12px;
      font-size: 0.85rem;
      line-height: 1.5;
      color: #e2e8f0;
      white-space: pre-line;
      min-height: 120px;
    }
    .lab-ai-meta {
      font-size: 0.74rem;
      color: #94a3b8;
      margin-top: 8px;
      display: flex;
      justify-content: space-between;
      gap: 8px;
      flex-wrap: wrap;
    }
    /* Modal explicativo para bloques de estadistica descriptiva */
    .lab-modal-backdrop {
      position: fixed;
      inset: 0;
      background: rgba(2, 6, 23, 0.76);
      backdrop-filter: blur(4px);
      display: none;
      align-items: center;
      justify-content: center;
      padding: 16px;
      z-index: 9999;
    }
    .lab-modal-backdrop.open {
      display: flex;
    }
    .lab-modal-card {
      width: 100%;
      max-width: 560px;
      max-height: 88vh;
      overflow-y: auto;
      background: #0f172a;
      border: 1px solid rgba(56, 189, 248, 0.35);
      border-radius: 16px;
      padding: 18px 20px;
      box-shadow: 0 22px 55px rgba(0, 0, 0, 0.6);
      color: #e2e8f0;
    }
    .lab-modal-head {
      display: flex;
      align-items: flex-start;
      justify-content: space-between;
      gap: 12px;
      margin-bottom: 12px;
      padding-bottom: 10px;
      border-bottom: 1px solid rgba(148, 163, 184, 0.16);
    }
    .lab-modal-title {
      margin: 0;
      font-size: 1.08rem;
      font-weight: 700;
      color: #f8fafc;
    }
    .lab-modal-ctx {
      font-size: 0.76rem;
      color: #94a3b8;
      margin-top: 4px;
    }
    .lab-modal-close {
      background: rgba(30, 41, 59, 0.9);
      color: #cbd5e1;
      border: 1px solid rgba(148, 163, 184, 0.28);
      border-radius: 8px;
      padding: 4px 10px;
      font-size: 1rem;
      cursor: pointer;
      line-height: 1.2;
    }
    .lab-modal-close:hover {
      border-color: #38bdf8;
      color: #fff;
    }
    .lab-modal-live {
      background: linear-gradient(135deg, rgba(30, 41, 59, 0.92), rgba(15, 23, 42, 0.95));
      border: 1px solid rgba(56, 189, 248, 0.28);
      border-radius: 12px;
      padding: 12px 14px;
      margin-bottom: 14px;
      display: flex;
      flex-wrap: wrap;
      align-items: baseline;
      justify-content: space-between;
      gap: 10px;
    }
    .lab-modal-live-val {
      font-size: 1.45rem;
      font-weight: 800;
      color: #38bdf8;
    }
    .lab-modal-live-sub {
      font-size: 0.82rem;
      color: #cbd5e1;
    }
    .lab-modal-sec {
      margin-bottom: 12px;
    }
    .lab-modal-sec h4 {
      margin: 0 0 4px;
      font-size: 0.78rem;
      text-transform: uppercase;
      letter-spacing: 0.05em;
      color: #7dd3fc;
    }
    .lab-modal-sec p {
      margin: 0;
      font-size: 0.86rem;
      line-height: 1.5;
      color: #cbd5e1;
    }
    .lab-modal-formula {
      margin-top: 6px;
      padding: 7px 10px;
      border-radius: 8px;
      background: rgba(30, 41, 59, 0.65);
      border: 1px solid rgba(148, 163, 184, 0.18);
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      font-size: 0.82rem;
      color: #e0f2fe;
    }
    /* MAYRIN_LAB_CSS_END */
  
    .zoom-bar { display:inline-flex; align-items:center; gap:5px; flex-wrap:wrap; margin-left:8px; }
    .zoom-btn { background:rgba(148,163,184,0.14); color:#e2e8f0; border:1px solid rgba(148,163,184,0.28); border-radius:7px; padding:3px 9px; font-size:0.78rem; font-weight:600; cursor:pointer; transition:all .15s; }
    .zoom-btn:hover { background:rgba(56,189,248,0.22); border-color:#38bdf8; color:#fff; }
    .zoom-btn.active { background:#0284c7; border-color:#38bdf8; color:#fff; }
    .hist-collapsible { margin-bottom:18px; padding:0; overflow:hidden; }
    .hist-collapsible > summary { list-style:none; cursor:pointer; padding:14px 18px; display:flex; align-items:center; justify-content:space-between; gap:12px; user-select:none; }
    .hist-collapsible > summary::-webkit-details-marker { display:none; }
    .hist-collapsible > summary:hover { background:rgba(56,189,248,0.06); }
    .hist-chev { transition:transform .2s ease; display:inline-block; font-size:0.85rem; color:#94a3b8; }
    .hist-collapsible[open] .hist-chev { transform:rotate(180deg); color:#38bdf8; }
    .hist-body { padding:0 18px 18px 18px; border-top:1px solid rgba(148,163,184,0.15); }
    .hist-toolbar { display:flex; flex-wrap:wrap; align-items:center; justify-content:space-between; gap:8px; margin:14px 0 10px 0; }
    .hist-filters { display:flex; flex-wrap:wrap; align-items:center; gap:8px; margin-bottom:10px; font-size:0.82rem; color:#cbd5e1; }
    .hist-filters select, .hist-filters input[type="datetime-local"] { background:#0f172a; color:#e2e8f0; border:1px solid rgba(148,163,184,0.3); border-radius:7px; padding:4px 8px; font-size:0.8rem; }
    .hist-summary-txt { font-size:0.82rem; color:#94a3b8; margin-bottom:10px; }
    .hist-chart-wrap { position:relative; height:290px; width:100%; }
    .hist-empty { position:absolute; inset:0; display:none; align-items:center; justify-content:center; text-align:center; padding:18px; color:#94a3b8; background:rgba(15,23,42,0.72); border-radius:10px; font-size:0.88rem; }
    .hist-empty.show { display:flex; }
    .mayrin-toast-container { position:fixed; right:18px; bottom:20px; z-index:9999; display:flex; flex-direction:column; gap:10px; max-width:340px; pointer-events:none; }
    .mayrin-toast { pointer-events:auto; background:rgba(15,23,42,0.96); border:1px solid rgba(56,189,248,0.45); border-left:4px solid #38bdf8; color:#f8fafc; padding:11px 14px; border-radius:10px; box-shadow:0 10px 28px rgba(0,0,0,0.45); font-size:0.84rem; line-height:1.35; animation:toastSlideIn .22s ease-out; transition:opacity .25s ease, transform .25s ease; }
    .mayrin-toast.warn { border-color:rgba(245,158,11,0.55); border-left-color:#f59e0b; }
    .mayrin-toast.ok { border-color:rgba(34,197,94,0.55); border-left-color:#22c55e; }
    .mayrin-toast.err { border-color:rgba(239,68,68,0.6); border-left-color:#ef4444; }
    .mayrin-toast.hide { opacity:0; transform:translateX(18px); }
    @keyframes toastSlideIn { from { opacity:0; transform:translateX(22px); } to { opacity:1; transform:translateX(0); } }
    .umbral-modo-sel { background:#0f172a; color:#e2e8f0; border:1px solid rgba(148,163,184,0.32); border-radius:7px; padding:4px 8px; font-size:0.8rem; }
</style>
<style id="mayrinLabFoldCss">#secUmbralesExp>summary::-webkit-details-marker,#secDiagnosticoMayrin>summary::-webkit-details-marker{display:none;}#secUmbralesExp[open]>summary .lab-fold-chev,#secDiagnosticoMayrin[open]>summary .lab-fold-chev{transform:rotate(180deg);}</style></head>
<body>
  <header>
    <div class="brand">
      <div>
        <h1>✨ Mayrin — Dashboard en Tiempo Real</h1>
        <small id="subtitulo">Instrumentación IoT · ESP32 + MQTT + IA</small>
      </div>
    </div>
    <div class="controls">
      <span class="pill"><span id="dotMqtt" class="dot"></span><span id="txtMqtt">MQTT</span></span>
      <span class="pill"><span id="dotEsp" class="dot"></span><span id="txtEsp">ESP32</span></span>
      <span class="pill"><span id="dotModo" class="dot"></span><span id="txtModo">En espera</span></span>
      <select id="selIntervalo" title="Frecuencia de actualización">
        <option value="1000">1 s</option>
        <option value="2000" selected>2 s</option>
        <option value="5000">5 s</option>
        <option value="0">Pausar</option>
      </select>
      <button class="primary" onclick="exportarCSV()">⬇ Exportar CSV</button>
    </div>
  </header>

  <main>
    <section class="grid-top">
      <div class="card">
        <h2>Magnitud física <span id="badgeModo" class="badge info">—</span></h2>
        <div class="kpi-val" id="kpiMagnitud">—</div>
        <div class="kpi-sub" id="kpiMagnitudSub">Esperando lectura en vivo...</div>
      </div>
      <div class="card">
        <h2>Señal eléctrica ADC <span id="kpiPin" class="badge info">GPIO32</span></h2>
        <div class="kpi-val" id="kpiVoltaje">—</div>
        <div class="kpi-sub" id="kpiVoltajeSub">Referencia desconectado: ~142 mV</div>
        <div class="bar-wrap" title="Escala 0 a 3.3 V (marca amarilla = 142 mV pulldown)">
          <div class="bar-ref"></div>
          <div id="barVoltaje" class="bar-fill"></div>
        </div>
      </div>
      <div class="card">
        <h2>Sensor activo</h2>
        <div class="kpi-val" style="font-size:1.45rem;" id="kpiSensor">—</div>
        <div class="kpi-sub" id="kpiSensorSub">Sin unidad física confirmada</div>
      </div>
      <div class="card">
        <h2>Estadísticas de sesión</h2>
        <div class="kpi-val" style="font-size:1.35rem;" id="kpiStats">—</div>
        <div class="kpi-sub" id="kpiStatsSub">Muestras: 0</div>
      </div>
    </section>

    <section class="grid-mid">
      <div class="card">
        <h2 style="flex-wrap:wrap;gap:8px;">
          <span style="display:inline-flex;align-items:center;gap:8px;flex-wrap:wrap;">
            <span>Evolución temporal</span>
            <span id="badgeZoomVivo" class="badge info" style="font-size:0.72rem;">En vivo</span>
          </span>
          <span style="display:inline-flex;align-items:center;gap:6px;flex-wrap:wrap;">
            <span class="tabs">
              <button id="btnSerieMag" class="active" onclick="cambiarSerie('magnitud')">Magnitud física</button>
              <button id="btnSerieVolt" onclick="cambiarSerie('voltaje')">Voltaje (V)</button>
            </span>
            <span class="zoom-bar" title="Zoom estable (Ctrl + rueda o botones · doble clic para restablecer)">
              <button class="zoom-btn" onclick="zoomVivo(+1)" title="Acercar">+</button>
              <button class="zoom-btn" onclick="zoomVivo(-1)" title="Alejar">−</button>
              <button class="zoom-btn" onclick="panVivo(-1)" title="Desplazar atrás">◀</button>
              <button class="zoom-btn" onclick="panVivo(+1)" title="Desplazar adelante">▶</button>
              <button class="zoom-btn" onclick="resetZoomVivo()" title="Restablecer / Seguir en vivo">Restablecer / Seguir en vivo</button>
            </span>
          </span>
        </h2>
        <div class="chart-box">
          <canvas id="graficaVivo"></canvas>
        </div>
      </div>

      <div class="card">
        <h2>Ficha del sensor activo</h2>
        <img id="fotoActivo" class="sensor-photo" style="display:none;" alt="Foto del sensor activo" />
        <ul class="meta-list" id="metaActivo"></ul>
      </div>
    </section>

    <details id="secHistorialPasado" class="card hist-collapsible">
      <summary>
        <span style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;">
          <strong style="font-size:1.02rem;color:#f8fafc;">🕒 Historial de Gráficas Pasadas</strong>
          <span class="badge info" id="badgeHistPasadoEstado">Clic para desplegar</span>
        </span>
        <span class="hist-chev">▼</span>
      </summary>
      <div class="hist-body">
        <div class="hist-toolbar">
          <span style="display:inline-flex;align-items:center;gap:8px;flex-wrap:wrap;">
            <span id="badgeZoomHistPas" class="badge info" style="font-size:0.74rem;">Vista completa del tramo</span>
          </span>
          <span class="zoom-bar">
            <button id="btnHistPasMag" class="zoom-btn active" onclick="histPasCambiarSerie('magnitud')">Magnitud física</button>
            <button id="btnHistPasVolt" class="zoom-btn" onclick="histPasCambiarSerie('voltaje')">Voltaje (V)</button>
            <button class="zoom-btn" onclick="histPasZoom(+1)" title="Acercar historial">+</button>
            <button class="zoom-btn" onclick="histPasZoom(-1)" title="Alejar historial">−</button>
            <button class="zoom-btn" onclick="histPasPan(-1)" title="Desplazar atrás">◀</button>
            <button class="zoom-btn" onclick="histPasPan(+1)" title="Desplazar adelante">▶</button>
            <button class="zoom-btn" onclick="histPasResetZoom()" title="Restablecer zoom">Restablecer</button>
            <button class="zoom-btn active" onclick="histPasExportarCSV()">⬇ CSV del tramo</button>
          </span>
        </div>

        <div class="hist-filters">
          <label>Sensor:</label>
          <select id="histPasSensorSelect" onchange="histPasCargar()"></select>

          <button class="zoom-btn hist-rango-btn" data-rango="15m" onclick="histPasRango('15m')">15 min</button>
          <button class="zoom-btn hist-rango-btn" data-rango="1h" onclick="histPasRango('1h')">1 h</button>
          <button class="zoom-btn hist-rango-btn" data-rango="hoy" onclick="histPasRango('hoy')">Hoy</button>
          <button class="zoom-btn hist-rango-btn active" data-rango="todo" onclick="histPasRango('todo')">Todo</button>

          <label>Desde:</label>
          <input id="histPasDesde" type="datetime-local" />
          <label>Hasta:</label>
          <input id="histPasHasta" type="datetime-local" />
          <button class="zoom-btn" onclick="histPasAplicarFechas()">Aplicar</button>

          <label>Sesión:</label>
          <select id="histPasSesionSelect" onchange="histPasAplicarSesion()" style="max-width:340px;">
            <option value="todas">Todas las sesiones del filtro</option>
          </select>
        </div>

        <div id="histPasResumen" class="hist-summary-txt">Despliega y selecciona un sensor para consultar sesiones anteriores.</div>

        <div class="hist-chart-wrap">
          <canvas id="graficaHistPasado"></canvas>
          <div id="histPasEmpty" class="hist-empty show">No hay lecturas en el rango seleccionado. Prueba cambiar a «Todo» o elegir otro sensor.</div>
        </div>
      </div>
    </details>

    <section class="grid-bot">
      <div class="card"><h2>Sensores guardados en memoria <span id="countCatalogo" class="badge info">0</span></h2>
        <div class="catalog" id="catalogoSensores">
          <div class="empty">Cargando catálogo...</div>
        </div>
      </div>

      <div class="card"><h2>Eventos recientes (MQTT / Hardware)</h2>
        <div class="events-list" id="listaEventos">
          <div class="empty">Sin eventos recientes.</div>
        </div>
      </div>
    </section>
  </main>

  <div class="modal-bg" id="modalSensor" onclick="if(event.target===this) cerrarModal()">
    <div class="modal">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:12px;">
        <h3 id="modalTitulo" style="margin:0;">Ficha técnica</h3>
        <button onclick="cerrarModal()">✕ Cerrar</button>
      </div>
      <img id="modalFoto" class="sensor-photo" style="display:none;max-height:260px;" alt="Foto sensor" />
      <ul class="meta-list" id="modalMeta"></ul>
      <div style="margin-top:14px;height:210px;position:relative;" id="modalChartWrap">
        <canvas id="graficaModal"></canvas>
      </div>
    </div>
  </div>

  <script>
    let modoSerie = 'magnitud';
    let ultimoEstado = null;
    let timerId = null;
    let chartVivo = null;
    let chartModal = null;

    let offsetServidorMs = 0;

    function escHtml(v) {
      return String(v ?? '')
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
    }


    /* MAYRIN_MATH_START */
    const BS = String.fromCharCode(92);

    function abrirLightbox(src) {
      if (!src) return;
      const lb = document.getElementById('lightboxFoto');
      const img = document.getElementById('lightboxImg');
      if (!lb || !img) return;
      img.src = src;
      lb.classList.add('open');
    }

    function cerrarLightbox() {
      const lb = document.getElementById('lightboxFoto');
      if (lb) lb.classList.remove('open');
    }

    function escaparHtmlMath(t) {
      return String(t || '')
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;');
    }

    function quitarParensExternos(s) {
      let res = s.trim();
      while (res.startsWith('(') && res.endsWith(')')) {
        let d = 0, envuelve = true;
        for (let i = 0; i < res.length; i++) {
          if (res[i] === '(') d++;
          else if (res[i] === ')') d--;
          if (d === 0 && i < res.length - 1) { envuelve = false; break; }
        }
        if (!envuelve) break;
        res = res.slice(1, -1).trim();
      }
      return res;
    }

    function convertirFraccionesLatex(s) {
      let out = s;
      for (let iter = 0; iter < 12; iter++) {
        const idx = out.indexOf('/');
        if (idx === -1) break;

        let lEnd = idx - 1;
        while (lEnd >= 0 && out[lEnd] === ' ') lEnd--;
        if (lEnd < 0) break;
        let lStart = lEnd;
        if (out[lEnd] === ')') {
          let depth = 0;
          for (let i = lEnd; i >= 0; i--) {
            if (out[i] === ')') depth++;
            else if (out[i] === '(') {
              depth--;
              if (depth === 0) { lStart = i; break; }
            }
          }
          while (lStart > 0 && /[A-Za-z0-9_{}]/.test(out[lStart - 1])) lStart--;
          if (lStart > 0 && out[lStart - 1] === BS) lStart--;
        } else {
          let brace = (out[lEnd] === '}' ? 1 : 0);
          while (lStart > 0) {
            const prev = out[lStart - 1];
            if (prev === '}') brace++;
            else if (prev === '{') brace = Math.max(0, brace - 1);
            if (brace === 0 && !/[A-Za-z0-9_.{}^]/.test(prev) && prev !== BS) break;
            lStart--;
          }
        }

        let rStart = idx + 1;
        while (rStart < out.length && out[rStart] === ' ') rStart++;
        if (rStart >= out.length) break;
        let rEnd = rStart;
        if (out[rStart] === '(') {
          let depth = 0;
          for (let i = rStart; i < out.length; i++) {
            if (out[i] === '(') depth++;
            else if (out[i] === ')') {
              depth--;
              if (depth === 0) { rEnd = i; break; }
            }
          }
          if (rEnd + 1 < out.length && out[rEnd + 1] === '^') {
            rEnd++;
            if (rEnd + 1 < out.length && out[rEnd + 1] === '{') {
              let bd = 0;
              for (let i = rEnd + 1; i < out.length; i++) {
                if (out[i] === '{') bd++;
                else if (out[i] === '}') { bd--; if (bd === 0) { rEnd = i; break; } }
              }
            }
          }
        } else {
          let brace = (out[rStart] === '{' ? 1 : 0);
          while (rEnd + 1 < out.length) {
            const nxt = out[rEnd + 1];
            if (nxt === '{') brace++;
            else if (nxt === '}') brace = Math.max(0, brace - 1);
            if (brace === 0 && !/[A-Za-z0-9_.{}^]/.test(nxt) && nxt !== BS) break;
            rEnd++;
          }
        }

        const num = quitarParensExternos(out.slice(lStart, lEnd + 1));
        const den = quitarParensExternos(out.slice(rStart, rEnd + 1));
        if (!num || !den) break;
        out = out.slice(0, lStart) + BS + 'frac{' + num + '}{' + den + '}' + out.slice(rEnd + 1);
      }
      return out;
    }

    function textoALatexLinea(expr) {
      let s = String(expr || '').trim();
      s = s.replace(/[*][*]/g, '^');
      s = s.replace(/([0-9]+(?:[.][0-9]+)?)[eE]([+-]?)([0-9]+)/g, function(_, m, sig, exp) {
        return m + ' ' + BS + 'times 10^{' + (sig === '-' ? '-' : '') + parseInt(exp, 10) + '}';
      });
      s = s.replace(new RegExp(BS + '^[(]([^()]+)[)]', 'g'), '^{$1}');
      s = s.replace(new RegExp(BS + '^([+-]?[A-Za-z0-9.]+)', 'g'), '^{$1}');
      s = s.replace(/([A-Za-z])_([A-Za-z0-9]+)/g, function(_, base, sub) {
        return base + '_{' + (/^[A-Za-z]{2,}$/.test(sub) ? BS + 'text{' + sub + '}' : sub) + '}';
      });
      s = s.replace(/[(]°C[)]/g, '({}^{' + BS + 'circ}' + BS + 'text{C})');
      s = s.replace(/[(]K[)]/g, '(' + BS + 'text{K})');
      s = s.replace(/°C/g, '{}^{' + BS + 'circ}' + BS + 'text{C}');
      s = s.replace(/°/g, '{}^{' + BS + 'circ}');
      s = s.replace(/±/g, ' ' + BS + 'pm ');
      s = s.replace(/<=/g, ' ' + BS + 'le ').replace(/>=/g, ' ' + BS + 'ge ');
      s = s.replace(/->[ ]*([^=/*^;]+)/g, function(_, rhs) {
        const t = rhs.trim();
        if (/[A-Za-z]{3,}/.test(t)) {
          return ' ' + BS + 'rightarrow ' + BS + 'text{' + t + '}';
        }
        return ' ' + BS + 'rightarrow ' + t;
      });
      s = s.replace(/->/g, ' ' + BS + 'rightarrow ');
      s = s.replace(/Beta|beta/g, BS + 'beta');
      s = s.replace(/Omega|Ohm/g, BS + 'Omega');
      s = s.replace(/(^|[^A-Za-z])ln[(]/g, '$1' + BS + 'ln(');
      s = s.replace(/(^|[^A-Za-z])log10[(]/g, '$1' + BS + 'log_{10}(');
      s = s.replace(/(^|[^A-Za-z])log[(]/g, '$1' + BS + 'log(');
      s = s.replace(/(^|[^A-Za-z])exp[(]/g, '$1' + BS + 'exp(');
      s = s.replace(/[*]/g, ' ' + BS + 'cdot ').replace(/·/g, ' ' + BS + 'cdot ');
      s = convertirFraccionesLatex(s);
      return s;
    }

    function renderFormulaMath(texto) {
      const raw = String(texto || '').trim();
      if (!raw || raw === '—' || raw === '-') {
        return '<code>—</code>';
      }
      const pareceEcuacion = /[=/*^·]|ln[(]|exp[(]|log[(]/i.test(raw);
      if (!pareceEcuacion) {
        return '<code>' + escaparHtmlMath(raw) + '</code>';
      }
      const partes = raw.split(';').map(function(p) { return p.trim(); }).filter(Boolean);
      if (typeof katex !== 'undefined' && typeof katex.renderToString === 'function') {
        try {
          const bloques = partes.map(function(p) {
            const latex = textoALatexLinea(p);
            return '<div class="formula-line">' + katex.renderToString(latex, { throwOnError: false, displayMode: true }) + '</div>';
          }).join('');
          return '<div class="formula-math" title="' + escaparHtmlMath(raw) + '">' + bloques + '</div>';
        } catch (err) {}
      }
      const fb = partes.map(function(p) {
        const lin = escaparHtmlMath(p)
          .replace(/([0-9]+(?:[.][0-9]+)?)[eE]([+-]?)([0-9]+)/g, function(_, m, sig, exp) {
            return m + ' × 10<sup>' + (sig === '-' ? '-' : '') + parseInt(exp, 10) + '</sup>';
          })
          .replace(new RegExp(BS + '^([+-]?[A-Za-z0-9.]+)', 'g'), '<sup>$1</sup>')
          .replace(/([A-Za-z])_([A-Za-z0-9]+)/g, '$1<sub>$2</sub>')
          .replace(/[*]/g, ' · ');
        return '<div class="formula-line">' + lin + '</div>';
      }).join('');
      return '<div class="formula-math" title="' + escaparHtmlMath(raw) + '">' + fb + '</div>';
    }

    let _mayrinMathBusy = false;

    function aplicarFormatoFormulasDOM() {
      if (_mayrinMathBusy) return;
      _mayrinMathBusy = true;
      try {
        const katexListo = (typeof katex !== 'undefined' && typeof katex.renderToString === 'function');
        const modo = katexListo ? 'katex' : 'html';
        ['metaActivo', 'modalMeta'].forEach(function(id) {
          const ul = document.getElementById(id);
          if (!ul) return;
          Array.from(ul.querySelectorAll('li')).forEach(function(li) {
            const primer = li.firstElementChild;
            if (!primer) return;
            const etiqueta = (primer.textContent || '').trim();
            if (!/(ecuaci|f.rmula)/i.test(etiqueta) || /tipo/i.test(etiqueta)) return;

            let raw = li.getAttribute('data-raw-formula');
            if (!raw) {
              const valEl = li.children[1];
              if (!valEl) return;
              raw = (valEl.getAttribute('title') || valEl.textContent || '').trim();
              if (!raw || raw === '—' || raw === '-') return;
              li.setAttribute('data-raw-formula', raw);
            }
            const firma = modo + ':' + raw;
            if (li.getAttribute('data-math-sig') === firma) return;

            li.classList.add('meta-formula');
            while (li.children.length > 1) {
              li.removeChild(li.lastElementChild);
            }
            const cont = document.createElement('div');
            cont.innerHTML = renderFormulaMath(raw);
            if (cont.firstElementChild) {
              li.appendChild(cont.firstElementChild);
            }
            li.setAttribute('data-math-sig', firma);
          });
        });
      } finally {
        _mayrinMathBusy = false;
      }
    }
    window.aplicarFormatoFormulasDOM = aplicarFormatoFormulasDOM;
    /* MAYRIN_MATH_END */
    function fmtHora(iso) {
      if (!iso) return '—';
      const d = new Date(iso);
      if (isNaN(d.getTime())) return String(iso).slice(-8);
      try {
        return d.toLocaleTimeString('en-US', {
          hour: 'numeric',
          minute: '2-digit',
          second: '2-digit',
          hour12: true,
          timeZone: 'America/Bogota'
        });
      } catch (e) {
        return d.toLocaleTimeString('en-US', {
          hour: 'numeric',
          minute: '2-digit',
          second: '2-digit',
          hour12: true
        });
      }
    }

    function iniciarRelojSincronizado() {
      const txtMqtt = document.getElementById('txtMqtt');
      const pillRef = txtMqtt ? txtMqtt.parentElement : null;
      const contenedor = pillRef ? pillRef.parentElement : null;
      if (contenedor && !document.getElementById('txtReloj')) {
        const pill = document.createElement(pillRef.tagName || 'div');
        pill.className = pillRef.className || '';
        pill.id = 'pillReloj';
        pill.innerHTML = '<span class="dot ok" style="background:#38bdf8;"></span><span id="txtReloj">Hora: —</span>';
        contenedor.appendChild(pill);
      }
      const tick = () => {
        const el = document.getElementById('txtReloj');
        if (!el) return;
        const ahoraSync = new Date(Date.now() + offsetServidorMs);
        el.textContent = `Hora: ${fmtHora(ahoraSync.toISOString())}`;
      };
      tick();
      setInterval(tick, 1000);
    }

    function cambiarSerie(nueva) {
      modoSerie = nueva;
      document.getElementById('btnSerieMag').classList.toggle('active', nueva === 'magnitud');
      document.getElementById('btnSerieVolt').classList.toggle('active', nueva === 'voltaje');
      if (ultimoEstado) renderGrafica(ultimoEstado.sensor_activo);
    }

    function initChart() {
      if (typeof Chart === 'undefined') return;
      const ctx = document.getElementById('graficaVivo').getContext('2d');
      chartVivo = new Chart(ctx, {
        type: 'line',
        data: { labels: [], datasets: [{ label: 'Lectura', data: [], borderColor: '#38bdf8', backgroundColor: 'rgba(56,189,248,0.14)', fill: true, tension: 0.25, pointRadius: 2.5 }] },
        options: {
          responsive: true, maintainAspectRatio: false, animation: false,
          plugins: { legend: { labels: { color: '#e5e7eb' } } },
          scales: {
            x: {
              title: { display: true, text: 'Hora (AM / PM)', color: '#cbd5e1', font: { size: 12, weight: '600' }, padding: { top: 6 } },
              ticks: { color: '#9ca3af', maxTicksLimit: 8 },
              grid: { color: 'rgba(255,255,255,0.06)' }
            },
            y: {
              title: { display: true, text: 'Magnitud física', color: '#cbd5e1', font: { size: 12, weight: '600' }, padding: { bottom: 6 } },
              ticks: { color: '#9ca3af' },
              grid: { color: 'rgba(255,255,255,0.08)' }
            }
          }
        }
      });
    }

    window._vivoZoom = { activo: false, startMs: null, endMs: null };
    window._vivoUltimoSa = null;
    window._serieAntesDesconexion = null;

    function _parseMsDash(iso) {
      if (!iso) return NaN;
      const ms = new Date(iso).getTime();
      return isNaN(ms) ? NaN : ms;
    }

    function _aplicarEstadoPestanasDesconexion(sa) {
      const desconectado = !!(sa && (sa.presencia_fisica === false || sa.conectado === false || sa.grafica_congelada === true));
      const sinConfirmar = !!(sa && sa.confirmado_en_sesion === false);
      const ocultarMagnitud = desconectado || sinConfirmar;
      const btnMag = document.getElementById('btnSerieMag');
      const btnVolt = document.getElementById('btnSerieVolt');
      if (ocultarMagnitud) {
        if (modoSerie === 'magnitud') {
          window._serieAntesDesconexion = 'magnitud';
          modoSerie = 'voltaje';
        }
        if (btnMag) {
          btnMag.style.display = 'none';
          btnMag.disabled = true;
          btnMag.classList.remove('active');
        }
        if (btnVolt) {
          btnVolt.classList.add('active');
        }
      } else {
        if (btnMag) {
          btnMag.style.display = '';
          btnMag.disabled = false;
        }
        if (window._serieAntesDesconexion === 'magnitud') {
          modoSerie = 'magnitud';
          window._serieAntesDesconexion = null;
        }
        if (btnMag) btnMag.classList.toggle('active', modoSerie === 'magnitud');
        if (btnVolt) btnVolt.classList.toggle('active', modoSerie === 'voltaje');
      }
      return desconectado;
    }

    function _esSensorBinario(obj) {
      if (!obj) return false;
      if (obj.es_binario === true) return true;
      const tf = String(obj.tipo_funcion || obj.formula_tipo || '').toLowerCase();
      const uni = String(obj.unidad_salida || '').toLowerCase().trim();
      const mag = String(obj.magnitud || '').toLowerCase();
      const ref = String(obj.referencia || '').toLowerCase();
      if (tf.includes('binari') || tf.includes('umbral') || tf.includes('digital') || tf.includes('flanco')) return true;
      if (uni === 'estado' || uni === 'binario' || uni === 'logico' || uni === 'lógico') return true;
      if (mag.includes('obstáculo') || mag.includes('obstaculo') || mag.includes('detección') || mag.includes('deteccion') || mag.includes('presencia')) return true;
      if (ref.includes('fc-51') || ref.includes('fc51') || ref.includes('hc-sr501') || ref.includes('ky-033') || ref.includes('ky-003') || ref.includes('sw-420')) return true;
      return false;
    }

    function _actualizarTituloKpiPrincipal(esBin) {
      document.querySelectorAll('.kpi-title, .kpi-label, .card h3, .card .label').forEach(el => {
        const t = (el.textContent || '').trim().toUpperCase();
        if (t === 'MAGNITUD FÍSICA' || t === 'ESTADO LÓGICO') {
          el.textContent = esBin ? 'ESTADO LÓGICO' : 'MAGNITUD FÍSICA';
        }
      });
    }

    function renderGrafica(sa) {
      if (!chartVivo) return;
      sa = sa || {};
      window._vivoUltimoSa = sa;
      const desconectado = _aplicarEstadoPestanasDesconexion(sa);
      const esBin = !desconectado && _esSensorBinario(sa);

      const btnMag = document.getElementById('btnSerieMag');
      if (btnMag && !desconectado) {
        btnMag.textContent = esBin ? 'Estado (0 / 1)' : 'Magnitud física';
      }
      _actualizarTituloKpiPrincipal(esBin);

      const histFull = sa.historial || [];
      let hist = histFull;

      if (window._vivoZoom && window._vivoZoom.activo && histFull.length > 2) {
        const sMs = window._vivoZoom.startMs;
        const eMs = window._vivoZoom.endMs;
        const sub = histFull.filter(p => {
          const t = _parseMsDash(p.fecha);
          return !isNaN(t) && t >= sMs && t <= eMs;
        });
        if (sub.length >= 2) {
          hist = sub;
        }
      }

      const tieneNumConv = !desconectado && hist.some(p => p.convertido_num !== null && p.convertido_num !== undefined);
      const usarMag = (!desconectado && modoSerie === 'magnitud' && tieneNumConv);
      const modoFlancos = (usarMag && esBin);

      const labels = hist.map(p => fmtHora(p.fecha));
      const valores = hist.map(p => usarMag ? p.convertido_num : p.voltaje_v);
      const etiqueta = modoFlancos
        ? `${sa.magnitud || 'Estado lógico'} (0 / 1 · Flancos)`
        : (usarMag ? `${sa.magnitud || 'Magnitud'} (${sa.unidad_salida || ''})` : 'Voltaje ADC GPIO32 (V)');

      const ds = chartVivo.data.datasets[0];
      chartVivo.data.labels = labels;
      ds.label = etiqueta;
      ds.data = valores;

      if (modoFlancos) {
        ds.stepped = 'before';
        ds.tension = 0;
        ds.borderColor = '#10b981';
        ds.backgroundColor = 'rgba(16,185,129,0.16)';
        ds.pointRadius = valores.map((v, idx) => (idx > 0 && v !== valores[idx - 1]) ? 4.5 : 1.5);
        chartVivo.options.scales.y.min = -0.15;
        chartVivo.options.scales.y.max = 1.25;
        chartVivo.options.scales.y.ticks.stepSize = 1;
        chartVivo.options.scales.y.ticks.callback = function (v) {
          if (v === 1) return '1 (Alto)';
          if (v === 0) return '0 (Bajo)';
          return '';
        };
      } else {
        ds.stepped = false;
        ds.tension = 0.25;
        ds.pointRadius = 2.5;
        ds.borderColor = desconectado ? '#f59e0b' : (usarMag ? '#38bdf8' : '#a78bfa');
        ds.backgroundColor = desconectado ? 'rgba(245,158,11,0.14)' : (usarMag ? 'rgba(56,189,248,0.14)' : 'rgba(167,139,250,0.14)');
        delete chartVivo.options.scales.y.min;
        delete chartVivo.options.scales.y.max;
        delete chartVivo.options.scales.y.ticks.stepSize;
        chartVivo.options.scales.y.ticks.callback = function (v) { return v; };
      }

      chartVivo.options.scales.y.title.text = etiqueta;
      chartVivo.options.scales.x.title.text = 'Hora (AM / PM)';
      chartVivo.update();

      const badgeZ = document.getElementById('badgeZoomVivo');
      if (badgeZ) {
        if (desconectado) {
          badgeZ.className = 'badge warn';
          badgeZ.textContent = window._vivoZoom.activo
            ? `⏸ Congelada (Desconectado) · Zoom (${hist.length}/${histFull.length})`
            : '⏸ Congelada · Sensor desconectado';
        } else if (window._vivoZoom.activo) {
          badgeZ.className = 'badge ok';
          badgeZ.textContent = `🔍 Zoom (${hist.length}/${histFull.length} pts)`;
        } else {
          badgeZ.className = 'badge info';
          badgeZ.textContent = sa.estado_deteccion || 'En vivo';
        }
      }

      const validos = valores.filter(v => typeof v === 'number' && isFinite(v));
      if (validos.length && modoFlancos) {
        const altos = validos.filter(v => v >= 0.5).length;
        const bajos = validos.length - altos;
        let flancos = 0;
        for (let i = 1; i < validos.length; i++) {
          if ((validos[i] >= 0.5) !== (validos[i - 1] >= 0.5)) flancos++;
        }
        const pctA = Math.round((altos / validos.length) * 100);
        document.getElementById('kpiStats').textContent = `Alto: ${pctA}% · Bajo: ${100 - pctA}%`;
        document.getElementById('kpiStatsSub').textContent = `Flancos: ${flancos} | 1: ${altos} · 0: ${bajos}`;
      } else if (validos.length) {
        const min = Math.min(...validos);
        const max = Math.max(...validos);
        const avg = validos.reduce((a, b) => a + b, 0) / validos.length;
        const uni = usarMag ? (sa.unidad_salida || '') : 'V';
        document.getElementById('kpiStats').textContent = `${avg.toFixed(2)} ${uni}`;
        document.getElementById('kpiStatsSub').textContent = `Mín: ${min.toFixed(2)} | Máx: ${max.toFixed(2)} | Muestras: ${validos.length}`;
      } else {
        document.getElementById('kpiStats').textContent = '—';
        document.getElementById('kpiStatsSub').textContent = `Muestras: ${hist.length}`;
      }
    }

    function renderEstado(data) {
      ultimoEstado = data;
      if (data.timestamp_utc) {
        const srvMs = new Date(data.timestamp_utc).getTime();
        if (!isNaN(srvMs)) offsetServidorMs = srvMs - Date.now();
      }
      const sa = data.sensor_activo || {};
      if (typeof _mayrinHookEstado === 'function') _mayrinHookEstado(data, sa);

      // Indicadores superiores
      const dotMqtt = document.getElementById('dotMqtt');
      dotMqtt.className = 'dot ' + (data.mqtt_conectado ? 'ok' : 'err');
      document.getElementById('txtMqtt').textContent = data.mqtt_conectado ? 'MQTT Conectado' : 'MQTT Desconectado';

      const devs = Object.values(data.dispositivos || {});
      const espOk = devs.some(d => String(d.estado || '').toLowerCase() === 'conectado');
      document.getElementById('dotEsp').className = 'dot ' + (espOk ? 'ok' : 'warn');
      document.getElementById('txtEsp').textContent = espOk ? 'ESP32 En línea' : 'ESP32 Sin reporte';

      const dotModo = document.getElementById('dotModo');
      const badgeModo = document.getElementById('badgeModo');
      if (sa.modo === 'verificado') {
        dotModo.className = 'dot ok';
        document.getElementById('txtModo').textContent = 'Verificado';
        badgeModo.className = 'badge ok'; badgeModo.textContent = 'VERIFICADO';
      } else if (sa.modo === 'experimental') {
        dotModo.className = 'dot warn';
        document.getElementById('txtModo').textContent = 'Experimental';
        badgeModo.className = 'badge warn'; badgeModo.textContent = 'EXPERIMENTAL';
      } else {
        dotModo.className = 'dot';
        document.getElementById('txtModo').textContent = 'En espera';
        badgeModo.className = 'badge info'; badgeModo.textContent = 'EN ESPERA';
      }

      // KPIs
      document.getElementById('kpiMagnitud').textContent = sa.conversion_ok ? sa.valor_convertido_texto : 'Sin conversión activa';
      document.getElementById('kpiMagnitudSub').textContent = `${sa.magnitud || '—'} · Última act.: ${fmtHora(sa.fecha_lectura)}`;

      document.getElementById('kpiPin').textContent = sa.pin || 'GPIO32';
      if (sa.voltaje_v !== null && sa.voltaje_v !== undefined) {
        document.getElementById('kpiVoltaje').textContent = `${sa.voltaje_v.toFixed(3)} V`;
        document.getElementById('kpiVoltajeSub').textContent = `${sa.voltaje_mv.toFixed(1)} mV (ref. desconectado ~142 mV)`;
        const pct = Math.max(0, Math.min(100, (sa.voltaje_v / 3.3) * 100));
        document.getElementById('barVoltaje').style.width = pct.toFixed(1) + '%';
      } else {
        document.getElementById('kpiVoltaje').textContent = '—';
        document.getElementById('barVoltaje').style.width = '0%';
      }

      document.getElementById('kpiSensor').textContent = sa.referencia || 'Sin sensor';
      document.getElementById('kpiSensorSub').textContent = sa.sensor_id ? `ID físico: ${sa.sensor_id}` : (sa.presencia_fisica ? 'Presencia física detectada' : 'Sin presencia confirmada');

      // Foto y metadata del activo
      const foto = document.getElementById('fotoActivo');
      if (sa.foto_url) {
        foto.src = sa.foto_url;
        foto.style.display = 'block';
      } else {
        foto.style.display = 'none';
      }
      document.getElementById('metaActivo').innerHTML = `
        <li><span>Modelo</span><strong>${escHtml(sa.referencia || '—')}</strong></li>
        <li><span>ID físico</span><code>${escHtml(sa.sensor_id || 'No asignado')}</code></li>
        <li><span>Magnitud</span><span>${escHtml(sa.magnitud || '—')}</span></li>
        <li><span>Unidad salida</span><code>${escHtml(sa.unidad_salida || '—')}</code></li>
        <li><span>Tipo fórmula</span><code>${escHtml(sa.formula_tipo || 'Sin modelo calibrado')}</code></li>
        <li style="display:block;"><span>Ecuación</span><code style="display:block;margin-top:6px;white-space:normal;word-break:break-word;line-height:1.45;text-align:left;">${escHtml(sa.ecuacion || 'Sin ecuación registrada')}</code></li>
        <li><span>Presencia física</span><span>${sa.presencia_fisica ? '✅ Activa' : '⚪ No confirmada'}</span></li>
      `;

      renderGrafica(sa);

      // Catalogo
      const cat = data.sensores_registrados || [];
      document.getElementById('countCatalogo').textContent = cat.length;
      const contCat = document.getElementById('catalogoSensores');
      if (!cat.length) {
        contCat.innerHTML = '<div class="empty">Todavía no hay sensores guardados en memoria.</div>';
      } else {
        contCat.innerHTML = cat.map((s, i) => `
          <div class="sensor-tile" onclick="abrirSensor(${i})">
            ${s.foto_url ? `<img src="${escHtml(s.foto_url)}" alt="${escHtml(s.referencia)}" />` : ''}
            <div class="title">${escHtml(s.referencia)}</div>
            <div class="sub">${escHtml(s.magnitud || 'Magnitud no indicada')} · ${escHtml(s.pin)}</div>
            <div class="sub" style="margin-top:6px;">
              ${s.sensor_id ? `<span class="badge ok">${escHtml(s.sensor_id)}</span>` : `<span class="badge info">Ficha modelo</span>`}
              ${s.ultima_lectura !== null && s.ultima_lectura !== undefined ? ` <span class="badge warn">${escHtml(s.ultima_lectura)} ${escHtml(s.unidad)}</span>` : ''}
            </div>
          </div>
        `).join('');
      }

      // Eventos
      const evs = data.eventos || [];
      const contEv = document.getElementById('listaEventos');
      if (!evs.length) {
        contEv.innerHTML = '<div class="empty">Sin eventos recientes registrados.</div>';
      } else {
        contEv.innerHTML = evs.map(e => `
          <div class="ev-row">
            <div><strong>${escHtml(e.evento)}</strong> ${e.origen ? `<code>${escHtml(e.origen)}</code>` : ''}</div>
            <div style="color:#d1d5db;margin-top:2px;">${escHtml(e.detalle || '—')}</div>
            <time>${escHtml(fmtHora(e.fecha))}</time>
          </div>
        `).join('');
      }
    }

    async function abrirSensor(indice) {
      if (!ultimoEstado) return;
      const s = (ultimoEstado.sensores_registrados || [])[indice];
      if (!s) return;
      document.getElementById('modalTitulo').textContent = `${s.referencia} ${s.sensor_id ? '(' + s.sensor_id + ')' : ''}`;
      const mf = document.getElementById('modalFoto');
      if (s.foto_url) { mf.src = s.foto_url; mf.style.display = 'block'; } else { mf.style.display = 'none'; }
      const lecturaTxt = (s.ultima_lectura !== null && s.ultima_lectura !== undefined)
        ? `${s.ultima_lectura} ${s.unidad || ''}${s.fecha_ultima_lectura ? ' (' + fmtHora(s.fecha_ultima_lectura) + ')' : ''}`
        : '—';
      document.getElementById('modalMeta').innerHTML = `
        <li><span>Tipo registro</span><span>${s.sensor_id ? 'Unidad física confirmada' : 'Ficha de modelo'}</span></li>
        ${s.fabricante ? `<li><span>Fabricante</span><span>${escHtml(s.fabricante)}</span></li>` : ''}
        <li><span>Magnitud</span><span>${escHtml(s.magnitud || '—')}</span></li>
        ${s.unidad_salida ? `<li><span>Unidad salida</span><code>${escHtml(s.unidad_salida)}</code></li>` : ''}
        ${s.tipo_senal ? `<li><span>Tipo de señal</span><span>${escHtml(s.tipo_senal)}</span></li>` : ''}
        <li><span>Pin / Canal</span><code>${escHtml(s.pin || '—')}</code></li>
        <li><span>Última lectura</span><span>${escHtml(lecturaTxt)}</span></li>
        ${s.rango_entrada ? `<li><span>Rango entrada</span><code>${escHtml(s.rango_entrada)}</code></li>` : ''}
        ${s.rango_salida ? `<li><span>Rango salida</span><code>${escHtml(s.rango_salida)}</code></li>` : ''}
        <li><span>Tipo fórmula</span><code>${escHtml(s.formula_tipo || 'Sin modelo calibrado aún')}</code></li>
        <li style="display:block;"><span>Ecuación</span><code style="display:block;margin-top:6px;white-space:normal;word-break:break-word;line-height:1.45;text-align:left;">${escHtml(s.ecuacion || 'Sin ecuación registrada en memoria')}</code></li>
        ${s.justificacion ? `<li style="display:block;"><span>Notas técnicas</span><p style="margin:6px 0 0;color:#d1d5db;line-height:1.4;">${escHtml(s.justificacion)}</p></li>` : ''}
      `;
      document.getElementById('modalSensor').classList.add('open');

      const wrap = document.getElementById('modalChartWrap');
      if (chartModal) { chartModal.destroy(); chartModal = null; }
      if (!s.sensor_id || typeof Chart === 'undefined') {
        wrap.style.display = 'none';
        return;
      }
      wrap.style.display = 'block';
      try {
        const res = await fetch(`/api/dashboard/sensor/${encodeURIComponent(s.sensor_id)}/historial`);
        const data = await res.json();
        const pts = data.historial || [];
        if (!pts.length) { wrap.style.display = 'none'; return; }
        chartModal = new Chart(document.getElementById('graficaModal').getContext('2d'), {
          type: 'line',
          data: {
            labels: pts.map(p => fmtHora(p.fecha)),
            datasets: [{ label: `Historial ${s.referencia} (V)`, data: pts.map(p => p.voltaje_v), borderColor: '#22c55e', backgroundColor: 'rgba(34,197,94,0.12)', fill: true, tension: 0.2 }]
          },
          options: {
            responsive: true, maintainAspectRatio: false, animation: false,
            scales: {
              x: { title: { display: true, text: 'Hora (AM / PM)', color: '#cbd5e1' }, ticks: { color: '#9ca3af', maxTicksLimit: 6 } },
              y: { title: { display: true, text: 'Voltaje (V)', color: '#cbd5e1' }, ticks: { color: '#9ca3af' } }
            }
          }
        });
      } catch (e) { wrap.style.display = 'none'; }
    }

    function cerrarModal() {
      document.getElementById('modalSensor').classList.remove('open');
    }

    function exportarCSV() {
      if (!ultimoEstado || !ultimoEstado.sensor_activo) return;
      const hist = ultimoEstado.sensor_activo.historial || [];
      const filas = [['fecha', 'voltaje_V', 'voltaje_mV', 'convertido_num', 'convertido_texto']];
      hist.forEach(p => filas.push([p.fecha || '', p.voltaje_v ?? '', p.voltaje_mv ?? '', p.convertido_num ?? '', `"${String(p.convertido_texto || '').replace(/"/g, '""')}"`]));
      const csv = filas.map(r => r.join(',')).join('\\n');
      const blob = new Blob([csv], { type: 'text/csv;charset=utf-8;' });
      const a = document.createElement('a');
      a.href = URL.createObjectURL(blob);
      a.download = `mayrin_${(ultimoEstado.sensor_activo.referencia || 'datos').replace(/\W+/g, '_')}.csv`;
      a.click();
    }

    async function actualizar() {
      try {
        const r = await fetch('/api/dashboard/estado', { cache: 'no-store' });
        if (!r.ok) return;
        renderEstado(await r.json());
      } catch (err) {
        document.getElementById('dotMqtt').className = 'dot err';
      }
    }

    function programarRefresco() {
      if (timerId) clearInterval(timerId);
      const ms = parseInt(document.getElementById('selIntervalo').value, 10);
      if (ms > 0) timerId = setInterval(actualizar, ms);
    }

    document.getElementById('selIntervalo').addEventListener('change', programarRefresco);
    iniciarRelojSincronizado();
    
    const _mfEl = document.getElementById('modalFoto');
    if (_mfEl) _mfEl.addEventListener('click', () => abrirLightbox(_mfEl.src));
    const _faEl = document.getElementById('fotoActivo');
    if (_faEl) _faEl.addEventListener('click', () => abrirLightbox(_faEl.src));
    document.addEventListener('keydown', (ev) => { if (ev.key === 'Escape') cerrarLightbox(); });

      
    ['metaActivo', 'modalMeta'].forEach(function(id) {
      const el = document.getElementById(id);
      if (el && typeof MutationObserver !== 'undefined') {
        new MutationObserver(function() { aplicarFormatoFormulasDOM(); }).observe(el, { childList: true });
      }
    });
    window.addEventListener('load', aplicarFormatoFormulasDOM);
    setTimeout(aplicarFormatoFormulasDOM, 500);
    setTimeout(aplicarFormatoFormulasDOM, 1500);

    /* MAYRIN_LAB_JS_START */
    const LAB_NL = String.fromCharCode(10);
    const LAB_BOM = String.fromCharCode(0xFEFF);
    const LAB_Q = String.fromCharCode(34);

    let labVentana = 'todas';
    let labCorteMs = 0;
    let labPausado = false;
    let labEstadoPendiente = null;
    let labUmbralMin = null;
    let labUmbralMax = null;
    let labSonidoActivo = false;
    let labAudioCtx = null;
    let labAlarmaActiva = false;
    let labAlarmaInterval = null;
    let labAlarmaNodos = [];
    let labEtiquetas = [];
    let labUltimoAnalisis = null;
    let labUltimoResumen = null;
    let labModalStatKey = null;

    const LAB_STAT_INFO = {
      media: {
        titulo: 'Media aritmética (x̄)',
        valId: 'labStatMedia',
        subId: 'labStatMediaSub',
        queEs: 'Es el promedio de todas las lecturas numéricas válidas dentro de la ventana temporal seleccionada. Representa el nivel central típico de la señal.',
        formula: 'x̄ = (x1 + x2 + ... + xN) / N',
        detalleExtra: 'El número grande muestra el promedio en la unidad de la serie activa (magnitud física o voltios). El texto pequeño "«Sobre N muestras válidas»" indica exactamente cuántos puntos numéricos entraron en el cálculo.',
        comoInterpretar: 'Compárala con la Mediana (Q2): si son muy parecidas, la señal es simétrica; si se separan, hubo picos bruscos o un cambio fuerte durante la ventana.'
      },
      moda: {
        titulo: 'Moda (valor más frecuente)',
        valId: 'labStatModa',
        subId: 'labStatModaSub',
        queEs: 'Es el valor (o estado) que se repite con mayor frecuencia dentro de la ventana activa.',
        formula: 'Moda = valor con máxima frecuencia absoluta',
        detalleExtra: 'El número grande es el valor más repetido (si hay empate muestra dos valores o "+k"). En el texto pequeño: "A/N (P%)" indica cuántas lecturas coincidieron y qué porcentaje representan; "paso" es el redondeo usado para agrupar lecturas continuas (o "estado dominante" en sensores discretos).',
        comoInterpretar: 'Un porcentaje alto indica una variable estable o en estado estacionario. "Sin repetición" significa que el sensor está cambiando continuamente entre muestra y muestra.'
      },
      std: {
        titulo: 'Desviación estándar muestral (σ / s)',
        valId: 'labStatStd',
        subId: 'labStatStdSub',
        queEs: 'Mide qué tanto se dispersan o alejan las lecturas alrededor de la media. Cuanto menor sea, más estable es la medición.',
        formula: 's = √[ Σ(xi − x̄)² / (N − 1) ]',
        detalleExtra: 'El símbolo "±" indica la amplitud típica de variación en torno a la media. En las letras pequeñas: "CV" es el Coeficiente de Variación (s / |x̄| × 100%, dispersión relativa en porcentaje) y "s (N-1)" aclara que se usa la fórmula muestral insesgada (corrección de Bessel).',
        comoInterpretar: 'En reposo, una desviación baja confirma buena repetibilidad. Si crece de golpe, revisa si aplicaste un estímulo físico o si hay ruido eléctrico.'
      },
      mediana: {
        titulo: 'Mediana (Percentil 50 · Q2)',
        valId: 'labStatMediana',
        subId: 'labStatMedianaSub',
        queEs: 'Es el valor central exacto cuando todas las muestras de la ventana se ordenan de menor a mayor: la mitad queda por debajo y la otra mitad por encima.',
        formula: 'Q2 = percentil 50 de las muestras ordenadas',
        detalleExtra: 'El número grande es el segundo cuartil (Q2). El texto pequeño "Mín | Máx" recuerda los extremos inferior y superior entre los cuales se ubica ese centro.',
        comoInterpretar: 'Es más robusta que la media frente a picos aislados (outliers). Si ocurre una lectura anómala puntual, la mediana casi no se mueve.'
      },
      minmax: {
        titulo: 'Mínimo, Máximo y Rango',
        valId: 'labStatMinMax',
        subId: 'labStatRangoSub',
        queEs: 'Resume los valores extremos absoluto más bajo y más alto registrados durante la ventana activa, junto con la amplitud total recorrida.',
        formula: 'Rango = Máx − Mín',
        detalleExtra: 'El número grande muestra "Mínimo / Máximo" en la unidad activa. Las letras pequeñas muestran "Rango (Máx−Mín)", que es la diferencia exacta entre ambos extremos.',
        comoInterpretar: 'Sirve para cuantificar la excursión total ante un experimento (por ejemplo, cuántos grados subió al tocar el termistor) o comprobar si se superaron límites seguros.'
      },
      tasa: {
        titulo: 'Tasa de cambio (pendiente temporal)',
        valId: 'labStatTasa',
        subId: 'labStatTasaSub',
        queEs: 'Estima la velocidad y dirección con la que está subiendo o bajando la señal a lo largo del tiempo mediante regresión lineal sobre la ventana activa.',
        formula: 'm = Σ(ti − t̄)(yi − ȳ) / Σ(ti − t̄)²  [unidad/min]',
        detalleExtra: 'El valor grande muestra la pendiente con signo ("+" sube, "-" baja) en unidades por minuto. El texto pequeño indica el estado (↗ Subiendo, → Estable o ↘ Bajando) y entre paréntesis los segundos totales que abarca la ventana.',
        comoInterpretar: 'Permite verificar si el sensor ya alcanzó equilibrio térmico/eléctrico (→ Estable) o detectar calentamiento, enfriamiento o deriva progresiva.'
      },
      hz: {
        titulo: 'Frecuencia de muestreo efectiva (MQTT)',
        valId: 'labStatHz',
        subId: 'labStatHzSub',
        queEs: 'Mide con qué cadencia real llegan las lecturas desde el ESP32 / broker MQTT al dashboard dentro de la ventana actual.',
        formula: 'f = 1 / mediana(Δt)  [Hz]',
        detalleExtra: 'El número grande se expresa en Hertz (lecturas por segundo). Las letras pequeñas "Cada ~X s" muestran el tiempo típico (mediana) entre dos muestras consecutivas, ignorando pausas largas.',
        comoInterpretar: 'Ayuda a vigilar la salud del enlace Wi-Fi y MQTT. Si la frecuencia baja de forma inesperada o el intervalo en segundos crece mucho, puede haber latencia o pérdida de paquetes.'
      },
      ruido: {
        titulo: 'Ruido eléctrico del ADC (GPIO32)',
        valId: 'labStatRuido',
        subId: 'labStatRuidoSub',
        queEs: 'Evalúa la dispersión del voltaje crudo capturado en el pin analógico GPIO32 del ESP32, sin importar si la gráfica muestra voltaje o la magnitud convertida.',
        formula: 'Ruido RMS ≈ s(V_ADC) en mV  |  Vpp = V_max − V_min',
        detalleExtra: 'El número grande ("±X mV") es la desviación estándar del canal analógico en milivoltios (1 V = 1000 mV). El texto pequeño "Pico-pico" es la amplitud total entre el voltaje más alto y más bajo de la ventana.',
        comoInterpretar: 'Con el sensor quieto, pocos milivoltios indican buena alimentación y cableado estable. Si es alto sin haber estímulo físico, revisa conexiones, tierra (GND) o interferencias.'
      }
    };

    function labEsc(v) {
      return String(v === null || v === undefined ? '' : v)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;');
    }

    function labParseMs(iso) {
      if (!iso) return NaN;
      const t = Date.parse(iso);
      return isFinite(t) ? t : NaN;
    }

    function labNombreVentana() {
      const limpiaHora = labCorteMs ? fmtHora(new Date(labCorteMs).toISOString()) : 'ahora';
      const mapa = {
        todas: 'Toda la sesión (hoy)',
        n20: 'Últimas 20 muestras',
        n50: 'Últimas 50 muestras',
        m2: 'Últimos 2 min',
        m10: 'Últimos 10 min',
        desde_limpia: 'Desde limpieza (' + limpiaHora + ')'
      };
      return mapa[labVentana] || 'Toda la sesión';
    }

    function labFiltrarHistorial(hist) {
      const arr = Array.isArray(hist) ? hist : [];
      if (!arr.length) return [];
      if (labVentana === 'desde_limpia' && labCorteMs > 0) {
        return arr.filter(function(p) {
          const ms = labParseMs(p.fecha);
          return isFinite(ms) ? ms >= labCorteMs : true;
        });
      }
      if (labVentana === 'n20') return arr.slice(-20);
      if (labVentana === 'n50') return arr.slice(-50);
      if (labVentana === 'm2' || labVentana === 'm10') {
        const mins = labVentana === 'm2' ? 2 : 10;
        let refMs = NaN;
        for (let i = arr.length - 1; i >= 0; i--) {
          const ms = labParseMs(arr[i].fecha);
          if (isFinite(ms)) { refMs = ms; break; }
        }
        if (!isFinite(refMs)) refMs = Date.now();
        const lim = refMs - mins * 60000;
        return arr.filter(function(p) {
          const ms = labParseMs(p.fecha);
          return isFinite(ms) ? ms >= lim : true;
        });
      }
      return arr;
    }

    function labAsegurarAudio() {
      try {
        const Ctx = window.AudioContext || window.webkitAudioContext;
        if (!Ctx) return null;
        if (!labAudioCtx) labAudioCtx = new Ctx();
        if (labAudioCtx.state === 'suspended') labAudioCtx.resume();
        return labAudioCtx;
      } catch (e) {
        return null;
      }
    }

    function labTocarPulsoAlarma() {
      const ctx = labAsegurarAudio();
      if (!ctx) return;
      try {
        const t0 = ctx.currentTime;
        const osc1 = ctx.createOscillator();
        const osc2 = ctx.createOscillator();
        const filt = ctx.createBiquadFilter();
        const comp = ctx.createDynamicsCompressor();
        const g1 = ctx.createGain();
        const g2 = ctx.createGain();
        const master = ctx.createGain();

        osc1.type = 'sawtooth';
        osc1.frequency.setValueAtTime(920, t0);
        osc1.frequency.setValueAtTime(1320, t0 + 0.24);

        osc2.type = 'square';
        osc2.frequency.setValueAtTime(1840, t0);
        osc2.frequency.setValueAtTime(1980, t0 + 0.24);

        filt.type = 'lowpass';
        filt.frequency.setValueAtTime(3200, t0);

        g1.gain.setValueAtTime(0.75, t0);
        g2.gain.setValueAtTime(0.32, t0);

        master.gain.setValueAtTime(0.001, t0);
        master.gain.linearRampToValueAtTime(0.58, t0 + 0.02);
        master.gain.setValueAtTime(0.58, t0 + 0.46);
        master.gain.exponentialRampToValueAtTime(0.001, t0 + 0.54);

        osc1.connect(g1);
        osc2.connect(g2);
        g1.connect(filt);
        g2.connect(filt);
        filt.connect(master);
        master.connect(comp);
        comp.connect(ctx.destination);

        const lote = [osc1, osc2, g1, g2, filt, master, comp];
        lote.forEach(function(n) { labAlarmaNodos.push(n); });

        osc1.onended = function() {
          lote.forEach(function(n) {
            const idx = labAlarmaNodos.indexOf(n);
            if (idx !== -1) labAlarmaNodos.splice(idx, 1);
            try { n.disconnect(); } catch (e) {}
          });
        };

        osc1.start(t0);
        osc2.start(t0);
        osc1.stop(t0 + 0.55);
        osc2.stop(t0 + 0.55);
      } catch (e) {}
    }

    function labIniciarAlarma() {
      if (labAlarmaActiva) return;
      labAlarmaActiva = true;
      const lbl = document.getElementById('lblLabSonido');
      if (lbl) lbl.classList.add('ringing');
      labTocarPulsoAlarma();
      labAlarmaInterval = setInterval(function() {
        if (!labAlarmaActiva || !labSonidoActivo) {
          labDetenerAlarma();
          return;
        }
        labTocarPulsoAlarma();
      }, 750);
    }

    function labDetenerAlarma() {
      labAlarmaActiva = false;
      if (labAlarmaInterval) {
        clearInterval(labAlarmaInterval);
        labAlarmaInterval = null;
      }
      labAlarmaNodos.forEach(function(n) {
        try { if (typeof n.stop === 'function') n.stop(); } catch (e) {}
        try { if (typeof n.disconnect === 'function') n.disconnect(); } catch (e) {}
      });
      labAlarmaNodos = [];
      const lbl = document.getElementById('lblLabSonido');
      if (lbl) lbl.classList.remove('ringing');
    }

    function labRefrescarModalAbierto() {
      if (!labModalStatKey) return;
      const info = LAB_STAT_INFO[labModalStatKey];
      if (!info) return;
      const elVal = document.getElementById(info.valId);
      const elSub = document.getElementById(info.subId);
      const mVal = document.getElementById('labModalVal');
      const mSub = document.getElementById('labModalSub');
      const mCtx = document.getElementById('labModalCtx');
      if (mVal) mVal.textContent = elVal ? elVal.textContent : '—';
      if (mSub) mSub.textContent = elSub ? elSub.textContent : '—';
      if (mCtx && labUltimoResumen) {
        mCtx.textContent = 'Serie: ' + labUltimoResumen.serie_activa
          + ' · ' + labUltimoResumen.ventana_texto
          + ' · N=' + (labUltimoResumen.stats ? labUltimoResumen.stats.n : 0);
      }
    }

    function labAbrirModalStat(key) {
      const info = LAB_STAT_INFO[key];
      const modal = document.getElementById('labStatModal');
      if (!info || !modal) return;
      labModalStatKey = key;
      const setT = function(id, v) { const e = document.getElementById(id); if (e) e.textContent = v; };
      setT('labModalTitle', info.titulo);
      setT('labModalQueEs', info.queEs);
      setT('labModalFormula', info.formula);
      setT('labModalDetalle', info.detalleExtra);
      setT('labModalInterp', info.comoInterpretar);
      labRefrescarModalAbierto();
      modal.classList.add('open');
    }
    window.labAbrirModalStat = labAbrirModalStat;

    function labCerrarModalStat() {
      const modal = document.getElementById('labStatModal');
      if (modal) modal.classList.remove('open');
      labModalStatKey = null;
    }
    window.labCerrarModalStat = labCerrarModalStat;

    function labCalcularModa(vals, uni) {
      if (!vals.length) return { texto: '—', sub: 'Sin datos' };
      const minV = Math.min.apply(null, vals);
      const maxV = Math.max.apply(null, vals);
      const rango = maxV - minV;
      let step = 0.1, dec = 1;
      if (uni === 'V') {
        if (rango < 0.05) { step = 0.005; dec = 3; }
        else { step = 0.01; dec = 2; }
      } else if (rango > 50) {
        step = 0.5; dec = 1;
      } else if (rango >= 1) {
        step = 0.1; dec = 1;
      } else if (rango >= 0.05) {
        step = 0.01; dec = 2;
      } else {
        step = 0.001; dec = 3;
      }

      const conteo = {};
      let maxF = 0;
      vals.forEach(function(v) {
        const b = (Math.round(v / step) * step).toFixed(dec);
        conteo[b] = (conteo[b] || 0) + 1;
        if (conteo[b] > maxF) maxF = conteo[b];
      });

      const tops = Object.keys(conteo).filter(function(k) { return conteo[k] === maxF; }).sort(function(a, b) { return parseFloat(a) - parseFloat(b); });
      if (maxF <= 1 && vals.length > 1) {
        return { texto: 'Sin repetición', sub: 'Valores únicos (paso ' + step + (uni ? ' ' + uni : '') + ')' };
      }
      const pct = Math.round((maxF / vals.length) * 100);
      let txt = tops[0] + (uni ? ' ' + uni : '');
      if (tops.length === 2) txt = tops[0] + ' / ' + tops[1] + (uni ? ' ' + uni : '');
      else if (tops.length > 2) txt = tops[0] + (uni ? ' ' + uni : '') + ' (+' + (tops.length - 1) + ')';
      return {
        texto: txt,
        sub: maxF + '/' + vals.length + ' (' + pct + '%) · paso ' + step
      };
    }

    function labCalcularModaDiscreta(hist) {
      const textos = hist.map(function(p) { return String(p.convertido_texto || '').trim(); }).filter(Boolean);
      if (!textos.length) return { texto: '—', sub: 'Sin estados' };
      const conteo = {};
      let maxF = 0;
      textos.forEach(function(t) {
        conteo[t] = (conteo[t] || 0) + 1;
        if (conteo[t] > maxF) maxF = conteo[t];
      });
      const top = Object.keys(conteo).find(function(k) { return conteo[k] === maxF; }) || '—';
      const pct = Math.round((maxF / textos.length) * 100);
      return { texto: top, sub: maxF + '/' + textos.length + ' (' + pct + '%) · estado dominante' };
    }

    function labCalcularTasa(hist, usarMag, uni) {
      const pts = [];
      hist.forEach(function(p) {
        const ms = labParseMs(p.fecha);
        const y = usarMag ? p.convertido_num : p.voltaje_v;
        if (isFinite(ms) && typeof y === 'number' && isFinite(y)) {
          pts.push({ t: ms, y: y });
        }
      });
      if (pts.length < 3) return { texto: '—', sub: 'Requiere ≥ 3 muestras' };
      const t0 = pts[0].t;
      const spanS = (pts[pts.length - 1].t - t0) / 1000;
      if (spanS < 2) return { texto: '0.00 ' + uni + '/min', sub: 'Ventana muy corta' };

      let sx = 0, sy = 0;
      const xs = pts.map(function(p) { return (p.t - t0) / 60000; });
      for (let i = 0; i < pts.length; i++) { sx += xs[i]; sy += pts[i].y; }
      const mx = sx / pts.length;
      const my = sy / pts.length;
      let num = 0, den = 0;
      for (let i = 0; i < pts.length; i++) {
        const dx = xs[i] - mx;
        num += dx * (pts[i].y - my);
        den += dx * dx;
      }
      const slope = den > 0 ? (num / den) : 0;
      const umbralEstable = uni === 'V' ? 0.005 : 0.05;
      const dir = Math.abs(slope) < umbralEstable ? '→ Estable' : (slope > 0 ? '↗ Subiendo' : '↘ Bajando');
      const dec = uni === 'V' ? 3 : 2;
      return {
        texto: (slope >= 0 ? '+' : '') + slope.toFixed(dec) + ' ' + uni + '/min',
        sub: dir + ' (' + Math.round(spanS) + ' s)'
      };
    }

    function labCalcularHz(hist) {
      const dts = [];
      let prev = NaN;
      hist.forEach(function(p) {
        const ms = labParseMs(p.fecha);
        if (isFinite(ms)) {
          if (isFinite(prev)) {
            const dt = (ms - prev) / 1000;
            if (dt >= 0.05 && dt <= 120) dts.push(dt);
          }
          prev = ms;
        }
      });
      if (!dts.length) return { texto: '—', sub: 'Sin intervalos' };
      dts.sort(function(a, b) { return a - b; });
      const med = dts[Math.floor(dts.length / 2)];
      const hz = med > 0 ? (1 / med) : 0;
      return { texto: hz.toFixed(2) + ' Hz', sub: 'Cada ~' + med.toFixed(1) + ' s' };
    }

    function labCalcularRuidoADC(hist) {
      const mvs = [];
      hist.forEach(function(p) {
        let mv = null;
        if (typeof p.voltaje_mv === 'number' && isFinite(p.voltaje_mv)) mv = p.voltaje_mv;
        else if (typeof p.voltaje_v === 'number' && isFinite(p.voltaje_v)) mv = p.voltaje_v * 1000;
        if (mv !== null) mvs.push(mv);
      });
      if (!mvs.length) return { texto: '—', sub: 'Sin lecturas ADC' };
      const avg = mvs.reduce(function(a, b) { return a + b; }, 0) / mvs.length;
      const varM = mvs.length > 1
        ? mvs.reduce(function(acc, v) { return acc + (v - avg) * (v - avg); }, 0) / (mvs.length - 1)
        : 0;
      const sd = Math.sqrt(varM);
      const p2p = Math.max.apply(null, mvs) - Math.min.apply(null, mvs);
      return { texto: '±' + sd.toFixed(1) + ' mV', sub: 'Pico-pico: ' + p2p.toFixed(1) + ' mV' };
    }

    function labEvaluarUmbrales(valorActual, uni, usarMag) {
      const badge = document.getElementById('labAlertBadge');
      const kpiMag = document.getElementById('kpiMagnitud');
      const kpiVolt = document.getElementById('kpiVoltaje');
      const cardMag = kpiMag ? kpiMag.closest('.card, .kpi') : null;
      const cardVolt = kpiVolt ? kpiVolt.closest('.card, .kpi') : null;
      if (cardMag) cardMag.classList.remove('lab-kpi-alert');
      if (cardVolt) cardVolt.classList.remove('lab-kpi-alert');

      const tieneMin = (labUmbralMin !== null && isFinite(labUmbralMin));
      const tieneMax = (labUmbralMax !== null && isFinite(labUmbralMax));
      if (!tieneMin && !tieneMax) {
        if (badge) { badge.className = 'lab-alert-badge'; badge.textContent = 'Sin umbrales configurados'; }
        labDetenerAlarma();
        return 'Sin umbrales configurados';
      }
      if (typeof valorActual !== 'number' || !isFinite(valorActual)) {
        if (badge) { badge.className = 'lab-alert-badge'; badge.textContent = 'Esperando lectura numérica'; }
        labDetenerAlarma();
        return 'Esperando lectura numérica';
      }

      let estado = 'Normal';
      let alerta = false;
      if (tieneMax && valorActual > labUmbralMax) {
        estado = 'Sobre máximo (' + valorActual.toFixed(2) + ' > ' + labUmbralMax + (uni ? ' ' + uni : '') + ')';
        alerta = true;
      } else if (tieneMin && valorActual < labUmbralMin) {
        estado = 'Bajo mínimo (' + valorActual.toFixed(2) + ' < ' + labUmbralMin + (uni ? ' ' + uni : '') + ')';
        alerta = true;
      } else {
        estado = 'Dentro de rango (' + valorActual.toFixed(2) + (uni ? ' ' + uni : '') + ')';
      }

      if (badge) {
        badge.className = 'lab-alert-badge ' + (alerta ? 'danger' : 'ok');
        badge.textContent = (alerta ? '⚠ ' : '✓ ') + estado;
      }
      if (alerta) {
        const targetCard = usarMag ? cardMag : cardVolt;
        if (targetCard) targetCard.classList.add('lab-kpi-alert');
        if (labSonidoActivo) labIniciarAlarma();
        else labDetenerAlarma();
      } else {
        labDetenerAlarma();
      }
      return estado;
    }

    function labRenderEtiquetas() {
      const ul = document.getElementById('labTagsList');
      if (!ul) return;
      if (!labEtiquetas.length) {
        ul.innerHTML = '<li style="color:#94a3b8;justify-content:center;">Sin marcas aún. Usa el botón para registrar hitos del experimento.</li>';
        return;
      }
      ul.innerHTML = labEtiquetas.slice().reverse().map(function(ev, idxRev) {
        const idxReal = labEtiquetas.length - 1 - idxRev;
        return '<li>'
          + '<div><strong>' + labEsc(ev.etiqueta) + '</strong> '
          + '<span style="color:#94a3b8;">· ' + labEsc(ev.hora) + ' · ' + labEsc(ev.valor_txt) + '</span></div>'
          + '<button type="button" class="lab-btn" style="padding:2px 7px;" onclick="labEliminarEtiqueta(' + idxReal + ')">×</button>'
          + '</li>';
      }).join('');
    }

    function labAgregarEtiqueta(textoPreset) {
      const inp = document.getElementById('labTagInput');
      const etiqueta = String(textoPreset !== undefined ? textoPreset : (inp ? inp.value : '')).trim();
      if (!etiqueta) return;
      const sa = (ultimoEstado && ultimoEstado.sensor_activo) ? ultimoEstado.sensor_activo : {};
      const ahora = new Date();
      const valMag = sa.valor_convertido_texto || '—';
      const valV = (typeof sa.voltaje_v === 'number' && isFinite(sa.voltaje_v)) ? (sa.voltaje_v.toFixed(3) + ' V') : '—';
      labEtiquetas.push({
        iso: ahora.toISOString(),
        hora: fmtHora(ahora.toISOString()),
        etiqueta: etiqueta,
        valor_txt: valMag !== '—' ? (valMag + ' (' + valV + ')') : valV,
        voltaje_v: sa.voltaje_v,
        magnitud_txt: valMag
      });
      if (inp && textoPreset === undefined) inp.value = '';
      labRenderEtiquetas();
    }
    window.labAgregarEtiqueta = labAgregarEtiqueta;

    function labEliminarEtiqueta(idx) {
      if (idx >= 0 && idx < labEtiquetas.length) {
        labEtiquetas.splice(idx, 1);
        labRenderEtiquetas();
      }
    }
    window.labEliminarEtiqueta = labEliminarEtiqueta;

    function labActualizarPanel(saOrig, saFilt) {
      const hist = (saFilt && saFilt.historial) ? saFilt.historial : [];
      const tieneNumConv = hist.some(function(p) { return p.convertido_num !== null && p.convertido_num !== undefined && isFinite(p.convertido_num); });
      const usarMag = (modoSerie === 'magnitud' && tieneNumConv);
      const uni = usarMag ? (saOrig.unidad_salida || '') : 'V';
      const dec = usarMag ? 2 : 3;
      const serieNombre = usarMag
        ? ((saOrig.magnitud || 'Magnitud física') + (uni ? ' (' + uni + ')' : ''))
        : 'Voltaje ADC GPIO32 (V)';

      const ctxPill = document.getElementById('labContextPill');
      if (ctxPill) {
        ctxPill.className = 'lab-context-pill' + (labPausado ? ' paused' : (usarMag ? '' : ' volt'));
        ctxPill.textContent = (labPausado ? '⏸ PAUSADO · ' : '')
          + 'Serie: ' + serieNombre
          + ' · ' + labNombreVentana()
          + ' · N=' + hist.length;
      }

      const umbLbl = document.getElementById('labUmbralSerieLbl');
      if (umbLbl) {
        umbLbl.textContent = 'Aplicado a la serie activa: ' + serieNombre;
      }

      const vals = hist.map(function(p) { return usarMag ? p.convertido_num : p.voltaje_v; })
        .filter(function(v) { return typeof v === 'number' && isFinite(v); });

      const hzInfo = labCalcularHz(hist);
      const ruidoInfo = labCalcularRuidoADC(hist);
      const tasaInfo = labCalcularTasa(hist, usarMag, uni);

      let mediaTxt = '—', mediaSub = 'Sin muestras numéricas';
      let modaInfo = (modoSerie === 'magnitud' && !tieneNumConv && hist.length)
        ? labCalcularModaDiscreta(hist)
        : labCalcularModa(vals, uni);
      let stdTxt = '—', stdSub = 'Dispersión muestral';
      let medTxt = '—', medSub = 'Percentil 50 (Q2)';
      let minMaxTxt = '—', rangoSub = 'Rango: —';
      let minTxt = '—', maxTxt = '—', rangoTxt = '—';

      if (vals.length) {
        const sum = vals.reduce(function(a, b) { return a + b; }, 0);
        const avg = sum / vals.length;
        const sorted = vals.slice().sort(function(a, b) { return a - b; });
        const mid = Math.floor(sorted.length / 2);
        const mediana = (sorted.length % 2 === 0) ? ((sorted[mid - 1] + sorted[mid]) / 2) : sorted[mid];
        const minV = sorted[0];
        const maxV = sorted[sorted.length - 1];
        const rango = maxV - minV;
        const varianza = vals.length > 1
          ? vals.reduce(function(acc, v) { return acc + (v - avg) * (v - avg); }, 0) / (vals.length - 1)
          : 0;
        const sd = Math.sqrt(varianza);
        const cv = Math.abs(avg) > 1e-6 ? ((sd / Math.abs(avg)) * 100) : null;

        mediaTxt = avg.toFixed(dec) + (uni ? ' ' + uni : '');
        mediaSub = 'Sobre ' + vals.length + ' muestras válidas';
        stdTxt = '±' + sd.toFixed(dec) + (uni ? ' ' + uni : '');
        stdSub = cv !== null ? ('CV: ' + cv.toFixed(1) + '% · s (N-1)') : 'Desviación muestral';
        medTxt = mediana.toFixed(dec) + (uni ? ' ' + uni : '');
        medSub = 'Mín: ' + minV.toFixed(dec) + ' | Máx: ' + maxV.toFixed(dec);
        minTxt = minV.toFixed(dec) + (uni ? ' ' + uni : '');
        maxTxt = maxV.toFixed(dec) + (uni ? ' ' + uni : '');
        rangoTxt = rango.toFixed(dec) + (uni ? ' ' + uni : '');
        minMaxTxt = minV.toFixed(dec) + ' / ' + maxV.toFixed(dec) + (uni ? ' ' + uni : '');
        rangoSub = 'Rango (Máx−Mín): ' + rangoTxt;
      }

      const setTxt = function(id, t) { const el = document.getElementById(id); if (el) el.textContent = t; };
      setTxt('labStatMedia', mediaTxt);
      setTxt('labStatMediaSub', mediaSub);
      setTxt('labStatModa', modaInfo.texto);
      setTxt('labStatModaSub', modaInfo.sub);
      setTxt('labStatStd', stdTxt);
      setTxt('labStatStdSub', stdSub);
      setTxt('labStatMediana', medTxt);
      setTxt('labStatMedianaSub', medSub);
      setTxt('labStatMinMax', minMaxTxt);
      setTxt('labStatRangoSub', rangoSub);
      setTxt('labStatTasa', tasaInfo.texto);
      setTxt('labStatTasaSub', tasaInfo.sub);
      setTxt('labStatHz', hzInfo.texto);
      setTxt('labStatHzSub', hzInfo.sub);
      setTxt('labStatRuido', ruidoInfo.texto);
      setTxt('labStatRuidoSub', ruidoInfo.sub);

      const ultimoVal = vals.length ? vals[vals.length - 1] : null;
      const alertaEstado = labEvaluarUmbrales(ultimoVal, uni, usarMag);

      labUltimoResumen = {
        sensor: saOrig.referencia || 'Sin sensor confirmado',
        sensor_id: saOrig.sensor_id || '',
        magnitud: saOrig.magnitud || '',
        unidad: uni,
        serie_activa: serieNombre,
        ventana_texto: labNombreVentana(),
        ecuacion: saOrig.ecuacion || '',
        alerta_estado: alertaEstado,
        usar_mag: usarMag,
        hist_filtrado: hist,
        stats: {
          n: vals.length,
          media_txt: mediaTxt,
          moda_txt: modaInfo.texto,
          moda_sub: modaInfo.sub,
          std_txt: stdTxt,
          std_sub: stdSub,
          mediana_txt: medTxt,
          min_txt: minTxt,
          max_txt: maxTxt,
          rango_txt: rangoTxt,
          tasa_txt: tasaInfo.texto,
          tasa_sub: tasaInfo.sub,
          hz_txt: hzInfo.texto,
          hz_sub: hzInfo.sub,
          ruido_mv_txt: ruidoInfo.texto,
          ruido_mv_sub: ruidoInfo.sub
        }
      };

      labRefrescarModalAbierto();
    }

    async function labAnalizarConIA() {
      const btn = document.getElementById('btnLabAI');
      const box = document.getElementById('labAiBox');
      const meta = document.getElementById('labAiMeta');
      if (!labUltimoResumen || !labUltimoResumen.stats || !labUltimoResumen.stats.n) {
        if (box) box.textContent = 'No hay suficientes muestras en la ventana actual para interpretar la tendencia.';
        return;
      }
      if (btn) { btn.disabled = true; btn.textContent = '⏳ Analizando con Mayrin...'; }
      if (box) box.textContent = 'Consultando a Mayrin con las estadísticas y últimas muestras de la ventana activa...';
      try {
        const rec = (labUltimoResumen.hist_filtrado || []).slice(-12).map(function(p) {
          return {
            hora: fmtHora(p.fecha),
            valor: labUltimoResumen.usar_mag ? p.convertido_num : p.voltaje_v
          };
        });
        const r = await fetch('/api/dashboard/analizar', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            sensor: labUltimoResumen.sensor,
            sensor_id: labUltimoResumen.sensor_id,
            serie_activa: labUltimoResumen.serie_activa,
            ventana_texto: labUltimoResumen.ventana_texto,
            ecuacion: labUltimoResumen.ecuacion,
            alerta_estado: labUltimoResumen.alerta_estado,
            stats: labUltimoResumen.stats,
            etiquetas: labEtiquetas.slice(-8),
            muestras_recientes: rec
          })
        });
        const data = await r.json();
        const texto = (data && data.analisis) ? data.analisis : 'Sin respuesta del motor de análisis.';
        const origen = (data && data.origen === 'ia') ? '✨ Mayrin IA (Gemini)' : 'Motor estadístico local';
        const hora = fmtHora(new Date().toISOString());
        labUltimoAnalisis = { texto: texto, origen: origen, hora: hora };
        if (box) box.textContent = texto;
        if (meta) meta.innerHTML = '<span>Origen: <strong>' + labEsc(origen) + '</strong></span><span>Actualizado: ' + labEsc(hora) + '</span>';
      } catch (err) {
        if (box) box.textContent = 'No se pudo completar el análisis: ' + String(err);
      } finally {
        if (btn) { btn.disabled = false; btn.textContent = '✨ Interpretar tendencia'; }
      }
    }
    window.labAnalizarConIA = labAnalizarConIA;

    function labGenerarReporteImprimible() {
      const res = labUltimoResumen;
      if (!res) { alert('Aún no hay datos cargados para generar el reporte.'); return; }
      const st = res.stats || {};
      const imgData = (typeof chartVivo !== 'undefined' && chartVivo && typeof chartVivo.toBase64Image === 'function')
        ? chartVivo.toBase64Image() : '';
      const eqEl = document.querySelector('#metaActivo .formula-math');
      const eqHtml = eqEl ? eqEl.outerHTML : ('<code>' + labEsc(res.ecuacion || '—') + '</code>');
      const fechaHoy = new Date().toLocaleString();

      const tagsRows = labEtiquetas.length
        ? labEtiquetas.map(function(e) {
            return '<tr><td>' + labEsc(e.hora) + '</td><td>' + labEsc(e.etiqueta) + '</td><td>' + labEsc(e.valor_txt) + '</td></tr>';
          }).join('')
        : '<tr><td colspan="3" style="color:#64748b;text-align:center;">Sin etiquetas de experimento registradas</td></tr>';

      const iaBloque = labUltimoAnalisis
        ? ('<h3>Diagnóstico técnico (' + labEsc(labUltimoAnalisis.origen) + ' · ' + labEsc(labUltimoAnalisis.hora) + ')</h3>'
          + '<div class="ia-box">' + labEsc(labUltimoAnalisis.texto) + '</div>')
        : '';

      const htmlDoc = '<!DOCTYPE html><html lang="es"><head><meta charset="utf-8" />'
        + '<title>Reporte de Laboratorio — ' + labEsc(res.sensor) + '</title>'
        + '<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/katex.min.css" />'
        + '<style>'
        + 'body{font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;color:#0f172a;margin:24px;line-height:1.45;}'
        + 'h1{margin:0 0 4px;font-size:1.35rem;} h3{margin:18px 0 8px;font-size:1rem;border-bottom:1px solid #cbd5e1;padding-bottom:4px;}'
        + '.meta{color:#475569;font-size:0.86rem;margin-bottom:14px;}'
        + '.formula-box{background:#f8fafc;border:1px solid #cbd5e1;border-radius:8px;padding:10px;text-align:center;margin:10px 0;}'
        + '.chart-img{width:100%;max-height:290px;object-fit:contain;border:1px solid #cbd5e1;border-radius:8px;background:#0f172a;padding:6px;}'
        + 'table{width:100%;border-collapse:collapse;font-size:0.86rem;margin-top:6px;}'
        + 'th,td{border:1px solid #cbd5e1;padding:6px 8px;text-align:left;} th{background:#f1f5f9;}'
        + '.ia-box{background:#f8fafc;border-left:4px solid #6366f1;padding:10px 12px;white-space:pre-line;font-size:0.88rem;}'
        + '.no-print{margin-bottom:14px;} .btn-print{background:#0284c7;color:#fff;border:none;padding:8px 14px;border-radius:8px;cursor:pointer;font-weight:600;}'
        + '@media print{.no-print{display:none;}}'
        + '</style></head><body>'
        + '<div class="no-print"><button class="btn-print" onclick="window.print()">Imprimir / Guardar como PDF</button></div>'
        + '<h1>Reporte de Instrumentación — Mayrin</h1>'
        + '<div class="meta"><strong>Sensor:</strong> ' + labEsc(res.sensor)
        + (res.sensor_id ? ' (' + labEsc(res.sensor_id) + ')' : '')
        + ' · <strong>Serie analizada:</strong> ' + labEsc(res.serie_activa)
        + ' · <strong>Ventana:</strong> ' + labEsc(res.ventana_texto)
        + ' · <strong>Generado:</strong> ' + labEsc(fechaHoy) + '</div>'
        + '<h3>Modelo matemático aplicado</h3><div class="formula-box">' + eqHtml + '</div>'
        + (imgData ? ('<h3>Gráfica de la sesión</h3><img class="chart-img" src="' + imgData + '" />') : '')
        + '<h3>Estadística descriptiva y salud de la señal</h3>'
        + '<table><thead><tr><th>Métrica</th><th>Valor</th><th>Detalle</th></tr></thead><tbody>'
        + '<tr><td>Muestras válidas (N)</td><td>' + labEsc(st.n) + '</td><td>' + labEsc(res.serie_activa) + '</td></tr>'
        + '<tr><td>Media</td><td>' + labEsc(st.media_txt) + '</td><td>Promedio aritmético</td></tr>'
        + '<tr><td>Moda</td><td>' + labEsc(st.moda_txt) + '</td><td>' + labEsc(st.moda_sub || '') + '</td></tr>'
        + '<tr><td>Desviación estándar (σ)</td><td>' + labEsc(st.std_txt) + '</td><td>' + labEsc(st.std_sub || '') + '</td></tr>'
        + '<tr><td>Mediana (Q2)</td><td>' + labEsc(st.mediana_txt) + '</td><td>Percentil 50</td></tr>'
        + '<tr><td>Mínimo / Máximo / Rango</td><td>' + labEsc(st.min_txt) + ' / ' + labEsc(st.max_txt) + '</td><td>Rango: ' + labEsc(st.rango_txt) + '</td></tr>'
        + '<tr><td>Tasa de cambio</td><td>' + labEsc(st.tasa_txt) + '</td><td>' + labEsc(st.tasa_sub || '') + '</td></tr>'
        + '<tr><td>Frecuencia de muestreo</td><td>' + labEsc(st.hz_txt) + '</td><td>' + labEsc(st.hz_sub || '') + '</td></tr>'
        + '<tr><td>Ruido eléctrico ADC (GPIO32)</td><td>' + labEsc(st.ruido_mv_txt) + '</td><td>' + labEsc(st.ruido_mv_sub || '') + '</td></tr>'
        + '<tr><td>Estado de umbrales</td><td colspan="2">' + labEsc(res.alerta_estado || 'Sin umbrales') + '</td></tr>'
        + '</tbody></table>'
        + '<h3>Etiquetas de experimento</h3>'
        + '<table><thead><tr><th>Hora</th><th>Evento / Etiqueta</th><th>Lectura al marcar</th></tr></thead><tbody>' + tagsRows + '</tbody></table>'
        + iaBloque
        + '</body></html>';

      const w = window.open('', '_blank');
      if (!w) { alert('Permite ventanas emergentes para abrir el reporte imprimible.'); return; }
      w.document.open();
      w.document.write(htmlDoc);
      w.document.close();
    }
    window.labGenerarReporteImprimible = labGenerarReporteImprimible;

    function labExportarCSVEnriquecido() {
      const res = labUltimoResumen;
      if (!res) return;
      const st = res.stats || {};
      const hist = res.hist_filtrado || [];
      const q = function(v) {
        return LAB_Q + String(v === null || v === undefined ? '' : v).replace(/"/g, LAB_Q + LAB_Q) + LAB_Q;
      };
      const filas = [];
      filas.push(['# Reporte Mayrin', res.sensor, res.sensor_id].map(q).join(','));
      filas.push(['# Serie activa', res.serie_activa, 'Ventana', res.ventana_texto].map(q).join(','));
      filas.push(['# Resumen', 'N=' + st.n, 'Media=' + st.media_txt, 'Moda=' + st.moda_txt, 'Std=' + st.std_txt, 'Mediana=' + st.mediana_txt, 'Min=' + st.min_txt, 'Max=' + st.max_txt, 'Hz=' + st.hz_txt, 'RuidoADC=' + st.ruido_mv_txt].map(q).join(','));
      filas.push('');
      filas.push(['fecha_iso', 'hora_local', 'voltaje_v', 'voltaje_mv', 'magnitud_num', 'magnitud_texto'].join(','));
      hist.forEach(function(p) {
        filas.push([
          q(p.fecha || ''),
          q(fmtHora(p.fecha)),
          (p.voltaje_v !== null && p.voltaje_v !== undefined) ? p.voltaje_v : '',
          (p.voltaje_mv !== null && p.voltaje_mv !== undefined) ? p.voltaje_mv : '',
          (p.convertido_num !== null && p.convertido_num !== undefined) ? p.convertido_num : '',
          q(p.convertido_texto || '')
        ].join(','));
      });
      if (labEtiquetas.length) {
        filas.push('');
        filas.push(['# Etiquetas de experimento', 'hora', 'etiqueta', 'lectura'].map(q).join(','));
        labEtiquetas.forEach(function(e) {
          filas.push([q(e.iso), q(e.hora), q(e.etiqueta), q(e.valor_txt)].join(','));
        });
      }
      const blob = new Blob([LAB_BOM + filas.join(LAB_NL)], { type: 'text/csv;charset=utf-8;' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      const slug = String(res.sensor || 'mayrin').replace(/[^a-zA-Z0-9_-]+/g, '_');
      a.download = 'mayrin_' + slug + '_' + new Date().toISOString().slice(0, 19).replace(/:/g, '-') + '.csv';
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      URL.revokeObjectURL(url);
    }

    function labConstruirUI() {
      const canvas = document.getElementById('graficaVivo');
      if (!canvas || document.getElementById('labBelowChartRoot')) return;

      const chartWrap = canvas.parentElement;
      const chartCard = chartWrap ? chartWrap.parentElement : null;

      if (chartCard) {
        const bar = document.createElement('div');
        bar.className = 'lab-toolbar';
        bar.innerHTML = ''
          + '<div class="lab-toolbar-group">'
          + '  <label for="selLabVentana">Ventana:</label>'
          + '  <select id="selLabVentana" class="lab-select">'
          + '    <option value="todas">Toda la sesión (hoy)</option>'
          + '    <option value="n20">Últimas 20 muestras</option>'
          + '    <option value="n50">Últimas 50 muestras</option>'
          + '    <option value="m2">Últimos 2 min</option>'
          + '    <option value="m10">Últimos 10 min</option>'
          + '    <option value="desde_limpia">Desde limpieza</option>'
          + '  </select>'
          + '  <button type="button" id="btnLabPausa" class="lab-btn">⏸ Pausar</button>'
          + '  <button type="button" id="btnLabLimpiar" class="lab-btn" title="Reinicia la vista local sin borrar el historial en disco">Limpiar ventana</button>'
          + '</div>'
          + '<div class="lab-toolbar-group">'
          + '  <button type="button" id="btnLabCSV" class="lab-btn">CSV Lab</button>'
          + '  <button type="button" id="btnLabReporte" class="lab-btn primary">Reporte Lab</button>'
          + '</div>';
        chartCard.insertBefore(bar, chartWrap);

        const below = document.createElement('div');
        below.id = 'labBelowChartRoot';
        below.className = 'lab-below-chart';
        below.innerHTML = ''
          + '<div class="lab-card-head">'
          + '  <h3 class="lab-card-title">Estadística descriptiva y salud de la señal <span style="font-size:0.74rem;font-weight:400;color:#94a3b8;">(clic en cada bloque para ver explicación)</span></h3>'
          + '  <span id="labContextPill" class="lab-context-pill">Serie: —</span>'
          + '</div>'
          + '<div class="lab-stats-grid">'
          + '  <div class="lab-stat-box" data-stat-key="media" role="button" tabindex="0" title="Clic para ver explicación de la Media"><div class="lab-stat-lbl"><span>Media (x&#772;)</span><span class="lab-stat-info-ic">ⓘ</span></div><div class="lab-stat-val" id="labStatMedia">—</div><div class="lab-stat-sub" id="labStatMediaSub">—</div></div>'
          + '  <div class="lab-stat-box" data-stat-key="moda" role="button" tabindex="0" title="Clic para ver explicación de la Moda"><div class="lab-stat-lbl"><span>Moda</span><span class="lab-stat-info-ic">ⓘ</span></div><div class="lab-stat-val" id="labStatModa">—</div><div class="lab-stat-sub" id="labStatModaSub">—</div></div>'
          + '  <div class="lab-stat-box" data-stat-key="std" role="button" tabindex="0" title="Clic para ver explicación de la Desviación Estándar"><div class="lab-stat-lbl"><span>Desv. Estándar (σ)</span><span class="lab-stat-info-ic">ⓘ</span></div><div class="lab-stat-val" id="labStatStd">—</div><div class="lab-stat-sub" id="labStatStdSub">—</div></div>'
          + '  <div class="lab-stat-box" data-stat-key="mediana" role="button" tabindex="0" title="Clic para ver explicación de la Mediana"><div class="lab-stat-lbl"><span>Mediana (Q2)</span><span class="lab-stat-info-ic">ⓘ</span></div><div class="lab-stat-val" id="labStatMediana">—</div><div class="lab-stat-sub" id="labStatMedianaSub">—</div></div>'
          + '  <div class="lab-stat-box" data-stat-key="minmax" role="button" tabindex="0" title="Clic para ver explicación de Mín / Máx"><div class="lab-stat-lbl"><span>Mín / Máx</span><span class="lab-stat-info-ic">ⓘ</span></div><div class="lab-stat-val" id="labStatMinMax">—</div><div class="lab-stat-sub" id="labStatRangoSub">—</div></div>'
          + '  <div class="lab-stat-box" data-stat-key="tasa" role="button" tabindex="0" title="Clic para ver explicación de la Tasa de cambio"><div class="lab-stat-lbl"><span>Tasa de cambio</span><span class="lab-stat-info-ic">ⓘ</span></div><div class="lab-stat-val" id="labStatTasa">—</div><div class="lab-stat-sub" id="labStatTasaSub">—</div></div>'
          + '  <div class="lab-stat-box" data-stat-key="hz" role="button" tabindex="0" title="Clic para ver explicación del Muestreo MQTT"><div class="lab-stat-lbl"><span>Muestreo MQTT</span><span class="lab-stat-info-ic">ⓘ</span></div><div class="lab-stat-val" id="labStatHz">—</div><div class="lab-stat-sub" id="labStatHzSub">—</div></div>'
          + '  <div class="lab-stat-box" data-stat-key="ruido" role="button" tabindex="0" title="Clic para ver explicación del Ruido ADC"><div class="lab-stat-lbl"><span>Ruido ADC (GPIO32)</span><span class="lab-stat-info-ic">ⓘ</span></div><div class="lab-stat-val" id="labStatRuido">—</div><div class="lab-stat-sub" id="labStatRuidoSub">—</div></div>'
          + '</div>';
        chartCard.appendChild(below);

        below.querySelectorAll('.lab-stat-box[data-stat-key]').forEach(function(box) {
          box.addEventListener('click', function() {
            labAbrirModalStat(box.getAttribute('data-stat-key'));
          });
          box.addEventListener('keydown', function(e) {
            if (e.key === 'Enter' || e.key === ' ') {
              e.preventDefault();
              labAbrirModalStat(box.getAttribute('data-stat-key'));
            }
          });
        });
      }

      if (!document.getElementById('labStatModal')) {
        const modal = document.createElement('div');
        modal.id = 'labStatModal';
        modal.className = 'lab-modal-backdrop';
        modal.innerHTML = ''
          + '<div class="lab-modal-card" role="dialog" aria-modal="true" aria-labelledby="labModalTitle">'
          + '  <div class="lab-modal-head">'
          + '    <div>'
          + '      <h3 id="labModalTitle" class="lab-modal-title">Métrica</h3>'
          + '      <div id="labModalCtx" class="lab-modal-ctx">Serie activa</div>'
          + '    </div>'
          + '    <button type="button" id="btnLabModalClose" class="lab-modal-close" aria-label="Cerrar">×</button>'
          + '  </div>'
          + '  <div class="lab-modal-live">'
          + '    <div>'
          + '      <div style="font-size:0.72rem;text-transform:uppercase;color:#94a3b8;letter-spacing:0.04em;">Valor actual</div>'
          + '      <div id="labModalVal" class="lab-modal-live-val">—</div>'
          + '    </div>'
          + '    <div style="text-align:right;">'
          + '      <div style="font-size:0.72rem;text-transform:uppercase;color:#94a3b8;letter-spacing:0.04em;">Detalle en tarjeta</div>'
          + '      <div id="labModalSub" class="lab-modal-live-sub">—</div>'
          + '    </div>'
          + '  </div>'
          + '  <div class="lab-modal-sec">'
          + '    <h4>¿Qué mide este bloque?</h4>'
          + '    <p id="labModalQueEs"></p>'
          + '    <div id="labModalFormula" class="lab-modal-formula"></div>'
          + '  </div>'
          + '  <div class="lab-modal-sec">'
          + '    <h4>Qué significan el número y las letras pequeñas</h4>'
          + '    <p id="labModalDetalle"></p>'
          + '  </div>'
          + '  <div class="lab-modal-sec" style="margin-bottom:0;">'
          + '    <h4>Cómo interpretarlo en tu prueba</h4>'
          + '    <p id="labModalInterp"></p>'
          + '  </div>'
          + '</div>';
        document.body.appendChild(modal);

        modal.addEventListener('click', function(e) {
          if (e.target === modal) labCerrarModalStat();
        });
        const btnClose = document.getElementById('btnLabModalClose');
        if (btnClose) btnClose.addEventListener('click', labCerrarModalStat);
        document.addEventListener('keydown', function(e) {
          if (e.key === 'Escape' && labModalStatKey) labCerrarModalStat();
        });
      }

      if (!document.getElementById('labToolsRowRoot')) {
        const row = document.createElement('div');
        row.id = 'labToolsRowRoot';
        row.className = 'lab-tools-row';
        row.innerHTML = ''
          + '<div class="lab-card">'
          + '  <div class="lab-card-head">'
          + '    <h3 class="lab-card-title">Umbrales y etiquetas de experimento</h3>'
          + '    <span id="labAlertBadge" class="lab-alert-badge">Sin umbrales configurados</span>'
          + '  </div>'
          + '  <div style="font-size:0.76rem;color:#94a3b8;margin-bottom:8px;" id="labUmbralSerieLbl">Aplicado a la serie activa</div>'
          + '  <div class="lab-row">'
          + '    <input id="labInMin" class="lab-input" type="number" step="any" placeholder="Mín" style="width:92px;" />'
          + '    <input id="labInMax" class="lab-input" type="number" step="any" placeholder="Máx" style="width:92px;" />'
          + '    <button type="button" id="btnLabUmbralOk" class="lab-btn primary">Aplicar</button>'
          + '    <button type="button" id="btnLabUmbralClr" class="lab-btn">Quitar</button>'
          + '    <label id="lblLabSonido" class="lab-sound-lbl" title="Suena de forma continua mientras la lectura esté fuera del intervalo">'
          + '      <input id="chkLabSonido" type="checkbox" /> Alarma sonora'
          + '    </label>'
          + '  </div>'
          + '  <hr style="border:none;border-top:1px solid rgba(148,163,184,0.16);margin:10px 0;" />'
          + '  <div class="lab-row">'
          + '    <input id="labTagInput" class="lab-input" type="text" placeholder="Ej. Contacto con dedo, ventilador..." style="flex:1;min-width:160px;" />'
          + '    <button type="button" id="btnLabTagAdd" class="lab-btn primary">+ Marcar</button>'
          + '  </div>'
          + '  <div class="lab-row" style="margin-bottom:6px;">'
          + '    <span class="lab-chip" data-tag="Inicio">+ Inicio</span>'
          + '    <span class="lab-chip" data-tag="Estímulo">+ Estímulo</span>'
          + '    <span class="lab-chip" data-tag="Estabilización">+ Estabilización</span>'
          + '    <span class="lab-chip" data-tag="Fin">+ Fin</span>'
          + '  </div>'
          + '  <ul id="labTagsList" class="lab-tags-list"></ul>'
          + '</div>'
          + '<div class="lab-card">'
          + '  <div class="lab-card-head">'
          + '    <h3 class="lab-card-title">Diagnóstico técnico con Mayrin</h3>'
          + '    <button type="button" id="btnLabAI" class="lab-btn ai">✨ Interpretar tendencia</button>'
          + '  </div>'
          + '  <div id="labAiBox" class="lab-ai-box">Pulsa «Interpretar tendencia» cuando quieras que Mayrin analice la media, moda, desviación estándar, tasa de cambio y ruido eléctrico de la ventana activa. No consume cuota de IA hasta que lo solicites.</div>'
          + '  <div id="labAiMeta" class="lab-ai-meta"><span>Modo bajo demanda</span><span>Sin consultas automáticas</span></div>'
          + '</div>';

        const mainGrid = chartCard ? chartCard.parentElement : null;
        if (mainGrid && mainGrid.parentElement) {
          mainGrid.parentElement.insertBefore(row, mainGrid.nextSibling);
        } else {
          document.body.appendChild(row);
        }
      }

      document.querySelectorAll('#labToolsRowRoot .lab-chip').forEach(function(ch) {
        ch.addEventListener('click', function() {
          labAgregarEtiqueta(ch.getAttribute('data-tag') || '');
        });
      });

      const selV = document.getElementById('selLabVentana');
      if (selV) {
        selV.addEventListener('change', function() {
          labVentana = selV.value;
          if (labVentana === 'desde_limpia' && !labCorteMs) labCorteMs = Date.now();
          if (ultimoEstado && ultimoEstado.sensor_activo) renderGrafica(ultimoEstado.sensor_activo);
        });
      }

      const btnPausa = document.getElementById('btnLabPausa');
      if (btnPausa) {
        btnPausa.addEventListener('click', function() {
          labPausado = !labPausado;
          btnPausa.textContent = labPausado ? '▶ Reanudar' : '⏸ Pausar';
          btnPausa.classList.toggle('warn', labPausado);
          if (!labPausado && labEstadoPendiente) {
            const pend = labEstadoPendiente;
            labEstadoPendiente = null;
            renderEstado(pend);
          } else if (ultimoEstado && ultimoEstado.sensor_activo) {
            renderGrafica(ultimoEstado.sensor_activo);
          }
        });
      }

      const btnLimpiar = document.getElementById('btnLabLimpiar');
      if (btnLimpiar) {
        btnLimpiar.addEventListener('click', function() {
          labCorteMs = Date.now();
          labVentana = 'desde_limpia';
          if (selV) selV.value = 'desde_limpia';
          if (ultimoEstado && ultimoEstado.sensor_activo) renderGrafica(ultimoEstado.sensor_activo);
        });
      }

      const btnCsv = document.getElementById('btnLabCSV');
      if (btnCsv) btnCsv.addEventListener('click', labExportarCSVEnriquecido);

      const btnRep = document.getElementById('btnLabReporte');
      if (btnRep) btnRep.addEventListener('click', labGenerarReporteImprimible);

      const btnUmbOk = document.getElementById('btnLabUmbralOk');
      if (btnUmbOk) {
        btnUmbOk.addEventListener('click', function() {
          if (labSonidoActivo) labAsegurarAudio();
          const vMin = document.getElementById('labInMin').value.trim();
          const vMax = document.getElementById('labInMax').value.trim();
          labUmbralMin = vMin === '' ? null : parseFloat(vMin);
          labUmbralMax = vMax === '' ? null : parseFloat(vMax);
          if (ultimoEstado && ultimoEstado.sensor_activo) renderGrafica(ultimoEstado.sensor_activo);
        });
      }

      const btnUmbClr = document.getElementById('btnLabUmbralClr');
      if (btnUmbClr) {
        btnUmbClr.addEventListener('click', function() {
          labUmbralMin = null;
          labUmbralMax = null;
          document.getElementById('labInMin').value = '';
          document.getElementById('labInMax').value = '';
          labDetenerAlarma();
          if (ultimoEstado && ultimoEstado.sensor_activo) renderGrafica(ultimoEstado.sensor_activo);
        });
      }

      const chkSonido = document.getElementById('chkLabSonido');
      if (chkSonido) {
        chkSonido.addEventListener('change', function() {
          labSonidoActivo = !!chkSonido.checked;
          if (labSonidoActivo) {
            labAsegurarAudio();
            if (ultimoEstado && ultimoEstado.sensor_activo) renderGrafica(ultimoEstado.sensor_activo);
          } else {
            labDetenerAlarma();
          }
        });
      }

      const btnTag = document.getElementById('btnLabTagAdd');
      const inpTag = document.getElementById('labTagInput');
      if (btnTag) btnTag.addEventListener('click', function() { labAgregarEtiqueta(); });
      if (inpTag) {
        inpTag.addEventListener('keydown', function(e) {
          if (e.key === 'Enter') { e.preventDefault(); labAgregarEtiqueta(); }
        });
      }

      const btnAi = document.getElementById('btnLabAI');
      if (btnAi) btnAi.addEventListener('click', labAnalizarConIA);

      window.addEventListener('beforeunload', labDetenerAlarma);
      labRenderEtiquetas();
    }

    const _labOrigRenderGrafica = renderGrafica;
    renderGrafica = function(sa) {
      const saObj = sa || {};
      const histFilt = labFiltrarHistorial(saObj.historial || []);
      const saFilt = Object.assign({}, saObj, { historial: histFilt });
      _labOrigRenderGrafica(saFilt);
      labActualizarPanel(saObj, saFilt);
    };

    const _labOrigRenderEstado = renderEstado;
    renderEstado = function(data) {
      if (labPausado) {
        labEstadoPendiente = data;
        return;
      }
      _labOrigRenderEstado(data);
    };

    exportarCSV = labExportarCSVEnriquecido;
    labConstruirUI();
    
      (function() {
        const row = document.getElementById('labToolsRowRoot');
        if (!row || document.getElementById('secUmbralesExp')) return;
        ['secUmbralesExp', 'secDiagnosticoMayrin'].forEach(function(detId, idx) {
          const card = row.children[idx];
          if (!card) return;
          const det = document.createElement('details');
          det.id = detId;
          det.className = card.className;
          det.style.alignSelf = 'start';
          const sum = document.createElement('summary');
          sum.style.cssText = 'list-style:none;cursor:pointer;display:flex;align-items:center;justify-content:space-between;gap:10px;';
          const head = card.firstElementChild;
          if (head) {
            head.style.marginBottom = '0';
            head.style.flex = '1';
            head.querySelectorAll('button, input, select').forEach(function(ctrl) {
              ctrl.addEventListener('click', function(ev) {
                ev.stopPropagation();
                det.open = true;
              });
            });
            sum.appendChild(head);
          }
          const chev = document.createElement('span');
          chev.className = 'lab-fold-chev';
          chev.style.cssText = 'color:#94a3b8;font-size:0.85rem;transition:transform 0.2s ease;';
          chev.textContent = '▼';
          sum.appendChild(chev);
          const body = document.createElement('div');
          body.style.paddingTop = '12px';
          while (card.firstChild) body.appendChild(card.firstChild);
          det.appendChild(sum);
          det.appendChild(body);
          row.replaceChild(det, card);
        });
      })();

      /* MAYRIN_LAB_JS_END */
      initChart();
    actualizar();
    programarRefresco();
  
  // =========================================================================
  // MÓDULO INTEGRADO: ZOOM Q4 · HISTORIAL Q3 · TOAST Q5 · ALARMA CONSTANTE
  // =========================================================================
  (function () {
    // --- A. Notificación visual emergente lateral (Q5) ---
    window.mostrarToastMayrin = function (titulo, detalle, tipo, duracionMs) {
      const cont = document.getElementById('mayrinToastContainer');
      if (!cont) return;
      const el = document.createElement('div');
      el.className = 'mayrin-toast ' + (tipo || 'info');
      el.innerHTML = `<div style="font-weight:700;margin-bottom:2px;">${escHtml(titulo)}</div>` +
        (detalle ? `<div style="color:#cbd5e1;font-size:0.79rem;">${escHtml(detalle)}</div>` : '');
      cont.appendChild(el);
      const ttl = Math.max(2500, Number(duracionMs) || 4800);
      setTimeout(() => {
        el.classList.add('hide');
        setTimeout(() => { if (el.parentNode) el.parentNode.removeChild(el); }, 280);
      }, ttl);
    };

    // --- B. Alarma sonora constante a volumen medio (continuo Mín/Máx + digital 0/1) ---
    let audioCtxAlarma = null;
    let timerAlarmaConstante = null;
    let pasoTonoAlarma = 0;
    let estadoAlarmaActiva = false;
    let ultimoMotivoAlarma = '';

    function _inyectarControlModoUmbral() {
      const inpMin = document.getElementById('umbralMin') || document.querySelector('input[placeholder*="Mín"], input[placeholder*="Min"]');
      const inpMax = document.getElementById('umbralMax') || document.querySelector('input[placeholder*="Máx"], input[placeholder*="Max"]');
      if (!inpMin || !inpMax || document.getElementById('mayrinModoUmbral')) return;

      const wrap = document.createElement('span');
      wrap.style.cssText = 'display:inline-flex;align-items:center;gap:6px;margin-right:6px;flex-wrap:wrap;';
      wrap.innerHTML = `
        <select id="mayrinModoUmbral" class="umbral-modo-sel" title="Tipo de umbral de alarma">
          <option value="continuo">Rango (Mín / Máx)</option>
          <option value="digital">Estado digital (0 / 1)</option>
        </select>
        <select id="mayrinEstadoDigitalAlerta" class="umbral-modo-sel" style="display:none;" title="Estado lógico que dispara la alarma">
          <option value="1">Alertar en Estado 1 (Alto)</option>
          <option value="0">Alertar en Estado 0 (Bajo)</option>
        </select>
        <input id="mayrinUmbralCorteDigital" type="number" step="0.05" value="1.65" title="Voltaje de corte para distinguir 0 y 1 (V)" style="display:none;width:72px;background:#0f172a;color:#e2e8f0;border:1px solid rgba(148,163,184,0.32);border-radius:7px;padding:4px 7px;font-size:0.8rem;" />
      `;
      inpMin.parentNode.insertBefore(wrap, inpMin);

      const selModo = document.getElementById('mayrinModoUmbral');
      const selDig = document.getElementById('mayrinEstadoDigitalAlerta');
      const inpCorte = document.getElementById('mayrinUmbralCorteDigital');

      function _actualizarVisibilidadModo() {
        const esDig = selModo.value === 'digital';
        inpMin.style.display = esDig ? 'none' : '';
        inpMax.style.display = esDig ? 'none' : '';
        selDig.style.display = esDig ? '' : 'none';
        inpCorte.style.display = esDig ? '' : 'none';
        if (esDig) {
          // Rellenar valores de referencia para compatibilidad con botón Aplicar existente
          const corte = parseFloat(inpCorte.value) || 1.65;
          if (selDig.value === '1') {
            inpMin.value = '0';
            inpMax.value = String(corte);
          } else {
            inpMin.value = String(corte);
            inpMax.value = '3.30';
          }
        }
      }

      selModo.addEventListener('change', _actualizarVisibilidadModo);
      selDig.addEventListener('change', _actualizarVisibilidadModo);
      inpCorte.addEventListener('change', _actualizarVisibilidadModo);
    }

    function _emitirPulsoAlarmaMedio() {
      try {
        const AudioCtx = window.AudioContext || window.webkitAudioContext;
        if (!AudioCtx) return;
        if (!audioCtxAlarma) audioCtxAlarma = new AudioCtx();
        if (audioCtxAlarma.state === 'suspended') audioCtxAlarma.resume();

        const now = audioCtxAlarma.currentTime;
        const osc = audioCtxAlarma.createOscillator();
        const gain = audioCtxAlarma.createGain();

        // Alternancia suave de dos tonos audibles a volumen medio (gain 0.22)
        const freq = (pasoTonoAlarma % 2 === 0) ? 880 : 660;
        pasoTonoAlarma++;

        osc.type = 'sine';
        osc.frequency.setValueAtTime(freq, now);

        gain.gain.setValueAtTime(0.0001, now);
        gain.gain.exponentialRampToValueAtTime(0.22, now + 0.03);
        gain.gain.setValueAtTime(0.22, now + 0.24);
        gain.gain.exponentialRampToValueAtTime(0.0001, now + 0.30);

        osc.connect(gain);
        gain.connect(audioCtxAlarma.destination);
        osc.start(now);
        osc.stop(now + 0.31);
      } catch (e) {}
    }

    function _iniciarAlarmaConstante(motivo) {
      ultimoMotivoAlarma = motivo || 'Fuera de umbral';
      if (timerAlarmaConstante) return;
      estadoAlarmaActiva = true;
      _emitirPulsoAlarmaMedio();
      timerAlarmaConstante = setInterval(_emitirPulsoAlarmaMedio, 450);
      window.mostrarToastMayrin('🚨 Alarma de umbral activa', ultimoMotivoAlarma, 'err', 4500);
    }

    function _detenerAlarmaConstante() {
      if (timerAlarmaConstante) {
        clearInterval(timerAlarmaConstante);
        timerAlarmaConstante = null;
      }
      if (estadoAlarmaActiva) {
        estadoAlarmaActiva = false;
        window.mostrarToastMayrin('✅ Señal en rango seguro', 'Alarma sonora detenida', 'ok', 3500);
      }
    }

    function _evaluarAlarmaUmbral(sa) {
      _inyectarControlModoUmbral();
      const chkSonora = document.getElementById('chkAlarmaSonora') ||
        Array.from(document.querySelectorAll('input[type="checkbox"]')).find(c =>
          (c.parentElement && /alarma\\s*sonora/i.test(c.parentElement.textContent || ''))
        );

      if (!chkSonora || !chkSonora.checked) {
        _detenerAlarmaConstante();
        return;
      }

      // Si el sensor está desconectado, no disparar falsa alarma por voltaje de referencia
      if (!sa || sa.presencia_fisica === false || sa.conectado === false || sa.grafica_congelada === true) {
        _detenerAlarmaConstante();
        return;
      }

      const selModo = document.getElementById('mayrinModoUmbral');
      const modo = selModo ? selModo.value : 'continuo';
      const vV = Number(sa.voltaje_v);
      const convNum = (sa.valor_convertido_num !== null && sa.valor_convertido_num !== undefined)
        ? Number(sa.valor_convertido_num)
        : null;

      if (modo === 'digital') {
        const selDig = document.getElementById('mayrinEstadoDigitalAlerta');
        const inpCorte = document.getElementById('mayrinUmbralCorteDigital');
        const estadoAlerta = selDig ? Number(selDig.value) : 1;
        const corteV = inpCorte ? (parseFloat(inpCorte.value) || 1.65) : 1.65;
        let estadoActual = null;
        if (convNum !== null && isFinite(convNum) && (convNum === 0 || convNum === 1)) {
          estadoActual = convNum;
        } else if (isFinite(vV)) {
          estadoActual = (vV >= corteV) ? 1 : 0;
        }
        if (estadoActual !== null && estadoActual === estadoAlerta) {
          _iniciarAlarmaConstante(`Estado digital = ${estadoActual} (${isFinite(vV) ? vV.toFixed(3) + ' V' : ''})`);
        } else {
          _detenerAlarmaConstante();
        }
        return;
      }

      // Modo continuo (Mín / Máx sobre la serie activa: Magnitud física o Voltaje)
      const inpMin = document.getElementById('umbralMin') || document.querySelector('input[placeholder*="Mín"], input[placeholder*="Min"]');
      const inpMax = document.getElementById('umbralMax') || document.querySelector('input[placeholder*="Máx"], input[placeholder*="Max"]');
      const minVal = inpMin && inpMin.value !== '' ? parseFloat(inpMin.value) : NaN;
      const maxVal = inpMax && inpMax.value !== '' ? parseFloat(inpMax.value) : NaN;
      if (isNaN(minVal) && isNaN(maxVal)) {
        _detenerAlarmaConstante();
        return;
      }

      const usarMag = (modoSerie === 'magnitud' && convNum !== null && isFinite(convNum) && sa.confirmado_en_sesion !== false);
      const valActual = usarMag ? convNum : vV;
      const uni = usarMag ? (sa.unidad_salida || '') : 'V';

      if (!isFinite(valActual)) {
        _detenerAlarmaConstante();
        return;
      }
      if (!isNaN(minVal) && valActual < minVal) {
        _iniciarAlarmaConstante(`Valor ${valActual.toFixed(2)} ${uni} por debajo de Mín (${minVal} ${uni})`);
      } else if (!isNaN(maxVal) && valActual > maxVal) {
        _iniciarAlarmaConstante(`Valor ${valActual.toFixed(2)} ${uni} por encima de Máx (${maxVal} ${uni})`);
      } else {
        _detenerAlarmaConstante();
      }
    }

    // Desbloquear AudioContext al primer clic del usuario en la página
    document.addEventListener('click', function () {
      try {
        const AudioCtx = window.AudioContext || window.webkitAudioContext;
        if (AudioCtx && !audioCtxAlarma) audioCtxAlarma = new AudioCtx();
        if (audioCtxAlarma && audioCtxAlarma.state === 'suspended') audioCtxAlarma.resume();
      } catch (e) {}
    }, { once: false });

    // --- C. Hook central de estado (Q1, Q2, Q5 y Alarma) ---
    let prevPresenciaUi = null;
    let prevSensorIdUi = null;

    window._mayrinHookEstado = function (data, sa) {
      sa = sa || {};
      const pres = !!sa.presencia_fisica;
      const sid = sa.sensor_id || '';
      const ref = sa.referencia || 'No asignado';

      // Toast lateral al conectar o desconectar sensor (Q5)
      if (prevPresenciaUi !== null && prevPresenciaUi !== pres) {
        if (pres) {
          window.mostrarToastMayrin(
            '🔌 Sensor conectado',
            sid ? `${ref} (${sid})` : 'Señal detectada · Confirma en Telegram',
            'ok',
            4500
          );
        } else {
          const ult = sa.ultimo_conectado || {};
          const det = ult.hora ? `Última lectura: ${ult.convertido_texto || (ult.voltaje_v + ' V')} (${fmtHora(ult.hora)})` : 'Gráficas congeladas';
          window.mostrarToastMayrin('⚠️ Sensor desconectado', det, 'warn', 5000);
        }
      } else if (pres && sid && prevSensorIdUi !== sid) {
        window.mostrarToastMayrin('✅ Sensor confirmado', `${ref} (${sid})`, 'ok', 4200);
      }
      prevPresenciaUi = pres;
      prevSensorIdUi = sid;

      // Enriquecer tarjeta de sensor activo / último sensor conectado con hora y última lectura válida (Q5)
      const ult = sa.ultimo_conectado || {};
      const subKpiSensor = document.getElementById('kpiSensorSub') || document.querySelector('#kpiSensor + div');
      if (subKpiSensor) {
        const estDet = sa.estado_deteccion || (pres ? (sid ? 'Sensor confirmado' : 'Señal sin identificar') : 'Sin sensor');
        if (!pres && ult && ult.hora) {
          const valUlt = ult.convertido_texto ? `${ult.convertido_texto} (${ult.voltaje_v} V)` : `${ult.voltaje_v} V`;
          subKpiSensor.textContent = `${estDet} · Último: ${ult.referencia || ult.sensor_id} · ${valUlt} (${fmtHora(ult.hora)})`;
        } else if (pres && !sid) {
          subKpiSensor.textContent = `${estDet} · Confirma modelo en Telegram`;
        }
      }

      // Evaluar alarma sonora constante
      _evaluarAlarmaUmbral(sa);
    };

    // --- D. Zoom estable en la gráfica principal (Q4) ---
    function _getTimesVivo() {
      const sa = window._vivoUltimoSa || (typeof ultimoEstado !== 'undefined' && ultimoEstado ? ultimoEstado.sensor_activo : null);
      const hist = (sa && sa.historial) ? sa.historial : [];
      const ts = hist.map(p => _parseMsDash(p.fecha)).filter(t => !isNaN(t));
      return { sa, hist, ts };
    }

    window.zoomVivo = function (dir) {
      const { sa, ts } = _getTimesVivo();
      if (!sa || ts.length < 4) return;
      const minT = ts[0], maxT = ts[ts.length - 1];
      const totalSpan = Math.max(1000, maxT - minT);
      let s = window._vivoZoom.activo ? window._vivoZoom.startMs : minT;
      let e = window._vivoZoom.activo ? window._vivoZoom.endMs : maxT;
      const curSpan = Math.max(2000, e - s);
      const mid = (s + e) / 2;
      const factor = dir > 0 ? 0.65 : 1.55;
      let newSpan = curSpan * factor;
      if (newSpan >= totalSpan * 0.98) {
        window._vivoZoom = { activo: false, startMs: null, endMs: null };
      } else {
        newSpan = Math.max(3000, newSpan);
        let ns = mid - newSpan / 2;
        let ne = mid + newSpan / 2;
        if (ns < minT) { ns = minT; ne = Math.min(maxT, minT + newSpan); }
        if (ne > maxT) { ne = maxT; ns = Math.max(minT, maxT - newSpan); }
        window._vivoZoom = { activo: true, startMs: ns, endMs: ne };
      }
      renderGrafica(sa);
    };

    window.panVivo = function (dir) {
      const { sa, ts } = _getTimesVivo();
      if (!sa || ts.length < 4 || !window._vivoZoom.activo) return;
      const minT = ts[0], maxT = ts[ts.length - 1];
      const span = Math.max(2000, window._vivoZoom.endMs - window._vivoZoom.startMs);
      const step = span * 0.28 * (dir > 0 ? 1 : -1);
      let ns = window._vivoZoom.startMs + step;
      let ne = window._vivoZoom.endMs + step;
      if (ns < minT) { ns = minT; ne = Math.min(maxT, minT + span); }
      if (ne > maxT) { ne = maxT; ns = Math.max(minT, maxT - span); }
      window._vivoZoom = { activo: true, startMs: ns, endMs: ne };
      renderGrafica(sa);
    };

    window.resetZoomVivo = function () {
      const { sa } = _getTimesVivo();
      window._vivoZoom = { activo: false, startMs: null, endMs: null };
      if (sa) renderGrafica(sa);
    };

    const canvasVivoEl = document.getElementById('graficaVivo');
    if (canvasVivoEl) {
      canvasVivoEl.addEventListener('wheel', function (ev) {
        if (!ev.ctrlKey) return;
        ev.preventDefault();
        window.zoomVivo(ev.deltaY < 0 ? +1 : -1);
      }, { passive: false });
      canvasVivoEl.addEventListener('dblclick', function () {
        window.resetZoomVivo();
      });
    }

    // --- E. Historial de Gráficas Pasadas desplegable (Q3) ---
    let chartHistPas = null;
    let histPasData = null;
    let histPasFiltrados = [];
    let histPasSerie = 'magnitud';
    let histPasRangoActual = 'todo';
    let histPasStart = 0;
    let histPasEnd = 0;
    let histPasCargadoUnaVez = false;
    let histPasSensoresFirma = '';

    function _fmtFechaHoraCol(iso) {
      if (!iso) return '—';
      const d = new Date(iso);
      if (isNaN(d.getTime())) return String(iso);
      return d.toLocaleString('es-CO', {
        timeZone: 'America/Bogota',
        day: '2-digit', month: '2-digit',
        hour: '2-digit', minute: '2-digit', second: '2-digit',
        hour12: true
      });
    }

    function _fmtDur(seg) {
      seg = Math.max(0, Number(seg) || 0);
      if (seg < 60) return `${seg}s`;
      const m = Math.floor(seg / 60), s = seg % 60;
      if (m < 60) return `${m}m ${s}s`;
      const h = Math.floor(m / 60);
      return `${h}h ${m % 60}m`;
    }

    function _asegurarChartHistPas() {
      if (chartHistPas || typeof Chart === 'undefined') return;
      const el = document.getElementById('graficaHistPasado');
      if (!el) return;
      chartHistPas = new Chart(el.getContext('2d'), {
        type: 'line',
        data: {
          labels: [],
          datasets: [{
            label: 'Historial',
            data: [],
            borderColor: '#22d3ee',
            backgroundColor: 'rgba(34,211,238,0.14)',
            fill: true,
            tension: 0.2,
            pointRadius: 2
          }]
        },
        options: {
          responsive: true,
          maintainAspectRatio: false,
          animation: false,
          plugins: { legend: { labels: { color: '#e5e7eb' } } },
          scales: {
            x: {
              title: { display: true, text: 'Fecha / Hora (AM / PM)', color: '#cbd5e1', font: { size: 12, weight: '600' } },
              ticks: { color: '#9ca3af', maxTicksLimit: 8 },
              grid: { color: 'rgba(255,255,255,0.06)' }
            },
            y: {
              title: { display: true, text: 'Magnitud física', color: '#cbd5e1', font: { size: 12, weight: '600' } },
              ticks: { color: '#9ca3af' },
              grid: { color: 'rgba(255,255,255,0.08)' }
            }
          }
        }
      });
      el.addEventListener('wheel', function (ev) {
        if (!ev.ctrlKey) return;
        ev.preventDefault();
        window.histPasZoom(ev.deltaY < 0 ? +1 : -1);
      }, { passive: false });
      el.addEventListener('dblclick', function () {
        window.histPasResetZoom();
      });
    }

    function _poblarSensoresHistPas() {
      const sel = document.getElementById('histPasSensorSelect');
      if (!sel || typeof ultimoEstado === 'undefined' || !ultimoEstado) return;
      const lista = ultimoEstado.sensores_registrados || [];
      const sa = ultimoEstado.sensor_activo || {};
      const items = [];
      const vistos = new Set();
      if (sa.sensor_id) {
        vistos.add(sa.sensor_id);
        items.push({ id: sa.sensor_id, label: `${sa.referencia || sa.sensor_id} (${sa.sensor_id}) ★` });
      }
      for (const s of lista) {
        const sid = s.sensor_id || '';
        if (!sid || vistos.has(sid)) continue;
        vistos.add(sid);
        items.push({ id: sid, label: `${s.referencia || sid} (${sid})` });
      }
      const firma = items.map(x => x.id).join('|');
      if (firma === histPasSensoresFirma && sel.options.length > 0) return;
      const prevVal = sel.value;
      histPasSensoresFirma = firma;
      sel.innerHTML = items.length
        ? items.map(it => `<option value="${escHtml(it.id)}">${escHtml(it.label)}</option>`).join('')
        : '<option value="">Sin sensores registrados</option>';
      if (prevVal && vistos.has(prevVal)) sel.value = prevVal;
    }

    function _pintarHistPas() {
      _asegurarChartHistPas();
      const emptyEl = document.getElementById('histPasEmpty');
      const badgeZ = document.getElementById('badgeZoomHistPas');
      if (!chartHistPas) return;

      const esBinHist = _esSensorBinario(histPasData);
      const bMagLabel = document.getElementById('btnHistPasMag');
      if (bMagLabel) {
        bMagLabel.textContent = esBinHist ? 'Estado (0 / 1)' : 'Magnitud física';
      }

      const total = histPasFiltrados.length;
      if (!total) {
        chartHistPas.data.labels = [];
        chartHistPas.data.datasets[0].data = [];
        chartHistPas.update();
        if (emptyEl) emptyEl.classList.add('show');
        if (badgeZ) badgeZ.textContent = 'Sin datos en el tramo';
        return;
      }
      if (emptyEl) emptyEl.classList.remove('show');
      const s = Math.max(0, Math.min(histPasStart, total - 1));
      const e = Math.max(s + 1, Math.min(histPasEnd || total, total));
      const slice = histPasFiltrados.slice(s, e);

      const tieneMag = slice.some(p => p.convertido_num !== null && p.convertido_num !== undefined);
      const usarMag = (histPasSerie === 'magnitud' && tieneMag);
      const modoFlancosH = (usarMag && esBinHist);
      const multiDia = (slice.length > 1) && (
        new Date(slice[0].fecha).toDateString() !== new Date(slice[slice.length - 1].fecha).toDateString()
      );
      const labels = slice.map(p => multiDia ? _fmtFechaHoraCol(p.fecha) : fmtHora(p.fecha));
      const vals = slice.map(p => usarMag ? p.convertido_num : p.voltaje_v);
      const magNom = (histPasData && histPasData.magnitud) || (esBinHist ? 'Estado lógico' : 'Magnitud física');
      const uniNom = (histPasData && histPasData.unidad_salida) || '';
      const etiq = modoFlancosH ? `${magNom} (0 / 1 · Flancos)` : (usarMag ? `${magNom} (${uniNom})` : 'Voltaje ADC (V)');

      const dsH = chartHistPas.data.datasets[0];
      chartHistPas.data.labels = labels;
      dsH.label = etiq;
      dsH.data = vals;

      if (modoFlancosH) {
        dsH.stepped = 'before';
        dsH.tension = 0;
        dsH.borderColor = '#10b981';
        dsH.backgroundColor = 'rgba(16,185,129,0.16)';
        dsH.pointRadius = vals.map((v, idx) => (idx > 0 && v !== vals[idx - 1]) ? 4.5 : 1.5);
        chartHistPas.options.scales.y.min = -0.15;
        chartHistPas.options.scales.y.max = 1.25;
        chartHistPas.options.scales.y.ticks.stepSize = 1;
        chartHistPas.options.scales.y.ticks.callback = function (v) {
          if (v === 1) return '1 (Alto)';
          if (v === 0) return '0 (Bajo)';
          return '';
        };
      } else {
        dsH.stepped = false;
        dsH.tension = 0.2;
        dsH.pointRadius = 2;
        dsH.borderColor = usarMag ? '#22d3ee' : '#a78bfa';
        dsH.backgroundColor = usarMag ? 'rgba(34,211,238,0.14)' : 'rgba(167,139,250,0.14)';
        delete chartHistPas.options.scales.y.min;
        delete chartHistPas.options.scales.y.max;
        delete chartHistPas.options.scales.y.ticks.stepSize;
        chartHistPas.options.scales.y.ticks.callback = function (v) { return v; };
      }

      chartHistPas.options.scales.y.title.text = etiq;
      chartHistPas.options.scales.x.title.text = multiDia ? 'Fecha y Hora (AM / PM)' : 'Hora (AM / PM)';
      chartHistPas.update();

      if (badgeZ) {
        badgeZ.textContent = (s === 0 && e === total)
          ? `Vista completa (${total} pts)`
          : `Zoom: pts ${s + 1}–${e} de ${total}`;
      }
    }

    window.histPasRango = function (r) {
      histPasRangoActual = r;
      document.querySelectorAll('.hist-rango-btn').forEach(b => {
        b.classList.toggle('active', b.getAttribute('data-rango') === r);
      });
      const d1 = document.getElementById('histPasDesde');
      const d2 = document.getElementById('histPasHasta');
      if (d1) d1.value = '';
      if (d2) d2.value = '';
      window.histPasCargar();
    };

    window.histPasAplicarFechas = function () {
      histPasRangoActual = '';
      document.querySelectorAll('.hist-rango-btn').forEach(b => b.classList.remove('active'));
      window.histPasCargar();
    };

    window.histPasCargar = async function () {
      _poblarSensoresHistPas();
      const sel = document.getElementById('histPasSensorSelect');
      const sid = sel ? sel.value : '';
      const resEl = document.getElementById('histPasResumen');
      if (!sid) {
        histPasData = null;
        histPasFiltrados = [];
        if (resEl) resEl.textContent = 'No hay sensores registrados para consultar.';
        _pintarHistPas();
        return;
      }
      const params = new URLSearchParams();
      const desde = (document.getElementById('histPasDesde') || {}).value || '';
      const hasta = (document.getElementById('histPasHasta') || {}).value || '';
      if (desde) params.set('desde', desde);
      if (hasta) params.set('hasta', hasta);
      if (!desde && !hasta && histPasRangoActual) params.set('rango', histPasRangoActual);

      if (resEl) resEl.textContent = 'Cargando historial de sesiones...';
      try {
        const resp = await fetch(`/api/dashboard/sensor/${encodeURIComponent(sid)}/historial?${params.toString()}`, { cache: 'no-store' });
        const d = await resp.json();
        histPasData = d;
        const sesSel = document.getElementById('histPasSesionSelect');
        if (sesSel) {
          const sesiones = d.sesiones || [];
          let opts = `<option value="todas">Todas las sesiones (${sesiones.length})</option>`;
          for (const s of sesiones) {
            opts += `<option value="${s.sesion_id}">Sesión #${s.sesion_id} · ${_fmtFechaHoraCol(s.inicio)} (${s.muestras} pts · ${_fmtDur(s.duracion_seg)})</option>`;
          }
          sesSel.innerHTML = opts;
        }
        const bMagH = document.getElementById('btnHistPasMag');
        const bVoltH = document.getElementById('btnHistPasVolt');
        if (bMagH) {
          const disp = !!d.conversion_disponible;
          bMagH.disabled = !disp;
          bMagH.style.opacity = disp ? '1' : '0.45';
          bMagH.title = disp ? ('Ver ' + (d.magnitud || 'Magnitud física')) : 'Este sensor no tiene curva de conversión configurada';
          if (!disp && histPasSerie === 'magnitud') {
            histPasSerie = 'voltaje';
            bMagH.classList.remove('active');
            if (bVoltH) bVoltH.classList.add('active');
          } else if (disp) {
            histPasSerie = 'magnitud';
            bMagH.classList.add('active');
            if (bVoltH) bVoltH.classList.remove('active');
          }
        }
        if (d && d.conversion_disponible) { histPasSerie = 'magnitud'; const bM = document.getElementById('btnHistPasMag'); const bV = document.getElementById('btnHistPasVolt'); if (bM) bM.classList.add('active'); if (bV) bV.classList.remove('active'); }
        window.histPasAplicarSesion();
      } catch (err) {
        if (resEl) resEl.textContent = 'Error consultando el historial del sensor.';
      }
    };

    window.histPasAplicarSesion = function () {
      const pts = (histPasData && histPasData.puntos) ? histPasData.puntos : [];
      const sesVal = (document.getElementById('histPasSesionSelect') || {}).value || 'todas';
      histPasFiltrados = (sesVal === 'todas')
        ? pts
        : pts.filter(p => String(p.sesion_id) === String(sesVal));
      histPasStart = 0;
      histPasEnd = histPasFiltrados.length;
      const resEl = document.getElementById('histPasResumen');
      if (resEl && histPasData) {
        const nSes = (histPasData.sesiones || []).length;
        resEl.textContent = `${histPasData.referencia || histPasData.sensor_id} · ${histPasFiltrados.length} muestras mostradas · ${nSes} sesiones detectadas` + (histPasData.recortado ? ' (últimas 3500 muestras)' : '');
      }
      _pintarHistPas();
    };

    window.histPasCambiarSerie = function (nueva) {
      histPasSerie = nueva;
      const bM = document.getElementById('btnHistPasMag');
      const bV = document.getElementById('btnHistPasVolt');
      if (bM) bM.classList.toggle('active', nueva === 'magnitud');
      if (bV) bV.classList.toggle('active', nueva === 'voltaje');
      _pintarHistPas();
    };

    window.histPasZoom = function (dir) {
      const total = histPasFiltrados.length;
      if (total < 4) return;
      const cur = Math.max(4, histPasEnd - histPasStart);
      const mid = (histPasStart + histPasEnd) / 2;
      let next = Math.round(cur * (dir > 0 ? 0.65 : 1.55));
      if (next >= total) {
        histPasStart = 0; histPasEnd = total;
      } else {
        next = Math.max(4, next);
        histPasStart = Math.max(0, Math.round(mid - next / 2));
        histPasEnd = Math.min(total, histPasStart + next);
        if (histPasEnd - histPasStart < next) histPasStart = Math.max(0, histPasEnd - next);
      }
      _pintarHistPas();
    };

    window.histPasPan = function (dir) {
      const total = histPasFiltrados.length;
      const span = histPasEnd - histPasStart;
      if (span >= total) return;
      const step = Math.max(1, Math.round(span * 0.3)) * (dir > 0 ? 1 : -1);
      let ns = histPasStart + step;
      let ne = histPasEnd + step;
      if (ns < 0) { ns = 0; ne = span; }
      if (ne > total) { ne = total; ns = Math.max(0, total - span); }
      histPasStart = ns; histPasEnd = ne;
      _pintarHistPas();
    };

    window.histPasResetZoom = function () {
      histPasStart = 0;
      histPasEnd = histPasFiltrados.length;
      _pintarHistPas();
    };

    window.histPasExportarCSV = function () {
      if (!histPasFiltrados.length) return;
      const slice = histPasFiltrados.slice(histPasStart, histPasEnd || histPasFiltrados.length);
      const rows = ['fecha,sesion_id,voltaje_v,voltaje_mv,valor_convertido,texto_convertido'];
      for (const p of slice) {
        rows.push([
          `"${String(p.fecha || '').replace(/"/g, '""')}"`,
          p.sesion_id || '',
          p.voltaje_v ?? '',
          p.voltaje_mv ?? '',
          p.convertido_num ?? '',
          `"${String(p.convertido_texto || '').replace(/"/g, '""')}"`
        ].join(','));
      }
      const blob = new Blob([rows.join(String.fromCharCode(10))], { type: 'text/csv;charset=utf-8;' });
      const a = document.createElement('a');
      const sid = (histPasData && histPasData.sensor_id) || 'sensor';
      a.href = URL.createObjectURL(blob);
      a.download = `historial_${sid}_${Date.now()}.csv`;
      a.click();
      setTimeout(() => URL.revokeObjectURL(a.href), 1500);
    };

    const detEl = document.getElementById('secHistorialPasado');
    if (detEl) {
      detEl.addEventListener('toggle', function () {
        const badgeEst = document.getElementById('badgeHistPasadoEstado');
        if (detEl.open) {
          if (badgeEst) badgeEst.textContent = 'Abierto';
          _poblarSensoresHistPas();
          if (!histPasCargadoUnaVez) {
            histPasCargadoUnaVez = true;
            window.histPasCargar();
          } else {
            _pintarHistPas();
          }
        } else {
          if (badgeEst) badgeEst.textContent = 'Clic para desplegar';
        }
      });
    }

    setInterval(function () {
      _poblarSensoresHistPas();
      _inyectarControlModoUmbral();
    }, 3000);
  })();

</script>
  <div id="lightboxFoto" onclick="cerrarLightbox()"><img id="lightboxImg" alt="Imagen completa del sensor" /></div>

  <div id="mayrinToastContainer" class="mayrin-toast-container" aria-live="polite"></div>
</body>
</html>
"""
