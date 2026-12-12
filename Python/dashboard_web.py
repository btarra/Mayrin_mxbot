import copy
import json
import logging
import math
import os
import socket
import threading
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, HTTPException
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

    @app.get("/api/dashboard/sensor/{sensor_id}/historial")
    async def historial_sensor_dashboard(sensor_id: str):
        puntos = []
        if sensor_manager is not None and callable(getattr(sensor_manager, "obtener_historial", None)):
            try:
                hist = sensor_manager.obtener_historial(sensor_id) or []
                for h in hist[-150:]:
                    if not isinstance(h, dict):
                        continue
                    v_v, v_mv = _normalizar_voltaje(h.get("valor"), h.get("unidad"))
                    puntos.append({
                        "fecha": str(h.get("fecha") or h.get("timestamp") or ""),
                        "raw": _a_float_seguro(h.get("valor")),
                        "unidad_raw": str(h.get("unidad") or ""),
                        "voltaje_v": v_v,
                        "voltaje_mv": v_mv,
                    })
            except Exception:
                logger.exception("Error consultando historial para %s", sensor_id)
        return JSONResponse({"sensor_id": sensor_id, "historial": puntos})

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

        candidatos = []

        def _agregar_candidato(val, uni, fecha_str, prioridad, origen, flag_vivo=False):
            if val is None:
                return
            v_v, _ = _normalizar_voltaje(val, uni)
            if v_v is None:
                return
            ts_dt = _parse_ts_utc(fecha_str)
            ts_ord = ts_dt.timestamp() if ts_dt is not None else 0.0
            candidatos.append((ts_ord, prioridad, val, str(uni or ""), str(fecha_str or ""), origen, bool(flag_vivo)))

        # Fuente 1: cache en vivo de TelegramManager (actualizada al instante por MQTT)
        _agregar_candidato(
            activo.get("ultima_lectura_raw"),
            activo.get("ultima_unidad_raw"),
            activo.get("ultima_lectura_fecha"),
            3,
            "telegram_activo",
            flag_vivo=True,
        )

        # Fuente 2: _obtener_lectura_actual_raw y telemetria pendiente reciente
        if telegram_manager is not None:
            try:
                if verificado and callable(getattr(telegram_manager, "_obtener_lectura_actual_raw", None)):
                    rv, ru, meta = telegram_manager._obtener_lectura_actual_raw(incluir_metadata=True)
                    _agregar_candidato(
                        rv,
                        ru,
                        (meta or {}).get("fecha"),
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
                            pend.get("fecha") or pend.get("timestamp"),
                            4,
                            "telemetria_pendiente_reciente",
                            flag_vivo=True,
                        )
            except Exception:
                pass

        # Fuente 3: SensorManager (ultima lectura del canal/sensor y pendientes sin asignar)
        if sensor_manager is not None:
            try:
                if dev_activo and ch_activo and callable(getattr(sensor_manager, "obtener_ultima_lectura_canal", None)):
                    reg = sensor_manager.obtener_ultima_lectura_canal(dev_activo, ch_activo)
                    if isinstance(reg, dict):
                        _agregar_candidato(
                            reg.get("valor"),
                            reg.get("unidad"),
                            reg.get("fecha") or reg.get("timestamp"),
                            1,
                            "sm_canal",
                        )
            except Exception:
                pass
            try:
                if callable(getattr(sensor_manager, "obtener_lecturas_sin_asignar", None)):
                    pends = sensor_manager.obtener_lecturas_sin_asignar(limite=15) or []
                    for p in pends:
                        if not isinstance(p, dict):
                            continue
                        p_dev = str(p.get("dispositivo_id") or p.get("device_id") or "").strip()
                        p_ch = str(p.get("canal_id") or p.get("channel_id") or "").strip()
                        if dev_activo and p_dev and p_dev != dev_activo:
                            continue
                        if ch_activo and p_ch and p_ch != ch_activo:
                            continue
                        _agregar_candidato(
                            p.get("valor"),
                            p.get("unidad"),
                            p.get("fecha") or p.get("timestamp"),
                            4,
                            "sm_pendiente",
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
            ahora_ts = datetime.now(timezone.utc).timestamp()
            en_vivo = bool(flag_v or (ts_ord > 0 and (ahora_ts - ts_ord) <= 120))

        voltaje_v, voltaje_mv = _normalizar_voltaje(raw_val, raw_uni)
        ref_activa_pre = str(activo.get("referencia") or "").strip()
        info_activa_pre = _resolver_info_tecnica(
            ref_txt=ref_activa_pre,
            sid_txt=sensor_id_activo,
            ficha_item=activo,
            perfil_item=activo.get("perfil_tecnico"),
            modelo_extra=activo.get("modelo_conversion"),
        )
        activo_conv = activo
        if not _modelo_tiene_datos(activo.get("modelo_conversion")) and _modelo_tiene_datos(info_activa_pre.get("modelo")):
            activo_conv = dict(activo)
            activo_conv["modelo_conversion"] = info_activa_pre["modelo"]
            if not activo_conv.get("unidad_salida") and info_activa_pre.get("unidad_salida"):
                activo_conv["unidad_salida"] = info_activa_pre["unidad_salida"]
            if not activo_conv.get("magnitud") and info_activa_pre.get("magnitud"):
                activo_conv["magnitud"] = info_activa_pre["magnitud"]
        conv_num, conv_texto, conv_ok = _obtener_modelo_y_conversion(activo_conv, raw_val, raw_uni)

        # Actualizar buffer en vivo para grafica fluida
        if voltaje_v is not None and (verificado or experimental or en_vivo or presencia_fisica):
            firma = f"{fecha_lectura}|{round(voltaje_v, 4)}|{conv_texto}"
            with buffer_lock:
                if firma != ultimo_punto_firma["firma"] or len(buffer_vivo) == 0:
                    ultimo_punto_firma["firma"] = firma
                    buffer_vivo.append({
                        "fecha": fecha_lectura or ahora_utc,
                        "voltaje_v": voltaje_v,
                        "voltaje_mv": voltaje_mv,
                        "convertido_num": conv_num,
                        "convertido_texto": conv_texto,
                    })

        # Combinar historial persistido del sensor activo con el buffer en vivo
        historial_activo = []
        if sensor_id_activo and sensor_manager is not None and callable(getattr(sensor_manager, "obtener_historial", None)):
            try:
                hist_raw = sensor_manager.obtener_historial(sensor_id_activo) or []
                for h in hist_raw[-120:]:
                    if not isinstance(h, dict):
                        continue
                    hv_v, hv_mv = _normalizar_voltaje(h.get("valor"), h.get("unidad"))
                    if hv_v is None:
                        continue
                    h_cnum, h_ctxt, _ = _obtener_modelo_y_conversion(activo_conv, h.get("valor"), h.get("unidad"))
                    historial_activo.append({
                        "fecha": str(h.get("fecha") or h.get("timestamp") or ""),
                        "voltaje_v": hv_v,
                        "voltaje_mv": hv_mv,
                        "convertido_num": h_cnum,
                        "convertido_texto": h_ctxt,
                    })
            except Exception:
                pass

        with buffer_lock:
            fechas_vistas = {p["fecha"] for p in historial_activo if p.get("fecha")}
            for bp in buffer_vivo:
                if not bp.get("fecha") or bp["fecha"] not in fechas_vistas:
                    historial_activo.append(copy.deepcopy(bp))

        # Ordenar cronologicamente y mostrar solo la jornada mas reciente en la grafica en vivo
        historial_activo.sort(
            key=lambda p: (_parse_ts_utc(p.get("fecha")).timestamp() if _parse_ts_utc(p.get("fecha")) else 0.0)
        )
        tz_col = timezone(timedelta(hours=-5))
        ult_dt = _parse_ts_utc(historial_activo[-1].get("fecha")) if historial_activo else None
        if ult_dt is not None:
            dia_reciente = ult_dt.astimezone(tz_col).date()
            solo_hoy = [
                p for p in historial_activo
                if (_parse_ts_utc(p.get("fecha")) is not None and _parse_ts_utc(p.get("fecha")).astimezone(tz_col).date() == dia_reciente)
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

        modo = "verificado" if verificado else ("experimental" if experimental else "en_espera")

        return JSONResponse({
            "timestamp_utc": ahora_utc,
            "dashboard_url": obtener_url_dashboard(config),
            "mqtt_conectado": mqtt_ok,
            "dispositivos": dispositivos,
            "canales": estados_canales,
            "sensor_activo": {
                "modo": modo,
                "verificado": verificado,
                "experimental": experimental,
                "conectado": bool(activo.get("conectado") or presencia_fisica),
                "presencia_fisica": presencia_fisica,
                "sensor_id": sensor_id_activo,
                "referencia": ref_activa or info_activa.get("referencia") or "Sin sensor confirmado",
                "magnitud": str(activo.get("magnitud") or info_activa["magnitud"] or "Magnitud no definida"),
                "unidad_salida": str(activo.get("unidad_salida") or info_activa["unidad_salida"] or ""),
                "pin": str(activo.get("canal_id") or activo.get("pin") or "GPIO32"),
                "formula_tipo": info_activa["formula_tipo"],
                "ecuacion": info_activa["ecuacion"],
                "rango_salida": info_activa["rango_salida"],
                "origen_lectura": origen_lectura,
                "valor_raw": _a_float_seguro(raw_val),
                "unidad_raw": raw_uni,
                "voltaje_v": voltaje_v,
                "voltaje_mv": voltaje_mv,
                "valor_convertido_num": conv_num,
                "valor_convertido_texto": conv_texto,
                "conversion_ok": conv_ok,
                "fecha_lectura": fecha_lectura,
                "foto_url": f"/api/dashboard/foto/{foto_activo_nombre}" if foto_activo_nombre else "",
                "historial": historial_activo,
            },
            "sensores_registrados": sensores_catalogo,
            "eventos": eventos,
        })

    logger.info("Dashboard web de Mayrin montado en /dashboard (API: /api/dashboard/estado)")


DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="es">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Mayrin — Dashboard de Instrumentación IoT</title>
  <script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.4/dist/chart.umd.min.js"></script>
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
    .grid-bot { display: grid; grid-template-columns: 1.5fr 1fr; gap: 16px; }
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
  </style>
</head>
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
        <h2>
          <span>Evolución temporal</span>
          <span class="tabs">
            <button id="btnSerieMag" class="active" onclick="cambiarSerie('magnitud')">Magnitud física</button>
            <button id="btnSerieVolt" onclick="cambiarSerie('voltaje')">Voltaje (V)</button>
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

    <section class="grid-bot">
      <div class="card">
        <h2>Sensores guardados en memoria <span id="countCatalogo" class="badge info">0</span></h2>
        <div class="catalog" id="catalogoSensores">
          <div class="empty">Cargando catálogo...</div>
        </div>
      </div>

      <div class="card">
        <h2>Eventos recientes (MQTT / Hardware)</h2>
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

    function renderGrafica(sa) {
      if (!chartVivo) return;
      const hist = sa.historial || [];
      const tieneNumConv = hist.some(p => p.convertido_num !== null && p.convertido_num !== undefined);
      const usarMag = (modoSerie === 'magnitud' && tieneNumConv);

      const labels = hist.map(p => fmtHora(p.fecha));
      const valores = hist.map(p => usarMag ? p.convertido_num : p.voltaje_v);
      const etiqueta = usarMag
        ? `${sa.magnitud || 'Magnitud'} (${sa.unidad_salida || ''})`
        : 'Voltaje ADC GPIO32 (V)';

      chartVivo.data.labels = labels;
      chartVivo.data.datasets[0].label = etiqueta;
      chartVivo.data.datasets[0].data = valores;
      chartVivo.data.datasets[0].borderColor = usarMag ? '#38bdf8' : '#a78bfa';
      chartVivo.data.datasets[0].backgroundColor = usarMag ? 'rgba(56,189,248,0.14)' : 'rgba(167,139,250,0.14)';
      chartVivo.options.scales.y.title.text = etiqueta;
      chartVivo.options.scales.x.title.text = 'Hora (AM / PM)';
      chartVivo.update();

      const validos = valores.filter(v => typeof v === 'number' && isFinite(v));
      if (validos.length) {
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
      const csv = filas.map(r => r.join(',')).join('\n');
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
    initChart();
    actualizar();
    programarRefresco();
  </script>
</body>
</html>
"""
