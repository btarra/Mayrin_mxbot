import math
import os
from pathlib import Path

from dotenv import load_dotenv


# --------------------------------------------------
# RUTAS DEL PROYECTO Y VARIABLES DE ENTORNO
# --------------------------------------------------

BASE_DIR = Path(__file__).resolve().parent

# No sobrescribir variables ya definidas en el entorno del sistema.
load_dotenv(BASE_DIR / ".env", override=False)

# [OPCIONAL] En caso de que se use más de un agente simultáneamente,
# cambiar el sufijo por otro número, ejemplo "/1", "/2" o "/3" según corresponda
# (debe coincidir exactamente con el sufijo configurado en el firmware .ino).
# Si solo se usa un agente, dejar vacío ("") para usar los tópicos base sin sufijo.
# También puede definirse mediante la variable MQTT_SUFIJO_INSTANCIA en el archivo .env.
SUFIJO_INSTANCIA = ""  # Se controla desde MQTT_SUFIJO_INSTANCIA en .env

# Alias genéricos de canal centralizados para evitar duplicación entre managers.
ALIASES_CANAL_GENERICOS = (
    "entrada_analogica_gpio36",
    "heltec_gpio36_adc",
    "gpio36",
    "adc_gpio36",
    "entrada_adc",
    "canal_adc",
    "canal_analogico",
)


# --------------------------------------------------
# FUNCIONES AUXILIARES
# --------------------------------------------------

def _normalizar_sufijo_instancia(sufijo):
    """Normaliza un sufijo opcional de instancia al formato '/<sufijo>' o ''."""
    if sufijo is None:
        return ""

    texto = str(sufijo).strip().strip("/")
    if not texto:
        return ""

    return f"/{texto}"


def _aplicar_sufijo_topico(topico, sufijo):
    """Aplica el sufijo de instancia a un tópico si aún no termina con él."""
    base = str(topico or "").strip().rstrip("/")
    sufijo_norm = _normalizar_sufijo_instancia(sufijo)
    if not base or not sufijo_norm:
        return base
    if base.endswith(sufijo_norm):
        return base
    return f"{base}{sufijo_norm}"


def obtener_variable(nombre, defecto=None):
    """
    Obtiene una variable de entorno y elimina espacios externos.

    Las variables vacías se consideran no configuradas para evitar que una
    cadena vacía o formada solo por espacios oculte un valor predeterminado.
    """
    valor = os.getenv(nombre)

    if valor is None:
        return defecto

    valor = valor.strip()

    return valor if valor else defecto


def obtener_booleano(nombre, defecto=False):
    valor = obtener_variable(nombre)

    if valor is None:
        return defecto

    valor = valor.lower()

    if valor in ("true", "1", "yes", "y", "si", "sí", "on"):
        return True

    if valor in ("false", "0", "no", "n", "off"):
        return False

    raise ValueError(
        f"La variable {nombre} debe ser un booleano válido."
    )


def obtener_entero(nombre, defecto):
    valor = obtener_variable(nombre)

    if valor is None:
        return defecto

    try:
        return int(valor)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"La variable {nombre} debe ser un número entero."
        ) from exc


def obtener_decimal(nombre, defecto):
    valor = obtener_variable(nombre)

    if valor is None:
        return defecto

    try:
        numero = float(valor)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"La variable {nombre} debe ser un número decimal."
        ) from exc

    if not math.isfinite(numero):
        raise ValueError(
            f"La variable {nombre} debe ser un número decimal finito."
        )

    return numero


def _validar_entero_positivo(valor, nombre, minimo=1):
    if isinstance(valor, bool) or not isinstance(valor, int) or valor < minimo:
        raise ValueError(
            f"{nombre} debe ser un número entero mayor o igual que {minimo}."
        )


def _validar_texto(valor, nombre):
    if not isinstance(valor, str) or not valor.strip():
        raise ValueError(
            f"{nombre} debe contener un valor de texto no vacío."
        )


# --------------------------------------------------
# VALIDAR CONFIGURACIÓN
# --------------------------------------------------

def validar_configuracion(config):
    """
    Valida la configuración ya normalizada que consumirán los managers.
    Lanza ValueError cuando existe una configuración incoherente.
    """
    if not isinstance(config, dict):
        raise ValueError("La configuración debe ser un diccionario.")

    secciones = (
        "app",
        "telegram",
        "mqtt",
        "ia",
        "memoria",
        "sensores",
        "datasheets",
        "seguridad",
        "dispositivos",
        "logs",
        "api"
    )

    for seccion in secciones:
        if not isinstance(config.get(seccion), dict):
            raise ValueError(
                f"La sección '{seccion}' falta o no es un diccionario."
            )

    # TELEGRAM
    telegram = config["telegram"]

    if telegram["habilitado"]:
        _validar_texto(
            telegram["token"],
            "TELEGRAM_TOKEN"
        )

    _validar_entero_positivo(
        telegram["timeout"],
        "TELEGRAM_TIMEOUT"
    )

    # MQTT
    mqtt = config["mqtt"]

    if mqtt["habilitado"]:
        _validar_texto(mqtt["host"], "MQTT_HOST")
        _validar_texto(mqtt["topico"], "MQTT_TOPIC")

    if isinstance(mqtt["qos"], bool) or mqtt["qos"] not in (0, 1, 2):
        raise ValueError("MQTT_QOS debe ser 0, 1 o 2.")

    if (
        isinstance(mqtt["puerto"], bool)
        or not isinstance(mqtt["puerto"], int)
        or not 1 <= mqtt["puerto"] <= 65535
    ):
        raise ValueError(
            "MQTT_PORT debe ser un entero entre 1 y 65535."
        )

    if not isinstance(mqtt["tls"], bool):
        raise ValueError("MQTT_TLS debe ser un booleano.")

    _validar_texto(mqtt["client_id"], "MQTT_CLIENT_ID")

    sufijo_instancia = mqtt.get("sufijo_instancia")
    if sufijo_instancia is not None:
        if not isinstance(sufijo_instancia, str) or any(
            c in sufijo_instancia for c in ("+", "#", "\x00")
        ):
            raise ValueError(
                "MQTT_SUFIJO_INSTANCIA no puede contener comodines (+, #) ni caracteres nulos."
            )

    topicos = mqtt.get("topicos")
    if not isinstance(topicos, dict):
        raise ValueError("MQTT_TOPICS debe ser una configuración válida.")

    for nombre, topico in topicos.items():
        _validar_texto(topico, f"MQTT_TOPIC_{nombre.upper()}")
        if "+" in topico or "#" in topico or "\x00" in topico:
            raise ValueError(
                f"MQTT_TOPIC_{nombre.upper()} no puede contener comodines (+, #) ni caracteres nulos."
            )

    # INTELIGENCIA ARTIFICIAL
    ia = config["ia"]
    gemini = ia.get("gemini")

    if not isinstance(gemini, dict):
        raise ValueError("Falta la configuración de Gemini.")

    _validar_texto(
        gemini.get("api_key"),
        "GEMINI_API_KEY"
    )
    _validar_texto(
        gemini.get("modelo"),
        "GEMINI_MODEL"
    )

    temperatura = ia["temperatura"]
    if (
        isinstance(temperatura, bool)
        or not isinstance(temperatura, (int, float))
        or not math.isfinite(temperatura)
        or not 0 <= temperatura <= 2
    ):
        raise ValueError(
            "AI_TEMPERATURE debe ser un número finito entre 0 y 2."
        )

    # MEMORIA
    _validar_entero_positivo(
        config["memoria"]["historial_maximo"],
        "HISTORY_MAX_MESSAGES"
    )
    _validar_texto(
        config["memoria"]["archivo"],
        "MEMORY_DB_FILE"
    )

    # SENSORES
    sensores = config["sensores"]

    _validar_texto(sensores["archivo"], "SENSOR_DB_FILE")
    _validar_texto(sensores["archivo_fichas"], "SENSOR_FICHAS_FILE")
    _validar_texto(
        sensores["archivo_identificaciones"],
        "SENSOR_IDENTIFICACIONES_FILE"
    )
    _validar_texto(
        sensores["directorio_evidencias"],
        "SENSOR_EVIDENCIAS_DIR"
    )
    _validar_entero_positivo(
        sensores["tamano_maximo_adjunto_mb"],
        "SENSOR_MAX_ATTACHMENT_MB"
    )
    _validar_texto(
        sensores["canal_defecto"],
        "DEFAULT_CHANNEL_ID"
    )

    aliases_canal = sensores.get("aliases_canal_genericos")
    if (
        not isinstance(aliases_canal, (list, tuple))
        or not aliases_canal
        or not all(isinstance(a, str) and a.strip() for a in aliases_canal)
    ):
        raise ValueError(
            "aliases_canal_genericos debe ser una colección no vacía de textos."
        )

    _validar_entero_positivo(
        sensores["max_lecturas_historial"],
        "SENSOR_MAX_LECTURAS"
    )
    _validar_entero_positivo(
        sensores["max_lecturas_sin_asignar"],
        "SENSOR_MAX_LECTURAS_SIN_ASIGNAR"
    )

    # DATASHEETS
    datasheets = config["datasheets"]

    _validar_texto(datasheets["directorio"], "DATASHEETS_DIR")
    _validar_texto(
        datasheets["directorio_perfiles"],
        "DATASHEETS_PROFILES_DIR"
    )

    if datasheets["habilitado"]:
        _validar_entero_positivo(
            datasheets["timeout"],
            "DATASHEETS_TIMEOUT"
        )
        _validar_entero_positivo(
            datasheets["tamano_maximo_mb"],
            "DATASHEETS_MAX_SIZE_MB"
        )

    # SEGURIDAD
    seguridad = config["seguridad"]

    _validar_texto(seguridad["admin_id"], "ADMIN_ID")

    clave = seguridad["secret_key"]
    if not isinstance(clave, str) or len(clave) < 32:
        raise ValueError(
            "MAYRIN_SECRET_KEY debe tener al menos 32 caracteres."
        )

    # DISPOSITIVOS FÍSICOS
    dispositivos = config["dispositivos"]

    _validar_texto(dispositivos["device_id"], "DEVICE_ID")

    if len(dispositivos["device_id"]) > 128:
        raise ValueError(
            "DEVICE_ID supera la longitud permitida (128 caracteres)."
        )

    if dispositivos["habilitado"]:
        token = dispositivos["token"]
        if not isinstance(token, str) or len(token) < 32:
            raise ValueError(
                "DEVICE_TOKEN debe tener al menos 32 caracteres."
            )

    # API
    api = config["api"]

    _validar_texto(api["host"], "API_HOST")

    if (
        isinstance(api["puerto"], bool)
        or not isinstance(api["puerto"], int)
        or not 1 <= api["puerto"] <= 65535
    ):
        raise ValueError(
            "API_PORT debe ser un entero entre 1 y 65535."
        )

    # LOGGING
    _validar_texto(config["logs"]["nivel"], "LOG_LEVEL")
    _validar_texto(config["logs"]["archivo"], "LOG_FILE")

    return True


# --------------------------------------------------
# CARGAR CONFIGURACIÓN
# --------------------------------------------------

def cargar_configuracion():
    # Se calcula una sola vez para que MQTT y el catálogo de dispositivos
    # utilicen exactamente el mismo identificador.
    device_id = obtener_variable(
        "DEVICE_ID",
        obtener_variable(
            "DISPOSITIVO_ID",
            "mayrin_heltec_01"
        )
    )

    # Sufijo opcional para aislar múltiples agentes simultáneos.
    sufijo_instancia = _normalizar_sufijo_instancia(
        obtener_variable("MQTT_SUFIJO_INSTANCIA", SUFIJO_INSTANCIA)
    )

    config = {
        "app": {
            "entorno": obtener_variable(
                "APP_ENV",
                "development"
            )
        },

        "telegram": {
            "habilitado": obtener_booleano(
                "TELEGRAM_ENABLED",
                True
            ),
            "token": obtener_variable("TELEGRAM_TOKEN"),
            "timeout": obtener_entero("TELEGRAM_TIMEOUT", 30)
        },

        "mqtt": {
            "habilitado": obtener_booleano(
                "MQTT_ENABLED",
                True
            ),
            "host": obtener_variable("MQTT_HOST"),
            "puerto": obtener_entero("MQTT_PORT", 8883),
            "usuario": obtener_variable("MQTT_USERNAME"),
            "contrasena": obtener_variable("MQTT_PASSWORD"),
            "tls": obtener_booleano("MQTT_TLS", True),
            "client_id": obtener_variable(
                "MQTT_CLIENT_ID",
                "mayrin_server"
            ),
            "device_id": device_id,
            "dispositivo_id": device_id,
            "sufijo_instancia": sufijo_instancia or None,
            "topico": obtener_variable(
                "MQTT_TOPIC",
                "mayrin/sensores/#"
            ),
            "qos": obtener_entero("MQTT_QOS", 1),

            "topicos": {
                "telemetria": _aplicar_sufijo_topico(
                    obtener_variable(
                        "MQTT_TOPIC_TELEMETRIA",
                        "mayrin/sensores/heltec/analogicas"
                    ),
                    sufijo_instancia,
                ),
                "estado_sensor": _aplicar_sufijo_topico(
                    obtener_variable(
                        "MQTT_TOPIC_ESTADO_SENSOR",
                        "mayrin/sensores/heltec/estado"
                    ),
                    sufijo_instancia,
                ),
                "eventos_sensor": _aplicar_sufijo_topico(
                    obtener_variable(
                        "MQTT_TOPIC_EVENTOS_SENSOR",
                        "mayrin/sensores/heltec/eventos"
                    ),
                    sufijo_instancia,
                ),
                "estado_dispositivo": _aplicar_sufijo_topico(
                    obtener_variable(
                        "MQTT_TOPIC_ESTADO_DISPOSITIVO",
                        "mayrin/dispositivos/heltec/estado"
                    ),
                    sufijo_instancia,
                ),
                "oled_entrada": _aplicar_sufijo_topico(
                    obtener_variable(
                        "MQTT_TOPIC_OLED_ENTRADA",
                        "mayrin/heltec/telegram/entrada"
                    ),
                    sufijo_instancia,
                ),
                "oled_respuesta": _aplicar_sufijo_topico(
                    obtener_variable(
                        "MQTT_TOPIC_OLED_RESPUESTA",
                        "mayrin/heltec/ia/respuesta"
                    ),
                    sufijo_instancia,
                ),
            }
        },

        "ia": {
            "temperatura": obtener_decimal(
                "AI_TEMPERATURE",
                0.7
            ),
            "gemini": {
                "api_key": obtener_variable("GEMINI_API_KEY"),
                "modelo": obtener_variable(
                    "GEMINI_MODEL",
                    "gemini-3.8-flash"
                )
            }
        },

        "memoria": {
            "archivo": obtener_variable(
                "MEMORY_DB_FILE",
                "memoria_mayrin.json"
            ),
            "historial_maximo": obtener_entero(
                "HISTORY_MAX_MESSAGES",
                6
            )
        },

        "sensores": {
            "archivo": obtener_variable(
                "SENSOR_DB_FILE",
                "sensores_db.json"
            ),
            "archivo_fichas": obtener_variable(
                "SENSOR_FICHAS_FILE",
                "fichas_sensores.json"
            ),
            "archivo_identificaciones": obtener_variable(
                "SENSOR_IDENTIFICACIONES_FILE",
                "identificaciones_sensores.json"
            ),
            "directorio_evidencias": obtener_variable(
                "SENSOR_EVIDENCIAS_DIR",
                str(BASE_DIR / "evidencias_sensores")
            ),
            "tamano_maximo_adjunto_mb": obtener_entero(
                "SENSOR_MAX_ATTACHMENT_MB",
                15
            ),
            "canal_defecto": obtener_variable(
                "DEFAULT_CHANNEL_ID",
                "heltec_gpio36_adc"
            ),
            "aliases_canal_genericos": ALIASES_CANAL_GENERICOS,
            "max_lecturas_historial": obtener_entero(
                "SENSOR_MAX_LECTURAS",
                2000
            ),
            "max_lecturas_sin_asignar": obtener_entero(
                "SENSOR_MAX_LECTURAS_SIN_ASIGNAR",
                500
            )
        },

        "datasheets": {
            "habilitado": obtener_booleano(
                "DATASHEETS_ENABLED",
                True
            ),
            "directorio": str(BASE_DIR / "datasheets"),
            "directorio_perfiles": str(
                BASE_DIR / "datasheets" / "perfiles"
            ),
            "timeout": obtener_entero(
                "DATASHEETS_TIMEOUT",
                30
            ),
            "tamano_maximo_mb": obtener_entero(
                "DATASHEETS_MAX_SIZE_MB",
                25
            )
        },

        "seguridad": {
            "admin_id": obtener_variable("ADMIN_ID"),
            "secret_key": obtener_variable("MAYRIN_SECRET_KEY")
        },

        "dispositivos": {
            "habilitado": obtener_booleano(
                "DEVICES_ENABLED",
                False
            ),
            "device_id": device_id,
            "token": obtener_variable("DEVICE_TOKEN")
        },

        "logs": {
            "nivel": obtener_variable("LOG_LEVEL", "INFO").upper(),
            "archivo": str(BASE_DIR / "logs" / "mayrin.log")
        },

        "api": {
            "host": obtener_variable("API_HOST", "0.0.0.0"),
            "puerto": obtener_entero("API_PORT", 8000)
        }
    }

    validar_configuracion(config)
    return config
