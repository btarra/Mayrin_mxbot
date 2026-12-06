import importlib
import re
from pathlib import Path


def cargar_env(ruta: Path) -> dict[str, str]:
    datos: dict[str, str] = {}
    for linea in ruta.read_text(encoding="utf-8", errors="ignore").splitlines():
        limpia = linea.strip()
        if not limpia or limpia.startswith("#") or "=" not in limpia:
            continue
        clave, valor = limpia.split("=", 1)
        datos[clave.strip()] = valor.strip().strip('"').strip("'")
    return datos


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


def main() -> int:
    errores: list[str] = []
    avisos: list[str] = []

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
        if (
            not val
            or val.startswith("PONER_AQUI_")
            or "ejemploDeToken" in val
            or "EjemploFicticio" in val
        ):
            errores.append(f"{var}: falta configurar o sigue con marcador/ejemplo.")

    token_tg = env.get("TELEGRAM_TOKEN", "")
    if token_tg and not token_tg.startswith("PONER_AQUI_"):
        if not re.fullmatch(r"\d{6,12}:[A-Za-z0-9_-]{20,}", token_tg):
            avisos.append(
                "TELEGRAM_TOKEN: el formato no parece un token estandar de @BotFather."
            )

    gemini_key = env.get("GEMINI_API_KEY", "")
    if (
        gemini_key
        and not gemini_key.startswith("PONER_AQUI_")
        and not gemini_key.startswith("AIza")
    ):
        avisos.append(
            "GEMINI_API_KEY: no comienza con 'AIza'; verifica que sea una clave valida de Google AI Studio."
        )

    admin_id = env.get("ADMIN_ID", "")
    if (
        admin_id
        and not admin_id.startswith("PONER_AQUI_")
        and not re.fullmatch(r"\d+", admin_id)
    ):
        errores.append("ADMIN_ID: debe ser un numero entero (sin '@' ni letras).")

    secret_key = env.get("MAYRIN_SECRET_KEY", "")
    if (
        secret_key
        and not secret_key.startswith("PONER_AQUI_")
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
        if not device_token or device_token.startswith("PONER_AQUI_"):
            errores.append(
                "DEVICE_TOKEN: obligatorio cuando DEVICES_ENABLED esta activo."
            )
        elif len(device_token) < 32:
            errores.append(
                f"DEVICE_TOKEN: tiene {len(device_token)} caracteres; se requieren minimo 32."
            )

    for av in avisos:
        print(f"[AVISO] {av}")

    if errores:
        print("\nConfiguracion incompleta o con problemas. Revisa lo siguiente antes de iniciar Mayrin:")
        for err in errores:
            print(f"  - {err}")
        return 1

    print("[OK] Dependencias y configuracion .env listas para iniciar Mayrin.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
