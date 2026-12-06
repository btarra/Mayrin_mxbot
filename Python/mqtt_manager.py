import copy
import hashlib
import json
import logging
import os
import re
import ssl
import threading
import time
from datetime import datetime, timezone

import paho.mqtt.client as mqtt


class MQTTManager:

    # [OPCIONAL] En caso de que se use más de un agente simultáneamente,
    # cambiar el sufijo por otro número, ejemplo "/1", "/2" o "/3" según corresponda
    # (debe coincidir exactamente con el sufijo configurado en el firmware .ino).
    # Si solo se usa un agente, dejar vacío ("") para usar los tópicos base sin sufijo.
    SUFIJO_INSTANCIA = ""   #Aquí colocar el "/1, "/2" o "/3" (u otra cosaa) según corresponda, y que coincida con el firmware .ino

    _SUFIJO_NORMALIZADO = (
        f"/{str(SUFIJO_INSTANCIA).strip().strip('/')}"
        if str(SUFIJO_INSTANCIA).strip().strip("/")
        else ""
    )

    # Tópicos predeterminados utilizados por el firmware Heltec / ESP32.
    # Cualquier cambio en SUFIJO_INSTANCIA o en estos tópicos se refleja
    # automáticamente en las suscripciones y en la clasificación de mensajes.
    TOPICO_TELEMETRIA_HELTEC = f"mayrin/sensores/heltec/analogicas{_SUFIJO_NORMALIZADO}"
    TOPICO_ESTADO_SENSOR_HELTEC = f"mayrin/sensores/heltec/estado{_SUFIJO_NORMALIZADO}"
    TOPICO_EVENTOS_SENSOR_HELTEC = f"mayrin/sensores/heltec/eventos{_SUFIJO_NORMALIZADO}"
    TOPICO_ESTADO_DISPOSITIVO_HELTEC = f"mayrin/dispositivos/heltec/estado{_SUFIJO_NORMALIZADO}"

    IDENTIFICADORES_CANAL_GENERICOS = {
        "entrada_adc",
        "canal_adc",
        "canal_analogico",
        "canal_activo",
        "entrada_analogica",
        "adc",
        "gpio",
    }

    @staticmethod
    def _normalizar_sufijo_instancia(sufijo):
        """Normaliza un sufijo opcional de instancia al formato '/<sufijo>' o ''."""
        if sufijo is None:
            return ""

        texto = str(sufijo).strip().strip("/")
        if not texto:
            return ""

        return f"/{texto}"

    @classmethod
    def _aplicar_sufijo_topico(cls, topico, sufijo):
        """Aplica el sufijo de instancia a un tópico si aún no termina con él."""
        base = str(topico or "").strip().rstrip("/")
        sufijo_norm = cls._normalizar_sufijo_instancia(sufijo)
        if not base or not sufijo_norm:
            return base
        if base.endswith(sufijo_norm):
            return base
        return f"{base}{sufijo_norm}"

    def __init__(self, config, sensor_manager):

        self.logger = logging.getLogger("Mayrin.MQTTManager")

        self.config = config["mqtt"]
        self.sensor_manager = sensor_manager

        self.habilitado = self.config.get("habilitado", True)
        self.host = self.config.get("host")
        self.puerto = self.config.get("puerto", 8883)
        self.usuario = self.config.get("usuario")
        self.contrasena = self.config.get("contrasena")
        self.tls = self.config.get("tls", True)
        self.client_id = self.config.get("client_id", "mayrin_server")
        # Identidad del dispositivo/nodo esperado. Se conserva device_id
        # por compatibilidad con el firmware y los módulos existentes.
        self.device_id = str(
            config.get("device_id")
            or config.get("dispositivo_id")
            or os.getenv("DEVICE_ID")
            or os.getenv("DISPOSITIVO_ID")
            or ""
        ).strip()
        self.dispositivo_id = self.device_id
        self.topico = self.config.get("topico", "mayrin/#")
        self.qos = self.config.get("qos", 1)

        sensores_cfg = config.get("sensores", {})
        if not isinstance(sensores_cfg, dict):
            sensores_cfg = {}

        canal_defecto = str(
            sensores_cfg.get("canal_defecto") or ""
        ).strip()
        aliases_cfg = sensores_cfg.get("aliases_canal_genericos") or ()
        self.identificadores_canal = {
            str(alias).strip().lower()
            for alias in (*self.IDENTIFICADORES_CANAL_GENERICOS, *aliases_cfg)
            if str(alias).strip()
        }
        if canal_defecto:
            self.identificadores_canal.add(canal_defecto.lower())

        # Sufijo opcional para aislar múltiples agentes simultáneos.
        sufijo_cfg = (
            self.config.get("sufijo_instancia")
            if self.config.get("sufijo_instancia") is not None
            else self.SUFIJO_INSTANCIA
        )
        self.sufijo_instancia = self._normalizar_sufijo_instancia(sufijo_cfg)

        if any(c in self.sufijo_instancia for c in ("+", "#", "\x00")):
            raise ValueError(
                "El sufijo de instancia MQTT no puede contener comodines (+, #) ni caracteres nulos."
            )

        # Tópicos configurables.
        topicos_cfg = self.config.get("topicos", {})

        if not isinstance(topicos_cfg, dict):
            topicos_cfg = {}

        self.topico_telemetria = self._aplicar_sufijo_topico(
            topicos_cfg.get("telemetria") or self.TOPICO_TELEMETRIA_HELTEC,
            self.sufijo_instancia,
        )

        self.topico_estado_sensor = self._aplicar_sufijo_topico(
            topicos_cfg.get("estado_sensor") or self.TOPICO_ESTADO_SENSOR_HELTEC,
            self.sufijo_instancia,
        )

        self.topico_eventos_sensor = self._aplicar_sufijo_topico(
            topicos_cfg.get("eventos_sensor") or self.TOPICO_EVENTOS_SENSOR_HELTEC,
            self.sufijo_instancia,
        )

        self.topico_estado_dispositivo = self._aplicar_sufijo_topico(
            topicos_cfg.get("estado_dispositivo") or self.TOPICO_ESTADO_DISPOSITIVO_HELTEC,
            self.sufijo_instancia,
        )

        self.topicos_estado = {
            self.topico_estado_sensor: "estado_sensor",
            self.topico_eventos_sensor: "evento_sensor",
            self.topico_estado_dispositivo: "estado_dispositivo",
        }

        # Estados internos.
        self.conectado = False
        self.iniciado = False
        self.cerrando = False

        self.lock = threading.RLock()

        self.callbacks_mensaje = []
        self.telegram_manager = None
        self.client = None
        self._paquetes_mqtt_procesados = []
        self._set_paquetes_mqtt_procesados = set()
        self._ultimos_estados_canal = {}
        self._estados_retenidos_pendientes = {}
        self._telemetria_viva_canales = {}

        # Validaciones.
        if type(self.habilitado) is not bool:
            raise ValueError(
                "La configuración MQTT habilitado debe ser booleana."
            )

        if type(self.tls) is not bool:
            raise ValueError(
                "La configuración MQTT TLS debe ser booleana."
            )

        if type(self.qos) is not int or self.qos not in (0, 1, 2):
            raise ValueError(
                "El QoS MQTT debe ser 0, 1 o 2."
            )

        if type(self.puerto) is not int or not 1 <= self.puerto <= 65535:
            raise ValueError(
                "El puerto MQTT no es válido."
            )

        if not isinstance(self.topico, str) or not self.topico.strip():
            raise ValueError(
                "El tópico MQTT no puede estar vacío."
            )

        if not isinstance(self.client_id, str) or not self.client_id.strip():
            raise ValueError(
                "El client_id MQTT no es válido."
            )

        if self.usuario is not None and not isinstance(self.usuario, str):
            raise ValueError(
                "El usuario MQTT no es válido."
            )

        if self.contrasena is not None and not isinstance(self.contrasena, str):
            raise ValueError(
                "La contraseña MQTT no es válida."
            )

        if self.contrasena and not self.usuario:
            raise ValueError(
                "Se necesita un usuario MQTT para utilizar contraseña."
            )

        if self.habilitado:

            if not isinstance(self.host, str) or not self.host.strip():
                raise ValueError(
                    "MQTT_HOST no está configurado."
                )

            self._crear_cliente()

        self.logger.info(
            "MQTTManager inicializado. Tópicos activos: telemetria=%s, "
            "estado_sensor=%s, eventos_sensor=%s, estado_dispositivo=%s",
            self.topico_telemetria,
            self.topico_estado_sensor,
            self.topico_eventos_sensor,
            self.topico_estado_dispositivo,
        )

    # --------------------------------------------------
    # CONECTAR TELEGRAM MANAGER
    # --------------------------------------------------

    def conectar_telegram(self, telegram_manager):

        with self.lock:
            self.telegram_manager = telegram_manager

        self.logger.info(
            "TelegramManager vinculado a MQTTManager."
        )

    # --------------------------------------------------
    # CREAR CLIENTE
    # --------------------------------------------------

    def _crear_cliente(self):

        self.client = mqtt.Client(
            callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
            client_id=self.client_id,
            protocol=mqtt.MQTTv311
        )

        self.client.on_connect = self._al_conectar
        self.client.on_disconnect = self._al_desconectar
        self.client.on_message = self._al_recibir_mensaje

        if self.usuario:

            self.client.username_pw_set(
                self.usuario,
                self.contrasena
            )

        if self.tls:

            self.client.tls_set(
                cert_reqs=ssl.CERT_REQUIRED,
                tls_version=ssl.PROTOCOL_TLS_CLIENT
            )

        self.client.reconnect_delay_set(
            min_delay=1,
            max_delay=60
        )

    # --------------------------------------------------
    # COMPROBAR SI UN FILTRO MQTT CUBRE UN TÓPICO
    # --------------------------------------------------

    def _filtro_cubre_topico(self, filtro, topico):
        """
        Comprueba si un filtro MQTT cubre un tópico concreto.

        Soporta:
        + : sustituye un nivel del tópico.
        # : sustituye el resto de niveles.

        Ejemplos:
        mayrin/sensores/# cubre:
            mayrin/sensores/heltec/analogicas
            mayrin/sensores/heltec/estado

        mayrin/+/estado cubre:
            mayrin/dispositivos/heltec/estado
        """

        if not isinstance(filtro, str) or not isinstance(topico, str):
            return False

        niveles_filtro = filtro.split("/")
        niveles_topico = topico.split("/")

        i = 0

        while i < len(niveles_filtro):

            nivel = niveles_filtro[i]

            # El comodín # debe ocupar el último nivel.
            if nivel == "#":

                if i != len(niveles_filtro) - 1:
                    return False

                return True

            # El tópico terminó antes que el filtro.
            if i >= len(niveles_topico):
                return False

            # El comodín + representa un único nivel.
            if nivel != "+" and nivel != niveles_topico[i]:
                return False

            i += 1

        return i == len(niveles_topico)

    # --------------------------------------------------
    # SUSCRIPCIONES
    # --------------------------------------------------

    def _obtener_suscripciones(self):
        """
        Suscribe únicamente a los tópicos específicos configurados para esta
        instancia (telemetría, estado de sensor, eventos y estado de dispositivo).

        Evita comodines globales (como mayrin/#) para impedir cruces de mensajes
        cuando se ejecutan múltiples agentes Mayrin simultáneamente en el mismo broker.
        """

        topicos_especificos = (
            self.topico_telemetria,
            self.topico_estado_sensor,
            self.topico_eventos_sensor,
            self.topico_estado_dispositivo,
        )

        # Eliminar vacíos y duplicados conservando el orden.
        resultado = []
        vistos = set()

        for topico in topicos_especificos:

            if isinstance(topico, str):
                topico_limpio = topico.strip()
            else:
                topico_limpio = ""

            if topico_limpio and topico_limpio not in vistos:

                vistos.add(topico_limpio)
                resultado.append((topico_limpio, self.qos))

        return resultado

    # --------------------------------------------------
    # REGISTRAR CALLBACK
    # --------------------------------------------------

    def registrar_callback_mensaje(self, callback):

        if not callable(callback):

            raise TypeError(
                "El callback debe ser una función válida."
            )

        with self.lock:

            if callback in self.callbacks_mensaje:
                return False

            self.callbacks_mensaje.append(callback)

        self.logger.info(
            "Callback MQTT registrado correctamente."
        )

        return True

    # --------------------------------------------------
    # ELIMINAR CALLBACK
    # --------------------------------------------------

    def eliminar_callback_mensaje(self, callback):

        with self.lock:

            if callback not in self.callbacks_mensaje:
                return False

            self.callbacks_mensaje.remove(callback)

        self.logger.info(
            "Callback MQTT eliminado correctamente."
        )

        return True

    # --------------------------------------------------
    # NOTIFICAR MENSAJE PROCESADO
    # --------------------------------------------------

    def _notificar_callbacks(self, topic, resultados):

        with self.lock:

            callbacks = list(self.callbacks_mensaje)
            telegram = self.telegram_manager

        for callback in callbacks:

            try:

                callback(
                    topic,
                    copy.deepcopy(resultados)
                )

            except Exception:

                self.logger.exception(
                    "Error ejecutando un callback MQTT."
                )

        # Si TelegramManager está vinculado pero aún no registró
        # su callback, se realiza una notificación directa.
        if telegram is not None:

            cb_telegram = getattr(
                telegram,
                "_al_recibir_mqtt",
                None
            )

            if callable(cb_telegram) and cb_telegram not in callbacks:

                try:

                    cb_telegram(
                        topic,
                        copy.deepcopy(resultados)
                    )

                except Exception:

                    self.logger.exception(
                        "Error notificando directamente a TelegramManager."
                    )

    # --------------------------------------------------
    # INICIAR CONEXIÓN
    # --------------------------------------------------

    def iniciar(self):

        if not self.habilitado:

            self.logger.info(
                "MQTT está deshabilitado."
            )

            return False

        with self.lock:

            if self.iniciado:

                self.logger.warning(
                    "El cliente MQTT ya fue iniciado."
                )

                return False

            self.cerrando = False

            try:

                self.logger.info(
                    "Conectando al servidor MQTT %s:%s...",
                    self.host,
                    self.puerto
                )

                resultado = self.client.connect(
                    self.host,
                    self.puerto,
                    keepalive=60
                )

                if (
                    isinstance(resultado, int)
                    and resultado != mqtt.MQTT_ERR_SUCCESS
                ):

                    raise RuntimeError(
                        f"Error al conectar con MQTT: {resultado}"
                    )

                resultado = self.client.loop_start()

                if (
                    isinstance(resultado, int)
                    and resultado != mqtt.MQTT_ERR_SUCCESS
                ):

                    raise RuntimeError(
                        f"No se pudo iniciar el bucle MQTT: {resultado}"
                    )

                self.iniciado = True

                self.logger.info(
                    "Proceso de conexión MQTT iniciado."
                )

                return True

            except Exception:

                self.logger.exception(
                    "No se pudo iniciar la conexión MQTT."
                )

                try:

                    self.client.disconnect()
                    self.client.loop_stop()

                except Exception:

                    self.logger.exception(
                        "Error limpiando el cliente MQTT tras el fallo."
                    )

                self.conectado = False
                self.iniciado = False

                return False

    # --------------------------------------------------
    # EVENTO DE CONEXIÓN
    # --------------------------------------------------

    def _al_conectar(
        self,
        client,
        userdata,
        flags,
        reason_code,
        properties
    ):

        if reason_code.is_failure:

            self.logger.error(
                "El servidor rechazó la conexión MQTT: %s",
                reason_code
            )

            with self.lock:
                self.conectado = False

            return

        with self.lock:
            self.conectado = True

        self.logger.info(
            "Conexión MQTT establecida."
        )

        try:

            suscripciones = self._obtener_suscripciones()

            resultado = client.subscribe(
                suscripciones
            )

            if resultado[0] != mqtt.MQTT_ERR_SUCCESS:

                self.logger.error(
                    "No se pudieron solicitar las suscripciones MQTT. "
                    "Código: %s",
                    resultado[0]
                )

                return

            for topico, qos in suscripciones:

                self.logger.info(
                    "Suscripción MQTT solicitada: %s (QoS %s)",
                    topico,
                    qos
                )

        except Exception:

            self.logger.exception(
                "Error al suscribirse a los tópicos MQTT."
            )

    # --------------------------------------------------
    # EVENTO DE DESCONEXIÓN
    # --------------------------------------------------

    def _al_desconectar(
        self,
        client,
        userdata,
        disconnect_flags,
        reason_code,
        properties
    ):

        with self.lock:

            self.conectado = False
            cerrando = self.cerrando

        if cerrando:

            self.logger.info(
                "Cliente MQTT desconectado correctamente."
            )

            return

        self.logger.warning(
            "Conexión MQTT interrumpida: %s",
            reason_code
        )

        # La desconexión del broker no demuestra que la Heltec
        # o el ESP32 se hayan desconectado físicamente.

        self._notificar_callbacks(
            self.topico_estado_dispositivo,
            [{
                "evento": "broker_mqtt_desconectado",
                "estado": "desconectado",
                "device_id": None,
                "detalle": (
                    "La conexión de Mayrin con el broker MQTT "
                    f"se interrumpió ({reason_code})."
                ),
                "_categoria_mqtt": "conexion_broker",
                "_topic": self.topico_estado_dispositivo,
                "_retain": False
            }]
        )

    # --------------------------------------------------
    # SINCRONIZACIÓN DE ARRANQUE EN FRÍO (RETAIN + TELEMETRÍA VIVA)
    # --------------------------------------------------

    def _extraer_claves_canal_telemetria(self, notificaciones, payload):
        """Extrae pares normalizados (dispositivo_id, canal_id) de telemetría viva."""
        claves = set()
        disp_defecto = self._normalizar_texto_identificador(
            getattr(self, "device_id", "")
        )

        def _agregar_desde_dict(d):
            if not isinstance(d, dict):
                return
            disp = self._normalizar_texto_identificador(
                d.get("dispositivo_id")
                or d.get("device_id")
                or d.get("nodo")
                or disp_defecto
            )
            canal = self._normalizar_texto_identificador(
                d.get("canal_id")
                or d.get("channel_id")
                or d.get("canal")
                or d.get("gpio")
            )
            if canal:
                claves.add((disp, canal))

        if isinstance(notificaciones, list):
            for item in notificaciones:
                _agregar_desde_dict(item)

        if not claves and payload:
            try:
                if isinstance(payload, (bytes, bytearray)):
                    crudo = json.loads(payload.decode("utf-8"))
                elif isinstance(payload, str):
                    crudo = json.loads(payload)
                else:
                    crudo = None
                if isinstance(crudo, dict):
                    _agregar_desde_dict(crudo)
                    for subclave in ("lecturas", "sensores", "canales"):
                        sub = crudo.get(subclave)
                        if isinstance(sub, list):
                            for elem in sub:
                                _agregar_desde_dict(elem)
            except Exception:
                pass

        return claves

    def _promover_estado_retenido(self, topic_origen, estado_retenido):
        """Promueve un estado retenido validado por telemetría viva de la sesión actual."""
        estado_promovido = copy.deepcopy(estado_retenido)
        ahora_iso = datetime.now(timezone.utc).isoformat()
        estado_promovido["_retain"] = False
        estado_promovido["sincronizado_desde_retain"] = True
        estado_promovido["fecha_recepcion"] = ahora_iso
        if "timestamp" in estado_promovido:
            estado_promovido["timestamp_original_retain"] = estado_promovido["timestamp"]
            estado_promovido["timestamp"] = ahora_iso
        if "fecha" in estado_promovido:
            estado_promovido["fecha_original_retain"] = estado_promovido["fecha"]
            estado_promovido["fecha"] = ahora_iso

        self.logger.info(
            "Estado retenido validado por telemetría viva: canal_id=%s, "
            "dispositivo_id=%s, evento=%s",
            estado_promovido.get("canal_id"),
            estado_promovido.get("dispositivo_id"),
            estado_promovido.get("evento"),
        )

        estado_a_notificar = estado_promovido
        if hasattr(self.sensor_manager, "procesar_estado_mqtt"):
            try:
                estado_guardado = self.sensor_manager.procesar_estado_mqtt(
                    topic_origen,
                    estado_promovido,
                    retain=False
                )
                if isinstance(estado_guardado, dict):
                    estado_a_notificar = copy.deepcopy(estado_guardado)
                    estado_a_notificar["_retain"] = False
                    estado_a_notificar.setdefault("fecha_recepcion", ahora_iso)
            except Exception:
                self.logger.exception(
                    "Error actualizando SensorManager al promover estado retenido."
                )

        self._notificar_callbacks(topic_origen, [estado_a_notificar])

    def _registrar_estado_retenido_o_vivo(self, topic, resultado_estado, retain):
        """
        Guarda estados retenidos con presencia=True como candidatos pendientes
        y los descarta si llega un evento vivo o una desconexión.
        """
        tipo_msg = str(resultado_estado.get("_categoria_mqtt") or "").strip()
        disp_id = self._normalizar_texto_identificador(
            resultado_estado.get("dispositivo_id")
            or resultado_estado.get("device_id")
            or getattr(self, "device_id", "")
        )

        if tipo_msg == "estado_dispositivo":
            evento_disp = str(resultado_estado.get("evento") or "").strip().lower()
            if evento_disp in {"dispositivo_desconectado", "esp32_desconectado", "device_disconnected"}:
                with self.lock:
                    for k in [k for k in self._estados_retenidos_pendientes if not disp_id or k[0] == disp_id]:
                        self._estados_retenidos_pendientes.pop(k, None)
                    for k in [k for k in self._telemetria_viva_canales if not disp_id or k[0] == disp_id]:
                        self._telemetria_viva_canales.pop(k, None)
            return None

        if tipo_msg not in {"estado_sensor", "evento_sensor"}:
            return None

        canal_id = self._normalizar_texto_identificador(
            resultado_estado.get("canal_id")
            or resultado_estado.get("channel_id")
            or resultado_estado.get("canal")
        )
        if not canal_id:
            return None

        clave_canal = (disp_id, canal_id)

        if not retain:
            with self.lock:
                self._estados_retenidos_pendientes.pop(clave_canal, None)
            return None

        if tipo_msg != "estado_sensor":
            return None

        if resultado_estado.get("presencia_fisica_detectada") is not True:
            with self.lock:
                self._estados_retenidos_pendientes.pop(clave_canal, None)
            return None

        ahora = time.monotonic()
        with self.lock:
            ts_viva = self._telemetria_viva_canales.get(clave_canal)
            if ts_viva is not None and (ahora - ts_viva) <= 15.0:
                self._estados_retenidos_pendientes.pop(clave_canal, None)
                return (topic, copy.deepcopy(resultado_estado))
            self._estados_retenidos_pendientes[clave_canal] = (
                topic,
                copy.deepcopy(resultado_estado)
            )
        return None

    def _validar_retenidos_con_telemetria(self, notificaciones, payload, retain):
        """Si llega telemetría fresca (retain=False), promueve candidatos retenidos de ese canal."""
        if retain:
            return

        claves = self._extraer_claves_canal_telemetria(notificaciones, payload)
        if not claves:
            return

        ahora = time.monotonic()
        a_promover = []
        with self.lock:
            for clave in claves:
                self._telemetria_viva_canales[clave] = ahora
                pend = self._estados_retenidos_pendientes.pop(clave, None)
                if pend is None and clave[1]:
                    for k_pend in list(self._estados_retenidos_pendientes.keys()):
                        if k_pend[1] == clave[1] and (
                            not k_pend[0] or not clave[0] or k_pend[0] == clave[0]
                        ):
                            pend = self._estados_retenidos_pendientes.pop(k_pend, None)
                            break
                if pend is not None:
                    a_promover.append(pend)

        for topic_ret, estado_ret in a_promover:
            self._promover_estado_retenido(topic_ret, estado_ret)

    # --------------------------------------------------
    # IDENTIFICAR TIPO DE MENSAJE
    # --------------------------------------------------

    def _clasificar_topico(self, topic):
        """
        Identifica automáticamente el tipo de mensaje según los tópicos
        declarados al inicio de la clase (o recibidos en configuración).
        """
        topic_normalizado = str(topic or "").strip()

        # Telemetría configurada explícitamente.
        if topic_normalizado == self.topico_telemetria:
            return "telemetria"

        # Tópicos de estado y eventos configurados.
        if topic_normalizado in self.topicos_estado:
            return self.topicos_estado[topic_normalizado]

        # Nunca convertir automáticamente un tópico desconocido
        # (o perteneciente a otra instancia) en telemetría o estado.
        return "desconocido"

    # --------------------------------------------------
    # NORMALIZAR IDENTIFICADORES
    # --------------------------------------------------

    @staticmethod
    def _normalizar_texto_identificador(valor):
        """Devuelve un identificador limpio o None si está vacío/no definido."""
        if valor is None:
            return None

        texto = str(valor).strip()
        if not texto or texto.lower() in {
            "none", "null", "unknown", "desconocido", "sin_identificar"
        }:
            return None

        return texto

    @staticmethod
    def _identificador_sensor_es_canal(sensor_id):
        """Evita aceptar nombres de GPIO/canal como identidad de sensor físico."""
        if not sensor_id:
            return False

        texto = str(sensor_id).strip().lower()
        if not texto:
            return False

        if texto in MQTTManager.IDENTIFICADORES_CANAL_GENERICOS:
            return True

        if texto.startswith((
            "entrada_analogica_gpio",
            "entrada_digital_gpio",
            "canal:",
        )):
            return True

        if re.fullmatch(r"(?:adc_)?gpio_?\d+", texto):
            return True

        return bool(re.search(r"(?:^|_)gpio_?\d+(?:_|$)", texto))

    def _es_identificador_de_canal(self, sensor_id):
        if not sensor_id:
            return False

        texto = str(sensor_id).strip().lower()
        if texto in self.identificadores_canal:
            return True

        return self._identificador_sensor_es_canal(texto)

    # --------------------------------------------------
    # PROCESAR MENSAJES DE ESTADO Y EVENTOS
    # --------------------------------------------------

    def _procesar_estado_evento(
        self,
        topic,
        payload,
        tipo_mensaje,
        retain
    ):
        """Clasifica estados sin confundir eventos/canales con presencia física."""
        if not payload:
            return []

        try:
            if isinstance(payload, (bytes, bytearray)):
                payload_texto = payload.decode("utf-8")
            elif isinstance(payload, str):
                payload_texto = payload
            else:
                self.logger.warning(
                    "Payload MQTT de tipo no admitido en el tópico: %s", topic
                )
                return []

            contenido = json.loads(payload_texto)
        except (UnicodeDecodeError, json.JSONDecodeError):
            self.logger.warning(
                "Mensaje JSON inválido en el tópico de control: %s", topic
            )
            return []

        if not isinstance(contenido, dict):
            self.logger.warning(
                "El mensaje de %s no contiene un objeto JSON.", topic
            )
            return []

        resultado = dict(contenido)
        resultado["_categoria_mqtt"] = tipo_mensaje
        resultado["_topic"] = topic
        resultado["_retain"] = bool(retain)

        if tipo_mensaje in {"estado_sensor", "evento_sensor", "estado_dispositivo"}:
            device_id_recibido = self._normalizar_texto_identificador(
                resultado.get("dispositivo_id")
                or resultado.get("device_id")
                or resultado.get("nodo")
            )

            # Si hay una identidad esperada configurada, exigimos que el
            # emisor la declare y coincida. No atribuimos mensajes anónimos.
            if self.device_id and device_id_recibido != self.device_id:
                self.logger.warning(
                    "Mensaje MQTT ignorado: dispositivo ausente o distinto "
                    "del dispositivo configurado (esperado=%s, recibido=%s).",
                    self.device_id,
                    device_id_recibido,
                )
                return []

            if device_id_recibido:
                # Se publica el nombre canónico nuevo y se conserva el alias
                # antiguo para consumidores que todavía esperan device_id.
                resultado["dispositivo_id"] = device_id_recibido
                resultado["device_id"] = device_id_recibido

        if tipo_mensaje in {"estado_sensor", "evento_sensor"}:
            sensor_id = self._normalizar_texto_identificador(
                resultado.get("sensor_id")
            )
            if self._es_identificador_de_canal(sensor_id):
                sensor_id = None
            resultado["sensor_id"] = sensor_id

            canal_id = resultado.get("channel_id")
            if canal_id is None:
                canal_id = resultado.get("canal_id")
            if canal_id is None:
                canal_id = resultado.get("canal")
            canal_id = self._normalizar_texto_identificador(canal_id)
            if canal_id is not None:
                resultado["canal_id"] = canal_id
                resultado["channel_id"] = canal_id
            else:
                resultado.pop("canal_id", None)

            evento_norm = str(resultado.get("evento") or "").strip().lower()
            estado_norm = str(
                resultado.get("estado_canal")
                or resultado.get("estado_conexion")
                or resultado.get("estado_deteccion")
                or resultado.get("estado")
                or ""
            ).strip().lower()

            sensor_id_txt = str(resultado.get("sensor_id") or "").strip().lower()
            sensor_id_es_canal = self._es_identificador_de_canal(
                sensor_id_txt
            )
            tipo_evento = str(resultado.get("tipo") or "").strip().lower()
            es_canal_sin_identidad = (
                not sensor_id_txt
                or sensor_id_es_canal
                or tipo_evento == "estado_canal"
            )

            if es_canal_sin_identidad:
                # El firmware Heltec publica una clasificación eléctrica
                # calibrada del canal (fuera_de_referencia / en_referencia).
                senal_electrica = resultado.get("senal_fuera_referencia")
                if not isinstance(senal_electrica, bool):
                    estado_electrico = str(
                        resultado.get("clasificacion_electrica") or ""
                    ).strip().lower()
                    if estado_electrico == "fuera_de_referencia":
                        senal_electrica = True
                    elif estado_electrico == "en_referencia":
                        senal_electrica = False
                if not isinstance(senal_electrica, bool):
                    if evento_norm == "canal_fuera_de_referencia":
                        senal_electrica = True
                    elif evento_norm == "canal_en_referencia":
                        senal_electrica = False
                if isinstance(senal_electrica, bool):
                    resultado["senal_detectada"] = senal_electrica

                # Eventos textuales genéricos (como "sensor_conectado") siguen
                # sin aceptarse por sí solos; solo se usa la señal calibrada o
                # un booleano explícito.
                senal = resultado.get("senal_detectada")
                if not isinstance(senal, bool):
                    actividad = resultado.get("actividad_detectada")
                    if isinstance(actividad, bool):
                        senal = actividad
                    elif evento_norm in {"canal_activo", "senal_detectada"} or estado_norm in {
                        "senal_detectada", "canal_activo"
                    }:
                        senal = True
                    elif evento_norm in {"canal_inactivo", "sin_senal"} or estado_norm in {
                        "sin_senal", "canal_inactivo"
                    }:
                        senal = False

                if isinstance(senal, bool):
                    resultado["senal_detectada"] = senal
                    resultado["estado_canal"] = "senal_detectada" if senal else "sin_senal"

                # Prioridad de presencia física del canal:
                # 1) booleano explícito de presencia, 2) clasificación eléctrica calibrada.
                presencia = resultado.get("presencia_fisica_detectada")
                if not isinstance(presencia, bool):
                    for clave_pres in ("sensor_presente", "presente"):
                        if isinstance(resultado.get(clave_pres), bool):
                            presencia = resultado[clave_pres]
                            break
                if not isinstance(presencia, bool) and isinstance(senal_electrica, bool):
                    presencia = senal_electrica

                if isinstance(presencia, bool):
                    resultado["presencia_fisica_detectada"] = presencia
                else:
                    resultado.pop("presencia_fisica_detectada", None)

                # Limpiar alias redundantes y conservar sensor_id en None
                # para no asumir identidad del componente sin confirmación.
                resultado.pop("presente", None)
                resultado.pop("sensor_presente", None)
                resultado.pop("conectado", None)
                if sensor_id_es_canal or not sensor_id_txt:
                    resultado.pop("sensor_id", None)

            else:
                # Con un ID candidato conservamos el evento original. La
                # confirmación de identidad y la interpretación de presencia
                # corresponden a SensorManager/IdentificadorSensores.
                presencia = resultado.get("presencia_fisica_detectada")
                if isinstance(presencia, bool):
                    resultado["presencia_fisica_detectada"] = presencia

            if not resultado.get("detalle") and resultado.get("motivo"):
                resultado["detalle"] = str(resultado["motivo"])

            # Evitar doble entrega cuando el firmware publica en espejo
            # sobre /estado y /eventos para la misma transición del canal.
            if not retain and isinstance(resultado.get("presencia_fisica_detectada"), bool):
                clave_canal = (
                    str(resultado.get("dispositivo_id") or ""),
                    str(resultado.get("canal_id") or ""),
                )
                ahora = time.monotonic()
                evento_actual = resultado.get("evento")
                presencia_actual = resultado.get("presencia_fisica_detectada")
                es_espejo = False
                previo_tipo = None
                with self.lock:
                    previo = self._ultimos_estados_canal.get(clave_canal)
                    if (
                        previo is not None
                        and previo[0] != tipo_mensaje
                        and previo[1] == evento_actual
                        and previo[2] is presencia_actual
                        and (ahora - previo[3]) < 2.0
                    ):
                        es_espejo = True
                        previo_tipo = previo[0]
                    else:
                        self._ultimos_estados_canal[clave_canal] = (
                            tipo_mensaje,
                            evento_actual,
                            presencia_actual,
                            ahora,
                        )
                if es_espejo:
                    self.logger.debug(
                        "Estado espejo MQTT omitido (%s duplicado de %s en %s).",
                        tipo_mensaje,
                        previo_tipo,
                        clave_canal[1],
                    )
                    return []

            self.logger.info(
                "Estado MQTT recibido: evento=%s, canal_id=%s, sensor_id=%s, "
                "senal=%s, presencia_fisica=%s, retain=%s",
                resultado.get("evento"),
                resultado.get("canal_id"),
                resultado.get("sensor_id"),
                resultado.get("senal_detectada"),
                resultado.get("presencia_fisica_detectada"),
                resultado.get("_retain"),
            )

        elif tipo_mensaje == "estado_dispositivo":
            estado_raw = str(
                resultado.get("estado")
                or resultado.get("status")
                or ""
            ).strip().lower()
            if not resultado.get("evento"):
                if estado_raw in {"offline", "desconectado", "disconnected"}:
                    resultado["evento"] = "dispositivo_desconectado"
                elif estado_raw in {"online", "conectado", "connected"}:
                    resultado["evento"] = "dispositivo_conectado"

            if estado_raw and not resultado.get("estado"):
                resultado["estado"] = estado_raw

            self.logger.info(
                "Estado del dispositivo recibido: estado=%s, device_id=%s",
                resultado.get("estado"),
                resultado.get("device_id"),
            )

        return [resultado]

    def _clave_paquete_mqtt(self, mensaje):
        """Clave acotada para reconocer retransmisiones QoS con DUP y packet-id."""
        mid = getattr(mensaje, "mid", None)
        if mid is None:
            return None
        payload = getattr(mensaje, "payload", b"")
        if isinstance(payload, str):
            payload = payload.encode("utf-8", errors="replace")
        elif not isinstance(payload, (bytes, bytearray)):
            payload = repr(payload).encode("utf-8", errors="replace")
        digest = hashlib.sha256(bytes(payload)).hexdigest()
        return (str(getattr(mensaje, "topic", "")), int(mid), digest)

    def _paquete_ya_procesado(self, mensaje):
        clave = self._clave_paquete_mqtt(mensaje)
        if clave is None:
            return False
        if getattr(mensaje, "dup", False) is True:
            with self.lock:
                return clave in self._set_paquetes_mqtt_procesados
        return False

    def _registrar_paquete_procesado(self, mensaje):
        clave = self._clave_paquete_mqtt(mensaje)
        if clave is None:
            return
        with self.lock:
            if clave in self._set_paquetes_mqtt_procesados:
                return
            self._set_paquetes_mqtt_procesados.add(clave)
            self._paquetes_mqtt_procesados.append(clave)
            if len(self._paquetes_mqtt_procesados) > 2000:
                vencida = self._paquetes_mqtt_procesados.pop(0)
                self._set_paquetes_mqtt_procesados.discard(vencida)

    # --------------------------------------------------
    # RECIBIR MENSAJES
    # --------------------------------------------------

    def _al_recibir_mensaje(
        self,
        client,
        userdata,
        mensaje
    ):

        try:

            if self._paquete_ya_procesado(mensaje):
                self.logger.debug(
                    "Retransmisión MQTT QoS ignorada: topic=%s, mid=%s",
                    getattr(mensaje, "topic", ""),
                    getattr(mensaje, "mid", None)
                )
                return

            tipo_mensaje = self._clasificar_topico(
                mensaje.topic
            )

            # Descartar tópicos que no pertenecen al protocolo.
            if tipo_mensaje == "desconocido":

                self.logger.warning(
                    "Mensaje MQTT ignorado: tópico no reconocido (%s).",
                    mensaje.topic
                )

                return

            # ------------------------------------------
            # TELEMETRÍA
            # ------------------------------------------

            if tipo_mensaje == "telemetria":

                obtener_pendientes = getattr(
                    self.sensor_manager,
                    "obtener_lecturas_sin_asignar",
                    None
                )
                pendientes_antes = []
                if callable(obtener_pendientes):
                    try:
                        pendientes_antes = obtener_pendientes() or []
                    except Exception:
                        self.logger.exception(
                            "No se pudieron consultar las lecturas pendientes antes del procesamiento."
                        )

                resultados = self.sensor_manager.procesar_mensaje(
                    mensaje.topic,
                    mensaje.payload
                ) or []

                # SensorManager conserva las lecturas sin identidad física,
                # pero deliberadamente no las devuelve en `resultados`.
                # Detectamos las nuevas entradas persistidas para notificarlas
                # a Telegram sin asignarlas a ningún sensor físico.
                pendientes_nuevas = []
                if callable(obtener_pendientes):
                    try:
                        pendientes_despues = obtener_pendientes() or []
                        claves_anteriores = {
                            (
                                str(item.get("dispositivo_id") or item.get("device_id") or ""),
                                str(item.get("canal_id") or item.get("channel_id") or ""),
                                str(item.get("lectura_id") or "")
                            )
                            for item in pendientes_antes
                            if isinstance(item, dict)
                        }
                        for item in pendientes_despues:
                            if not isinstance(item, dict):
                                continue
                            clave = (
                                str(item.get("dispositivo_id") or item.get("device_id") or ""),
                                str(item.get("canal_id") or item.get("channel_id") or ""),
                                str(item.get("lectura_id") or "")
                            )
                            if clave[2] and clave not in claves_anteriores:
                                pendientes_nuevas.append(item)
                    except Exception:
                        self.logger.exception(
                            "No se pudieron identificar las nuevas lecturas sin asignar."
                        )

                if resultados or pendientes_nuevas:
                    self._registrar_paquete_procesado(mensaje)

                # Se envían juntos los registros identificados y los pendientes.
                # Telegram decide la ruta de cada uno; los pendientes solo pueden
                # entrar al modo experimental del canal configurado.
                notificaciones = list(resultados) + pendientes_nuevas
                if notificaciones:
                    if not getattr(mensaje, "retain", False):
                        self._validar_retenidos_con_telemetria(
                            notificaciones,
                            mensaje.payload,
                            False
                        )
                    self.logger.debug(
                        "Telemetría desde %s: %s identificadas y %s sin asignar.",
                        mensaje.topic,
                        len(resultados),
                        len(pendientes_nuevas)
                    )
                    self._notificar_callbacks(
                        mensaje.topic,
                        notificaciones
                    )

                return

            # ------------------------------------------
            # ESTADOS Y EVENTOS
            # ------------------------------------------

            resultados = self._procesar_estado_evento(
                mensaje.topic,
                mensaje.payload,
                tipo_mensaje,
                getattr(mensaje, "retain", False)
            )

            if not resultados:
                return

            estados_guardados = []

            for resultado_estado in resultados:

                if not isinstance(resultado_estado, dict):

                    self.logger.warning(
                        "Se omitió un registro de estado MQTT inválido en %s.",
                        mensaje.topic
                    )

                    continue

                if hasattr(
                    self.sensor_manager,
                    "procesar_estado_mqtt"
                ):

                    estado_guardado = self.sensor_manager.procesar_estado_mqtt(
                        mensaje.topic,
                        resultado_estado,
                        retain=getattr(mensaje, "retain", False)
                    )

                else:

                    estado_guardado = resultado_estado

                if isinstance(estado_guardado, dict):

                    estados_guardados.append(
                        estado_guardado
                    )

                elif estado_guardado is True:

                    estados_guardados.append(
                        resultado_estado
                    )

            if estados_guardados:

                self._notificar_callbacks(
                    mensaje.topic,
                    estados_guardados
                )

            retain_estado = bool(getattr(mensaje, "retain", False))
            for resultado_estado in resultados:
                if not isinstance(resultado_estado, dict):
                    continue
                pendiente_inmediato = self._registrar_estado_retenido_o_vivo(
                    mensaje.topic,
                    resultado_estado,
                    retain_estado
                )
                if pendiente_inmediato is not None:
                    self._promover_estado_retenido(
                        pendiente_inmediato[0],
                        pendiente_inmediato[1]
                    )
                self._registrar_paquete_procesado(mensaje)

        except Exception:

            self.logger.exception(
                "Error procesando un mensaje MQTT."
            )

    # --------------------------------------------------
    # PUBLICAR MENSAJE
    # --------------------------------------------------

    def publicar(
        self,
        topico,
        mensaje,
        qos=1,
        retain=False
    ):

        if not self.habilitado or not self.esta_conectado():

            self.logger.warning(
                "No se puede publicar: MQTT no está conectado."
            )

            return False

        if (
            not isinstance(topico, str)
            or not topico.strip()
            or "+" in topico
            or "#" in topico
            or "\x00" in topico
        ):

            self.logger.error(
                "No se puede publicar: el tópico no es válido."
            )

            return False

        if type(qos) is not int or qos not in (0, 1, 2):

            self.logger.error(
                "No se puede publicar: QoS inválido."
            )

            return False

        if type(retain) is not bool:

            self.logger.error(
                "No se puede publicar: retain debe ser booleano."
            )

            return False

        if not isinstance(mensaje, (str, bytes, bytearray)):

            self.logger.error(
                "No se puede publicar: el mensaje debe ser texto o bytes."
            )

            return False

        try:

            resultado = self.client.publish(
                topico,
                mensaje,
                qos=qos,
                retain=retain
            )

            if resultado.rc != mqtt.MQTT_ERR_SUCCESS:

                self.logger.error(
                    "Error publicando en %s. Código: %s",
                    topico,
                    resultado.rc
                )

                return False

            return True

        except Exception:

            self.logger.exception(
                "Error al publicar un mensaje MQTT."
            )

            return False

    # --------------------------------------------------
    # ESTADO DE CONEXIÓN
    # --------------------------------------------------

    def esta_conectado(self):

        with self.lock:
            return self.conectado

    # --------------------------------------------------
    # CERRAR CONEXIÓN
    # --------------------------------------------------

    def cerrar(self):

        if not self.habilitado or self.client is None:
            return

        with self.lock:

            if not self.iniciado:
                return

            self.cerrando = True

        try:

            self.client.disconnect()

        except Exception:

            self.logger.exception(
                "Error al desconectar el cliente MQTT."
            )

        finally:

            try:

                self.client.loop_stop()

            except Exception:

                self.logger.exception(
                    "Error al detener el bucle MQTT."
                )

            with self.lock:

                self.conectado = False
                self.iniciado = False
                self.callbacks_mensaje.clear()
                self._ultimos_estados_canal.clear()
                self._estados_retenidos_pendientes.clear()
                self._telemetria_viva_canales.clear()
                self.telegram_manager = None

            self.logger.info(
                "Cliente MQTT cerrado."
            )
