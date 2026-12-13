import asyncio
import copy
import html
import json
import logging
import math
import os
import random
import re
import tempfile
import threading
import time
import unicodedata
import uuid

try:
    from google.genai import types as genai_types
except ImportError:
    genai_types = None

from datetime import datetime, timezone
from pathlib import Path

from telegram import Update
from telegram.constants import ParseMode

from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters
)


ESPECIFICACIONES_SENSOR_MAYRIN = (
    "📋 <b>Especificaciones del sensor compatible con Mayrin:</b>\n"
    "• <b>Función:</b> Debe ser un <b>sensor de entrada</b> que mida una magnitud física "
    "(no actuadores ni emisores como LED, láser, buzzers o relés).\n"
    "• <b>Tipo de señal:</b> Preferiblemente salida <b>analógica continua</b> (pines <code>AO</code> o <code>S</code>). "
    "Los interruptores binarios (<code>ON/OFF</code>) o sensores de muestreo rápido (audio/pulso cardíaco) "
    "no entregan una magnitud física continua en este canal.\n"
    "• <b>Voltaje:</b> Alimentación y señal máxima de <b>3.3 V</b> (nunca conectar 5 V directos al ESP32).\n"
    "• <b>Conexión:</b> Salida conectada al pin <b>GPIO32</b> (ADC1 con resistencia <i>pulldown</i> de 47 kΩ a GND; "
    "referencia desconectado ~142–147 mV).\n\n"
    "📷 <i>Recuerda: puedes enviar una foto del módulo en cualquier pregunta (1/9 a 9/9) para analizarlo.</i>"
)


class TelegramManager:

    COOLDOWN_ALERTA_SEGUNDOS = 25
    COOLDOWN_SOLICITUD_CONEXION_SEGUNDOS = 30

    def __init__(
        self,
        config,
        ai_manager,
        memory_manager,
        auth_manager,
        mqtt_manager=None,
        identificador_sensores=None,
        datasheet_manager=None,
        sensor_manager=None
    ):

        self.logger = logging.getLogger(
            "Mayrin.TelegramManager"
        )

        # Evitar que httpx imprima en consola la URL con el token del bot
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("httpx2").setLevel(logging.WARNING)

        self.config = config.get("telegram", {})

        self.ai_manager = ai_manager
        self.memory_manager = memory_manager
        self.auth_manager = auth_manager
        self.mqtt_manager = mqtt_manager

        self.sensor_manager = (
            sensor_manager
            or getattr(
                self.ai_manager,
                "sensor_manager",
                None
            )
        )

        self.identificador_sensores = (
            identificador_sensores
            or getattr(
                self.ai_manager,
                "identificador_sensores",
                None
            )
        )

        self.habilitado = self.config.get(
            "habilitado",
            True
        )

        self.token = self.config.get("token")
        self.timeout = self.config.get("timeout", 30)

        self.application = None
        self.hilo = None
        self.loop = None

        self.detener_evento = threading.Event()
        self.inicio_evento = threading.Event()

        self.lock = threading.RLock()
        self.locks_usuarios = {}

        self.monitoreo_usuarios = set()
        self.chats_usuarios = {}

        self.esperando_sensor = set()
        self.esperando_identificacion = set()

        # Usuarios consultando detalles técnicos en la opción 2.
        self.esperando_consulta_sensor = {}

        # Usuarios a los que se les preguntó si desean abrir la opción 7 tras validar conversión.
        self.esperando_confirmacion_tiempo_real = set()

        # Cuestionarios técnicos de identificación (opción 1), independientes por usuario.
        self.sesiones_identificacion = {}

        # Flujos interactivos de identificación/verificación cuando se conecta un sensor.
        self.flujos_confirmacion_sensor = {}

        # Estado del sensor único activo conectado al controlador (paradigma de canal único).
        self.sensor_activo = {
            "conectado": False,
            "sensor_id": "",
            "datos_sensor": {},
            "identificacion_confirmada": False,
            "conversion_lista": False,
            "referencia": "",
            "fabricante": "",
            "magnitud": "",
            "unidad_salida": "",
            "perfil_tecnico": None,
            "modelo_conversion": None,
            "ultima_lectura_raw": None,
            "ultima_unidad_raw": "",
            "ultima_lectura_fecha": None,
            "device_id": "",
            "channel_id": "",
            "canal_id": "",
            "origen_ultima_lectura": ""
        }

        # Último perfil confirmado antes de una desconexión (por si reconecta el mismo sensor).
        self.ultimo_sensor_confirmado = None

        # Seguimiento de estado operativo.
        self.estados_conexion_sensores = {}
        self.estados_conexion_dispositivos = {}
        self.ultimas_alertas_conexion = {}
        self.ultimas_solicitudes_conexion = {}

        # Estados MQTT anteriores al arranque no se consideran presencia actual.
        self.inicio_sesion_utc = datetime.now(timezone.utc)

        # Presencia física detectada en el canal, separada de la identidad.
        self.presencia_sensor_controlador = False
        self.datos_presencia_sensor = {}
        # Evita repetir el aviso al volver al menú después de responder "no".
        self.usuarios_aviso_sensor_conectado = set()

        configuracion_evidencias = config.get("sensores", {})
        self.dispositivo_defecto = str(
            configuracion_evidencias.get("dispositivo_defecto")
            or configuracion_evidencias.get("device_id_defecto")
            or "mayrin_heltec_01"
        ).strip()
        self.canal_defecto = str(
            configuracion_evidencias.get("canal_defecto")
            or configuracion_evidencias.get("channel_id_defecto")
            or "heltec_gpio32_adc"
        ).strip()
        self.umbral_antiguedad_lectura_segundos = configuracion_evidencias.get(
            "umbral_antiguedad_lectura_segundos", 30
        )
        try:
            self.umbral_antiguedad_lectura_segundos = max(
                0, float(self.umbral_antiguedad_lectura_segundos)
            )
        except (TypeError, ValueError):
            self.umbral_antiguedad_lectura_segundos = 30.0
        directorio_evidencias = configuracion_evidencias.get(
            "directorio_evidencias",
            "evidencias_sensores"
        )
        self.directorio_evidencias = Path(directorio_evidencias)

        if not self.directorio_evidencias.is_absolute():
            self.directorio_evidencias = (
                Path(__file__).resolve().parent
                / self.directorio_evidencias
            )

        self.directorio_evidencias.mkdir(
            parents=True,
            exist_ok=True
        )

        self.limite_adjunto_bytes = int(
            configuracion_evidencias.get(
                "tamano_maximo_adjunto_mb",
                15
            )
        ) * 1024 * 1024

        self.datasheet_manager = (
            datasheet_manager
            or getattr(
                self.ai_manager,
                "datasheet_manager",
                None
            )
        )

        # Operaciones administrativas pendientes.
        self.acciones_admin_pendientes = {}

        configuracion_sensores = config.get(
            "sensores",
            {}
        )

        ruta_fichas = configuracion_sensores.get(
            "archivo_fichas",
            "fichas_sensores.json"
        )

        self.archivo_fichas = Path(ruta_fichas)

        if not self.archivo_fichas.is_absolute():
            self.archivo_fichas = (
                Path(__file__).resolve().parent
                / self.archivo_fichas
            )

        self.archivo_fichas.parent.mkdir(
            parents=True,
            exist_ok=True
        )

        self.fichas_sensores = {}

        self.error_inicio = None
        self.callback_registrado = False
        self._ids_lecturas_mqtt_recientes = []
        self._set_lecturas_mqtt_recientes = set()

        self._cargar_fichas()
        pass  # [MAYRIN_INICIO_NO_ASIGNADO] Inicio limpio en No asignado hasta confirmar en Telegram

        # SensorManager puede notificar a Telegram cuando llegan lecturas MQTT.
        # El vínculo se establece aquí, sin trasladar la lógica de telemetría.
        if (
            self.sensor_manager is not None
            and hasattr(self.sensor_manager, "conectar_telegram")
        ):
            self.sensor_manager.conectar_telegram(self)

        if self.habilitado and not self.token:
            raise ValueError(
                "Falta configurar el token de Telegram."
            )

        self.logger.info(
            "TelegramManager inicializado."
        )

    # --------------------------------------------------
    # NORMALIZAR TEXTO
    # --------------------------------------------------

    def _normalizar(self, texto):

        texto = str(texto).strip().lower()

        texto = unicodedata.normalize(
            "NFD",
            texto
        )

        texto = "".join(
            caracter
            for caracter in texto
            if unicodedata.category(caracter) != "Mn"
        )

        return texto

    # --------------------------------------------------
    # PUBLICAR MENSAJES PARA EL OLED
    # --------------------------------------------------

    def _publicar_oled(self, tipo, contenido):

        if self.mqtt_manager is None:
            return False

        if (
            not isinstance(contenido, str)
            or not contenido.strip()
        ):
            return False

        mqtt_cfg = self.config.get("mqtt") if isinstance(self.config, dict) else None
        if not isinstance(mqtt_cfg, dict) or not mqtt_cfg:
            mm_cfg = getattr(self.mqtt_manager, "config", None)
            if isinstance(mm_cfg, dict):
                mqtt_cfg = mm_cfg.get("mqtt") if isinstance(mm_cfg.get("mqtt"), dict) else mm_cfg
        if not isinstance(mqtt_cfg, dict) or not mqtt_cfg:
            try:
                from config import cargar_configuracion
                mqtt_cfg = cargar_configuracion().get("mqtt") or {}
            except Exception:
                mqtt_cfg = {}

        topicos_cfg = mqtt_cfg.get("topicos") or {}
        sufijo = str(
            mqtt_cfg.get("sufijo_instancia")
            or getattr(self.mqtt_manager, "sufijo_instancia", "")
            or os.getenv("MQTT_SUFIJO_INSTANCIA", "")
        ).strip()
        if sufijo and not sufijo.startswith("/"):
            sufijo = f"/{sufijo}"

        def _con_sufijo(base):
            if sufijo and not base.endswith(sufijo):
                return f"{base}{sufijo}"
            return base

        topico_in = _con_sufijo(
            topicos_cfg.get("oled_entrada")
            or os.getenv("MQTT_TOPIC_OLED_ENTRADA", "").strip()
            or "mayrin/heltec/telegram/entrada"
        )
        topico_out = _con_sufijo(
            topicos_cfg.get("oled_respuesta")
            or os.getenv("MQTT_TOPIC_OLED_RESPUESTA", "").strip()
            or "mayrin/heltec/ia/respuesta"
        )

        topicos = {
            "telegram_entrada": topico_in,
            "telegram_salida": topico_out,
            "ia_respuesta": topico_out,
        }

        topico = topicos.get(tipo)

        if topico is None:
            self.logger.error(
                "Tipo de mensaje OLED no reconocido: %s",
                tipo
            )
            return False

        if not self.mqtt_manager.esta_conectado():
            self.logger.warning(
                "No se publicó el mensaje OLED: MQTT desconectado."
            )
            return False

        texto_oled = contenido.strip()
        if len(texto_oled) > 900:
            texto_oled = texto_oled[:897] + "..."

        paquete = {
            "tipo": tipo,
            "texto": texto_oled,
            "timestamp": datetime.now(
                timezone.utc
            ).isoformat()
        }

        try:

            payload = json.dumps(
                paquete,
                ensure_ascii=False
            )

            publicado = self.mqtt_manager.publicar(
                topico=topico,
                mensaje=payload,
                qos=0,
                retain=False
            )

            if publicado:
                self.logger.info(
                    "Mensaje enviado al OLED mediante MQTT: %s (topico=%s, qos=0)",
                    tipo,
                    topico
                )
                return True

            self.logger.warning(
                "No se pudo publicar el mensaje OLED: %s",
                tipo
            )

            return False

        except Exception:

            self.logger.exception(
                "Error publicando mensaje para el OLED."
            )

            return False

    # --------------------------------------------------
    # LIMPIAR FORMATO PARA OLED
    # --------------------------------------------------

    def _texto_plano_oled(self, contenido):

        texto = str(contenido)

        texto = re.sub(
            r"<\s*br\s*/?\s*>",
            "\n",
            texto,
            flags=re.IGNORECASE
        )

        texto = re.sub(
            r"</\s*(p|div|li|h[1-6])\s*>",
            "\n",
            texto,
            flags=re.IGNORECASE
        )

        texto = re.sub(r"<[^>]*>", "", texto)
        texto = html.unescape(texto)

        texto = re.sub(
            r"\*\*(.*?)\*\*",
            r"\1",
            texto,
            flags=re.DOTALL
        )

        texto = re.sub(
            r"(?<!\*)\*([^*]+)\*(?!\*)",
            r"\1",
            texto
        )

        texto = re.sub(
            r"`([^`]+)`",
            r"\1",
            texto
        )

        return texto.strip()

    # --------------------------------------------------
    # ENVIAR RESPUESTA DE TELEGRAM Y PUBLICAR EN OLED
    # --------------------------------------------------

    async def _responder_telegram(
        self,
        update,
        contenido,
        **kwargs
    ):

        if update is None or update.message is None:
            return None

        resultado = await update.message.reply_text(
            contenido,
            **kwargs
        )

        self._publicar_oled(
            "telegram_salida",
            self._texto_plano_oled(contenido)
        )

        return resultado

    # --------------------------------------------------
    # NORMALIZAR IDENTIFICADOR
    # --------------------------------------------------

    def _normalizar_id_sensor(self, sensor_id):

        texto = self._normalizar(sensor_id)

        texto = re.sub(
            r"[^a-z0-9]+",
            "_",
            texto
        )

        return texto.strip("_")

    # --------------------------------------------------
    # BUSCAR FICHA DE SENSOR
    # --------------------------------------------------

    def _es_canal_virtual(self, identificador):
        """Detecta nombres de canales/entradas, nunca identidades físicas."""
        normalizado = self._normalizar_id_sensor(identificador)
        if not normalizado:
            return True

        aliases = {
            "entrada_adc", "canal_adc", "canal_analogico", "canal_activo",
            "entrada_analogica", "adc", "gpio", "adc_gpio",
        }
        return bool(
            normalizado in aliases
            or re.fullmatch(r"gpio_?\d+", normalizado)
            or re.fullmatch(r"adc_gpio_?\d+", normalizado)
            or re.fullmatch(r"canal_?(?:adc_?)?\d+", normalizado)
            or re.search(r"(?:^|_)gpio_?\d+(?:_|$)", normalizado)
            or normalizado.endswith("_adc")
            or normalizado.startswith("canal_")
            or normalizado.startswith("entrada_analogica_gpio")
            or normalizado.startswith("entrada_digital_gpio")
            or normalizado.startswith("adc_gpio")
            or normalizado.startswith("gpio_")
        )

    def _identificacion_fisica_confirmada(self, sensor_id):
        """Solo acepta el booleano True explícito del validador de identidad."""
        if self._es_canal_virtual(sensor_id):
            return False

        identificador = self._obtener_identificador_sensores()
        if identificador is None:
            return False

        try:
            return identificador.esta_confirmado(str(sensor_id).strip()) is True
        except Exception:
            self.logger.exception(
                "No se pudo verificar la identidad física de %s.",
                sensor_id
            )
            return False

    def _resolver_sensor_id_mqtt(self, identificador_mqtt):
        """
        Resuelve un identificador de telemetría a una unidad física únicamente
        si el usuario confirmó previamente esa asociación.
        """
        candidato = str(identificador_mqtt or "").strip()
        if not candidato or self._es_canal_virtual(candidato):
            return None

        identificador = self._obtener_identificador_sensores()
        if identificador is None:
            return None

        coincidencias = []
        try:
            registros = identificador.obtener_identificaciones()
            for sensor_id, registro in registros.items():
                if (
                    not isinstance(registro, dict)
                    or not identificador.esta_confirmado(sensor_id)
                ):
                    continue
                confirmacion = registro.get("identificacion_confirmada", {})
                datos = (
                    confirmacion.get("datos", {})
                    if isinstance(confirmacion, dict)
                    else {}
                )
                if not isinstance(datos, dict):
                    continue
                id_vinculado = str(
                    datos.get("id_candidato_mqtt") or ""
                ).strip()
                if id_vinculado and id_vinculado == candidato:
                    coincidencias.append(str(sensor_id))

        except Exception:
            self.logger.exception(
                "No se pudo resolver el identificador MQTT %s.",
                candidato
            )
            return None

        return coincidencias[0] if len(coincidencias) == 1 else None

    def _limpiar_vinculo_mqtt_sensor(self, sensor_id):
        """
        Elimina el id_candidato_mqtt asociado a un sensor tras su desconexión
        para que futuras reconexiones en el mismo puerto no hereden su identidad.
        """
        sid_objetivo = str(sensor_id or "").strip()
        if not sid_objetivo:
            return False

        identificador = self._obtener_identificador_sensores()
        if identificador is None:
            return False

        modificado = False
        try:
            registros = identificador.obtener_identificaciones()
            if isinstance(registros, dict):
                for sid_reg, registro in registros.items():
                    if str(sid_reg).strip() != sid_objetivo or not isinstance(registro, dict):
                        continue
                    confirmacion = registro.get("identificacion_confirmada")
                    datos = confirmacion.get("datos") if isinstance(confirmacion, dict) else None
                    if isinstance(datos, dict) and "id_candidato_mqtt" in datos:
                        datos.pop("id_candidato_mqtt", None)
                        modificado = True

            if modificado:
                for metodo_guardar in (
                    "_guardar_identificaciones",
                    "_guardar_datos",
                    "guardar_identificaciones",
                    "guardar",
                ):
                    fn = getattr(identificador, metodo_guardar, None)
                    if callable(fn):
                        fn()
                        break
        except Exception:
            self.logger.exception(
                "No se pudo limpiar el vínculo MQTT del sensor %s tras desconexión.",
                sid_objetivo,
            )
        return modificado

    def _obtener_ficha_sensor(self, sensor_id, pin=None):
        """
        Obtiene únicamente una ficha vinculada explícitamente a la unidad física.
        No utiliza GPIO, canal, nombre ni referencia de modelo como identidad.
        """
        identificador = str(sensor_id or "").strip()
        if not identificador or self._es_canal_virtual(identificador):
            return None

        fichas = self._obtener_fichas()
        ficha = fichas.get(identificador)
        if isinstance(ficha, dict):
            sensor_id_ficha = str(ficha.get("sensor_id") or "").strip()
            if sensor_id_ficha == identificador:
                return ficha

        for clave, candidata in fichas.items():
            if not isinstance(candidata, dict):
                continue
            if str(clave).strip() == identificador:
                if str(candidata.get("sensor_id") or "").strip() == identificador:
                    return candidata

        return None

    def _obtener_ficha_modelo(self, referencia):
        """Busca documentación compartida por referencia/modelo, nunca por GPIO."""
        clave = str(referencia or "").strip()
        if not clave:
            return None

        fichas = self._obtener_fichas()
        normalizada = self._normalizar_id_sensor(clave)

        for ficha in fichas.values():
            if not isinstance(ficha, dict):
                continue
            if ficha.get("sensor_id"):
                continue
            referencia_ficha = (
                ficha.get("referencia")
                or ficha.get("modelo")
                or ""
            )
            if self._normalizar_id_sensor(referencia_ficha) == normalizada:
                return ficha

        return None

    # --------------------------------------------------
    # NOMBRE LEGIBLE
    # --------------------------------------------------

    def _nombre_legible_sensor(self, sensor):

        with self.lock:
            if (
                self.sensor_activo.get("conectado")
                and self.sensor_activo.get("identificacion_confirmada")
                and self.sensor_activo.get("referencia")
            ):
                return (
                    str(self.sensor_activo["referencia"]),
                    self._obtener_ficha_modelo(self.sensor_activo["referencia"])
                )

        sensor_id = str(
            sensor.get(
                "sensor_id",
                "sensor_desconocido"
            )
        )
        pin = sensor.get("gpio") or sensor.get("pin")

        ficha = self._obtener_ficha_sensor(
            sensor_id,
            pin=pin
        )

        if ficha:

            nombre = (
                ficha.get("referencia")
                or ficha.get("nombre")
                or sensor_id
            )

            return str(nombre), ficha

        nombre = (
            sensor_id
            .replace("_", " ")
            .replace("/", " ")
        )

        return nombre.capitalize(), None

    # --------------------------------------------------
    # BLOQUEO POR USUARIO
    # --------------------------------------------------

    def _obtener_lock_usuario(self, usuario_id):

        usuario_id = str(usuario_id)

        with self.lock:

            if usuario_id not in self.locks_usuarios:
                self.locks_usuarios[usuario_id] = (
                    asyncio.Lock()
                )

            return self.locks_usuarios[usuario_id]

    # --------------------------------------------------
    # CARGAR FICHAS
    # --------------------------------------------------

    def _cargar_fichas(self):

        with self.lock:

            if not self.archivo_fichas.exists():
                return

            try:

                with open(
                    self.archivo_fichas,
                    "r",
                    encoding="utf-8"
                ) as archivo:

                    datos = json.load(archivo)

                if not isinstance(datos, dict):
                    raise ValueError(
                        "El archivo de fichas debe contener un objeto JSON."
                    )

                self.fichas_sensores = datos

                self.logger.info(
                    "Fichas de sensores cargadas correctamente."
                )

            except (
                OSError,
                json.JSONDecodeError,
                ValueError
            ):

                self.logger.exception(
                    "No se pudieron cargar las fichas de sensores."
                )

                self.fichas_sensores = {}

    def _restaurar_modelo_experimental_desde_fichas(self):
        """Restaura solo el modelo experimental; nunca restaura presencia física."""
        candidatos = []
        with self.lock:
            fichas = copy.deepcopy(self.fichas_sensores)

        for clave, ficha in fichas.items():
            if not isinstance(ficha, dict):
                continue
            modelo = ficha.get("modelo_conversion_experimental")
            if not isinstance(modelo, dict):
                continue
            valido, _ = self._validar_modelo_conversion(modelo)
            if not valido:
                continue
            canal = ficha.get("canal_experimental") or {}
            if not isinstance(canal, dict):
                canal = {}
            candidatos.append((
                str(ficha.get("fecha_modelo_experimental") or ""),
                str(ficha.get("referencia") or ficha.get("nombre") or clave),
                str(ficha.get("fabricante") or ""),
                copy.deepcopy(modelo),
                copy.deepcopy(canal),
                copy.deepcopy(ficha.get("datos_tecnicos_datasheet") or {})
            ))

        if not candidatos:
            return False

        _, referencia, fabricante, modelo, canal, perfil = sorted(
            candidatos, key=lambda item: item[0]
        )[-1]
        device_id = str(canal.get("device_id") or self.dispositivo_defecto).strip()
        channel_id = str(canal.get("channel_id") or self.canal_defecto).strip()
        with self.lock:
            self.sensor_activo.update({
                "conectado": False,
                "sensor_id": "",
                "identificacion_confirmada": False,
                "conversion_lista": True,
                "referencia": referencia,
                "fabricante": fabricante,
                "magnitud": str(modelo.get("magnitud") or "Magnitud física"),
                "unidad_salida": str(modelo.get("unidad_salida") or ""),
                "perfil_tecnico": perfil,
                "modelo_conversion": modelo,
                "device_id": device_id,
                "channel_id": channel_id,
                "canal_id": channel_id,
                "datos_sensor": {
                    "device_id": device_id,
                    "channel_id": channel_id,
                    "origen": "modelo_experimental_restaurado"
                },
                "ultima_lectura_raw": None,
                "ultima_unidad_raw": "",
                "ultima_lectura_fecha": None,
                "origen_ultima_lectura": ""
            })
            self.ultimo_sensor_confirmado = None

        self.logger.info(
            "Modelo experimental %s restaurado para %s/%s; presencia física no restaurada.",
            referencia, device_id, channel_id
        )
        return True

    # --------------------------------------------------
    # GUARDAR FICHAS
    # --------------------------------------------------

    def _guardar_fichas(self):

        temporal = None

        try:

            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.archivo_fichas.parent,
                prefix=f"{self.archivo_fichas.name}.",
                suffix=".tmp",
                delete=False
            ) as archivo:

                temporal = Path(archivo.name)

                json.dump(
                    self.fichas_sensores,
                    archivo,
                    ensure_ascii=False,
                    indent=4
                )

                archivo.flush()
                os.fsync(archivo.fileno())

            os.replace(
                temporal,
                self.archivo_fichas
            )

        except Exception:

            if temporal is not None:

                try:

                    if temporal.exists():
                        temporal.unlink()

                except OSError:

                    self.logger.warning(
                        "No se pudo eliminar el archivo temporal de fichas."
                    )

            raise

    # --------------------------------------------------
    # HELPERS DE RESILIENCIA ANTE ERRORES 503 / 429 DE GEMINI
    # --------------------------------------------------

    def _clasificar_error_gemini(self, exc):
        """Clasifica errores para decidir qué mensaje de respaldo mostrar."""
        texto = f"{type(exc).__name__}: {exc}".upper()

        if (
            "429" in texto
            or "RESOURCE_EXHAUSTED" in texto
            or "QUOTA" in texto
        ):
            return "cuota"

        if any(
            indicador in texto
            for indicador in (
                "503",
                "UNAVAILABLE",
                "HIGH DEMAND",
                "OVERLOADED",
                "500",
                "502",
                "504",
                "DEADLINE_EXCEEDED",
                "TIMEOUT",
                "TIMED OUT"
            )
        ):
            return "saturado"

        return "otro"

    # --------------------------------------------------
    # VALIDACIÓN DE SENTIDO TÉCNICO (ANTI-BASURA / LOCAL + IA)
    # --------------------------------------------------

    def _validar_entrada_sensor_ia(
        self,
        campo,
        pregunta_contexto,
        respuesta_usuario
    ):
        """
        Evalúa primero con reglas léxicas y deterministas locales (ahorrando
        cuota de Gemini en entradas técnicas obvias) y consulta a Gemini solo
        cuando el texto libre requiere interpretación semántica.
        """
        texto = str(respuesta_usuario or "").strip()
        norm = self._normalizar(texto)

        if not texto:
            return False, "La respuesta está vacía."

        if campo == "sensor_conectado" and norm in {"si", "no", "si hay", "no hay"}:
            return True, ""

        alfanumericos = re.sub(r"[^a-z0-9]", "", norm)
        if len(alfanumericos) < 2:
            return (
                False,
                f"«{texto}» no es una respuesta válida ni aporta información técnica sobre el sensor."
            )

        if len(set(alfanumericos)) == 1 and len(alfanumericos) >= 2:
            return (
                False,
                f"«{texto}» parece una entrada de prueba sin significado técnico."
            )

        # Validaciones locales rápidas (0 llamadas a Gemini)
        if campo in {"referencia", "referencia_registrada"}:
            if re.search(r"[a-z]", norm) and re.search(r"[0-9]", norm):
                return True, ""
            if len(norm.split()) >= 2 and len(alfanumericos) >= 4:
                return True, ""

        if campo == "tipo_senal":
            palabras_senal = {
                "analogica", "analogico", "digital", "i2c", "spi",
                "uart", "serial", "onewire", "1wire", "pwm", "voltaje",
                "corriente", "420ma", "ratiometrica", "ratiometrico"
            }
            if any(p in alfanumericos or p in norm for p in palabras_senal):
                return True, ""

        if campo in {"pines", "cantidad_pines"}:
            if re.search(r"(gpio|pin|a\d+|d\d+|vcc|gnd|vin|3\.3|5v|\d+\s*pin)", norm):
                return True, ""

        if campo in {"lecturas", "datos_conversion"}:
            if re.search(r"[-+]?\d+(?:[.,]\d+)?", norm):
                return True, ""

        if campo == "magnitud":
            magnitudes_comunes = {
                "temperatura", "humedad", "presion", "campo", "magnetico",
                "gauss", "tesla", "luz", "iluminancia", "distancia", "nivel",
                "caudal", "flujo", "corriente", "voltaje", "tension", "ph",
                "turbidez", "gas", "co2", "aceleracion", "giroscopio", "fuerza",
                "peso", "masa", "sonido", "ruido", "velocidad", "proximidad"
            }
            if any(m in norm for m in magnitudes_comunes):
                return True, ""

        if campo == "registro_manual":
            lineas_validas = [
                linea.split(":", 1)[1].strip()
                for linea in texto.splitlines()
                if ":" in linea and len(linea.split(":", 1)[1].strip()) >= 2
            ]
            if len(lineas_validas) >= 3:
                return True, ""

        if not callable(
            getattr(self.ai_manager, "generar_contenido", None)
        ):
            if campo == "registro_manual" and ":" not in texto:
                return (
                    False,
                    "Debes usar el formato Nombre, Tipo y Pin separados por dos puntos."
                )
            return True, ""

        prompt = (
            "Eres un validador estricto de datos de instrumentación electrónica.\n"
            "Evalúa si la respuesta del usuario tiene sentido real y coherente para "
            "el campo solicitado al registrar o identificar un sensor.\n\n"
            f"CAMPO SOLICITADO: {campo}\n"
            f"PREGUNTA HECHA AL USUARIO: {pregunta_contexto}\n"
            f"RESPUESTA DEL USUARIO: {texto}\n\n"
            "CRITERIOS DE RECHAZO (es_valida = false):\n"
            "- Letras sueltas o teclas al azar ('p', 'asd', 'qwerty', 'xxx', '1234' sin unidad ni contexto).\n"
            "- Palabras incoherentes o sin relación alguna con electrónica, física, pines, señales, "
            "apariencia del componente o datasheets.\n"
            "- Para 'registro_manual': si falta nombre real de sensor, magnitud/tipo válido o pin/GPIO válido.\n"
            "- Para 'magnitud': si no corresponde a una variable física o fenómeno medible.\n"
            "- Para 'pines' o 'cantidad_pines': si no menciona pines, GPIO, canales o alimentación.\n"
            "- Para 'lecturas': si no indica valores numéricos, unidades, comportamiento o ausencia de lecturas.\n\n"
            "Responde ÚNICAMENTE con un JSON válido:\n"
            '{"es_valida": true/false, "motivo": "explicación breve en español si es false, o vacío si es true"}'
        )

        try:
            respuesta = self.ai_manager.generar_contenido(
                contenidos=prompt,
                temperatura=0.0,
                respuesta_json=True
            )

            crudo = (getattr(respuesta, "text", "") or "").strip()
            crudo = re.sub(r"^```(?:json)?\s*|\s*```$", "", crudo, flags=re.IGNORECASE).strip()
            datos = json.loads(crudo)

            if isinstance(datos, dict):
                es_valida = bool(datos.get("es_valida", True))
                motivo = str(datos.get("motivo") or "").strip()
                if not es_valida:
                    return (
                        False,
                        motivo or "La respuesta no tiene sentido técnico para este campo."
                    )

            return True, ""

        except Exception as exc:
            tipo_err = self._clasificar_error_gemini(exc)
            if tipo_err in {"cuota", "saturado"}:
                self.logger.warning(
                    "Gemini no disponible (%s) durante validación; usando validación local.",
                    tipo_err
                )
            else:
                self.logger.exception("Error validando coherencia de entrada con Gemini.")
            return True, ""

    # --------------------------------------------------
    # REGISTRAR SENSOR MANUALMENTE (OPCIÓN 3)
    # --------------------------------------------------

    def _generar_sensor_id_fisico(self):
        """Genera un ID estable sensor_NNN sin reutilizar modelos o GPIO."""
        existentes = set()

        sm = self._obtener_sensor_manager()
        if sm is not None:
            datos = sm.obtener_sensores()
            if isinstance(datos, dict):
                existentes.update(str(x) for x in datos)

        identificador = self._obtener_identificador_sensores()
        if identificador is not None:
            datos = identificador.obtener_identificaciones()
            if isinstance(datos, dict):
                existentes.update(str(x) for x in datos)

        for clave, ficha in self._obtener_fichas().items():
            existentes.add(str(clave))
            if isinstance(ficha, dict) and ficha.get("sensor_id"):
                existentes.add(str(ficha["sensor_id"]))

        numeros = []
        for valor in existentes:
            coincidencia = re.fullmatch(r"sensor_(\d+)", valor.strip().lower())
            if coincidencia:
                numeros.append(int(coincidencia.group(1)))

        siguiente = max(numeros, default=0) + 1
        while f"sensor_{siguiente:03d}" in existentes:
            siguiente += 1
        return f"sensor_{siguiente:03d}"

    def _registrar_sensor(self, descripcion):

        if not isinstance(descripcion, str):
            return (
                False,
                "La descripción debe ser texto."
            )

        descripcion = descripcion.strip()

        if len(descripcion) < 5:
            return (
                False,
                "La descripción es demasiado corta."
            )

        campos = {}

        for linea in descripcion.splitlines():

            if ":" not in linea:
                continue

            clave, valor = linea.split(":", 1)

            clave = self._normalizar(clave)
            valor = valor.strip()

            if valor:
                campos[clave] = valor

        nombre = (
            campos.get("nombre")
            or campos.get("sensor")
            or campos.get("referencia")
        )

        tipo = campos.get("tipo")

        pin = (
            campos.get("pin")
            or campos.get("gpio")
        )

        unidad = campos.get("unidad")
        fabricante = campos.get("fabricante")
        controlador = campos.get("controlador") or campos.get("dispositivo")
        alimentacion = campos.get("alimentacion") or campos.get("voltaje")
        gnd = campos.get("gnd") or campos.get("tierra")
        resistencia = campos.get("resistencia")
        conexion = campos.get("conexion") or campos.get("tipo de conexion")
        montaje = campos.get("montaje")

        if not nombre or not tipo or not pin:
            return (
                False,
                "Faltan datos. Necesito como mínimo nombre, tipo y pin."
            )

        sensor_id = self._generar_sensor_id_fisico()

        if not sensor_id:
            return (
                False,
                "No pude generar un identificador físico para el sensor."
            )

        valido_ia, motivo_ia = self._validar_entrada_sensor_ia(
            campo="registro_manual",
            pregunta_contexto="Registro manual de sensor con Nombre, Tipo, Pin y Unidad",
            respuesta_usuario=descripcion
        )
        if not valido_ia:
            return (
                False,
                motivo_ia
            )

        ficha = {
            "sensor_id": sensor_id,
            "nombre": nombre,
            "referencia": nombre,
            "fabricante": fabricante,
            "tipo": tipo,
            "pin": pin,
            "gpio": pin,
            "unidad": unidad,
            "configuracion_fisica": {
                clave: valor
                for clave, valor in {
                    "controlador": controlador,
                    "alimentacion": alimentacion,
                    "gnd": gnd,
                    "resistencia": resistencia,
                    "conexion": conexion,
                    "montaje": montaje
                }.items()
                if valor
            },
            "descripcion": descripcion,
            "fecha_registro": datetime.now(
                timezone.utc
            ).isoformat()
        }

        with self.lock:

            ficha_anterior = self.fichas_sensores.get(
                sensor_id
            )

            self.fichas_sensores[sensor_id] = ficha

            try:

                self._guardar_fichas()

            except Exception:

                if ficha_anterior is None:
                    self.fichas_sensores.pop(
                        sensor_id,
                        None
                    )
                else:
                    self.fichas_sensores[sensor_id] = (
                        ficha_anterior
                    )

                raise

        return True, ficha

    # --------------------------------------------------
    # OBTENER FICHAS
    # --------------------------------------------------

    def _obtener_fichas(self):

        with self.lock:
            return copy.deepcopy(
                self.fichas_sensores
            )

    # --------------------------------------------------
    # MOTOR DE CONVERSIÓN FÍSICA Y ESTADO DEL SENSOR ACTIVO
    # --------------------------------------------------

    def _hay_presencia_fisica_activa(self):
        """
        Devuelve True únicamente si el controlador o SensorManager confirman
        presencia física actual en el canal (nunca por telemetría residual).
        """
        estado = self._sincronizar_estado_conexion_desde_manager()
        return bool(
            isinstance(estado, dict)
            and estado.get("presencia_fisica_detectada") is True
        )

    def _opcion_tiempo_real_disponible(self):
        """
        Tiempo real exige presencia física activa, conexión, identidad física
        confirmada y conversión validada.
        """
        if not self._hay_presencia_fisica_activa():
            return False

        with self.lock:
            activo = copy.deepcopy(self.sensor_activo)

        sensor_id = str(activo.get("sensor_id") or "").strip()
        modelo = activo.get("modelo_conversion")
        if not (
            activo.get("conectado")
            and sensor_id
            and self._identificacion_fisica_confirmada(sensor_id)
            and activo.get("identificacion_confirmada")
            and activo.get("conversion_lista")
            and isinstance(modelo, dict)
        ):
            return False
        valido, _ = self._validar_modelo_conversion(modelo)
        return bool(valido)

    def _conversion_experimental_disponible(self):
        """
        Permite convertir telemetría reciente del canal únicamente cuando existe
        presencia física activa, sin afirmar identidad confirmada.
        """
        if not self._hay_presencia_fisica_activa():
            return False

        with self.lock:
            activo = copy.deepcopy(self.sensor_activo)

        modelo = activo.get("modelo_conversion")
        if not (activo.get("conversion_lista") and isinstance(modelo, dict)):
            return False
        valido, _ = self._validar_modelo_conversion(modelo)
        return bool(valido)

    def _resolver_canal_experimental(self, datos_referencia=None):
        ref = datos_referencia if isinstance(datos_referencia, dict) else {}
        ref_conn = (
            ref.get("datos_conexion")
            if isinstance(ref.get("datos_conexion"), dict)
            else {}
        )
        with self.lock:
            activo = copy.deepcopy(self.sensor_activo)
            presencia = copy.deepcopy(self.datos_presencia_sensor)

        datos_activo = activo.get("datos_sensor") or {}
        device_id = str(
            ref.get("device_id")
            or ref.get("dispositivo_id")
            or ref.get("nodo")
            or ref_conn.get("device_id")
            or ref_conn.get("dispositivo_id")
            or presencia.get("device_id")
            or presencia.get("dispositivo_id")
            or presencia.get("nodo")
            or datos_activo.get("device_id")
            or datos_activo.get("dispositivo_id")
            or activo.get("device_id")
            or ""
        ).strip()
        channel_id = str(
            ref.get("channel_id")
            or ref.get("canal_id")
            or ref.get("canal")
            or ref_conn.get("channel_id")
            or ref_conn.get("canal_id")
            or ref_conn.get("canal")
            or presencia.get("channel_id")
            or presencia.get("canal_id")
            or presencia.get("canal")
            or datos_activo.get("channel_id")
            or datos_activo.get("canal_id")
            or datos_activo.get("canal")
            or activo.get("channel_id")
            or activo.get("canal_id")
            or ""
        ).strip()

        if not device_id or not channel_id:
            pendiente = self._obtener_telemetria_pendiente_reciente(
                device_id=device_id or None,
                channel_id=channel_id or None
            )
            if isinstance(pendiente, dict):
                device_id = device_id or str(pendiente.get("device_id") or "").strip()
                channel_id = channel_id or str(
                    pendiente.get("channel_id") or pendiente.get("canal_id") or ""
                ).strip()

        return (
            device_id or self.dispositivo_defecto,
            channel_id or self.canal_defecto
        )

    def _datos_canal_experimental(self):
        return self._resolver_canal_experimental()

    async def _notificar_lectura_experimental(self, sensor):
        """Publica solo lecturas anónimas del canal configurado, sin asignarlas."""
        if not isinstance(sensor, dict) or "valor" not in sensor:
            return
        device_id, channel_id = self._datos_canal_experimental()
        recibido_device = str(
            sensor.get("device_id") or sensor.get("dispositivo_id") or ""
        ).strip()
        recibido_channel = str(
            sensor.get("channel_id") or sensor.get("canal_id") or sensor.get("canal") or ""
        ).strip()
        if recibido_device != device_id or recibido_channel != channel_id:
            return
        if not self._conversion_experimental_disponible():
            return

        lectura_id = str(sensor.get("lectura_id") or "").strip()
        if lectura_id:
            clave = (device_id, channel_id, lectura_id)
            with self.lock:
                vistos = getattr(self, "_lecturas_experimentales_vistas", set())
                if clave in vistos:
                    return
                vistos.add(clave)
                if len(vistos) > 2000:
                    vistos.clear()
                    vistos.add(clave)
                self._lecturas_experimentales_vistas = vistos

        with self.lock:
            modelo = copy.deepcopy(self.sensor_activo.get("modelo_conversion") or {})
            referencia = str(self.sensor_activo.get("referencia") or "Canal ADC")
            magnitud = str(self.sensor_activo.get("magnitud") or "Magnitud física")
            usuarios = list(self.monitoreo_usuarios)

        conv = self._convertir_lectura_fisica(
            sensor.get("valor"), str(sensor.get("unidad") or ""), modelo
        )
        if not conv.get("ok"):
            mensaje = (
                "⚠️ <b>Lectura experimental no convertible</b> — "
                + html.escape(str(conv.get("error") or "modelo inválido"))
            )
        else:
            fisico = self._formatear_valor_fisico(
                conv["valor_salida"], conv["unidad_salida"]
            )
            mensaje = (
                f"🧪 <b>Lectura experimental — {html.escape(referencia)}</b>\n"
                f"• <b>{html.escape(magnitud)}:</b> <b>{html.escape(fisico)}</b>\n"
                f"• <b>Señal:</b> <code>{html.escape(str(sensor.get('valor')))} "
                f"{html.escape(str(sensor.get('unidad') or ''))}</code>\n"
                "⚠️ <i>Canal sin asignación: identidad y conexión física no confirmadas.</i>"
            )

        for usuario_id in usuarios:
            with self.lock:
                chat_id = self.chats_usuarios.get(usuario_id)
            if chat_id is None or usuario_id not in self.monitoreo_usuarios:
                continue
            try:
                await self.application.bot.send_message(
                    chat_id=chat_id, text=mensaje, parse_mode=ParseMode.HTML
                )
            except Exception:
                self.logger.exception(
                    "No se pudo enviar lectura experimental al usuario %s.", usuario_id
                )

    def _estado_mqtt_recibido_en_sesion_actual(self, estado):
        """Evita reutilizar como estado actual un evento persistido de otra ejecución."""
        if not isinstance(estado, dict):
            return False
        fecha = estado.get("ultima_actualizacion") or estado.get("fecha_recepcion")
        if not fecha:
            return False
        try:
            marca = datetime.fromisoformat(str(fecha).replace("Z", "+00:00"))
            if marca.tzinfo is None:
                marca = marca.astimezone()
            return marca.astimezone(timezone.utc) >= self.inicio_sesion_utc
        except (TypeError, ValueError, OverflowError):
            return False

    def _obtener_telemetria_pendiente_reciente(self, device_id=None, channel_id=None):
        """Obtiene la última lectura sin asignar; no la interpreta como identidad física."""
        sm = self._obtener_sensor_manager()
        obtener = getattr(sm, "obtener_lecturas_sin_asignar", None) if sm else None
        if not callable(obtener):
            return None

        try:
            lecturas = obtener(limite=20)
        except TypeError:
            try:
                lecturas = obtener()
            except Exception:
                self.logger.exception("No se pudieron consultar las lecturas sin asignar.")
                return None
        except Exception:
            self.logger.exception("No se pudieron consultar las lecturas sin asignar.")
            return None

        if not isinstance(lecturas, list):
            return None

        ahora = datetime.now(timezone.utc)
        antiguedad_maxima = self.umbral_antiguedad_lectura_segundos

        for lectura in reversed(lecturas):
            if not isinstance(lectura, dict) or "valor" not in lectura:
                continue
            if lectura.get("estado_asignacion") not in (None, "sin_asignar"):
                continue

            fecha = (
                lectura.get("fecha_recepcion")
                or lectura.get("fecha")
                or lectura.get("timestamp")
            )
            if not fecha:
                continue

            try:
                marca = datetime.fromisoformat(str(fecha).replace("Z", "+00:00"))
                if marca.tzinfo is None:
                    marca = marca.astimezone()
                edad = (ahora - marca.astimezone(timezone.utc)).total_seconds()
            except (TypeError, ValueError, OverflowError):
                continue

            if edad < -5 or edad > antiguedad_maxima:
                continue

            dispositivo = str(
                lectura.get("dispositivo_id")
                or lectura.get("device_id")
                or lectura.get("dispositivo")
                or lectura.get("nodo")
                or ""
            ).strip()
            canal = str(
                lectura.get("canal_id")
                or lectura.get("channel_id")
                or lectura.get("canal")
                or ""
            ).strip()

            # Para calibrar, la lectura debe pertenecer al mismo dispositivo
            # y canal que se está identificando; no mezclar telemetría ajena.
            dispositivo_esperado = str(device_id or "").strip()
            canal_esperado = str(channel_id or "").strip()
            if dispositivo_esperado and dispositivo != dispositivo_esperado:
                continue
            if canal_esperado and canal != canal_esperado:
                continue

            return {
                "sensor_id": "",
                "device_id": dispositivo,
                "channel_id": canal,
                "canal_id": canal,
                "valor": lectura.get("valor"),
                "unidad": str(lectura.get("unidad") or ""),
                "fecha": lectura.get("fecha") or fecha,
                "fecha_recepcion": fecha,
                "lectura_id": str(lectura.get("lectura_id") or ""),
                "origen_telemetria_pendiente": True,
                "identidad_confirmada": False,
                "presencia_fisica_detectada": False,
                "datos_telemetria": copy.deepcopy(lectura),
            }

        return None

    def _sincronizar_estado_conexion_desde_manager(self):
        """Lee presencia física explícita sin confundirla con actividad del canal."""
        sm = self._obtener_sensor_manager()
        if sm is None:
            return None

        try:
            estados = (
                sm.obtener_estados_sensores()
                if hasattr(sm, "obtener_estados_sensores")
                else {}
            )
            if isinstance(estados, dict):
                for clave, estado in estados.items():
                    if not isinstance(estado, dict):
                        continue
                    if estado.get("_retain") is True:
                        continue
                    if not self._estado_mqtt_recibido_en_sesion_actual(estado):
                        continue

                    sid_texto = str(
                        estado.get("sensor_id") or clave or ""
                    ).strip()
                    es_canal = (
                        str(clave).startswith("canal:")
                        or str(clave).startswith("topic:")
                        or self._es_canal_virtual(sid_texto)
                        or not sid_texto
                    )

                    if es_canal:
                        # Para un canal sin identidad solo vale el campo
                        # explícito presencia_fisica_detectada. Ni el evento,
                        # ni la señal, ni un estado genérico "activo" bastan.
                        presencia = estado.get("presencia_fisica_detectada")
                        if not isinstance(presencia, bool):
                            continue

                        if presencia is False:
                            canal_reportado = str(
                                estado.get("channel_id")
                                or estado.get("canal_id")
                                or estado.get("canal")
                                or ""
                            ).strip()
                            with self.lock:
                                self.presencia_sensor_controlador = False
                                self.datos_presencia_sensor = {}
                                canal_activo = str(
                                    self.sensor_activo.get("channel_id")
                                    or self.sensor_activo.get("canal_id")
                                    or ""
                                ).strip()
                                if (
                                    not canal_reportado
                                    or not canal_activo
                                    or canal_activo == canal_reportado
                                ):
                                    self.sensor_activo["conectado"] = False
                            continue

                        datos = copy.deepcopy(estado)
                        datos["sensor_id"] = ""
                        datos["presencia_fisica_detectada"] = True
                        datos["identidad_confirmada"] = False
                        with self.lock:
                            self.presencia_sensor_controlador = True
                            self.datos_presencia_sensor = copy.deepcopy(datos)
                        return datos

                    presente = estado.get("presente")
                    if not isinstance(presente, bool):
                        presente = estado.get("sensor_presente")
                    if not isinstance(presente, bool):
                        presente = estado.get("conectado")

                    estado_deteccion = self._normalizar(
                        estado.get("estado_deteccion") or ""
                    )
                    conectado = (
                        presente is True
                        or estado_deteccion in {"conectado", "presente", "activo"}
                    )
                    if not conectado:
                        continue

                    sensor_id = sid_texto
                    if not self._identificacion_fisica_confirmada(sensor_id):
                        continue

                    device_id = str(
                        estado.get("device_id")
                        or estado.get("dispositivo_id")
                        or estado.get("nodo")
                        or ""
                    ).strip()
                    channel_id = str(
                        estado.get("channel_id")
                        or estado.get("canal_id")
                        or estado.get("canal")
                        or ""
                    ).strip()
                    identificador = self._obtener_identificador_sensores()
                    confirmacion = (
                        identificador.obtener_identificacion_confirmada(sensor_id)
                        if identificador is not None
                        else None
                    )
                    datos_confirmados = (
                        confirmacion.get("datos", {})
                        if isinstance(confirmacion, dict)
                        else {}
                    )
                    if not isinstance(datos_confirmados, dict):
                        datos_confirmados = {}

                    modelo_guardado = datos_confirmados.get("modelo_conversion")
                    perfil_guardado = datos_confirmados.get("perfil_tecnico_individual") or {}
                    conversion_valida = (
                        isinstance(modelo_guardado, dict)
                        and self._validar_modelo_conversion(modelo_guardado)[0]
                    )

                    with self.lock:
                        sensor_previo_id = str(
                            self.sensor_activo.get("sensor_id") or ""
                        ).strip()
                        if sensor_previo_id != sensor_id:
                            self.sensor_activo.update({
                                "conversion_lista": False,
                                "referencia": "",
                                "fabricante": "",
                                "magnitud": "",
                                "unidad_salida": "",
                                "perfil_tecnico": None,
                                "modelo_conversion": None,
                                "ultima_lectura_raw": None,
                                "ultima_unidad_raw": ""
                            })
                            self.ultimo_sensor_confirmado = None

                        self.sensor_activo["conectado"] = True
                        self.sensor_activo["sensor_id"] = sensor_id
                        self.sensor_activo["device_id"] = device_id
                        self.sensor_activo["channel_id"] = channel_id
                        self.sensor_activo["canal_id"] = channel_id
                        self.sensor_activo["identificacion_confirmada"] = True
                        self.sensor_activo["datos_sensor"] = copy.deepcopy(estado)

                        if conversion_valida:
                            self.sensor_activo["conversion_lista"] = True
                            self.sensor_activo["modelo_conversion"] = copy.deepcopy(modelo_guardado)
                            self.sensor_activo["perfil_tecnico"] = copy.deepcopy(perfil_guardado)
                            self.sensor_activo["referencia"] = (
                                datos_confirmados.get("referencia")
                                or datos_confirmados.get("modelo") or ""
                            )
                            self.sensor_activo["fabricante"] = datos_confirmados.get("fabricante") or ""
                            self.sensor_activo["magnitud"] = (
                                modelo_guardado.get("magnitud")
                                or datos_confirmados.get("magnitud") or ""
                            )
                            self.sensor_activo["unidad_salida"] = modelo_guardado.get("unidad_salida") or ""
                            self.ultimo_sensor_confirmado = copy.deepcopy(self.sensor_activo)
                        else:
                            self.sensor_activo["conversion_lista"] = False
                            self.sensor_activo["modelo_conversion"] = None
                            self.sensor_activo["perfil_tecnico"] = None

                    if device_id and channel_id and callable(
                        getattr(sm, "obtener_ultima_lectura", None)
                    ):
                        try:
                            lectura = sm.obtener_ultima_lectura(
                                sensor_id, device_id, channel_id
                            )
                            if isinstance(lectura, dict):
                                with self.lock:
                                    self.sensor_activo["ultima_lectura_raw"] = lectura.get("valor")
                                    self.sensor_activo["ultima_unidad_raw"] = str(lectura.get("unidad") or "")
                                    self.sensor_activo["ultima_lectura_fecha"] = lectura.get("fecha")
                                    meta_lectura = lectura.get("metadata")
                                    self.sensor_activo["origen_ultima_lectura"] = (
                                        meta_lectura.get("origen_lectura", "historial_sensor")
                                        if isinstance(meta_lectura, dict) else "historial_sensor"
                                    )
                        except Exception:
                            self.logger.exception("No se pudo sincronizar la última lectura de %s.", sensor_id)

                    with self.lock:
                        self.presencia_sensor_controlador = True
                    return {
                        **estado,
                        "sensor_id": sensor_id,
                        "identidad_confirmada": True,
                        "presencia_fisica_detectada": True
                    }

        except Exception:
            self.logger.exception(
                "Error sincronizando estado de conexión con SensorManager."
            )

        activo = None
        presencia_copia = None
        with self.lock:
            if self.sensor_activo.get("conectado"):
                activo = copy.deepcopy(self.sensor_activo)
            elif self.presencia_sensor_controlador and isinstance(
                self.datos_presencia_sensor, dict
            ):
                presencia_copia = copy.deepcopy(self.datos_presencia_sensor)

        if activo is not None and self._identificacion_fisica_confirmada(
            activo.get("sensor_id")
        ):
            return {
                **(activo.get("datos_sensor") or {}),
                "sensor_id": activo.get("sensor_id"),
                "identidad_confirmada": True,
                "presencia_fisica_detectada": True
            }

        if presencia_copia is not None:
            return {
                **presencia_copia,
                "presencia_fisica_detectada": True
            }

        # No usar telemetría residual del canal como sustituto de presencia física.
        return None

    def _construir_aviso_sensor_conectado_para_usuario(self, usuario_id, datos_sensor):
        """
        Prepara el aviso neutral de sensor conectado y deja listo el flujo
        interactivo para ese usuario (usado tanto en alertas proactivas como
        al iniciar con /start o saludar con 'hola' / 'menú').
        """
        sensor_id = str(datos_sensor.get("sensor_id") or "").strip()
        if (
            not sensor_id
            or not self._identificacion_fisica_confirmada(sensor_id)
        ):
            sensor_id = ""

        canal_id = str(
            datos_sensor.get("canal_id")
            or datos_sensor.get("canal")
            or datos_sensor.get("gpio")
            or datos_sensor.get("pin")
            or ""
        ).strip()

        with self.lock:
            ultimo_previo = copy.deepcopy(self.ultimo_sensor_confirmado)
            self.flujos_confirmacion_sensor[usuario_id] = {
                "etapa": "esperando_tipo_sensor_conectado",
                "sensor_id": sensor_id,
                "id_candidato": str(datos_sensor.get("id_candidato") or "").strip(),
                "canal_id": canal_id,
                "device_id": str(
                    datos_sensor.get("device_id")
                    or datos_sensor.get("dispositivo_id")
                    or datos_sensor.get("nodo")
                    or ""
                ).strip(),
                "datos_sensor": copy.deepcopy(datos_sensor),
                "ultimo_previo": ultimo_previo,
                "datos_nuevo": {},
                "adjuntos": [],
                "texto_datasheet": "",
                "perfil_tecnico": None,
                "modelo_conversion": None,
                "creado": datetime.now(timezone.utc).isoformat()
            }

        pin = (
            datos_sensor.get("gpio")
            or datos_sensor.get("pin")
            or "No especificado"
        )
        valor_muestra = datos_sensor.get("valor")
        if valor_muestra is None:
            valor_muestra, unidad_muestra = self._obtener_lectura_actual_raw()
        else:
            unidad_muestra = datos_sensor.get("unidad") or ""

        detalle_lectura = ""
        if valor_muestra is not None:
            detalle_lectura = (
                f"\n• <b>Lectura eléctrica detectada:</b> "
                f"<code>{html.escape(str(valor_muestra))} {html.escape(str(unidad_muestra))}</code>".rstrip()
            )

        telemetria_pendiente = bool(
            datos_sensor.get("origen_telemetria_pendiente")
        )
        if telemetria_pendiente:
            opciones_texto = [
                "📡 <b>Hay telemetría reciente en un canal del controlador</b>\n",
                f"• <b>Canal de telemetría:</b> <code>{html.escape(canal_id or 'No identificado')}</code>"
                f"{detalle_lectura}\n",
                "Esto confirma que llegaron datos por MQTT, pero <b>no confirma por sí solo "
                "la presencia física ni la identidad del sensor</b>. ¿Deseas revisar e identificar "
                "el equipo asociado a este canal? Dime:\n"
            ]
        else:
            opciones_texto = [
                "🔌 <b>Hay un sensor conectado en el controlador</b>\n",
                f"• <b>Canal / Pin:</b> <code>{html.escape(canal_id or 'No identificado')}</code> (GPIO <code>{html.escape(str(pin))}</code>)"
                f"{detalle_lectura}\n",
                "¿Deseas revisarlo ahora? No puedo asumir qué sensor es solo por la señal eléctrica. Dime:\n"
            ]

        puede_mismo, ref_prev_raw = self._sensor_previo_reutilizable(ultimo_previo)
        with self.lock:
            flujo_creado = self.flujos_confirmacion_sensor.get(usuario_id)
            if isinstance(flujo_creado, dict):
                flujo_creado["permite_mismo"] = puede_mismo
                flujo_creado["ref_previa"] = ref_prev_raw

        if puede_mismo:
            ref_prev = html.escape(ref_prev_raw)
            opciones_texto.extend([
                f"• Responde <b>mismo</b> si es el mismo sensor anterior (<b>{ref_prev}</b>).",
                "• Responde <b>registrado</b> si ya está registrado (te pediré su nombre o referencia para revisar su datasheet y habilitar tiempo real).",
                "• Responde <b>nuevo</b> (o <b>identificar</b>) si es un sensor nuevo para registrarlo/identificarlo mediante preguntas, datasheet y lecturas.",
                "• Responde <b>no</b> si prefieres dejar la revisión pendiente por ahora.",
                "\nTambién puedes decírmelo con tus propias palabras."
            ])
        else:
            opciones_texto.extend([
                "• Responde <b>registrado</b> si ya está registrado (te pediré su nombre o referencia para revisar su datasheet y habilitar tiempo real).",
                "• Responde <b>nuevo</b> (o <b>identificar</b>) si es un sensor nuevo para registrarlo/identificarlo mediante preguntas, datasheet y lecturas.",
                "• Responde <b>no</b> si prefieres dejar la revisión pendiente por ahora.",
                "\nTambién puedes decírmelo con tus propias palabras."
            ])

        return "\n".join(opciones_texto)

    def _sensor_previo_reutilizable(self, ultimo_previo):
        """Valida con una sola regla si existe un sensor previo reutilizable."""
        if not isinstance(ultimo_previo, dict):
            return False, ""
        ref = str(ultimo_previo.get("referencia") or "").strip()
        sensor_id = str(ultimo_previo.get("sensor_id") or "").strip()
        identificador = self._obtener_identificador_sensores()
        if (
            not ref
            or not sensor_id
            or identificador is None
            or not self._identificacion_fisica_confirmada(sensor_id)
        ):
            return False, ""
        return True, ref

    def _clasificar_decision_sensor_local(self, mensaje):
        """
        Clasifica variantes claras (mismo, registrado, nuevo, no) de forma local
        para ahorrar cuota de Gemini. Devuelve None si requiere interpretación IA.
        """
        norm = self._normalizar(mensaje or "")
        if not norm:
            return "desconocido"

        alfanum = re.sub(r"[^a-z0-9]", "", norm)
        if norm != "1" and len(alfanum) < 2:
            return "desconocido"

        palabras_clave_tipo = (
            "mismo", "misma", "anterior", "registrad", "rejistrad", "regitrad",
            "guardad", "conocid", "existent", "nuevo", "nuebo", "nuvo",
            "identific", "identifik", "opcion 1", "registrar", "otro",
            "distint", "diferent"
        )

        # Negativa pura para dejar pendiente (solo si no se refiere al tipo de sensor)
        if not any(k in norm for k in palabras_clave_tipo):
            if (
                self._es_negativa_revisar_sensor(norm)
                or norm in {
                    "no", "nop", "nope", "nel", "luego", "despues",
                    "mas tarde", "ahorita no", "ahora no", "pendiente",
                    "dejar pendiente", "dejalo pendiente", "omitir",
                    "cancelar", "no gracias", "mejor luego", "mejor despues"
                }
            ):
                return "no"

        tiene_negacion = bool(
            re.search(r"\b(no|ni|nunca|tampoco|distint[oa]|diferente|otr[oa])\b", norm)
        )
        tiene_duda_multiple = bool(
            re.search(r"\b(o|no se|ni idea|cual)\b", norm)
        )

        coincidencias = set()

        # 1) Mismo sensor anterior
        if not tiene_negacion and re.search(
            r"\b(mism[oa]s?|anterior|el de antes|la de antes|de hace rato|"
            r"hace ratito|el que estaba|el que conecte|el que tenia|"
            r"el que quite|sigue siendo)\b",
            norm,
        ):
            coincidencias.add("mismo")
        elif re.search(
            r"\bno lo cambie\b|\bno cambie el sensor\b|\bno cambie nada\b",
            norm,
        ):
            coincidencias.add("mismo")

        # 2) Sensor ya registrado
        if not tiene_negacion and re.search(
            r"\b(registrad\w*|rejistrad\w*|regitrad\w*|guardad\w*|conocid\w*|"
            r"existent\w*|en memoria|en tus registros|en la lista|"
            r"ya existe|ya lo tengo|ya lo registre)\b",
            norm,
        ):
            coincidencias.add("registrado")

        # 3) Sensor nuevo / identificar
        if (
            re.search(
                r"\b(nuev[oa]s?|nueb[oa]s?|nuv[oa]s?|identific\w*|identifik\w*|"
                r"opcion 1|desde cero|desde el principio|primera vez|"
                r"preguntas|registrar|registrarlo|registrarla)\b",
                norm,
            )
            and not re.search(
                r"\bno es nuev[oa]\b|\bno es nueb[oa]\b|\bno quiero identificar",
                norm,
            )
        ) or norm == "1" or re.search(
            r"\bno (esta|tengo|lo tengo|lo he) registrad\w*|"
            r"\bnunca lo registre\b|\bno esta guardad\w*",
            norm,
        ):
            coincidencias.add("nuevo")

        if len(coincidencias) == 1 and not tiene_duda_multiple:
            return next(iter(coincidencias))

        return None

    def _clasificar_decision_sensor_ia(self, mensaje, puede_mismo=False, ref_previa=""):
        """Usa Gemini para comprender respuestas en lenguaje natural sobre el sensor conectado."""
        texto = str(mensaje or "").strip()
        if not texto:
            return "desconocido"

        if not callable(getattr(self.ai_manager, "generar_contenido", None)):
            return "desconocido"

        contexto_mismo = (
            f"Hay un sensor físico anterior confirmado ({ref_previa}), así que la opción 'mismo' SÍ existe."
            if puede_mismo
            else "NO hay un sensor anterior confirmado disponible."
        )

        prompt = (
            "Eres el clasificador de intención de Mayrin (asistente de sensores).\n"
            "Se detectó un sensor conectado y se le preguntó al usuario cómo proceder.\n"
            f"CONTEXTO: {contexto_mismo}\n"
            f"MENSAJE DEL USUARIO: {texto}\n\n"
            "Clasifica el mensaje en UNA sola etiqueta:\n"
            "- 'mismo': indica o supone que es el mismo sensor físico de antes, hace rato, el anterior o que no lo cambió (ej. 'creo que es el mismo', 'el mismo de antes', 'el que acabo de desconectar').\n"
            "- 'registrado': indica que ya está registrado, guardado, en memoria, en la lista o ya lo han usado/registrado antes (aunque tenga faltas de ortografía).\n"
            "- 'nuevo': indica que es nuevo, desconocido, no está registrado, quiere identificarlo desde cero o elige opción 1 (aunque tenga faltas de ortografía como 'nuebo').\n"
            "- 'no': no quiere revisarlo ahora, prefiere dejarlo pendiente, cancelar o verlo más tarde.\n"
            "- 'desconocido': texto sin relación, al azar, saludo, pregunta aparte, 'no sé', o frase que no define cuál acción tomar (ej. solo 'no es el mismo' sin aclarar si es registrado o nuevo).\n\n"
            "Responde ÚNICAMENTE con un JSON válido:\n"
            '{"intencion": "mismo|registrado|nuevo|no|desconocido", "confianza": "alta|media|baja"}'
        )

        try:
            respuesta = self.ai_manager.generar_contenido(
                contenidos=prompt,
                temperatura=0.0,
                respuesta_json=True,
            )
            crudo = (getattr(respuesta, "text", "") or "").strip()
            crudo = re.sub(r"^```(?:json)?\s*|\s*```$", "", crudo, flags=re.IGNORECASE).strip()
            datos = json.loads(crudo)
            if isinstance(datos, dict):
                intencion = self._normalizar(str(datos.get("intencion") or ""))
                confianza = self._normalizar(str(datos.get("confianza") or "alta"))
                if (
                    intencion in {"mismo", "registrado", "nuevo", "no"}
                    and confianza in {"alta", "media"}
                ):
                    return intencion
        except Exception as exc:
            tipo_err = self._clasificar_error_gemini(exc)
            if tipo_err in {"cuota", "saturado"}:
                self.logger.warning(
                    "Gemini no disponible (%s) clasificando decisión de sensor conectado.",
                    tipo_err,
                )
            else:
                self.logger.exception(
                    "Error clasificando decisión de sensor conectado con Gemini."
                )

        return "desconocido"

    def _normalizar_unidad_electrica(self, valor, unidad_origen, unidad_destino):
        """Convierte entre V, mV y uV de forma determinista."""
        val = float(valor)
        u_orig = self._normalizar(unidad_origen or "")
        u_dest = self._normalizar(unidad_destino or "")

        if not u_orig or not u_dest or u_orig == u_dest:
            return val

        factores_a_voltios = {
            "v": 1.0,
            "volt": 1.0,
            "voltios": 1.0,
            "mv": 1e-3,
            "milivoltios": 1e-3,
            "uv": 1e-6,
            "microvoltios": 1e-6
        }

        if u_orig in factores_a_voltios and u_dest in factores_a_voltios:
            en_voltios = val * factores_a_voltios[u_orig]
            return en_voltios / factores_a_voltios[u_dest]

        return val

    def _validar_modelo_conversion(self, modelo):
        """Valida estructura, coeficientes finitos y dominios del modelo."""
        if not isinstance(modelo, dict):
            return False, "No hay estructura de modelo de conversión."

        magnitud = str(modelo.get("magnitud") or "").strip()
        unidad_salida = str(modelo.get("unidad_salida") or "").strip()
        tipo_funcion = self._normalizar(modelo.get("tipo_funcion") or "")
        params = modelo.get("parametros")

        if not magnitud or (not unidad_salida and tipo_funcion != "umbral_binario"):
            return False, "Falta definir la magnitud física o la unidad de salida."
        if tipo_funcion not in {
            "lineal", "polinomica", "exponencial", "logaritmica",
            "steinhart_hart", "por_tramos", "umbral_binario"
        }:
            return False, "No se especificó un tipo de función de conversión admitido."
        if not isinstance(params, dict) or not params:
            return False, "Faltan los parámetros matemáticos de la función de conversión."

        def numero_finito(valor, nombre):
            if isinstance(valor, bool) or valor is None:
                raise ValueError(f"El parámetro {nombre} debe ser numérico.")
            try:
                numero = float(valor)
            except (TypeError, ValueError, OverflowError):
                raise ValueError(f"El parámetro {nombre} debe ser numérico.")
            if not math.isfinite(numero):
                raise ValueError(f"El parámetro {nombre} debe ser finito.")
            return numero

        try:
            if tipo_funcion == "lineal":
                pendiente = params.get("pendiente")
                sensibilidad = params.get("sensibilidad")
                if pendiente is None and sensibilidad is None:
                    return False, "Falta la pendiente o la sensibilidad en el modelo lineal."
                if pendiente is not None:
                    numero_finito(pendiente, "pendiente")
                if sensibilidad is not None and numero_finito(sensibilidad, "sensibilidad") == 0:
                    return False, "La sensibilidad no puede ser cero."

            elif tipo_funcion == "polinomica":
                coefs = params.get("coeficientes")
                if not isinstance(coefs, list) or len(coefs) < 2:
                    return False, "Faltan los coeficientes del polinomio."
                for i, coef in enumerate(coefs):
                    numero_finito(coef, f"coeficientes[{i}]")

            elif tipo_funcion in {"exponencial", "logaritmica"}:
                requeridos = ("a", "b")
                for clave in requeridos:
                    if params.get(clave) is None:
                        return False, f"Falta el coeficiente {clave} de la función."
                    numero_finito(params[clave], clave)
                for clave, defecto in (("c", 0.0), ("offset_entrada", 0.0)):
                    numero_finito(params.get(clave, defecto), clave)
                if tipo_funcion == "logaritmica" and numero_finito(params["b"], "b") == 0:
                    return False, "El coeficiente b de la función logarítmica no puede ser cero."

            elif tipo_funcion == "steinhart_hart":
                alias_sh = {
                    "A": ("A", "a"),
                    "B": ("B", "b"),
                    "C": ("C", "c"),
                    "r_fija": ("r_fija", "R_fija", "r_eq", "R_eq", "r_serie", "R1", "r1"),
                    "v_cc": ("v_cc", "vcc", "V_cc", "VCC", "v_alimentacion"),
                }
                for clave, candidatas in alias_sh.items():
                    actual = params.get(clave)
                    if actual is None or actual == 0:
                        for cand in candidatas:
                            val_cand = params.get(cand)
                            if val_cand is not None and (actual is None or val_cand != 0):
                                params[clave] = val_cand
                                actual = val_cand
                                if val_cand != 0:
                                    break
                    if params.get(clave) is None:
                        return False, f"Falta el parámetro {clave} de Steinhart-Hart."
                    numero_finito(params[clave], clave)
                if numero_finito(params["A"], "A") == 0 and numero_finito(params["B"], "B") == 0:
                    return False, "Los coeficientes A y B de Steinhart-Hart no pueden ser ambos cero."
                if numero_finito(params["r_fija"], "r_fija") <= 0:
                    return False, "La resistencia fija debe ser mayor que cero."
                if numero_finito(params["v_cc"], "v_cc") <= 0:
                    return False, "La tensión de alimentación debe ser mayor que cero."
                if "ntc_a_gnd" in params and not isinstance(params["ntc_a_gnd"], bool):
                    return False, "ntc_a_gnd debe ser un booleano explícito."

            elif tipo_funcion == "por_tramos":
                puntos = params.get("puntos")
                if not isinstance(puntos, list) or len(puntos) < 2:
                    return False, "Se requieren al menos dos puntos de calibración."
                xs = []
                for i, punto in enumerate(puntos):
                    if not isinstance(punto, (list, tuple)) or len(punto) != 2:
                        return False, f"El punto de calibración {i + 1} debe contener [x, y]."
                    xs.append(numero_finito(punto[0], f"puntos[{i}].x"))
                    numero_finito(punto[1], f"puntos[{i}].y")
                xs_ordenadas = sorted(xs)
                if any(b <= a for a, b in zip(xs_ordenadas, xs_ordenadas[1:])):
                    return False, "Los puntos por tramos no pueden repetir valores de entrada."

            elif tipo_funcion == "umbral_binario":
                if params.get("umbral") is None:
                    return False, "Falta el voltaje/valor de umbral para el modelo binario."
                numero_finito(params["umbral"], "umbral")
                if params.get("histeresis") is not None:
                    if numero_finito(params["histeresis"], "histeresis") < 0:
                        return False, "La histéresis del modelo binario no puede ser negativa."
                if "activo_bajo" in params and not isinstance(params["activo_bajo"], bool):
                    return False, "activo_bajo debe ser un booleano explícito."
                for clave_est in ("estado_activo", "estado_inactivo"):
                    if clave_est in params and not str(params.get(clave_est) or "").strip():
                        return False, f"Falta la etiqueta {clave_est} del modelo binario."
                rango_ent = modelo.get("rango_entrada")
                if isinstance(rango_ent, dict) and (
                    rango_ent.get("min") is not None or rango_ent.get("max") is not None
                ):
                    if rango_ent.get("min") is None or rango_ent.get("max") is None:
                        return False, "Faltan los límites mínimo y máximo de rango entrada."
                    minimo = numero_finito(rango_ent["min"], "rango_entrada.min")
                    maximo = numero_finito(rango_ent["max"], "rango_entrada.max")
                    if minimo >= maximo:
                        return False, "El mínimo de rango entrada debe ser menor que el máximo."
                return True, "Modelo binario válido."

            for clave, defecto in (("offset_entrada", 0.0), ("offset_salida", 0.0)):
                if clave in params:
                    numero_finito(params[clave], clave)

            for nombre, rango in (("rango_entrada", modelo.get("rango_entrada")),
                                  ("rango_salida", modelo.get("rango_salida"))):
                if not isinstance(rango, dict) or rango.get("min") is None or rango.get("max") is None:
                    return False, f"Faltan los límites mínimo y máximo de {nombre.replace('_', ' ')}."
                minimo = numero_finito(rango["min"], f"{nombre}.min")
                maximo = numero_finito(rango["max"], f"{nombre}.max")
                if minimo >= maximo:
                    return False, f"El mínimo de {nombre.replace('_', ' ')} debe ser menor que el máximo."

        except ValueError as exc:
            return False, str(exc)

        return True, "Modelo válido."

    def _convertir_lectura_fisica(self, valor_raw, unidad_raw, modelo):
        """
        Evalúa matemáticamente en Python la conversión de señal eléctrica (mV/V)
        a la magnitud física (ej. Teslas) sin realizar llamadas a Gemini por lectura.
        """
        valido_mod, motivo = self._validar_modelo_conversion(modelo)
        if not valido_mod:
            return {"ok": False, "error": motivo}

        try:
            unidad_entrada = str(modelo.get("unidad_entrada") or "mV").strip()
            x = self._normalizar_unidad_electrica(
                float(valor_raw),
                unidad_raw,
                unidad_entrada
            )

            if not math.isfinite(x):
                return {"ok": False, "error": "La lectura de entrada no es un número finito."}

            tipo_funcion = self._normalizar(modelo.get("tipo_funcion", "lineal"))
            params = modelo.get("parametros") or {}
            y = None

            if tipo_funcion == "umbral_binario":
                umbral = float(params["umbral"])
                histeresis = abs(float(params.get("histeresis", 0.0) or 0.0))
                activo_bajo = bool(params.get("activo_bajo", True))
                estado_activo = str(params.get("estado_activo") or "Obstáculo detectado").strip()
                estado_inactivo = str(params.get("estado_inactivo") or "Sin obstáculo").strip()
                estado_intermedio = str(
                    params.get("estado_intermedio") or "Zona intermedia (transición)"
                ).strip()

                if histeresis > 0.0:
                    umbral_bajo = umbral - (histeresis / 2.0)
                    umbral_alto = umbral + (histeresis / 2.0)
                    if x <= umbral_bajo:
                        activo = activo_bajo
                        estado_texto = estado_activo if activo else estado_inactivo
                        y_num = 1.0 if activo else 0.0
                    elif x >= umbral_alto:
                        activo = not activo_bajo
                        estado_texto = estado_activo if activo else estado_inactivo
                        y_num = 1.0 if activo else 0.0
                    else:
                        estado_texto = estado_intermedio
                        y_num = 0.5
                else:
                    activo = (x < umbral) if activo_bajo else (x >= umbral)
                    estado_texto = estado_activo if activo else estado_inactivo
                    y_num = 1.0 if activo else 0.0

                rango_ent = modelo.get("rango_entrada") or {}
                fuera_rango = False
                if isinstance(rango_ent, dict):
                    if rango_ent.get("min") is not None and x < float(rango_ent["min"]):
                        fuera_rango = True
                    if rango_ent.get("max") is not None and x > float(rango_ent["max"]):
                        fuera_rango = True

                return {
                    "ok": True,
                    "valor_entrada": x,
                    "unidad_entrada": unidad_entrada,
                    "valor_salida": estado_texto,
                    "valor_numerico": y_num,
                    "unidad_salida": str(modelo.get("unidad_salida") or "estado"),
                    "magnitud": str(modelo.get("magnitud") or "Detección binaria"),
                    "fuera_rango": fuera_rango,
                    "es_binario": True
                }

            if tipo_funcion == "lineal":
                x0 = float(params.get("offset_entrada", 0.0))
                y0 = float(params.get("offset_salida", 0.0))
                if params.get("pendiente") is not None:
                    m = float(params["pendiente"])
                    y = m * (x - x0) + y0
                else:
                    sens = float(params["sensibilidad"])
                    y = ((x - x0) / sens) + y0

            elif tipo_funcion == "polinomica":
                x0 = float(params.get("offset_entrada", 0.0))
                coefs = params.get("coeficientes", [])
                dx = x - x0
                y = sum(float(c) * (dx ** idx) for idx, c in enumerate(coefs))

            elif tipo_funcion == "exponencial":
                x0 = float(params.get("offset_entrada", 0.0))
                a = float(params.get("a", 1.0))
                b = float(params.get("b", 0.0))
                c = float(params.get("c", 0.0))
                y = a * math.exp(b * (x - x0)) + c

            elif tipo_funcion == "logaritmica":
                x0 = float(params.get("offset_entrada", 0.0))
                a = float(params.get("a", 1.0))
                b = float(params.get("b", 1.0))
                c = float(params.get("c", 0.0))
                arg = b * (x - x0)
                if arg <= 0:
                    return {
                        "ok": False,
                        "error": "La lectura está fuera del dominio positivo del logaritmo."
                    }
                y = a * math.log(arg) + c

            elif tipo_funcion == "steinhart_hart":
                v_cc = self._normalizar_unidad_electrica(
                    float(params["v_cc"]),
                    params.get("unidad_v_cc") or "V",
                    unidad_entrada
                )
                r_fija = float(params["r_fija"])
                A = float(params["A"])
                B = float(params["B"])
                C = float(params["C"])
                ntc_a_gnd = bool(params.get("ntc_a_gnd", True))

                if x <= 0 or x >= v_cc:
                    return {
                        "ok": False,
                        "error": "Voltaje fuera de los límites del divisor resistivo."
                    }
                r_ntc = (
                    r_fija * (x / (v_cc - x))
                    if ntc_a_gnd
                    else r_fija * ((v_cc - x) / x)
                )
                ln_r = math.log(r_ntc)
                inv_t = A + B * ln_r + C * (ln_r ** 3)
                temp_k = 1.0 / inv_t
                unidad_sal_norm = self._normalizar(modelo.get("unidad_salida", "°C"))
                y = temp_k if unidad_sal_norm in {"k", "kelvin"} else (temp_k - 273.15)

            elif tipo_funcion == "por_tramos":
                puntos = sorted(
                    [(float(p[0]), float(p[1])) for p in params["puntos"]],
                    key=lambda par: par[0]
                )
                if x <= puntos[0][0]:
                    x1, y1 = puntos[0]
                    x2, y2 = puntos[1]
                    y = y1 + ((y2 - y1) / (x2 - x1)) * (x - x1)
                elif x >= puntos[-1][0]:
                    x1, y1 = puntos[-2]
                    x2, y2 = puntos[-1]
                    y = y1 + ((y2 - y1) / (x2 - x1)) * (x - x1)
                else:
                    for idx in range(len(puntos) - 1):
                        x1, y1 = puntos[idx]
                        x2, y2 = puntos[idx + 1]
                        if x1 <= x <= x2:
                            y = y1 + ((y2 - y1) / (x2 - x1)) * (x - x1)
                            break

            if y is None or not math.isfinite(y):
                return {"ok": False, "error": "No se pudo evaluar la función de conversión."}

            rango_ent = modelo.get("rango_entrada") or {}
            rango_sal = modelo.get("rango_salida") or {}
            fuera_rango = False

            if rango_ent.get("min") is not None and x < float(rango_ent["min"]):
                fuera_rango = True
            if rango_ent.get("max") is not None and x > float(rango_ent["max"]):
                fuera_rango = True
            if rango_sal.get("min") is not None and y < float(rango_sal["min"]):
                fuera_rango = True
            if rango_sal.get("max") is not None and y > float(rango_sal["max"]):
                fuera_rango = True

            return {
                "ok": True,
                "valor_entrada": x,
                "unidad_entrada": unidad_entrada,
                "valor_salida": y,
                "unidad_salida": str(modelo.get("unidad_salida", "")),
                "magnitud": str(modelo.get("magnitud", "")),
                "fuera_rango": fuera_rango
            }

        except Exception as exc:
            self.logger.exception("Error evaluando conversión física.")
            return {"ok": False, "error": str(exc)}

    def _formatear_valor_fisico(self, valor, unidad):
        """Formatea la magnitud física convertida (incluyendo equivalencia en mT/G si es Tesla)."""
        if isinstance(valor, str):
            return valor.strip()
        if isinstance(valor, bool):
            return "Activo" if valor else "Inactivo"
        unidad_str = str(unidad or "").strip()
        u_norm = self._normalizar(unidad_str)

        if u_norm in {"t", "tesla", "teslas"}:
            if abs(valor) > 0 and abs(valor) < 1e-3:
                principal = f"{valor:.6e} T"
            else:
                principal = f"{valor:.6f} T"
            en_mt = valor * 1000.0
            en_gauss = valor * 10000.0
            return f"{principal} ({en_mt:.3f} mT / {en_gauss:.2f} G)"

        return f"{valor:.4f} {unidad_str}".strip()

    # --------------------------------------------------
    # EXTRACCIÓN DE MODELO DE CONVERSIÓN (LOCAL + GEMINI)
    # --------------------------------------------------

    def _extraer_modelo_conversion_local(
        self,
        referencia="",
        magnitud="",
        texto_datasheet="",
        perfil_tecnico=None
    ):
        """
        Respaldo determinista cuando Gemini no está disponible (error 503 o 429).
        Reutiliza un modelo previo si existe o intenta extraer sensibilidades
        lineales estándar directamente del texto técnico aportado.
        """
        if isinstance(perfil_tecnico, dict) and isinstance(
            perfil_tecnico.get("modelo_conversion"), dict
        ):
            valido, _ = self._validar_modelo_conversion(
                perfil_tecnico["modelo_conversion"]
            )
            if valido:
                return copy.deepcopy(perfil_tecnico["modelo_conversion"])

        fuente = f"{referencia}\n{magnitud}\n{texto_datasheet}"
        norm = self._normalizar(fuente)

        match_sens = re.search(
            r"([-+]?\d+(?:[.,]\d+)?)\s*mv\s*/\s*(g|gauss|mt|t|tesla|c|°c|kpa|bar)\b",
            norm
        )
        if not match_sens:
            claves_binarias = (
                "umbral", "binari", "fc-51", "fc51", "lm393",
                "obstacul", "comparador", "presencia", "conmuta",
                "activo bajo", "activo alto", "sin objeto", "con objeto"
            )
            if not any(k in norm for k in claves_binarias):
                return None

            def _a_voltios(val_str, uni_str):
                val = float(val_str.replace(",", "."))
                return val / 1000.0 if uni_str == "mv" else val

            def _buscar_voltaje(patrones):
                for pat in patrones:
                    m = re.search(pat, norm)
                    if m:
                        return _a_voltios(m.group(1), m.group(2))
                return None

            v_inactivo = _buscar_voltaje([
                r"(\d+(?:[.,]\d+)?)\s*(mv|v)\b[^.;,\n]{0,20}\b(?:sin\s+obstacul\w*|sin\s+objet\w*|libre|reposo|inactivo|ausencia)\b",
                r"\b(?:sin\s+obstacul\w*|sin\s+objet\w*|libre|reposo|inactivo|ausencia)\b(?:\s*(?:es|de|a|en|con|mayor\s+a|menor\s+a|encima\s+de|debajo\s+de|aprox\.?|alrededor\s+de|~|:|=))*\s*(\d+(?:[.,]\d+)?)\s*(mv|v)\b",
            ])
            v_activo = _buscar_voltaje([
                r"(\d+(?:[.,]\d+)?)\s*(mv|v)\b[^.;,\n]{0,20}\b(?:con\s+obstacul\w*|con\s+objet\w*|hay\s+obstacul\w*|obstacul\w*\s+detectad\w*|presencia|activo)\b",
                r"\b(?:con\s+obstacul\w*|con\s+objet\w*|hay\s+obstacul\w*|obstacul\w*\s+detectad\w*|(?<!sin\s)obstacul\w*|presencia|activo)\b(?:\s*(?:es|de|a|en|con|menor\s+a|mayor\s+a|debajo\s+de|encima\s+de|aprox\.?|alrededor\s+de|~|:|=))*\s*(\d+(?:[.,]\d+)?)\s*(mv|v)\b",
            ])

            es_obstaculo = any(w in norm for w in ("obstacul", "fc-51", "fc51", "proximidad", "objeto"))
            estado_activo = "Obstáculo detectado" if es_obstaculo else "Activo"
            estado_inactivo = "Sin obstáculo" if es_obstaculo else "Inactivo"
            mag_bin = (
                magnitud.strip()
                if isinstance(magnitud, str) and magnitud.strip() and self._normalizar(magnitud) != "desconocido"
                else ("Detección de obstáculos" if es_obstaculo else "Detección binaria")
            )

            if v_inactivo is not None and v_activo is not None and abs(v_inactivo - v_activo) >= 0.05:
                umbral_v = round((v_inactivo + v_activo) / 2.0, 4)
                delta_v = abs(v_inactivo - v_activo)
                histeresis_v = round(min(delta_v * 0.25, 0.5), 4)
                activo_bajo = v_activo < v_inactivo
                u_bajo = round(umbral_v - histeresis_v / 2.0, 3)
                u_alto = round(umbral_v + histeresis_v / 2.0, 3)
                if activo_bajo:
                    eq_txt = (
                        f"{estado_activo} si V <= {u_bajo} V; "
                        f"{estado_inactivo} si V >= {u_alto} V "
                        f"(umbral {umbral_v} V)"
                    )
                else:
                    eq_txt = (
                        f"{estado_activo} si V >= {u_alto} V; "
                        f"{estado_inactivo} si V <= {u_bajo} V "
                        f"(umbral {umbral_v} V)"
                    )
                return {
                    "magnitud": mag_bin,
                    "unidad_entrada": "V",
                    "unidad_salida": "estado",
                    "tipo_funcion": "umbral_binario",
                    "parametros": {
                        "umbral": umbral_v,
                        "histeresis": histeresis_v,
                        "activo_bajo": activo_bajo,
                        "estado_activo": estado_activo,
                        "estado_inactivo": estado_inactivo,
                        "estado_intermedio": "Zona intermedia (transición)",
                        "voltaje_activo_ref": round(v_activo, 4),
                        "voltaje_inactivo_ref": round(v_inactivo, 4)
                    },
                    "rango_entrada": {
                        "min": 0.0,
                        "max": round(max(3.3, v_inactivo, v_activo), 2),
                        "unidad": "V"
                    },
                    "rango_salida": {"min": 0.0, "max": 1.0, "unidad": "estado"},
                    "ecuacion_legible": eq_txt
                }

            m_umbral = re.search(
                r"\bumbral\b(?:\s*(?:de|en|voltaje|tension|:|=|aprox\.?|~))*\s*(\d+(?:[.,]\d+)?)\s*(mv|v)\b",
                norm
            )
            if m_umbral:
                umbral_v = round(_a_voltios(m_umbral.group(1), m_umbral.group(2)), 4)
                activo_bajo = not ("activo alto" in norm)
                op_act = "<" if activo_bajo else ">="
                return {
                    "magnitud": mag_bin,
                    "unidad_entrada": "V",
                    "unidad_salida": "estado",
                    "tipo_funcion": "umbral_binario",
                    "parametros": {
                        "umbral": umbral_v,
                        "histeresis": 0.0,
                        "activo_bajo": activo_bajo,
                        "estado_activo": estado_activo,
                        "estado_inactivo": estado_inactivo,
                        "estado_intermedio": "Zona intermedia (transición)"
                    },
                    "rango_entrada": {"min": 0.0, "max": round(max(3.3, umbral_v * 1.5), 2), "unidad": "V"},
                    "rango_salida": {"min": 0.0, "max": 1.0, "unidad": "estado"},
                    "ecuacion_legible": f"{estado_activo} si V {op_act} {umbral_v} V; si no, {estado_inactivo}"
                }

            return None

        valor_sens = float(match_sens.group(1).replace(",", "."))
        unidad_den = match_sens.group(2)

        if valor_sens == 0.0:
            return None

        if unidad_den in {"g", "gauss"}:
            sens_final = valor_sens * 10000.0
            unidad_sal = "T"
            mag_final = magnitud or "Campo magnético"
            rango_sal = {"min": -0.1, "max": 0.1, "unidad": "T"}
        elif unidad_den == "mt":
            sens_final = valor_sens * 1000.0
            unidad_sal = "T"
            mag_final = magnitud or "Campo magnético"
            rango_sal = {"min": -0.1, "max": 0.1, "unidad": "T"}
        elif unidad_den in {"t", "tesla"}:
            sens_final = valor_sens
            unidad_sal = "T"
            mag_final = magnitud or "Campo magnético"
            rango_sal = {"min": -0.1, "max": 0.1, "unidad": "T"}
        elif unidad_den in {"c", "°c"}:
            sens_final = valor_sens
            unidad_sal = "°C"
            mag_final = magnitud or "Temperatura"
            rango_sal = {"min": -40.0, "max": 150.0, "unidad": "°C"}
        else:
            sens_final = valor_sens
            unidad_sal = unidad_den
            mag_final = magnitud or "Magnitud física"
            rango_sal = {"min": 0.0, "max": 100.0, "unidad": unidad_sal}

        match_offset = re.search(
            r"(?:offset|cero|reposo|quiescent)[^\d\-+]{0,20}([-+]?\d+(?:[.,]\d+)?)\s*mv",
            norm
        )
        offset_mv = (
            float(match_offset.group(1).replace(",", "."))
            if match_offset
            else 0.0
        )

        return {
            "magnitud": mag_final,
            "unidad_entrada": "mV",
            "unidad_salida": unidad_sal,
            "tipo_funcion": "lineal",
            "parametros": {
                "sensibilidad": sens_final,
                "offset_entrada": offset_mv,
                "offset_salida": 0.0
            },
            "rango_entrada": {"min": 0.0, "max": 3300.0, "unidad": "mV"},
            "rango_salida": rango_sal,
            "ecuacion_legible": f"Y ({unidad_sal}) = (V_mV - {offset_mv}) / {sens_final}"
        }

    def _extraer_modelo_conversion_ia(
        self,
        referencia="",
        fabricante="",
        magnitud="",
        texto_datasheet="",
        perfil_tecnico=None,
        respuestas_usuario=None,
        evidencias_visuales=None
    ):
        """
        Reutiliza el modelo de conversión si ya está validado en perfil_tecnico;
        de lo contrario consulta a Gemini con reintentos ante 503 y respaldo local.
        """
        if isinstance(perfil_tecnico, dict) and isinstance(
            perfil_tecnico.get("modelo_conversion"), dict
        ):
            valido, _ = self._validar_modelo_conversion(
                perfil_tecnico["modelo_conversion"]
            )
            if valido:
                return {
                    "conversion_posible": True,
                    "requiere_calibracion_cero": False,
                    "pregunta_calibracion": "",
                    "datos_faltantes": [],
                    "modelo_conversion": copy.deepcopy(
                        perfil_tecnico["modelo_conversion"]
                    )
                }

        if not callable(
            getattr(self.ai_manager, "generar_contenido", None)
        ):
            texto_combinado = f"{texto_datasheet or ''}\n{json.dumps(respuestas_usuario or {}, ensure_ascii=False)}"
            modelo_local = self._extraer_modelo_conversion_local(
                referencia=referencia,
                magnitud=magnitud,
                texto_datasheet=texto_combinado,
                perfil_tecnico=perfil_tecnico
            )
            if modelo_local:
                return {
                    "conversion_posible": True,
                    "requiere_calibracion_cero": False,
                    "pregunta_calibracion": "",
                    "datos_faltantes": [],
                    "modelo_conversion": modelo_local
                }
            return {
                "conversion_posible": False,
                "requiere_calibracion_cero": False,
                "pregunta_calibracion": "",
                "datos_faltantes": [
                    "El motor de IA no está disponible para analizar el datasheet. "
                    "Indica la sensibilidad (ej. 1.4 mV/G) y el offset en mV."
                ],
                "modelo_conversion": None
            }

        contexto = {
            "referencia": referencia,
            "fabricante": fabricante,
            "magnitud_declarada": magnitud,
            "perfil_tecnico_previo": perfil_tecnico or {},
            "respuestas_usuario": respuestas_usuario or {},
            "observaciones_visuales": evidencias_visuales or [],
            "texto_datasheet": (texto_datasheet or "")[:28000]
        }

        prompt = (
            "Eres un ingeniero de instrumentación y metrología. Analiza exclusivamente "
            "la documentación técnica, datasheet y evidencias proporcionadas para determinar "
            "cómo convertir la señal eléctrica medida por el microcontrolador (en mV o V) "
            "a la magnitud física real del sensor (por ejemplo, campo magnético en Teslas 'T', "
            "temperatura en '°C', presión en 'kPa', etc.).\n\n"
            "REGLAS ESTRICTAS:\n"
            "1. NO inventes coeficientes, sensibilidades ni rangos que no estén respaldados "
            "en el datasheet o en los datos técnicos aportados.\n"
            "2. Si el sensor mide campo magnético (ej. sensor de efecto Hall), expresa la "
            "unidad_salida en Teslas ('T'), convirtiendo adecuadamente si el datasheet da "
            "la sensibilidad en mV/G (1 T = 10000 G) o mV/mT (1 T = 1000 mT).\n"
            "3. Identifica el comportamiento matemático exacto (tipo_funcion): 'lineal', "
            "'polinomica', 'exponencial', 'logaritmica', 'steinhart_hart', 'por_tramos' o 'umbral_binario'.\n"
            "3b. Si el sensor es binario/digital o de comparador (ej. FC-51, LM393, detector de obstáculos "
            "o presencia) y el usuario aporta dos voltajes de estado o un umbral, NO lo rechaces por falta "
            "de curva continua ni pidas puntos [x, y] ni distancia en cm. Usa tipo_funcion = 'umbral_binario', "
            "unidad_salida = 'estado', requiere_calibracion_cero = false, calculando umbral = (V_alto + V_bajo)/2, "
            "histeresis opcional (<= 25% de la diferencia), activo_bajo = (V_activo < V_inactivo), "
            "estado_activo y estado_inactivo.\n"
            "3c. Si el sensor es un termistor NTC (ej. KY-013) y el usuario o datasheet aporta coeficientes "
            "de Steinhart-Hart (A, B, C) o parametros Beta (R25 y Beta, convertibles con "
            "A = 1/298.15 - (1/Beta)*ln(R25), B = 1/Beta, C = 0.0) junto con la resistencia fija/equivalente "
            "y Vcc, usa tipo_funcion = 'steinhart_hart', unidad_salida = '°C', requiere_calibracion_cero = false, "
            "y rellena explicitamente en parametros: 'A', 'B', 'C' (en mayusculas, para R en Ohmios y T en Kelvin), "
            "'r_fija' (en Ohmios, usando la resistencia equivalente si hay pull-down en paralelo), "
            "'v_cc' (en voltios), 'unidad_v_cc': 'V' y 'ntc_a_gnd' (false si el NTC va a Vcc y el voltaje "
            "sube al calentar; true si el NTC va a GND y el voltaje baja al calentar).\n"
            "4. Indica rango_entrada (min y max en mV o V) y rango_salida (min y max en unidad_salida; en umbral_binario usa 0 y 1).\n"
            "5. Si el sensor tiene punto cero dependiente de Vcc o tolerancia de offset (como "
            "sensores Hall ratiométricos donde 0 T ≈ Vcc/2), marca requiere_calibracion_cero = true "
            "y redacta una pregunta breve en pregunta_calibracion.\n"
            "6. Si falta información indispensable (sensibilidad, tipo de curva, rangos min/max "
            "o no hay datasheet), marca conversion_posible = false y detalla exactamente qué "
            "información o PDF se necesita en datos_faltantes.\n\n"
            "Responde ÚNICAMENTE con un objeto JSON válido con esta estructura exacta:\n"
            "{\n"
            '  "conversion_posible": true/false,\n'
            '  "requiere_calibracion_cero": true/false,\n'
            '  "pregunta_calibracion": "texto o vacío",\n'
            '  "datos_faltantes": ["lista de datos faltantes si conversion_posible es false"],\n'
            '  "modelo_conversion": {\n'
            '    "magnitud": "ej. Campo magnético",\n'
            '    "unidad_entrada": "mV",\n'
            '    "unidad_salida": "T",\n'
            '    "tipo_funcion": "lineal | polinomica | exponencial | logaritmica | steinhart_hart | por_tramos | umbral_binario",\n'
            '    "parametros": {\n'
            '      "pendiente": 0.0,\n'
            '      "sensibilidad": 0.0,\n'
            '      "offset_entrada": 0.0,\n'
            '      "offset_salida": 0.0,\n'
            '      "coeficientes": [],\n'
            '      "a": 0.0,\n'
            '      "b": 0.0,\n'
            '      "c": 0.0,\n'
            '      "A": 0.0,\n'
            '      "B": 0.0,\n'
            '      "C": 0.0,\n'
            '      "r_fija": 0.0,\n'
            '      "v_cc": 3.3,\n'
            '      "unidad_v_cc": "V",\n'
            '      "ntc_a_gnd": false,\n'
            '      "puntos": [],\n'
            '      "umbral": 0.0,\n'
            '      "histeresis": 0.0,\n'
            '      "activo_bajo": true,\n'
            '      "estado_activo": "",\n'
            '      "estado_inactivo": ""\n'
            "    },\n"
            '    "rango_entrada": {"min": 0.0, "max": 3300.0, "unidad": "mV"},\n'
            '    "rango_salida": {"min": -0.1, "max": 0.1, "unidad": "T"},\n'
            '    "ecuacion_legible": "B (T) = (V_out - V_0) / S"\n'
            "  }\n"
            "}\n\n"
            "EVIDENCIA TÉCNICA:\n"
            + json.dumps(contexto, ensure_ascii=False, default=str)
        )

        try:
            respuesta = self.ai_manager.generar_contenido(
                contenidos=prompt,
                temperatura=0.0,
                respuesta_json=True
            )

            texto = (getattr(respuesta, "text", "") or "").strip()
            texto = re.sub(r"^```(?:json)?\s*|\s*```$", "", texto, flags=re.IGNORECASE).strip()
            resultado = json.loads(texto)

            if not isinstance(resultado, dict):
                raise ValueError("Respuesta JSON no válida de Gemini.")

            if resultado.get("conversion_posible"):
                modelo = resultado.get("modelo_conversion")
                valido, motivo = self._validar_modelo_conversion(modelo)
                if not valido:
                    resultado["conversion_posible"] = False
                    resultado.setdefault("datos_faltantes", []).append(motivo)
                elif self._normalizar(modelo.get("tipo_funcion", "")) == "umbral_binario":
                    resultado["requiere_calibracion_cero"] = False

            if not resultado.get("conversion_posible"):
                texto_combinado = f"{texto_datasheet or ''}\n{json.dumps(respuestas_usuario or {}, ensure_ascii=False)}"
                modelo_local = self._extraer_modelo_conversion_local(
                    referencia=referencia,
                    magnitud=magnitud,
                    texto_datasheet=texto_combinado,
                    perfil_tecnico=perfil_tecnico
                )
                if modelo_local and self._normalizar(modelo_local.get("tipo_funcion", "")) == "umbral_binario":
                    return {
                        "conversion_posible": True,
                        "requiere_calibracion_cero": False,
                        "pregunta_calibracion": "",
                        "datos_faltantes": [],
                        "modelo_conversion": modelo_local
                    }

            return resultado

        except Exception as exc:
            tipo_err = self._clasificar_error_gemini(exc)
            if tipo_err in {"cuota", "saturado"}:
                self.logger.warning(
                    "Gemini no disponible (%s) al extraer modelo de conversión; usando respaldo local.",
                    tipo_err
                )
            else:
                self.logger.exception("Error extrayendo modelo de conversión con Gemini.")

            texto_combinado = f"{texto_datasheet or ''}\n{json.dumps(respuestas_usuario or {}, ensure_ascii=False)}"
            modelo_local = self._extraer_modelo_conversion_local(
                referencia=referencia,
                magnitud=magnitud,
                texto_datasheet=texto_combinado,
                perfil_tecnico=perfil_tecnico
            )
            if modelo_local:
                return {
                    "conversion_posible": True,
                    "requiere_calibracion_cero": False,
                    "pregunta_calibracion": "",
                    "datos_faltantes": [],
                    "modelo_conversion": modelo_local
                }

            if tipo_err == "saturado":
                mensaje_faltante = (
                    "El servidor de Gemini está temporalmente congestionado (error 503). "
                    "Puedes reenviar el mensaje en unos segundos o escribir directamente "
                    "la sensibilidad y el offset (ej. Sensibilidad: 1.4 mV/G, Offset: 1650 mV)."
                )
            elif tipo_err == "cuota":
                mensaje_faltante = (
                    "Se alcanzó el límite diario de peticiones gratuitas de Gemini (error 429). "
                    "Escribe directamente la sensibilidad y el offset (ej. Sensibilidad: 1.4 mV/G, Offset: 1650 mV)."
                )
            else:
                mensaje_faltante = (
                    "No se pudo verificar la ecuación de conversión con la documentación actual. "
                    "Adjunta el datasheet en PDF o indica la sensibilidad, el tipo de curva y los rangos mínimo y máximo."
                )

            return {
                "conversion_posible": False,
                "requiere_calibracion_cero": False,
                "pregunta_calibracion": "",
                "datos_faltantes": [mensaje_faltante],
                "modelo_conversion": None
            }

    # --------------------------------------------------
    # GESTORES AUXILIARES
    # --------------------------------------------------

    def _obtener_sensor_manager(self):

        return (
            self.sensor_manager
            or getattr(self.ai_manager, "sensor_manager", None)
        )

    def _obtener_identificador_sensores(self):

        return (
            self.identificador_sensores
            or getattr(self.ai_manager, "identificador_sensores", None)
        )

    def _obtener_datasheet_manager(self):

        return (
            self.datasheet_manager
            or getattr(self.ai_manager, "datasheet_manager", None)
        )

    def _obtener_perfil_datasheet_confirmado(self, referencia):
        """Obtiene el perfil compartido exacto del DatasheetManager."""
        referencia = str(referencia or "").strip()
        if not referencia:
            return None
        ds_mod = self._obtener_datasheet_manager()
        if ds_mod is None or not callable(getattr(ds_mod, "listar_perfiles", None)):
            return None
        try:
            perfiles = ds_mod.listar_perfiles()
        except Exception:
            self.logger.exception("No se pudieron consultar los perfiles del DatasheetManager.")
            return None
        if not isinstance(perfiles, dict):
            return None
        perfil = perfiles.get(referencia)
        if isinstance(perfil, dict):
            return copy.deepcopy(perfil)
        clave_normalizada = self._normalizar_id_sensor(referencia)
        for clave, candidato in perfiles.items():
            if (isinstance(candidato, dict)
                    and self._normalizar_id_sensor(clave) == clave_normalizada):
                return copy.deepcopy(candidato)
        return None

    def _destinatarios_notificacion_sensor(self):
        """Obtiene los chat_id activos que pueden recibir avisos operativos."""
        with self.lock:
            chats = dict(self.chats_usuarios)
            monitoreando = set(self.monitoreo_usuarios)

        if not chats:
            return []

        if monitoreando:
            ordenados = [
                (uid, chats[uid])
                for uid in monitoreando
                if uid in chats
            ]
            for uid, cid in chats.items():
                if uid not in monitoreando:
                    ordenados.append((uid, cid))
            return ordenados

        return list(chats.items())

    async def _enviar_mensaje_proactivo(self, chat_id, contenido_html):

        if self.application is None or chat_id is None:
            return

        for fragmento in self._dividir_html(contenido_html):
            await self.application.bot.send_message(
                chat_id=chat_id,
                text=fragmento,
                parse_mode=ParseMode.HTML
            )
            self._publicar_oled(
                "telegram_salida",
                self._texto_plano_oled(fragmento)
            )

    def _puede_alertar_evento(self, clave_evento, cooldown):

        ahora = time.monotonic()
        with self.lock:
            ultimo = self.ultimas_alertas_conexion.get(clave_evento, 0.0)
            if ahora - ultimo < cooldown:
                return False
            self.ultimas_alertas_conexion[clave_evento] = ahora
            return True

    # --------------------------------------------------
    # HOOKS PÚBLICOS PARA EVENTOS DE SENSORES Y CONEXIÓN
    # --------------------------------------------------

    def notificar_sensor_nuevo(self, datos_sensor):
        """Hook seguro: solo programa el aviso ante presencia física explícita."""
        if not isinstance(datos_sensor, dict):
            return
        presencia = datos_sensor.get("presencia_fisica_detectada")
        if not isinstance(presencia, bool):
            presencia = datos_sensor.get("sensor_presente")
        if presencia is not True or datos_sensor.get("_retain") is True:
            return

        loop = self.loop
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(
                self._programar_confirmacion_sensor_conectado,
                copy.deepcopy(datos_sensor)
            )
        except RuntimeError:
            self.logger.warning("No se pudo programar aviso de conexión de sensor.")

    def notificar_cambio_conexion(self, evento):
        """
        Informa desconexiones/reconexiones de sensores o del ESP32
        y actualiza el acceso a la opción 7 (Datos en tiempo real).
        """
        loop = self.loop
        if loop is None or loop.is_closed() or not isinstance(evento, dict):
            return
        try:
            loop.call_soon_threadsafe(
                self._programar_alerta_conexion,
                copy.deepcopy(evento)
            )
        except RuntimeError:
            self.logger.warning("No se pudo programar alerta de conexión.")

    def notificar_lectura_invalida(self, sensor_id, detalle="", datos_sensor=None):
        """Informa que se recibió una lectura inválida sin borrar el perfil."""
        evento = {
            "tipo": "lectura_invalida",
            "sensor_id": str(sensor_id),
            "detalle": str(detalle),
            "datos_sensor": copy.deepcopy(datos_sensor) if isinstance(datos_sensor, dict) else {}
        }
        self.notificar_cambio_conexion(evento)

    def _programar_confirmacion_sensor_conectado(self, datos_sensor):

        if self.detener_evento.is_set() or self.application is None:
            return

        asyncio.create_task(
            self._manejar_deteccion_conexion_sensor(datos_sensor)
        )

    def _programar_alerta_conexion(self, evento):

        if self.detener_evento.is_set() or self.application is None:
            return

        asyncio.create_task(
            self._procesar_alerta_conexion(evento)
        )

    async def _manejar_deteccion_conexion_sensor(self, datos_sensor):
        """Notifica solo una detección física explícita, no una señal de canal."""
        if not isinstance(datos_sensor, dict):
            return

        sid_texto = str(datos_sensor.get("sensor_id") or "").strip()
        identidad_confirmada = bool(
            sid_texto and self._identificacion_fisica_confirmada(sid_texto)
        )

        # En un canal sin identidad física solo vale el campo explícito del
        # firmware. No aceptar sensor_presente/conectado inferidos de un evento.
        presencia = datos_sensor.get("presencia_fisica_detectada")
        if identidad_confirmada and not isinstance(presencia, bool):
            presencia = datos_sensor.get("sensor_presente")
        if identidad_confirmada and not isinstance(presencia, bool):
            presencia = datos_sensor.get("presente")

        if presencia is not True or datos_sensor.get("_retain") is True:
            return

        sensor_id = sid_texto if identidad_confirmada else ""
        id_candidato = (
            sid_texto
            if sid_texto and not self._es_canal_virtual(sid_texto) and not sensor_id
            else str(datos_sensor.get("id_candidato") or "").strip()
        )
        canal_id = str(
            datos_sensor.get("canal_id")
            or datos_sensor.get("canal")
            or datos_sensor.get("gpio")
            or datos_sensor.get("pin")
            or ""
        ).strip()

        with self.lock:
            ya_detectado = bool(self.presencia_sensor_controlador)
            self.presencia_sensor_controlador = True
            self.datos_presencia_sensor = copy.deepcopy(datos_sensor)

            if sensor_id:
                self.sensor_activo["conectado"] = True
                self.sensor_activo["sensor_id"] = sensor_id
                self.sensor_activo["device_id"] = str(
                    datos_sensor.get("device_id")
                    or datos_sensor.get("dispositivo_id")
                    or datos_sensor.get("nodo")
                    or self.sensor_activo.get("device_id")
                    or ""
                ).strip()
                self.sensor_activo["channel_id"] = str(
                    datos_sensor.get("channel_id")
                    or datos_sensor.get("canal_id")
                    or datos_sensor.get("canal")
                    or self.sensor_activo.get("channel_id")
                    or ""
                ).strip()
                self.sensor_activo["canal_id"] = self.sensor_activo["channel_id"]
                self.sensor_activo["identificacion_confirmada"] = True
                self.sensor_activo["datos_sensor"] = copy.deepcopy(datos_sensor)
                if "valor" in datos_sensor:
                    self.sensor_activo["ultima_lectura_raw"] = datos_sensor.get("valor")
                    self.sensor_activo["ultima_unidad_raw"] = str(datos_sensor.get("unidad") or "")
                    self.sensor_activo["ultima_lectura_fecha"] = (
                        datos_sensor.get("fecha")
                        or datos_sensor.get("timestamp")
                        or datos_sensor.get("fecha_recepcion")
                    )
                    self.sensor_activo["origen_ultima_lectura"] = "evento_mqtt"

            if ya_detectado:
                return

            clave_estado = sensor_id or f"canal:{canal_id or 'sin_canal'}"
            self.estados_conexion_sensores[clave_estado] = "conectado"

        destinatarios = self._destinatarios_notificacion_sensor()
        for usuario_id, chat_id in destinatarios:
            with self.lock:
                if usuario_id in self.usuarios_aviso_sensor_conectado:
                    continue
                if usuario_id in self.flujos_confirmacion_sensor:
                    continue

            mensaje_html = self._construir_aviso_sensor_conectado_para_usuario(
                usuario_id,
                {
                    **copy.deepcopy(datos_sensor),
                    "sensor_id": sensor_id,
                    "id_candidato": id_candidato,
                    "canal_id": canal_id,
                    "presencia_fisica_detectada": True
                }
            )

            try:
                await self._enviar_mensaje_proactivo(chat_id, mensaje_html)
                with self.lock:
                    self.usuarios_aviso_sensor_conectado.add(usuario_id)
            except Exception:
                self.logger.exception(
                    "No se pudo enviar aviso de sensor conectado al usuario %s.",
                    usuario_id
                )

    async def _procesar_alerta_conexion(self, evento):
        """
        Gestiona los estados del controlador y de los sensores físicos
        por separado.

        Una desconexión del controlador no significa que el sensor
        físico haya sido desconectado.
        """

        if not isinstance(evento, dict):
            return

        tipo = self._normalizar(evento.get("tipo", ""))

        sensor_id = str(
            evento.get("sensor_id") or ""
        ).strip()

        dispositivo_id = str(
            evento.get("device_id")
            or evento.get("dispositivo_id")
            or evento.get("nodo")
            or "ESP32"
        ).strip()

        detalle = str(
            evento.get("detalle") or ""
        ).strip()

        datos_sensor = evento.get("datos_sensor") or {}

        mensaje_html = ""
        enviar_menu_base = False

        # --------------------------------------------------
        # IDENTIFICADORES Y ESTADOS
        # --------------------------------------------------

        sensor_id_normalizado = (
            self._normalizar_id_sensor(sensor_id)
            if sensor_id
            else ""
        )

        with self.lock:

            sensor_activo_id = str(
                self.sensor_activo.get("sensor_id") or ""
            ).strip()

            sensor_activo_id_normalizado = (
                self._normalizar_id_sensor(sensor_activo_id)
                if sensor_activo_id
                else ""
            )

            mismo_sensor_activo = (
                bool(sensor_id_normalizado)
                and bool(sensor_activo_id_normalizado)
                and sensor_id_normalizado
                == sensor_activo_id_normalizado
            )

        # --------------------------------------------------
        # 1. CONTROLADOR DESCONECTADO
        # --------------------------------------------------

        if tipo in {
            "esp32_desconectado",
            "dispositivo_desconectado"
        }:

            with self.lock:

                previo = self.estados_conexion_dispositivos.get(
                    dispositivo_id
                )

                if previo == "desconectado":
                    return

                self.estados_conexion_dispositivos[
                    dispositivo_id
                ] = "desconectado"

                # Se conserva la identidad, ficha y calibración.
                # Solamente se bloquea temporalmente el tiempo real.
                self.sensor_activo["conectado"] = False
                # Al perder el controlador dejamos la presencia pendiente de
                # una nueva confirmación MQTT cuando se restablezca la conexión.
                self.presencia_sensor_controlador = False
                self.datos_presencia_sensor = {}
                self.usuarios_aviso_sensor_conectado.clear()
                self.esperando_confirmacion_tiempo_real.clear()

                for uid, flujo in list(self.flujos_confirmacion_sensor.items()):
                    if isinstance(flujo, dict) and flujo.get("etapa") in {
                        "esperando_tipo_sensor_conectado",
                        "esperando_confirmacion_identidad",
                    }:
                        self.flujos_confirmacion_sensor.pop(uid, None)

                # La presencia física queda pendiente de verificar
                # cuando se recupere la comunicación.
                if sensor_activo_id_normalizado:
                    self.estados_conexion_sensores[
                        sensor_activo_id
                    ] = "desconocido"

                usuarios_en_vivo = list(
                    self.monitoreo_usuarios
                )

                self.monitoreo_usuarios.clear()

            enviar_menu_base = bool(usuarios_en_vivo)

            mensaje_html = (
                "🔌 <b>Pérdida de comunicación con el controlador</b>\n\n"
                f"El dispositivo <b>{html.escape(dispositivo_id)}</b> "
                "dejó de responder.\n\n"
                "• Se suspendieron los datos en tiempo real.\n"
                "• La identidad y calibración del sensor se conservaron.\n"
                "• La presencia física del sensor deberá verificarse "
                "cuando vuelva la comunicación."
            )

        # --------------------------------------------------
        # 2. CONTROLADOR CONECTADO
        # --------------------------------------------------

        elif tipo in {
            "esp32_conectado",
            "dispositivo_conectado",
            "esp32_reconectado"
        }:

            with self.lock:

                previo = self.estados_conexion_dispositivos.get(
                    dispositivo_id
                )

                if previo != "desconectado":
                    return

                self.estados_conexion_dispositivos[
                    dispositivo_id
                ] = "conectado"

                # No se marca automáticamente el sensor como
                # conectado. Esperamos su propio estado MQTT.

            mensaje_html = (
                "🟢 <b>Comunicación restablecida con el controlador</b>\n\n"
                f"El dispositivo <b>{html.escape(dispositivo_id)}</b> "
                "volvió a conectarse.\n\n"
                "El sensor físico todavía debe confirmar su presencia "
                "antes de habilitar los datos en tiempo real."
            )

        # --------------------------------------------------
        # 3. DESCONEXIÓN DE PRESENCIA EN CANAL SIN ID FÍSICO
        # --------------------------------------------------

        elif tipo in {"sensor_canal_desconectado", "sensor_canal_ausente"} and not sensor_id_normalizado:
            clave_canal = str(
                evento.get("channel_id")
                or evento.get("canal_id")
                or evento.get("canal")
                or self.sensor_activo.get("channel_id")
                or self.sensor_activo.get("canal_id")
                or "canal_sin_id"
            ).strip()
            disp_canal = str(
                evento.get("device_id")
                or evento.get("dispositivo_id")
                or evento.get("nodo")
                or self.sensor_activo.get("device_id")
                or self.sensor_activo.get("dispositivo_id")
                or dispositivo_id
                or ""
            ).strip()

            with self.lock:
                sid_previo = str(self.sensor_activo.get("sensor_id") or "").strip()
                tenia_estado_activo = (
                    self.presencia_sensor_controlador
                    or bool(self.sensor_activo.get("conectado"))
                    or bool(sid_previo)
                    or self.ultimo_sensor_confirmado is not None
                )
                self.presencia_sensor_controlador = False
                self.datos_presencia_sensor = {}
                self.usuarios_aviso_sensor_conectado.clear()
                self.ultimo_sensor_confirmado = None

                # Limpiar vinculación activa sin borrar fichas ni historial.
                self.sensor_activo["conectado"] = False
                self.sensor_activo["sensor_id"] = ""
                self.sensor_activo["referencia"] = ""
                self.sensor_activo["fabricante"] = ""
                self.sensor_activo["channel_id"] = ""
                self.sensor_activo["canal_id"] = ""
                self.sensor_activo["device_id"] = ""
                self.sensor_activo["dispositivo_id"] = ""
                self.sensor_activo["identificacion_confirmada"] = False
                self.sensor_activo["conversion_lista"] = False
                self.sensor_activo["modelo_conversion"] = None
                self.sensor_activo["datos_sensor"] = {}

                usuarios_en_vivo = list(self.monitoreo_usuarios)
                self.monitoreo_usuarios.clear()
                self.esperando_confirmacion_tiempo_real.clear()

                self.estados_conexion_sensores[f"canal:{clave_canal}"] = "desconectado"
                if sid_previo:
                    self.estados_conexion_sensores.pop(sid_previo, None)

                for uid, flujo in list(self.flujos_confirmacion_sensor.items()):
                    if isinstance(flujo, dict):
                        self.flujos_confirmacion_sensor.pop(uid, None)

            sm_desv = self._obtener_sensor_manager()
            if sm_desv is not None:
                if disp_canal and clave_canal and clave_canal != "canal_sin_id" and callable(
                    getattr(sm_desv, "desasociar_canal", None)
                ):
                    try:
                        sm_desv.desasociar_canal(disp_canal, clave_canal)
                    except Exception:
                        self.logger.exception(
                            "No se pudo desvincular el canal %s/%s tras desconexión de canal.",
                            disp_canal,
                            clave_canal,
                        )
                if sid_previo and callable(getattr(sm_desv, "desasociar_sensor", None)):
                    try:
                        sm_desv.desasociar_sensor(sid_previo)
                    except Exception:
                        self.logger.exception(
                            "No se pudo desvincular el sensor %s tras desconexión de canal.",
                            sid_previo,
                        )
            if sid_previo:
                self._limpiar_vinculo_mqtt_sensor(sid_previo)

            if not tenia_estado_activo and not usuarios_en_vivo:
                return

            enviar_menu_base = bool(usuarios_en_vivo)
            mensaje_html = (
                "🔌 <b>El controlador dejó de detectar el sensor</b>\n\n"
                f"• <b>Canal:</b> <code>{html.escape(clave_canal)}</code>\n"
                "La presencia física dejó de estar activa y el canal quedó libre. "
                "Si conectas un sensor nuevamente, te avisaré para identificarlo."
            )

        # --------------------------------------------------
        # 4. SENSOR FÍSICO DESCONECTADO
        # --------------------------------------------------

        elif tipo in {
            "sensor_desconectado",
            "sensor_ausente"
        }:

            # Sin identidad física no se puede declarar que un
            # sensor determinado se desconectó.
            if not sensor_id_normalizado:
                self.logger.warning(
                    "Se ignoró un evento de desconexión sin "
                    "identificador físico de sensor."
                )
                return

            with self.lock:

                previo = self.estados_conexion_sensores.get(
                    sensor_id
                )

                if previo == "desconectado":
                    return

                self.estados_conexion_sensores.pop(sensor_id, None)

                usuarios_en_vivo = []
                disp_desvincular = str(
                    evento.get("device_id")
                    or evento.get("dispositivo_id")
                    or evento.get("nodo")
                    or datos_sensor.get("device_id")
                    or datos_sensor.get("dispositivo_id")
                    or datos_sensor.get("nodo")
                    or self.sensor_activo.get("device_id")
                    or self.sensor_activo.get("dispositivo_id")
                    or dispositivo_id
                    or ""
                ).strip()
                canal_desvincular = str(
                    evento.get("channel_id")
                    or evento.get("canal_id")
                    or evento.get("canal")
                    or datos_sensor.get("channel_id")
                    or datos_sensor.get("canal_id")
                    or datos_sensor.get("canal")
                    or self.sensor_activo.get("channel_id")
                    or self.sensor_activo.get("canal_id")
                    or ""
                ).strip()

                if canal_desvincular:
                    self.estados_conexion_sensores[f"canal:{canal_desvincular}"] = "desconectado"

                ultimo_id = str(
                    (self.ultimo_sensor_confirmado or {}).get("sensor_id") or ""
                ).strip()
                if (
                    mismo_sensor_activo
                    or (
                        ultimo_id
                        and self._normalizar_id_sensor(ultimo_id) == sensor_id_normalizado
                    )
                ):
                    self.ultimo_sensor_confirmado = None

                if mismo_sensor_activo or not sensor_activo_id_normalizado:

                    nombre_previo = (
                        self.sensor_activo.get("referencia")
                        or datos_sensor.get("referencia")
                        or sensor_id
                    )

                    # Se conservan ficha, calibración y documentación en memoria,
                    # pero se desvincula el canal físico para exigir nueva confirmación.
                    self.sensor_activo["conectado"] = False
                    self.sensor_activo["sensor_id"] = ""
                    self.sensor_activo["referencia"] = ""
                    self.sensor_activo["fabricante"] = ""
                    self.sensor_activo["channel_id"] = ""
                    self.sensor_activo["canal_id"] = ""
                    self.sensor_activo["device_id"] = ""
                    self.sensor_activo["dispositivo_id"] = ""
                    self.sensor_activo["identificacion_confirmada"] = False
                    self.sensor_activo["conversion_lista"] = False
                    self.sensor_activo["modelo_conversion"] = None
                    self.sensor_activo["datos_sensor"] = {}
                    self.presencia_sensor_controlador = False
                    self.datos_presencia_sensor = {}
                    self.usuarios_aviso_sensor_conectado.clear()

                    usuarios_en_vivo = list(
                        self.monitoreo_usuarios
                    )

                    self.monitoreo_usuarios.clear()

                    self.esperando_confirmacion_tiempo_real.clear()

                    for uid, flujo in list(self.flujos_confirmacion_sensor.items()):
                        if isinstance(flujo, dict):
                            self.flujos_confirmacion_sensor.pop(uid, None)

                else:
                    nombre_previo = (
                        datos_sensor.get("referencia")
                        or sensor_id
                    )

                sm_desv = self._obtener_sensor_manager()
                if sm_desv is not None:
                    if disp_desvincular and canal_desvincular and callable(
                        getattr(sm_desv, "desasociar_canal", None)
                    ):
                        try:
                            sm_desv.desasociar_canal(
                                disp_desvincular,
                                canal_desvincular
                            )
                        except Exception:
                            self.logger.exception(
                                "No se pudo desvincular el canal %s/%s tras desconexión.",
                                disp_desvincular,
                                canal_desvincular
                            )
                    if callable(getattr(sm_desv, "desasociar_sensor", None)):
                        try:
                            sm_desv.desasociar_sensor(sensor_id)
                        except Exception:
                            self.logger.exception(
                                "No se pudo desvincular el sensor %s tras desconexión.",
                                sensor_id
                            )

            self._limpiar_vinculo_mqtt_sensor(sensor_id)

            enviar_menu_base = bool(usuarios_en_vivo)

            mensaje_html = (
                "⚠️ <b>Se desconectó un sensor físico</b>\n\n"
                f"• <b>Sensor:</b> "
                f"<b>{html.escape(str(nombre_previo))}</b>\n"
                + (
                    f"• <b>Detalle:</b> {html.escape(detalle)}\n"
                    if detalle else ""
                )
                + "\n"
                "<i>La identidad y la documentación del sensor "
                "se conservan, pero el canal quedó desvinculado.</i>\n"
                "Los datos en tiempo real quedan suspendidos hasta "
                "identificar nuevamente el sensor conectado."
            )

        # --------------------------------------------------
        # 4. SENSOR FÍSICO CONECTADO
        # --------------------------------------------------

        elif tipo in {
            "sensor_conectado",
            "sensor_presente"
        }:

            if not sensor_id_normalizado:
                return

            with self.lock:

                previo = self.estados_conexion_sensores.get(
                    sensor_id
                )

                self.estados_conexion_sensores[
                    sensor_id
                ] = "conectado"

                if mismo_sensor_activo:
                    self.presencia_sensor_controlador = True
                    # Solo se recupera el acceso si su identidad
                    # y conversión ya estaban confirmadas.
                    if (
                        self.sensor_activo.get(
                            "identificacion_confirmada"
                        )
                        and self.sensor_activo.get(
                            "conversion_lista"
                        )
                    ):
                        self.sensor_activo["conectado"] = True

                nombre_sensor = (
                    self.sensor_activo.get("referencia")
                    if mismo_sensor_activo
                    else None
                ) or sensor_id

            if previo not in {
                "desconectado",
                "desconocido"
            }:
                return

            mensaje_html = (
                "🟢 <b>Sensor físico detectado</b>\n\n"
                f"• <b>Sensor:</b> "
                f"<b>{html.escape(str(nombre_sensor))}</b>\n\n"
                "Se recibió nuevamente el estado de presencia del sensor."
            )

        # --------------------------------------------------
        # 5. LECTURA INVÁLIDA
        # --------------------------------------------------

        elif tipo == "lectura_invalida" and sensor_id_normalizado:

            if not self._puede_alertar_evento(
                f"invalida_{sensor_id}",
                self.COOLDOWN_ALERTA_SEGUNDOS
            ):
                return

            nombre_legible, _ = self._nombre_legible_sensor(
                {
                    "sensor_id": sensor_id,
                    **datos_sensor
                }
            )

            valor = datos_sensor.get("valor")

            mensaje_html = (
                "🚫 <b>Medición inválida recibida</b>\n\n"
                f"• <b>Sensor:</b> "
                f"<b>{html.escape(nombre_legible)}</b>\n"
                + (
                    f"• <b>Valor recibido:</b> "
                    f"<code>{html.escape(str(valor))}</code>\n"
                    if valor is not None else ""
                )
                + (
                    f"• <b>Detalle:</b> "
                    f"{html.escape(detalle)}\n"
                    if detalle else ""
                )
                + "\n<i>Esta muestra fue descartada.</i>"
            )

        # --------------------------------------------------
        # 6. ENVIAR NOTIFICACIONES
        # --------------------------------------------------

        if not mensaje_html:
            return

        destinatarios = self._destinatarios_notificacion_sensor()

        for _, chat_id in destinatarios:

            try:

                await self._enviar_mensaje_proactivo(
                    chat_id,
                    mensaje_html
                )

                if enviar_menu_base:

                    await self._enviar_mensaje_proactivo(
                        chat_id,
                        self.generar_menu_principal()
                    )

            except Exception:

                self.logger.exception(
                    "No se pudo enviar alerta operativa (%s).",
                    tipo
                )

    # --------------------------------------------------
    # CATÁLOGO UNIFICADO DE SENSORES / FICHAS GUARDADOS
    # --------------------------------------------------


    def _listar_sensores_registrados_disponibles(self):
        """
        Construye un catálogo separado en:
        - modelos/perfiles compartidos;
        - unidades físicas con identidad confirmada.

        Un modelo, GPIO o canal nunca se convierte en sensor_id.
        """
        catalogo = {}
        fichas = self._obtener_fichas()
        sm = self._obtener_sensor_manager()
        identificador = self._obtener_identificador_sensores()
        ds_mod = self._obtener_datasheet_manager()

        sensores_db = (
            sm.obtener_sensores()
            if sm is not None and hasattr(sm, "obtener_sensores")
            else {}
        )
        if not isinstance(sensores_db, dict):
            sensores_db = {}

        perfiles = (
            ds_mod.listar_perfiles()
            if ds_mod is not None and hasattr(ds_mod, "listar_perfiles")
            else {}
        )
        if not isinstance(perfiles, dict):
            perfiles = {}

        # 1. Fichas compartidas por modelo.
        for clave, ficha in fichas.items():
            if not isinstance(ficha, dict) or ficha.get("sensor_id"):
                continue

            referencia = str(
                ficha.get("referencia")
                or ficha.get("modelo")
                or ficha.get("nombre")
                or clave
            ).strip()
            normalizado = self._normalizar_id_sensor(referencia)
            if not normalizado or self._es_canal_virtual(referencia):
                continue

            perfil = (
                ficha.get("datos_tecnicos_datasheet")
                or ficha.get("perfil_tecnico")
                or perfiles.get(referencia)
                or {}
            )
            if not isinstance(perfil, dict):
                perfil = {}

            perfil_ds = perfiles.get(referencia)
            if isinstance(perfil_ds, dict):
                perfil = {**perfil_ds, **perfil}

            item = {
                "clave": str(clave),
                "sensor_id": "",
                "fuente": "modelo",
                "referencia": referencia,
                "fabricante": str(
                    ficha.get("fabricante")
                    or perfil.get("fabricante")
                    or ""
                ),
                "magnitud": str(
                    ficha.get("tipo")
                    or ficha.get("magnitud")
                    or perfil.get("magnitud")
                    or ""
                ),
                "pin": "",
                "unidad": str(
                    ficha.get("unidad")
                    or perfil.get("unidad_magnitud")
                    or ""
                ),
                "ficha": ficha,
                "lectura_db": None,
                "identificacion": None,
                "perfil_tecnico": copy.deepcopy(perfil)
            }
            catalogo[f"modelo:{normalizado}"] = item

        # 2. Unidades físicas: solo se incorporan si IdentificadorSensores
        # contiene una confirmación explícita para ese sensor_id.
        if identificador is not None:
            identificaciones = identificador.obtener_identificaciones()
            if isinstance(identificaciones, dict):
                for sensor_id, registro in identificaciones.items():
                    sid = str(sensor_id or "").strip()
                    if (
                        not sid
                        or self._es_canal_virtual(sid)
                        or not identificador.esta_confirmado(sid)
                        or not isinstance(registro, dict)
                    ):
                        continue

                    confirmacion = registro.get("identificacion_confirmada")
                    datos_confirmados = (
                        confirmacion.get("datos", {})
                        if isinstance(confirmacion, dict)
                        else {}
                    )
                    if not isinstance(datos_confirmados, dict):
                        datos_confirmados = {}

                    lectura = sensores_db.get(sid)
                    if not isinstance(lectura, dict):
                        lectura = None

                    ficha_fisica = self._obtener_ficha_sensor(sid)
                    referencia = str(
                        datos_confirmados.get("referencia")
                        or datos_confirmados.get("modelo")
                        or (
                            ficha_fisica.get("referencia")
                            if isinstance(ficha_fisica, dict)
                            else ""
                        )
                        or (
                            lectura.get("referencia")
                            or lectura.get("modelo")
                            if isinstance(lectura, dict)
                            else ""
                        )
                        or sid
                    ).strip()

                    fabricante = str(
                        datos_confirmados.get("fabricante")
                        or (
                            ficha_fisica.get("fabricante")
                            if isinstance(ficha_fisica, dict)
                            else ""
                        )
                        or ""
                    )
                    magnitud = str(
                        datos_confirmados.get("magnitud")
                        or datos_confirmados.get("tipo")
                        or (
                            ficha_fisica.get("tipo")
                            if isinstance(ficha_fisica, dict)
                            else ""
                        )
                        or ""
                    )
                    pin = str(
                        datos_confirmados.get("gpio")
                        or datos_confirmados.get("pin")
                        or (
                            ficha_fisica.get("gpio")
                            or ficha_fisica.get("pin")
                            if isinstance(ficha_fisica, dict)
                            else ""
                        )
                        or ""
                    )
                    unidad = str(
                        datos_confirmados.get("unidad")
                        or (
                            ficha_fisica.get("unidad")
                            if isinstance(ficha_fisica, dict)
                            else ""
                        )
                        or ""
                    )

                    perfil = perfiles.get(referencia)
                    if not isinstance(perfil, dict):
                        perfil = {}

                    ficha_modelo = catalogo.get(
                        f"modelo:{self._normalizar_id_sensor(referencia)}"
                    )
                    if isinstance(ficha_modelo, dict):
                        perfil = {
                            **copy.deepcopy(ficha_modelo.get("perfil_tecnico") or {}),
                            **perfil
                        }
                        ficha_mod_dict = ficha_modelo.get("ficha")
                        if isinstance(ficha_mod_dict, dict):
                            if not isinstance(ficha_fisica, dict):
                                ficha_fisica = copy.deepcopy(ficha_mod_dict)
                                ficha_fisica["sensor_id"] = sid
                            elif (
                                not ficha_fisica.get("modelo_conversion")
                                and ficha_mod_dict.get("modelo_conversion")
                            ):
                                ficha_fisica = copy.deepcopy(ficha_fisica)
                                ficha_fisica["modelo_conversion"] = copy.deepcopy(
                                    ficha_mod_dict["modelo_conversion"]
                                )

                    catalogo[f"sensor:{self._normalizar_id_sensor(sid)}"] = {
                        "clave": sid,
                        "sensor_id": sid,
                        "fuente": "sensor_fisico",
                        "referencia": referencia,
                        "fabricante": fabricante,
                        "magnitud": magnitud,
                        "pin": pin,
                        "unidad": unidad,
                        "ficha": ficha_fisica,
                        "lectura_db": lectura,
                        "identificacion": copy.deepcopy(registro),
                        "perfil_tecnico": copy.deepcopy(perfil)
                    }

        # Ocultar fichas de modelo sueltas si ya existe unidad fisica confirmada del mismo modelo
        modelos_con_unidad = {
            self._normalizar_id_sensor(item.get("referencia") or "")
            for item in catalogo.values()
            if isinstance(item, dict) and item.get("fuente") == "sensor_fisico"
        }
        for ref_norm in modelos_con_unidad:
            if ref_norm:
                catalogo.pop(f"modelo:{ref_norm}", None)

        return list(catalogo.values())

    def _seleccionar_mejor_foto_sensor(self, sesion, modelo_final):
        candidatas = [
            f for f in (sesion.get("fotos_candidatas") or [])
            if isinstance(f, dict) and f.get("ruta") and f.get("es_foto_sensor_fisico", True)
        ]
        if not candidatas:
            return ""

        modelo_norm = self._normalizar(modelo_final or "")

        def puntaje(item):
            prob_norm = self._normalizar(item.get("modelo_probable") or "")
            coincide = bool(
                modelo_norm and prob_norm
                and (modelo_norm in prob_norm or prob_norm in modelo_norm)
            )
            claridad = int(item.get("claridad_visual_pct") or item.get("seguridad_pct") or 0)
            seguridad = int(item.get("seguridad_pct") or 0)
            confirmada = bool(item.get("confirmada_por_usuario"))
            # Prioridad: 1) coincide con veredicto final, 2) mayor claridad/nitidez visual, 3) seguridad, 4) confirmada
            return (1 if coincide else 0, claridad, seguridad, 1 if confirmada else 0)

        mejor = max(candidatas, key=puntaje)
        return str(mejor.get("ruta") or "").strip()

    def _buscar_sensores_similares_registrados(
        self,
        modelo="",
        magnitud="",
        descripcion="",
        pines="",
        observaciones=None
    ):
        """Compara modelo, magnitud y descripción/observaciones contra sensores ya registrados en memoria."""
        stopwords = {
            "sensor", "modulo", "módulo", "para", "con", "sin", "los", "las", "del", "una", "uno",
            "que", "por", "como", "tipo", "salida", "entrada", "pines", "pin", "conectado", "esp32",
            "mayrin", "gpio", "gpio32", "vcc", "gnd", "out", "placa", "pcb", "color", "rojo", "negro",
            "azul", "verde", "desconocido", "determinada", "determinado", "probable", "aproximadamente"
        }

        def _tokens(texto):
            norm = self._normalizar(str(texto or ""))
            return {
                t for t in re.findall(r"[a-z0-9]{2,}", norm)
                if t not in stopwords
            }

        modelo_norm = self._normalizar(str(modelo or ""))
        if modelo_norm in {"desconocido", "no determinado", "nodeterminado", "sin nombre"}:
            modelo_norm = ""

        mag_norm = self._normalizar(str(magnitud or ""))
        if mag_norm in {"desconocido", "no determinada", "nodeterminada", "ninguna"}:
            mag_norm = ""

        obs_txt = " ".join(str(o) for o in (observaciones or []))
        texto_consulta = " ".join([str(modelo or ""), str(descripcion or ""), str(pines or ""), obs_txt])
        tokens_consulta = _tokens(texto_consulta)

        if not modelo_norm and not tokens_consulta and not mag_norm:
            return []

        candidatos_bd = []
        fichas_todas = self._obtener_fichas() if callable(getattr(self, "_obtener_fichas", None)) else {}
        if isinstance(fichas_todas, dict):
            for clave_f, f_val in fichas_todas.items():
                if not isinstance(f_val, dict):
                    continue
                ev = f_val.get("evidencias") if isinstance(f_val.get("evidencias"), dict) else {}
                resp_u = ev.get("respuestas_usuario") if isinstance(ev.get("respuestas_usuario"), dict) else {}
                ev_vis = " ".join(str(x) for x in (ev.get("evidencias_visuales") or []))
                perfil = f_val.get("perfil_tecnico") if isinstance(f_val.get("perfil_tecnico"), dict) else {}
                candidatos_bd.append({
                    "sensor_id": str(f_val.get("sensor_id") or "").strip(),
                    "referencia": str(f_val.get("referencia") or f_val.get("nombre") or clave_f).strip(),
                    "fabricante": str(f_val.get("fabricante") or "").strip(),
                    "magnitud": str(f_val.get("tipo") or perfil.get("magnitud") or "").strip(),
                    "pin": str(f_val.get("canal_id") or f_val.get("channel_id") or f_val.get("gpio") or "").strip(),
                    "texto_extra": " ".join([
                        str(f_val.get("descripcion") or ""),
                        str(resp_u.get("descripcion") or ""),
                        str(resp_u.get("pines") or ""),
                        str(perfil.get("justificacion") or ""),
                        ev_vis,
                    ])
                })

        base_dir = Path(__file__).resolve().parent
        for id_path in (base_dir / "identificaciones_sensores.json", base_dir / "data" / "identificaciones_sensores.json"):
            if id_path.is_file():
                try:
                    raw_id = json.loads(id_path.read_text(encoding="utf-8"))
                    regs = raw_id.values() if isinstance(raw_id, dict) else (raw_id if isinstance(raw_id, list) else [])
                    for reg in regs:
                        if not isinstance(reg, dict):
                            continue
                        conf = reg.get("identificacion_confirmada") if isinstance(reg.get("identificacion_confirmada"), dict) else reg
                        datos_c = conf.get("datos") if isinstance(conf.get("datos"), dict) else {}
                        candidatos_bd.append({
                            "sensor_id": str(reg.get("sensor_id") or conf.get("sensor_id") or "").strip(),
                            "referencia": str(datos_c.get("referencia") or reg.get("referencia") or "").strip(),
                            "fabricante": str(datos_c.get("fabricante") or reg.get("fabricante") or "").strip(),
                            "magnitud": str(datos_c.get("tipo") or datos_c.get("magnitud") or reg.get("magnitud") or "").strip(),
                            "pin": str(reg.get("channel_id") or reg.get("canal_id") or reg.get("gpio") or "").strip(),
                            "texto_extra": " ".join([
                                str(datos_c.get("descripcion") or ""),
                                str(datos_c.get("justificacion") or ""),
                                str(reg.get("observaciones") or ""),
                            ])
                        })
                except Exception:
                    pass

        coincidencias = {}
        for cand in candidatos_bd:
            ref_cand = cand["referencia"]
            ref_norm = self._normalizar(ref_cand)
            if not ref_norm:
                continue

            mag_cand_norm = self._normalizar(cand["magnitud"])
            tokens_cand = _tokens(f"{ref_cand} {cand['fabricante']} {cand['texto_extra']}")

            prob = 0
            motivo = ""

            # 1. Coincidencia directa por modelo / referencia (ej. FC-51, KY-024, KY-013)
            if modelo_norm and (modelo_norm == ref_norm or modelo_norm in ref_norm or ref_norm in modelo_norm):
                prob = 95
                motivo = "Coincide el modelo/referencia"
            elif ref_norm in self._normalizar(texto_consulta) and len(ref_norm) >= 4:
                prob = 90
                motivo = "La referencia aparece en la descripción o foto"
            else:
                # 2. Coincidencia por magnitud + firma técnica (componentes/descripción)
                misma_mag = bool(
                    mag_norm and mag_cand_norm
                    and (mag_norm in mag_cand_norm or mag_cand_norm in mag_norm)
                )
                comunes = tokens_consulta & tokens_cand
                if misma_mag and len(comunes) >= 2:
                    ratio = len(comunes) / max(1, min(len(tokens_consulta), len(tokens_cand)))
                    prob = min(88, max(72, int(round(65 + ratio * 30))))
                    motivo = f"Misma magnitud y rasgos técnicos ({', '.join(sorted(comunes)[:4])})"
                elif len(comunes) >= 3:
                    ratio = len(comunes) / max(1, min(len(tokens_consulta), len(tokens_cand)))
                    if ratio >= 0.45:
                        prob = min(84, int(round(60 + ratio * 30)))
                        motivo = f"Rasgos técnicos coincidentes ({', '.join(sorted(comunes)[:4])})"

            if prob >= 70:
                clave_dedup = (cand["sensor_id"], ref_norm)
                prev_item = coincidencias.get(clave_dedup)
                if prev_item is None or prob > prev_item["probabilidad_pct"]:
                    coincidencias[clave_dedup] = {
                        "sensor_id": cand["sensor_id"],
                        "referencia": ref_cand,
                        "magnitud": cand["magnitud"],
                        "pin": cand["pin"],
                        "probabilidad_pct": prob,
                        "motivo": motivo,
                    }

        resultados = list(coincidencias.values())
        resultados.sort(
            key=lambda x: (1 if x.get("sensor_id") else 0, x.get("probabilidad_pct", 0)),
            reverse=True
        )
        return resultados


    def _resolver_ruta_foto_sensor(self, doc_info):
        """Busca la foto principal en la ficha o en evidencias previas y valida que exista en disco."""
        posibles = []
        for fuente in (doc_info.get("ficha"), doc_info.get("identificacion"), doc_info):
            if not isinstance(fuente, dict):
                continue
            if fuente.get("foto_referencia"):
                posibles.append(str(fuente["foto_referencia"]))
            for clave_lista in ("archivos", "evidencias", "imagenes"):
                for item in (fuente.get(clave_lista) or []):
                    if isinstance(item, dict) and item.get("ruta"):
                        posibles.append(str(item["ruta"]))
                    elif isinstance(item, str):
                        posibles.append(item)

        extensiones_img = {".jpg", ".jpeg", ".png", ".webp"}
        for ruta_raw in posibles:
            nombre = Path(ruta_raw.replace("\\", "/")).name
            if Path(nombre).suffix.lower() not in extensiones_img:
                continue
            p_directa = Path(ruta_raw)
            if p_directa.is_file():
                return p_directa
            p_local = Path("evidencias_sensores") / nombre
            if p_local.is_file():
                return p_local
        return None

    async def _enviar_dictamen_compatibilidad_final(self, update, analisis, sesion):
        if isinstance(analisis, str):
            try:
                _limpio = re.sub(r"^```(?:json)?\s*|\s*```$", "", analisis.strip(), flags=re.IGNORECASE).strip()
                analisis = json.loads(_limpio)
            except Exception:
                analisis = {}
        if isinstance(analisis, dict) and isinstance(analisis.get("analisis"), str):
            try:
                _sub = re.sub(r"^```(?:json)?\s*|\s*```$", "", analisis["analisis"].strip(), flags=re.IGNORECASE).strip()
                _sub_d = json.loads(_sub)
                if isinstance(_sub_d, dict):
                    analisis = {**_sub_d, **analisis}
            except Exception:
                pass
        elif isinstance(analisis, dict) and isinstance(analisis.get("analisis"), dict):
            analisis = {**analisis["analisis"], **analisis}
        if not isinstance(analisis, dict):
            analisis = {}

        vp = (sesion.get("veredicto_preliminar_foto") or {}) if isinstance(sesion, dict) else {}
        resp = (sesion.get("respuestas") or {}) if isinstance(sesion, dict) else {}

        cat = str(
            analisis.get("categoria_componente")
            or vp.get("categoria_componente")
            or "desconocido"
        ).strip().lower()
        comp = str(
            analisis.get("compatible_con_mayrin")
            or vp.get("compatible_con_mayrin")
            or "desconocido"
        ).strip().lower()
        motivo = str(
            analisis.get("motivo_compatibilidad")
            or vp.get("motivo_compatibilidad")
            or ""
        ).strip()
        modelo = str(
            analisis.get("modelo")
            or analisis.get("modelo_probable")
            or resp.get("referencia")
            or vp.get("modelo_probable")
            or "Módulo analizado"
        ).strip()
        magnitud = str(
            analisis.get("magnitud")
            or analisis.get("tipo")
            or resp.get("magnitud")
            or vp.get("magnitud_fisica")
            or ""
        ).strip()

        # Verificar si por foto y/o descripción ya corresponde a un sensor registrado en memoria
        similares = await asyncio.to_thread(
            self._buscar_sensores_similares_registrados,
            modelo=modelo,
            magnitud=magnitud,
            descripcion=str(resp.get("descripcion") or ""),
            pines=str(resp.get("pines") or ""),
            observaciones=(sesion.get("observaciones_fotos_sensor") or []) if isinstance(sesion, dict) else []
        )

        if similares:
            lineas_sim = [
                "🗂️ <b>Aviso: posible sensor ya registrado en memoria</b>",
                "Por la fotografía y/o descripción proporcionada, este módulo coincide con un registro previo:"
            ]
            for sim in similares[:3]:
                ref_s = html.escape(str(sim.get("referencia") or "Sensor"))
                sid_s = str(sim.get("sensor_id") or "").strip()
                pin_s = str(sim.get("pin") or "").strip()
                prob_s = int(sim.get("probabilidad_pct") or 0)
                mot_s = html.escape(str(sim.get("motivo") or ""))
                det = []
                if sid_s:
                    det.append(f"Unidad física: <code>{html.escape(sid_s)}</code>")
                if pin_s:
                    det.append(f"Pin: <code>{html.escape(pin_s)}</code>")
                det.append(f"Probabilidad: {prob_s}%")
                lineas_sim.append(f"• <b>{ref_s}</b> ({' | '.join(det)}) — {mot_s}")
            lineas_sim.append(
                "<i>Si es la misma unidad física que ya registraste, escribe <b>cancelar</b> para no duplicarla; "
                "si es un ejemplar nuevo distinto, escribe <b>confirmar</b> para registrarlo.</i>"
            )
            await self._enviar_html(update, "\n".join(lineas_sim))

        if comp == "no" or cat == "actuador_o_emisor":
            texto = (
                "🚫 <b>Dictamen de compatibilidad: NO SIRVE PARA MAYRIN</b>\n\n"
                f"• <b>Componente identificado:</b> {html.escape(modelo)}\n"
                f"• <b>Clasificación:</b> {html.escape('Actuador / emisor (no es sensor)' if cat == 'actuador_o_emisor' else 'Incompatible con adquisición en GPIO32')}\n"
                f"• <b>Motivo técnico:</b> {html.escape(motivo or 'Mayrin solo adquiere señales de sensores de entrada en GPIO32 (3.3 V) que midan una magnitud física.')}\n\n"
                "⚠️ <i>Se recomienda escribir <b>cancelar</b> para no registrar este componente como sensor activo.</i>"
            )
            await self._enviar_html(update, texto)
        elif comp == "parcial":
            texto = (
                "⚠️ <b>Dictamen de compatibilidad: USO LIMITADO EN MAYRIN</b>\n\n"
                f"• <b>Componente:</b> {html.escape(modelo)}\n"
                f"• <b>Observación técnica:</b> {html.escape(motivo or 'El canal GPIO32 de Mayrin está optimizado para señales analógicas continuas.')}"
            )
            await self._enviar_html(update, texto)
        elif comp == "si":
            texto = (
                "✅ <b>Dictamen de compatibilidad: COMPATIBLE CON MAYRIN</b>\n\n"
                f"• <b>Sensor:</b> {html.escape(modelo)}\n"
                f"• <b>Motivo:</b> {html.escape(motivo or 'Entrega una magnitud física interpretable en el canal ADC GPIO32 (3.3 V).')}"
            )
            await self._enviar_html(update, texto)


    def _aplicar_foto_referencia_en_fichas(self, flujo, referencia, sensor_id=None):
        if not isinstance(flujo, dict):
            return
        foto_ganadora = self._seleccionar_mejor_foto_sensor(flujo, referencia)
        if not foto_ganadora:
            return
        claves = []
        if sensor_id:
            claves.append(str(sensor_id))
        if referencia:
            claves.append(self._normalizar_id_sensor(referencia))
            claves.append(str(referencia))
        for clave in claves:
            ficha = self.fichas_sensores.get(clave)
            if isinstance(ficha, dict):
                ficha["foto_referencia"] = foto_ganadora


    def _buscar_documentacion_sensor_registrado(self, consulta_usuario):
        consulta_usuario = str(consulta_usuario or "").strip()
        if not consulta_usuario:
            return {
                "encontrado": False,
                "ambiguo": False,
                "mensaje": "La consulta está vacía."
            }

        disponibles = self._listar_sensores_registrados_disponibles()
        consulta_norm = self._normalizar(consulta_usuario)
        consulta_id = self._normalizar_id_sensor(consulta_usuario)

        seleccionado = None
        coincidencias_exactas = []

        # 1. Selección por número de la lista.
        if consulta_norm.isdigit():
            indice = int(consulta_norm)
            if 1 <= indice <= len(disponibles):
                seleccionado = disponibles[indice - 1]

        # 2. Coincidencia exacta por ID físico, clave o referencia de modelo.
        if seleccionado is None:
            for item in disponibles:
                if not isinstance(item, dict):
                    continue

                valores = (
                    item.get("sensor_id"),
                    item.get("clave"),
                    item.get("referencia")
                )
                for valor in valores:
                    if not valor:
                        continue
                    valor_texto = str(valor)
                    if (
                        self._normalizar(valor_texto) == consulta_norm
                        or self._normalizar_id_sensor(valor_texto) == consulta_id
                    ):
                        coincidencias_exactas.append(item)
                        break

            if len(coincidencias_exactas) == 1:
                seleccionado = coincidencias_exactas[0]
            elif len(coincidencias_exactas) > 1:
                return {
                    "encontrado": False,
                    "ambiguo": True,
                    "coincidencias": coincidencias_exactas,
                    "referencia": consulta_usuario,
                    "mensaje": (
                        "La referencia corresponde a más de un registro. "
                        "Usa el ID físico o el número exacto de la unidad."
                    )
                }

        # 3. Coincidencia parcial solo si no hubo una exacta.
        if seleccionado is None and not coincidencias_exactas:
            coincidencias_parciales = []
            if len(consulta_norm) >= 3:
                for item in disponibles:
                    if not isinstance(item, dict):
                        continue
                    valores = (
                        item.get("sensor_id"),
                        item.get("clave"),
                        item.get("referencia")
                    )
                    if any(
                        consulta_norm in self._normalizar(str(valor))
                        for valor in valores
                        if valor
                    ):
                        coincidencias_parciales.append(item)

            if len(coincidencias_parciales) == 1:
                seleccionado = coincidencias_parciales[0]
            elif len(coincidencias_parciales) > 1:
                return {
                    "encontrado": False,
                    "ambiguo": True,
                    "coincidencias": coincidencias_parciales,
                    "referencia": consulta_usuario,
                    "mensaje": (
                        "Hay varios resultados posibles. Selecciona el sensor "
                        "físico o el modelo exacto antes de consultar su información."
                    )
                }

        # 4. Si no coincide con una unidad o modelo catalogado, se permite
        # consultar la referencia documental como modelo, sin inventar un sensor_id.
        referencia = str(
            seleccionado.get("referencia")
            if seleccionado
            else consulta_usuario
        ).strip()

        ficha = (
            seleccionado.get("ficha")
            if seleccionado
            else self._obtener_ficha_modelo(referencia)
        )
        ident = (
            seleccionado.get("identificacion")
            if seleccionado
            else None
        )
        lectura_db = (
            seleccionado.get("lectura_db")
            if seleccionado
            else None
        )

        def _mezclar_perfil(base, extra):
            if not isinstance(extra, dict):
                return base
            combinado = dict(base)
            for k, v in extra.items():
                if v is None or v == "" or v == {} or v == []:
                    if k not in combinado:
                        combinado[k] = v
                else:
                    combinado[k] = copy.deepcopy(v)
            return combinado

        perfil_tecnico = {}
        texto_documental = ""
        ds_mod = self._obtener_datasheet_manager()
        if ds_mod is not None:
            try:
                perfil_ds = ds_mod.obtener_perfil(referencia)
                if isinstance(perfil_ds, dict):
                    perfil_tecnico = _mezclar_perfil(perfil_tecnico, perfil_ds)

                texto = ds_mod.extraer_texto(referencia)
                if texto:
                    texto_documental = str(texto)
            except Exception:
                self.logger.exception(
                    "Error consultando documentación de %s.",
                    referencia
                )

        ficha_modelo = self._obtener_ficha_modelo(referencia)
        if isinstance(ficha_modelo, dict):
            for clave in ("datos_tecnicos_datasheet", "perfil_tecnico", "identificacion_ia"):
                perfil_tecnico = _mezclar_perfil(perfil_tecnico, ficha_modelo.get(clave))
            if isinstance(ficha_modelo.get("modelo_conversion"), dict):
                perfil_tecnico["modelo_conversion"] = copy.deepcopy(
                    ficha_modelo["modelo_conversion"]
                )

        if isinstance(ficha, dict):
            for clave in ("datos_tecnicos_datasheet", "perfil_tecnico", "identificacion_ia"):
                perfil_tecnico = _mezclar_perfil(perfil_tecnico, ficha.get(clave))
            if isinstance(ficha.get("modelo_conversion"), dict):
                perfil_tecnico["modelo_conversion"] = copy.deepcopy(
                    ficha["modelo_conversion"]
                )

        if seleccionado and isinstance(seleccionado.get("perfil_tecnico"), dict):
            perfil_tecnico = _mezclar_perfil(perfil_tecnico, seleccionado["perfil_tecnico"])

        if isinstance(ident, dict):
            confirmacion = ident.get("identificacion_confirmada")
            if isinstance(confirmacion, dict):
                datos_confirmados = confirmacion.get("datos")
                if isinstance(datos_confirmados, dict):
                    perfil_tecnico = _mezclar_perfil(perfil_tecnico, datos_confirmados)
                    if isinstance(datos_confirmados.get("perfil_tecnico_individual"), dict):
                        perfil_tecnico = _mezclar_perfil(
                            perfil_tecnico, datos_confirmados["perfil_tecnico_individual"]
                        )

        if not texto_documental and isinstance(ficha, dict):
            evidencias = ficha.get("evidencias") or {}
            if isinstance(evidencias, dict):
                documentos = evidencias.get("evidencias_documentales") or []
                if isinstance(documentos, list):
                    texto_documental = "\n".join(
                        str(documento) for documento in documentos
                    )

        fabricante = str(
            (seleccionado or {}).get("fabricante")
            or (ficha.get("fabricante") if isinstance(ficha, dict) else "")
            or perfil_tecnico.get("fabricante")
            or ""
        )
        magnitud = str(
            (seleccionado or {}).get("magnitud")
            or (ficha.get("tipo") if isinstance(ficha, dict) else "")
            or perfil_tecnico.get("magnitud")
            or ""
        )

        return {
            "encontrado": bool(
                seleccionado
                or ficha
                or perfil_tecnico
                or texto_documental
                or lectura_db
            ),
            "ambiguo": False,
            "item": seleccionado,
            "sensor_id": (
                seleccionado.get("sensor_id")
                if seleccionado and seleccionado.get("fuente") == "sensor_fisico"
                else ""
            ),
            "referencia": referencia,
            "fabricante": fabricante,
            "magnitud": magnitud,
            "ficha": ficha,
            "identificacion": ident,
            "lectura_db": lectura_db,
            "perfil_tecnico": perfil_tecnico,
            "texto_documental": texto_documental
        }

    def _formatear_detalle_tecnico_sensor(self, doc_info):
        referencia = str(doc_info.get("referencia") or "Sensor sin nombre")
        fabricante = str(doc_info.get("fabricante") or "").strip()
        magnitud = str(doc_info.get("magnitud") or "").strip()
        ficha = doc_info.get("ficha") or {}
        perfil = doc_info.get("perfil_tecnico") or {}
        lectura_db = doc_info.get("lectura_db") or {}
        ident = doc_info.get("identificacion") or {}
        ident_datos = {}
        if isinstance(ident, dict):
            confirmacion = ident.get("identificacion_confirmada")
            if isinstance(confirmacion, dict):
                ident_datos = confirmacion.get("datos") or {}
            if not isinstance(ident_datos, dict):
                ident_datos = {}

        modelo_conv = (
            ficha.get("modelo_conversion")
            or perfil.get("modelo_conversion")
            or {}
        )

        tipo_senal = (
            ficha.get("tipo_senal")
            or perfil.get("tipo_senal")
            or ident_datos.get("tipo_senal")
            or ""
        )
        interfaz = (
            ficha.get("interfaz")
            or perfil.get("interfaz")
            or ident_datos.get("interfaz")
            or ""
        )
        pin = (
            ficha.get("pin")
            or ficha.get("gpio")
            or lectura_db.get("gpio")
            or lectura_db.get("pin")
            or ident_datos.get("gpio")
            or ""
        )
        cantidad_pines = (
            ficha.get("cantidad_pines")
            or perfil.get("cantidad_pines")
            or ""
        )
        unidad = (
            ficha.get("unidad")
            or modelo_conv.get("unidad_salida")
            or perfil.get("unidad_magnitud")
            or lectura_db.get("unidad")
            or ""
        )
        descripcion = (
            ficha.get("descripcion")
            or perfil.get("descripcion")
            or ""
        )
        datasheet_url = (
            ficha.get("datasheet_url")
            or perfil.get("datasheet_url")
            or ""
        )

        lineas = [
            f"📘 <b>Información técnica — {html.escape(referencia)}</b>\n"
        ]

        sensor_id_fisico = str(doc_info.get("sensor_id") or "").strip()
        if sensor_id_fisico:
            lineas.append(
                f"• <b>ID físico:</b> <code>{html.escape(sensor_id_fisico)}</code>"
            )

        if fabricante:
            lineas.append(f"• <b>Fabricante:</b> {html.escape(fabricante)}")
        if magnitud:
            lineas.append(f"• <b>Magnitud física:</b> {html.escape(magnitud)}")
        if unidad:
            lineas.append(f"• <b>Unidad de medida:</b> <code>{html.escape(str(unidad))}</code>")
        if tipo_senal:
            lineas.append(f"• <b>Tipo de señal:</b> {html.escape(str(tipo_senal))}")
        if interfaz:
            lineas.append(f"• <b>Interfaz / Bus:</b> {html.escape(str(interfaz))}")
        if pin:
            lineas.append(f"• <b>Pin / GPIO:</b> <code>{html.escape(str(pin))}</code>")
        if cantidad_pines:
            lineas.append(f"• <b>Pines / Alimentación:</b> {html.escape(str(cantidad_pines))}")
        if descripcion:
            lineas.append(f"• <b>Descripción:</b> {html.escape(str(descripcion))}")
        if datasheet_url:
            lineas.append(f"• <b>Datasheet:</b> {html.escape(str(datasheet_url))}")

        if isinstance(modelo_conv, dict) and modelo_conv:
            lineas.append("\n📐 <b>Modelo de conversión física:</b>")
            if modelo_conv.get("tipo_funcion"):
                lineas.append(
                    f"• <b>Relación:</b> {html.escape(str(modelo_conv['tipo_funcion']))}"
                )
            if modelo_conv.get("ecuacion_legible"):
                lineas.append(
                    f"• <b>Ecuación:</b> <code>{html.escape(str(modelo_conv['ecuacion_legible']))}</code>"
                )
            r_ent = modelo_conv.get("rango_entrada") or {}
            r_sal = modelo_conv.get("rango_salida") or {}
            if r_ent.get("min") is not None and r_ent.get("max") is not None:
                lineas.append(
                    f"• <b>Rango eléctrico:</b> {html.escape(str(r_ent['min']))} a "
                    f"{html.escape(str(r_ent['max']))} {html.escape(str(r_ent.get('unidad', 'mV')))}"
                )
            if r_sal.get("min") is not None and r_sal.get("max") is not None:
                lineas.append(
                    f"• <b>Rango físico:</b> {html.escape(str(r_sal['min']))} a "
                    f"{html.escape(str(r_sal['max']))} {html.escape(str(r_sal.get('unidad', unidad)))}"
                )

        if isinstance(lectura_db, dict) and "valor" in lectura_db:
            lineas.append("\n📡 <b>Última lectura en base de datos:</b>")
            lineas.append(
                f"• <b>Valor:</b> <code>{html.escape(str(lectura_db.get('valor')))} "
                f"{html.escape(str(lectura_db.get('unidad') or ''))}</code>".rstrip()
            )
            if lectura_db.get("fecha"):
                lineas.append(
                    f"• <b>Fecha:</b> {html.escape(str(lectura_db['fecha']))}"
                )

        if doc_info.get("texto_documental"):
            lineas.append("\n📄 <b>Documentación / Datasheet:</b> Disponible en memoria.")

        lineas.append(
            "\nPuedes escribir otro <b>nombre, número o referencia</b> de la lista, "
            "o escribir <b>menú</b> para volver."
        )

        return "\n".join(lineas)


    def _activar_sensor_confirmado_y_calibrado(
        self,
        referencia,
        fabricante,
        perfil_tecnico,
        modelo_conversion,
        sensor_id="",
        datos_sensor=None
    ):
        if not isinstance(modelo_conversion, dict) or not modelo_conversion:
            self.logger.error(
                "No se puede activar el sensor: modelo de conversión inválido."
            )
            return False

        sid = str(
            sensor_id
            or (
                self.sensor_activo.get("sensor_id")
                if isinstance(self.sensor_activo, dict)
                else ""
            )
            or ""
        ).strip()

        sid_normalizado = (
            self._normalizar_id_sensor(sid)
            if sid else ""
        )

        unidad_fisica_confirmada = bool(
            sid_normalizado
            and not self._es_canal_virtual(sid)
            and self._identificacion_fisica_confirmada(sid)
        )
        if not unidad_fisica_confirmada:
            self.logger.info(
                "El modelo %s se guardará en modo experimental: no hay una unidad física confirmada.",
                referencia
            )

        if not referencia:
            self.logger.error(
                "No se puede activar el sensor: falta la referencia del modelo."
            )
            return False

        magnitud = str(
            modelo_conversion.get("magnitud")
            or (perfil_tecnico or {}).get("magnitud")
            or "Magnitud física"
        )

        unidad_salida = str(
            modelo_conversion.get("unidad_salida") or ""
        )

        perfil_guardar = copy.deepcopy(
            perfil_tecnico or {}
        )

        perfil_guardar["referencia"] = referencia
        perfil_guardar["fabricante"] = fabricante
        perfil_guardar["magnitud"] = magnitud

        perfil_guardar["modelo_conversion"] = copy.deepcopy(
            modelo_conversion
        )

        # El perfil compartido describe el modelo; los offsets/calibraciones
        # obtenidos para una unidad concreta se guardan en IdentificadorSensores.
        perfil_compartido = copy.deepcopy(perfil_guardar)
        modelo_compartido = copy.deepcopy(modelo_conversion)
        parametros_compartidos = modelo_compartido.get("parametros")
        if isinstance(parametros_compartidos, dict):
            parametros_compartidos.pop("offset_entrada", None)
        perfil_compartido["modelo_conversion"] = modelo_compartido

        # --------------------------------------------------
        # 1. GUARDAR FICHA COMPARTIDA DEL MODELO
        # --------------------------------------------------

        clave_ficha = self._normalizar_id_sensor(
            referencia
        )

        if clave_ficha:

            with self.lock:

                ficha_previa = copy.deepcopy(
                    self.fichas_sensores.get(clave_ficha) or {}
                )

                # Una ficha técnica no debe representar
                # la identidad de una unidad física.
                ficha_previa.pop("sensor_id", None)

                ficha_previa.update({
                    "nombre": referencia,
                    "referencia": referencia,
                    "fabricante": fabricante,
                    "tipo": magnitud,
                    "unidad": unidad_salida,
                    "datos_tecnicos_datasheet": perfil_compartido,
                    "modelo_conversion": copy.deepcopy(
                        modelo_compartido
                    ),
                    "identificacion_confirmada": True,
                    "estado_ficha": "confirmado",
                    "fecha_confirmacion": (
                        datetime.now(timezone.utc).isoformat()
                    )
                })

                self.fichas_sensores[clave_ficha] = ficha_previa

                try:
                    self._guardar_fichas()

                except Exception:

                    self.logger.exception(
                        "No se pudo guardar la ficha técnica del modelo."
                    )

                    return False

        # --------------------------------------------------
        # 2. GUARDAR PERFIL TÉCNICO COMPARTIDO
        # --------------------------------------------------

        ds_mod = self._obtener_datasheet_manager()

        if (
            ds_mod is not None
            and referencia
            and hasattr(ds_mod, "guardar_perfil")
        ):

            try:

                ds_mod.guardar_perfil(
                    referencia,
                    perfil_compartido
                )

            except Exception:

                self.logger.exception(
                    "No se pudo actualizar el perfil técnico."
                )

        # --------------------------------------------------
        # 3. MODELO EXPERIMENTAL SIN IDENTIDAD FÍSICA
        # --------------------------------------------------
        # El perfil/modelo compartido ya quedó guardado arriba. En ausencia
        # de una unidad física confirmada, se habilita la conversión del canal
        # MQTT configurado sin inventar sensor_id ni marcarlo como conectado.
        if not unidad_fisica_confirmada:
            valido_modelo, motivo_modelo = self._validar_modelo_conversion(
                modelo_conversion
            )
            if not valido_modelo:
                self.logger.error(
                    "No se habilita el modo experimental: %s", motivo_modelo
                )
                return False

            with self.lock:
                activo_previo = self.sensor_activo or {}
                datos = datos_sensor if isinstance(datos_sensor, dict) else {}
                dev_resuelto, ch_resuelto = self._resolver_canal_experimental(datos)
                device_id = str(
                    datos.get("device_id") or datos.get("dispositivo_id")
                    or activo_previo.get("device_id") or dev_resuelto
                ).strip()
                channel_id = str(
                    datos.get("channel_id") or datos.get("canal_id")
                    or datos.get("canal") or activo_previo.get("channel_id")
                    or activo_previo.get("canal_id") or ch_resuelto
                ).strip()
                self.sensor_activo.update({
                    "conectado": False,
                    "sensor_id": "",
                    "identificacion_confirmada": False,
                    "conversion_lista": True,
                    "referencia": referencia,
                    "fabricante": fabricante,
                    "magnitud": magnitud,
                    "unidad_salida": unidad_salida,
                    "perfil_tecnico": copy.deepcopy(perfil_guardar),
                    "modelo_conversion": copy.deepcopy(modelo_conversion),
                    "device_id": device_id,
                    "channel_id": channel_id,
                    "canal_id": channel_id,
                    "datos_sensor": {
                        "device_id": device_id,
                        "channel_id": channel_id,
                        "origen": "modelo_experimental_sin_identidad"
                    },
                    "ultima_lectura_raw": None,
                    "ultima_unidad_raw": "",
                    "ultima_lectura_fecha": None,
                    "origen_ultima_lectura": ""
                })
                self.ultimo_sensor_confirmado = None
                ficha_experimental = self.fichas_sensores.get(clave_ficha)
                if isinstance(ficha_experimental, dict):
                    ficha_experimental.update({
                        "modelo_conversion_experimental": copy.deepcopy(modelo_conversion),
                        "canal_experimental": {
                            "device_id": device_id,
                            "channel_id": channel_id
                        },
                        "fecha_modelo_experimental": datetime.now(
                            timezone.utc
                        ).isoformat()
                    })
                    self._guardar_fichas()

            self.logger.info(
                "Modelo %s habilitado para conversión experimental en %s/%s.",
                referencia, device_id, channel_id
            )
            return True

        # --------------------------------------------------
        # 4. GUARDAR CONVERSIÓN Y CALIBRACIÓN DE LA UNIDAD FÍSICA
        # --------------------------------------------------

        identificador = self._obtener_identificador_sensores()
        if identificador is None:
            self.logger.error(
                "No se puede persistir la configuración individual: "
                "IdentificadorSensores no está disponible."
            )
            return False

        confirmacion_previa = identificador.obtener_identificacion_confirmada(sid)
        datos_individuales = (
            copy.deepcopy(confirmacion_previa.get("datos") or {})
            if isinstance(confirmacion_previa, dict)
            else {}
        )
        confirmado_por = (
            confirmacion_previa.get("confirmado_por")
            if isinstance(confirmacion_previa, dict)
            else None
        ) or "confirmacion_telegram"

        datos_individuales.update({
            "referencia": referencia,
            "fabricante": fabricante,
            "magnitud": magnitud,
            "modelo_conversion": copy.deepcopy(modelo_conversion),
            "perfil_tecnico_individual": copy.deepcopy(perfil_guardar),
            "fecha_actualizacion_conversion": datetime.now(
                timezone.utc
            ).isoformat()
        })

        # La referencia y las evidencias pertenecen al registro de
        # confirmación, no necesariamente al diccionario "datos". Se
        # recuperan del registro previo para no perderlas al actualizar
        # posteriormente el perfil de conversión.
        referencia_datasheet = (
            confirmacion_previa.get("referencia_datasheet")
            if isinstance(confirmacion_previa, dict)
            else None
        )
        evidencias_confirmadas = (
            copy.deepcopy(confirmacion_previa.get("evidencias") or [])
            if isinstance(confirmacion_previa, dict)
            else []
        )
        identificador.confirmar_identificacion(
            sid,
            datos_individuales,
            confirmado_por=str(confirmado_por),
            con_evidencia=bool(
                referencia_datasheet or evidencias_confirmadas
            ),
            referencia_datasheet=referencia_datasheet,
            evidencias=evidencias_confirmadas
        )

        # --------------------------------------------------
        # 4. ACTIVAR LA UNIDAD FÍSICA INDIVIDUAL
        # --------------------------------------------------

        with self.lock:

            sensor_anterior = self.sensor_activo or {}

            mismo_sensor = (
                self._normalizar_id_sensor(
                    sensor_anterior.get("sensor_id") or ""
                )
                == sid_normalizado
            )

            datos_conexion = (
                datos_sensor.get("datos_conexion")
                if isinstance(datos_sensor, dict)
                else None
            )
            if not isinstance(datos_conexion, dict):
                datos_conexion = {}

            datos_top = datos_sensor if isinstance(datos_sensor, dict) else {}
            presente_reportado = datos_conexion.get("sensor_presente")
            if not isinstance(presente_reportado, bool):
                presente_reportado = datos_conexion.get("presencia_fisica_detectada")
            if not isinstance(presente_reportado, bool):
                presente_reportado = datos_top.get("presencia_fisica_detectada")
            if not isinstance(presente_reportado, bool):
                presente_reportado = datos_top.get("sensor_presente")

            conectado_reportado = datos_conexion.get("conectado")
            if not isinstance(conectado_reportado, bool):
                conectado_reportado = datos_top.get("conectado")

            estado_reportado = self._normalizar(
                datos_conexion.get("estado_conexion")
                or datos_conexion.get("estado_deteccion")
                or datos_conexion.get("estado")
                or datos_top.get("estado_conexion")
                or datos_top.get("estado_deteccion")
                or datos_top.get("estado")
                or ""
            )

            canal_objetivo = str(
                datos_top.get("channel_id")
                or datos_top.get("canal_id")
                or datos_top.get("canal")
                or sensor_anterior.get("channel_id")
                or sensor_anterior.get("canal_id")
                or ""
            ).strip()
            canal_presencia = str(
                (self.datos_presencia_sensor or {}).get("channel_id")
                or (self.datos_presencia_sensor or {}).get("canal_id")
                or (self.datos_presencia_sensor or {}).get("canal")
                or ""
            ).strip()
            presencia_controlador_activa = bool(
                self.presencia_sensor_controlador
                and (
                    not canal_objetivo
                    or not canal_presencia
                    or canal_objetivo == canal_presencia
                )
            )

            conexion_confirmada_por_estado = (
                presente_reportado is True
                or conectado_reportado is True
                or presencia_controlador_activa
                or estado_reportado in {"conectado", "presente", "activo", "online"}
            )

            conectado = (
                bool(sensor_anterior.get("conectado"))
                if mismo_sensor
                else False
            ) or conexion_confirmada_por_estado

            contexto_anterior = (
                str(sensor_anterior.get("device_id") or "").strip(),
                str(sensor_anterior.get("channel_id") or sensor_anterior.get("canal_id") or "").strip()
            )
            contexto_nuevo = (
                str((datos_sensor or {}).get("device_id") or (datos_sensor or {}).get("dispositivo_id") or (datos_sensor or {}).get("nodo") or sensor_anterior.get("device_id") or "").strip(),
                str((datos_sensor or {}).get("channel_id") or (datos_sensor or {}).get("canal_id") or (datos_sensor or {}).get("canal") or sensor_anterior.get("channel_id") or "").strip()
            )
            if contexto_anterior != contexto_nuevo:
                self.sensor_activo["ultima_lectura_raw"] = None
                self.sensor_activo["ultima_unidad_raw"] = ""
                self.sensor_activo["ultima_lectura_fecha"] = None
                self.sensor_activo["origen_ultima_lectura"] = ""

            self.sensor_activo.update({
                "sensor_id": sid,
                "identificacion_confirmada": True,
                "conversion_lista": True,
                "referencia": referencia,
                "fabricante": fabricante,
                "magnitud": magnitud,
                "unidad_salida": unidad_salida,
                "perfil_tecnico": perfil_guardar,
                "modelo_conversion": copy.deepcopy(
                    modelo_conversion
                ),
                "conectado": conectado,
                "device_id": str(
                    (datos_sensor or {}).get("device_id")
                    or (datos_sensor or {}).get("dispositivo_id")
                    or (datos_sensor or {}).get("nodo")
                    or sensor_anterior.get("device_id")
                    or ""
                ).strip(),
                "channel_id": str(
                    (datos_sensor or {}).get("channel_id")
                    or (datos_sensor or {}).get("canal_id")
                    or (datos_sensor or {}).get("canal")
                    or sensor_anterior.get("channel_id")
                    or ""
                ).strip(),
                "canal_id": str(
                    (datos_sensor or {}).get("channel_id")
                    or (datos_sensor or {}).get("canal_id")
                    or (datos_sensor or {}).get("canal")
                    or sensor_anterior.get("canal_id")
                    or ""
                ).strip()
            })

            if isinstance(datos_sensor, dict) and datos_sensor:
                self.sensor_activo["datos_sensor"] = copy.deepcopy(
                    datos_sensor
                )

            if conectado:
                self.ultimo_sensor_confirmado = copy.deepcopy(
                    self.sensor_activo
                )

        self.logger.info(
            "Sensor físico %s activado con modelo %s.",
            sid,
            referencia
        )

        return True

    def _obtener_lectura_actual_raw(self, incluir_metadata=False):
        """Obtiene la última lectura del sensor asociado sin presentarla como viva si está obsoleta."""
        with self.lock:
            activo = copy.deepcopy(self.sensor_activo)
        sid = str(activo.get("sensor_id") or "").strip()
        device_id = str(activo.get("device_id") or activo.get("dispositivo_id") or "").strip()
        channel_id = str(activo.get("channel_id") or activo.get("canal_id") or "").strip()
        registro = None

        sm = self._obtener_sensor_manager()
        if sm is not None and sid and self._identificacion_fisica_confirmada(sid):
            try:
                if device_id and channel_id and callable(
                    getattr(sm, "obtener_ultima_lectura_canal", None)
                ):
                    registro = sm.obtener_ultima_lectura_canal(device_id, channel_id)
                if not isinstance(registro, dict) and callable(
                    getattr(sm, "obtener_ultima_lectura", None)
                ):
                    registro = sm.obtener_ultima_lectura(
                        sid,
                        device_id or None,
                        channel_id or None
                    )
                if (
                    not isinstance(registro, dict)
                    and not (device_id and channel_id)
                    and callable(getattr(sm, "obtener_sensor", None))
                ):
                    registro = sm.obtener_sensor(sid)
            except Exception:
                self.logger.exception("No se pudo consultar el historial del sensor %s.", sid)

        if not isinstance(registro, dict) or registro.get("valor") is None:
            # El caché activo solo es una fuente alternativa si no hay registro
            # histórico; nunca se le asigna fecha actual por conveniencia.
            if activo.get("ultima_lectura_raw") is not None:
                registro = {
                    "sensor_id": sid,
                    "device_id": device_id,
                    "canal_id": channel_id,
                    "valor": activo.get("ultima_lectura_raw"),
                    "unidad": activo.get("ultima_unidad_raw"),
                    "fecha": activo.get("ultima_lectura_fecha"),
                    "metadata": {
                        "origen_lectura": activo.get("origen_ultima_lectura") or "cache_sensor_activo"
                    }
                }

        if not isinstance(registro, dict) or registro.get("valor") is None:
            metadata_salida = {
                "disponible": False,
                "en_vivo": False,
                "obsoleta": False,
                "origen": "sin_lectura",
                "fecha": None,
                "antiguedad_segundos": None
            }
            return (None, "", metadata_salida) if incluir_metadata else (None, "")

        fecha = registro.get("fecha") or registro.get("timestamp") or registro.get("fecha_recepcion")
        antiguedad = None
        try:
            if isinstance(fecha, (int, float)):
                instante = datetime.fromtimestamp(float(fecha), tz=timezone.utc)
            elif isinstance(fecha, str) and fecha.strip():
                instante = datetime.fromisoformat(fecha.strip().replace("Z", "+00:00"))
                if instante.tzinfo is None:
                    instante = instante.astimezone()
            else:
                instante = None
            if instante is not None:
                antiguedad = max(0.0, (datetime.now(timezone.utc) - instante.astimezone(timezone.utc)).total_seconds())
        except (TypeError, ValueError, OverflowError, OSError):
            antiguedad = None

        en_vivo = (
            antiguedad is not None
            and antiguedad <= self.umbral_antiguedad_lectura_segundos
            and registro.get("_retain") is not True
        )
        metadata_registro = registro.get("metadata")
        if not isinstance(metadata_registro, dict):
            metadata_registro = {}
        origen = (
            metadata_registro.get("origen_lectura")
            or ("lectura_mqtt" if en_vivo else "historial_sensor")
        )
        metadata_salida = {
            "disponible": True,
            "en_vivo": en_vivo,
            "obsoleta": not en_vivo,
            "origen": str(origen),
            "fecha": fecha,
            "antiguedad_segundos": antiguedad,
            "sensor_id": sid,
            "device_id": registro.get("device_id") or registro.get("dispositivo_id") or device_id,
            "channel_id": registro.get("channel_id") or registro.get("canal_id") or channel_id
        }
        valor = registro.get("valor")
        unidad = str(registro.get("unidad") or "")
        return (valor, unidad, metadata_salida) if incluir_metadata else (valor, unidad)

    async def _completar_validacion_conversion_y_preguntar_tiempo_real(
        self,
        update,
        usuario_id,
        flujo,
        evaluacion_conv
    ):
        referencia = (
            flujo.get("datos_nuevo", {}).get("referencia")
            or (flujo.get("perfil_tecnico") or {}).get("referencia")
            or "Sensor identificado"
        )
        fabricante = (
            flujo.get("datos_nuevo", {}).get("fabricante")
            or (flujo.get("perfil_tecnico") or {}).get("fabricante")
            or ""
        )

        if not evaluacion_conv.get("conversion_posible"):
            faltantes = evaluacion_conv.get("datos_faltantes") or [
                "No se encontraron la sensibilidad, el tipo de curva ni los rangos mínimo y máximo."
            ]
            with self.lock:
                flujo["etapa"] = "esperando_info_conversion"

            lineas = [
                f"⚠️ <b>Información insuficiente para convertir la señal de {html.escape(str(referencia))}</b>\n",
                "Todavía no tengo certeza matemática para convertir las lecturas eléctricas a la magnitud física:\n"
            ]
            for item in faltantes:
                lineas.append(f"• {html.escape(str(item))}")

            lineas.append(
                "\n📎 <b>Por favor envíame:</b>\n"
                "• Uno o más <b>datasheets en PDF</b> (puedes adjuntarlos directamente aquí), o\n"
                "• Los datos técnicos faltantes: <b>tipo de función</b> (lineal, exponencial, logarítmica, polinómica o umbral binario), "
                "<b>sensibilidad</b> (o <b>voltajes/umbral de estado</b>) y <b>valores mínimo y máximo</b> de voltaje y de la magnitud física.\n\n"
                "Escribe <b>cancelar</b> para salir."
            )
            await self._enviar_html(update, "\n".join(lineas))
            return

        modelo_conv = evaluacion_conv["modelo_conversion"]

        if (
            evaluacion_conv.get("requiere_calibracion_cero")
            and not flujo.get("cero_calibrado")
            and self._normalizar(modelo_conv.get("tipo_funcion", "")) != "umbral_binario"
        ):
            pregunta_cal = (
                evaluacion_conv.get("pregunta_calibracion")
                or f"Para fijar el punto cero de {referencia}, confirma si el sensor está actualmente sin estímulo (en reposo)."
            )
            with self.lock:
                flujo["etapa"] = "esperando_calibracion_cero"
                flujo["modelo_conversion"] = modelo_conv

            await self._responder_telegram(
                update,
                f"⚖️ <b>Calibración de punto cero ({html.escape(str(referencia))})</b>\n\n"
                f"{html.escape(str(pregunta_cal))}\n\n"
                "• Responde <b>listo</b> si el sensor está en reposo para tomar la lectura actual como cero.\n"
                "• O escribe directamente el voltaje de cero en mV (por ejemplo: <code>1650</code>).\n"
                "• Escribe <b>cancelar</b> para salir.",
                parse_mode=ParseMode.HTML
            )
            return

        activado = self._activar_sensor_confirmado_y_calibrado(
            referencia=referencia,
            fabricante=fabricante,
            perfil_tecnico=flujo.get("perfil_tecnico"),
            modelo_conversion=modelo_conv,
            sensor_id=flujo.get("sensor_id", ""),
            datos_sensor=flujo.get("datos_sensor")
        )

        if not activado:
            with self.lock:
                flujo["etapa"] = "esperando_tipo_sensor_conectado"
            await self._responder_telegram(
                update,
                "⚠️ No pude guardar el modelo de conversión. Revisa los datos técnicos y vuelve a intentarlo.",
                parse_mode=ParseMode.HTML
            )
            return

        with self.lock:
            self.flujos_confirmacion_sensor.pop(usuario_id, None)
            conectado_ahora = bool(self.sensor_activo.get("conectado"))
            if conectado_ahora:
                self.esperando_confirmacion_tiempo_real.add(usuario_id)

        magnitud = str(modelo_conv.get("magnitud", ""))
        unidad_sal = str(modelo_conv.get("unidad_salida", ""))
        tipo_fn = str(modelo_conv.get("tipo_funcion", ""))
        ecuacion = str(modelo_conv.get("ecuacion_legible", ""))
        rango_ent = modelo_conv.get("rango_entrada") or {}
        rango_sal = modelo_conv.get("rango_salida") or {}

        if self._normalizar(tipo_fn) == "umbral_binario":
            params_bin = modelo_conv.get("parametros") or {}
            u_ent = str(modelo_conv.get("unidad_entrada") or "V")
            hist_val = float(params_bin.get("histeresis", 0.0) or 0.0)
            hist_txt = (
                f" (histéresis: <code>±{html.escape(str(round(hist_val / 2.0, 4)))} {html.escape(u_ent)}</code>)"
                if hist_val > 0
                else ""
            )
            resumen = [
                "✅ <b>Modelo de conversión binario configurado</b>\n",
                f"• <b>Sensor:</b> <b>{html.escape(str(referencia))}</b>",
                f"• <b>Magnitud física:</b> {html.escape(magnitud)}",
                f"• <b>Comportamiento de relación:</b> {html.escape(tipo_fn)}",
                f"• <b>Umbral de decisión:</b> <code>{html.escape(str(params_bin.get('umbral')))} {html.escape(u_ent)}</code>{hist_txt}",
                f"• <b>Estados:</b> <b>{html.escape(str(params_bin.get('estado_activo', 'Activo')))}</b> "
                f"({'bajo umbral' if params_bin.get('activo_bajo', True) else 'sobre umbral'}) / "
                f"<b>{html.escape(str(params_bin.get('estado_inactivo', 'Inactivo')))}</b>"
            ]
        else:
            resumen = [
                "✅ <b>Modelo de conversión configurado y calibración completada</b>\n",
                f"• <b>Sensor:</b> <b>{html.escape(str(referencia))}</b>",
                f"• <b>Magnitud física:</b> {html.escape(magnitud)} (<code>{html.escape(unidad_sal)}</code>)",
                f"• <b>Comportamiento de relación:</b> {html.escape(tipo_fn)}",
                f"• <b>Rango eléctrico:</b> {html.escape(str(rango_ent.get('min')))} a {html.escape(str(rango_ent.get('max')))} {html.escape(str(rango_ent.get('unidad', 'mV')))}",
                f"• <b>Rango físico:</b> {html.escape(str(rango_sal.get('min')))} a {html.escape(str(rango_sal.get('max')))} {html.escape(unidad_sal)}"
            ]
        if ecuacion:
            resumen.append(f"• <b>Ecuación:</b> <code>{html.escape(ecuacion)}</code>")

        if conectado_ahora and self._opcion_tiempo_real_disponible():
            resumen.append(
                "\n📊 Ya está habilitada la <b>opción 7 (Datos en tiempo real)</b> en modo verificado.\n"
                "¿Deseas acceder ahora mismo? (Responde <b>sí</b> o <b>no</b>)"
            )
        elif self._conversion_experimental_disponible():
            resumen.append(
                "\n🧪 <b>La opción 7 ya está habilitada en modo EXPERIMENTAL.</b> "
                "Convertirá las lecturas recientes del canal MQTT configurado, sin asignarlas "
                f"a una unidad física ni afirmar que <b>{html.escape(str(referencia))}</b> esté conectado.\n"
                "Escribe <b>menú</b> y selecciona <b>7</b> para iniciar el monitoreo."
            )
        else:
            resumen.append(
                "\n⚠️ El modelo quedó guardado, pero aún no hay un canal MQTT válido asociado "
                "para iniciar la conversión experimental."
            )

        await self._enviar_html(update, "\n".join(resumen))

    def _es_negativa_revisar_sensor(self, normalizado):
        negativas_exactas = {
            "no",
            "nop",
            "nope",
            "no quiero",
            "no gracias",
            "ahora no",
            "ahorita no",
            "todavia no",
            "todavía no",
            "despues",
            "después",
            "mas tarde",
            "más tarde",
            "luego",
            "paso",
            "por ahora no",
            "mejor luego",
            "mejor despues",
            "mejor después"
        }
        if normalizado in negativas_exactas:
            return True

        if re.fullmatch(
            r"(no|nop|paso|luego|despues|después)"
            r"(\s+(gracias|por\s+ahora|ahorita|ahora|todavia|todavía|mejor|porfa|please))*",
            normalizado
        ):
            return True

        if re.fullmatch(
            r"(ahora|ahorita|todavia|todavía|por\s+ahora)\s+no"
            r"(\s+(gracias|porfa))*",
            normalizado
        ):
            return True

        return False

    async def _procesar_flujo_confirmacion_sensor(
        self,
        update,
        usuario_id,
        mensaje
    ):
        """
        Gestiona el diálogo cuando se conecta un sensor o cuando se está
        completando/calibrando su función de conversión.
        """
        with self.lock:
            flujo = self.flujos_confirmacion_sensor.get(usuario_id)

        if not isinstance(flujo, dict):
            return False

        normalizado = self._normalizar(mensaje)
        etapa = flujo.get("etapa", "")

        # ------------------------------------------
        # CONFIRMAR IDENTIFICACIÓN PROPUESTA POR IA
        # ------------------------------------------
        if etapa == "esperando_confirmacion_identidad":
            respuestas_si = {
                "si", "sí", "confirmo", "correcto", "es correcto",
                "asi es", "así es", "de acuerdo", "acepto"
            }
            respuestas_no = {
                "no", "incorrecto", "no es", "no corresponde",
                "rechazar", "no confirmo"
            }

            if normalizado in respuestas_no:
                with self.lock:
                    self.flujos_confirmacion_sensor.pop(usuario_id, None)
                await self._responder_telegram(
                    update,
                    "Entendido. La propuesta de IA queda como hipótesis y no "
                    "se habilitará el tiempo real. Puedes iniciar otra identificación "
                    "desde la opción <b>1</b> con datos o evidencias corregidas.",
                    parse_mode=ParseMode.HTML
                )
                return True

            if normalizado not in respuestas_si:
                await self._responder_telegram(
                    update,
                    "¿Confirmas que la unidad física corresponde a esta identificación? "
                    "Responde <b>sí</b> o <b>no</b>.",
                    parse_mode=ParseMode.HTML
                )
                return True

            identificador = self._obtener_identificador_sensores()
            sensor_id = str(flujo.get("sensor_id") or "").strip()
            identificacion = flujo.get("identificacion_candidata")

            if (
                identificador is None
                or not sensor_id
                or self._es_canal_virtual(sensor_id)
                or not isinstance(identificacion, dict)
            ):
                await self._responder_telegram(
                    update,
                    "No pude confirmar la identidad porque falta el registro "
                    "individual o el módulo de identificación. No se activó el sensor."
                )
                return True

            identificacion = copy.deepcopy(identificacion)
            identificacion["id_fisico"] = sensor_id
            identificacion["id_candidato_mqtt"] = str(
                flujo.get("id_candidato") or ""
            ).strip()

            # La confirmación de identidad es una operación independiente de
            # la persistencia de la ficha y de la evaluación de conversión.
            # Las evidencias ya recopiladas deben llegar al módulo que confirma.
            evidencias_confirmacion = copy.deepcopy(
                flujo.get("evidencias") or {}
            )
            referencia_datasheet = flujo.get("referencia_datasheet")
            con_evidencia = bool(
                evidencias_confirmacion or referencia_datasheet
            )

            try:
                await asyncio.to_thread(
                    identificador.confirmar_identificacion,
                    sensor_id,
                    identificacion,
                    confirmado_por=str(usuario_id),
                    con_evidencia=con_evidencia,
                    referencia_datasheet=referencia_datasheet,
                    evidencias=evidencias_confirmacion
                )
            except Exception:
                self.logger.exception(
                    "No se pudo guardar la confirmación de identidad de %s.",
                    sensor_id
                )
                await self._responder_telegram(
                    update,
                    "No pude guardar la confirmación de identidad. La propuesta "
                    "se conserva como hipótesis y el sensor no se activó. "
                    "Puedes intentarlo nuevamente o enviarme el error del registro."
                )
                return True

            # Desde este punto la identidad ya está confirmada en
            # IdentificadorSensores. Un fallo posterior NO debe revocarla.
            datos_conexion = flujo.get("datos_sensor")
            if not isinstance(datos_conexion, dict):
                datos_conexion = {}

            ficha_individual = {
                "sensor_id": sensor_id,
                "nombre": identificacion.get("modelo") or identificacion.get("referencia") or sensor_id,
                "referencia": identificacion.get("referencia") or identificacion.get("modelo") or "",
                "fabricante": identificacion.get("fabricante") or "",
                "tipo": identificacion.get("magnitud") or "",
                "unidad": identificacion.get("unidad_magnitud") or "",
                "pin": datos_conexion.get("gpio") or datos_conexion.get("pin") or "",
                "gpio": datos_conexion.get("gpio") or "",
                "configuracion_fisica": copy.deepcopy(
                    flujo.get("configuracion_fisica") or {}
                ),
                "evidencias": evidencias_confirmacion,
                "identificacion_ia": copy.deepcopy(identificacion),
                "estado_ficha": "confirmado",
                "identificacion_confirmada": True,
                "fecha_confirmacion": datetime.now(timezone.utc).isoformat()
            }

            try:
                with self.lock:
                    anterior = copy.deepcopy(self.fichas_sensores.get(sensor_id))
                    self.fichas_sensores[sensor_id] = ficha_individual
                    try:
                        _flujo_foto = locals().get("flujo") or (self.flujos_confirmacion_sensor.get(locals()["usuario_id"]) if "usuario_id" in locals() else None)
                        if isinstance(_flujo_foto, dict):
                            self._aplicar_foto_referencia_en_fichas(
                                _flujo_foto,
                                _flujo_foto.get("referencia") or _flujo_foto.get("modelo") or "",
                                _flujo_foto.get("sensor_id") or locals().get("sensor_id")
                            )
                        self._guardar_fichas()
                    except Exception:
                        if anterior is None:
                            self.fichas_sensores.pop(sensor_id, None)
                        else:
                            self.fichas_sensores[sensor_id] = anterior
                        raise
            except Exception:
                self.logger.exception(
                    "La identidad de %s quedó confirmada, pero no se pudo guardar su ficha individual.",
                    sensor_id
                )
                await self._responder_telegram(
                    update,
                    "La identidad física quedó confirmada, pero no pude guardar "
                    "la ficha individual. El sensor todavía no se activó y la "
                    "confirmación no se ha revocado. Revisa el registro de Mayrin."
                )
                return True

            # Vincular la unidad física confirmada al canal real del controlador
            # y sincronizar sensor_activo antes de pasar a la conversión.
            device_id_vinc, channel_id_vinc = self._resolver_canal_experimental({
                "device_id": flujo.get("device_id") or datos_conexion.get("device_id") or datos_conexion.get("dispositivo_id"),
                "channel_id": flujo.get("channel_id") or flujo.get("canal_id") or datos_conexion.get("channel_id") or datos_conexion.get("canal_id") or datos_conexion.get("canal"),
                "datos_conexion": datos_conexion.get("datos_conexion") if isinstance(datos_conexion.get("datos_conexion"), dict) else {}
            })

            recuperadas_vinc = []
            asociacion_ok = False
            sm_vinc = self._obtener_sensor_manager()
            if sm_vinc is not None and device_id_vinc and channel_id_vinc:
                try:
                    if callable(getattr(sm_vinc, "asociar_sensor_a_canal", None)):
                        await asyncio.to_thread(
                            sm_vinc.asociar_sensor_a_canal,
                            device_id_vinc,
                            channel_id_vinc,
                            sensor_id
                        )
                        asociacion_ok = True
                    if asociacion_ok and callable(getattr(sm_vinc, "recuperar_lecturas_sin_asignar", None)):
                        recuperadas_vinc = await asyncio.to_thread(
                            sm_vinc.recuperar_lecturas_sin_asignar,
                            sensor_id,
                            device_id_vinc,
                            channel_id_vinc
                        ) or []
                except Exception:
                    self.logger.exception(
                        "La identidad de %s quedó confirmada, pero falló la asociación con %s/%s.",
                        sensor_id,
                        device_id_vinc,
                        channel_id_vinc
                    )

            referencia_confirmada = str(
                identificacion.get("referencia")
                or identificacion.get("modelo")
                or flujo.get("datos_nuevo", {}).get("referencia")
                or sensor_id
            ).strip()
            fabricante_confirmado = str(
                identificacion.get("fabricante")
                or flujo.get("datos_nuevo", {}).get("fabricante")
                or ""
            ).strip()
            magnitud_confirmada = str(
                identificacion.get("magnitud")
                or flujo.get("datos_nuevo", {}).get("tipo")
                or ""
            ).strip()

            with self.lock:
                presencia_viva = bool(
                    self.presencia_sensor_controlador
                    or datos_conexion.get("presencia_fisica_detectada") is True
                    or datos_conexion.get("sensor_presente") is True
                    or datos_conexion.get("conectado") is True
                    or (
                        isinstance(datos_conexion.get("datos_conexion"), dict)
                        and (
                            datos_conexion["datos_conexion"].get("presencia_fisica_detectada") is True
                            or datos_conexion["datos_conexion"].get("sensor_presente") is True
                            or datos_conexion["datos_conexion"].get("conectado") is True
                        )
                    )
                )
                datos_conexion_actualizados = copy.deepcopy(datos_conexion)
                datos_conexion_actualizados.update({
                    "sensor_id": sensor_id,
                    "device_id": device_id_vinc,
                    "dispositivo_id": device_id_vinc,
                    "channel_id": channel_id_vinc,
                    "canal_id": channel_id_vinc,
                    "identidad_confirmada": True,
                    "datos_conexion": {
                        **(
                            datos_conexion_actualizados.get("datos_conexion")
                            if isinstance(datos_conexion_actualizados.get("datos_conexion"), dict)
                            else {}
                        ),
                        "device_id": device_id_vinc,
                        "channel_id": channel_id_vinc,
                        "canal_id": channel_id_vinc,
                        "sensor_presente": presencia_viva,
                        "conectado": presencia_viva,
                        "presencia_fisica_detectada": presencia_viva
                    }
                })

                flujo["device_id"] = device_id_vinc
                flujo["channel_id"] = channel_id_vinc
                flujo["canal_id"] = channel_id_vinc
                flujo["datos_sensor"] = datos_conexion_actualizados
                flujo["identidad_confirmada"] = True
                flujo["etapa"] = "esperando_info_conversion"

                self.sensor_activo.update({
                    "conectado": presencia_viva,
                    "sensor_id": sensor_id,
                    "device_id": device_id_vinc,
                    "channel_id": channel_id_vinc,
                    "canal_id": channel_id_vinc,
                    "identificacion_confirmada": True,
                    "referencia": referencia_confirmada,
                    "fabricante": fabricante_confirmado,
                    "magnitud": magnitud_confirmada,
                    "perfil_tecnico": copy.deepcopy(identificacion),
                    "datos_sensor": copy.deepcopy(datos_conexion_actualizados)
                })
                if presencia_viva:
                    self.estados_conexion_sensores[sensor_id] = "conectado"
                    self.ultimo_sensor_confirmado = copy.deepcopy(self.sensor_activo)

            if asociacion_ok and sm_vinc is not None and callable(getattr(sm_vinc, "obtener_ultima_lectura", None)):
                try:
                    ultima_rec = await asyncio.to_thread(
                        sm_vinc.obtener_ultima_lectura,
                        sensor_id,
                        device_id_vinc,
                        channel_id_vinc
                    )
                    if isinstance(ultima_rec, dict) and ultima_rec.get("valor") is not None:
                        with self.lock:
                            self.sensor_activo["ultima_lectura_raw"] = ultima_rec.get("valor")
                            self.sensor_activo["ultima_unidad_raw"] = str(ultima_rec.get("unidad") or "")
                            self.sensor_activo["ultima_lectura_fecha"] = ultima_rec.get("fecha")
                            self.sensor_activo["origen_ultima_lectura"] = (
                                "recuperada"
                                if isinstance(ultima_rec.get("metadata"), dict)
                                and ultima_rec["metadata"].get("lectura_recuperada")
                                else "historial"
                            )
                except Exception:
                    self.logger.exception(
                        "No se pudo sincronizar la última lectura tras confirmar %s.",
                        sensor_id
                    )

            detalle_vinculo = (
                f"🔗 Canal físico vinculado: <code>{html.escape(device_id_vinc)} / {html.escape(channel_id_vinc)}</code>."
                + (
                    f" Se recuperaron <b>{len(recuperadas_vinc)}</b> lectura(s) pendiente(s)."
                    if recuperadas_vinc else ""
                )
                if asociacion_ok
                else "⚠️ La identidad quedó confirmada, aunque el canal físico aún no pudo vincularse en SensorManager."
            )
            await self._responder_telegram(
                update,
                f"✅ <b>Identidad física confirmada</b> para <b>{html.escape(referencia_confirmada)}</b> "
                f"(<code>{html.escape(sensor_id)}</code>).\n{detalle_vinculo}",
                parse_mode=ParseMode.HTML
            )

            try:
                await self._completar_validacion_conversion_y_preguntar_tiempo_real(
                    update,
                    usuario_id,
                    flujo,
                    flujo.get("evaluacion_conversion") or {
                        "conversion_posible": False,
                        "datos_faltantes": [
                            "La evaluación de conversión debe repetirse con la identidad confirmada."
                        ]
                    }
                )
            except Exception:
                self.logger.exception(
                    "La identidad y la ficha de %s se guardaron, pero falló la continuación de conversión.",
                    sensor_id
                )
                await self._responder_telegram(
                    update,
                    "La identificación física y su ficha quedaron guardadas. "
                    "Sin embargo, no pude continuar con la evaluación de "
                    "conversión. La identidad se conserva y el monitoreo no "
                    "se habilitará hasta completar esa validación."
                )
            return True

        # ------------------------------------------
        # ETAPA 1: SENSOR DETECTADO
        # ¿MISMO, REGISTRADO, IDENTIFICAR O NO?
        # ------------------------------------------
        if etapa == "esperando_tipo_sensor_conectado":

            puede_mismo_flujo, ref_prev_flujo = self._sensor_previo_reutilizable(
                flujo.get("ultimo_previo")
            )
            if not flujo.get("permite_mismo", True):
                puede_mismo_flujo = False

            intencion_conn = self._clasificar_decision_sensor_local(mensaje)
            if intencion_conn is None:
                intencion_conn = await asyncio.to_thread(
                    self._clasificar_decision_sensor_ia,
                    mensaje,
                    puede_mismo_flujo,
                    ref_prev_flujo,
                )

            if intencion_conn == "no":
                with self.lock:
                    self.flujos_confirmacion_sensor.pop(usuario_id, None)
                    self.usuarios_aviso_sensor_conectado.add(usuario_id)

                await self._responder_telegram(
                    update,
                    "Sale, lo dejamos pendiente por ahorita.\n\n"
                    "• Cuando quieras retomarlo, entra a la opción <b>8</b>.\n"
                    "• Escribe <b>menú</b> para volver al menú principal.",
                    parse_mode=ParseMode.HTML
                )
                return True

            es_mismo = (intencion_conn == "mismo")
            es_registrado = (intencion_conn == "registrado")
            es_nuevo_identificar = (intencion_conn == "nuevo")

            if es_mismo:
                ultimo = flujo.get("ultimo_previo")
                sensor_id = str((ultimo or {}).get("sensor_id") or "").strip()
                identificador = self._obtener_identificador_sensores()
                if not puede_mismo_flujo:
                    await self._responder_telegram(
                        update,
                        "Te entendí que es el mismo de antes, pero ahorita no tengo un sensor "
                        "anterior con identidad física confirmada para reutilizarlo (la señal "
                        "del canal y el GPIO no sustituyen esa identidad).\n\n"
                        "Dime si ya está <b>registrado</b>, si es <b>nuevo</b> para identificarlo "
                        "o responde <b>no</b> para dejarlo pendiente.",
                        parse_mode=ParseMode.HTML
                    )
                    return True

                datos_actuales = flujo.get("datos_sensor") or {}
                device_id = str(
                    flujo.get("device_id")
                    or datos_actuales.get("device_id")
                    or datos_actuales.get("dispositivo_id")
                    or datos_actuales.get("nodo")
                    or ""
                ).strip()
                channel_id = str(
                    flujo.get("canal_id")
                    or datos_actuales.get("canal_id")
                    or datos_actuales.get("canal")
                    or ""
                ).strip()
                if not device_id or not channel_id:
                    await self._responder_telegram(
                        update,
                        "Tengo la identidad anterior, pero no puedo asociarla con seguridad: "
                        "el mensaje actual no identifica simultáneamente el dispositivo y el canal. "
                        "No asigné ninguna lectura pendiente."
                    )
                    return True

                try:
                    confirmacion = identificador.obtener_identificacion_confirmada(sensor_id)
                except Exception:
                    self.logger.exception("No se pudo recuperar la identificación confirmada de %s.", sensor_id)
                    confirmacion = None
                datos_confirmados = (
                    confirmacion.get("datos", {})
                    if isinstance(confirmacion, dict) else {}
                )
                if not isinstance(datos_confirmados, dict):
                    datos_confirmados = {}

                referencia = str(
                    datos_confirmados.get("referencia")
                    or datos_confirmados.get("modelo")
                    or ultimo.get("referencia")
                    or ""
                ).strip()
                fabricante = str(
                    datos_confirmados.get("fabricante")
                    or ultimo.get("fabricante")
                    or ""
                ).strip()
                perfil_ds = self._obtener_perfil_datasheet_confirmado(referencia)
                perfil_individual = datos_confirmados.get("perfil_tecnico_individual")
                perfil = (
                    perfil_ds
                    or (copy.deepcopy(perfil_individual) if isinstance(perfil_individual, dict) else None)
                    or (copy.deepcopy(ultimo.get("perfil_tecnico")) if isinstance(ultimo.get("perfil_tecnico"), dict) else {})
                )
                modelo_conv = (
                    datos_confirmados.get("modelo_conversion")
                    or ultimo.get("modelo_conversion")
                )

                sm = self._obtener_sensor_manager()
                if sm is None or not callable(getattr(sm, "asociar_sensor_a_canal", None)):
                    await self._responder_telegram(
                        update,
                        "La identidad está confirmada, pero SensorManager no ofrece la API pública "
                        "de asociación de canal. No activé el sensor ni recuperé lecturas."
                    )
                    return True
                try:
                    asociacion = sm.asociar_sensor_a_canal(
                        device_id, channel_id, sensor_id
                    )
                    recuperadas = sm.recuperar_lecturas_sin_asignar(
                        sensor_id, device_id, channel_id
                    ) if callable(getattr(sm, "recuperar_lecturas_sin_asignar", None)) else []
                except Exception:
                    self.logger.exception(
                        "No se pudo asociar %s a %s/%s ni recuperar sus lecturas.",
                        sensor_id, device_id, channel_id
                    )
                    await self._responder_telegram(
                        update,
                        "La identidad física sigue confirmada, pero falló la asociación "
                        "del dispositivo y canal. Conservé las lecturas pendientes sin asignarlas."
                    )
                    return True

                with self.lock:
                    contexto_anterior = (
                        str(self.sensor_activo.get("device_id") or "").strip(),
                        str(self.sensor_activo.get("channel_id") or self.sensor_activo.get("canal_id") or "").strip()
                    )
                    if contexto_anterior != (device_id, channel_id):
                        self.sensor_activo["ultima_lectura_raw"] = None
                        self.sensor_activo["ultima_unidad_raw"] = ""
                        self.sensor_activo["ultima_lectura_fecha"] = None
                        self.sensor_activo["origen_ultima_lectura"] = ""
                    flujo["sensor_id"] = sensor_id
                    flujo["device_id"] = device_id
                    flujo["canal_id"] = channel_id
                    flujo["datos_nuevo"] = {
                        "referencia": referencia,
                        "fabricante": fabricante,
                        "tipo": str(
                            datos_confirmados.get("magnitud")
                            or ultimo.get("magnitud")
                            or ""
                        )
                    }
                    flujo["perfil_tecnico"] = copy.deepcopy(perfil or {})
                    flujo["datos_sensor"] = {
                        **copy.deepcopy(datos_actuales),
                        "sensor_id": sensor_id,
                        "device_id": device_id,
                        "dispositivo_id": device_id,
                        "channel_id": channel_id,
                        "canal_id": channel_id,
                        "identidad_confirmada": True
                    }
                    self.sensor_activo.update({
                        "sensor_id": sensor_id,
                        "device_id": device_id,
                        "channel_id": channel_id,
                        "canal_id": channel_id,
                        "identificacion_confirmada": True,
                        "datos_sensor": copy.deepcopy(flujo["datos_sensor"]),
                        "referencia": referencia,
                        "fabricante": fabricante,
                        "perfil_tecnico": copy.deepcopy(perfil or {})
                    })

                lectura_actual = None
                if callable(getattr(sm, "obtener_ultima_lectura", None)):
                    lectura_actual = sm.obtener_ultima_lectura(
                        sensor_id, device_id, channel_id
                    )
                if isinstance(lectura_actual, dict):
                    with self.lock:
                        self.sensor_activo["ultima_lectura_raw"] = lectura_actual.get("valor")
                        self.sensor_activo["ultima_unidad_raw"] = str(lectura_actual.get("unidad") or "")
                        self.sensor_activo["ultima_lectura_fecha"] = lectura_actual.get("fecha")
                        self.sensor_activo["origen_ultima_lectura"] = (
                            "recuperada" if lectura_actual.get("metadata", {}).get("lectura_recuperada")
                            else "historial"
                        )

                resumen_recuperacion = (
                    f" Se recuperaron {len(recuperadas)} lectura(s) pendiente(s) del mismo dispositivo y canal."
                    if recuperadas else
                    " No había lecturas pendientes coincidentes para recuperar."
                )
                await self._responder_telegram(
                    update,
                    "Identidad física confirmada y canal asociado: "
                    f"<code>{html.escape(device_id)} / {html.escape(channel_id)}</code>."
                    + resumen_recuperacion,
                    parse_mode=ParseMode.HTML
                )

                if isinstance(modelo_conv, dict):
                    validado, _ = self._validar_modelo_conversion(modelo_conv)
                    if validado:
                        await self._completar_validacion_conversion_y_preguntar_tiempo_real(
                            update, usuario_id, flujo,
                            {
                                "conversion_posible": True,
                                "requiere_calibracion_cero": False,
                                "modelo_conversion": copy.deepcopy(modelo_conv)
                            }
                        )
                        return True

                await self._responder_telegram(
                    update,
                    "🔍 La unidad física está asociada. Estoy verificando el perfil técnico "
                    "y la función de conversión; no convertiré el voltaje sin una calibración validada."
                )
                doc_info = await asyncio.to_thread(
                    self._buscar_documentacion_sensor_registrado,
                    referencia
                )
                evaluacion = await asyncio.to_thread(
                    self._extraer_modelo_conversion_ia,
                    referencia=referencia,
                    fabricante=fabricante,
                    magnitud=str(datos_confirmados.get("magnitud") or ultimo.get("magnitud") or ""),
                    texto_datasheet=doc_info.get("texto_documental", ""),
                    perfil_tecnico=perfil or {}
                )
                await self._completar_validacion_conversion_y_preguntar_tiempo_real(
                    update, usuario_id, flujo, evaluacion
                )
                return True

            if es_registrado:

                disponibles_catalogo = await asyncio.to_thread(
                    self._listar_sensores_registrados_disponibles
                )

                if not isinstance(disponibles_catalogo, list):
                    disponibles_catalogo = []

                disponibles = [
                    item for item in disponibles_catalogo
                    if isinstance(item, dict)
                    and item.get("sensor_id")
                    and self._identificacion_fisica_confirmada(
                        item.get("sensor_id")
                    )
                ]

                with self.lock:
                    flujo["etapa"] = "esperando_nombre_registrado"
                    flujo["candidatos_conocidos"] = copy.deepcopy(disponibles)

                lineas = [
                    "📂 <b>Sensor ya registrado</b>\n",
                    "Indícame el <b>nombre, número o referencia</b> "
                    "del sensor que conectaste."
                ]

                if disponibles:

                    lineas.append(
                        "\n\nSensores disponibles:\n"
                    )

                    for idx, item in enumerate(disponibles, start=1):

                        if not isinstance(item, dict):
                            continue

                        referencia_item = html.escape(
                            str(item.get("referencia") or "Sin referencia")
                        )

                        fabricante_item = html.escape(
                            str(item.get("fabricante") or "")
                        )

                        magnitud_item = html.escape(
                            str(item.get("magnitud") or "")
                        )

                        fabricante_texto = (
                            f" ({fabricante_item})"
                            if fabricante_item else ""
                        )

                        magnitud_texto = (
                            f" · {magnitud_item}"
                            if magnitud_item else ""
                        )

                        lineas.append(
                            f"<b>{idx}.</b> "
                            f"{referencia_item}"
                            f"{fabricante_texto}"
                            f"{magnitud_texto}\n"
                        )

                else:
                    lineas.append(
                        "\n\nNo encontré sensores registrados disponibles. "
                        "Puedes escribir una referencia para comprobarla."
                    )

                lineas.append(
                    "\nEscribe <b>cancelar</b> para salir."
                )

                await self._enviar_html(
                    update,
                    "\n".join(lineas)
                )
                return True

            if es_nuevo_identificar:

                with self.lock:
                    flujo_actual = self.flujos_confirmacion_sensor.pop(
                        usuario_id,
                        {}
                    )
                    id_candidato = (
                        flujo_actual.get("id_candidato")
                        or flujo_actual.get("sensor_id")
                        or ""
                    )
                    datos_conexion_candidato = copy.deepcopy(
                        flujo_actual.get("datos_sensor") or {}
                    )

                await self._iniciar_identificacion(
                    update,
                    usuario_id
                )
                with self.lock:
                    sesion = self.sesiones_identificacion.get(usuario_id)
                    if isinstance(sesion, dict):
                        sesion["id_candidato_mqtt"] = str(id_candidato).strip()
                        sesion["datos_conexion_candidato"] = datos_conexion_candidato
                return True

            texto_err = (mensaje or "").strip()
            if len(texto_err) > 80:
                texto_err = texto_err[:80] + "…"
            msg_html = html.escape(texto_err) if texto_err else "eso"

            intro_mayrin = random.choice([
                f"Mmm, parece que te confundiste un poquito al decir «{msg_html}»… no pasa nada, suele pasar.",
                f"No alcancé a cachar qué opción querías con «{msg_html}», pero sin problema.",
                f"Me quedé pensando con «{msg_html}»… parece que se te fue un detallito al escribirlo.",
            ])

            lineas_reintento = [
                f"{intro_mayrin}\n",
                "Solo dime cómo quieres que procedamos con el sensor conectado:\n",
            ]
            if puede_mismo_flujo:
                lineas_reintento.append(
                    f"• <b>mismo:</b> es el mismo sensor físico de hace rato (<b>{html.escape(ref_prev_flujo)}</b>)."
                )
            lineas_reintento.extend([
                "• <b>registrado:</b> ya existe en mis registros.",
                "• <b>nuevo:</b> lo identificamos desde el principio.",
                "• <b>no:</b> dejamos la revisión pendiente por ahorita.",
                "\nPuedes escribir una de esas opciones o explicármelo con tus propias palabras.",
            ])

            await self._responder_telegram(
                update,
                "\n".join(lineas_reintento),
                parse_mode=ParseMode.HTML,
            )
            return True


        # ------------------------------------------
        # ETAPA 2: RECIBIR SENSOR REGISTRADO
        # ------------------------------------------
        if etapa == "esperando_nombre_registrado":

            consulta = mensaje.strip()

            candidatos = flujo.get("candidatos_conocidos", [])

            if not isinstance(candidatos, list):
                candidatos = []

            sensor_seleccionado = None

            # Resolver primero los números de la lista.
            if consulta.isdigit():

                indice = int(consulta) - 1

                if 0 <= indice < len(candidatos):
                    candidato = candidatos[indice]

                    if isinstance(candidato, dict):
                        sensor_seleccionado = candidato

                else:
                    await self._responder_telegram(
                        update,
                        f"⚠️ El número <b>{html.escape(consulta)}</b> "
                        "no corresponde a ningún sensor de la lista.",
                        parse_mode=ParseMode.HTML
                    )
                    return True

            # Si no es un número, buscar coincidencia por referencia.
            if sensor_seleccionado is None:

                consulta_normalizada = self._normalizar(
                    consulta
                )

                coincidencias = []

                for candidato in candidatos:

                    if not isinstance(candidato, dict):
                        continue

                    referencia_candidato = str(
                        candidato.get("referencia") or ""
                    ).strip()

                    fabricante_candidato = str(
                        candidato.get("fabricante") or ""
                    ).strip()

                    referencia_normalizada = self._normalizar(
                        referencia_candidato
                    )

                    fabricante_normalizado = self._normalizar(
                        fabricante_candidato
                    )

                    if (
                        consulta_normalizada == referencia_normalizada
                        or (
                            fabricante_normalizado
                            and consulta_normalizada == fabricante_normalizado
                        )
                    ):
                        coincidencias.append(candidato)

                if len(coincidencias) == 1:
                    sensor_seleccionado = coincidencias[0]

                elif len(coincidencias) > 1:

                    await self._responder_telegram(
                        update,
                        "Encontré varios registros que coinciden con esa "
                        "referencia o fabricante.\n\n"
                        "Por favor, selecciona el número exacto de la lista."
                    )
                    return True

            # Si no está en la lista, permitir comprobar una referencia nueva.
            if sensor_seleccionado is not None:

                sensor_id_seleccionado = str(
                    sensor_seleccionado.get("sensor_id") or ""
                ).strip()
                if (
                    not sensor_id_seleccionado
                    or not self._identificacion_fisica_confirmada(
                        sensor_id_seleccionado
                    )
                ):
                    await self._responder_telegram(
                        update,
                        "Ese registro corresponde a un modelo o no tiene una "
                        "identidad física confirmada. Registra primero la unidad "
                        "física desde la opción <b>3</b>.",
                        parse_mode=ParseMode.HTML
                    )
                    return True

                consulta_documental = str(
                    sensor_seleccionado.get("referencia") or ""
                ).strip()

                datos_actuales_reg = copy.deepcopy(flujo.get("datos_sensor") or {})
                datos_conn_reg = (
                    datos_actuales_reg.get("datos_conexion")
                    if isinstance(datos_actuales_reg.get("datos_conexion"), dict)
                    else {}
                )
                device_id_vinc, channel_id_vinc = self._resolver_canal_experimental({
                    "device_id": (
                        flujo.get("device_id")
                        or datos_actuales_reg.get("device_id")
                        or datos_actuales_reg.get("dispositivo_id")
                        or datos_actuales_reg.get("nodo")
                    ),
                    "channel_id": (
                        flujo.get("channel_id")
                        or flujo.get("canal_id")
                        or datos_actuales_reg.get("channel_id")
                        or datos_actuales_reg.get("canal_id")
                        or datos_actuales_reg.get("canal")
                    ),
                    "datos_conexion": datos_conn_reg,
                })

                recuperadas_vinc = []
                asociacion_ok = False
                sm_vinc = self._obtener_sensor_manager()
                if sm_vinc is not None and device_id_vinc and channel_id_vinc:
                    try:
                        if callable(getattr(sm_vinc, "asociar_sensor_a_canal", None)):
                            await asyncio.to_thread(
                                sm_vinc.asociar_sensor_a_canal,
                                device_id_vinc,
                                channel_id_vinc,
                                sensor_id_seleccionado,
                            )
                            asociacion_ok = True
                        if asociacion_ok and callable(getattr(sm_vinc, "recuperar_lecturas_sin_asignar", None)):
                            recuperadas_vinc = await asyncio.to_thread(
                                sm_vinc.recuperar_lecturas_sin_asignar,
                                sensor_id_seleccionado,
                                device_id_vinc,
                                channel_id_vinc,
                            ) or []
                    except Exception:
                        self.logger.exception(
                            "No se pudo asociar el sensor registrado %s a %s/%s.",
                            sensor_id_seleccionado,
                            device_id_vinc,
                            channel_id_vinc,
                        )

                with self.lock:
                    presencia_viva = bool(
                        self.presencia_sensor_controlador
                        or datos_actuales_reg.get("presencia_fisica_detectada") is True
                        or datos_actuales_reg.get("sensor_presente") is True
                        or datos_actuales_reg.get("conectado") is True
                        or datos_conn_reg.get("presencia_fisica_detectada") is True
                        or datos_conn_reg.get("sensor_presente") is True
                        or datos_conn_reg.get("conectado") is True
                    )
                    datos_actuales_reg.update({
                        "sensor_id": sensor_id_seleccionado,
                        "device_id": device_id_vinc,
                        "dispositivo_id": device_id_vinc,
                        "channel_id": channel_id_vinc,
                        "canal_id": channel_id_vinc,
                        "identidad_confirmada": True,
                        "datos_conexion": {
                            **datos_conn_reg,
                            "device_id": device_id_vinc,
                            "channel_id": channel_id_vinc,
                            "canal_id": channel_id_vinc,
                            "sensor_presente": presencia_viva,
                            "conectado": presencia_viva,
                            "presencia_fisica_detectada": presencia_viva,
                        },
                    })
                    flujo["sensor_id"] = sensor_id_seleccionado
                    flujo["device_id"] = device_id_vinc
                    flujo["channel_id"] = channel_id_vinc
                    flujo["canal_id"] = channel_id_vinc
                    flujo["datos_sensor"] = datos_actuales_reg
                    flujo["identidad_confirmada"] = True

                    contexto_anterior = (
                        str(self.sensor_activo.get("device_id") or "").strip(),
                        str(self.sensor_activo.get("channel_id") or self.sensor_activo.get("canal_id") or "").strip(),
                    )
                    if contexto_anterior != (device_id_vinc, channel_id_vinc):
                        self.sensor_activo["ultima_lectura_raw"] = None
                        self.sensor_activo["ultima_unidad_raw"] = ""
                        self.sensor_activo["ultima_lectura_fecha"] = None
                        self.sensor_activo["origen_ultima_lectura"] = ""

                    self.sensor_activo.update({
                        "conectado": presencia_viva,
                        "sensor_id": sensor_id_seleccionado,
                        "device_id": device_id_vinc,
                        "channel_id": channel_id_vinc,
                        "canal_id": channel_id_vinc,
                        "identificacion_confirmada": True,
                        "referencia": consulta_documental,
                        "fabricante": str(sensor_seleccionado.get("fabricante") or "").strip(),
                        "datos_sensor": copy.deepcopy(datos_actuales_reg),
                    })
                    if presencia_viva:
                        self.estados_conexion_sensores[sensor_id_seleccionado] = "conectado"

                if asociacion_ok and sm_vinc is not None and callable(getattr(sm_vinc, "obtener_ultima_lectura", None)):
                    try:
                        ultima_rec = await asyncio.to_thread(
                            sm_vinc.obtener_ultima_lectura,
                            sensor_id_seleccionado,
                            device_id_vinc,
                            channel_id_vinc,
                        )
                        if isinstance(ultima_rec, dict) and ultima_rec.get("valor") is not None:
                            with self.lock:
                                self.sensor_activo["ultima_lectura_raw"] = ultima_rec.get("valor")
                                self.sensor_activo["ultima_unidad_raw"] = str(ultima_rec.get("unidad") or "")
                                self.sensor_activo["ultima_lectura_fecha"] = ultima_rec.get("fecha")
                                self.sensor_activo["origen_ultima_lectura"] = (
                                    "recuperada"
                                    if isinstance(ultima_rec.get("metadata"), dict)
                                    and ultima_rec["metadata"].get("lectura_recuperada")
                                    else "historial"
                                )
                    except Exception:
                        self.logger.exception(
                            "No se pudo sincronizar la última lectura del sensor registrado %s.",
                            sensor_id_seleccionado,
                        )

                if asociacion_ok:
                    detalle_vinc = (
                        f"🔗 Canal físico vinculado: <code>{html.escape(device_id_vinc)} / {html.escape(channel_id_vinc)}</code>."
                        + (
                            f" Se recuperaron <b>{len(recuperadas_vinc)}</b> lectura(s) pendiente(s)."
                            if recuperadas_vinc else ""
                        )
                    )
                    await self._responder_telegram(
                        update,
                        detalle_vinc,
                        parse_mode=ParseMode.HTML,
                    )

            else:
                await self._responder_telegram(
                    update,
                    "No encontré una unidad física confirmada con ese nombre o referencia. "
                    "El modelo por sí solo no identifica una unidad concreta. "
                    "Registra primero el sensor físico desde la opción <b>3</b> "
                    "o inicia una identificación nueva desde la opción <b>1</b>.",
                    parse_mode=ParseMode.HTML
                )
                return True

            await self._responder_telegram(
                update,
                "🔍 Revisando la documentación y los parámetros de conversión "
                f"de <b>{html.escape(consulta_documental)}</b>...",
                parse_mode=ParseMode.HTML
            )

            try:

                clave_busqueda_doc = sensor_id_seleccionado or consulta_documental
                doc_info = await asyncio.to_thread(
                    self._buscar_documentacion_sensor_registrado,
                    clave_busqueda_doc
                )

                if not isinstance(doc_info, dict):
                    raise RuntimeError(
                        "La búsqueda documental no devolvió información válida."
                    )

                referencia = str(
                    doc_info.get("referencia") or consulta_documental
                ).strip()

                fabricante = str(
                    doc_info.get("fabricante") or ""
                ).strip()

                magnitud = str(
                    doc_info.get("magnitud") or ""
                ).strip()

                perfil_tecnico = doc_info.get("perfil_tecnico") or {}

                if not isinstance(perfil_tecnico, dict):
                    perfil_tecnico = {}

                texto_doc = str(
                    doc_info.get("texto_documental") or ""
                )

                with self.lock:

                    flujo["datos_nuevo"] = {
                        "referencia": referencia,
                        "fabricante": fabricante,
                        "tipo": magnitud
                    }

                    flujo["perfil_tecnico"] = copy.deepcopy(
                        perfil_tecnico
                    )

                    flujo["texto_datasheet"] = texto_doc[:30000]

                ident_doc = doc_info.get("identificacion")
                datos_ident_doc = (
                    (ident_doc.get("identificacion_confirmada") or {}).get("datos")
                    if isinstance(ident_doc, dict)
                    else None
                )
                ficha_modelo_doc = self._obtener_ficha_modelo(referencia)
                candidatos_modelo = [
                    datos_ident_doc.get("modelo_conversion")
                    if isinstance(datos_ident_doc, dict) else None,
                    perfil_tecnico.get("modelo_conversion"),
                    (doc_info.get("ficha") or {}).get("modelo_conversion")
                    if isinstance(doc_info.get("ficha"), dict) else None,
                    ficha_modelo_doc.get("modelo_conversion")
                    if isinstance(ficha_modelo_doc, dict) else None,
                ]
                modelo_guardado = None
                for cand in candidatos_modelo:
                    if isinstance(cand, dict) and self._validar_modelo_conversion(cand)[0]:
                        modelo_guardado = cand
                        break

                if isinstance(modelo_guardado, dict):

                    await self._completar_validacion_conversion_y_preguntar_tiempo_real(
                        update,
                        usuario_id,
                        flujo,
                        {
                            "conversion_posible": True,
                            "requiere_calibracion_cero": False,
                            "modelo_conversion": copy.deepcopy(
                                modelo_guardado
                            )
                        }
                    )
                    return True

                evaluacion = await asyncio.to_thread(
                    self._extraer_modelo_conversion_ia,
                    referencia=referencia,
                    fabricante=fabricante,
                    magnitud=magnitud,
                    texto_datasheet=texto_doc,
                    perfil_tecnico=perfil_tecnico
                )

                await self._completar_validacion_conversion_y_preguntar_tiempo_real(
                    update,
                    usuario_id,
                    flujo,
                    evaluacion
                )

            except Exception:

                self.logger.exception(
                    "Error revisando documentación del sensor registrado."
                )

                await self._responder_telegram(
                    update,
                    "⚠️ No pude completar la revisión documental de ese sensor.\n\n"
                    "El registro no se ha modificado. Puedes intentarlo nuevamente "
                    "o proporcionar otra referencia."
                )

            return True

        # ------------------------------------------
        # ETAPA 3: RECIBIR MÁS PDFS O PARÁMETROS PARA COMPLETAR CONVERSIÓN
        # ------------------------------------------
        if etapa == "esperando_info_conversion":

            with self.lock:
                desde_pdf = bool(flujo.pop("desde_pdf", False))

            if not desde_pdf:
                valido_ia, motivo_ia = await asyncio.to_thread(
                    self._validar_entrada_sensor_ia,
                    campo="datos_conversion",
                    pregunta_contexto="Sensibilidad, tipo de función o rangos mínimo/máximo del sensor",
                    respuesta_usuario=mensaje
                )
                if not valido_ia:
                    await self._responder_telegram(
                        update,
                        f"⚠️ {motivo_ia}\nEnvía el datasheet en PDF o indica los parámetros matemáticos reales (o escribe <b>cancelar</b>).",
                        parse_mode=ParseMode.HTML
                    )
                    return True

            urls = [] if desde_pdf else re.findall(r"https?://\S+", mensaje)
            referencia = (
                flujo.get("datos_nuevo", {}).get("referencia")
                or "sensor_conversion"
            )
            texto_extra_url = ""
            ds_mod = self._obtener_datasheet_manager()
            if urls and ds_mod is not None:
                for url in urls[:2]:
                    try:
                        await asyncio.to_thread(
                            ds_mod.descargar_datasheet,
                            referencia,
                            url
                        )
                        txt = await asyncio.to_thread(
                            ds_mod.extraer_texto,
                            referencia
                        )
                        if txt:
                            texto_extra_url += f"\n{txt}"
                    except Exception:
                        self.logger.exception("Error descargando datasheet adicional.")

            with self.lock:
                acumulado = flujo.get("texto_datasheet", "")
                if not desde_pdf:
                    acumulado = (
                        f"{acumulado}\n[DATOS TÉCNICOS ADICIONALES DEL USUARIO]\n{mensaje}\n{texto_extra_url}"
                    ).strip()
                flujo["texto_datasheet"] = acumulado[:30000]
                fabricante = flujo.get("datos_nuevo", {}).get("fabricante", "")
                magnitud = flujo.get("datos_nuevo", {}).get("tipo", "")
                perfil_tecnico = flujo.get("perfil_tecnico")

            await self._responder_telegram(
                update,
                "🔬 Analizando la nueva información para verificar la función de conversión...",
                parse_mode=ParseMode.HTML
            )

            evaluacion = await asyncio.to_thread(
                self._extraer_modelo_conversion_ia,
                referencia=referencia,
                fabricante=fabricante,
                magnitud=magnitud,
                texto_datasheet=flujo["texto_datasheet"],
                perfil_tecnico=perfil_tecnico
            )

            await self._completar_validacion_conversion_y_preguntar_tiempo_real(
                update,
                usuario_id,
                flujo,
                evaluacion
            )
            return True

        # ------------------------------------------
        # ETAPA 4: CALIBRACIÓN DE PUNTO CERO (OFFSET EN REPOSO)
        # ------------------------------------------
        if etapa == "esperando_calibracion_cero":

            modelo_conv = flujo.get("modelo_conversion") or {}
            unidad_ent = str(modelo_conv.get("unidad_entrada") or "mV")
            valor_cero = None

            if normalizado in {"listo", "si", "ok", "ya", "reposo", "calibrar"}:
                datos_flujo = flujo.get("datos_sensor") or {}
                datos_conexion = (
                    datos_flujo.get("datos_conexion")
                    if isinstance(datos_flujo.get("datos_conexion"), dict)
                    else {}
                )
                dispositivo_esperado = str(
                    datos_flujo.get("device_id")
                    or datos_flujo.get("dispositivo_id")
                    or datos_flujo.get("nodo")
                    or datos_conexion.get("device_id")
                    or datos_conexion.get("dispositivo_id")
                    or flujo.get("device_id")
                    or ""
                ).strip() or None

                canal_esperado = str(
                    datos_flujo.get("channel_id")
                    or datos_flujo.get("canal_id")
                    or datos_flujo.get("canal")
                    or datos_conexion.get("channel_id")
                    or datos_conexion.get("canal_id")
                    or datos_conexion.get("canal")
                    or flujo.get("canal_id")
                    or ""
                ).strip() or None

                # Si el usuario declaró un GPIO en el cuestionario (ej. GPIO32) y aún no hay canal fijado,
                # intentar emparejar primero con ese GPIO; si no, tomar el último canal vivo del dispositivo.
                lectura_pendiente = self._obtener_telemetria_pendiente_reciente(
                    device_id=dispositivo_esperado,
                    channel_id=canal_esperado
                )

                if lectura_pendiente is not None:
                    # Fijar el dispositivo y canal reales recibidos (ej. heltec_gpio32_adc)
                    with self.lock:
                        dev_real = lectura_pendiente.get("device_id") or ""
                        ch_real = lectura_pendiente.get("channel_id") or ""
                        if dev_real:
                            flujo["device_id"] = dev_real
                            flujo.setdefault("datos_sensor", {})["device_id"] = dev_real
                        if ch_real:
                            flujo["canal_id"] = ch_real
                            flujo.setdefault("datos_sensor", {})["channel_id"] = ch_real
                            flujo.setdefault("datos_sensor", {})["canal_id"] = ch_real

                raw_val = None
                raw_uni = ""
                lectura_meta = {"en_vivo": False}

                if lectura_pendiente is not None:
                    raw_val = lectura_pendiente.get("valor")
                    raw_uni = lectura_pendiente.get("unidad") or ""
                    lectura_meta = {
                        "disponible": True,
                        "en_vivo": True,
                        "obsoleta": False,
                        "origen": "telemetria_mqtt_sin_asignar",
                        "fecha": lectura_pendiente.get("fecha_recepcion"),
                        "device_id": lectura_pendiente.get("device_id"),
                        "channel_id": lectura_pendiente.get("channel_id")
                    }
                else:
                    raw_val, raw_uni, lectura_meta = self._obtener_lectura_actual_raw(
                        incluir_metadata=True
                    )
                    sensor_flujo = str(flujo.get("sensor_id") or "").strip()
                    sensor_lectura = str(lectura_meta.get("sensor_id") or "").strip()
                    if (
                        not sensor_flujo
                        or not sensor_lectura
                        or self._normalizar_id_sensor(sensor_flujo)
                        != self._normalizar_id_sensor(sensor_lectura)
                    ):
                        raw_val = None
                        lectura_meta = {"en_vivo": False}

                if raw_val is None or not lectura_meta.get("en_vivo"):
                    await self._responder_telegram(
                        update,
                        "⚠️ No tengo una lectura eléctrica reciente en vivo del dispositivo/canal "
                        "que estás identificando. No usaré datos históricos ni lecturas de otro canal. "
                        "Espera una nueva medición MQTT y vuelve a escribir <b>listo</b>, o escribe "
                        "manualmente el voltaje de cero en mV.",
                        parse_mode=ParseMode.HTML
                    )
                    return True
                valor_cero = self._normalizar_unidad_electrica(
                    float(raw_val),
                    raw_uni,
                    unidad_ent
                )
            else:
                coincidencia_num = re.search(r"[-+]?\d+(?:[.,]\d+)?", mensaje)
                if coincidencia_num:
                    valor_cero = float(coincidencia_num.group(0).replace(",", "."))

            if valor_cero is None or not math.isfinite(valor_cero):
                await self._responder_telegram(
                    update,
                    "Por favor responde <b>listo</b> cuando el sensor esté sin estímulo "
                    "o escribe el valor numérico de reposo en mV (por ejemplo: <code>1650</code>).",
                    parse_mode=ParseMode.HTML
                )
                return True

            with self.lock:
                modelo_conv.setdefault("parametros", {})["offset_entrada"] = valor_cero
                flujo["modelo_conversion"] = modelo_conv
                flujo["cero_calibrado"] = True

            await self._responder_telegram(
                update,
                f"🎯 Punto cero calibrado en <code>{valor_cero:.2f} {html.escape(unidad_ent)}</code>.",
                parse_mode=ParseMode.HTML
            )

            await self._completar_validacion_conversion_y_preguntar_tiempo_real(
                update,
                usuario_id,
                flujo,
                {
                    "conversion_posible": True,
                    "requiere_calibracion_cero": False,
                    "modelo_conversion": modelo_conv
                }
            )
            return True

        return False

    # --------------------------------------------------
    # MENÚ PRINCIPAL (6 OPCIONES BASE + OPCIÓN 7 DINÁMICA + OPCIÓN 8)
    # --------------------------------------------------

    def _obtener_url_dashboard(self):
        try:
            from dashboard_web import obtener_url_dashboard
            return obtener_url_dashboard(getattr(self, "config", None))
        except Exception:
            url_env = os.getenv("DASHBOARD_URL", "").strip()
            return url_env or "http://localhost:8000/dashboard"

    def generar_menu_principal(self):

        lineas = [
            "¡Hola! Soy <b>Mayrin</b> ✨\n",
            "Soy una asistente de inteligencia artificial "
            "especializada en instrumentación, sensores "
            "y monitoreo de datos.\n",
            "Puedo ayudarte con estas funciones:\n",

            "🧠 <b>1. Identificación y caracterización de sensores</b>\n"
            "Identifico sensores mediante preguntas, referencias, "
            "datasheets, fotografías y lecturas.\n",

            "📋 <b>2. Sensores guardados en memoria</b>\n"
            "Consulta los sensores, sus últimas lecturas y su información técnica.\n",

            "🔧 <b>3. Enseñarme un sensor nuevo</b>\n"
            "Registra un sensor, su tipo y el pin al que está conectado.\n",

            "👤 <b>4. Información de mi creador</b>\n"
            "Consulta la información del proyecto.\n",

            "🧹 <b>5. Limpiar historial de identificaciones</b>\n"
            "Elimina los análisis técnicos guardados. Solo administradores.\n",

            "🗑️ <b>6. Eliminar sensores registrados</b>\n"
            "Selecciona sensores o fichas para eliminarlos. Solo administradores.\n"
        ]

        disponible_verificado = self._opcion_tiempo_real_disponible()
        disponible_experimental = self._conversion_experimental_disponible()
        if disponible_verificado or disponible_experimental:
            with self.lock:
                ref = html.escape(str(self.sensor_activo.get("referencia") or "Canal ADC"))
                mag = html.escape(str(self.sensor_activo.get("magnitud") or "Magnitud física"))
                uni = html.escape(str(self.sensor_activo.get("unidad_salida") or ""))

            if disponible_verificado:
                titulo_opcion = f"7. Datos en tiempo real ({ref})"
                detalle_opcion = f"Muestra en vivo la medición convertida de {mag} ({uni})."
            else:
                titulo_opcion = f"7. Datos en tiempo real — EXPERIMENTAL ({ref})"
                detalle_opcion = (
                    f"Convierte la telemetría MQTT de {mag} ({uni}); "
                    "no confirma identidad ni conexión física del sensor."
                )
            lineas.append(
                f"📊 <b>{titulo_opcion}</b>\n"
                f"{detalle_opcion}\n"
            )

        lineas.append(
            "🔌 <b>8. Revisar sensor conectado</b>\n"
            "Retoma la pregunta para verificar o identificar el sensor conectado.\n"
        )

        lineas.append(
            "Escribe el número de la opción que deseas utilizar.\n"
            "Puedes escribir <b>menú</b> cuando quieras volver a verlo."
        )

        return "\n".join(lineas)

    async def _enviar_menu_y_verificar_sensor_conectado(self, update, usuario_id):
        """
        Envía el menú principal y, si hay un sensor conectado sin confirmar/identificar,
        avisa inmediatamente al usuario y pregunta cómo proceder.
        """
        await self._responder_telegram(
            update,
            self.generar_menu_principal(),
            parse_mode=ParseMode.HTML
        )

        datos_conectado = self._sincronizar_estado_conexion_desde_manager()
        hay_presencia_fisica = bool(
            isinstance(datos_conectado, dict)
            and datos_conectado.get("presencia_fisica_detectada") is True
        )
        if hay_presencia_fisica and not self._opcion_tiempo_real_disponible():
            with self.lock:
                ya_avisado = usuario_id in self.usuarios_aviso_sensor_conectado
            if not ya_avisado:
                aviso_html = self._construir_aviso_sensor_conectado_para_usuario(
                    usuario_id,
                    datos_conectado
                )
                await self._enviar_html(update, aviso_html)
                with self.lock:
                    self.usuarios_aviso_sensor_conectado.add(usuario_id)
        elif hay_presencia_fisica and self._opcion_tiempo_real_disponible():
            with self.lock:
                ref_activa = str(
                    self.sensor_activo.get("referencia")
                    or self.sensor_activo.get("sensor_id")
                    or "Sensor verificado"
                ).strip()
            await self._responder_telegram(
                update,
                f"🟢 <b>Sensor conectado y verificado:</b> <b>{html.escape(ref_activa)}</b>.\n"
                "Escribe <b>7</b> si deseas ver los datos en tiempo real.",
                parse_mode=ParseMode.HTML
            )

    # --------------------------------------------------
    # INICIAR BOT
    # --------------------------------------------------

    def iniciar(self):

        if not self.habilitado:
            self.logger.info(
                "Telegram está deshabilitado."
            )
            return False

        with self.lock:

            if self.hilo and self.hilo.is_alive():
                self.logger.warning(
                    "Telegram ya está ejecutándose."
                )
                return False

            self.detener_evento.clear()
            self.inicio_evento.clear()

            self.error_inicio = None

            self.hilo = threading.Thread(
                target=self._ejecutar_bot,
                name="MayrinTelegram",
                daemon=True
            )

            self.hilo.start()

        tiempo_espera = max(
            10,
            self.timeout + 10
        )

        if not self.inicio_evento.wait(
            timeout=tiempo_espera
        ):
            self.logger.error(
                "Telegram no confirmó su inicio a tiempo."
            )

            self.detener_evento.set()

            if self.hilo.is_alive():
                self.hilo.join(timeout=10)

            return False

        if self.error_inicio is not None:
            self.logger.error(
                "Telegram no pudo iniciar: %s",
                self.error_inicio
            )
            return False

        self.logger.info(
            "Bot de Telegram iniciado correctamente."
        )

        return True

    # --------------------------------------------------
    # REGISTRAR CALLBACK MQTT
    # --------------------------------------------------

    def _registrar_callback_mqtt(self):

        if self.mqtt_manager is None:
            return

        metodo = getattr(
            self.mqtt_manager,
            "registrar_callback_mensaje",
            None
        )

        if not callable(metodo):
            self.logger.warning(
                "MQTTManager no tiene registrar_callback_mensaje()."
            )
            return

        try:

            metodo(self._al_recibir_mqtt)

            self.callback_registrado = True

            self.logger.info(
                "Callback de Telegram registrado en MQTT."
            )

        except Exception:

            self.callback_registrado = False

            self.logger.exception(
                "No se pudo registrar el callback MQTT."
            )

    # --------------------------------------------------
    # ELIMINAR CALLBACK MQTT
    # --------------------------------------------------

    def _eliminar_callback_mqtt(self):

        if (
            self.mqtt_manager is None
            or not self.callback_registrado
        ):
            return

        metodo = getattr(
            self.mqtt_manager,
            "eliminar_callback_mensaje",
            None
        )

        if not callable(metodo):
            self.logger.warning(
                "MQTTManager no tiene eliminar_callback_mensaje(); "
                "se conserva el estado de registro para no ocultar el callback."
            )
            return

        try:
            metodo(self._al_recibir_mqtt)
        except Exception:
            self.logger.exception(
                "No se pudo eliminar el callback MQTT; se conserva el estado de registro."
            )
            return

        self.callback_registrado = False
        self.logger.info("Callback de Telegram eliminado de MQTT.")

    # --------------------------------------------------
    # EJECUTAR BOT
    # --------------------------------------------------

    def _ejecutar_bot(self):

        loop = asyncio.new_event_loop()

        asyncio.set_event_loop(loop)

        self.loop = loop

        try:

            self._registrar_callback_mqtt()

            loop.run_until_complete(
                self._ciclo_bot()
            )

        except Exception:

            if not self.detener_evento.is_set():
                self.logger.exception(
                    "Error ejecutando el bot de Telegram."
                )

        finally:

            self._eliminar_callback_mqtt()

            try:

                tareas = asyncio.all_tasks(loop)

                for tarea in tareas:
                    tarea.cancel()

                if tareas:
                    loop.run_until_complete(
                        asyncio.gather(
                            *tareas,
                            return_exceptions=True
                        )
                    )

                loop.run_until_complete(
                    loop.shutdown_asyncgens()
                )

            except Exception:

                self.logger.exception(
                    "Error limpiando las tareas asíncronas de Telegram."
                )

            finally:

                loop.close()

                asyncio.set_event_loop(None)

                self.loop = None
                self.application = None

                with self.lock:
                    self.locks_usuarios.clear()

                if not self.inicio_evento.is_set():

                    if self.error_inicio is None:
                        self.error_inicio = RuntimeError(
                            "El bot terminó antes de iniciar."
                        )

                    self.inicio_evento.set()

                self.logger.info(
                    "Hilo de Telegram finalizado."
                )

    # --------------------------------------------------
    # CICLO DE VIDA ASÍNCRONO
    # --------------------------------------------------

    async def _ciclo_bot(self):

        if self.detener_evento.is_set():
            return

        inicializada = False
        iniciada = False
        polling = False

        try:

            self.application = (
                Application.builder()
                .token(self.token)
                .connect_timeout(self.timeout)
                .read_timeout(self.timeout)
                .build()
            )

            self.application.add_handler(
                CommandHandler(
                    "start",
                    self.comando_start
                )
            )

            self.application.add_handler(
                CommandHandler(
                    "reset",
                    self.comando_reset
                )
            )

            self.application.add_handler(
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND,
                    self.procesar_mensaje
                )
            )

            self.application.add_handler(
                MessageHandler(
                    filters.PHOTO | filters.Document.ALL,
                    self.procesar_adjunto
                )
            )

            await self.application.initialize()
            inicializada = True

            await self.application.start()
            iniciada = True

            if self.application.updater is None:
                raise RuntimeError(
                    "La aplicación de Telegram no tiene updater."
                )

            await self.application.updater.start_polling()
            polling = True

            self.logger.info(
                "Bot de Telegram conectado y funcionando."
            )

            self.inicio_evento.set()

            while not self.detener_evento.is_set():
                await asyncio.sleep(0.2)

        except Exception as error:

            if not self.inicio_evento.is_set():
                self.error_inicio = error
                self.inicio_evento.set()

            raise

        finally:

            if polling:
                try:
                    await self.application.updater.stop()
                except Exception:
                    self.logger.exception(
                        "Error deteniendo el polling de Telegram."
                    )

            if iniciada:
                try:
                    await self.application.stop()
                except Exception:
                    self.logger.exception(
                        "Error deteniendo la aplicación de Telegram."
                    )

            if inicializada:
                try:
                    await self.application.shutdown()
                except Exception:
                    self.logger.exception(
                        "Error cerrando la aplicación de Telegram."
                    )

            self.application = None

    # --------------------------------------------------
    # REGISTRAR USUARIO
    # --------------------------------------------------

    def _registrar_usuario(self, usuario):

        usuario_id = str(usuario.id)

        self.auth_manager.registrar_usuario(
            usuario_id=usuario_id,
            nombre=usuario.first_name or "Usuario",
            plataforma="telegram"
        )

        return usuario_id

    # --------------------------------------------------
    # VERIFICAR PERMISOS
    # --------------------------------------------------

    def _tiene_permiso(self, usuario_id):

        return self.auth_manager.verificar_permiso(
            usuario_id,
            "consultar_ia"
        )

    # --------------------------------------------------
    # VERIFICAR ADMINISTRADOR
    # --------------------------------------------------

    def _es_administrador(self, usuario_id):

        try:

            return (
                self.auth_manager.verificar_permiso(
                    usuario_id,
                    "modificar_configuracion"
                )
                or self.auth_manager.verificar_permiso(
                    usuario_id,
                    "gestionar_usuarios"
                )
            )

        except Exception:

            self.logger.exception(
                "Error verificando permisos administrativos."
            )

            return False

    # --------------------------------------------------
    # CANCELAR OPERACIONES ADMINISTRATIVAS
    # --------------------------------------------------

    def _cancelar_acciones_pendientes(self, usuario_id):

        self.acciones_admin_pendientes.pop(
            str(usuario_id),
            None
        )

    # --------------------------------------------------
    # LIMPIAR HISTORIAL DE IDENTIFICACIONES (OPCIÓN 5)
    # --------------------------------------------------

    def _limpiar_historial_identificaciones(self):
        """
        Limpia análisis e hipótesis históricas sin borrar confirmaciones físicas.
        """
        identificador = self._obtener_identificador_sensores()
        if identificador is None:
            raise RuntimeError(
                "IdentificadorSensores no está disponible."
            )

        with identificador.lock:
            anterior = copy.deepcopy(identificador.identificaciones)
            cantidad = 0

            for sensor_id, registro in identificador.identificaciones.items():
                if not isinstance(registro, dict):
                    continue

                historial = registro.get("historial_analisis")
                if isinstance(historial, list):
                    cantidad += len(historial)

                analisis_actual = registro.get("analisis_actual")
                if isinstance(analisis_actual, dict):
                    cantidad += 1

                registro["historial_analisis"] = []
                registro["analisis_actual"] = None

                if registro.get("estado") not in identificador.ESTADOS_CONFIRMADOS:
                    registro["estado"] = "sin_confirmar"

                registro["fecha_actualizacion"] = identificador._fecha_actual()

            try:
                identificador._guardar_datos()
            except Exception:
                identificador.identificaciones = anterior
                raise

        self.logger.warning(
            "Se limpiaron %s análisis históricos; se conservaron las identidades confirmadas.",
            cantidad
        )
        return cantidad

    async def _iniciar_limpieza_identificaciones(
        self,
        update,
        usuario_id
    ):

        if not self._es_administrador(usuario_id):
            await self._responder_telegram(
                update,
                "⛔ Esta operación está reservada para administradores."
            )
            return

        if self.identificador_sensores is None:
            await self._responder_telegram(
                update,
                "No tengo acceso al módulo de identificación de sensores."
            )
            return

        identificaciones = await asyncio.to_thread(
            self.identificador_sensores.obtener_identificaciones
        )

        cantidad = len(identificaciones)

        if cantidad == 0:
            await self._responder_telegram(
                update,
                "El historial de identificaciones ya está vacío."
            )
            return

        self.acciones_admin_pendientes[
            str(usuario_id)
        ] = {
            "tipo": "limpiar_identificaciones"
        }

        await self._responder_telegram(
            update,
            "⚠️ <b>Limpiar historial de identificaciones</b>\n\n"
            f"Registros encontrados: <b>{cantidad}</b>.\n\n"
            "Esta acción eliminará los análisis y las "
            "identificaciones almacenadas por Mayrin.\n\n"
            "<b>No eliminará:</b>\n"
            "• Sensores registrados.\n"
            "• Lecturas de sensores.\n"
            "• Fichas manuales.\n"
            "• Memoria de conversación.\n\n"
            "Para confirmar escribe:\n"
            "<code>CONFIRMAR HISTORIAL</code>\n\n"
            "Escribe <b>cancelar</b> para salir.",
            parse_mode=ParseMode.HTML
        )

    # --------------------------------------------------
    # INICIAR ELIMINACIÓN DE SENSORES Y FICHAS (OPCIÓN 6)
    # --------------------------------------------------

    def _obtener_items_eliminables(self):
        """
        Devuelve unidades físicas agrupadas por sensor_id.
        Las fichas/perfiles compartidos por modelo no se ofrecen como sensores
        físicos eliminables.
        """
        por_id = {}
        sm = self._obtener_sensor_manager()
        identificador = self._obtener_identificador_sensores()

        if sm is not None:
            sensores = sm.obtener_sensores()
            if isinstance(sensores, dict):
                for sensor_id, registro in sensores.items():
                    sid = str(sensor_id or "").strip()
                    if (
                        not sid
                        or self._es_canal_virtual(sid)
                        or not self._identificacion_fisica_confirmada(sid)
                    ):
                        continue
                    por_id.setdefault(sid, {
                        "origen": "sensor_fisico",
                        "id": sid,
                        "etiqueta": sid,
                        "en_sensor_manager": False,
                        "en_identificador": False,
                        "tiene_ficha_individual": False,
                    })
                    por_id[sid]["en_sensor_manager"] = True
                    if isinstance(registro, dict):
                        nombre = (
                            registro.get("referencia")
                            or registro.get("nombre")
                            or registro.get("modelo")
                        )
                        if nombre:
                            por_id[sid]["etiqueta"] = f"{nombre} (ID físico: {sid})"

        if identificador is not None:
            registros = identificador.obtener_identificaciones()
            if isinstance(registros, dict):
                for sensor_id in registros:
                    sid = str(sensor_id or "").strip()
                    if (
                        not sid
                        or self._es_canal_virtual(sid)
                        or not self._identificacion_fisica_confirmada(sid)
                    ):
                        continue
                    por_id.setdefault(sid, {
                        "origen": "sensor_fisico",
                        "id": sid,
                        "etiqueta": sid,
                        "en_sensor_manager": False,
                        "en_identificador": False,
                        "tiene_ficha_individual": False,
                    })
                    por_id[sid]["en_identificador"] = True

        # Solo fichas que declaran explícitamente sensor_id son individuales.
        for clave, ficha in self._obtener_fichas().items():
            if not isinstance(ficha, dict):
                continue
            sid = str(ficha.get("sensor_id") or "").strip()
            if (
                not sid
                or self._es_canal_virtual(sid)
                or not self._identificacion_fisica_confirmada(sid)
            ):
                continue
            por_id.setdefault(sid, {
                "origen": "sensor_fisico",
                "id": sid,
                "etiqueta": sid,
                "en_sensor_manager": False,
                "en_identificador": False,
                "tiene_ficha_individual": False,
            })
            por_id[sid]["tiene_ficha_individual"] = True

        items = list(por_id.values())

        for clave, ficha in self._obtener_fichas().items():
            if not isinstance(ficha, dict):
                continue
            sid = str(ficha.get("sensor_id") or "").strip()
            if sid and sid in por_id:
                continue
            ref = str(
                ficha.get("referencia")
                or ficha.get("modelo")
                or ficha.get("nombre")
                or clave
            ).strip()
            etiqueta_tipo = "ficha en memoria" if not sid else f"ficha sin confirmar: {sid}"
            items.append({
                "origen": "ficha_modelo",
                "id": str(clave),
                "etiqueta": f"{ref} ({etiqueta_tipo})",
                "referencia": ref,
            })

        return items

    def _eliminar_sensor_fisico(self, sensor_id):
        """
        Elimina datos exclusivos de una unidad. Nunca borra perfiles o
        datasheets compartidos por referencia/modelo.
        """
        sid = str(sensor_id or "").strip()
        if (
            not sid
            or self._es_canal_virtual(sid)
            or not self._identificacion_fisica_confirmada(sid)
        ):
            return False

        eliminado = False
        sm = self._obtener_sensor_manager()
        identificador = self._obtener_identificador_sensores()

        if sm is not None and sm.obtener_sensor(sid) is not None:
            eliminado = bool(sm.eliminar_sensor(sid)) or eliminado

        if identificador is not None:
            eliminado = bool(
                identificador.eliminar_identificacion(sid)
            ) or eliminado

        if ficha := self._obtener_ficha_sensor(sid):
            clave_ficha = next(
                (
                    clave for clave, registro in self._obtener_fichas().items()
                    if isinstance(registro, dict)
                    and str(registro.get("sensor_id") or "").strip() == sid
                ),
                sid
            )
            eliminado = bool(
                self._eliminar_ficha_registrada(clave_ficha)
            ) or eliminado

        with self.lock:
            if str(self.sensor_activo.get("sensor_id") or "").strip() == sid:
                self.sensor_activo.update({
                    "conectado": False,
                    "sensor_id": "",
                    "datos_sensor": {},
                    "identificacion_confirmada": False,
                    "conversion_lista": False,
                    "referencia": "",
                    "fabricante": "",
                    "magnitud": "",
                    "unidad_salida": "",
                    "perfil_tecnico": None,
                    "modelo_conversion": None,
                    "ultima_lectura_raw": None,
                    "ultima_unidad_raw": ""
                })
                self.ultimo_sensor_confirmado = None
                self.monitoreo_usuarios.clear()

        return eliminado

    async def _iniciar_eliminacion_sensores(
        self,
        update,
        usuario_id
    ):

        if not self._es_administrador(usuario_id):
            await self._responder_telegram(
                update,
                "⛔ Esta operación está reservada para administradores."
            )
            return

        items_eliminables = await asyncio.to_thread(
            self._obtener_items_eliminables
        )

        if not items_eliminables:
            await self._responder_telegram(
                update,
                "No hay sensores ni fichas registradas para eliminar."
            )
            return

        self.acciones_admin_pendientes[
            str(usuario_id)
        ] = {
            "tipo": "seleccionar_sensores",
            "items_disponibles": items_eliminables
        }

        lineas = [
            "🗑️ <b>ELIMINACIÓN DE SENSORES REGISTRADOS</b>\n",
            "Selecciona los sensores o fichas que deseas eliminar:\n"
        ]

        for indice, item in enumerate(
            items_eliminables,
            start=1
        ):
            lineas.append(
                f"\n<b>{indice}.</b> "
                + html.escape(item["etiqueta"])
            )

        lineas.append(
            "\n\n<b>Formas de selección:</b>"
            "\n• <code>todos</code>"
            "\n• <code>del 1 al 5</code>"
            "\n• <code>1-5</code>"
            "\n• <code>1,3,5</code>"
            "\n• Nombre o identificador exacto."
            "\n\nDespués tendrás que confirmar la eliminación."
            "\nEscribe <b>cancelar</b> para salir."
        )

        await self._enviar_html(
            update,
            "\n".join(lineas)
        )


    def _interpretar_seleccion_sensores(
        self,
        mensaje,
        disponibles
    ):

        if not isinstance(disponibles, list) or not disponibles:
            return [], ["No hay sensores disponibles para seleccionar."]

        texto = self._normalizar(str(mensaje or "").strip())

        if not texto:
            return [], ["La selección está vacía."]

        # --------------------------------------------------
        # SELECCIONAR TODOS
        # --------------------------------------------------

        selecciones_todas = {
            "todos",
            "todas",
            "todo",
            "toda",
            "todos los sensores",
            "todas las sensores",
            "todos los registros",
            "todas las fichas",
            "seleccionar todos"
        }

        if texto in selecciones_todas:
            return copy.deepcopy(disponibles), []

        # --------------------------------------------------
        # DIVIDIR SELECCIONES
        # --------------------------------------------------

        partes = [
            parte.strip()
            for parte in re.split(r"[,;\n]|\s+y\s+", texto)
            if parte.strip()
        ]

        if not partes:
            return [], ["La selección está vacía."]

        seleccionados = []
        errores = []
        identificadores_seleccionados = set()

        def obtener_identidad(item):

            origen = str(item.get("origen") or "").strip()
            item_id = str(item.get("id") or "").strip()

            return origen, item_id

        def agregar_seleccion(item):

            identidad = obtener_identidad(item)

            if identidad in identificadores_seleccionados:
                return

            identificadores_seleccionados.add(identidad)
            seleccionados.append(item)

        # --------------------------------------------------
        # PROCESAR CADA ELEMENTO
        # --------------------------------------------------

        for parte in partes:

            parte = parte.strip()

            if not parte:
                continue

            # ----------------------------------------------
            # RANGOS: 1-5, 1 al 5, del 1 al 5
            # ----------------------------------------------

            coincidencia = re.fullmatch(
                r"(?:del\s+)?(\d+)\s*(?:al|a|-)\s*(\d+)",
                parte
            )

            if coincidencia:

                inicio = int(coincidencia.group(1))
                final = int(coincidencia.group(2))

                if inicio < 1 or final < 1:
                    errores.append(
                        f"Rango inválido: {parte}"
                    )
                    continue

                if inicio > final:
                    errores.append(
                        f"El rango está invertido: {parte}"
                    )
                    continue

                if final > len(disponibles):
                    errores.append(
                        f"El rango {parte} supera los "
                        f"{len(disponibles)} registros disponibles."
                    )
                    continue

                for indice in range(inicio, final + 1):

                    item = disponibles[indice - 1]

                    if isinstance(item, dict):
                        agregar_seleccion(item)

                continue

            # ----------------------------------------------
            # NÚMEROS INDIVIDUALES
            # ----------------------------------------------

            numero = re.fullmatch(
                r"(?:sensor|registro|ficha)\s*(\d+)",
                parte
            )

            if numero:
                parte = numero.group(1)

            if parte.isdigit():

                indice = int(parte)

                if not 1 <= indice <= len(disponibles):
                    errores.append(
                        f"El número {indice} no existe en la lista."
                    )
                    continue

                item = disponibles[indice - 1]

                if isinstance(item, dict):
                    agregar_seleccion(item)
                else:
                    errores.append(
                        f"El registro número {indice} tiene un formato inválido."
                    )

                continue

            # ----------------------------------------------
            # BUSCAR POR IDENTIFICADOR, ETIQUETA O NOMBRE
            # ----------------------------------------------

            coincidencias_exactas = []
            coincidencias_parciales = []

            for disponible in disponibles:

                if not isinstance(disponible, dict):
                    continue

                campos = [
                    disponible.get("id", ""),
                    disponible.get("etiqueta", ""),
                    disponible.get("nombre", ""),
                    disponible.get("referencia", "")
                ]

                valores = [
                    self._normalizar(str(valor))
                    for valor in campos
                    if valor is not None and str(valor).strip()
                ]

                if parte in valores:
                    coincidencias_exactas.append(disponible)
                    continue

                if any(
                    valor.startswith(parte)
                    for valor in valores
                ):
                    coincidencias_parciales.append(disponible)

            # Una coincidencia exacta tiene prioridad.
            coincidencias = (
                coincidencias_exactas
                if coincidencias_exactas
                else coincidencias_parciales
            )

            if len(coincidencias) == 1:

                agregar_seleccion(coincidencias[0])

            elif len(coincidencias) > 1:

                errores.append(
                    f"El término '{parte}' coincide con varios registros. "
                    "Utiliza su número o identificador completo."
                )

            else:

                errores.append(
                    f"No encontré ningún sensor o registro identificado como '{parte}'."
                )

        return seleccionados, errores



    async def _procesar_seleccion_eliminacion(
        self,
        update,
        usuario_id,
        mensaje
    ):

        usuario_id = str(usuario_id)

        pendiente = self.acciones_admin_pendientes.get(usuario_id)

        if not isinstance(pendiente, dict):
            return

        # --------------------------------------------------
        # VERIFICAR PERMISOS ADMINISTRATIVOS
        # --------------------------------------------------

        if not self._es_administrador(usuario_id):

            self._cancelar_acciones_pendientes(usuario_id)

            await self._responder_telegram(
                update,
                "⛔ Ya no tienes permisos para realizar esta operación administrativa."
            )
            return

        if pendiente.get("tipo") != "seleccionar_sensores":
            return

        disponibles = pendiente.get("items_disponibles", [])

        # --------------------------------------------------
        # INTERPRETAR SELECCIÓN
        # --------------------------------------------------

        seleccionados, errores = self._interpretar_seleccion_sensores(
            mensaje,
            disponibles
        )

        if errores:

            lineas = [
                "⚠️ <b>No pude completar la selección.</b>\n",
                "No se ha eliminado ningún registro.",
                "\n<b>Detalles:</b>"
            ]

            for error in errores:
                lineas.append(
                    "\n• " + html.escape(str(error))
                )

            lineas.append(
                "\n\n<b>Ejemplos válidos:</b>\n"
                "• <code>todos</code>\n"
                "• <code>1-5</code>\n"
                "• <code>1, 3, 5</code>\n"
                "• <code>1 y 3</code>\n"
                "• <code>DS18B20</code>\n\n"
                "Escribe <b>cancelar</b> para salir."
            )

            await self._enviar_html(
                update,
                "\n".join(lineas)
            )

            return

        if not seleccionados:

            await self._responder_telegram(
                update,
                "No se seleccionó ningún registro. "
                "Inténtalo nuevamente o escribe <b>cancelar</b>.",
                parse_mode=ParseMode.HTML
            )
            return

        # --------------------------------------------------
        # VALIDAR ESTRUCTURA DE LOS REGISTROS
        # --------------------------------------------------

        for item in seleccionados:

            if not isinstance(item, dict):
                await self._responder_telegram(
                    update,
                    "⚠️ Uno de los registros seleccionados tiene "
                    "un formato inválido. No se realizará ninguna eliminación."
                )
                return

            if not item.get("id") or not item.get("origen"):
                await self._responder_telegram(
                    update,
                    "⚠️ Uno de los registros no tiene identificador "
                    "u origen válido. No se realizará ninguna eliminación."
                )
                return

        # --------------------------------------------------
        # GUARDAR SELECCIÓN PENDIENTE DE CONFIRMACIÓN
        # --------------------------------------------------

        self.acciones_admin_pendientes[usuario_id] = {
            "tipo": "confirmar_eliminar_sensores",
            "items": copy.deepcopy(seleccionados)
        }

        # --------------------------------------------------
        # MOSTRAR RESUMEN
        # --------------------------------------------------

        lineas = [
            "⚠️ <b>CONFIRMAR ELIMINACIÓN</b>\n",
            f"Has seleccionado <b>{len(seleccionados)}</b> registro(s):\n"
        ]

        for indice, item in enumerate(seleccionados, start=1):

            etiqueta = html.escape(
                str(item.get("etiqueta") or item.get("id"))
            )

            origen = html.escape(
                str(item.get("origen") or "desconocido")
            )

            lineas.append(
                f"\n<b>{indice}. {etiqueta}</b>"
                f"\n<code>{origen}</code>"
            )

        tiene_fisicos = any(it.get("origen") == "sensor_fisico" for it in seleccionados)
        tiene_fichas = any(it.get("origen") == "ficha_modelo" for it in seleccionados)
        detalles_imp = []
        if tiene_fisicos:
            detalles_imp.append(
                "• Unidades físicas: se eliminarán su historial/lecturas, "
                "identificación y ficha individual."
            )
        if tiene_fichas:
            detalles_imp.append(
                "• Fichas en memoria: se eliminarán de los sensores guardados."
            )

        lineas.append(
            "\n\n<b>IMPORTANTE:</b>\n"
            + "\n".join(detalles_imp)
            + "\nLos datasheets descargados en disco se conservarán.\n\n"
            "Esta operación es permanente.\n\n"
            "Para confirmar escribe exactamente:\n"
            "<code>CONFIRMAR ELIMINACION</code>\n\n"
            "Escribe <b>cancelar</b> para salir."
        )

        await self._enviar_html(
            update,
            "\n".join(lineas)
        )

    def _eliminar_ficha_registrada(self, clave_ficha):
        with self.lock:
            if clave_ficha not in self.fichas_sensores:
                return False
            anterior = copy.deepcopy(self.fichas_sensores[clave_ficha])
            del self.fichas_sensores[clave_ficha]
            try:
                self._guardar_fichas()
            except Exception:
                self.fichas_sensores[clave_ficha] = anterior
                raise
            return True

    def _eliminar_ficha_modelo(self, clave_ficha):
        clave = str(clave_ficha or "").strip()
        if not clave:
            return False

        ficha_previa = None
        with self.lock:
            if clave in self.fichas_sensores and isinstance(self.fichas_sensores[clave], dict):
                ficha_previa = copy.deepcopy(self.fichas_sensores[clave])

        eliminado = self._eliminar_ficha_registrada(clave)
        if not eliminado:
            return False

        ref_previa = ""
        if isinstance(ficha_previa, dict):
            ref_previa = str(
                ficha_previa.get("referencia")
                or ficha_previa.get("modelo")
                or ficha_previa.get("nombre")
                or ""
            ).strip()

        with self.lock:
            ref_activa = str(self.sensor_activo.get("referencia") or "").strip()
            sin_unidad_confirmada = not self.sensor_activo.get("identificacion_confirmada")
            coincide_ref = (
                bool(ref_activa)
                and (
                    self._normalizar_id_sensor(ref_activa) == self._normalizar_id_sensor(clave)
                    or (
                        bool(ref_previa)
                        and self._normalizar_id_sensor(ref_activa) == self._normalizar_id_sensor(ref_previa)
                    )
                )
            )
            if sin_unidad_confirmada and coincide_ref:
                self.sensor_activo.update({
                    "conversion_lista": False,
                    "referencia": "",
                    "fabricante": "",
                    "magnitud": "",
                    "unidad_salida": "",
                    "perfil_tecnico": None,
                    "modelo_conversion": None,
                })
                self.monitoreo_usuarios.clear()

        return True

    async def _procesar_accion_administrativa(
        self,
        update,
        usuario_id,
        mensaje
    ):

        usuario_id = str(usuario_id)

        pendiente = self.acciones_admin_pendientes.get(
            usuario_id
        )

        if not pendiente:
            return False

        if pendiente.get("tipo") in {
            "limpiar_identificaciones",
            "confirmar_eliminar_sensores"
        }:
            if not self._es_administrador(usuario_id):
                self._cancelar_acciones_pendientes(usuario_id)
                await self._responder_telegram(
                    update,
                    "⛔ No tienes permisos para completar esta operación. Se ha cancelado."
                )
                return True

        normalizado = self._normalizar(mensaje)
        tipo = pendiente.get("tipo")

        if normalizado in {
            "cancelar",
            "no",
            "salir"
        }:
            self._cancelar_acciones_pendientes(usuario_id)
            await self._responder_telegram(
                update,
                "Operación cancelada. No se realizaron cambios."
            )
            return True

        if tipo == "limpiar_identificaciones":

            if mensaje.strip() != "CONFIRMAR HISTORIAL":
                await self._responder_telegram(
                    update,
                    "Para confirmar escribe exactamente:\n\n"
                    "<code>CONFIRMAR HISTORIAL</code>\n\n"
                    "O escribe <b>cancelar</b>.",
                    parse_mode=ParseMode.HTML
                )
                return True

            self._cancelar_acciones_pendientes(usuario_id)

            try:

                cantidad = await asyncio.to_thread(
                    self._limpiar_historial_identificaciones
                )

                await self._responder_telegram(
                    update,
                    "✅ <b>Historial de identificaciones limpiado.</b>\n\n"
                    f"Análisis históricos limpiados: <b>{cantidad}</b>.\n\n"
                    "Las identidades físicas confirmadas, los sensores registrados y sus lecturas, "
                    "las fichas y la memoria de conversación "
                    "permanecen intactos.",
                    parse_mode=ParseMode.HTML
                )

            except Exception:

                self.logger.exception(
                    "No se pudo limpiar el historial de identificaciones."
                )

                await self._responder_telegram(
                    update,
                    "⚠️ No pude limpiar el historial de identificaciones. "
                    "Revisa los logs de Mayrin."
                )

            return True

        if tipo == "confirmar_eliminar_sensores":

            if mensaje.strip() != "CONFIRMAR ELIMINACION":
                await self._responder_telegram(
                    update,
                    "Para confirmar escribe exactamente:\n\n"
                    "<code>CONFIRMAR ELIMINACION</code>\n\n"
                    "O escribe <b>cancelar</b>.",
                    parse_mode=ParseMode.HTML
                )
                return True

            items = pendiente.get(
                "items",
                []
            )

            self._cancelar_acciones_pendientes(usuario_id)

            sensor_manager = self._obtener_sensor_manager()

            eliminados = []
            no_eliminados = []

            for item in items:
                origen = item.get("origen")
                item_id = item.get("id")
                etiqueta = item.get("etiqueta", str(item_id))

                try:
                    if origen == "sensor_fisico":
                        resultado = await asyncio.to_thread(
                            self._eliminar_sensor_fisico,
                            item_id
                        )
                    elif origen == "ficha_modelo":
                        resultado = await asyncio.to_thread(
                            self._eliminar_ficha_modelo,
                            item_id
                        )
                    else:
                        resultado = False

                    if resultado:
                        eliminados.append(str(etiqueta))
                    else:
                        no_eliminados.append(str(etiqueta))

                except Exception:

                    self.logger.exception(
                        "Error eliminando el registro %s.",
                        item_id
                    )

                    no_eliminados.append(str(etiqueta))

            lineas = [
                "🗑️ <b>Resultado de la eliminación</b>"
            ]

            if eliminados:
                lineas.append("\n<b>Registros eliminados:</b>")
                for etq in eliminados:
                    lineas.append("\n• " + html.escape(etq))

            if no_eliminados:
                lineas.append("\n\n<b>No se pudieron eliminar:</b>")
                for etq in no_eliminados:
                    lineas.append("\n• " + html.escape(etq))

            await self._enviar_html(
                update,
                "\n".join(lineas)
            )

            return True

        return False

    # --------------------------------------------------
    # COMANDO START
    # --------------------------------------------------

    async def comando_start(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE
    ):

        usuario = update.effective_user

        if usuario is None or update.message is None:
            return

        try:

            usuario_id = self._registrar_usuario(usuario)

            if not self._tiene_permiso(usuario_id):
                await self._responder_telegram(
                    update,
                    "No tienes permiso para utilizar este servicio."
                )
                return

            with self.lock:
                self.chats_usuarios[usuario_id] = (
                    update.effective_chat.id
                )
                self.flujos_confirmacion_sensor.pop(usuario_id, None)
                self.esperando_confirmacion_tiempo_real.discard(usuario_id)
                self.esperando_consulta_sensor.pop(usuario_id, None)

            self.esperando_sensor.discard(usuario_id)
            self.esperando_identificacion.discard(usuario_id)

            self._cancelar_acciones_pendientes(
                usuario_id
            )

            await self._enviar_menu_y_verificar_sensor_conectado(
                update,
                usuario_id
            )

        except Exception:

            self.logger.exception(
                "Error ejecutando el comando start."
            )

            await self._responder_telegram(
                update,
                "No pude completar el inicio en este momento."
            )

    # --------------------------------------------------
    # COMANDO RESET
    # --------------------------------------------------

    async def comando_reset(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE
    ):

        usuario = update.effective_user

        if usuario is None or update.message is None:
            return

        usuario_id = str(usuario.id)

        async with self._obtener_lock_usuario(usuario_id):

            try:

                await asyncio.to_thread(
                    self.memory_manager.limpiar_historial,
                    usuario_id
                )

                personality_manager = getattr(
                    self.ai_manager,
                    "personality_manager",
                    None
                )

                if personality_manager is not None:

                    estados = getattr(
                        personality_manager,
                        "estados_usuarios",
                        None
                    )

                    lock = getattr(
                        personality_manager,
                        "lock",
                        None
                    )

                    if estados is not None:
                        if lock is not None:
                            with lock:
                                estados.pop(usuario_id, None)
                        else:
                            estados.pop(usuario_id, None)

                self.esperando_sensor.discard(usuario_id)
                self.esperando_identificacion.discard(usuario_id)

                with self.lock:
                    self.flujos_confirmacion_sensor.pop(usuario_id, None)
                    self.esperando_confirmacion_tiempo_real.discard(usuario_id)
                    self.esperando_consulta_sensor.pop(usuario_id, None)

                self._cancelar_acciones_pendientes(usuario_id)

                await self._responder_telegram(
                    update,
                    "He limpiado tu historial de conversación. "
                    "Podemos comenzar de nuevo. ✨"
                )

            except Exception:

                self.logger.exception(
                    "Error ejecutando el comando reset."
                )

                await self._responder_telegram(
                    update,
                    "No pude limpiar tu historial en este momento."
                )

    # --------------------------------------------------
    # PROCESAR MENSAJE
    # --------------------------------------------------

    async def procesar_mensaje(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE
    ):

        if (
            update.message is None
            or update.effective_user is None
        ):
            return

        usuario = update.effective_user
        usuario_id = str(usuario.id)

        mensaje = update.message.text

        if not isinstance(mensaje, str):
            return

        mensaje = mensaje.strip()

        if not mensaje:
            return

        async with self._obtener_lock_usuario(usuario_id):

            try:

                self._registrar_usuario(usuario)

                if not self._tiene_permiso(usuario_id):
                    await self._responder_telegram(
                        update,
                        "No tienes permiso para utilizar este servicio."
                    )
                    return

                with self.lock:
                    self.chats_usuarios[usuario_id] = (
                        update.effective_chat.id
                    )

                self._publicar_oled(
                    "telegram_entrada",
                    mensaje
                )

                normalizado = self._normalizar(mensaje)

                # --------------------------------------
                # OPERACIÓN ADMINISTRATIVA PENDIENTE
                # --------------------------------------

                pendiente = self.acciones_admin_pendientes.get(
                    usuario_id
                )

                if pendiente:

                    if normalizado in {
                        "menu",
                        "opciones",
                        "ayuda",
                        "inicio",
                        "hola",
                        "holi",
                        "buenas",
                        "buenos dias",
                        "buenas tardes",
                        "buenas noches",
                        "hey",
                        "ola",
                        "que tal"
                    }:
                        self._cancelar_acciones_pendientes(usuario_id)
                        self.esperando_sensor.discard(usuario_id)
                        self.esperando_identificacion.discard(usuario_id)
                        with self.lock:
                            self.flujos_confirmacion_sensor.pop(usuario_id, None)
                            self.esperando_confirmacion_tiempo_real.discard(usuario_id)
                            self.esperando_consulta_sensor.pop(usuario_id, None)

                        await self._enviar_menu_y_verificar_sensor_conectado(
                            update,
                            usuario_id
                        )
                        return

                    if normalizado in {
                        "parar",
                        "detener",
                        "stop",
                        "basta",
                        "pausar",
                        "cancelar",
                        "salir"
                    }:
                        self.monitoreo_usuarios.discard(usuario_id)
                        self._cancelar_acciones_pendientes(usuario_id)
                        self.esperando_sensor.discard(usuario_id)
                        self.esperando_identificacion.discard(usuario_id)
                        with self.lock:
                            self.flujos_confirmacion_sensor.pop(usuario_id, None)
                            self.esperando_confirmacion_tiempo_real.discard(usuario_id)
                            self.esperando_consulta_sensor.pop(usuario_id, None)

                        await self._responder_telegram(
                            update,
                            "⏸️ Operación cancelada. No se realizaron cambios."
                        )
                        return

                    if pendiente.get("tipo") == "seleccionar_sensores":
                        await self._procesar_seleccion_eliminacion(
                            update,
                            usuario_id,
                            mensaje
                        )
                        return

                    procesado = await self._procesar_accion_administrativa(
                        update,
                        usuario_id,
                        mensaje
                    )

                    if procesado:
                        return

                # --------------------------------------
                # DETENER MONITOREO O CANCELAR PROCESO
                # --------------------------------------

                palabras_detener = {
                    "parar",
                    "detener",
                    "stop",
                    "basta",
                    "pausar",
                    "cancelar",
                    "detener monitoreo",
                    "parar monitoreo"
                }

                if normalizado in palabras_detener:

                    self.monitoreo_usuarios.discard(usuario_id)
                    self.esperando_sensor.discard(usuario_id)
                    self.esperando_identificacion.discard(usuario_id)
                    self.sesiones_identificacion.pop(usuario_id, None)

                    with self.lock:
                        self.flujos_confirmacion_sensor.pop(usuario_id, None)
                        self.esperando_confirmacion_tiempo_real.discard(usuario_id)
                        self.esperando_consulta_sensor.pop(usuario_id, None)

                    self._cancelar_acciones_pendientes(usuario_id)

                    await self._responder_telegram(
                        update,
                        "⏸️ He detenido el monitoreo y cancelado "
                        "cualquier operación pendiente. "
                        "Escribe <b>menú</b> para ver las opciones disponibles.",
                        parse_mode=ParseMode.HTML
                    )

                    return

                # --------------------------------------
                # MENÚ Y SALUDOS (Y DETECCIÓN DE SENSOR CONECTADO)
                # --------------------------------------

                saludos = {
                    "hola",
                    "holi",
                    "buenas",
                    "buenos dias",
                    "buenas tardes",
                    "buenas noches",
                    "hey",
                    "ola",
                    "que tal"
                }

                if normalizado in {
                    "menu",
                    "opciones",
                    "ayuda",
                    "inicio"
                } or normalizado in saludos:

                    self.esperando_sensor.discard(usuario_id)
                    self.esperando_identificacion.discard(usuario_id)
                    self.sesiones_identificacion.pop(usuario_id, None)

                    with self.lock:
                        self.flujos_confirmacion_sensor.pop(usuario_id, None)
                        self.esperando_confirmacion_tiempo_real.discard(usuario_id)
                        self.esperando_consulta_sensor.pop(usuario_id, None)

                    self._cancelar_acciones_pendientes(usuario_id)

                    await self._enviar_menu_y_verificar_sensor_conectado(
                        update,
                        usuario_id
                    )

                    return

                # --------------------------------------
                # RESPUESTA A "¿DESEAS VER DATOS EN TIEMPO REAL?"
                # --------------------------------------

                with self.lock:
                    esperando_tr = usuario_id in self.esperando_confirmacion_tiempo_real

                if esperando_tr:
                    with self.lock:
                        self.esperando_confirmacion_tiempo_real.discard(usuario_id)

                    if normalizado in {
                        "si",
                        "claro",
                        "ver",
                        "7",
                        "tiempo real",
                        "datos en tiempo real",
                        "acceder",
                        "ok",
                        "dale"
                    }:
                        await self._procesar_opcion(update, usuario_id, "7")
                        return

                    if self._es_negativa_revisar_sensor(normalizado) or normalizado in {
                        "volver",
                        "volver al menu"
                    }:
                        await self._responder_telegram(
                            update,
                            self.generar_menu_principal(),
                            parse_mode=ParseMode.HTML
                        )
                        return

                # --------------------------------------
                # FLUJO DE CONFIRMACIÓN / CONVERSIÓN DE SENSOR
                # --------------------------------------

                with self.lock:
                    tiene_flujo_confirmacion = (
                        usuario_id in self.flujos_confirmacion_sensor
                    )

                if tiene_flujo_confirmacion:
                    procesado_flujo = await self._procesar_flujo_confirmacion_sensor(
                        update,
                        usuario_id,
                        mensaje
                    )
                    if procesado_flujo:
                        return

                # --------------------------------------
                # CONSULTA DE DETALLE EN OPCIÓN 2 (POR NOMBRE, NÚMERO O REFERENCIA)
                # --------------------------------------

                with self.lock:
                    consulta_op2 = self.esperando_consulta_sensor.get(usuario_id)

                if isinstance(consulta_op2, dict):
                    candidatos = consulta_op2.get("candidatos") or []
                    seleccion = None

                    coincidencia_borrar = re.match(
                        r"^\s*(?:eliminar|borrar)(?:\s+(.*))?$",
                        mensaje.strip(),
                        flags=re.IGNORECASE
                    )
                    if coincidencia_borrar:
                        if not self._es_administrador(usuario_id):
                            await self._responder_telegram(
                                update,
                                "⛔ Esta operación está reservada para administradores."
                            )
                            return

                        criterio_borrar = (coincidencia_borrar.group(1) or "").strip()
                        if not criterio_borrar:
                            await self._responder_telegram(
                                update,
                                "Indica qué sensor(es) de la lista deseas eliminar.\n"
                                "Ejemplos: <code>eliminar 2</code>, <code>borrar 1, 3</code> "
                                "o <code>eliminar todos</code>.",
                                parse_mode=ParseMode.HTML
                            )
                            return

                        items_op2 = []
                        for cand in candidatos:
                            if not isinstance(cand, dict):
                                continue
                            ref_c = str(cand.get("referencia") or cand.get("clave") or "Sin nombre").strip()
                            sid_c = str(cand.get("sensor_id") or "").strip()
                            clave_c = str(cand.get("clave") or "").strip()
                            if cand.get("fuente") == "sensor_fisico" and sid_c:
                                items_op2.append({
                                    "origen": "sensor_fisico",
                                    "id": sid_c,
                                    "etiqueta": f"{ref_c} (ID físico: {sid_c})",
                                    "referencia": ref_c,
                                })
                            elif clave_c:
                                items_op2.append({
                                    "origen": "ficha_modelo",
                                    "id": clave_c,
                                    "etiqueta": f"{ref_c} (ficha en memoria)",
                                    "referencia": ref_c,
                                })

                        with self.lock:
                            self.esperando_consulta_sensor.pop(usuario_id, None)
                            self.acciones_admin_pendientes[str(usuario_id)] = {
                                "tipo": "seleccionar_sensores",
                                "items_disponibles": items_op2,
                            }

                        await self._procesar_seleccion_eliminacion(
                            update,
                            usuario_id,
                            criterio_borrar
                        )
                        return

                    if normalizado.isdigit():
                        idx = int(normalizado)
                        if 1 <= idx <= len(candidatos):
                            seleccion = candidatos[idx - 1]
                        else:
                            await self._responder_telegram(
                                update,
                                f"⚠️ El número {idx} no está en la lista (1 a {len(candidatos)}). "
                                "Escribe el número, nombre o referencia del sensor, o escribe <b>menú</b>.",
                                parse_mode=ParseMode.HTML
                            )
                            return

                    doc_info = await asyncio.to_thread(
                        self._buscar_documentacion_sensor_registrado,
                        seleccion["referencia"] if seleccion else mensaje
                    )

                    if doc_info.get("encontrado"):
                        detalle_html = self._formatear_detalle_tecnico_sensor(doc_info)
                        await self._enviar_html(update, detalle_html)
                        ruta_foto = await asyncio.to_thread(self._resolver_ruta_foto_sensor, doc_info)
                        if ruta_foto is not None:
                            ref_sensor = str(
                                (doc_info.get("ficha") or {}).get("referencia")
                                or doc_info.get("referencia")
                                or "Sensor registrado"
                            )
                            try:
                                with ruta_foto.open("rb") as img:
                                    await update.message.reply_photo(
                                        photo=img,
                                        caption=f"📷 Fotografía de referencia guardada: {ref_sensor}"
                                    )
                            except Exception:
                                self.logger.exception("No se pudo enviar la fotografía de referencia en Opción 2.")
                        return

                    if doc_info.get("ambiguo"):
                        coincidencias = doc_info.get("coincidencias") or []
                        lineas_amb = [
                            f"⚠️ <b>Consulta ambigua para «{html.escape(mensaje)}»</b>\n",
                            html.escape(
                                str(
                                    doc_info.get("mensaje")
                                    or "Encontré varios registros coincidentes."
                                )
                            ),
                            ""
                        ]
                        for item in coincidencias[:15]:
                            if not isinstance(item, dict):
                                continue
                            ref_it = html.escape(str(item.get("referencia") or "Sin referencia"))
                            sid_it = str(item.get("sensor_id") or "").strip()
                            fab_it = str(item.get("fabricante") or "").strip()
                            extra_it = f" ({html.escape(fab_it)})" if fab_it else ""
                            if sid_it:
                                lineas_amb.append(
                                    f"• <b>{ref_it}</b>{extra_it} — ID: <code>{html.escape(sid_it)}</code>"
                                )
                            else:
                                lineas_amb.append(f"• <b>{ref_it}</b>{extra_it}")
                        lineas_amb.append(
                            "\nEscribe el <b>ID físico exacto</b> o el <b>número de la lista</b>, "
                            "o escribe <b>menú</b> para salir."
                        )
                        await self._enviar_html(update, "\n".join(lineas_amb))
                        return

                    await self._responder_telegram(
                        update,
                        f"⚠️ No encontré ningún sensor guardado con «{html.escape(mensaje)}».\n"
                        "Escribe el <b>número, nombre o referencia</b> exacta de la lista, "
                        "o escribe <b>menú</b> para salir.",
                        parse_mode=ParseMode.HTML
                    )
                    return

                # --------------------------------------
                # IDENTIFICACIÓN PENDIENTE (OPCIÓN 1)
                # --------------------------------------

                if usuario_id in self.esperando_identificacion:
                    await self._procesar_respuesta_cuestionario(
                        update,
                        usuario_id,
                        mensaje
                    )
                    return

                # --------------------------------------
                # REGISTRO MANUAL PENDIENTE (OPCIÓN 3)
                # --------------------------------------

                if usuario_id in self.esperando_sensor:
                    await self._procesar_registro_sensor(
                        update,
                        usuario_id,
                        mensaje
                    )
                    return

                # --------------------------------------
                # OPCIONES DEL MENÚ (1..6 BASE + 7 TIEMPO REAL + 8 REVISAR SENSOR)
                # --------------------------------------

                opciones = {
                    "1",
                    "2",
                    "3",
                    "4",
                    "5",
                    "6",
                    "7",
                    "8"
                }

                if normalizado in opciones:
                    await self._procesar_opcion(
                        update,
                        usuario_id,
                        normalizado
                    )
                    return

                if normalizado in {
                    "datos en tiempo real",
                    "tiempo real",
                    "ver en tiempo real",
                    "ver datos en tiempo real"
                }:
                    await self._procesar_opcion(
                        update,
                        usuario_id,
                        "7"
                    )
                    return

                if normalizado in {
                    "revisar sensor",
                    "revisar el sensor",
                    "revisar sensor conectado"
                }:
                    await self._procesar_opcion(
                        update,
                        usuario_id,
                        "8"
                    )
                    return

                # --------------------------------------
                # CONVERSACIÓN NORMAL
                # --------------------------------------

                await update.message.chat.send_action(
                    action="typing"
                )

                respuesta = await asyncio.to_thread(
                    self.ai_manager.generar_respuesta,
                    mensaje=mensaje,
                    usuario_id=usuario_id,
                    origen="telegram"
                )

                contenido = getattr(
                    respuesta,
                    "contenido",
                    None
                )

                if (
                    not isinstance(contenido, str)
                    or not contenido.strip()
                ):
                    contenido = (
                        "No pude generar una respuesta en este momento."
                    )

                await asyncio.to_thread(
                    self.memory_manager.agregar_mensaje,
                    usuario_id,
                    mensaje,
                    rol="user"
                )

                await asyncio.to_thread(
                    self.memory_manager.agregar_mensaje,
                    usuario_id,
                    contenido,
                    rol="assistant"
                )

                await self._enviar_texto(
                    update,
                    contenido
                )

            except Exception:

                self.logger.exception(
                    "Error procesando mensaje de Telegram."
                )

                try:
                    await self._responder_telegram(
                        update,
                        "Ocurrió un error al procesar tu mensaje."
                    )
                except Exception:
                    self.logger.exception(
                        "No se pudo enviar el mensaje de error."
                    )

    # --------------------------------------------------
    # PROCESAR OPCIONES
    # --------------------------------------------------

    async def _procesar_opcion(
        self,
        update,
        usuario_id,
        opcion
    ):

        # OPCIÓN 1: IDENTIFICACIÓN Y CARACTERIZACIÓN DE SENSORES

        if opcion == "1":

            await update.message.chat.send_action(
                action="typing"
            )

            await self._iniciar_identificacion(
                update,
                usuario_id
            )

            return

        # OPCIÓN 2: SENSORES GUARDADOS EN MEMORIA + CONSULTA TÉCNICA DETALLADA

        if opcion == "2":

            disponibles = await asyncio.to_thread(
                self._listar_sensores_registrados_disponibles
            )

            if not disponibles:
                with self.lock:
                    self.esperando_consulta_sensor.pop(usuario_id, None)
                await self._responder_telegram(
                    update,
                    "📋 Todavía no hay sensores registrados "
                    "ni lecturas guardadas."
                )
                return

            with self.lock:
                self.esperando_consulta_sensor[usuario_id] = {
                    "candidatos": disponibles
                }

            lineas = [
                "📋 <b>Sensores guardados en memoria</b>\n"
            ]

            for idx, item in enumerate(disponibles, start=1):
                ref = html.escape(str(item.get("referencia") or "Sin nombre"))
                fab = f" ({html.escape(str(item['fabricante']))})" if item.get("fabricante") else ""
                mag = html.escape(str(item.get("magnitud") or "No indicada"))
                pin = html.escape(str(item.get("pin") or "No indicado"))

                lineas.append(f"\n<b>{idx}. {ref}</b>{fab}")
                lineas.append(f"• Magnitud/Tipo: {mag}")
                lineas.append(f"• Pin / GPIO: <code>{pin}</code>")

                lectura_db = item.get("lectura_db")
                if isinstance(lectura_db, dict) and "valor" in lectura_db:
                    val = html.escape(str(lectura_db.get("valor")))
                    uni = html.escape(str(lectura_db.get("unidad") or ""))
                    lineas.append(f"• Última lectura: <code>{val} {uni}</code>".rstrip())

            bloque_ayuda_op2 = (
                "\n\n🔎 <b>Consulta técnica detallada:</b>\n"
                "Escribe el <b>número, nombre o referencia</b> de cualquier sensor "
                "de la lista para ver toda su información técnica."
            )
            if self._es_administrador(usuario_id):
                bloque_ayuda_op2 += (
                    "\n\n🗑️ <b>Eliminar desde esta lista (admin):</b>\n"
                    "Escribe <code>eliminar 2</code>, <code>borrar 1, 3</code>, "
                    "<code>eliminar 1-3</code> o <code>eliminar todos</code>."
                )
            bloque_ayuda_op2 += "\n\nEscribe <b>menú</b> cuando quieras volver."
            lineas.append(bloque_ayuda_op2)

            await self._enviar_html(
                update,
                "\n".join(lineas)
            )

            return

        # OPCIÓN 3: ENSEÑARME UN SENSOR NUEVO

        if opcion == "3":

            self.esperando_sensor.add(usuario_id)
            self.esperando_identificacion.discard(usuario_id)

            await self._responder_telegram(
                update,
                "🔧 <b>Vamos a registrar un sensor nuevo.</b>\n\n"
                "Envíame la información con este formato:\n\n"
                "<code>Nombre: DS18B20\n"
                "Tipo: Temperatura\n"
                "Pin: GPIO4\n"
                "Unidad: °C</code>\n\n"
                "Los campos nombre, tipo y pin son obligatorios (deben ser datos reales).\n"
                "Puedes escribir <b>cancelar</b> para salir.",
                parse_mode=ParseMode.HTML
            )

            return

        # OPCIÓN 4: INFORMACIÓN DE MI CREADOR

        if opcion == "4":

            await self._responder_telegram(
                update,
                "👤 <b>Sobre mi proyecto</b>\n\n"
                "Soy Mayrin, una asistente de inteligencia "
                "artificial diseñada para apoyar tareas de "
                "instrumentación, adquisición de datos y "
                "monitoreo de sensores.\n\n"
                "Mi sistema integra Python, Gemini, Telegram "
                "y comunicación MQTT.\n\n"
                # [NO EDITAR] Créditos del autor original del proyecto
                "<b>Creador:</b> Bryan Manuel Tarra Hernández\n"
                "<b>Contacto:</b> btarra833@uan.edu.co",
                parse_mode=ParseMode.HTML
            )

            return

        # OPCIÓN 5: LIMPIAR HISTORIAL DE IDENTIFICACIONES

        if opcion == "5":

            await self._iniciar_limpieza_identificaciones(
                update,
                usuario_id
            )

            return

        # OPCIÓN 6: ELIMINAR SENSORES REGISTRADOS

        if opcion == "6":

            await self._iniciar_eliminacion_sensores(
                update,
                usuario_id
            )

            return

        # OPCIÓN 7: DATOS EN TIEMPO REAL (VERIFICADO O EXPERIMENTAL)

        if opcion in {"dashboard", "panel", "/dashboard"}:
            url_dash = self._obtener_url_dashboard()
            await self._responder_telegram(
                update,
                f"🌐 <b>Dashboard web de Mayrin</b>\n\n"
                f"Abre este enlace desde tu navegador (en la misma red Wi-Fi o túnel configurado):\n"
                f"{html.escape(url_dash)}\n\n"
                "<i>Muestra telemetría en vivo, gráficas de voltaje/magnitud, catálogo con fotos y eventos MQTT.</i>",
                parse_mode=ParseMode.HTML
            )
            return

        if opcion == "7":

            if not self._hay_presencia_fisica_activa():
                self.monitoreo_usuarios.discard(usuario_id)
                await self._responder_telegram(
                    update,
                    "⚠️ No hay ningún sensor físico conectado en este momento. "
                    "El monitoreo en tiempo real permanece suspendido hasta que "
                    "conectes nuevamente un sensor.",
                    parse_mode=ParseMode.HTML
                )
                return

            verificado = self._opcion_tiempo_real_disponible()
            experimental = self._conversion_experimental_disponible()
            if not (verificado or experimental):
                self.monitoreo_usuarios.discard(usuario_id)
                await self._responder_telegram(
                    update,
                    "⚠️ No hay un modelo de conversión válido y habilitado. "
                    "Completa primero la identificación y configuración de la conversión.",
                    parse_mode=ParseMode.HTML
                )
                return

            if self.mqtt_manager is None or not self.mqtt_manager.esta_conectado():
                await self._responder_telegram(
                    update,
                    "⚠️ No hay conexión activa con MQTT para recibir lecturas en vivo."
                )
                return

            with self.lock:
                modelo = copy.deepcopy(self.sensor_activo.get("modelo_conversion"))
                referencia = str(self.sensor_activo.get("referencia") or "Canal ADC")
                magnitud = str(self.sensor_activo.get("magnitud") or "Magnitud física")
                unidad_sal = str(self.sensor_activo.get("unidad_salida") or "")

            raw_val = raw_uni = None
            lectura_meta = {"en_vivo": False}
            if verificado:
                raw_val, raw_uni, lectura_meta = self._obtener_lectura_actual_raw(
                    incluir_metadata=True
                )
            else:
                device_id, channel_id = self._datos_canal_experimental()
                pendiente = self._obtener_telemetria_pendiente_reciente(
                    device_id=device_id, channel_id=channel_id
                )
                if pendiente is not None:
                    raw_val = pendiente.get("valor")
                    raw_uni = pendiente.get("unidad") or ""
                    lectura_meta = {"en_vivo": True, "origen": "mqtt_sin_asignar"}

            bloque_lectura_actual = ""
            if raw_val is not None and lectura_meta.get("en_vivo"):
                conv = self._convertir_lectura_fisica(raw_val, raw_uni, modelo)
                if conv.get("ok"):
                    val_fmt = self._formatear_valor_fisico(
                        conv["valor_salida"], conv["unidad_salida"]
                    )
                    bloque_lectura_actual = (
                        f"\n• <b>Última lectura en vivo:</b> <b>{html.escape(val_fmt)}</b>"
                        f"\n• <b>Señal eléctrica:</b> <code>{html.escape(str(raw_val))} "
                        f"{html.escape(str(raw_uni))}</code>\n"
                    )
                else:
                    bloque_lectura_actual = (
                        "\n⚠️ No se pudo convertir la última lectura: "
                        + html.escape(str(conv.get("error") or "error desconocido"))
                        + "\n"
                    )
            else:
                bloque_lectura_actual = (
                    "\n• <b>Lectura actual:</b> esperando una nueva publicación MQTT.\n"
                )

            self.monitoreo_usuarios.add(usuario_id)
            estado_texto = (
                "✅ <b>Identidad y conexión física verificadas.</b>"
                if verificado else
                "🧪 <b>MODO EXPERIMENTAL.</b> La lectura pertenece al canal MQTT, "
                "pero la identidad del sensor y su conexión física NO están confirmadas."
            )
            await self._responder_telegram(
                update,
                f"📊 <b>Datos en tiempo real — {html.escape(referencia)}</b>\n\n"
                f"{estado_texto}\n"
                f"• <b>Magnitud:</b> {html.escape(magnitud)} (<code>{html.escape(unidad_sal)}</code>)"
                f"{bloque_lectura_actual}\n"
                f"🌐 <b>Dashboard en tiempo real:</b> {html.escape(self._obtener_url_dashboard())}\n\n"
                "Te enviaré cada nueva lectura convertida automáticamente.\n"
                "Escribe <b>parar</b> o <b>menú</b> para detener.",
                parse_mode=ParseMode.HTML
            )
            return

        # OPCIÓN 8: RETOMAR REVISIÓN DE SENSOR CONECTADO

        if opcion == "8":

            if self._opcion_tiempo_real_disponible():
                with self.lock:
                    ref_activa = self.sensor_activo.get("referencia") or "Sensor activo"
                await self._responder_telegram(
                    update,
                    f"ℹ️ El sensor conectado (<b>{html.escape(str(ref_activa))}</b>) ya está "
                    "verificado y con conversión lista.\n"
                    "Puedes usar la <b>opción 7</b> para ver datos en tiempo real "
                    "o escribir <b>menú</b> para volver al menú principal.",
                    parse_mode=ParseMode.HTML
                )
                return

            datos_conectado = self._sincronizar_estado_conexion_desde_manager()
            if (
                not isinstance(datos_conectado, dict)
                or datos_conectado.get("presencia_fisica_detectada") is not True
            ):
                await self._responder_telegram(
                    update,
                    "⚠️ No hay ningún sensor físico conectado en este momento para revisar.\n\n"
                    "Cuando conectes un sensor al controlador, te avisaré automáticamente o podrás "
                    "revisarlo desde la opción <b>8</b>. Escribe <b>menú</b> para volver al menú principal.",
                    parse_mode=ParseMode.HTML
                )
                return

            aviso_html = self._construir_aviso_sensor_conectado_para_usuario(
                usuario_id,
                datos_conectado
            )
            await self._enviar_html(update, aviso_html)
            with self.lock:
                self.usuarios_aviso_sensor_conectado.add(usuario_id)
            return

    # --------------------------------------------------
    # CUESTIONARIO DE IDENTIFICACIÓN DE SENSORES (OPCIÓN 1)
    # --------------------------------------------------

    def _preguntas_identificacion(self):

        return [
            ("sensor_conectado",
             "1/9. ¿Hay un sensor físico conectado al ESP32? "
             "Responde sí, no o no sé."),
            ("magnitud",
             "2/9. ¿Qué magnitud mide o crees que mide? "
             "Ejemplos: temperatura, humedad, presión, campo magnético, luz."),
            ("descripcion",
             "3/9. ¿Qué información tienes del componente? "
             "Describe su aspecto, etiquetas o texto impreso. También puedes enviar una foto."),
            ("referencia",
             "4/9. ¿Cuál es la referencia o modelo del sensor? "
             "Si no la conoces, escribe no sé o envía una foto de la etiqueta."),
            ("datasheet",
             "5/9. ¿Tienes el datasheet? Adjunta el PDF, una foto de sus páginas, "
             "comparte un enlace o escribe no tengo."),
            ("tipo_senal",
             "6/9. ¿Qué tipo de señal o comunicación utiliza? "
             "Analógica, digital, I2C, SPI, UART, OneWire o no sé."),
            ("pines",
             "7/9. ¿Qué pines utiliza? Indica el pin de salida y el GPIO del ESP32. "
             "Ejemplo: A0 → GPIO36."),
            ("cantidad_pines",
             "8/9. ¿Cuántos pines tiene y qué alimentación requiere? "
             "Ejemplo: 3 pines, 3.3 V. Si no lo sabes, indícalo."),
            ("lecturas",
             "9/9. ¿Tienes lecturas del sensor? Indica valores y condiciones. "
             "Por ejemplo, voltaje de salida con diferentes temperaturas o campos magnéticos.")
        ]

    async def _iniciar_identificacion(self, update, usuario_id):

        self.esperando_sensor.discard(usuario_id)
        self.esperando_identificacion.add(usuario_id)
        self.sesiones_identificacion[usuario_id] = {
            "paso": 0,
            "respuestas": {},
            "adjuntos": [],
            "evidencias_visuales": [],
            "evidencias_documentales": [],
            "creado": datetime.now(timezone.utc).isoformat()
        }

        await self._enviar_html(update, ESPECIFICACIONES_SENSOR_MAYRIN)
        await self._responder_telegram(
            update,
            "🧠 <b>IDENTIFICACIÓN Y CARACTERIZACIÓN DE SENSORES</b>\n\n"
            "Voy a recopilar información para identificar el componente, "
            "analizar su datasheet y determinar su función de conversión.\n\n"
            "Puedes responder <b>no sé</b> o <b>saltar</b> cuando no tengas "
            "un dato. En cualquier momento puedes adjuntar fotografías o "
            "un datasheet PDF, o compartir un enlace.\n\n"
            + self._preguntas_identificacion()[0][1]
            + "\n\nEscribe <b>cancelar</b> para salir o <b>menú</b> para volver.",
            parse_mode=ParseMode.HTML
        )

    async def _procesar_respuesta_cuestionario(self, update, usuario_id, mensaje):

        mensaje = str(mensaje or "").strip()
        normalizado = self._normalizar(mensaje)

        # --------------------------------------------------
        # 1. COMANDOS DE CONTROL
        # --------------------------------------------------

        if normalizado == "cancelar":
            self.esperando_identificacion.discard(usuario_id)
            self.sesiones_identificacion.pop(usuario_id, None)

            await self._responder_telegram(
                update,
                "Identificación cancelada. No se modificó ninguna ficha."
            )
            return

        if normalizado in {"menu", "opciones", "inicio"}:
            self.esperando_identificacion.discard(usuario_id)
            self.sesiones_identificacion.pop(usuario_id, None)

            await self._responder_telegram(
                update,
                self.generar_menu_principal(),
                parse_mode=ParseMode.HTML
            )
            return

        # --------------------------------------------------
        # 2. RECUPERAR Y VALIDAR SESIÓN
        # --------------------------------------------------

        sesion = self.sesiones_identificacion.get(usuario_id)

        if not isinstance(sesion, dict):
            self.esperando_identificacion.discard(usuario_id)

            await self._responder_telegram(
                update,
                "La sesión de identificación expiró. "
                "Vuelve a seleccionar la opción 1."
            )
            return

        sesion.setdefault("respuestas", {})
        sesion.setdefault("adjuntos", [])
        sesion.setdefault("evidencias_documentales", [])
        sesion.setdefault("evidencias_visuales", [])

        if not isinstance(sesion["respuestas"], dict):
            sesion["respuestas"] = {}

        if not isinstance(sesion["adjuntos"], list):
            sesion["adjuntos"] = []

        if not isinstance(sesion["evidencias_documentales"], list):
            sesion["evidencias_documentales"] = []

        if not isinstance(sesion["evidencias_visuales"], list):
            sesion["evidencias_visuales"] = []

        # Respuesta a preguntas adicionales solicitadas por falta de evidencia.
        if sesion.get("esperando_evidencias_adicionales"):
            sesion["esperando_evidencias_adicionales"] = False
            sesion.setdefault("respuestas_adicionales", []).append(
                mensaje[:4000]
            )
            urls_extra = re.findall(r"https?://\S+", mensaje)
            if urls_extra:
                enlaces_actuales = sesion["respuestas"].setdefault("enlaces_datasheet", [])
                if isinstance(enlaces_actuales, list):
                    for u in urls_extra[:2]:
                        if u not in enlaces_actuales:
                            enlaces_actuales.append(u)
            await self._responder_telegram(
                update,
                "📝 Información adicional registrada. Reevaluando las evidencias recopiladas..."
            )
            await self._finalizar_cuestionario_identificacion(update, usuario_id)
            return

        # Revisión del veredicto preliminar tras analizar una fotografía.
        if sesion.get("esperando_revision_veredicto_foto"):
            sesion["esperando_revision_veredicto_foto"] = False
            preguntas = self._preguntas_identificacion()
            paso_actual = sesion.get("paso", 0)
            if not isinstance(paso_actual, int) or isinstance(paso_actual, bool):
                paso_actual = 0

            vp = sesion.get("veredicto_preliminar_foto") or {}

            if normalizado in {"confirmar", "confirmo", "si", "sí", "correcto", "es correcto"}:
                modelo_vp = str(vp.get("modelo_probable") or "").strip()
                magnitud_vp = str(vp.get("magnitud_fisica") or "").strip()
                pines_vp = str(vp.get("pines_salida") or "").strip()

                if modelo_vp and modelo_vp.lower() != "desconocido" and not sesion["respuestas"].get("referencia"):
                    sesion["respuestas"]["referencia"] = modelo_vp
                if magnitud_vp and not sesion["respuestas"].get("magnitud"):
                    sesion["respuestas"]["magnitud"] = magnitud_vp
                if pines_vp and not sesion["respuestas"].get("descripcion"):
                    sesion["respuestas"]["descripcion"] = f"Confirmado desde foto: {modelo_vp} ({pines_vp})"

                sesion["evidencias_visuales"].append(
                    f"[CONFIRMACIÓN DEL USUARIO]: El usuario confirmó el veredicto preliminar ({modelo_vp})."
                )
                for _fc in (sesion.get("fotos_candidatas") or []):
                    if isinstance(_fc, dict):
                        _fc["confirmada_por_usuario"] = True
                sesion["_autofill_foto"] = True

                # Saltar preguntas ya respondidas por la foto/confirmación
                while paso_actual < len(preguntas):
                    clave_p = preguntas[paso_actual][0]
                    if sesion["respuestas"].get(clave_p):
                        paso_actual += 1
                    else:
                        break
                sesion["paso"] = paso_actual

                if paso_actual >= len(preguntas):
                    await self._finalizar_cuestionario_identificacion(update, usuario_id)
                    return

                await self._responder_telegram(
                    update,
                    "✅ <b>Veredicto preliminar confirmado y precargado.</b>\n\n"
                    + html.escape(preguntas[paso_actual][1])
                    + "\n\nPuedes escribir <b>saltar</b>, <b>no sé</b> o <b>cancelar</b>.",
                    parse_mode=ParseMode.HTML
                )
                return

            if normalizado in {"continuar", "seguir", "preguntas", "continuar preguntas"}:
                if paso_actual < len(preguntas) and preguntas[paso_actual][0] in {"descripcion", "referencia"}:
                    paso_actual += 1
                    sesion["paso"] = paso_actual

                if paso_actual >= len(preguntas):
                    await self._finalizar_cuestionario_identificacion(update, usuario_id)
                    return

                await self._responder_telegram(
                    update,
                    "👍 Seguimos con el cuestionario.\n\n"
                    + html.escape(preguntas[paso_actual][1])
                    + "\n\nPuedes escribir <b>saltar</b>, <b>no sé</b> o <b>cancelar</b>.",
                    parse_mode=ParseMode.HTML
                )
                return

            # Cualquier otro texto se guarda como corrección del usuario al veredicto visual
            sesion.setdefault("respuestas_adicionales", []).append(
                f"Corrección al análisis visual: {mensaje[:4000]}"
            )
            sesion["evidencias_visuales"].append(
                f"[CORRECCIÓN DEL USUARIO AL VEREDICTO VISUAL]: {mensaje[:4000]}"
            )
            if paso_actual < len(preguntas) and preguntas[paso_actual][0] == "descripcion":
                sesion["respuestas"]["descripcion"] = mensaje[:4000]
                paso_actual += 1
                sesion["paso"] = paso_actual

            if paso_actual >= len(preguntas):
                await self._finalizar_cuestionario_identificacion(update, usuario_id)
                return

            await self._responder_telegram(
                update,
                "📝 <b>Corrección guardada.</b> La tendré en cuenta para el veredicto final.\n\n"
                + html.escape(preguntas[paso_actual][1])
                + "\n\nPuedes escribir <b>saltar</b>, <b>no sé</b> o <b>cancelar</b>.",
                parse_mode=ParseMode.HTML
            )
            return

        # Reintento explícito cuando Gemini se encuentra saturado o limitado.
        if sesion.get("esperando_reintento_veredicto"):
            if normalizado in {"si", "sí", "claro", "reintentar", "intentar de nuevo"}:
                sesion["esperando_reintento_veredicto"] = False
                await self._responder_telegram(
                    update,
                    "De acuerdo. Reintentaré el veredicto utilizando las evidencias conservadas."
                )
                await self._finalizar_cuestionario_identificacion(update, usuario_id)
                return
            if normalizado in {"no", "ahora no", "después", "despues", "cancelar"}:
                self.esperando_identificacion.discard(usuario_id)
                self.sesiones_identificacion.pop(usuario_id, None)
                await self._responder_telegram(
                    update,
                    "Entendido. No volveré a consultar Gemini por ahora. "
                    "Los archivos y evidencias recibidos permanecen guardados. "
                    "Puedes iniciar otra revisión cuando quieras."
                )
                return
            await self._responder_telegram(
                update,
                "¿Deseas que vuelva a intentar el veredicto técnico? Responde <b>sí</b> o <b>no</b>.",
                parse_mode=ParseMode.HTML
            )
            return

        # --------------------------------------------------
        # 3. OBTENER PREGUNTA ACTUAL
        # --------------------------------------------------

        preguntas = self._preguntas_identificacion()
        paso = sesion.get("paso", 0)

        if not isinstance(paso, int) or isinstance(paso, bool):
            paso = 0

        if not preguntas or paso < 0 or paso >= len(preguntas):
            await self._finalizar_cuestionario_identificacion(
                update,
                usuario_id
            )
            return

        campo, pregunta_actual = preguntas[paso]

        # --------------------------------------------------
        # 4. RECONOCER RESPUESTAS QUE PERMITEN AVANZAR
        # --------------------------------------------------

        respuestas_desconocidas = {
            "saltar",
            "no se",
            "no tengo",
            "desconozco",
            "no lo se",
            "no tengo esa informacion",
            "no cuento con ese dato"
        }

        comandos_avance = {
            "siguiente",
            "siguiente pregunta",
            "continua",
            "continuar",
            "pasar a la siguiente"
        }

        respuesta_desconocida = normalizado in respuestas_desconocidas
        solicitar_avance = normalizado in comandos_avance

        if respuesta_desconocida or solicitar_avance:
            sesion["respuestas"][campo] = ""

        else:

            # --------------------------------------------------
            # 5. VALIDAR RESPUESTA TÉCNICA
            # --------------------------------------------------

            try:
                es_valida, motivo = await asyncio.to_thread(
                    self._validar_entrada_sensor_ia,
                    campo=campo,
                    pregunta_contexto=pregunta_actual,
                    respuesta_usuario=mensaje
                )

            except Exception:
                self.logger.exception(
                    "Error validando una respuesta del cuestionario."
                )

                await self._responder_telegram(
                    update,
                    "No pude validar esta respuesta en este momento. "
                    "Inténtalo nuevamente o escribe <b>saltar</b> "
                    "si desconoces el dato.",
                    parse_mode=ParseMode.HTML
                )
                return

            if not es_valida:
                motivo_seguro = html.escape(
                    str(motivo or "La respuesta no parece coherente con la pregunta.")
                )

                pregunta_segura = html.escape(
                    str(pregunta_actual)
                )

                await self._responder_telegram(
                    update,
                    "⚠️ <b>Respuesta no válida:</b>\n"
                    + motivo_seguro
                    + "\n\nPor favor, intenta responder nuevamente "
                    "con información relacionada con el sensor.\n"
                    "También puedes escribir <b>saltar</b> o <b>no sé</b>.\n\n"
                    + pregunta_segura,
                    parse_mode=ParseMode.HTML
                )
                return

            sesion["respuestas"][campo] = mensaje[:4000]

        # --------------------------------------------------
        # 6. DETECTAR Y PROCESAR ENLACES DE DATASHEETS
        # --------------------------------------------------

        urls = re.findall(
            r"https?://[^\s<>]+",
            mensaje
        )

        if urls:

            urls = [
                url.rstrip(".,;:!?)\u005d}")
                for url in urls
            ]

            urls = list(dict.fromkeys(urls))[:5]

            sesion["respuestas"]["enlaces_datasheet"] = urls

            referencia = (
                sesion["respuestas"].get("referencia")
                or "datasheet_sin_referencia"
            )

            if self.datasheet_manager is not None:

                for url in urls[:2]:

                    try:
                        await self._responder_telegram(
                            update,
                            "⏳ Estoy intentando descargar y revisar "
                            "el datasheet. Esta operación puede tardar un momento."
                        )

                        resultado = await asyncio.to_thread(
                            self.datasheet_manager.descargar_datasheet,
                            referencia,
                            url
                        )

                        sesion["respuestas"].setdefault(
                            "datasheets_descargados",
                            []
                        ).append(str(resultado))

                        try:
                            texto = await asyncio.to_thread(
                                self.datasheet_manager.extraer_texto,
                                referencia
                            )

                            if texto and str(texto).strip():
                                sesion["evidencias_documentales"].append(
                                    str(texto)[:30000]
                                )

                        except Exception:
                            self.logger.exception(
                                "No se pudo extraer el datasheet descargado."
                            )

                    except Exception:
                        self.logger.exception(
                            "No se pudo descargar el datasheet desde el enlace."
                        )

                        await self._responder_telegram(
                            update,
                            "⚠️ No pude descargar ese enlace. "
                            "Puedes continuar con el cuestionario o adjuntar "
                            "directamente el PDF."
                        )

        # --------------------------------------------------
        # 7. AVANZAR EL CUESTIONARIO
        # --------------------------------------------------

        sesion["paso"] = paso + 1

        if sesion["paso"] >= len(preguntas):

            await self._finalizar_cuestionario_identificacion(
                update,
                usuario_id
            )
            return

        # --------------------------------------------------
        # 8. MOSTRAR SIGUIENTE PREGUNTA
        # --------------------------------------------------

        siguiente = preguntas[sesion["paso"]][1]

        await self._responder_telegram(
            update,
            html.escape(str(siguiente))
            + "\n\nPuedes escribir <b>saltar</b>, "
            "<b>no sé</b> o <b>cancelar</b>.",
            parse_mode=ParseMode.HTML
        )

    async def procesar_adjunto(self, update: Update, context: ContextTypes.DEFAULT_TYPE):

        if update.message is None or update.effective_user is None:
            return

        usuario_id = str(update.effective_user.id)

        async with self._obtener_lock_usuario(usuario_id):
            try:
                self._registrar_usuario(update.effective_user)

                if not self._tiene_permiso(usuario_id):
                    await self._responder_telegram(
                        update,
                        "No tienes permiso para utilizar este servicio."
                    )
                    return

                with self.lock:
                    flujo_confirmacion = self.flujos_confirmacion_sensor.get(usuario_id)

                sesion = self.sesiones_identificacion.get(usuario_id)
                en_cuestionario = (
                    usuario_id in self.esperando_identificacion
                    and isinstance(sesion, dict)
                )
                en_confirmacion = isinstance(flujo_confirmacion, dict)

                if not en_cuestionario and not en_confirmacion:
                    await self._responder_telegram(
                        update,
                        "Recibí el archivo, pero primero inicia la opción 1 "
                        "o responde a una detección de sensor para asociarlo."
                    )
                    return

                mensaje = update.message
                es_foto = bool(mensaje.photo)

                if es_foto:
                    archivo_telegram = await context.bot.get_file(
                        mensaje.photo[-1].file_id
                    )
                    mime = "image/jpeg"
                    extension = ".jpg"
                    nombre_original = "fotografia_sensor.jpg"
                    tamano = getattr(archivo_telegram, "file_size", None)
                elif mensaje.document:
                    documento = mensaje.document
                    nombre_original = documento.file_name or "datasheet.pdf"
                    mime = (documento.mime_type or "").lower()
                    extension = Path(nombre_original).suffix.lower()

                    if mime != "application/pdf" and extension != ".pdf":
                        await self._responder_telegram(
                            update,
                            "Por ahora puedo recibir fotografías y documentos PDF."
                        )
                        return

                    if documento.file_size and documento.file_size > self.limite_adjunto_bytes:
                        await self._responder_telegram(
                            update,
                            "El archivo supera el tamaño máximo permitido."
                        )
                        return

                    archivo_telegram = await context.bot.get_file(documento.file_id)
                    tamano = getattr(archivo_telegram, "file_size", None)
                else:
                    return

                if tamano and tamano > self.limite_adjunto_bytes:
                    await self._responder_telegram(
                        update,
                        "El archivo supera el tamaño máximo permitido."
                    )
                    return

                nombre_guardado = f"{usuario_id}_{uuid.uuid4().hex}{extension}"
                ruta = self.directorio_evidencias / nombre_guardado
                await archivo_telegram.download_to_drive(custom_path=str(ruta))

                if not ruta.is_file() or ruta.stat().st_size <= 0:
                    raise RuntimeError("El archivo recibido está vacío.")
                if ruta.stat().st_size > self.limite_adjunto_bytes:
                    ruta.unlink(missing_ok=True)
                    raise ValueError("El archivo supera el tamaño máximo permitido.")

                evidencia = {
                    "tipo": "imagen" if es_foto else "datasheet_pdf",
                    "nombre_original": nombre_original[:200],
                    "ruta": str(ruta),
                    "mime_type": mime,
                    "fecha": datetime.now(timezone.utc).isoformat()
                }

                if en_confirmacion:
                    with self.lock:
                        flujo_confirmacion.setdefault("adjuntos", []).append(evidencia)
                        flujo_confirmacion["datasheet_ruta"] = str(ruta)

                    if es_foto:
                        await self._analizar_fotografia_sensor(
                            update, flujo_confirmacion, ruta, mime
                        )
                    else:
                        texto_pdf = await asyncio.to_thread(
                            self._extraer_texto_pdf, ruta
                        )
                        with self.lock:
                            previo_txt = flujo_confirmacion.get("texto_datasheet", "")
                            flujo_confirmacion["texto_datasheet"] = (
                                f"{previo_txt}\n[PDF: {nombre_original}]\n{texto_pdf}"
                            ).strip()[:30000]
                            referencia_actual = (
                                flujo_confirmacion.get("datos_nuevo", {}).get("referencia", "")
                            )

                        ds_mod = self._obtener_datasheet_manager()
                        if (
                            ds_mod is not None
                            and referencia_actual
                            and hasattr(ds_mod, "registrar_archivo_datasheet")
                        ):
                            try:
                                await asyncio.to_thread(
                                    ds_mod.registrar_archivo_datasheet,
                                    referencia_actual,
                                    str(ruta)
                                )
                            except Exception:
                                self.logger.exception(
                                    "No se pudo registrar PDF en DatasheetManager."
                                )

                        if texto_pdf.strip():
                            if referencia_actual:
                                with self.lock:
                                    flujo_confirmacion["etapa"] = "esperando_info_conversion"
                                    flujo_confirmacion["desde_pdf"] = True
                                await self._procesar_flujo_confirmacion_sensor(
                                    update,
                                    usuario_id,
                                    f"Datasheet PDF adjuntado: {nombre_original}"
                                )
                            else:
                                with self.lock:
                                    flujo_confirmacion["etapa"] = "esperando_nombre_registrado"
                                await self._responder_telegram(
                                    update,
                                    "📄 Datasheet PDF recibido y procesado. Ahora indícame la "
                                    "<b>referencia o nombre</b> del sensor para vincularlo.",
                                    parse_mode=ParseMode.HTML
                                )
                        else:
                            await self._responder_telegram(
                                update,
                                "📄 PDF recibido, pero no contiene texto extraíble (parece escaneado). "
                                "Envía fotografías de las páginas de especificaciones o indica los datos.",
                                parse_mode=ParseMode.HTML
                            )
                    return

                sesion["adjuntos"].append(evidencia)

                if es_foto:
                    await self._analizar_fotografia_sensor(
                        update, sesion, ruta, mime
                    )
                else:
                    texto_pdf = await asyncio.to_thread(
                        self._extraer_texto_pdf, ruta
                    )
                    evidencia["texto_extraido"] = texto_pdf[:30000]
                    if texto_pdf.strip():
                        sesion["evidencias_documentales"].append(
                            texto_pdf[:30000]
                        )
                        await self._responder_telegram(
                            update,
                            "📄 PDF recibido y almacenado. Extraje texto del "
                            "documento y lo incluiré en el análisis y conversión."
                        )
                    else:
                        await self._responder_telegram(
                            update,
                            "📄 PDF recibido, pero no pude extraer texto. "
                            "Puede ser escaneado; envía fotografías de las "
                            "páginas relevantes."
                        )

            except Exception:
                self.logger.exception("Error procesando adjunto de sensor.")
                await self._responder_telegram(
                    update,
                    "No pude procesar el archivo. Comprueba que sea una "
                    "fotografía o un PDF válido e inténtalo nuevamente."
                )

    def _extraer_texto_pdf(self, ruta):

        try:
            from pypdf import PdfReader

            lector = PdfReader(str(ruta))
            bloques = []
            total = 0

            for numero, pagina in enumerate(lector.pages[:100], start=1):
                texto = pagina.extract_text() or ""
                if texto.strip():
                    bloque = f"\n[PÁGINA {numero}]\n{texto}"
                    total += len(bloque)
                    if total > 30000:
                        break
                    bloques.append(bloque)

            return "\n".join(bloques)

        except Exception:
            self.logger.exception("No se pudo extraer texto del PDF.")
            return ""

    async def _analizar_fotografia_sensor(self, update, sesion, ruta, mime_type):

        if (
            genai_types is None
            or not callable(
                getattr(self.ai_manager, "generar_contenido", None)
            )
        ):
            await self._responder_telegram(
                update,
                "📷 Fotografía recibida y guardada. No está disponible el "
                "análisis visual automático en esta instalación. Puedes "
                "describir las etiquetas o escribir la referencia."
            )
            return

        try:
            datos = await asyncio.to_thread(Path(ruta).read_bytes)

            fotos_previas = [
                f for f in (sesion.get("fotos_candidatas") or [])
                if isinstance(f, dict)
            ]
            foto_anterior = fotos_previas[-1] if fotos_previas else None
            obs_acumuladas_previas = [
                str(o).strip()
                for o in (sesion.get("observaciones_fotos_sensor") or [])
                if str(o).strip()
            ]

            bloque_contexto_previo = ""
            if isinstance(foto_anterior, dict):
                mod_prev = str(foto_anterior.get("modelo_probable") or "Desconocido")
                mag_prev = str(foto_anterior.get("magnitud_fisica") or "No determinada")
                obs_prev_txt = "; ".join(obs_acumuladas_previas[-8:]) or "Sin observaciones previas"
                bloque_contexto_previo = (
                    "\nCONTEXTO DE FOTOGRAFÍA PREVIA EN ESTA SESIÓN:\n"
                    f"- Modelo anterior probable: {mod_prev}\n"
                    f"- Magnitud anterior: {mag_prev}\n"
                    f"- Observaciones acumuladas previas: {obs_prev_txt}\n"
                    "Evalúa primero si esta nueva imagen muestra EL MISMO módulo físico desde otro ángulo/zoom "
                    "o si se trata de UN MÓDULO/SENSOR DISTINTO, y refleja eso en 'mismo_sensor_que_anterior'.\n"
                )

            prompt = (
                "Eres un ingeniero de instrumentación electrónica. Analiza esta fotografía "
                "de un módulo electrónico, sensor o datasheet para el sistema Mayrin.\n"
                "CONTEXTO DEL HARDWARE DE MAYRIN:\n"
                "- Lee señales de entrada en el pin GPIO32 (ADC1 a 3.3 V con resistencia pulldown de 47 kΩ).\n"
                "- SOLO sirven SENSORES DE ENTRADA que midan una magnitud física (preferiblemente salida analógica "
                "continua AO o S, o detección discreta interpretable).\n"
                "- NO sirven actuadores ni emisores (ej. KY-008 láser, KY-009/KY-011 LED, buzzers, relés).\n"
                + bloque_contexto_previo +
                "REGLAS DE ANÁLISIS:\n"
                "1. Separa estrictamente los hechos visibles del veredicto preliminar.\n"
                "2. En módulos tipo kit (PCB con LM393 SOIC-8, potenciómetro W 104 y pines AO/G/+/DO): verifica si "
                "el elemento sensor tiene 3 terminales planos tipo TO-92 (ej. Hall 49E -> KY-024) o 2 terminales "
                "(ej. fotodiodo IR/flama KY-026, reed KY-025, termistor KY-028), o si es un emisor/actuador.\n"
                "3. Evalúa 'claridad_visual_pct' (0 a 100): qué tan nítida, bien iluminada, enfocada y evidente "
                "es esta fotografía para usarla como imagen principal de ficha técnica.\n"
                "4. Evalúa 'necesita_mas_fotos' (true/false): marca true SOLO si falta ver algún ángulo, matrícula "
                "de integrado, pines o elemento sensor clave para identificarlo con certeza; si ya es suficientemente "
                "claro (sola o combinada con los ángulos previos), marca false.\n"
                "5. Responde ÚNICAMENTE con un JSON válido (sin markdown ni bloques de código):\n"
                "{\n"
                '  "mismo_sensor_que_anterior": true,\n'
                '  "es_foto_sensor_fisico": true,\n'
                '  "claridad_visual_pct": 0,\n'
                '  "necesita_mas_fotos": false,\n'
                '  "detalle_foto_requerida": "Qué ángulo o componente enfocar si necesita_mas_fotos es true, o vacío si es false",\n'
                '  "observaciones_clave": ["observación breve 1", "observación breve 2"],\n'
                '  "veredicto_preliminar": {\n'
                '    "modelo_probable": "Nombre del módulo o Desconocido",\n'
                '    "categoria_componente": "sensor_entrada | actuador_o_emisor | componente_pasivo | desconocido",\n'
                '    "compatible_con_mayrin": "si | parcial | no | desconocido",\n'
                '    "motivo_compatibilidad": "Por qué sirve o no sirve para el canal GPIO32 de Mayrin",\n'
                '    "seguridad_pct": 0,\n'
                '    "alternativas": ["alternativa 1"],\n'
                '    "magnitud_fisica": "ej. Campo magnético (T / mT / G) o Ninguna (actuador/emisor)",\n'
                '    "pines_salida": "ej. AO (señal analógica), DO (digital), + (VCC), G (GND)",\n'
                '    "tipo_formula": "lineal | polinomica | exponencial | logaritmica | steinhart_hart | por_tramos | no_aplica",\n'
                '    "ecuacion_sugerida": "ej. B = (V_out - V_0) / S o No aplica",\n'
                '    "por_confirmar": "qué dato falta validar"\n'
                "  }\n"
                "}"
            )

            contenidos = [
                prompt,
                genai_types.Part.from_bytes(
                    data=datos,
                    mime_type=mime_type
                )
            ]

            respuesta = await asyncio.to_thread(
                self.ai_manager.generar_contenido,
                contenidos=contenidos,
                temperatura=0.1,
                respuesta_json=True
            )
            crudo = (getattr(respuesta, "text", "") or "").strip()
            crudo = re.sub(
                r"^```(?:json)?\s*|\s*```$",
                "",
                crudo,
                flags=re.IGNORECASE
            ).strip()

            if not crudo:
                await self._responder_telegram(
                    update,
                    "Recibí la fotografía, pero no obtuve observaciones útiles."
                )
                return

            try:
                analisis = json.loads(crudo)
            except json.JSONDecodeError:
                analisis = None

            if not isinstance(analisis, dict):
                sesion.setdefault("evidencias_visuales", []).append(crudo[:8000])
                await self._enviar_texto(
                    update,
                    "📷 Fotografía analizada y guardada en esta sesión (la usaré para el veredicto final).\n\n"
                    + crudo[:3000]
                )
                return

            observaciones = [
                str(o).strip()
                for o in (analisis.get("observaciones_clave") or [])
                if str(o).strip()
            ]
            vp = analisis.get("veredicto_preliminar") or {}
            if not isinstance(vp, dict):
                vp = {}

            modelo_prob = str(vp.get("modelo_probable") or "Desconocido").strip()
            magnitud = str(vp.get("magnitud_fisica") or "No determinada").strip()

            # Determinar si es otro ángulo del mismo sensor o un sensor completamente distinto
            es_mismo_sensor = True
            aviso_cambio_sensor = False
            if isinstance(foto_anterior, dict):
                flag_ia = analisis.get("mismo_sensor_que_anterior")
                if isinstance(flag_ia, bool):
                    es_mismo_sensor = flag_ia

                prev_norm = self._normalizar(str(foto_anterior.get("modelo_probable") or ""))
                new_norm = self._normalizar(modelo_prob)
                invalidos = {"", "desconocido", "no determinado", "nodeterminado", "sin nombre"}
                if prev_norm not in invalidos and new_norm not in invalidos:
                    if prev_norm not in new_norm and new_norm not in prev_norm:
                        es_mismo_sensor = False

                if not es_mismo_sensor:
                    sesion["evidencias_visuales"] = []
                    sesion["fotos_candidatas"] = []
                    sesion["observaciones_fotos_sensor"] = []
                    if sesion.pop("_autofill_foto", False) and isinstance(sesion.get("respuestas"), dict):
                        sesion["respuestas"].pop("referencia", None)
                        sesion["respuestas"].pop("magnitud", None)
                        if str(sesion["respuestas"].get("descripcion") or "").startswith("Confirmado desde foto:"):
                            sesion["respuestas"].pop("descripcion", None)
                    aviso_cambio_sensor = True

            categoria = str(vp.get("categoria_componente") or "desconocido").strip().lower()
            compatible = str(vp.get("compatible_con_mayrin") or "desconocido").strip().lower()
            motivo_comp = str(vp.get("motivo_compatibilidad") or "").strip()

            try:
                seguridad = max(0, min(100, int(round(float(vp.get("seguridad_pct", 0))))))
            except (TypeError, ValueError):
                seguridad = 0

            try:
                claridad = max(0, min(100, int(round(float(analisis.get("claridad_visual_pct", seguridad))))))
            except (TypeError, ValueError):
                claridad = seguridad

            es_sensor_fisico = bool(
                analisis.get("es_foto_sensor_fisico", vp.get("es_foto_sensor_fisico", True))
            )
            necesita_mas_fotos = bool(analisis.get("necesita_mas_fotos", False))
            detalle_foto_req = str(analisis.get("detalle_foto_requerida") or "").strip()

            pines = str(vp.get("pines_salida") or "No determinados")
            tipo_formula = str(vp.get("tipo_formula") or "Por definir")
            ecuacion = str(vp.get("ecuacion_sugerida") or "Por confirmar con datasheet")
            por_confirmar = str(vp.get("por_confirmar") or "Confirmación del usuario y datasheet")
            alternativas = [
                str(a).strip() for a in (vp.get("alternativas") or []) if str(a).strip()
            ]

            resumen_guardado = json.dumps(analisis, ensure_ascii=False)
            sesion.setdefault("evidencias_visuales", []).append(resumen_guardado[:8000])
            sesion.setdefault("observaciones_fotos_sensor", []).extend(observaciones[:8])
            sesion["veredicto_preliminar_foto"] = copy.deepcopy(vp)

            try:
                ruta_guardar = str(Path(ruta).resolve().relative_to(Path.cwd().resolve())).replace("\\", "/")
            except ValueError:
                ruta_guardar = f"evidencias_sensores/{Path(ruta).name}"

            sesion.setdefault("fotos_candidatas", []).append({
                "ruta": ruta_guardar,
                "modelo_probable": modelo_prob,
                "magnitud_fisica": magnitud,
                "seguridad_pct": seguridad,
                "claridad_visual_pct": claridad,
                "es_foto_sensor_fisico": es_sensor_fisico,
                "confirmada_por_usuario": False,
                "observaciones": observaciones[:8],
            })
            total_angulos = len(sesion["fotos_candidatas"])

            similares = await asyncio.to_thread(
                self._buscar_sensores_similares_registrados,
                modelo=modelo_prob,
                magnitud=magnitud,
                observaciones=sesion.get("observaciones_fotos_sensor") or observaciones
            )

            lineas = []
            if aviso_cambio_sensor:
                lineas.append(
                    "🔄 <b>Nuevo sensor detectado:</b> Este módulo es distinto al anterior, "
                    "así que descarté las fotos previas y me quedo con este sensor.\n"
                )
            elif total_angulos > 1:
                lineas.append(
                    f"📷 <b>Fotografía analizada (Ángulo #{total_angulos} acumulado del mismo sensor).</b>"
                )
                lineas.append(
                    "<i>Combinaré todos los ángulos de este sensor para el veredicto final.</i>\n"
                )
            else:
                lineas.append("📷 <b>Fotografía analizada y guardada en esta sesión.</b>")
                lineas.append("<i>Usaré esta deducción como evidencia para el veredicto final.</i>\n")

            if observaciones:
                lineas.append("<b>Observaciones clave:</b>")
                for obs in observaciones[:8]:
                    lineas.append(f"• {html.escape(obs)}")
                lineas.append("")

            etiqueta_cat = {
                "sensor_entrada": "Sensor de entrada",
                "actuador_o_emisor": "Actuador / emisor (NO es sensor)",
                "componente_pasivo": "Componente pasivo / auxiliar",
                "desconocido": "Por confirmar",
            }.get(categoria, categoria)
            etiqueta_comp = {
                "si": "✅ Compatible con Mayrin",
                "parcial": "⚠️ Compatibilidad parcial / limitada",
                "no": "❌ NO compatible con Mayrin",
                "desconocido": "❓ Por determinar",
            }.get(compatible, compatible)

            lineas.append(
                f"🎯 <b>Veredicto preliminar (Seguridad: {seguridad}% | Claridad de foto: {claridad}%):</b>"
            )
            lineas.append(f"• <b>Tipo de módulo:</b> {html.escape(etiqueta_cat)}")
            lineas.append(f"• <b>Compatibilidad con Mayrin:</b> {html.escape(etiqueta_comp)}")
            if motivo_comp:
                lineas.append(f"• <b>Dictamen:</b> {html.escape(motivo_comp)}")
            lineas.append(f"• <b>Módulo probable:</b> {html.escape(modelo_prob)}")
            if alternativas:
                lineas.append(
                    f"• <b>Alternativas posibles:</b> {html.escape(', '.join(alternativas[:3]))}"
                )
            lineas.append(f"• <b>Magnitud probable:</b> {html.escape(magnitud)}")
            lineas.append(f"• <b>Pines esperados:</b> {html.escape(pines)}")
            lineas.append(
                f"• <b>Fórmula sugerida:</b> {html.escape(tipo_formula)} "
                f"(<code>{html.escape(ecuacion)}</code>)"
            )
            lineas.append(f"• <b>Falta confirmar:</b> {html.escape(por_confirmar)}")

            if similares:
                lineas.append("\n🗂️ <b>Posible sensor ya registrado en memoria:</b>")
                for sim in similares[:3]:
                    ref_s = html.escape(str(sim.get("referencia") or "Sensor"))
                    sid_s = str(sim.get("sensor_id") or "").strip()
                    pin_s = str(sim.get("pin") or "").strip()
                    prob_s = int(sim.get("probabilidad_pct") or 0)
                    extra_s = []
                    if sid_s:
                        extra_s.append(f"Unidad: <code>{html.escape(sid_s)}</code>")
                    if pin_s:
                        extra_s.append(f"Pin: <code>{html.escape(pin_s)}</code>")
                    extra_s.append(f"Coincidencia: {prob_s}%")
                    lineas.append(f"• <b>{ref_s}</b> ({' | '.join(extra_s)})")
                lineas.append(
                    "<i>Si corresponde al mismo sensor físico ya registrado, puedes consultarlo en la "
                    "<b>Opción 2</b> o escribir <b>cancelar</b>; si es una unidad nueva, continúa normalmente.</i>"
                )

            if necesita_mas_fotos:
                guia_foto = detalle_foto_req or "un acercamiento más nítido de la matrícula del chip y los pines"
                lineas.append(
                    f"\n📸 <b>Necesito otra fotografía:</b> {html.escape(guia_foto)}"
                )
                lineas.append(
                    "<i>Envía esa nueva foto para acumularla a este sensor, o responde abajo si deseas continuar así.</i>"
                )
            else:
                lineas.append(
                    "\n✅ <b>Evidencia visual suficiente:</b> No necesito más fotos de otros ángulos; "
                    "ya puedes escribir <b>confirmar</b> para seguir con el registro."
                )

            if "paso" in sesion:
                sesion["esperando_revision_veredicto_foto"] = True
                preguntas = self._preguntas_identificacion()
                paso_actual = sesion.get("paso", 0)
                pregunta_siguiente = (
                    preguntas[paso_actual][1]
                    if isinstance(paso_actual, int) and 0 <= paso_actual < len(preguntas)
                    else ""
                )
                lineas.append("\n<b>¿Qué deseas hacer ahora?</b>")
                lineas.append("• Escribe <b>confirmar</b> si el veredicto es correcto (precargo los datos y seguimos).")
                lineas.append("• Si algo está mal, <b>dime qué corregir</b> (ej. <i>\"es un KY-024 magnético de 3 pines\"</i>).")
                lineas.append("• Envía <b>otra foto</b> del mismo sensor si quieres agregar otro ángulo.")
                lineas.append("• O escribe <b>continuar</b> para seguir con las preguntas.")
                if pregunta_siguiente:
                    lineas.append(f"\n📌 <b>Pregunta actual:</b>\n{html.escape(pregunta_siguiente)}")

            await self._enviar_html(update, "\n".join(lineas))

        except Exception:
            self.logger.exception("Error analizando fotografía con Gemini.")
            await self._responder_telegram(
                update,
                "📷 La fotografía quedó guardada, pero no pude analizarla "
                "automáticamente. Puedes continuar describiendo el sensor."
            )


    async def _finalizar_cuestionario_identificacion(self, update, usuario_id):

        sesion = self.sesiones_identificacion.get(usuario_id)
        if not isinstance(sesion, dict):
            self.esperando_identificacion.discard(usuario_id)
            return

        respuestas = copy.deepcopy(sesion.get("respuestas", {}))
        evidencias_doc = copy.deepcopy(sesion.get("evidencias_documentales", []))
        evidencias_vis = copy.deepcopy(sesion.get("evidencias_visuales", []))

        campos_sustantivos = [
            respuestas.get("magnitud", ""),
            respuestas.get("descripcion", ""),
            respuestas.get("referencia", ""),
            respuestas.get("tipo_senal", ""),
            respuestas.get("pines", ""),
            respuestas.get("lecturas", "")
        ]
        tiene_datos_reales = (
            any(str(c).strip() for c in campos_sustantivos)
            or bool(evidencias_doc)
            or bool(evidencias_vis)
        )

        if not tiene_datos_reales:
            self.esperando_identificacion.discard(usuario_id)
            self.sesiones_identificacion.pop(usuario_id, None)
            await self._responder_telegram(
                update,
                "⚠️ No proporcionaste ningún dato técnico, fotografía ni datasheet "
                "válido para identificar un sensor. No se registró ninguna ficha en memoria."
            )
            return

        evidencias = {
            "origen": "cuestionario_telegram",
            "respuestas_usuario": respuestas,
            "respuestas_adicionales": copy.deepcopy(
                sesion.get("respuestas_adicionales", [])
            ),
            "evidencias_visuales": evidencias_vis,
            "evidencias_documentales": evidencias_doc,
            "adjuntos": [
                {
                    "tipo": item.get("tipo"),
                    "nombre_original": item.get("nombre_original"),
                    "ruta": item.get("ruta")
                }
                for item in sesion.get("adjuntos", [])
            ],
            "nota_metodologica": (
                "Separar declaraciones, observaciones visuales, texto del "
                "datasheet e hipótesis. No confirmar un modelo ni una "
                "calibración sin evidencia técnica verificable. Los rangos, "
                "sensibilidad, offset y ecuación deben proceder del datasheet "
                "o de una calibración experimental."
            )
        }

        datos_sensor = {
            "tipo": respuestas.get("magnitud") or "Desconocido",
            "referencia_declarada": respuestas.get("referencia", ""),
            "sensor_conectado": respuestas.get("sensor_conectado", ""),
            "descripcion": respuestas.get("descripcion", ""),
            "tipo_senal_declarado": respuestas.get("tipo_senal", ""),
            "pines_declarados": respuestas.get("pines", ""),
            "cantidad_pines": respuestas.get("cantidad_pines", ""),
            "lecturas_declaradas": respuestas.get("lecturas", ""),
            "informacion_adicional": copy.deepcopy(
                sesion.get("respuestas_adicionales", [])
            ),
            "origen": "cuestionario_manual"
        }

        referencia = self._normalizar(respuestas.get("referencia", ""))
        if referencia:
            for clave, ficha_previa in self._obtener_fichas().items():
                if not isinstance(ficha_previa, dict):
                    continue
                referencias = {
                    self._normalizar(ficha_previa.get("referencia", "")),
                    self._normalizar(ficha_previa.get("nombre", ""))
                }
                if referencia in referencias:
                    datos_sensor["ficha_previa"] = ficha_previa
                    break

        await self._responder_telegram(
            update,
            "🔬 Ya tengo las respuestas y evidencias. Estoy preparando "
            "el veredicto técnico y verificando la función de conversión..."
        )

        conservar_sesion = False

        try:
            analizador = getattr(
                self.ai_manager,
                "_analizar_sensor_estructurado",
                None
            )
            if not callable(analizador):
                raise RuntimeError(
                    "AIManager no dispone de _analizar_sensor_estructurado()."
                )

            identificacion = await asyncio.to_thread(
                analizador,
                datos_sensor,
                evidencias
            )
            if not isinstance(identificacion, dict):
                raise RuntimeError("El análisis no devolvió una estructura válida.")

            estado_identificacion = self._normalizar(
                identificacion.get("estado") or "desconocido"
            )
            datos_faltantes = identificacion.get("datos_faltantes", [])
            if not isinstance(datos_faltantes, list):
                datos_faltantes = []
            datos_faltantes = [
                str(item).strip()
                for item in datos_faltantes
                if str(item).strip()
            ][:6]

            rondas_evidencia = int(sesion.get("rondas_evidencia", 0) or 0)
            if estado_identificacion == "desconocido":
                if not datos_faltantes:
                    datos_faltantes = [
                        "¿Qué referencia, código o inscripción aparece en el circuito impreso?",
                        "¿Puedes enviar una fotografía nítida de ambas caras del módulo y de sus pines?",
                        "¿Qué cambia en la salida cuando aplicas una condición de prueba conocida?"
                    ]

                if rondas_evidencia < 2:
                    sesion["rondas_evidencia"] = rondas_evidencia + 1
                    sesion["esperando_evidencias_adicionales"] = True
                    sesion["datos_faltantes_pendientes"] = datos_faltantes
                    conservar_sesion = True
                    self.esperando_identificacion.add(usuario_id)

                    lineas_faltantes = [
                        f"<b>{indice}.</b> {html.escape(pregunta)}"
                        for indice, pregunta in enumerate(datos_faltantes, 1)
                    ]
                    await self._responder_telegram(
                        update,
                        "⚠️ <b>La evidencia todavía no permite emitir una identificación técnica suficientemente sustentada.</b>\n\n"
                        "No voy a completar los datos por suposición. Necesito aclarar lo siguiente:\n\n"
                        + "\n".join(lineas_faltantes)
                        + "\n\nRespóndeme con la información que tengas. Si no conoces algún punto, puedes indicarlo. "
                        "Después volveré a analizar el conjunto de evidencias.",
                        parse_mode=ParseMode.HTML
                    )
                    return

                # Tras dos rondas adicionales, se entrega el resultado como
                # desconocido y no se crea una ficha con una identificación débil.
                formateador_parcial = getattr(
                    self.ai_manager, "_formatear_identificacion", None
                )
                resumen_parcial = (
                    formateador_parcial(identificacion)
                    if callable(formateador_parcial)
                    else "La identificación permanece como desconocida."
                )
                await self._enviar_texto(
                    update,
                    resumen_parcial
                    + "\n\nNo se creó una ficha de sensor porque la evidencia disponible sigue siendo insuficiente. "
                    "Los archivos y las respuestas se conservaron en la carpeta de evidencias."
                )
                return

            referencia_original = str(
                respuestas.get("referencia", "")
            ).strip()
            nombre = (
                identificacion.get("modelo")
                or referencia_original
                or identificacion.get("magnitud")
                or "Sensor sin identificar"
            )

            sensor_id_sesion = str(
                sesion.get("sensor_id_fisico") or ""
            ).strip()
            if self._identificacion_fisica_confirmada(sensor_id_sesion):
                sensor_id_fisico = sensor_id_sesion
            else:
                sensor_id_fisico = self._generar_sensor_id_fisico()

            if not sensor_id_fisico:
                raise RuntimeError(
                    "No se pudo generar un ID físico para la unidad identificada."
                )

            datos_sensor["id_fisico_asignado"] = sensor_id_fisico
            datos_sensor["id_candidato_mqtt"] = sesion.get(
                "id_candidato_mqtt"
            )
            datos_sensor["datos_conexion"] = copy.deepcopy(
                sesion.get("datos_conexion_candidato") or {}
            )

            identificador = self._obtener_identificador_sensores()
            if identificador is None:
                raise RuntimeError(
                    "IdentificadorSensores no está disponible."
                )

            # La respuesta de Gemini se conserva como hipótesis. No se marca
            # como confirmada hasta que el usuario responda explícitamente.
            await asyncio.to_thread(
                identificador.registrar_analisis,
                sensor_id_fisico,
                datos_sensor,
                json.dumps(
                    identificacion,
                    ensure_ascii=False,
                    indent=2,
                    default=str
                ),
                modelo=getattr(self.ai_manager, "modelo", None),
                evidencias=evidencias,
                origen="telegram_gemini"
            )

            formateador = getattr(
                self.ai_manager,
                "_formatear_identificacion",
                None
            )
            contenido = (
                formateador(identificacion)
                if callable(formateador)
                else json.dumps(identificacion, ensure_ascii=False, indent=2)
            )

            texto_doc_total = "\n".join(
                str(x) for x in evidencias_doc
            )
            evaluacion_conv = await asyncio.to_thread(
                self._extraer_modelo_conversion_ia,
                referencia=(
                    identificacion.get("referencia")
                    or referencia_original
                    or nombre
                ),
                fabricante=identificacion.get("fabricante", ""),
                magnitud=identificacion.get("magnitud", ""),
                texto_datasheet=texto_doc_total,
                perfil_tecnico=identificacion,
                respuestas_usuario=respuestas,
                evidencias_visuales=evidencias_vis
            )

            referencia_modelo = str(
                identificacion.get("referencia")
                or identificacion.get("modelo")
                or referencia_original
                or nombre
            ).strip()
            fabricante_modelo = str(
                identificacion.get("fabricante") or ""
            ).strip()
            magnitud_modelo = str(
                identificacion.get("magnitud") or ""
            ).strip()

            datos_candidato_mqtt = (
                sesion.get("datos_conexion_candidato")
                if isinstance(sesion.get("datos_conexion_candidato"), dict)
                else {}
            )
            dev_flujo, ch_flujo = self._resolver_canal_experimental(datos_candidato_mqtt)
            with self.lock:
                presencia_flujo = bool(
                    self.presencia_sensor_controlador
                    or datos_candidato_mqtt.get("presencia_fisica_detectada") is True
                    or datos_candidato_mqtt.get("sensor_presente") is True
                    or datos_candidato_mqtt.get("conectado") is True
                )
                datos_sensor_flujo = copy.deepcopy(datos_sensor)
                datos_sensor_flujo.update({
                    "device_id": dev_flujo,
                    "dispositivo_id": dev_flujo,
                    "channel_id": ch_flujo,
                    "canal_id": ch_flujo,
                    "datos_conexion": {
                        **copy.deepcopy(datos_candidato_mqtt),
                        "device_id": dev_flujo,
                        "channel_id": ch_flujo,
                        "canal_id": ch_flujo,
                        "sensor_presente": presencia_flujo,
                        "conectado": presencia_flujo,
                        "presencia_fisica_detectada": presencia_flujo
                    }
                })
                flujo_conv = {
                    "etapa": (
                        "esperando_info_conversion"
                        if self._identificacion_fisica_confirmada(sensor_id_fisico)
                        else "esperando_confirmacion_identidad"
                    ),
                    "sensor_id": sensor_id_fisico,
                    "device_id": dev_flujo,
                    "channel_id": ch_flujo,
                    "canal_id": ch_flujo,
                    "id_candidato": sesion.get("id_candidato_mqtt", ""),
                    "datos_sensor": datos_sensor_flujo,
                    "datos_nuevo": {
                        "referencia": referencia_modelo,
                        "fabricante": fabricante_modelo,
                        "tipo": magnitud_modelo
                    },
                    "identificacion_candidata": copy.deepcopy(identificacion),
                    "perfil_tecnico": copy.deepcopy(identificacion),
                    "texto_datasheet": texto_doc_total[:30000],
                    "evidencias": copy.deepcopy(evidencias),
                    "con_evidencia": bool(evidencias_doc or evidencias_vis),
                    "referencia_datasheet": (
                        (respuestas.get("enlaces_datasheet") or [None])[0]
                        if evidencias_doc
                        else None
                    ),
                    "evaluacion_conversion": copy.deepcopy(evaluacion_conv),
                    "adjuntos": copy.deepcopy(sesion.get("adjuntos", [])),
                    "creado": datetime.now(timezone.utc).isoformat()
                }
                self.flujos_confirmacion_sensor[usuario_id] = flujo_conv
                if isinstance(self.flujos_confirmacion_sensor.get(usuario_id), dict):
                    self.flujos_confirmacion_sensor[usuario_id]["fotos_candidatas"] = copy.deepcopy(sesion.get("fotos_candidatas") or [])

            await self._enviar_texto(update, contenido)

            if flujo_conv["etapa"] == "esperando_confirmacion_identidad":
                await self._enviar_dictamen_compatibilidad_final(update, identificacion, sesion)
                await self._responder_telegram(
                    update,
                    "🧾 <b>Propuesta de identificación</b>\n\n"
                    f"• Modelo propuesto: <b>{html.escape(referencia_modelo)}</b>\n"
                    f"• Fabricante: {html.escape(fabricante_modelo or 'No determinado')}\n"
                    f"• ID físico asignado: <code>{html.escape(sensor_id_fisico)}</code>\n\n"
                    "La identificación de Gemini sigue siendo una hipótesis. "
                    "No se activará el monitoreo hasta que confirmes que esta "
                    "descripción corresponde a la unidad física que tienes conectada.\n\n"
                    "¿Confirmas esta identificación? Responde <b>sí</b> o <b>no</b>.",
                    parse_mode=ParseMode.HTML
                )
            else:
                await self._completar_validacion_conversion_y_preguntar_tiempo_real(
                    update,
                    usuario_id,
                    flujo_conv,
                    evaluacion_conv
                )

        except Exception as exc:
            self.logger.exception("Error finalizando identificación de sensor.")
            tipo_error = self._clasificar_error_gemini(exc)

            if tipo_error in {"saturado", "cuota"}:
                sesion["esperando_reintento_veredicto"] = True
                conservar_sesion = True
                self.esperando_identificacion.add(usuario_id)
                detalle = (
                    "Gemini está temporalmente saturado o alcanzó un límite de solicitudes."
                    if tipo_error == "saturado"
                    else "Gemini alcanzó un límite de solicitudes o cuota disponible."
                )
                await self._responder_telegram(
                    update,
                    "⚠️ <b>No se pudo completar el veredicto técnico.</b>\n\n"
                    + detalle
                    + "\n\nLa información, respuestas y adjuntos se conservaron. "
                    "¿Deseas que vuelva a intentarlo? Responde <b>sí</b> o <b>no</b>.",
                    parse_mode=ParseMode.HTML
                )
            else:
                conservar_sesion = True
                self.esperando_identificacion.add(usuario_id)
                sesion["esperando_reintento_veredicto"] = True
                detalle_crudo = f"{type(exc).__name__}: {str(exc)[:700]}"
                detalle_crudo = re.sub(
                    r"(?i)(api[_-]?key|token|secret)\s*[:=]\s*[^\s,;]+",
                    r"\1=[dato oculto]",
                    detalle_crudo
                )
                detalle_crudo = re.sub(
                    r"\bAIza[0-9A-Za-z_-]{20,}\b",
                    "[clave de API oculta]",
                    detalle_crudo
                )
                detalle = html.escape(detalle_crudo)
                await self._responder_telegram(
                    update,
                    "⚠️ <b>No se pudo completar el veredicto técnico.</b>\n\n"
                    "La causa reportada fue:\n<code>"
                    + detalle
                    + "</code>\n\nLos archivos, respuestas y adjuntos se conservaron. "
                    "Puedes responder <b>reintentar</b> para ejecutar de nuevo el análisis "
                    "con las mismas evidencias, o <b>no</b> para dejarlo pendiente.",
                    parse_mode=ParseMode.HTML
                )

        finally:
            if conservar_sesion:
                self.esperando_identificacion.add(usuario_id)
            else:
                self.esperando_identificacion.discard(usuario_id)
                self.sesiones_identificacion.pop(usuario_id, None)

    async def _procesar_seleccion_identificacion(self, update, usuario_id, mensaje):

        await self._procesar_respuesta_cuestionario(
            update, usuario_id, mensaje
        )

    # --------------------------------------------------
    # PROCESAR REGISTRO MANUAL DE SENSOR (OPCIÓN 3)
    # --------------------------------------------------

    async def _procesar_registro_sensor(
        self,
        update,
        usuario_id,
        mensaje
    ):

        if self._normalizar(mensaje) == "cancelar":

            self.esperando_sensor.discard(usuario_id)

            await self._responder_telegram(
                update,
                "Registro cancelado. No se guardaron cambios."
            )

            return

        resultado = None
        try:

            correcto, resultado = await asyncio.to_thread(
                self._registrar_sensor,
                mensaje
            )

            if not correcto:
                await self._responder_telegram(
                    update,
                    "⚠️ " + resultado
                    + "\n\nVuelve a enviarme los datos reales con el formato indicado (o escribe <b>cancelar</b>).",
                    parse_mode=ParseMode.HTML
                )
                return

            identificador = self._obtener_identificador_sensores()
            if identificador is None:
                self._eliminar_ficha_registrada(resultado["sensor_id"])
                self.esperando_sensor.discard(usuario_id)
                await self._responder_telegram(
                    update,
                    "⚠️ No está disponible IdentificadorSensores. "
                    "No completé el registro físico."
                )
                return

            identificacion = {
                "referencia": resultado["referencia"],
                "fabricante": resultado.get("fabricante"),
                "magnitud": resultado["tipo"],
                "gpio": resultado["pin"],
                "unidad": resultado.get("unidad"),
                "configuracion_fisica": copy.deepcopy(
                    resultado.get("configuracion_fisica") or {}
                ),
                "origen": "registro_manual",
                "descripcion": resultado.get("descripcion", "")
            }
            await asyncio.to_thread(
                identificador.confirmar_identificacion,
                resultado["sensor_id"],
                identificacion,
                confirmado_por=str(usuario_id),
                con_evidencia=False
            )

            self.esperando_sensor.discard(usuario_id)

            await self._responder_telegram(
                update,
                "✅ <b>Sensor registrado correctamente.</b>\n\n"
                "ID físico: <code>"
                + html.escape(resultado["sensor_id"])
                + "</code>\n"
                "Nombre: "
                + html.escape(resultado["nombre"])
                + "\nTipo: "
                + html.escape(resultado["tipo"])
                + "\nPin: "
                + html.escape(resultado["pin"])
                + "\n\nYa puedes consultarlo desde la opción 2.",
                parse_mode=ParseMode.HTML
            )

        except Exception:

            if (
                isinstance(resultado, dict)
                and resultado.get("sensor_id")
                and not self._identificacion_fisica_confirmada(
                    resultado.get("sensor_id")
                )
            ):
                try:
                    self._eliminar_ficha_registrada(resultado["sensor_id"])
                except Exception:
                    self.logger.exception(
                        "No se pudo revertir la ficha tras fallar la confirmación."
                    )

            self.logger.exception(
                "Error registrando un sensor."
            )

            await self._responder_telegram(
                update,
                "No pude guardar la ficha del sensor. Inténtalo nuevamente."
            )

    # --------------------------------------------------
    # CALLBACK MQTT
    # --------------------------------------------------

    def _al_recibir_mqtt(self, topic, resultados):

        if not resultados:
            return

        loop = self.loop

        if loop is None or loop.is_closed():
            return

        try:

            loop.call_soon_threadsafe(
                self._programar_notificacion_mqtt,
                topic,
                copy.deepcopy(resultados)
            )

        except RuntimeError:

            self.logger.warning(
                "No se pudo programar la notificación MQTT."
            )

    def _programar_notificacion_mqtt(
        self,
        topic,
        resultados
    ):

        if self.detener_evento.is_set():
            return

        if self.application is None:
            return

        asyncio.create_task(
            self._enviar_notificaciones_mqtt(
                topic,
                resultados
            )
        )


    async def _enviar_notificaciones_mqtt(
            self,
            topic,
            resultados
        ):
    
            if self.application is None:
                return
    
            if not isinstance(resultados, list):
                return
    
            sensores_validos = []
    
            def es_sensor_fisico(sensor_id):
                if not sensor_id:
                    return False
                return not self._es_canal_virtual(str(sensor_id).strip())
    
            for sensor in resultados:
    
                if not isinstance(sensor, dict):
                    continue
    
                dispositivo_id = str(
                    sensor.get("device_id")
                    or sensor.get("dispositivo_id")
                    or sensor.get("nodo")
                    or ""
                ).strip()
                canal_id = str(
                    sensor.get("channel_id")
                    or sensor.get("canal_id")
                    or sensor.get("canal")
                    or ""
                ).strip()
    
                evento_tipo = self._normalizar(
                    sensor.get("evento")
                    or sensor.get("tipo_evento")
                    or ""
                )
    
                tipo_mensaje = self._normalizar(
                    sensor.get("tipo") or ""
                )
    
                categoria_mqtt = self._normalizar(
                    sensor.get("_categoria_mqtt") or ""
                )

                retenido = sensor.get("_retain") is True
                if retenido and categoria_mqtt == "evento_sensor":
                    self.logger.debug(
                        "Evento MQTT retenido ignorado para evitar una transición histórica: %s",
                        evento_tipo
                    )
                    continue
    
                estado_dispositivo = self._normalizar(
                    sensor.get("estado_dispositivo")
                    or sensor.get("estado")
                    or ""
                )
    
                # --------------------------------------------------
                # 1. ESTADOS DEL DISPOSITIVO ESP32 / HELTEC
                # --------------------------------------------------
    
                eventos_dispositivo_desconectado = {
                    "esp32_desconectado",
                    "dispositivo_desconectado",
                    "device_disconnected"
                }
    
                eventos_dispositivo_conectado = {
                    "esp32_conectado",
                    "dispositivo_conectado",
                    "device_connected"
                }
    
                es_estado_dispositivo = (
                    categoria_mqtt in {
                        "estado_dispositivo",
                        "device_status"
                    }
                    or tipo_mensaje in {
                        "estado_dispositivo",
                        "device_status"
                    }
                )
    
                dispositivo_desconectado = (
                    evento_tipo in eventos_dispositivo_desconectado
                    or (
                        es_estado_dispositivo
                        and estado_dispositivo in {
                            "desconectado",
                            "offline",
                            "ausente"
                        }
                    )
                )
    
                dispositivo_conectado = (
                    evento_tipo in eventos_dispositivo_conectado
                    or (
                        es_estado_dispositivo
                        and estado_dispositivo in {
                            "conectado",
                            "online",
                            "activo"
                        }
                    )
                )
    
                if dispositivo_desconectado:
    
                    with self.lock:
                        previo = self.estados_conexion_dispositivos.get(
                            dispositivo_id
                        )
    
                        self.estados_conexion_dispositivos[
                            dispositivo_id
                        ] = "desconectado"
    
                    if previo != "desconectado":
                        await self._procesar_alerta_conexion({
                            "tipo": "esp32_desconectado",
                            "device_id": dispositivo_id,
                            "detalle": sensor.get("detalle", "")
                        })
    
                    continue
    
                if dispositivo_conectado:
    
                    with self.lock:
                        previo = self.estados_conexion_dispositivos.get(
                            dispositivo_id
                        )
    
                        self.estados_conexion_dispositivos[
                            dispositivo_id
                        ] = "conectado"
    
                    if previo == "desconectado":
                        await self._procesar_alerta_conexion({
                            "tipo": "esp32_reconectado",
                            "device_id": dispositivo_id,
                            "detalle": sensor.get("detalle", "")
                        })
    
                    continue
    
                # --------------------------------------------------
                # 2. ESTADOS DEL SENSOR FÍSICO
                # --------------------------------------------------
    
                sensor_id_original = str(
                    sensor.get("sensor_id") or ""
                ).strip()
                sensor_id = (
                    sensor_id_original
                    if self._identificacion_fisica_confirmada(sensor_id_original)
                    else self._resolver_sensor_id_mqtt(sensor_id_original)
                    or sensor_id_original
                )

                # Si el paquete MQTT corresponde a un canal sin sensor_id físico,
                # consultar si existe una unidad física confirmada asociada a ese
                # par (dispositivo_id, canal_id) en SensorManager.
                if not es_sensor_fisico(sensor_id) and dispositivo_id and canal_id:
                    sm_mqtt = self._obtener_sensor_manager()
                    if sm_mqtt is not None and callable(
                        getattr(sm_mqtt, "obtener_asociacion_canal", None)
                    ):
                        try:
                            asoc_canal = sm_mqtt.obtener_asociacion_canal(
                                dispositivo_id, canal_id
                            )
                            sid_asociado = str(
                                (asoc_canal or {}).get("sensor_id") or ""
                            ).strip()
                            if (
                                sid_asociado
                                and self._identificacion_fisica_confirmada(sid_asociado)
                            ):
                                sensor_id = sid_asociado
                                sensor["sensor_id"] = sid_asociado
                        except Exception:
                            self.logger.exception(
                                "No se pudo consultar la asociación del canal %s/%s.",
                                dispositivo_id,
                                canal_id
                            )

                presencia_canal = sensor.get("presencia_fisica_detectada")
                if not isinstance(presencia_canal, bool):
                    presencia_canal = sensor.get("sensor_presente")
                if not isinstance(presencia_canal, bool):
                    presencia_canal = sensor.get("presente")

                # Un canal sin ID físico solo puede anunciar conexión cuando
                # llega una presencia explícita procesada por MQTTManager.
                if not es_sensor_fisico(sensor_id):
                    if presencia_canal is True:
                        datos_candidato = copy.deepcopy(sensor)
                        datos_candidato["sensor_id"] = ""
                        datos_candidato["presencia_fisica_detectada"] = True
                        await self._manejar_deteccion_conexion_sensor(datos_candidato)
                    elif presencia_canal is False:
                        await self._procesar_alerta_conexion({
                            "tipo": "sensor_canal_desconectado",
                            "device_id": dispositivo_id,
                            "canal_id": sensor.get("canal_id") or sensor.get("canal"),
                            "detalle": sensor.get("detalle") or ""
                        })
                    # La telemetría del canal puede mostrarse en modo experimental,
                    # pero nunca se asigna a una unidad física por inferencia.
                    if "valor" in sensor and not retenido:
                        await self._notificar_lectura_experimental(sensor)
                    continue

                # La presencia física solo procede de indicadores booleanos
                # explícitos. Un evento MQTT o una etiqueta textual de estado
                # no demuestra por sí mismo que exista un sensor conectado.
                presente = sensor.get("presencia_fisica_detectada")
                if not isinstance(presente, bool):
                    presente = sensor.get("sensor_presente")
                if not isinstance(presente, bool):
                    presente = sensor.get("presente")
                if not isinstance(presente, bool):
                    presente = sensor.get("conectado")

                sensor_desconectado = presente is False
                sensor_conectado = presente is True

                identidad_confirmada = self._identificacion_fisica_confirmada(
                    sensor_id
                )
                if not identidad_confirmada:
                    if sensor_conectado:
                        datos_candidato = copy.deepcopy(sensor)
                        datos_candidato["id_candidato"] = sensor_id
                        datos_candidato["sensor_id"] = ""
                        datos_candidato["presencia_fisica_detectada"] = True
                        await self._manejar_deteccion_conexion_sensor(datos_candidato)
                    continue

                if sensor_desconectado:
    
                    await self._procesar_alerta_conexion({
                        "tipo": "sensor_desconectado",
                        "sensor_id": sensor_id,
                        "device_id": dispositivo_id,
                        "detalle": (
                            sensor.get("detalle")
                            or sensor.get("estado_deteccion")
                            or ""
                        ),
                        "datos_sensor": sensor
                    })
    
                    continue
    
                if sensor.get("valido") is False or sensor.get("senal_valida") is False:
    
                    await self._procesar_alerta_conexion({
                        "tipo": "lectura_invalida",
                        "sensor_id": sensor_id,
                        "device_id": dispositivo_id,
                        "detalle": (
                            sensor.get("error")
                            or sensor.get("estado_senal")
                            or ""
                        ),
                        "datos_sensor": sensor
                    })
    
                    continue
    
                # --------------------------------------------------
                # 3. EVITAR ATRIBUCIONES A OTRO SENSOR FÍSICO
                # --------------------------------------------------
    
                with self.lock:
    
                    sensor_activo_id = str(
                        self.sensor_activo.get("sensor_id") or ""
                    ).strip()
    
                    sensor_activo_id_normalizado = (
                        self._normalizar_id_sensor(sensor_activo_id)
                        if sensor_activo_id
                        else ""
                    )
    
                    sensor_recibido_normalizado = (
                        self._normalizar_id_sensor(sensor_id)
                    )
    
                    mismo_sensor = (
                        bool(sensor_activo_id_normalizado)
                        and sensor_activo_id_normalizado
                        == sensor_recibido_normalizado
                    )
    
                # Una unidad distinta puede generar un aviso de presencia,
                # pero nunca se atribuyen sus lecturas al sensor activo.
                if not mismo_sensor:
                    if sensor_conectado:
                        await self._manejar_deteccion_conexion_sensor(
                            sensor
                        )
                    continue
    
                if sensor_conectado:
    
                    with self.lock:
                        estaba_conectado = bool(
                            self.sensor_activo.get("conectado")
                        )
    
                    if not estaba_conectado:
                        await self._manejar_deteccion_conexion_sensor(
                            sensor
                        )
    
                if "valor" not in sensor:
                    continue
    
                lectura_id = str(sensor.get("lectura_id") or "").strip()
                if lectura_id:
                    clave_lectura = (
                        sensor_id, dispositivo_id, canal_id, lectura_id
                    )
                    with self.lock:
                        if clave_lectura in self._set_lecturas_mqtt_recientes:
                            continue
                        self._set_lecturas_mqtt_recientes.add(clave_lectura)
                        self._ids_lecturas_mqtt_recientes.append(clave_lectura)
                        if len(self._ids_lecturas_mqtt_recientes) > 2000:
                            vencido = self._ids_lecturas_mqtt_recientes.pop(0)
                            self._set_lecturas_mqtt_recientes.discard(vencido)

                with self.lock:
                    self.sensor_activo["ultima_lectura_raw"] = sensor.get("valor")
                    self.sensor_activo["ultima_unidad_raw"] = str(sensor.get("unidad") or "")
                    self.sensor_activo["ultima_lectura_fecha"] = (
                        sensor.get("fecha") or sensor.get("timestamp")
                    )
                    metadata_lectura = sensor.get("metadata")
                    self.sensor_activo["origen_ultima_lectura"] = (
                        metadata_lectura.get("origen_lectura", "mqtt_en_vivo")
                        if isinstance(metadata_lectura, dict) else "mqtt_en_vivo"
                    )

                sensores_validos.append(sensor)
    
            # ------------------------------------------------------
            # 4. PUBLICACIÓN DE LECTURAS EN TIEMPO REAL
            # ------------------------------------------------------
    
            if not sensores_validos:
                return
    
            if not self._opcion_tiempo_real_disponible():
                return
    
            with self.lock:
    
                referencia_activa = str(
                    self.sensor_activo.get("referencia") or "Sensor"
                )
    
                magnitud_activa = str(
                    self.sensor_activo.get("magnitud")
                    or "Magnitud física"
                )
    
                modelo_conv = copy.deepcopy(
                    self.sensor_activo.get("modelo_conversion")
                )
    
            lineas = [
                f"📊 <b>Datos en tiempo real — "
                f"{html.escape(referencia_activa)}</b>\n"
            ]
    
            for sensor in sensores_validos:
    
                valor_raw = sensor.get("valor")
                unidad_raw = str(sensor.get("unidad") or "")
    
                conv = self._convertir_lectura_fisica(
                    valor_raw,
                    unidad_raw,
                    modelo_conv
                )
    
                if not conv.get("ok"):
    
                    lineas.append(
                        f"⚠️ No se pudo convertir la lectura "
                        f"({html.escape(str(valor_raw))} "
                        f"{html.escape(unidad_raw)}): "
                        f"{html.escape(str(conv.get('error', '')))}"
                    )
    
                    continue
    
                valor_fisico_fmt = self._formatear_valor_fisico(
                    conv["valor_salida"],
                    conv["unidad_salida"]
                )
    
                lineas.append(
                    f"• <b>{html.escape(magnitud_activa)}:</b> "
                    f"<b>{html.escape(valor_fisico_fmt)}</b>"
                )
    
                lineas.append(
                    f"• <b>Señal eléctrica:</b> "
                    f"<code>{html.escape(str(valor_raw))} "
                    f"{html.escape(unidad_raw)}</code>"
                )
    
                if conv.get("fuera_rango"):
    
                    lineas.append(
                        "⚠️ <i>Advertencia: lectura fuera del "
                        "rango nominal del datasheet.</i>"
                    )
    
                lineas.append("")
    
            mensaje = "\n".join(lineas).strip()
    
            usuarios = list(self.monitoreo_usuarios)
    
            for usuario_id in usuarios:
    
                with self.lock:
                    chat_id = self.chats_usuarios.get(usuario_id)
    
                if chat_id is None or usuario_id not in self.monitoreo_usuarios:
                    continue
    
                try:
    
                    for fragmento in self._dividir_html(mensaje):
    
                        if usuario_id not in self.monitoreo_usuarios:
                            break
    
                        await self.application.bot.send_message(
                            chat_id=chat_id,
                            text=fragmento,
                            parse_mode=ParseMode.HTML
                        )
    
                        self._publicar_oled(
                            "telegram_salida",
                            self._texto_plano_oled(fragmento)
                        )
    
                except Exception:
    
                    self.logger.exception(
                        "No se pudo enviar lectura en tiempo real "
                        "al usuario %s.",
                        usuario_id
                    )
    
        # --------------------------------------------------
        # CONVERTIR MARKDOWN A HTML Y DIVISIÓN DE MENSAJES
        # --------------------------------------------------
    
    def _markdown_a_html(self, contenido):
        contenido = str(contenido)
        contenido = re.sub(r"(?m)^\s*---+\s*$", "", contenido)
        contenido = re.sub(r"(?m)^\s*\*\s+", "• ", contenido)
        contenido = re.sub(r"(?m)^\s*-\s+", "• ", contenido)
        texto = html.escape(contenido)

        # Encabezados Markdown (#, ##, ###) -> negrita
        texto = re.sub(
            r"(?m)^#{1,6}\s+(.+)$",
            r"\n<b>\1</b>",
            texto
        )

        # Código en línea
        texto = re.sub(
            r"`([^`\n]+)`",
            r"<code>\1</code>",
            texto
        )

        # Negrita
        texto = re.sub(
            r"\*\*(.+?)\*\*",
            r"<b>\1</b>",
            texto,
            flags=re.DOTALL
        )

        # Cursiva
        texto = re.sub(
            r"(?<!\*)\*([^*\n]+)\*(?!\*)",
            r"<i>\1</i>",
            texto
        )

        # Compactar líneas en blanco excesivas
        texto = re.sub(r"\n{3,}", "\n\n", texto)

        return texto.strip()
    
    def _dividir_texto(self, contenido, limite=1900):
    
        contenido = str(contenido)
        fragmentos = []
    
        while len(contenido) > limite:
    
            corte = contenido.rfind("\n", 0, limite)
    
            if corte < limite // 2:
                corte = contenido.rfind(" ", 0, limite)
    
            if corte <= 0:
                corte = limite
    
            fragmentos.append(contenido[:corte])
            contenido = contenido[corte:].lstrip()
    
        if contenido:
            fragmentos.append(contenido)
    
        return fragmentos
    
    async def _enviar_texto(
        self,
        update,
        contenido
    ):
    
        fragmentos = self._dividir_texto(contenido)
    
        for fragmento in fragmentos:
    
            convertido = self._markdown_a_html(fragmento)
    
            try:
    
                await self._responder_telegram(
                    update,
                    convertido,
                    parse_mode=ParseMode.HTML
                )
    
            except Exception:
    
                self.logger.warning(
                    "Falló el envío HTML. Se intentará texto plano."
                )
    
                await self._responder_telegram(
                    update,
                    fragmento
                )
    
    def _dividir_html(self, contenido, limite=3800):
    
        contenido = str(contenido)
    
        if not contenido:
            return [" "]
    
        def unidades_utf16(texto):
            return len(texto.encode("utf-16-le")) // 2
    
        def separar_tokens(texto):
    
            # Conserva etiquetas HTML y entidades como unidades.
            patron = re.compile(
                r"(<[^>]+>|&(?:#\d+|#x[0-9a-fA-F]+|[a-zA-Z]+);)"
            )
    
            tokens = []
            posicion = 0
    
            for coincidencia in patron.finditer(texto):
    
                if coincidencia.start() > posicion:
                    tokens.append(
                        ("texto", texto[posicion:coincidencia.start()])
                    )
    
                token = coincidencia.group(0)
    
                if token.startswith("<"):
                    tokens.append(("etiqueta", token))
                else:
                    tokens.append(("entidad", token))
    
                posicion = coincidencia.end()
    
            if posicion < len(texto):
                tokens.append(("texto", texto[posicion:]))
    
            return tokens
    
        def dividir_texto_largo(texto, limite):
    
            partes = []
            actual = ""
    
            for caracter in texto:
    
                if unidades_utf16(actual + caracter) > limite:
    
                    if actual:
                        partes.append(actual)
    
                    actual = caracter
    
                else:
                    actual += caracter
    
            if actual:
                partes.append(actual)
    
            return partes
    
        tokens = separar_tokens(contenido)
    
        fragmentos = []
        actual = ""
        etiquetas_abiertas = []
    
        etiquetas_validas = {
            "b",
            "strong",
            "i",
            "em",
            "u",
            "s",
            "strike",
            "code",
            "pre",
            "blockquote",
            "a",
            "tg-spoiler"
        }
    
        def obtener_cierres():
    
            return "".join(
                f"</{etiqueta}>"
                for etiqueta in reversed(etiquetas_abiertas)
            )
    
        def obtener_aperturas():
    
            return "".join(
                f"<{etiqueta}>"
                for etiqueta in etiquetas_abiertas
            )
    
        def cerrar_fragmento():
    
            nonlocal actual
    
            if not actual:
                return
    
            fragmento = actual + obtener_cierres()
    
            if fragmento.strip():
                fragmentos.append(fragmento)
    
            actual = obtener_aperturas()
    
        for tipo, token in tokens:
    
            if tipo == "etiqueta":
    
                coincidencia = re.match(
                    r"<\s*(/?)\s*([a-zA-Z0-9_-]+)",
                    token
                )
    
                if coincidencia:
    
                    cierre = coincidencia.group(1) == "/"
                    nombre = coincidencia.group(2).lower()
    
                    if nombre in etiquetas_validas:
    
                        if cierre:
    
                            if nombre in etiquetas_abiertas:
    
                                # Cierra únicamente la etiqueta
                                # que corresponde al nivel actual.
                                if etiquetas_abiertas[-1] == nombre:
                                    if (
                                        unidades_utf16(
                                            actual + token
                                        ) > limite
                                    ):
                                        cerrar_fragmento()
    
                                    actual += token
                                    etiquetas_abiertas.pop()
    
                                else:
                                    actual += token
    
                            else:
                                actual += token
    
                        else:
    
                            if (
                                unidades_utf16(
                                    actual + token + obtener_cierres()
                                ) > limite
                            ):
                                cerrar_fragmento()
    
                            actual += token
                            etiquetas_abiertas.append(nombre)
    
                    else:
                        actual += token
    
                else:
                    actual += token
    
                continue
    
            if tipo == "entidad":
    
                if (
                    unidades_utf16(
                        actual + token + obtener_cierres()
                    ) > limite
                ):
                    cerrar_fragmento()
    
                actual += token
                continue
    
            # Texto normal
            partes = dividir_texto_largo(
                token,
                max(1, limite - 100)
            )
    
            for parte in partes:
    
                candidato = (
                    actual
                    + parte
                    + obtener_cierres()
                )
    
                if unidades_utf16(candidato) > limite:
                    cerrar_fragmento()
    
                actual += parte
    
        if actual.strip():
            actual += obtener_cierres()
            fragmentos.append(actual)
    
        return fragmentos or [" "]
    async def _enviar_html(
        self,
        update,
        contenido
    ):
    
        for fragmento in self._dividir_html(contenido):
    
            try:
    
                await self._responder_telegram(
                    update,
                    fragmento,
                    parse_mode=ParseMode.HTML
                )
    
            except Exception:
    
                self.logger.exception(
                    "Error enviando fragmento HTML. "
                    "Se intentará enviar como texto plano."
                )
    
                texto_plano = html.unescape(
                    re.sub(r"<[^>]*>", "", fragmento)
                )
    
                await self._responder_telegram(
                    update,
                    texto_plano
                )
    
    # --------------------------------------------------
    # CERRAR BOT
    # --------------------------------------------------
    
    def cerrar(self):
    
        if not self.habilitado:
            return
    
        self.detener_evento.set()
    
        hilo = self.hilo
    
        if hilo and hilo.is_alive():
    
            if threading.current_thread() is hilo:
    
                self.logger.warning(
                    "No se puede esperar el cierre desde el propio hilo."
                )
    
                return
    
            hilo.join(timeout=15)
    
            if hilo.is_alive():
    
                self.logger.error(
                    "Telegram no terminó dentro del tiempo esperado."
                )
    
                return
    
        self.monitoreo_usuarios.clear()
        self.esperando_sensor.clear()
        self.esperando_identificacion.clear()
        self.esperando_consulta_sensor.clear()
        self.esperando_confirmacion_tiempo_real.clear()
        self.sesiones_identificacion.clear()
        self.flujos_confirmacion_sensor.clear()
        self.estados_conexion_sensores.clear()
        self.estados_conexion_dispositivos.clear()
        self.ultimas_alertas_conexion.clear()
        self.ultimas_solicitudes_conexion.clear()
        self.acciones_admin_pendientes.clear()
        self.chats_usuarios.clear()
    
        self.logger.info(
            "TelegramManager detenido."
        )
