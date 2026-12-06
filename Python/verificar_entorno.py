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
    # (nombre_en_requirements, nombre_modulo_python)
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
    info: list[str],
) -> dict[str, str]:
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
        return {}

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

    if sufijo_norm:
        info.append(
            f"MQTT_SUFIJO_INSTANCIA activo: '{sufijo_norm}'. "
            "Asegurate de configurar exactamente este mismo sufijo en el firmware (.ino) "
            "y usar MQTT_CLIENT_ID, DEVICE_ID y TELEGRAM_TOKEN unicos por estacion."
        )
    elif not any(e.startswith("MQTT_SUFIJO_INSTANCIA:") for e in errores):
        info.append(
            "MQTT_SUFIJO_INSTANCIA esta vacio: esta configuracion es correcta si "
            "usaras un UNICO agente Mayrin con los topicos base. "
            "Si vas a ejecutar VARIOS agentes simultaneamente en el mismo broker MQTT, "
            "asigna un sufijo en MQTT_SUFIJO_INSTANCIA (ej. '/1', '2' o 'nuevo'), "
            "coloca exactamente ese mismo sufijo en el firmware (.ino) y asigna "
            "MQTT_CLIENT_ID, DEVICE_ID y TELEGRAM_TOKEN distintos en cada instancia."
        )

    topicos_resueltos: dict[str, str] = {}
    topicos_vistos: dict[str, str] = {}

    for var_env, alias in TOPICOS_MQTT_OBLIGATORIOS:
        valor = env.get(var_env, "").strip()
        if not valor:
            errores.append(
                f"{var_env}: falta definir este topico en .env."
            )
            continue

        if contiene_marcador(valor):
            errores.append(
                f"{var_env}: sigue con un marcador de ejemplo ({valor})."
            )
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

    return topicos_resueltos


def main() -> int:
    errores: list[str] = []
    avisos: list[str] = []
    info: list[str] = []

    verificar_dependencias(errores)

    ruta_env = Path(".env")
    if not ruta_env.exists():
        print("[ERROR] No se encontro el archivo .env en la carpeta actual.")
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
                "TELEGRAM_TOKEN: el formato no parece un token estandar de @BotFather."
            )

    gemini_key = env.get("GEMINI_API_KEY", "")
    if (
        gemini_key
        and not contiene_marcador(gemini_key)
        and not gemini_key.startswith("AIza")
    ):
        avisos.append(
            "GEMINI_API_KEY: no comienza con 'AIza'; verifica que sea una clave valida de Google AI Studio."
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

    topicos_resueltos = verificar_mqtt_y_topicos(env, errores, avisos, info)

    for msg in info:
        print(f"[INFO] {msg}")

    if topicos_resueltos:
        print("[INFO] Topicos MQTT activos (deben coincidir con el firmware .ino):")
        for alias, topico in topicos_resueltos.items():
            print(f"       - {alias}: {topico}")

    for av in avisos:
        print(f"[AVISO] {av}")

    if errores:
        print(
            "\nConfiguracion incompleta o con problemas. Revisa lo siguiente antes de iniciar Mayrin:"
        )
        for err in errores:
            print(f"  - {err}")
        return 1

    print(
        "\n[OK] Dependencias, topicos MQTT y configuracion .env listos para iniciar Mayrin."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
