import copy
import json
import logging
import math
import os
import re
import tempfile
import threading
import time

from datetime import datetime
from pathlib import Path
from uuid import uuid4

from models import EstadoSensor


class SensorManager:

    MAX_HISTORIAL_LECTURAS = 500
    MAX_LECTURAS_CONTEXTO = 20

    CAMPOS_RESERVADOS = {
        "sensor_id",
        "tipo",
        "valor",
        "unidad",
        "fecha",
        "valido",
        "metadata",
        "topic",
        "identificacion_ia",
        "historial",
        "sensor_id_reportado",
        "dispositivo_id",
        "device_id",
        "dispositivo",
        "nodo",
        "canal_id",
        "channel_id",
        "canal",
        "lectura_id"
    }

    CAMPOS_ESTADISTICOS = (
        "valor",
        "valor_raw",
        "voltaje",
        "temperatura",
        "humedad",
        "presion",
        "luminosidad",
        "frecuencia"
    )

    CAMPOS_BOOLEANOS = {
        "sensor_presente",
        "senal_valida",
        "conectado"
    }

    IDENTIFICADORES_NO_FISICOS = {
        "entrada_adc",
        "canal_adc",
        "canal_analogico",
        "canal_activo",
        "entrada_analogica",
        "adc",
        "gpio",
    }

    def __init__(self, config):

        self.logger = logging.getLogger(
            "Mayrin.SensorManager"
        )

        configuracion = config.get("sensores", {})

        ruta = Path(
            configuracion.get(
                "archivo",
                "sensores_db.json"
            )
        )

        if not ruta.is_absolute():

            ruta = (
                Path(__file__).resolve().parent
                / ruta
            )

        self.archivo = ruta
        self.archivo_estados = self.archivo.with_name(
            f"{self.archivo.stem}_estados{self.archivo.suffix}"
        )
        self.archivo_lecturas_sin_asignar = self.archivo.with_name(
            f"{self.archivo.stem}_sin_asignar{self.archivo.suffix}"
        )

        self.lock = threading.RLock()
        self.sensores = {}
        self.telegram_manager = None
        self.identificador_sensores = None

        # Los estados de conexión se guardan aparte de las mediciones.
        # Así, una desconexión nunca se convierte en una lectura falsa.
        self.estados_sensores = {}
        self.estados_dispositivos = {}
        # Asociación explícita y persistente device_id + channel_id -> sensor_id.
        self.asociaciones_canales = {}
        self.eventos_recientes = []
        self.lecturas_sin_asignar = []
        self.MAX_EVENTOS_RECIENTES = 200

        max_hist = configuracion.get(
            "max_lecturas_historial",
            self.MAX_HISTORIAL_LECTURAS
        )
        if isinstance(max_hist, int) and not isinstance(max_hist, bool) and max_hist > 0:
            self.MAX_HISTORIAL_LECTURAS = max_hist

        max_sin_asignar = configuracion.get(
            "max_lecturas_sin_asignar",
            500
        )
        self.MAX_LECTURAS_SIN_ASIGNAR = (
            max_sin_asignar
            if isinstance(max_sin_asignar, int)
            and not isinstance(max_sin_asignar, bool)
            and max_sin_asignar > 0
            else 500
        )

        self.canal_defecto = str(
            configuracion.get("canal_defecto") or ""
        ).strip()

        aliases_cfg = configuracion.get("aliases_canal_genericos") or ()
        self.identificadores_no_fisicos = {
            str(alias).strip().lower()
            for alias in (*self.IDENTIFICADORES_NO_FISICOS, *aliases_cfg)
            if str(alias).strip()
        }
        if self.canal_defecto:
            self.identificadores_no_fisicos.add(self.canal_defecto.lower())

        self.archivo.parent.mkdir(
            parents=True,
            exist_ok=True
        )

        self._cargar_datos()
        self._cargar_estados()
        self._cargar_lecturas_sin_asignar()

        self.logger.info(
            "SensorManager iniciado correctamente. Sensores: %s",
            len(self.sensores)
        )

    # ==================================================
    # CONEXIÓN CON TELEGRAM Y CIERRE
    # ==================================================

    def conectar_telegram(self, telegram_manager):

        with self.lock:
            self.telegram_manager = telegram_manager

        self.logger.info(
            "TelegramManager vinculado a SensorManager."
        )

    def conectar_identificador_sensores(self, identificador_sensores):

        if identificador_sensores is None:
            raise ValueError(
                "Se necesita una instancia de IdentificadorSensores."
            )

        if not callable(
            getattr(identificador_sensores, "esta_confirmado", None)
        ):
            raise TypeError(
                "IdentificadorSensores debe implementar esta_confirmado()."
            )

        with self.lock:
            self.identificador_sensores = identificador_sensores

        self.logger.info(
            "IdentificadorSensores vinculado a SensorManager."
        )

    def _identidad_fisica_confirmada(self, sensor_id):

        if not sensor_id:
            return False

        with self.lock:
            identificador_sensores = self.identificador_sensores

        # Sin el gestor no se almacena ningún sensor como confirmado.
        if identificador_sensores is None:
            self.logger.warning(
                "Lectura no asignada: IdentificadorSensores no está conectado."
            )
            return False

        try:
            # La confirmación debe ser un booleano True explícito.
            # Valores truthy como 1, "sí" o "confirmado" no son evidencia
            # válida de identidad física.
            return identificador_sensores.esta_confirmado(sensor_id) is True
        except Exception:
            self.logger.exception(
                "No se pudo verificar la confirmación física de %s.",
                sensor_id
            )
            return False

    def cerrar(self):

        with self.lock:
            self.telegram_manager = None
            self.identificador_sensores = None

        self.logger.info(
            "SensorManager cerrado correctamente."
        )

    # ==================================================
    # UTILIDADES
    # ==================================================

    def _fecha_actual(self):

        return datetime.now().astimezone().isoformat()

    def _valor_numerico(self, valor):

        if isinstance(valor, bool):
            return None

        if not isinstance(valor, (int, float)):
            return None

        try:

            numero = float(valor)

            if not math.isfinite(numero):
                return None

            return numero

        except (
            TypeError,
            ValueError,
            OverflowError
        ):

            return None

    def _copiar_seguro(self, valor):

        try:
            return copy.deepcopy(valor)

        except Exception:

            self.logger.warning(
                "No se pudo copiar un dato. Se conservará como texto."
            )

            return str(valor)

    def _metadata_tecnica(self, sensor):

        metadata = sensor.get("metadata", {})

        if not isinstance(metadata, dict):
            metadata = {}

        resultado = copy.deepcopy(metadata)

        for clave, valor in sensor.items():

            if clave in self.CAMPOS_RESERVADOS:
                continue

            if valor is not None:

                resultado[clave] = self._copiar_seguro(
                    valor
                )

        return resultado

    def _normalizar_booleano(self, valor):

        if isinstance(valor, bool):
            return valor

        # No interpretar cadenas o números como estados.
        # Un estado desconocido debe permanecer desconocido.

        return None

    def _lectura_es_invalida(self, lectura):

        if not isinstance(lectura, dict):
            return True

        if lectura.get("valido") is False:
            return True

        metadata = lectura.get("metadata")
        if isinstance(metadata, dict):
            if metadata.get("senal_valida") is False:
                return True
            if metadata.get("sensor_presente") is False:
                return True
            if metadata.get("conectado") is False:
                return True

        return False

    # ==================================================
    # CREAR LECTURA HISTÓRICA
    # ==================================================

    def _crear_lectura(self, sensor):

        return {
            "lectura_id": sensor.get("lectura_id"),
            "sensor_id": sensor.get("sensor_id"),
            "dispositivo_id": sensor.get("dispositivo_id"),
            "canal_id": sensor.get("canal_id"),
            "valor": self._copiar_seguro(
                sensor.get("valor")
            ),
            "unidad": sensor.get("unidad"),
            "tipo": sensor.get(
                "tipo",
                "desconocido"
            ),
            "fecha": sensor.get(
                "fecha",
                self._fecha_actual()
            ),
            "valido": sensor.get("valido", None),
            "metadata": self._metadata_tecnica(sensor)
        }

    # ==================================================
    # NORMALIZAR HISTORIAL
    # ==================================================

    def _normalizar_historial(self, sensor):

        historial = sensor.get("historial", [])

        if not isinstance(historial, list):
            historial = []

        historial_valido = []

        for lectura in historial:

            if not isinstance(lectura, dict):
                continue

            if "valor" not in lectura:
                continue

            registro = copy.deepcopy(lectura)

            metadata = registro.get(
                "metadata",
                {}
            )

            if not isinstance(metadata, dict):
                metadata = {}

            registro["metadata"] = metadata

            registro.setdefault(
                "fecha",
                self._fecha_actual()
            )

            registro.setdefault(
                "tipo",
                sensor.get("tipo", "desconocido")
            )

            registro.setdefault(
                "unidad",
                sensor.get("unidad")
            )

            registro.setdefault(
                "valido",
                None
            )

            historial_valido.append(registro)

        # Compatibilidad con bases anteriores.

        if not historial_valido and "valor" in sensor:

            historial_valido.append(
                self._crear_lectura(sensor)
            )

        return historial_valido[
            -self.MAX_HISTORIAL_LECTURAS:
        ]

    # ==================================================
    # AÑADIR LECTURA AL HISTORIAL
    # ==================================================

    def _agregar_lectura(self, sensor):

        historial = sensor.get("historial", [])

        if not isinstance(historial, list):
            historial = []

        historial.append(
            self._crear_lectura(sensor)
        )

        sensor["historial"] = historial[
            -self.MAX_HISTORIAL_LECTURAS:
        ]

    # ==================================================
    # CARGAR DATOS
    # ==================================================

    def _cargar_datos(self):

        with self.lock:

            if not self.archivo.exists():
                return

            try:

                with open(
                    self.archivo,
                    "r",
                    encoding="utf-8"
                ) as archivo:

                    datos = json.load(archivo)

                if not isinstance(datos, dict):

                    raise ValueError(
                        "La base de sensores debe ser un objeto JSON."
                    )

                sensores_validos = {}

                for sensor_id, sensor in datos.items():

                    if not isinstance(sensor, dict):
                        continue

                    identificador = str(
                        sensor_id
                    ).strip()

                    if not identificador:
                        continue

                    if "valor" not in sensor:
                        continue

                    registro = copy.deepcopy(sensor)

                    registro["sensor_id"] = identificador

                    metadata = registro.get(
                        "metadata",
                        {}
                    )

                    if not isinstance(metadata, dict):
                        metadata = {}

                    registro["metadata"] = metadata

                    registro["historial"] = (
                        self._normalizar_historial(
                            registro
                        )
                    )

                    sensores_validos[identificador] = registro

                self.sensores = sensores_validos

                self.logger.info(
                    "Base de sensores cargada. Sensores: %s",
                    len(self.sensores)
                )

            except (
                OSError,
                json.JSONDecodeError,
                ValueError
            ):

                self.logger.exception(
                    "No se pudo cargar la base de sensores."
                )

                self.sensores = {}

    # ==================================================
    # GUARDAR DATOS
    # ==================================================

    def _guardar_json_atomico(self, ruta_destino, datos, descripcion="datos", indent=2):

        with self.lock:
            temporal = None
            ruta_destino.parent.mkdir(parents=True, exist_ok=True)

            try:
                with tempfile.NamedTemporaryFile(
                    mode="w",
                    encoding="utf-8",
                    dir=ruta_destino.parent,
                    prefix=f"{ruta_destino.name}.",
                    suffix=".tmp",
                    delete=False
                ) as archivo:
                    temporal = Path(archivo.name)
                    json.dump(
                        datos,
                        archivo,
                        ensure_ascii=False,
                        indent=indent,
                        default=str,
                        allow_nan=False
                    )
                    archivo.flush()
                    os.fsync(archivo.fileno())

                ultimo_error = None
                for intento in range(5):
                    try:
                        os.replace(temporal, ruta_destino)
                        temporal = None
                        return
                    except PermissionError as exc:
                        ultimo_error = exc
                        time.sleep(0.03 * (intento + 1))

                if ultimo_error is not None:
                    raise ultimo_error

            except Exception:
                self.logger.exception(
                    "No se pudieron guardar %s.",
                    descripcion
                )
                if temporal is not None:
                    try:
                        if temporal.exists():
                            temporal.unlink()
                    except OSError:
                        self.logger.warning(
                            "No se pudo eliminar el archivo temporal de %s.",
                            descripcion
                        )
                raise

    def _guardar_datos(self):
        self._guardar_json_atomico(
            self.archivo,
            self.sensores,
            descripcion="los datos de sensores",
            indent=2
        )

    # ==================================================
    # LECTURAS SIN IDENTIDAD FÍSICA CONFIRMADA
    # ==================================================

    def _normalizar_sensor_id_fisico(self, valor):
        """Devuelve un ID físico válido o None si es un canal/alias."""
        if valor is None:
            return None

        identificador = str(valor).strip()
        if not identificador:
            return None

        normalizado = identificador.lower()
        aliases = getattr(
            self,
            "identificadores_no_fisicos",
            self.IDENTIFICADORES_NO_FISICOS
        )
        if normalizado in aliases:
            return None

        if normalizado.startswith((
            "entrada_analogica_gpio",
            "entrada_digital_gpio",
            "canal:",
        )):
            return None

        if re.fullmatch(r"(?:adc_)?gpio_?\d+", normalizado):
            return None

        if re.search(r"(?:^|_)gpio_?\d+(?:_|$)", normalizado):
            return None

        return identificador

    @staticmethod
    def _normalizar_identificador(valor):
        if valor is None:
            return None
        texto = str(valor).strip()
        if not texto or texto.lower() in {
            "none", "null", "unknown", "desconocido", "sin_identificar"
        }:
            return None
        return texto

    def _extraer_dispositivo_id(self, registro):
        if not isinstance(registro, dict):
            return None
        return self._normalizar_identificador(
            registro.get("dispositivo_id")
            or registro.get("device_id")
            or registro.get("dispositivo")
            or registro.get("nodo")
        )

    def _extraer_canal_id(self, registro):
        if not isinstance(registro, dict):
            return None
        return self._normalizar_identificador(
            registro.get("channel_id") or registro.get("canal_id") or registro.get("canal")
        )

    def _cargar_lecturas_sin_asignar(self):
        with self.lock:
            if not self.archivo_lecturas_sin_asignar.exists():
                return
            try:
                with open(self.archivo_lecturas_sin_asignar, "r", encoding="utf-8") as archivo:
                    datos = json.load(archivo)
                if isinstance(datos, list):
                    self.lecturas_sin_asignar = datos[-self.MAX_LECTURAS_SIN_ASIGNAR:]
                else:
                    raise ValueError("El archivo de lecturas sin asignar debe contener una lista.")
            except (OSError, json.JSONDecodeError, ValueError):
                self.logger.exception("No se pudieron cargar las lecturas sin asignar.")
                self.lecturas_sin_asignar = []

    def _guardar_lecturas_sin_asignar(self):
        self._guardar_json_atomico(
            self.archivo_lecturas_sin_asignar,
            self.lecturas_sin_asignar[-self.MAX_LECTURAS_SIN_ASIGNAR:],
            descripcion="las lecturas sin asignar",
            indent=2
        )

    def obtener_lecturas_sin_asignar(self, limite=None):
        with self.lock:
            lecturas = copy.deepcopy(self.lecturas_sin_asignar)
        if limite is not None:
            try:
                limite = int(limite)
            except (TypeError, ValueError):
                raise ValueError("El límite debe ser un entero.")
            if limite <= 0:
                return []
            lecturas = lecturas[-limite:]
        return lecturas

    def _registrar_lectura_sin_asignar(self, registro, topic):
        """Conserva una lectura sin inventar la identidad del sensor."""
        if not isinstance(registro, dict) or "valor" not in registro:
            return None

        lectura = self._copiar_seguro(registro)

        sensor_id_reportado = lectura.pop(
            "sensor_id_reportado",
            lectura.get("sensor_id")
        )
        lectura.pop("sensor_id", None)

        sensor_id_reportado = self._normalizar_identificador(
            sensor_id_reportado
        )
        if sensor_id_reportado is not None:
            lectura["sensor_id_reportado"] = sensor_id_reportado

        dispositivo_id = self._extraer_dispositivo_id(lectura)
        canal_id = self._extraer_canal_id(lectura)
        lectura.pop("device_id", None)
        lectura.pop("dispositivo", None)
        lectura.pop("nodo", None)
        lectura.pop("canal", None)
        lectura["dispositivo_id"] = dispositivo_id
        lectura["canal_id"] = canal_id
        lectura["identidad_confirmada"] = False
        lectura["estado_asignacion"] = "sin_asignar"
        lectura["lectura_id"] = self._normalizar_identificador(
            lectura.get("lectura_id")
        ) or str(uuid4())
        lectura["topic"] = str(topic)
        lectura["fecha_recepcion"] = self._fecha_actual()

        with self.lock:
            lectura_id = str(lectura.get("lectura_id") or "").strip()
            if lectura_id and any(
                isinstance(pendiente, dict)
                and str(pendiente.get("lectura_id") or "").strip() == lectura_id
                and pendiente.get("dispositivo_id") == lectura.get("dispositivo_id")
                and pendiente.get("canal_id") == lectura.get("canal_id")
                for pendiente in self.lecturas_sin_asignar
            ):
                return next(
                    copy.deepcopy(pendiente)
                    for pendiente in self.lecturas_sin_asignar
                    if isinstance(pendiente, dict)
                    and str(pendiente.get("lectura_id") or "").strip() == lectura_id
                    and pendiente.get("dispositivo_id") == lectura.get("dispositivo_id")
                    and pendiente.get("canal_id") == lectura.get("canal_id")
                )
            self.lecturas_sin_asignar.append(lectura)
            self.lecturas_sin_asignar = self.lecturas_sin_asignar[-self.MAX_LECTURAS_SIN_ASIGNAR:]
            self._guardar_lecturas_sin_asignar()

        self.logger.info(
            "Lectura MQTT conservada sin asignar. Topic: %s; canal: %s",
            topic,
            lectura.get("canal_id")
        )
        return copy.deepcopy(lectura)

    # ==================================================
    # ESTADOS DE SENSORES Y DISPOSITIVOS
    # ==================================================

    def _cargar_estados(self):

        with self.lock:
            if not self.archivo_estados.exists():
                return

            try:
                with open(
                    self.archivo_estados,
                    "r",
                    encoding="utf-8"
                ) as archivo:
                    datos = json.load(archivo)

                if not isinstance(datos, dict):
                    raise ValueError(
                        "El archivo de estados debe contener un objeto JSON."
                    )

                sensores = datos.get("sensores", {})
                dispositivos = datos.get("dispositivos", {})
                eventos = datos.get("eventos_recientes", [])
                asociaciones = datos.get("asociaciones_canales", {})

                sensores = sensores if isinstance(sensores, dict) else {}
                estados_normalizados = {}

                # Migrar alias conocidos y registros explícitos de canal.
                # Los IDs físicos desconocidos no se reclasifican por patrón.
                for clave_original, estado_original in sensores.items():
                    if not isinstance(estado_original, dict):
                        continue

                    clave = str(clave_original).strip()
                    estado = copy.deepcopy(estado_original)
                    alias_no_fisico = (
                        self._normalizar_sensor_id_fisico(clave) is None
                    )
                    es_estado_canal = (
                        str(estado.get("tipo", "")).strip().lower()
                        == "estado_canal"
                    )

                    if alias_no_fisico or es_estado_canal:
                        canal_id = estado.get("canal_id") or estado.get("canal")

                        if not canal_id and clave.startswith("canal:"):
                            canal_id = clave.split(":", 1)[1]
                        if not canal_id:
                            canal_id = clave.removeprefix("canal:")

                        canal_id = str(canal_id).strip()
                        dispositivo_estado = self._extraer_dispositivo_id(estado)
                        clave_destino = (
                            f"canal:{dispositivo_estado}::{canal_id}"
                            if dispositivo_estado else f"canal:{canal_id}"
                        )

                        estado.pop("sensor_id", None)
                        estado.pop("presente", None)
                        estado.pop("sensor_presente", None)
                        estado.pop("conectado", None)
                        estado["canal_id"] = canal_id
                        estado["clave_estado"] = clave_destino
                        estado["identidad_confirmada"] = False

                        if not isinstance(estado.get("senal_detectada"), bool):
                            estado_canal = str(
                                estado.get("estado_canal")
                                or estado.get("estado_conexion")
                                or ""
                            ).strip().lower()
                            if estado_canal in {"senal_detectada", "canal_activo"}:
                                estado["senal_detectada"] = True
                            elif estado_canal in {"sin_senal", "canal_inactivo"}:
                                estado["senal_detectada"] = False

                        anterior_canal = estados_normalizados.get(clave_destino)
                        if isinstance(anterior_canal, dict):
                            combinado = copy.deepcopy(anterior_canal)
                            combinado.update(estado)
                            estado = combinado

                        estados_normalizados[clave_destino] = estado
                    else:
                        estados_normalizados[clave] = estado

                self.estados_sensores = estados_normalizados
                self.estados_dispositivos = (
                    dispositivos if isinstance(dispositivos, dict) else {}
                )
                self.asociaciones_canales = (
                    asociaciones if isinstance(asociaciones, dict) else {}
                )
                self.eventos_recientes = (
                    eventos[-self.MAX_EVENTOS_RECIENTES:]
                    if isinstance(eventos, list) else []
                )

                # La migración se guarda sin modificar eventos históricos.
                self._guardar_estados()

                self.logger.info(
                    "Estados cargados y normalizados. Sensores/canales: %s; "
                    "dispositivos: %s; eventos conservados: %s",
                    len(self.estados_sensores),
                    len(self.estados_dispositivos),
                    len(self.eventos_recientes)
                )

            except (OSError, json.JSONDecodeError, ValueError):
                self.logger.exception(
                    "No se pudieron cargar los estados de sensores."
                )
                self.estados_sensores = {}
                self.estados_dispositivos = {}
                self.asociaciones_canales = {}
                self.eventos_recientes = []

    def _guardar_estados(self):
        self._guardar_json_atomico(
            self.archivo_estados,
            {
                "sensores": self.estados_sensores,
                "dispositivos": self.estados_dispositivos,
                "asociaciones_canales": self.asociaciones_canales,
                "eventos_recientes": self.eventos_recientes[
                    -self.MAX_EVENTOS_RECIENTES:
                ]
            },
            descripcion="los estados MQTT",
            indent=2
        )

    def procesar_estado_mqtt(
        self,
        topic,
        mensaje,
        retain=False,
        notificar_telegram=False
    ):
        """
        Procesa estados y eventos publicados por el ESP32.

        Los estados operativos se guardan en sensores_estados.json,
        separados de las mediciones históricas.

        Un estado solo se asocia a un sensor físico cuando su sensor_id
        está confirmado por IdentificadorSensores. Los canales sin
        identidad confirmada se guardan como canales, nunca como sensores.
        """

        if isinstance(mensaje, bytes):
            try:
                mensaje = mensaje.decode("utf-8")
            except UnicodeDecodeError:
                self.logger.warning(
                    "Estado MQTT con codificación inválida: %s",
                    topic
                )
                return None

        if isinstance(mensaje, str):
            try:
                datos = json.loads(mensaje)
            except json.JSONDecodeError:
                self.logger.warning(
                    "JSON de estado MQTT inválido: %s",
                    topic
                )
                return None
        else:
            datos = mensaje

        if not isinstance(datos, dict):
            self.logger.warning(
                "El estado MQTT debe ser un objeto JSON: %s",
                topic
            )
            return None

        topic = str(topic)
        fecha_recepcion = self._fecha_actual()

        # Priorizar la clasificación explícita enviada por MQTTManager.
        categoria = datos.get("_categoria_mqtt")

        if not categoria:
            if topic.endswith("/estado") and "/dispositivos/" not in topic:
                categoria = "sensor"
            elif topic.endswith("/eventos"):
                categoria = "evento"
            elif topic.endswith("/estado"):
                categoria = "dispositivo"

        if categoria in ("estado_sensor", "sensor"):
            categoria = "sensor"
        elif categoria in ("evento_sensor", "evento"):
            categoria = "evento"
        elif categoria in ("estado_dispositivo", "dispositivo"):
            categoria = "dispositivo"

        registro = copy.deepcopy(datos)
        registro["_topic"] = topic
        registro["_retain"] = bool(retain)
        registro["fecha_recepcion"] = fecha_recepcion

        evento = str(registro.get("evento", "")).strip().lower()
        estado_canal_txt = str(
            registro.get("estado_canal") or ""
        ).strip().lower()

        resultado_copia = None

        with self.lock:
            try:
                if categoria in ("sensor", "evento"):
                    sensor_id_reportado = registro.get("sensor_id")
                    sensor_id = self._normalizar_sensor_id_fisico(
                        sensor_id_reportado
                    )

                    identidad_confirmada = (
                        sensor_id is not None
                        and self._identidad_fisica_confirmada(sensor_id)
                    )

                    if identidad_confirmada:
                        # Solo una identidad confirmada puede tener estado
                        # de presencia/conexión de un sensor físico.
                        clave_estado = sensor_id
                        registro["sensor_id"] = sensor_id
                        registro["identidad_confirmada"] = True
                    else:
                        # Mantener el ID reportado como evidencia, sin
                        # convertirlo en una identidad física aceptada.
                        if sensor_id_reportado is not None:
                            registro["sensor_id_reportado"] = str(
                                sensor_id_reportado
                            ).strip()

                        registro.pop("sensor_id", None)

                        canal_id = (
                            registro.get("channel_id")
                            or registro.get("canal_id")
                            or registro.get("canal")
                        )
                        if canal_id is not None:
                            canal_id = str(canal_id).strip() or None

                        registro["canal_id"] = canal_id
                        registro["identidad_confirmada"] = False

                        dispositivo_estado = self._extraer_dispositivo_id(registro)
                        clave_estado = (
                            f"canal:{dispositivo_estado}::{canal_id}"
                            if canal_id and dispositivo_estado
                            else f"canal:{canal_id}"
                            if canal_id
                            else f"topic:{topic}"
                        )

                    anterior = self.estados_sensores.get(
                        clave_estado, {}
                    )
                    if not isinstance(anterior, dict):
                        anterior = {}

                    estado = copy.deepcopy(anterior)
                    estado.update(registro)

                    if identidad_confirmada:
                        presente = registro.get("presente")
                        if not isinstance(presente, bool):
                            presente = registro.get("sensor_presente")
                        if not isinstance(presente, bool):
                            presente = registro.get("conectado")

                        if isinstance(presente, bool):
                            estado["presente"] = presente
                            estado["sensor_presente"] = presente
                            estado["conectado"] = presente
                            registro["presente"] = presente
                            registro["sensor_presente"] = presente
                            registro["conectado"] = presente
                        # No inferir presencia física a partir del nombre
                        # de un evento ("sensor_conectado", etc.) ni de una
                        # etiqueta textual de estado. Solo se aceptan los
                        # booleanos explícitos anteriores; la evidencia física
                        # explícita se conserva separadamente en
                        # presencia_fisica_detectada.

                        estado["sensor_id"] = sensor_id
                        registro["sensor_id"] = sensor_id

                    else:
                        # Para canales no confirmados solo se admite estado
                        # de señal/actividad. Nunca se declara presencia física.
                        senal_detectada = registro.get("senal_detectada")
                        if not isinstance(senal_detectada, bool):
                            senal_detectada = registro.get("senal_fuera_referencia")
                        if not isinstance(senal_detectada, bool):
                            clasificacion_electrica = str(
                                registro.get("clasificacion_electrica") or ""
                            ).strip().lower()
                            if clasificacion_electrica == "fuera_de_referencia":
                                senal_detectada = True
                            elif clasificacion_electrica == "en_referencia":
                                senal_detectada = False

                        if not isinstance(senal_detectada, bool):
                            actividad = registro.get("actividad_detectada")
                            if isinstance(actividad, bool):
                                senal_detectada = actividad

                        if not isinstance(senal_detectada, bool):
                            if (
                                evento in {
                                    "canal_activo",
                                    "senal_detectada"
                                }
                                or estado_canal_txt in {
                                    "senal_detectada",
                                    "canal_activo"
                                }
                            ):
                                senal_detectada = True
                            elif (
                                evento in {
                                    "canal_inactivo",
                                    "sin_senal"
                                }
                                or estado_canal_txt in {
                                    "sin_senal",
                                    "canal_inactivo"
                                }
                            ):
                                senal_detectada = False

                        # Conservar la detección física explícita del firmware
                        # en un campo separado. Esto NO asigna identidad ni
                        # convierte actividad eléctrica en presencia.
                        presencia_fisica = registro.get(
                            "presencia_fisica_detectada"
                        )
                        if isinstance(presencia_fisica, bool):
                            estado["presencia_fisica_detectada"] = presencia_fisica
                            registro["presencia_fisica_detectada"] = presencia_fisica
                        else:
                            estado.pop("presencia_fisica_detectada", None)
                            registro.pop("presencia_fisica_detectada", None)

                        # Eliminar estados genéricos que podrían confundirse
                        # con la identidad/presencia de una unidad física.
                        for campo in (
                            "presente",
                            "sensor_presente",
                            "conectado"
                        ):
                            estado.pop(campo, None)
                            registro.pop(campo, None)

                        if isinstance(senal_detectada, bool):
                            estado["senal_detectada"] = senal_detectada
                            estado["estado_canal"] = (
                                "senal_detectada"
                                if senal_detectada
                                else "sin_senal"
                            )
                            registro["senal_detectada"] = senal_detectada
                            registro["estado_canal"] = estado["estado_canal"]

                        estado.pop("sensor_id", None)
                        registro.pop("sensor_id", None)
                        estado["clave_estado"] = clave_estado
                        estado["identidad_confirmada"] = False

                    estado["ultima_actualizacion"] = fecha_recepcion
                    estado["ultima_categoria"] = categoria
                    self.estados_sensores[clave_estado] = estado

                elif categoria == "dispositivo":
                    device_id = str(
                        registro.get("device_id")
                        or registro.get("dispositivo_id")
                        or registro.get("nodo")
                        or ""
                    ).strip()

                    if not device_id and "/dispositivos/" in topic:
                        partes = topic.split("/")
                        idx = partes.index("dispositivos")
                        if idx + 1 < len(partes):
                            device_id = partes[idx + 1].strip()

                    if not device_id:
                        self.logger.warning(
                            "Estado de dispositivo sin device_id: %s",
                            topic
                        )
                        return None

                    anterior = self.estados_dispositivos.get(
                        device_id, {}
                    )
                    if not isinstance(anterior, dict):
                        anterior = {}

                    # Un retained inicializa si no existe estado, pero no
                    # sobrescribe una actualización recibida en vivo.
                    retenido_entrante = bool(retain)
                    estado_anterior_en_vivo = (
                        bool(anterior)
                        and anterior.get("_retain") is not True
                    )

                    if retenido_entrante and estado_anterior_en_vivo:
                        registro["_estado_retenido_ignorado"] = True
                        resultado_copia = copy.deepcopy(registro)
                        self.logger.debug(
                            "Estado retained ignorado para %s: ya existe "
                            "un estado MQTT en vivo.",
                            device_id
                        )
                    else:
                        estado = copy.deepcopy(anterior)
                        estado.update(registro)
                        estado["device_id"] = device_id
                        estado["_retain"] = retenido_entrante
                        estado["ultima_actualizacion"] = fecha_recepcion
                        registro["device_id"] = device_id
                        self.estados_dispositivos[device_id] = estado

                else:
                    self.logger.warning(
                        "Categoría de estado MQTT no reconocida: %s (%s)",
                        categoria,
                        topic
                    )
                    return None

                # Guardamos eventos aparte para conservar el historial
                # de transiciones sin mezclarlas con las lecturas.
                if categoria == "evento":
                    self.eventos_recientes.append(registro)
                    self.eventos_recientes = self.eventos_recientes[
                        -self.MAX_EVENTOS_RECIENTES:
                    ]

                self._guardar_estados()
                resultado_copia = copy.deepcopy(registro)

            except Exception:
                self.logger.exception(
                    "Error almacenando estado/evento MQTT de %s.",
                    topic
                )
                return None

        if (
            notificar_telegram
            and self.telegram_manager is not None
            and isinstance(resultado_copia, dict)
        ):
            try:
                retenido = bool(resultado_copia.get("_retain", retain))
                identidad_confirmada = (
                    resultado_copia.get("identidad_confirmada") is True
                )

                # Una señal de GPIO/canal no es una conexión física.
                if not retenido and identidad_confirmada:
                    presencia = resultado_copia.get(
                        "presencia_fisica_detectada"
                    )

                    if (
                        presencia is True
                        and hasattr(
                            self.telegram_manager,
                            "notificar_sensor_nuevo"
                        )
                    ):
                        self.telegram_manager.notificar_sensor_nuevo(
                            resultado_copia
                        )
                    elif (
                        presencia is False
                        and hasattr(
                            self.telegram_manager,
                            "notificar_cambio_conexion"
                        )
                    ):
                        self.telegram_manager.notificar_cambio_conexion(
                            resultado_copia
                        )
                    elif hasattr(
                        self.telegram_manager,
                        "notificar_cambio_conexion"
                    ):
                        self.telegram_manager.notificar_cambio_conexion(
                            resultado_copia
                        )

            except Exception:
                self.logger.exception(
                    "Error notificando cambio de estado a TelegramManager."
                )

        return resultado_copia

    # ==================================================
    # ASOCIACIÓN EXPLÍCITA ENTRE CANAL Y SENSOR FÍSICO
    # ==================================================

    @staticmethod
    def _clave_asociacion_canal(dispositivo_id, canal_id):
        dispositivo = str(dispositivo_id or "").strip()
        canal = str(canal_id or "").strip()
        if not dispositivo or not canal:
            raise ValueError("Se requieren device_id y channel_id explícitos.")
        return f"{dispositivo}::{canal}"

    def asociar_sensor_a_canal(self, dispositivo_id, canal_id, sensor_id):
        """Persiste una asociación solo con identidad física confirmada."""
        dispositivo = self._normalizar_identificador(dispositivo_id)
        canal = self._normalizar_identificador(canal_id)
        sensor = self._normalizar_sensor_id_fisico(sensor_id)
        if not dispositivo or not canal or not sensor:
            raise ValueError("La asociación requiere dispositivo, canal y sensor físico.")
        if not self._identidad_fisica_confirmada(sensor):
            raise ValueError(f"La identidad física {sensor!r} no está confirmada.")

        clave = self._clave_asociacion_canal(dispositivo, canal)
        with self.lock:
            anterior = copy.deepcopy(self.asociaciones_canales.get(clave))
            asociacion = {
                "device_id": dispositivo,
                "dispositivo_id": dispositivo,
                "channel_id": canal,
                "canal_id": canal,
                "sensor_id": sensor,
                "identidad_confirmada": True,
                "fecha_asociacion": self._fecha_actual()
            }
            self.asociaciones_canales[clave] = asociacion
            try:
                self._guardar_estados()
            except Exception:
                if anterior is None:
                    self.asociaciones_canales.pop(clave, None)
                else:
                    self.asociaciones_canales[clave] = anterior
                raise
        return copy.deepcopy(asociacion)

    def obtener_asociacion_canal(self, dispositivo_id, canal_id):
        try:
            clave = self._clave_asociacion_canal(dispositivo_id, canal_id)
        except ValueError:
            return None
        with self.lock:
            asociacion = self.asociaciones_canales.get(clave)
            if not isinstance(asociacion, dict):
                return None
            return copy.deepcopy(asociacion)

    def desasociar_canal(self, dispositivo_id, canal_id):
        """Elimina la vinculación física activa del canal sin borrar fichas ni historial."""
        dispositivo = self._normalizar_identificador(dispositivo_id)
        canal = self._normalizar_identificador(canal_id)
        if not dispositivo or not canal:
            return None
        clave = self._clave_asociacion_canal(dispositivo, canal)
        with self.lock:
            anterior = copy.deepcopy(self.asociaciones_canales.pop(clave, None))
            clave_estado_canal = f"canal:{dispositivo}::{canal}"
            if clave_estado_canal in self.estados_sensores and isinstance(
                self.estados_sensores[clave_estado_canal], dict
            ):
                self.estados_sensores[clave_estado_canal]["presente"] = False
                self.estados_sensores[clave_estado_canal]["sensor_presente"] = False
                self.estados_sensores[clave_estado_canal]["conectado"] = False
                self.estados_sensores[clave_estado_canal]["presencia_fisica_detectada"] = False
                self.estados_sensores[clave_estado_canal].pop("sensor_id", None)

            sid_asociado = str((anterior or {}).get("sensor_id") or "").strip()
            if sid_asociado and sid_asociado in self.estados_sensores and isinstance(
                self.estados_sensores[sid_asociado], dict
            ):
                self.estados_sensores[sid_asociado]["presente"] = False
                self.estados_sensores[sid_asociado]["sensor_presente"] = False
                self.estados_sensores[sid_asociado]["conectado"] = False

            if anterior is not None:
                try:
                    self._guardar_estados()
                except Exception:
                    self.asociaciones_canales[clave] = anterior
                    raise
        return anterior

    def desasociar_sensor(self, sensor_id):
        """Elimina cualquier asociación de canal activa vinculada a un sensor_id físico."""
        sid = self._normalizar_sensor_id_fisico(sensor_id) or str(sensor_id or "").strip()
        if not sid:
            return []
        eliminadas = []
        with self.lock:
            respaldo = copy.deepcopy(self.asociaciones_canales)
            for clave, asoc in list(self.asociaciones_canales.items()):
                if not isinstance(asoc, dict):
                    continue
                sid_asoc = str(asoc.get("sensor_id") or "").strip()
                if sid_asoc == sid:
                    eliminadas.append(copy.deepcopy(self.asociaciones_canales.pop(clave)))
                    disp = self._normalizar_identificador(asoc.get("device_id") or asoc.get("dispositivo_id"))
                    canal = self._normalizar_identificador(asoc.get("channel_id") or asoc.get("canal_id"))
                    if disp and canal:
                        clave_estado_canal = f"canal:{disp}::{canal}"
                        if clave_estado_canal in self.estados_sensores and isinstance(
                            self.estados_sensores[clave_estado_canal], dict
                        ):
                            self.estados_sensores[clave_estado_canal]["presente"] = False
                            self.estados_sensores[clave_estado_canal]["sensor_presente"] = False
                            self.estados_sensores[clave_estado_canal]["conectado"] = False
                            self.estados_sensores[clave_estado_canal]["presencia_fisica_detectada"] = False
                            self.estados_sensores[clave_estado_canal].pop("sensor_id", None)

            if sid in self.estados_sensores and isinstance(self.estados_sensores[sid], dict):
                self.estados_sensores[sid]["presente"] = False
                self.estados_sensores[sid]["sensor_presente"] = False
                self.estados_sensores[sid]["conectado"] = False

            if eliminadas:
                try:
                    self._guardar_estados()
                except Exception:
                    self.asociaciones_canales = respaldo
                    raise
        return eliminadas

    def obtener_estado_canal(self, dispositivo_id, canal_id):
        dispositivo = self._normalizar_identificador(dispositivo_id)
        canal = self._normalizar_identificador(canal_id)
        if not dispositivo or not canal:
            return None
        with self.lock:
            estado = self.estados_sensores.get(f"canal:{dispositivo}::{canal}")
            if not isinstance(estado, dict):
                legado = self.estados_sensores.get(f"canal:{canal}")
                if isinstance(legado, dict) and self._extraer_dispositivo_id(legado) == dispositivo:
                    estado = legado
            if not isinstance(estado, dict):
                return None
            if self._extraer_dispositivo_id(estado) != dispositivo:
                return None
            return copy.deepcopy(estado)

    def obtener_ultima_lectura_canal(self, dispositivo_id, canal_id):
        dispositivo = self._normalizar_identificador(dispositivo_id)
        canal = self._normalizar_identificador(canal_id)
        if not dispositivo or not canal:
            return None
        asociacion = self.obtener_asociacion_canal(dispositivo, canal)
        if not asociacion:
            return None
        return self.obtener_ultima_lectura(asociacion.get("sensor_id"), dispositivo, canal)

    def recuperar_lecturas_sin_asignar(self, sensor_id, dispositivo_id, canal_id):
        """Asigna una sola vez lecturas pendientes que coinciden exactamente con la asociación."""
        sensor = self._normalizar_sensor_id_fisico(sensor_id)
        dispositivo = self._normalizar_identificador(dispositivo_id)
        canal = self._normalizar_identificador(canal_id)
        if not sensor or not dispositivo or not canal:
            return []
        if not self._identidad_fisica_confirmada(sensor):
            raise ValueError("No se pueden recuperar lecturas para una identidad no confirmada.")
        asociacion = self.obtener_asociacion_canal(dispositivo, canal)
        if not asociacion or asociacion.get("sensor_id") != sensor:
            raise ValueError("La asociación persistida no coincide con sensor, dispositivo y canal.")

        clave = self._clave_asociacion_canal(dispositivo, canal)
        with self.lock:
            pendientes_anteriores = copy.deepcopy(self.lecturas_sin_asignar)
            sensores_anteriores = copy.deepcopy(self.sensores)
            recuperadas = []
            restantes = []
            existente = self.sensores.get(sensor)
            sensor_guardado = copy.deepcopy(existente) if isinstance(existente, dict) else {
                "sensor_id": sensor, "dispositivo_id": dispositivo, "canal_id": canal,
                "tipo": "desconocido", "valor": None, "unidad": None,
                "fecha": self._fecha_actual(), "valido": None, "metadata": {}, "historial": []
            }
            historial = sensor_guardado.get("historial")
            if not isinstance(historial, list):
                historial = []
            ids_existentes = {
                (
                    str(x.get("lectura_id")),
                    x.get("dispositivo_id"),
                    x.get("canal_id")
                )
                for x in historial
                if isinstance(x, dict) and x.get("lectura_id")
            }

            for pendiente in pendientes_anteriores:
                if not isinstance(pendiente, dict):
                    restantes.append(pendiente)
                    continue
                if (pendiente.get("dispositivo_id") != dispositivo or
                        pendiente.get("canal_id") != canal):
                    restantes.append(pendiente)
                    continue
                lectura_id = str(pendiente.get("lectura_id") or "")
                clave_lectura_pendiente = (lectura_id, dispositivo, canal)
                if lectura_id and clave_lectura_pendiente in ids_existentes:
                    # Ya fue aplicada antes de una interrupción al persistir.
                    recuperadas.append(copy.deepcopy(pendiente))
                    continue
                registro = copy.deepcopy(pendiente)
                registro["sensor_id"] = sensor
                registro["dispositivo_id"] = dispositivo
                registro["canal_id"] = canal
                registro["valido"] = registro.get("valido") if isinstance(registro.get("valido"), bool) else None
                metadata = registro.get("metadata")
                if not isinstance(metadata, dict):
                    metadata = {}
                metadata.update({
                    "origen_lectura": "mqtt_pendiente_recuperada",
                    "lectura_recuperada": True,
                    "asociacion_canal": clave
                })
                registro["metadata"] = metadata
                registro.pop("sensor_id_reportado", None)
                registro.pop("estado_asignacion", None)
                registro.pop("identidad_confirmada", None)
                registro.pop("fecha_recepcion", None)
                registro.pop("topic", None)
                registro.setdefault("fecha", pendiente.get("fecha_recepcion") or self._fecha_actual())
                registro.setdefault("tipo", "desconocido")
                registro.setdefault("unidad", None)
                if "valor" not in registro:
                    restantes.append(pendiente)
                    continue
                id_lectura_final = lectura_id or str(uuid4())
                historial.append({
                    "lectura_id": id_lectura_final,
                    "sensor_id": sensor,
                    "dispositivo_id": dispositivo,
                    "canal_id": canal,
                    "valor": self._copiar_seguro(registro["valor"]),
                    "unidad": registro.get("unidad"),
                    "tipo": registro.get("tipo", "desconocido"),
                    "fecha": registro["fecha"],
                    "valido": registro["valido"],
                    "metadata": copy.deepcopy(metadata)
                })
                ids_existentes.add((id_lectura_final, dispositivo, canal))
                sensor_guardado.update({
                    "sensor_id": sensor, "dispositivo_id": dispositivo, "canal_id": canal,
                    "valor": self._copiar_seguro(registro["valor"]),
                    "unidad": registro.get("unidad"), "tipo": registro.get("tipo", "desconocido"),
                    "fecha": registro["fecha"], "valido": registro["valido"],
                    "metadata": copy.deepcopy(metadata)
                })
                recuperadas.append(copy.deepcopy(registro))

            if not recuperadas:
                return []
            sensor_guardado["historial"] = historial[-self.MAX_HISTORIAL_LECTURAS:]
            self.sensores[sensor] = sensor_guardado
            self.lecturas_sin_asignar = restantes
            try:
                self._guardar_datos()
                self._guardar_lecturas_sin_asignar()
            except Exception:
                self.sensores = sensores_anteriores
                self.lecturas_sin_asignar = pendientes_anteriores
                # Reversión best-effort en disco; la cola original se conserva en memoria.
                try:
                    self._guardar_datos()
                    self._guardar_lecturas_sin_asignar()
                except Exception:
                    self.logger.exception("Falló la reversión de la recuperación de lecturas.")
                raise
            return recuperadas

    def obtener_ultima_lectura(self, sensor_id, dispositivo_id=None, canal_id=None):
        sensor = self._normalizar_sensor_id_fisico(sensor_id)
        if not sensor or not self._identidad_fisica_confirmada(sensor):
            return None
        with self.lock:
            registro = self.sensores.get(sensor)
            if not isinstance(registro, dict):
                return None
            historial = registro.get("historial")
            candidatos = historial if isinstance(historial, list) else []
            if not candidatos and registro.get("valor") is not None:
                candidatos = [registro]
            for lectura in reversed(candidatos):
                if not isinstance(lectura, dict) or lectura.get("valor") is None:
                    continue
                if dispositivo_id is not None and lectura.get("dispositivo_id") != dispositivo_id:
                    continue
                if canal_id is not None and lectura.get("canal_id") != canal_id:
                    continue
                resultado = copy.deepcopy(lectura)
                resultado.setdefault("sensor_id", sensor)
                resultado.setdefault("dispositivo_id", registro.get("dispositivo_id"))
                resultado.setdefault("canal_id", registro.get("canal_id"))
                return resultado
        return None

    def obtener_estado_sensor(self, sensor_id):
        sensor_id = str(sensor_id)

        with self.lock:
            estado = self.estados_sensores.get(sensor_id)
            return copy.deepcopy(estado) if estado is not None else None

    def obtener_estados_sensores(self):
        with self.lock:
            return copy.deepcopy(self.estados_sensores)

    def obtener_estado_dispositivo(self, device_id):
        device_id = str(device_id)

        with self.lock:
            estado = self.estados_dispositivos.get(device_id)
            return copy.deepcopy(estado) if estado is not None else None

    def obtener_estados_dispositivos(self):
        with self.lock:
            return copy.deepcopy(self.estados_dispositivos)

    def obtener_eventos_recientes(self, limite=None):
        with self.lock:
            eventos = copy.deepcopy(self.eventos_recientes)

        if limite is not None:
            try:
                limite = int(limite)
            except (TypeError, ValueError):
                raise ValueError(
                    "El límite de eventos debe ser un entero."
                )

            if limite <= 0:
                return []

            eventos = eventos[-limite:]

        return eventos

    # ==================================================
    # PREPARAR REGISTRO MQTT
    # ==================================================

    def _preparar_registro(self, registro, topic):

        if not isinstance(registro, dict):

            raise ValueError(
                "Un registro de sensor no es válido."
            )

        sensor_id = self._normalizar_sensor_id_fisico(
            registro.get("sensor_id")
        )
        dispositivo_id = self._extraer_dispositivo_id(registro)
        canal_id = self._extraer_canal_id(registro)

        if "valor" not in registro:
            raise ValueError(
                f"El registro {sensor_id or '(sin identidad física)'} no contiene un valor."
            )

        valor = self._copiar_seguro(
            registro["valor"]
        )

        # Los objetos se conservan como JSON para mantener
        # compatibilidad con EstadoSensor y el resto del proyecto.

        if isinstance(valor, (dict, list)):

            valor = json.dumps(
                valor,
                ensure_ascii=False,
                default=str
            )

        tipo = registro.get(
            "tipo",
            "desconocido"
        )

        if tipo is None:
            tipo = "desconocido"

        unidad = registro.get("unidad")

        if unidad is not None:
            unidad = str(unidad)

        metadata = registro.get(
            "metadata",
            {}
        )

        if not isinstance(metadata, dict):
            metadata = {}

        metadata = copy.deepcopy(metadata)

        # El tópico procede del mensaje MQTT real.

        metadata["topic"] = str(topic)

        # Las identificaciones de Gemini no pueden ser
        # sobrescritas por mensajes MQTT.

        metadata.pop(
            "identificacion_ia",
            None
        )

        metadata.pop(
            "historial",
            None
        )

        # Conservar todos los campos técnicos adicionales.

        for clave, contenido in registro.items():

            if clave in self.CAMPOS_RESERVADOS:
                continue

            if contenido is not None:

                metadata[clave] = self._copiar_seguro(
                    contenido
                )

        # La validez no debe convertirse automáticamente
        # en True si el dispositivo envía un dato incorrecto.

        valido = registro.get("valido", None)

        if not isinstance(valido, bool):
            valido = None

        # Normalizar estados explícitos sin inventarlos.

        for campo in self.CAMPOS_BOOLEANOS:

            if campo in metadata:

                metadata[campo] = (
                    self._normalizar_booleano(
                        metadata[campo]
                    )
                )

        return {
            "lectura_id": self._normalizar_identificador(registro.get("lectura_id")),
            "sensor_id": sensor_id,
            "sensor_id_reportado": self._normalizar_identificador(
                registro.get("sensor_id_reportado") or registro.get("sensor_id")
            ),
            "dispositivo_id": dispositivo_id,
            "canal_id": canal_id,
            "tipo": str(tipo),
            "valor": valor,
            "unidad": unidad,
            "valido": valido,
            "metadata": metadata
        }

    # ==================================================
    # EXTRAER REGISTROS MQTT
    # ==================================================

    def _extraer_registros(self, topic, datos):

        registros = []

        # Un ID reportado se conserva como evidencia, pero solo se acepta
        # como identidad física después de consultar IdentificadorSensores.
        if "valor" in datos:
            registro = copy.deepcopy(datos)
            dispositivo_id = self._extraer_dispositivo_id(registro)
            canal_id = self._extraer_canal_id(registro)
            if dispositivo_id is not None:
                registro["dispositivo_id"] = dispositivo_id
            if canal_id is not None:
                registro["canal_id"] = canal_id
            sensor_id_reportado = registro.get("sensor_id")
            registro["sensor_id_reportado"] = sensor_id_reportado
            registro["sensor_id"] = self._normalizar_sensor_id_fisico(
                sensor_id_reportado
            )
            return [registro]

        # Las claves de un mensaje multicanal describen magnitudes/canales,
        # no identidades físicas. No se construyen IDs a partir del tópico.
        campos_contexto = {
            "device_id", "dispositivo", "dispositivo_id", "nodo", "canal_id",
            "canal", "channel_id", "gpio", "pin", "timestamp", "fecha", "tiempo_ms",
            "firmware", "tipo_mensaje", "_categoria_mqtt",
            "sensor_id", "sensor_id_reportado"
        }

        for nombre, valor in datos.items():

            if nombre in campos_contexto:
                continue

            if isinstance(valor, dict):
                registro = copy.deepcopy(valor)
                registro.setdefault("tipo", nombre)
                canal_explicito = self._extraer_canal_id(datos) or self._extraer_canal_id(registro)
                if canal_explicito is not None:
                    registro.setdefault("canal_id", canal_explicito)
                registro.setdefault("dispositivo_id", self._extraer_dispositivo_id(datos))

                sensor_id_reportado = registro.get("sensor_id")
                registro["sensor_id_reportado"] = sensor_id_reportado
                registro["sensor_id"] = self._normalizar_sensor_id_fisico(
                    sensor_id_reportado
                )

                if "valor" in registro:
                    registros.append(registro)

            else:
                registros.append({
                    "sensor_id": None,
                    "sensor_id_reportado": None,
                    "tipo": nombre,
                    "valor": valor,
                    "canal_id": self._extraer_canal_id(datos),
                    "dispositivo_id": self._extraer_dispositivo_id(datos)
                })

        return registros

    # ==================================================
    # PROCESAR MENSAJE MQTT
    # ==================================================

    def procesar_mensaje(
        self,
        topic,
        payload,
        notificar_telegram=False
    ):

        try:

            if isinstance(payload, bytes):

                payload = payload.decode("utf-8")

            if isinstance(payload, str):

                datos = json.loads(payload)

            else:

                datos = payload

            if not isinstance(datos, dict):

                raise ValueError(
                    "El mensaje MQTT debe contener un objeto JSON."
                )

            registros = self._extraer_registros(
                topic,
                datos
            )

            if not registros:

                raise ValueError(
                    "El mensaje no contiene registros válidos."
                )

            registros_preparados = []
            registros_sin_asignar = []

            for registro in registros:
                preparado = self._preparar_registro(registro, topic)

                sensor_id = preparado["sensor_id"]

                identidad_valida = (
                    sensor_id is not None
                    and self._identidad_fisica_confirmada(sensor_id)
                )
                dispositivo = preparado.get("dispositivo_id")
                canal = preparado.get("canal_id")
                if identidad_valida and (dispositivo or canal):
                    # Si el mensaje declara contexto de canal, la asociación
                    # explícita device+channel debe autorizar esa identidad.
                    asociacion = (
                        self.obtener_asociacion_canal(dispositivo, canal)
                        if dispositivo and canal else None
                    )
                    identidad_valida = bool(
                        asociacion
                        and asociacion.get("identidad_confirmada") is True
                        and asociacion.get("sensor_id") == sensor_id
                    )

                if not identidad_valida:
                    registros_sin_asignar.append(registro)
                    continue

                preparado["metadata"]["origen_lectura"] = "mqtt_en_vivo"
                preparado["metadata"]["lectura_recuperada"] = False
                registros_preparados.append(preparado)

            resultados = []
            for registro in registros_sin_asignar:
                self._registrar_lectura_sin_asignar(registro, topic)

            if registros_preparados:
                with self.lock:

                    memoria_anterior = copy.deepcopy(
                        self.sensores
                    )

                    try:

                        for registro in registros_preparados:

                            lectura_id_reportado = registro.get("lectura_id")
                            sensor_existente = self.sensores.get(registro["sensor_id"])
                            if lectura_id_reportado and isinstance(sensor_existente, dict):
                                historial_existente = sensor_existente.get("historial", [])
                                if isinstance(historial_existente, list) and any(
                                    isinstance(item, dict)
                                    and str(item.get("lectura_id") or "") == str(lectura_id_reportado)
                                    and item.get("dispositivo_id") == registro.get("dispositivo_id")
                                    and item.get("canal_id") == registro.get("canal_id")
                                    for item in historial_existente
                                ):
                                    continue

                            estado = EstadoSensor(
                                sensor_id=registro["sensor_id"],
                                tipo=registro["tipo"],
                                valor=registro["valor"],
                                unidad=registro["unidad"],
                                fecha=datetime.now().astimezone(),
                                valido=registro["valido"],
                                metadata=registro["metadata"],
                                dispositivo_id=registro["dispositivo_id"],
                                canal_id=registro["canal_id"],
                            )

                            fecha = estado.fecha.isoformat()

                            sensor_guardado = {
                                "sensor_id": estado.sensor_id,
                                "dispositivo_id": estado.dispositivo_id,
                                "canal_id": estado.canal_id,
                                "lectura_id": lectura_id_reportado or estado.lectura_id,
                                "tipo": estado.tipo,
                                "valor": estado.valor,
                                "unidad": estado.unidad,
                                "fecha": fecha,
                                "valido": estado.valido,
                                "metadata": copy.deepcopy(
                                    estado.metadata
                                )
                            }

                            # Facilitar acceso a los campos técnicos
                            # sin eliminar su estructura original.

                            for clave, contenido in registro["metadata"].items():

                                if clave in self.CAMPOS_RESERVADOS:
                                    continue

                                sensor_guardado[clave] = (
                                    self._copiar_seguro(
                                        contenido
                                    )
                                )

                            anterior = self.sensores.get(
                                estado.sensor_id
                            )

                            if isinstance(anterior, dict):

                                # Conservar compatibilidad con hipótesis
                                # antiguas, pero no crear nuevas aquí.

                                identificacion_anterior = anterior.get(
                                    "identificacion_ia"
                                )

                                if identificacion_anterior:

                                    sensor_guardado[
                                        "identificacion_ia"
                                    ] = copy.deepcopy(
                                        identificacion_anterior
                                    )

                                historial_anterior = anterior.get(
                                    "historial",
                                    []
                                )

                                if not isinstance(
                                    historial_anterior,
                                    list
                                ):

                                    historial_anterior = []

                                sensor_guardado["historial"] = (
                                    copy.deepcopy(
                                        historial_anterior[
                                            -self.MAX_HISTORIAL_LECTURAS:
                                        ]
                                    )
                                )

                            else:

                                sensor_guardado["historial"] = []

                            # Registrar la nueva observación.

                            self._agregar_lectura(
                                sensor_guardado
                            )

                            self.sensores[
                                estado.sensor_id
                            ] = sensor_guardado

                            resultados.append(
                                copy.deepcopy(
                                    sensor_guardado
                                )
                            )

                        if resultados:
                            self._guardar_datos()

                    except Exception:

                        self.sensores = memoria_anterior
                        raise

            if (
                notificar_telegram
                and resultados
                and self.telegram_manager is not None
                and hasattr(self.telegram_manager, "_al_recibir_mqtt")
            ):
                try:
                    self.telegram_manager._al_recibir_mqtt(
                        str(topic),
                        copy.deepcopy(resultados)
                    )
                except Exception:
                    self.logger.exception(
                        "Error notificando lecturas a TelegramManager."
                    )

            self.logger.debug(
                "Mensaje procesado desde %s. Sensores identificados: %s; lecturas sin asignar: %s",
                topic,
                len(resultados),
                len(registros_sin_asignar)
            )

            return resultados

        except Exception:

            self.logger.exception(
                "No se pudo procesar el mensaje de %s.",
                topic
            )

            return []

    # ==================================================
    # COMPATIBILIDAD: ACTUALIZAR IDENTIFICACIÓN
    # ==================================================

    def actualizar_identificacion(
        self,
        sensor_id,
        identificacion
    ):

        """
        Método de compatibilidad.

        Las identificaciones nuevas deben guardarse en
        IdentificadorSensores, no en sensores_db.json.

        Este método conserva su interfaz para evitar romper
        integraciones antiguas, pero no modifica la telemetría.
        """

        if not isinstance(identificacion, dict):
            return False

        self.logger.warning(
            "actualizar_identificacion() está obsoleto. "
            "Utiliza IdentificadorSensores para guardar hipótesis."
        )

        return False

    # ==================================================
    # CONSULTAR IDENTIFICACIÓN ANTIGUA
    # ==================================================

    def obtener_identificacion(self, sensor_id):

        sensor = self.obtener_sensor(sensor_id)

        if sensor is None:
            return None

        return copy.deepcopy(
            sensor.get("identificacion_ia")
        )

    # ==================================================
    # CONSULTAR TODOS LOS SENSORES
    # ==================================================

    def obtener_sensores(self):

        with self.lock:

            return copy.deepcopy(
                self.sensores
            )

    # ==================================================
    # CONSULTAR UN SENSOR
    # ==================================================

    def obtener_sensor(self, sensor_id):

        sensor_id = str(sensor_id)

        with self.lock:

            sensor = self.sensores.get(
                sensor_id
            )

            if sensor is None:
                return None

            return copy.deepcopy(sensor)

    # ==================================================
    # CONSULTAR HISTORIAL
    # ==================================================

    def obtener_historial(
        self,
        sensor_id,
        limite=None
    ):

        sensor = self.obtener_sensor(sensor_id)

        if sensor is None:
            return []

        historial = sensor.get(
            "historial",
            []
        )

        if not isinstance(historial, list):
            return []

        if limite is not None:

            try:

                limite = int(limite)

            except (TypeError, ValueError):

                raise ValueError(
                    "El límite del historial debe ser un entero."
                )

            if limite <= 0:
                return []

            historial = historial[-limite:]

        return copy.deepcopy(historial)

    # ==================================================
    # ESTADÍSTICAS DE UNA SERIE NUMÉRICA
    # ==================================================

    def _resumir_serie(self, valores):

        numeros = []

        for valor in valores:

            numero = self._valor_numerico(valor)

            if numero is not None:
                numeros.append(numero)

        if not numeros:

            return {
                "cantidad": 0
            }

        minimo = min(numeros)
        maximo = max(numeros)

        resumen = {
            "cantidad": len(numeros),
            "minimo": minimo,
            "maximo": maximo,
            "promedio": math.fsum(numeros) / len(numeros),
            "variacion_total": maximo - minimo,
            "primera_lectura": numeros[0],
            "ultima_lectura": numeros[-1]
        }

        if len(numeros) > 1:

            diferencias = [
                abs(numeros[i] - numeros[i - 1])
                for i in range(1, len(numeros))
            ]

            resumen[
                "variacion_promedio_entre_lecturas"
            ] = (
                math.fsum(diferencias) / len(diferencias)
            )

        return resumen

    # ==================================================
    # EXTRAER CAMPOS NUMÉRICOS DEL HISTORIAL
    # ==================================================

    def _extraer_series_numericas(self, historial):

        series = {}

        for lectura in historial:

            if not isinstance(lectura, dict):
                continue

            if self._lectura_es_invalida(lectura):
                continue

            metadata = lectura.get(
                "metadata",
                {}
            )

            if not isinstance(metadata, dict):
                metadata = {}

            # La lectura principal se almacena por separado.

            for campo in self.CAMPOS_ESTADISTICOS:

                if campo == "valor":

                    valor = lectura.get("valor")

                else:

                    valor = metadata.get(campo)

                if self._valor_numerico(valor) is not None:

                    series.setdefault(
                        campo,
                        []
                    ).append(valor)

        return series

    # ==================================================
    # RESUMEN ESTADÍSTICO DEL HISTORIAL
    # ==================================================

    def obtener_resumen_historial(self, sensor_id):

        historial = self.obtener_historial(
            sensor_id
        )

        fechas = [
            str(lectura.get("fecha"))
            for lectura in historial
            if isinstance(lectura, dict)
            and lectura.get("fecha")
        ]

        resumen = {
            "total_lecturas": len(historial),
            "lecturas_numericas": 0,
            "lecturas_no_numericas": 0,
            "lecturas_invalidas": 0
        }

        if fechas:

            resumen["primera_fecha"] = fechas[0]
            resumen["ultima_fecha"] = fechas[-1]

        valores_principales = []
        lecturas_invalidas = 0

        for lectura in historial:

            if not isinstance(lectura, dict):
                continue

            if self._lectura_es_invalida(lectura):
                lecturas_invalidas += 1
                continue

            if self._valor_numerico(
                lectura.get("valor")
            ) is not None:

                valores_principales.append(
                    lectura.get("valor")
                )

        resumen["lecturas_invalidas"] = lecturas_invalidas
        resumen["lecturas_numericas"] = len(
            valores_principales
        )

        resumen["lecturas_no_numericas"] = max(
            0,
            len(historial) - lecturas_invalidas - len(valores_principales)
        )

        if valores_principales:

            resumen["estadisticas_valor"] = (
                self._resumir_serie(
                    valores_principales
                )
            )

        series = self._extraer_series_numericas(
            historial
        )

        for campo, valores in series.items():

            if campo == "valor":
                continue

            resumen[f"estadisticas_{campo}"] = (
                self._resumir_serie(valores)
            )

        return resumen

    # ==================================================
    # CONSULTAR VALOR
    # ==================================================

    def obtener_valor(self, sensor_id):

        sensor = self.obtener_sensor(sensor_id)

        if sensor is None:
            return None

        return sensor.get("valor")

    # ==================================================
    # ELIMINAR SENSOR
    # ==================================================

    def eliminar_sensor(self, sensor_id):

        sensor_id = str(sensor_id)

        with self.lock:

            if sensor_id not in self.sensores:
                return False

            sensor_anterior = copy.deepcopy(
                self.sensores[sensor_id]
            )

            del self.sensores[sensor_id]

            try:

                self._guardar_datos()

            except Exception:

                self.sensores[sensor_id] = sensor_anterior
                raise

            self.logger.info(
                "Sensor %s eliminado correctamente.",
                sensor_id
            )

            return True

    # ==================================================
    # FORMATEAR VALORES PARA CONTEXTO
    # ==================================================

    def _formatear_valor(self, valor):

        if isinstance(valor, (dict, list)):

            return json.dumps(
                valor,
                ensure_ascii=False,
                default=str
            )

        return str(valor)

    # ==================================================
    # GENERAR CONTEXTO PARA MAYRIN
    # ==================================================

    def obtener_contexto_ia(self, sensor_id=None):

        with self.lock:

            if sensor_id is not None:

                sensor_id = str(sensor_id)

                sensor = self.sensores.get(
                    sensor_id
                )

                if sensor is None:

                    return (
                        f"No existe información del sensor {sensor_id}."
                    )

                sensores_consultados = {
                    sensor_id: sensor
                }

            else:

                sensores_consultados = self.sensores

            if not sensores_consultados:

                return (
                    "No hay datos de sensores disponibles."
                )

            lineas = []

            for identificador, sensor in sensores_consultados.items():

                metadata = self._metadata_tecnica(
                    sensor
                )

                estado_operativo = self.estados_sensores.get(
                    identificador
                )

                linea = [
                    f"IDENTIFICADOR: {identificador}",
                    "",
                    "ESTADO OPERATIVO DEL SENSOR:"
                ]

                if isinstance(estado_operativo, dict):
                    linea.append(
                        "- Estado registrado: "
                        + str(estado_operativo.get("estado_conexion", "No declarado"))
                    )
                    linea.append(
                        "- Presencia declarada: "
                        + str(estado_operativo.get("presente", "Desconocida"))
                    )
                    linea.append(
                        "- Última actualización de estado: "
                        + str(estado_operativo.get("ultima_actualizacion"))
                    )
                else:
                    linea.append(
                        "- No se ha recibido un estado operativo explícito."
                    )

                linea.extend([
                    "",
                    "DATOS RECIBIDOS:",
                    f"- Tipo declarado: {sensor.get('tipo', 'Desconocido')}",
                    f"- Valor recibido: {self._formatear_valor(sensor.get('valor'))}",
                    f"- Unidad declarada: {sensor.get('unidad')}",
                    f"- Validez declarada: {sensor.get('valido')}",
                    f"- Fecha de recepción: {sensor.get('fecha')}",
                    "",
                    "METADATOS TÉCNICOS DECLARADOS:"
                ])

                if metadata:

                    for campo, valor in metadata.items():

                        if campo == "identificacion_ia":
                            continue

                        if valor is None:
                            continue

                        linea.append(
                            f"- {campo}: "
                            f"{self._formatear_valor(valor)}"
                        )

                else:

                    linea.append(
                        "- No se recibieron metadatos técnicos."
                    )

                # Resumen estadístico.

                resumen = self.obtener_resumen_historial(
                    identificador
                )

                linea.extend([
                    "",
                    "RESUMEN ESTADÍSTICO DEL HISTORIAL:",
                    self._formatear_valor(resumen)
                ])

                historial = sensor.get(
                    "historial",
                    []
                )

                if isinstance(historial, list) and historial:

                    linea.extend([
                        "",
                        "LECTURAS CRONOLÓGICAS RECIENTES:"
                    ])

                    for lectura in historial[
                        -self.MAX_LECTURAS_CONTEXTO:
                    ]:

                        if not isinstance(lectura, dict):
                            continue

                        linea.append(
                            "- Fecha: "
                            + str(lectura.get("fecha"))
                            + " | Valor: "
                            + self._formatear_valor(
                                lectura.get("valor")
                            )
                            + " | Unidad: "
                            + str(lectura.get("unidad"))
                            + " | Válida: "
                            + str(lectura.get("valido"))
                        )

                        metadata_lectura = lectura.get(
                            "metadata",
                            {}
                        )

                        if (
                            isinstance(metadata_lectura, dict)
                            and metadata_lectura
                        ):

                            linea.append(
                                "  Metadatos de esa lectura: "
                                + self._formatear_valor(
                                    metadata_lectura
                                )
                            )

                    linea.append(
                        "Total de lecturas almacenadas: "
                        + str(len(historial))
                    )

                # Compatibilidad con hipótesis antiguas.

                identificacion = sensor.get(
                    "identificacion_ia"
                )

                if identificacion:

                    linea.extend([
                        "",
                        "HIPÓTESIS ANTERIOR DE GEMINI "
                        "(NO ES UNA CONFIRMACIÓN FÍSICA):",
                        self._formatear_valor(
                            identificacion
                        )
                    ])

                device_id = (
                    sensor.get("dispositivo_id")
                    or metadata.get("dispositivo_id")
                    or metadata.get("device_id")
                )
                if device_id:
                    estado_dispositivo = self.estados_dispositivos.get(
                        str(device_id)
                    )
                    if isinstance(estado_dispositivo, dict):
                        linea.extend([
                            "",
                            "ESTADO DEL DISPOSITIVO:",
                            "- Identificador: " + str(device_id),
                            "- Estado declarado: "
                            + str(estado_dispositivo.get("estado", "Desconocido")),
                            "- Última actualización: "
                            + str(estado_dispositivo.get("ultima_actualizacion"))
                        ])

                linea.extend([
                    "",
                    "REGLAS DE INTERPRETACIÓN:",
                    "- Los datos MQTT representan observaciones recibidas.",
                    "- El tipo declarado no demuestra la magnitud física.",
                    "- El voltaje no equivale a una magnitud física identificada.",
                    "- valor_raw representa una lectura digital o cruda, no una magnitud física.",
                    "- GPIO e interfaz son datos declarados por el dispositivo.",
                    "- ADC describe un método de adquisición, no el modelo del sensor.",
                    "- sensor_presente y senal_valida son estados diferentes.",
                    "- Un estado desconocido debe permanecer desconocido.",
                    "- La presencia física del sensor no debe deducirse solamente de un voltaje.",
                    "- Las hipótesis anteriores no deben tratarse como hechos.",
                    "- Las variaciones estadísticas no identifican por sí solas el estímulo físico."
                ])

                lineas.append(
                    "\n".join(linea)
                )

            return (
                "\n\n"
                + ("\n\n" + "=" * 45 + "\n\n").join(lineas)
            )
