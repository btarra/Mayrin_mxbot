import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path


# Identificador para reconocer exclusivamente los handlers administrados
# por esta configuración, sin eliminar handlers instalados por otras librerías.
_MAYRIN_HANDLER_MARKER = "_mayrin_logging_handler"


def _obtener_nivel_logging(valor):
    """
    Convierte el nivel textual en una constante de logging.

    Se rechazan nombres desconocidos para evitar que un error tipográfico
    deje el sistema registrando con un nivel distinto al esperado.
    """
    if isinstance(valor, int) and not isinstance(valor, bool):
        if valor < 0:
            raise ValueError("El nivel de logging no puede ser negativo.")
        return valor

    if not isinstance(valor, str) or not valor.strip():
        raise ValueError("LOG_LEVEL debe contener un nivel válido.")

    nombre = valor.strip().upper()
    nivel = getattr(logging, nombre, None)

    if not isinstance(nivel, int):
        raise ValueError(
            "LOG_LEVEL no es válido. Utiliza DEBUG, INFO, WARNING, "
            "ERROR o CRITICAL."
        )

    return nivel


def _cerrar_handlers_anteriores(logger):
    """
    Retira únicamente los handlers creados por Mayrin.

    No modifica handlers que pertenezcan a pytest, servidores, librerías
    externas u otros componentes de la aplicación.
    """
    for manejador in logger.handlers[:]:
        if getattr(manejador, _MAYRIN_HANDLER_MARKER, False):
            logger.removeHandler(manejador)

            try:
                manejador.flush()
            finally:
                manejador.close()


def configurar_logging(config):
    if not isinstance(config, dict):
        raise ValueError("La configuración de Mayrin debe ser un diccionario.")

    configuracion = config.get("logs", {})
    if not isinstance(configuracion, dict):
        raise ValueError("La sección 'logs' debe ser un diccionario.")

    nivel = _obtener_nivel_logging(
        configuracion.get("nivel", "INFO")
    )

    ruta_configurada = configuracion.get(
        "archivo",
        "logs/mayrin.log"
    )

    if not isinstance(ruta_configurada, (str, Path)):
        raise ValueError("La ruta del archivo de logging no es válida.")

    if not str(ruta_configurada).strip():
        raise ValueError("La ruta del archivo de logging está vacía.")

    ruta = Path(ruta_configurada).expanduser()

    if not ruta.is_absolute():
        ruta = Path(__file__).resolve().parent / ruta

    max_bytes = configuracion.get(
        "max_bytes",
        5 * 1024 * 1024
    )
    backup_count = configuracion.get(
        "backup_count",
        5
    )

    if (
        isinstance(max_bytes, bool)
        or not isinstance(max_bytes, int)
        or max_bytes < 1
    ):
        raise ValueError("LOG_MAX_BYTES debe ser un entero mayor que cero.")

    if (
        isinstance(backup_count, bool)
        or not isinstance(backup_count, int)
        or backup_count < 0
    ):
        raise ValueError("LOG_BACKUP_COUNT debe ser un entero no negativo.")

    ruta.parent.mkdir(
        parents=True,
        exist_ok=True
    )

    formato = logging.Formatter(
        fmt=(
            "%(asctime)s | "
            "%(levelname)s | "
            "%(name)s | "
            "%(message)s"
        ),
        datefmt="%Y-%m-%d %H:%M:%S"
    )

    logger_raiz = logging.getLogger()
    logger_raiz.setLevel(nivel)

    # Reconfigurar sin acumular handlers propios y sin cerrar los ajenos.
    _cerrar_handlers_anteriores(logger_raiz)

    # REGISTRO EN CONSOLA
    consola = logging.StreamHandler()
    consola.setLevel(nivel)
    consola.setFormatter(formato)
    setattr(consola, _MAYRIN_HANDLER_MARKER, True)

    # REGISTRO EN ARCHIVO
    archivo = RotatingFileHandler(
        filename=ruta,
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
        delay=True
    )
    archivo.setLevel(nivel)
    archivo.setFormatter(formato)
    setattr(archivo, _MAYRIN_HANDLER_MARKER, True)

    logger_raiz.addHandler(consola)
    logger_raiz.addHandler(archivo)

    logger = logging.getLogger("Mayrin")
    logger.setLevel(nivel)

    logger.info(
        "Sistema de logging inicializado correctamente. Archivo: %s",
        ruta
    )

    return logger
