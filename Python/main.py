
import logging
import signal
import threading
import time

import uvicorn

from config import cargar_configuracion
from logging_config import configurar_logging

from auth import AuthManager
from memory_manager import MemoryManager
from sensor_manager import SensorManager
from identificador_sensores import IdentificadorSensores
from personality_manager import PersonalityManager
from ai_manager import AIManager
from datasheet_manager import DatasheetManager
from mqtt_manager import MQTTManager
from telegram_manager import TelegramManager
from admin_api import AdminAPI
from dashboard_web import registrar_rutas_dashboard


class Mayrin:

    def __init__(self):

        self.config = None
        self.logger = None

        self.auth_manager = None
        self.memory_manager = None
        self.sensor_manager = None
        self.identificador_sensores = None
        self.personality_manager = None
        self.ai_manager = None
        self.datasheet_manager = None
        self.mqtt_manager = None
        self.telegram_manager = None
        self.admin_api = None

        self.servidor_api = None
        self.hilo_api = None

        self.detener_evento = threading.Event()
        self.iniciado = False

        self._lock = threading.RLock()

    # --------------------------------------------------
    # REGISTRO DE ERRORES
    # --------------------------------------------------

    def _registrar_error(self, mensaje):

        if self.logger:
            self.logger.exception(mensaje)
        else:
            logging.exception(mensaje)

    # --------------------------------------------------
    # CONEXIÓN SEGURA ENTRE COMPONENTES
    # --------------------------------------------------

    def _vincular_si_soporta(
        self,
        destino,
        metodo_nombre,
        *args,
        **kwargs
    ):

        if destino is None:
            return False

        metodo = getattr(
            destino,
            metodo_nombre,
            None
        )

        if callable(metodo):
            metodo(*args, **kwargs)
            return True

        return False

    # --------------------------------------------------
    # INICIALIZACIÓN
    # --------------------------------------------------

    def inicializar(self):

        try:

            # Garantizar estado limpio antes de instanciar.
            self._cerrar_componentes()

            self.config = cargar_configuracion()

            self.logger = configurar_logging(
                self.config
            )

            self.logger.info(
                "Inicializando Mayrin..."
            )

            # ------------------------------------------
            # AUTENTICACIÓN
            # ------------------------------------------

            self.auth_manager = AuthManager(
                self.config
            )

            # ------------------------------------------
            # MEMORIA
            # ------------------------------------------

            self.memory_manager = MemoryManager(
                self.config
            )

            # ------------------------------------------
            # SENSORES
            # ------------------------------------------

            self.sensor_manager = SensorManager(
                self.config
            )

            # ------------------------------------------
            # IDENTIFICADOR DE SENSORES
            # ------------------------------------------

            self.identificador_sensores = (
                IdentificadorSensores(
                    self.config
                )
            )

            self.sensor_manager.conectar_identificador_sensores(
                self.identificador_sensores
            )

            # ------------------------------------------
            # PERSONALIDAD
            # ------------------------------------------

            self.personality_manager = PersonalityManager(
                self.config
            )

            # ------------------------------------------
            # DATASHEETS
            # ------------------------------------------

            self.datasheet_manager = DatasheetManager(
                self.config
            )

            # ------------------------------------------
            # INTELIGENCIA ARTIFICIAL
            # ------------------------------------------

            self.ai_manager = AIManager(
                config=self.config,
                personality_manager=self.personality_manager,
                memory_manager=self.memory_manager,
                sensor_manager=self.sensor_manager,
                identificador_sensores=self.identificador_sensores
            )

            # Compartir DatasheetManager con AIManager.
            if not self._vincular_si_soporta(
                self.ai_manager,
                "conectar_datasheet_manager",
                self.datasheet_manager
            ):

                if getattr(
                    self.ai_manager,
                    "datasheet_manager",
                    None
                ) is None:

                    self.ai_manager.datasheet_manager = (
                        self.datasheet_manager
                    )

            # ------------------------------------------
            # CONFIGURACIÓN DE DISPOSITIVOS
            # ------------------------------------------

            device_config = self.config.get(
                "dispositivos",
                {}
            )

            # ------------------------------------------
            # API ADMINISTRATIVA
            # ------------------------------------------

            self.admin_api = AdminAPI(
                auth_manager=self.auth_manager,
                personality_manager=self.personality_manager,
                sensor_manager=self.sensor_manager,
                ai_manager=self.ai_manager,
                device_config=device_config
            )

            self._vincular_si_soporta(
                self.admin_api,
                "conectar_identificador_sensores",
                self.identificador_sensores
            )

            self._vincular_si_soporta(
                self.admin_api,
                "conectar_datasheet_manager",
                self.datasheet_manager
            )

            # ------------------------------------------
            # MQTT
            # Se instancia antes de Telegram para que
            # ambos compartan la misma instancia.
            # ------------------------------------------

            if self.config.get(
                "mqtt",
                {}
            ).get("habilitado", False):

                self.mqtt_manager = MQTTManager(
                    self.config,
                    self.sensor_manager
                )

                self._vincular_si_soporta(
                    self.admin_api,
                    "conectar_mqtt",
                    self.mqtt_manager
                )

            # ------------------------------------------
            # TELEGRAM
            # ------------------------------------------

            if self.config.get(
                "telegram",
                {}
            ).get("habilitado", False):

                self.telegram_manager = TelegramManager(
                    config=self.config,
                    ai_manager=self.ai_manager,
                    memory_manager=self.memory_manager,
                    auth_manager=self.auth_manager,
                    mqtt_manager=self.mqtt_manager,
                    identificador_sensores=self.identificador_sensores,
                    datasheet_manager=self.datasheet_manager,
                    sensor_manager=self.sensor_manager
                )

                # Vincular Telegram con MQTT antes de iniciar
                # cualquiera de los dos servicios.
                self._vincular_si_soporta(
                    self.mqtt_manager,
                    "conectar_telegram",
                    self.telegram_manager
                )

            self.logger.info(
                "Componentes de Mayrin inicializados correctamente."
            )

            return True

        except Exception:

            self._registrar_error(
                "Error durante la inicialización."
            )

            self._cerrar_componentes()

            return False

    # --------------------------------------------------
    # INICIAR API
    # --------------------------------------------------

    def iniciar_api(self):

        if not self.admin_api:
            raise RuntimeError(
                "La API administrativa no está inicializada."
            )

        configuracion = self.config.get(
            "api",
            {}
        )

        host = str(
            configuracion.get(
                "host",
                "127.0.0.1"
            )
        ).strip()

        puerto = int(
            configuracion.get(
                "puerto",
                8000
            )
        )

        # Montar dashboard web embebido sobre la app FastAPI existente
        try:
            _api_obj = getattr(self, 'admin_api', None)
            _app_dash = getattr(_api_obj, 'app', None) if _api_obj is not None else None
            if _app_dash is None and _api_obj is not None:
                from fastapi import FastAPI as _FastAPI
                _app_dash = next((v for v in vars(_api_obj).values() if isinstance(v, _FastAPI)), None)
            if _app_dash is not None:
                registrar_rutas_dashboard(
                    _app_dash,
                    sensor_manager=getattr(self, 'sensor_manager', None),
                    telegram_manager=getattr(self, 'telegram_manager', None),
                    mqtt_manager=getattr(self, 'mqtt_manager', None),
                    identificador_sensores=getattr(self, 'identificador_sensores', None),
                    config=getattr(self, 'config', None),
                )
        except Exception:
            logging.getLogger('Mayrin').exception('No se pudo montar el dashboard web.')

        config_uvicorn = uvicorn.Config(
            app=self.admin_api.app,
            host=host,
            port=puerto,
            log_config=None,
            access_log=False
        )

        self.servidor_api = uvicorn.Server(
            config_uvicorn
        )

        self.hilo_api = threading.Thread(
            target=self.servidor_api.run,
            name="Mayrin-API",
            daemon=True
        )

        self.hilo_api.start()

        tiempo_limite = time.monotonic() + 10

        while time.monotonic() < tiempo_limite:

            if self.servidor_api.started:

                self.logger.info(
                    "API administrativa iniciada en %s:%s",
                    host,
                    puerto
                )

                return True

            if not self.hilo_api.is_alive():

                raise RuntimeError(
                    "El hilo de la API terminó durante el inicio."
                )

            time.sleep(0.1)

        self.servidor_api.should_exit = True

        self.hilo_api.join(
            timeout=5
        )

        raise TimeoutError(
            "La API administrativa no pudo iniciar a tiempo."
        )

    # --------------------------------------------------
    # INICIAR SERVICIOS
    # --------------------------------------------------

    def iniciar(self):

        with self._lock:

            if self.iniciado:

                self.logger.warning(
                    "Mayrin ya está iniciada."
                )

                return False

            if self.hilo_api and self.hilo_api.is_alive():

                self.logger.warning(
                    "El hilo de la API todavía está activo."
                )

                return False

            self.detener_evento.clear()

            if not self.inicializar():
                return False

            try:

                # --------------------------------------
                # INICIAR API
                # --------------------------------------

                self.iniciar_api()

                # --------------------------------------
                # INICIAR TELEGRAM ANTES DE MQTT
                # --------------------------------------

                telegram_iniciado = True

                if self.telegram_manager:

                    telegram_iniciado = bool(
                        self.telegram_manager.iniciar()
                    )

                    if not telegram_iniciado:

                        self.logger.warning(
                            "No se pudo iniciar Telegram. "
                            "El resto de los servicios continuará."
                        )

                # --------------------------------------
                # INICIAR MQTT DESPUÉS DE TELEGRAM
                # --------------------------------------

                mqtt_iniciado = True

                if self.mqtt_manager:

                    mqtt_iniciado = bool(
                        self.mqtt_manager.iniciar()
                    )

                    if not mqtt_iniciado:

                        self.logger.warning(
                            "No se pudo iniciar MQTT. "
                            "La API continuará disponible, pero "
                            "la recepción MQTT no estará operativa."
                        )

                # --------------------------------------
                # ESTADO FINAL
                # --------------------------------------

                self.iniciado = True

                if mqtt_iniciado and telegram_iniciado:

                    self.logger.info(
                        "Mayrin está funcionando correctamente."
                    )

                else:

                    self.logger.warning(
                        "Mayrin inició con uno o más servicios "
                        "opcionales sin disponibilidad."
                    )

                return True

            except Exception:

                self._registrar_error(
                    "Error al iniciar los servicios."
                )

                self._cerrar_componentes()

                self.iniciado = False

                return False

    # --------------------------------------------------
    # CONFIGURAR SEÑALES DEL SISTEMA
    # --------------------------------------------------

    def _registrar_senales(self):

        if threading.current_thread() is not threading.main_thread():
            return

        def manejar_senal(signum, _frame):

            if self.logger:

                self.logger.info(
                    "Señal de detención recibida (%s).",
                    signum
                )

            self.detener_evento.set()

        for sig in (
            signal.SIGINT,
            signal.SIGTERM
        ):

            try:

                signal.signal(
                    sig,
                    manejar_senal
                )

            except (ValueError, OSError):
                pass

    # --------------------------------------------------
    # ESPERAR DETENCIÓN
    # --------------------------------------------------

    def esperar(self):

        try:

            while not self.detener_evento.wait(timeout=0.5):
                pass

        except KeyboardInterrupt:

            if self.logger:

                self.logger.info(
                    "Interrupción recibida."
                )

            self.cerrar()

    # --------------------------------------------------
    # CERRAR UN COMPONENTE DE FORMA SEGURA
    # --------------------------------------------------

    def _cerrar_componente(
        self,
        nombre,
        componente
    ):

        if componente is None:
            return

        metodo_cerrar = getattr(
            componente,
            "cerrar",
            None
        )

        if callable(metodo_cerrar):

            try:

                metodo_cerrar()

            except Exception:

                self._registrar_error(
                    f"Error al cerrar {nombre}."
                )

    # --------------------------------------------------
    # CERRAR COMPONENTES
    # --------------------------------------------------

    def _cerrar_componentes(self):

        # ----------------------------------------------
        # CERRAR API
        # ----------------------------------------------

        if self.servidor_api:

            try:

                self.servidor_api.should_exit = True

                if (
                    self.hilo_api
                    and self.hilo_api.is_alive()
                ):

                    self.hilo_api.join(
                        timeout=10
                    )

                    if self.hilo_api.is_alive():

                        if self.logger:

                            self.logger.error(
                                "El hilo de la API no terminó "
                                "dentro del tiempo permitido."
                            )

            except Exception:

                self._registrar_error(
                    "Error al cerrar la API."
                )

        self.servidor_api = None
        self.hilo_api = None

        # ----------------------------------------------
        # CERRAR SERVICIOS
        # Cerrar primero los componentes dependientes.
        # ----------------------------------------------

        componentes = [
            ("TelegramManager", self.telegram_manager),
            ("MQTTManager", self.mqtt_manager),
            ("AdminAPI", self.admin_api),
            ("AIManager", self.ai_manager),
            ("DatasheetManager", self.datasheet_manager),
            ("PersonalityManager", self.personality_manager),
            ("SensorManager", self.sensor_manager),
            ("IdentificadorSensores", self.identificador_sensores),
            ("MemoryManager", self.memory_manager),
            ("AuthManager", self.auth_manager)
        ]

        for nombre, componente in componentes:

            self._cerrar_componente(
                nombre,
                componente
            )

        self.telegram_manager = None
        self.mqtt_manager = None
        self.admin_api = None
        self.ai_manager = None
        self.datasheet_manager = None
        self.personality_manager = None
        self.sensor_manager = None
        self.identificador_sensores = None
        self.memory_manager = None
        self.auth_manager = None

    # --------------------------------------------------
    # CERRAR SERVICIOS
    # --------------------------------------------------

    def cerrar(self):

        with self._lock:

            if (
                self.detener_evento.is_set()
                and not self.iniciado
            ):
                return

            if self.logger:

                self.logger.info(
                    "Cerrando Mayrin..."
                )

            self.detener_evento.set()

            try:

                self._cerrar_componentes()

            finally:

                self.iniciado = False

            if self.logger:

                self.logger.info(
                    "Mayrin se ha detenido."
                )

    # --------------------------------------------------
    # EJECUCIÓN
    # --------------------------------------------------

    def ejecutar(self):

        self._registrar_senales()

        if not self.iniciar():
            return

        try:

            while not self.detener_evento.wait(timeout=0.5):
                pass

        except KeyboardInterrupt:

            if self.logger:

                self.logger.info(
                    "Se recibió una interrupción del usuario."
                )

        finally:

            self.cerrar()


# ------------------------------------------------------
# PUNTO DE ENTRADA
# ------------------------------------------------------

if __name__ == "__main__":

    mayrin = Mayrin()

    mayrin.ejecutar()
