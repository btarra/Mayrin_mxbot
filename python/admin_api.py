import hmac
import logging
import math
import time

from fastapi import (
    FastAPI,
    HTTPException,
    Depends,
    Header,
    Query
)

from fastapi.security import (
    HTTPBearer,
    HTTPAuthorizationCredentials
)

from pydantic import BaseModel, Field


# --------------------------------------------------
# SEGURIDAD HTTP
# --------------------------------------------------

bearer_scheme = HTTPBearer(auto_error=False)


# --------------------------------------------------
# MODELOS
# --------------------------------------------------

class PersonalidadRequest(BaseModel):

    instrucciones: str = Field(
        min_length=1,
        max_length=20000
    )


class SensorLectura(BaseModel):

    sensor_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=128
    )

    canal_id: str | None = Field(
        default=None,
        max_length=128
    )

    tipo: str = Field(
        min_length=1,
        max_length=80
    )

    valor: float

    unidad: str = Field(
        min_length=1,
        max_length=30
    )

    valido: bool | None = Field(
        default=None
    )

    modelo_declarado: str | None = Field(
        default=None,
        max_length=100
    )

    protocolo: str | None = Field(
        default=None,
        max_length=50
    )

    metadata: dict = Field(default_factory=dict)


class TelemetriaRequest(BaseModel):

    device_id: str = Field(
        min_length=1,
        max_length=128
    )

    sensores: list[SensorLectura] = Field(
        min_length=1,
        max_length=16
    )


# --------------------------------------------------
# ADMIN API
# --------------------------------------------------

class AdminAPI:

    @staticmethod
    def _config_bool(valor, defecto=False):
        """
        Convierte valores de configuración a booleanos sin los errores
        habituales de bool("false") == True.
        """
        if valor is None:
            return defecto

        if isinstance(valor, bool):
            return valor

        if isinstance(valor, (int, float)) and valor in (0, 1):
            return bool(valor)

        if isinstance(valor, str):
            normalizado = valor.strip().lower()

            if normalizado in {
                "1", "true", "yes", "y", "si", "sí", "on", "habilitado"
            }:
                return True

            if normalizado in {
                "0", "false", "no", "n", "off", "deshabilitado", ""
            }:
                return False

        raise ValueError(
            "La configuración de dispositivos 'habilitado' debe ser booleana."
        )

    def __init__(
        self,
        auth_manager,
        personality_manager,
        sensor_manager,
        ai_manager=None,
        device_config=None,
        identificador_sensores=None,
        datasheet_manager=None
    ):

        self.logger = logging.getLogger(
            "Mayrin.AdminAPI"
        )

        self.auth_manager = auth_manager
        self.personality_manager = personality_manager
        self.sensor_manager = sensor_manager
        self.ai_manager = ai_manager

        self.identificador_sensores = (
            identificador_sensores
            if identificador_sensores is not None
            else getattr(ai_manager, "identificador_sensores", None)
        )

        self.datasheet_manager = (
            datasheet_manager
            if datasheet_manager is not None
            else getattr(ai_manager, "datasheet_manager", None)
        )

        self.mqtt_manager = None

        # ------------------------------------------
        # CONFIGURACIÓN INDEPENDIENTE DE DISPOSITIVOS
        # ------------------------------------------

        if device_config is None:
            self.device_config = {}
        elif isinstance(device_config, dict):
            self.device_config = device_config
        else:
            raise ValueError(
                "La configuración de dispositivos debe ser un diccionario."
            )

        self.devices_enabled = self._config_bool(
            self.device_config.get("habilitado", False)
        )

        self.device_id = str(
            self.device_config.get(
                "device_id",
                ""
            ) or ""
        ).strip()

        self.device_token = str(
            self.device_config.get(
                "token",
                ""
            ) or ""
        ).strip()

        if self.devices_enabled:

            if not self.device_id:
                raise ValueError(
                    "Falta configurar DEVICE_ID."
                )

            if len(self.device_id) > 128:
                raise ValueError(
                    "DEVICE_ID supera la longitud permitida."
                )

            if len(self.device_token) < 32:
                raise ValueError(
                    "DEVICE_TOKEN debe tener al menos 32 caracteres."
                )

            if len(self.device_token) > 512:
                raise ValueError(
                    "DEVICE_TOKEN supera la longitud permitida."
                )

        # ------------------------------------------
        # ESTADO DE COMUNICACIÓN
        # ------------------------------------------

        self.device_last_seen = None
        self.device_last_telemetry = None

        # ------------------------------------------
        # FASTAPI EXISTENTE
        # ------------------------------------------

        self.app = FastAPI(
            title="Mayrin API",
            description="API administrativa y de dispositivos de Mayrin",
            version="1.1.0"
        )

        self._registrar_rutas()

    # --------------------------------------------------
    # CONEXIÓN DE COMPONENTES Y CIERRE
    # --------------------------------------------------

    def conectar_mqtt(self, mqtt_manager):

        self.mqtt_manager = mqtt_manager

    def conectar_identificador_sensores(self, identificador_sensores):

        self.identificador_sensores = identificador_sensores

    def conectar_datasheet_manager(self, datasheet_manager):

        self.datasheet_manager = datasheet_manager

    def cerrar(self):

        self.logger.info(
            "AdminAPI cerrada correctamente."
        )

    # --------------------------------------------------
    # AUTENTICACIÓN DE USUARIOS
    # --------------------------------------------------

    def obtener_usuario_autenticado(
        self,
        credenciales: HTTPAuthorizationCredentials = Depends(
            bearer_scheme
        )
    ):

        if credenciales is None:

            raise HTTPException(
                status_code=401,
                detail="Se requiere autenticación."
            )

        try:

            datos = self.auth_manager.obtener_usuario_token(
                credenciales.credentials
            )

        except Exception:

            self.logger.exception(
                "Error durante la autenticación de una solicitud."
            )

            raise HTTPException(
                status_code=401,
                detail="No se pudo validar la autenticación."
            )

        if not isinstance(datos, dict):

            raise HTTPException(
                status_code=401,
                detail="Token inválido o expirado."
            )

        usuario_id = datos.get("usuario_id")

        if (
            not isinstance(usuario_id, str)
            or not usuario_id.strip()
        ):

            raise HTTPException(
                status_code=401,
                detail="El token no contiene un usuario válido."
            )

        return usuario_id

    # --------------------------------------------------
    # AUTENTICACIÓN DE DISPOSITIVOS
    # --------------------------------------------------

    def autenticar_dispositivo(
        self,
        device_id: str = Header(
            default=None,
            alias="X-Device-ID"
        ),
        device_token: str = Header(
            default=None,
            alias="X-Device-Token"
        )
    ):

        if not self.devices_enabled:

            raise HTTPException(
                status_code=503,
                detail="La comunicación con dispositivos está deshabilitada."
            )

        if not device_id or not device_token:

            raise HTTPException(
                status_code=401,
                detail="Faltan las credenciales del dispositivo."
            )

        id_valido = hmac.compare_digest(
            device_id.encode("utf-8"),
            self.device_id.encode("utf-8")
        )

        token_valido = hmac.compare_digest(
            device_token.encode("utf-8"),
            self.device_token.encode("utf-8")
        )

        if not id_valido or not token_valido:

            self.logger.warning(
                "Autenticación de dispositivo rechazada."
            )

            raise HTTPException(
                status_code=401,
                detail="Credenciales de dispositivo inválidas."
            )

        self.device_last_seen = time.time()

        return device_id

    # --------------------------------------------------
    # COMPROBAR PERMISOS
    # --------------------------------------------------

    def exigir_permiso(
        self,
        usuario_id,
        permiso
    ):

        if not self.auth_manager.verificar_permiso(
            usuario_id,
            permiso
        ):

            raise HTTPException(
                status_code=403,
                detail="No tienes permiso para realizar esta acción."
            )

    # --------------------------------------------------
    # OBTENER PERSONALIDAD
    # --------------------------------------------------

    def _obtener_instrucciones_personalidad(self):

        metodo = getattr(
            self.personality_manager,
            "obtener_instrucciones",
            None
        )

        if callable(metodo):
            return metodo()

        identidad = getattr(
            self.personality_manager,
            "identidad",
            None
        )

        if identidad is not None:
            return identidad

        return getattr(
            self.personality_manager,
            "identidad_original",
            ""
        )

    # --------------------------------------------------
    # PROCESAR TELEMETRÍA
    # --------------------------------------------------

    def _identidad_fisica_confirmada(self, sensor_id):
        """
        Comprueba la confirmación física usando el registro central.
        Un prefijo del identificador no constituye evidencia de identidad.
        """

        if not sensor_id or self.identificador_sensores is None:
            return False

        metodo = getattr(
            self.identificador_sensores,
            "esta_confirmado",
            None
        )

        if not callable(metodo):
            return False

        try:
            # Solo el booleano True confirma la identidad física.
            # Valores truthy como "sí", 1 u otros objetos no son evidencia suficiente.
            return metodo(sensor_id) is True
        except Exception:
            self.logger.exception(
                "No se pudo comprobar la identidad física del sensor."
            )
            return False

    def _lectura_pendiente_guardada(
        self,
        topic,
        device_id,
        sensor
    ):
        """
        Verifica que SensorManager haya conservado realmente la lectura
        en su cola de lecturas sin asignar.
        """

        metodo = getattr(
            self.sensor_manager,
            "obtener_lecturas_sin_asignar",
            None
        )

        if not callable(metodo):
            return False

        try:
            pendientes = metodo(limite=100)
        except Exception:
            self.logger.exception(
                "No se pudo verificar la cola de lecturas pendientes."
            )
            return False

        if not isinstance(pendientes, list):
            return False

        sensor_id = sensor.sensor_id.strip() if sensor.sensor_id else None
        canal_id = sensor.canal_id.strip() if sensor.canal_id else None

        for lectura in reversed(pendientes):

            if not isinstance(lectura, dict):
                continue

            if lectura.get("topic") != topic:
                continue

            if str(lectura.get("device_id") or "") != device_id:
                continue

            if lectura.get("valor") != sensor.valor:
                continue

            if lectura.get("tipo", "desconocido") != sensor.tipo:
                continue

            if lectura.get("unidad") != sensor.unidad:
                continue

            id_reportado = lectura.get("sensor_id_reportado")
            if id_reportado != sensor_id:
                continue

            canal_guardado = lectura.get("canal_id")
            if canal_guardado != canal_id:
                continue

            return True

        return False

    def _procesar_telemetria(
        self,
        device_id,
        sensores
    ):
        """
        Procesa cada lectura de forma independiente.

        Las lecturas con identidad física confirmada se registran como
        telemetría normal. Las demás solo se aceptan si SensorManager
        confirma que quedaron guardadas en la cola de pendientes.
        """

        procesados = []
        pendientes = []
        errores = []

        # El tópico identifica el origen/dispositivo y el flujo,
        # no la identidad física del sensor.
        topic = (
            "mayrin/dispositivos/"
            + device_id
            + "/sensores/telemetria"
        )

        for indice, sensor in enumerate(sensores):

            if not math.isfinite(sensor.valor):

                errores.append({
                    "indice": indice,
                    "sensor_id": sensor.sensor_id,
                    "canal_id": sensor.canal_id,
                    "error": "La lectura contiene un valor no válido."
                })
                continue

            sensor_id = (
                sensor.sensor_id.strip()
                if isinstance(sensor.sensor_id, str)
                else None
            )

            canal_id = (
                sensor.canal_id.strip()
                if isinstance(sensor.canal_id, str)
                else None
            )

            if sensor_id == "":
                sensor_id = None

            if canal_id == "":
                canal_id = None

            if sensor_id is None and canal_id is None:
                errores.append({
                    "indice": indice,
                    "sensor_id": None,
                    "canal_id": None,
                    "error": (
                        "La lectura debe incluir un sensor_id o un canal_id."
                    )
                })
                continue

            payload = {
                "sensor_id": sensor_id,
                "canal_id": canal_id,
                "device_id": device_id,
                "tipo": sensor.tipo,
                "valor": sensor.valor,
                "unidad": sensor.unidad,
                "valido": sensor.valido,
                "modelo_declarado": sensor.modelo_declarado,
                "protocolo": sensor.protocolo,
                "metadata": {
                    **sensor.metadata,
                    "device_id": device_id,
                    "origen": "heltec"
                }
            }

            identidad_confirmada = (
                self._identidad_fisica_confirmada(sensor_id)
            )

            try:

                resultado = self.sensor_manager.procesar_mensaje(
                    topic,
                    payload
                )

                # Una lista no vacía solo se clasifica como procesada cuando
                # el registro central confirma la identidad física.
                if isinstance(resultado, list) and resultado:
                    if identidad_confirmada:
                        procesados.append({
                            "sensor_id": sensor_id,
                            "canal_id": canal_id
                        })
                        continue

                    # Una lectura con identidad desconocida no se convierte
                    # en telemetría confirmada por el mero resultado del manager.
                    # Se acepta únicamente si se verifica que quedó pendiente.
                    if self._lectura_pendiente_guardada(
                        topic,
                        device_id,
                        sensor
                    ):
                        pendientes.append({
                            "sensor_id_reportado": sensor_id,
                            "canal_id": canal_id,
                            "estado": "pendiente_de_confirmacion"
                        })
                        continue

                    errores.append({
                        "indice": indice,
                        "sensor_id": sensor_id,
                        "canal_id": canal_id,
                        "error": (
                            "SensorManager devolvió un resultado, pero la "
                            "identidad física no está confirmada ni se pudo "
                            "verificar la conservación como lectura pendiente."
                        )
                    })
                    continue

                # Una lista vacía no se interpreta como éxito. Si la identidad
                # no está confirmada, se comprueba la cola de pendientes.
                if (
                    not identidad_confirmada
                    and self._lectura_pendiente_guardada(
                        topic,
                        device_id,
                        sensor
                    )
                ):
                    pendientes.append({
                        "sensor_id_reportado": sensor_id,
                        "canal_id": canal_id,
                        "estado": "pendiente_de_confirmacion"
                    })
                    continue

                errores.append({
                    "indice": indice,
                    "sensor_id": sensor_id,
                    "canal_id": canal_id,
                    "error": (
                        "SensorManager no confirmó el registro ni "
                        "la conservación de la lectura pendiente."
                    )
                })

            except Exception:

                self.logger.exception(
                    "Error procesando telemetría del dispositivo."
                )

                errores.append({
                    "indice": indice,
                    "sensor_id": sensor_id,
                    "canal_id": canal_id,
                    "error": "No se pudo procesar la lectura."
                })

        if procesados or pendientes:
            self.device_last_telemetry = time.time()

        return {
            "procesados": procesados,
            "pendientes": pendientes,
            "errores": errores
        }

    # --------------------------------------------------
    # REGISTRAR RUTAS
    # --------------------------------------------------

    def _registrar_rutas(self):

        # ----------------------------------------------
        # INICIO
        # ----------------------------------------------

        @self.app.get("/")
        def inicio():

            return {
                "aplicacion": "Mayrin",
                "estado": "activa",
                "version": "1.1.0"
            }

        # ----------------------------------------------
        # ESTADO GENERAL
        # ----------------------------------------------

        @self.app.get("/admin/estado")
        def obtener_estado(
            usuario_id: str = Depends(
                self.obtener_usuario_autenticado
            )
        ):

            self.exigir_permiso(
                usuario_id,
                "modificar_configuracion"
            )

            try:

                sensores = self.sensor_manager.obtener_sensores()

                mqtt = self.mqtt_manager

                estado = {
                    "mayrin": "activa",

                    "mqtt_conectado": (
                        mqtt.esta_conectado()
                        if mqtt else None
                    ),

                    "sensores_registrados": len(sensores),

                    "dispositivos_http_habilitados": self.devices_enabled,

                    "ultimo_contacto_dispositivo": self.device_last_seen,

                    "ultima_telemetria_http": self.device_last_telemetry,

                    "gemini_configurado": (
                        self.ai_manager is not None
                    )
                }

                if self.ai_manager is not None and hasattr(
                    self.ai_manager,
                    "obtener_estadisticas_gemini"
                ):
                    estado["gemini_estadisticas"] = (
                        self.ai_manager.obtener_estadisticas_gemini()
                    )

                if self.identificador_sensores is not None and hasattr(
                    self.identificador_sensores,
                    "obtener_resumen_estados"
                ):
                    estado["identificaciones_resumen"] = (
                        self.identificador_sensores.obtener_resumen_estados()
                    )

                if self.datasheet_manager is not None and hasattr(
                    self.datasheet_manager,
                    "obtener_documentos"
                ):
                    estado["datasheets_registrados"] = len(
                        self.datasheet_manager.obtener_documentos()
                    )

                return estado

            except Exception:

                self.logger.exception(
                    "Error al consultar el estado de Mayrin."
                )

                raise HTTPException(
                    status_code=500,
                    detail="No se pudo consultar el estado."
                )

        # ----------------------------------------------
        # CONSULTAR SENSORES
        # ----------------------------------------------

        @self.app.get("/sensores")
        def consultar_sensores(
            usuario_id: str = Depends(
                self.obtener_usuario_autenticado
            )
        ):

            self.exigir_permiso(
                usuario_id,
                "consultar_sensores"
            )

            try:

                respuesta = {
                    "sensores": self.sensor_manager.obtener_sensores()
                }

                if hasattr(self.sensor_manager, "obtener_estados_sensores"):
                    respuesta["estados_sensores"] = (
                        self.sensor_manager.obtener_estados_sensores()
                    )

                if hasattr(self.sensor_manager, "obtener_estados_dispositivos"):
                    respuesta["estados_dispositivos"] = (
                        self.sensor_manager.obtener_estados_dispositivos()
                    )

                return respuesta

            except Exception:

                self.logger.exception(
                    "Error al consultar los sensores."
                )

                raise HTTPException(
                    status_code=500,
                    detail="No se pudieron consultar los sensores."
                )

        # ----------------------------------------------
        # CONSULTAR UN SENSOR
        # ----------------------------------------------

        @self.app.get("/sensores/{sensor_id}")
        def consultar_sensor(
            sensor_id: str,
            usuario_id: str = Depends(
                self.obtener_usuario_autenticado
            )
        ):

            self.exigir_permiso(
                usuario_id,
                "consultar_sensores"
            )

            try:

                sensor = self.sensor_manager.obtener_sensor(
                    sensor_id
                )

                if sensor is None:

                    raise HTTPException(
                        status_code=404,
                        detail="Sensor no encontrado."
                    )

                return sensor

            except HTTPException:
                raise

            except Exception:

                self.logger.exception(
                    "Error al consultar el sensor %s.",
                    sensor_id
                )

                raise HTTPException(
                    status_code=500,
                    detail="No se pudo consultar el sensor."
                )

        # ----------------------------------------------
        # CONSULTAR HISTORIAL DE UN SENSOR
        # ----------------------------------------------

        @self.app.get("/sensores/{sensor_id}/historial")
        def consultar_historial_sensor(
            sensor_id: str,
            limite: int = Query(default=50, ge=1, le=500),
            usuario_id: str = Depends(
                self.obtener_usuario_autenticado
            )
        ):

            self.exigir_permiso(
                usuario_id,
                "consultar_sensores"
            )

            try:

                sensor = self.sensor_manager.obtener_sensor(
                    sensor_id
                )

                if sensor is None:

                    raise HTTPException(
                        status_code=404,
                        detail="Sensor no encontrado."
                    )

                historial = self.sensor_manager.obtener_historial(
                    sensor_id,
                    limite=limite
                )

                resumen = {}
                if hasattr(self.sensor_manager, "obtener_resumen_historial"):
                    resumen = self.sensor_manager.obtener_resumen_historial(
                        sensor_id
                    )

                return {
                    "sensor_id": sensor_id,
                    "resumen": resumen,
                    "historial": historial
                }

            except HTTPException:
                raise

            except Exception:

                self.logger.exception(
                    "Error al consultar el historial del sensor %s.",
                    sensor_id
                )

                raise HTTPException(
                    status_code=500,
                    detail="No se pudo consultar el historial del sensor."
                )

        # ----------------------------------------------
        # CONSULTAR IDENTIFICACIÓN DE UN SENSOR
        # ----------------------------------------------

        @self.app.get("/sensores/{sensor_id}/identificacion")
        def consultar_identificacion_sensor(
            sensor_id: str,
            usuario_id: str = Depends(
                self.obtener_usuario_autenticado
            )
        ):

            self.exigir_permiso(
                usuario_id,
                "consultar_sensores"
            )

            if self.identificador_sensores is None:

                raise HTTPException(
                    status_code=503,
                    detail="El módulo de identificación de sensores no está disponible."
                )

            try:

                registro = self.identificador_sensores.obtener_identificacion(
                    sensor_id
                )

                if registro is None:

                    raise HTTPException(
                        status_code=404,
                        detail="No existe identificación registrada para ese sensor."
                    )

                return registro

            except HTTPException:
                raise

            except ValueError:

                raise HTTPException(
                    status_code=400,
                    detail="Identificador de sensor no válido."
                )

            except Exception:

                self.logger.exception(
                    "Error al consultar la identificación de %s.",
                    sensor_id
                )

                raise HTTPException(
                    status_code=500,
                    detail="No se pudo consultar la identificación del sensor."
                )

        # ----------------------------------------------
        # CONSULTAR DATASHEETS Y PERFILES TÉCNICOS
        # ----------------------------------------------

        @self.app.get("/datasheets")
        def consultar_datasheets(
            usuario_id: str = Depends(
                self.obtener_usuario_autenticado
            )
        ):

            self.exigir_permiso(
                usuario_id,
                "consultar_sensores"
            )

            if self.datasheet_manager is None:

                raise HTTPException(
                    status_code=503,
                    detail="El administrador de datasheets no está disponible."
                )

            try:

                documentos = self.datasheet_manager.obtener_documentos()
                perfiles = (
                    self.datasheet_manager.listar_perfiles()
                    if hasattr(self.datasheet_manager, "listar_perfiles")
                    else {}
                )

                return {
                    "documentos": documentos,
                    "perfiles": perfiles
                }

            except Exception:

                self.logger.exception(
                    "Error al consultar los datasheets."
                )

                raise HTTPException(
                    status_code=500,
                    detail="No se pudieron consultar los datasheets."
                )

        # ----------------------------------------------
        # CONSULTAR PERSONALIDAD
        # ----------------------------------------------

        @self.app.get("/admin/personalidad")
        def consultar_personalidad(
            usuario_id: str = Depends(
                self.obtener_usuario_autenticado
            )
        ):

            self.exigir_permiso(
                usuario_id,
                "modificar_personalidad"
            )

            try:

                return {
                    "personalidad": (
                        self._obtener_instrucciones_personalidad()
                    )
                }

            except Exception:

                self.logger.exception(
                    "Error al consultar la personalidad."
                )

                raise HTTPException(
                    status_code=500,
                    detail="No se pudo consultar la personalidad."
                )

        # ----------------------------------------------
        # MODIFICAR PERSONALIDAD
        # ----------------------------------------------

        @self.app.put("/admin/personalidad")
        def modificar_personalidad(
            datos: PersonalidadRequest,
            usuario_id: str = Depends(
                self.obtener_usuario_autenticado
            )
        ):

            instrucciones = datos.instrucciones.strip()

            if not instrucciones:

                raise HTTPException(
                    status_code=400,
                    detail="Las instrucciones no pueden estar vacías."
                )

            try:

                self.personality_manager.modificar_personalidad(
                    auth_manager=self.auth_manager,
                    usuario_id=usuario_id,
                    nuevas_instrucciones=instrucciones
                )

                return {
                    "correcto": True,
                    "mensaje": "Personalidad actualizada."
                }

            except PermissionError:

                raise HTTPException(
                    status_code=403,
                    detail="No tienes permiso."
                )

            except ValueError:

                raise HTTPException(
                    status_code=400,
                    detail="Las instrucciones proporcionadas no son válidas."
                )

            except Exception:

                self.logger.exception(
                    "Error al modificar la personalidad."
                )

                raise HTTPException(
                    status_code=500,
                    detail="No se pudo modificar la personalidad."
                )

        # ----------------------------------------------
        # RESTAURAR PERSONALIDAD
        # ----------------------------------------------

        @self.app.post("/admin/personalidad/restaurar")
        def restaurar_personalidad(
            usuario_id: str = Depends(
                self.obtener_usuario_autenticado
            )
        ):

            try:

                self.personality_manager.restaurar_personalidad(
                    auth_manager=self.auth_manager,
                    usuario_id=usuario_id
                )

                return {
                    "correcto": True,
                    "mensaje": "Personalidad original restaurada."
                }

            except PermissionError:

                raise HTTPException(
                    status_code=403,
                    detail="No tienes permiso."
                )

            except ValueError:

                raise HTTPException(
                    status_code=400,
                    detail="No se pudo validar la solicitud."
                )

            except Exception:

                self.logger.exception(
                    "Error al restaurar la personalidad."
                )

                raise HTTPException(
                    status_code=500,
                    detail="No se pudo restaurar la personalidad."
                )

        # ==============================================
        # API DE DISPOSITIVOS
        # ==============================================

        # ----------------------------------------------
        # RECIBIR TELEMETRÍA
        # ----------------------------------------------

        @self.app.post("/api/v1/device/telemetry")
        def recibir_telemetria(
            datos: TelemetriaRequest,
            device_id: str = Depends(
                self.autenticar_dispositivo
            )
        ):

            if datos.device_id != device_id:

                raise HTTPException(
                    status_code=403,
                    detail="El dispositivo del mensaje no coincide con el autenticado."
                )

            resultado = self._procesar_telemetria(
                device_id,
                datos.sensores
            )

            procesados = resultado["procesados"]
            pendientes = resultado["pendientes"]
            errores = resultado["errores"]

            self.logger.info(
                "Telemetría de %s: %s procesados, %s pendientes, %s errores.",
                device_id,
                len(procesados),
                len(pendientes),
                len(errores)
            )

            return {
                "correcto": len(errores) == 0,
                "device_id": device_id,
                "sensores_procesados": procesados,
                "sensores_pendientes": pendientes,
                "errores": errores,
                "cantidad_recibida": len(datos.sensores),
                "cantidad_procesada": len(procesados),
                "cantidad_pendiente": len(pendientes),
                "cantidad_error": len(errores),
                "timestamp": self.device_last_telemetry
            }

        # ----------------------------------------------
        # CONSULTAR ESTADO PARA OLED
        # ----------------------------------------------

        @self.app.get("/api/v1/device/status")
        def consultar_estado_dispositivo(
            device_id: str = Depends(
                self.autenticar_dispositivo
            )
        ):

            try:

                sensores = self.sensor_manager.obtener_sensores()

                mqtt = self.mqtt_manager

                return {
                    "core_online": True,

                    "device_id": device_id,

                    "ai_configured": (
                        self.ai_manager is not None
                    ),

                    "mqtt_connected": (
                        mqtt.esta_conectado()
                        if mqtt else False
                    ),

                    "sensors_registered": len(sensores),

                    "last_device_seen": (
                        self.device_last_seen
                    ),

                    "last_telemetry": (
                        self.device_last_telemetry
                    ),

                    "timestamp": time.time()
                }

            except Exception:

                self.logger.exception(
                    "Error consultando estado para dispositivo."
                )

                raise HTTPException(
                    status_code=500,
                    detail="No se pudo consultar el estado de Mayrin."
                )