import importlib
import re
from pathlib import Path


TOPICOS_MQTT_OBLIGATORIOS = [
    ("MQTT_TOPIC_TELEMETRIA", "telemetria"),
    ("MQTT_TOPIC_ESTADO_SENSOR", "estado_sensor"),
    ("MQTT_TOPIC_EVENTOS_SENSOR", "eventos_sensor"),
    ("MQTT_TOPIC_ESTADO_DISPOSITIVO", "estado_dispositivo"),
    ("MQTT_TOPIC_OLED_ENTRADA", "oled_entrada"),
    ("MQTT_TOPIC_OLED_RESPUESTA", "oled_respuesta"),
]


def cargar_env(ruta: Path) -> dict[str, str]:
    datos: dict[str, str] = {}
    for linea in ruta.read_text(encoding="utf-8", errors="ignore").splitlines():
        limpia = linea.strip()
        if not limpia or limpia.startswith("#") or "=" not in limpia:
            continue
        clave, valor = limpia.split("=", 1)
        datos[clave.strip()] = valor.strip().strip('"').strip("'")
    return datos


def normalizar_sufijo_instancia(valor: str) -> str:
    limpio = str(valor or "").strip().strip("/")
    if not limpio:
        return ""
    return f"/{limpio}"


def aplicar_sufijo_topico(topico: str, sufijo_normalizado: str) -> str:
    base = str(topico or "").strip().rstrip("/")
    if not base or not sufijo_normalizado:
        return base
    if base.endswith(sufijo_normalizado):
        return base
    return f"{base}{sufijo_normalizado}"


def contiene_marcador(valor: str) -> bool:
    texto = str(valor or "")
    mayus = texto.upper()
    return (
        mayus.startswith("PONER_AQUI_")
        or "COLOCAR_" in mayus
        or "ejemploDeToken" in texto
        or "EjemploFicticio" in texto
    )


def verificar_dependencias(errores: list[str]) -> None:
    paquetes = [
        ("google-genai", "google.genai"),
        ("python-telegram-bot", "telegram"),
        ("paho-mqtt", "paho.mqtt.client"),
        ("python-dotenv", "dotenv"),
        ("fastapi", "fastapi"),
        ("uvicorn", "uvicorn"),
        ("pypdf", "pypdf"),
        ("requests", "requests"),
    ]
    faltantes: list[str] = []
    for req_nombre, mod_nombre in paquetes:
        try:
            importlib.import_module(mod_nombre)
        except ImportError:
            faltantes.append(req_nombre)

    if faltantes:
        errores.append(
            "Dependencias faltantes (ejecuta 'pip install -r requirements.txt'): "
            + ", ".join(faltantes)
        )


def verificar_mqtt_y_topicos(
    env: dict[str, str],
    errores: list[str],
    avisos: list[str],
) -> tuple[bool, str, dict[str, str]]:
    mqtt_enabled = env.get("MQTT_ENABLED", "true").lower() in (
        "1",
        "true",
        "yes",
        "si",
        "on",
    )
    if not mqtt_enabled:
        avisos.append(
            "MQTT_ENABLED esta desactivado; se omite la validacion de topicos MQTT."
        )
        return False, "", {}

    sufijo_raw = env.get("MQTT_SUFIJO_INSTANCIA", "").strip()
    sufijo_norm = ""

    if sufijo_raw:
        if contiene_marcador(sufijo_raw):
            errores.append(
                "MQTT_SUFIJO_INSTANCIA: sigue con un marcador de ejemplo; "
                "dejalo vacio para un solo agente o asigna un sufijo real (ej. '/1' o 'nuevo')."
            )
        elif (
            any(c in sufijo_raw for c in ("+", "#", "\x00"))
            or "//" in sufijo_raw
            or re.search(r"\s", sufijo_raw)
        ):
            errores.append(
                "MQTT_SUFIJO_INSTANCIA: contiene caracteres no permitidos "
                "(no se permiten comodines '+', '#', barras dobles '//', espacios ni caracteres nulos)."
            )
        else:
            sufijo_norm = normalizar_sufijo_instancia(sufijo_raw)

    topicos_resueltos: dict[str, str] = {}
    topicos_vistos: dict[str, str] = {}

    for var_env, alias in TOPICOS_MQTT_OBLIGATORIOS:
        valor = env.get(var_env, "").strip()
        if not valor:
            errores.append(f"{var_env}: falta definir este topico en .env.")
            continue

        if contiene_marcador(valor):
            errores.append(f"{var_env}: sigue con un marcador de ejemplo ({valor}).")
            continue

        if any(c in valor for c in ("+", "#", "\x00")) or re.search(r"\s", valor):
            errores.append(
                f"{var_env}: topico invalido ('{valor}'); no puede contener "
                "comodines ('+', '#'), espacios ni caracteres nulos."
            )
            continue

        if valor.startswith("/") or "//" in valor:
            errores.append(
                f"{var_env}: formato de ruta invalido ('{valor}'); "
                "evita iniciar con '/' o usar barras dobles '//'."
            )
            continue

        topico_final = aplicar_sufijo_topico(valor, sufijo_norm)
        if topico_final in topicos_vistos:
            errores.append(
                f"{var_env}: el topico '{topico_final}' esta duplicado con "
                f"{topicos_vistos[topico_final]}."
            )
            continue

        topicos_vistos[topico_final] = var_env
        topicos_resueltos[alias] = topico_final

    return True, sufijo_norm, topicos_resueltos


def imprimir_resumen_mqtt(sufijo_norm: str, topicos_resueltos: dict[str, str]) -> None:
    print("\n--- Configuracion MQTT ---")
    if sufijo_norm:
        print(f"Modo de instancia : Multi-agente (sufijo '{sufijo_norm}')")
        print("Nota              : Usa este mismo sufijo en config.h de la ESP32 y")
        print("                    credenciales unicas por estacion.")
    else:
        print("Modo de instancia : Agente unico (MQTT_SUFIJO_INSTANCIA vacio)")
        print("Nota              : Vacio = 1 agente con topicos base. Si usas varios")
        print("                    agentes en el mismo broker, pon un sufijo (ej. /1 o")
        print("                    /nuevo) aqui y en config.h, con IDs/tokens propios.")

    if topicos_resueltos:
        print("\nTopicos activos (deben coincidir con config.h de la ESP32):")
        ancho = max(len(alias) for alias in topicos_resueltos)
        for alias, topico in topicos_resueltos.items():
            print(f"  {alias:<{ancho}} -> {topico}")


def imprimir_datos_futuros_procesos(
    env: dict[str, str], sufijo_norm: str
) -> None:
    mqtt_host = env.get("MQTT_HOST", "broker.hivemq.com").strip() or "broker.hivemq.com"
    mqtt_port = env.get("MQTT_PORT", "8883").strip() or "8883"
    mqtt_client_id = env.get("MQTT_CLIENT_ID", "").strip()
    device_id = env.get("DEVICE_ID", "mayrin_heltec_01").strip() or "mayrin_heltec_01"
    default_channel = (
        env.get("DEFAULT_CHANNEL_ID", "heltec_gpio32_adc").strip()
        or "heltec_gpio32_adc"
    )
    sufijo_cpp = f'"{sufijo_norm}"' if sufijo_norm else '""'

    print("\n--- Datos para anotar (config.h / .ino y futuros procesos) ---")
    print("Deben COINCIDIR exactamente en config.h de la ESP32:")
    print(f"  SUFIJO_INSTANCIA  -> {sufijo_cpp}")
    print(f'  DEVICE_ID         -> "{device_id}"')
    print(f'  MQTT_HOST         -> "{mqtt_host}"')
    print(f"  MQTT_PORT         -> {mqtt_port}")

    print("\nReferencias importantes para futuras configuraciones:")
    if mqtt_client_id and not contiene_marcador(mqtt_client_id):
        print(
            f'  MQTT_CLIENT_ID    -> "{mqtt_client_id}" '
            "(solo Python; usa uno DISTINTO en config.h)"
        )
    else:
        print(
            "  MQTT_CLIENT_ID    -> (pendiente en .env; usa uno DISTINTO en config.h)"
        )
    print(
        f"  Canal esperado    -> {default_channel} "
        "(Heltec: heltec_gpio32_adc | DevKit V1: esp32_gpio32_adc)"
    )
    print(
        "  Solo en config.h  -> WIFI_SSID, WIFI_PASSWORD y MDNS_HOST "
        "(unico por placa en la misma red)"
    )
    print(
        "  Firmware 0.7.2    -> No requiere anotar ni configurar CORE_HOST, "
        "CORE_PORT ni DEVICE_TOKEN en la ESP32."
    )


def main() -> int:
    errores: list[str] = []
    avisos: list[str] = []

    print("=== Verificacion de entorno Mayrin ===")

    verificar_dependencias(errores)

    ruta_env = Path(".env")
    if not ruta_env.exists():
        print("\n[ERROR] No se encontro el archivo .env en la carpeta actual.")
        print("        Crea uno a partir de la plantilla y completa tus datos.")
        return 1

    env = cargar_env(ruta_env)

    obligatorios = [
        "TELEGRAM_TOKEN",
        "GEMINI_API_KEY",
        "ADMIN_ID",
        "MQTT_CLIENT_ID",
        "MAYRIN_SECRET_KEY",
    ]

    for var in obligatorios:
        val = env.get(var, "")
        if not val or contiene_marcador(val):
            errores.append(f"{var}: falta configurar o sigue con marcador/ejemplo.")

    token_tg = env.get("TELEGRAM_TOKEN", "")
    if token_tg and not contiene_marcador(token_tg):
        if not re.fullmatch(r"\d{6,12}:[A-Za-z0-9_-]{20,}", token_tg):
            avisos.append(
                "TELEGRAM_TOKEN: el formato no parece un token estandar de @BotFather "
                "(si confirmas que el token funciona, puedes omitir este aviso)."
            )

    gemini_key = env.get("GEMINI_API_KEY", "")
    if (
        gemini_key
        and not contiene_marcador(gemini_key)
        and not gemini_key.startswith(("AIza", "AQ."))
    ):
        avisos.append(
            "GEMINI_API_KEY: no comienza con 'AIza' ni con 'AQ.'; verifica que sea "
            "una clave valida de Google AI Studio (si es correcta y se trata de un "
            "falso aviso por cambio de formato, puedes omitirlo)."
        )

    admin_id = env.get("ADMIN_ID", "")
    if (
        admin_id
        and not contiene_marcador(admin_id)
        and not re.fullmatch(r"\d+", admin_id)
    ):
        errores.append("ADMIN_ID: debe ser un numero entero (sin '@' ni letras).")

    secret_key = env.get("MAYRIN_SECRET_KEY", "")
    if (
        secret_key
        and not contiene_marcador(secret_key)
        and len(secret_key) < 32
    ):
        errores.append(
            f"MAYRIN_SECRET_KEY: tiene {len(secret_key)} caracteres; se requieren minimo 32."
        )

    devices_enabled = env.get("DEVICES_ENABLED", "true").lower() in (
        "1",
        "true",
        "yes",
        "si",
        "on",
    )
    device_token = env.get("DEVICE_TOKEN", "")
    if devices_enabled:
        if not device_token or contiene_marcador(device_token):
            errores.append(
                "DEVICE_TOKEN: obligatorio cuando DEVICES_ENABLED esta activo."
            )
        elif len(device_token) < 32:
            errores.append(
                f"DEVICE_TOKEN: tiene {len(device_token)} caracteres; se requieren minimo 32."
            )

    mqtt_activo, sufijo_norm, topicos_resueltos = verificar_mqtt_y_topicos(
        env, errores, avisos
    )

    if avisos:
        print("\n--- Avisos (no bloquean el arranque; omitir si el dato es correcto) ---")
        for av in avisos:
            print(f"  [!] {av}")

    if errores:
        print("\n--- Pendientes por corregir en .env ---")
        for err in errores:
            print(f"  [X] {err}")
        if mqtt_activo and topicos_resueltos:
            imprimir_resumen_mqtt(sufijo_norm, topicos_resueltos)
            imprimir_datos_futuros_procesos(env, sufijo_norm)
        print("\n[FALLO] Completa los puntos marcados con [X] antes de iniciar Mayrin.")
        return 1

    if mqtt_activo:
        imprimir_resumen_mqtt(sufijo_norm, topicos_resueltos)
        imprimir_datos_futuros_procesos(env, sufijo_norm)

    print("\n[OK] Dependencias, topicos MQTT y configuracion .env listos para iniciar Mayrin.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
