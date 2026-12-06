import copy
import json
import logging
import os
import re
import tempfile
import threading
import time

from datetime import datetime, timezone
from pathlib import Path


class IdentificadorSensores:

    VERSION = 1

    MAX_HISTORIAL = 50
    MAX_ANALISIS = 20000
    MAX_DATOS_SENSOR = 30000
    MAX_EVIDENCIAS = 10000
    MAX_ID = 200

    ESTADOS_CONFIRMADOS = {
        "confirmado_por_usuario",
        "confirmado_con_evidencia"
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
            "Mayrin.IdentificadorSensores"
        )

        if not isinstance(config, dict):
            raise ValueError("La configuración debe ser un diccionario.")

        configuracion = config.get("sensores", {})

        if not isinstance(configuracion, dict):
            raise ValueError("La sección 'sensores' debe ser un diccionario.")

        ruta = configuracion.get(
            "archivo_identificaciones",
            "identificaciones_sensores.json"
        )

        self.archivo = Path(ruta)

        if not self.archivo.is_absolute():

            self.archivo = (
                Path(__file__).resolve().parent
                / self.archivo
            )

        self.archivo.parent.mkdir(
            parents=True,
            exist_ok=True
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

        self.lock = threading.RLock()

        self.identificaciones = {}

        self._cargar_datos()

        self.logger.info(
            "IdentificadorSensores inicializado. "
            "Identificaciones: %s",
            len(self.identificaciones)
        )

    # --------------------------------------------------
    # FECHA ACTUAL
    # --------------------------------------------------

    def _fecha_actual(self):

        return datetime.now(
            timezone.utc
        ).isoformat()

    # --------------------------------------------------
    # NORMALIZAR IDENTIFICADOR
    # --------------------------------------------------

    @staticmethod
    def _es_identificador_de_canal(sensor_id):
        """Evita tratar nombres de GPIO/ADC/canales como sensores físicos."""
        if sensor_id is None:
            return False

        identificador = str(sensor_id).strip().lower()
        if not identificador:
            return False

        if identificador in IdentificadorSensores.IDENTIFICADORES_NO_FISICOS:
            return True

        if identificador.startswith((
            "entrada_analogica_gpio",
            "entrada_digital_gpio",
            "canal:",
        )):
            return True

        if re.fullmatch(r"(?:adc_)?gpio_?\d+", identificador):
            return True

        return bool(re.search(r"(?:^|_)gpio_?\d+(?:_|$)", identificador))

    def _es_canal(self, sensor_id):
        if sensor_id is None:
            return False

        identificador = str(sensor_id).strip().lower()
        if identificador in self.identificadores_no_fisicos:
            return True

        return self._es_identificador_de_canal(identificador)

    def _validar_id_fisico(self, sensor_id):
        sensor_id = self._normalizar_id(sensor_id)

        if self._es_canal(sensor_id):
            raise ValueError(
                "El identificador corresponde a un canal de adquisición, "
                "no a un sensor físico. Usa un sensor_id físico independiente."
            )

        return sensor_id

    def _normalizar_id(self, sensor_id):

        if sensor_id is None:

            raise ValueError(
                "El sensor_id no puede ser None."
            )

        sensor_id = str(sensor_id).strip()

        if not sensor_id:

            raise ValueError(
                "El sensor_id está vacío."
            )

        if len(sensor_id) > self.MAX_ID:

            raise ValueError(
                "El sensor_id es demasiado largo."
            )

        return sensor_id

    # --------------------------------------------------
    # VALIDAR Y MEDIR OBJETOS JSON
    # --------------------------------------------------

    def _serializar_validado(
        self,
        datos,
        limite,
        nombre
    ):

        try:

            contenido = json.dumps(
                datos,
                ensure_ascii=False,
                default=str,
                allow_nan=False
            )

        except (
            TypeError,
            ValueError
        ) as error:

            raise ValueError(
                f"{nombre} contiene datos no compatibles con JSON."
            ) from error

        if len(contenido) > limite:

            raise ValueError(
                f"{nombre} supera el tamaño permitido "
                f"de {limite} caracteres."
            )

        return contenido

    # --------------------------------------------------
    # CARGAR BASE DE CONOCIMIENTO
    # --------------------------------------------------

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
                        "La base de identificaciones "
                        "debe ser un objeto JSON."
                    )

                registros = datos.get(
                    "identificaciones",
                    {}
                )

                if not isinstance(registros, dict):

                    raise ValueError(
                        "Los registros de identificación "
                        "no son válidos."
                    )

                validos = {}

                for sensor_id, registro in registros.items():

                    if not isinstance(sensor_id, str):
                        continue

                    if not isinstance(registro, dict):
                        continue

                    identificador = sensor_id.strip()

                    if not identificador:
                        continue

                    if len(identificador) > self.MAX_ID:
                        continue

                    registro_validado = copy.deepcopy(
                        registro
                    )

                    historial = registro_validado.get(
                        "historial_analisis",
                        []
                    )

                    if not isinstance(historial, list):
                        historial = []

                    registro_validado[
                        "historial_analisis"
                    ] = historial[-self.MAX_HISTORIAL:]

                    validos[identificador] = (
                        registro_validado
                    )

                self.identificaciones = validos

                self.logger.info(
                    "Se cargaron %s identificaciones.",
                    len(validos)
                )

            except (
                OSError,
                json.JSONDecodeError,
                ValueError
            ):

                self.logger.exception(
                    "No se pudo cargar la base de identificaciones."
                )

                self.identificaciones = {}

    # --------------------------------------------------
    # GUARDAR BASE DE CONOCIMIENTO
    # --------------------------------------------------

    def _guardar_datos(self):

        temporal = None
        self.archivo.parent.mkdir(parents=True, exist_ok=True)

        datos = {
            "version": self.VERSION,
            "fecha_actualizacion": self._fecha_actual(),
            "identificaciones": self.identificaciones
        }

        try:

            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.archivo.parent,
                prefix=f"{self.archivo.name}.",
                suffix=".tmp",
                delete=False
            ) as archivo:

                temporal = Path(archivo.name)

                json.dump(
                    datos,
                    archivo,
                    ensure_ascii=False,
                    indent=2,
                    default=str,
                    allow_nan=False
                )

                archivo.flush()

                os.fsync(
                    archivo.fileno()
                )

            ultimo_error = None
            for intento in range(5):
                try:
                    os.replace(temporal, self.archivo)
                    temporal = None
                    return
                except PermissionError as exc:
                    ultimo_error = exc
                    time.sleep(0.03 * (intento + 1))

            if ultimo_error is not None:
                raise ultimo_error

        except Exception:

            if temporal is not None:

                try:

                    if temporal.exists():
                        temporal.unlink()

                except OSError:

                    self.logger.warning(
                        "No se pudo eliminar el archivo temporal."
                    )

            raise

    # --------------------------------------------------
    # REGISTRAR ANÁLISIS
    # --------------------------------------------------

    def registrar_analisis(
        self,
        sensor_id,
        datos_sensor,
        analisis,
        modelo=None,
        evidencias=None,
        origen="gemini"
    ):

        sensor_id = self._validar_id_fisico(
            sensor_id
        )

        if not isinstance(datos_sensor, dict):

            raise ValueError(
                "Los datos del sensor deben ser un diccionario."
            )

        if (
            not isinstance(analisis, str)
            or not analisis.strip()
        ):

            raise ValueError(
                "El análisis no puede estar vacío."
            )

        if len(analisis) > self.MAX_ANALISIS:

            raise ValueError(
                "El análisis supera el tamaño permitido."
            )

        if evidencias is None:
            evidencias = []

        if not isinstance(evidencias, (list, dict)):

            raise ValueError(
                "Las evidencias deben ser una lista o diccionario."
            )

        # Comprobar que los datos puedan guardarse en JSON
        # y que no superen los límites establecidos.

        self._serializar_validado(
            datos_sensor,
            self.MAX_DATOS_SENSOR,
            "Los datos del sensor"
        )

        self._serializar_validado(
            evidencias,
            self.MAX_EVIDENCIAS,
            "Las evidencias"
        )

        ahora = self._fecha_actual()

        nuevo_analisis = {
            "fecha": ahora,
            "origen": str(origen)[:100],
            "modelo_ia": (
                str(modelo)[:200]
                if modelo is not None
                else None
            ),
            "datos_sensor": copy.deepcopy(
                datos_sensor
            ),
            "evidencias": copy.deepcopy(
                evidencias
            ),
            "analisis": analisis.strip()
        }

        with self.lock:

            anterior = copy.deepcopy(
                self.identificaciones.get(sensor_id)
            )

            if anterior is None:

                registro = {
                    "sensor_id": sensor_id,
                    "estado": "hipotesis_ia",
                    "identificacion_confirmada": None,
                    "fecha_creacion": ahora,
                    "fecha_actualizacion": ahora,
                    "analisis_actual": nuevo_analisis,
                    "historial_analisis": []
                }

            else:

                registro = copy.deepcopy(
                    anterior
                )

                historial = registro.get(
                    "historial_analisis",
                    []
                )

                if not isinstance(historial, list):
                    historial = []

                analisis_anterior = registro.get(
                    "analisis_actual"
                )

                if isinstance(analisis_anterior, dict):

                    historial.append(
                        copy.deepcopy(
                            analisis_anterior
                        )
                    )

                registro["historial_analisis"] = (
                    historial[-self.MAX_HISTORIAL:]
                )

                registro["analisis_actual"] = (
                    nuevo_analisis
                )

                registro["fecha_actualizacion"] = ahora

                # Una nueva hipótesis de Gemini nunca
                # debe borrar una confirmación anterior.

                if registro.get("estado") not in (
                    self.ESTADOS_CONFIRMADOS
                ):

                    registro["estado"] = "hipotesis_ia"

            self.identificaciones[sensor_id] = registro

            try:

                self._guardar_datos()

            except Exception:

                if anterior is None:

                    self.identificaciones.pop(
                        sensor_id,
                        None
                    )

                else:

                    self.identificaciones[sensor_id] = (
                        anterior
                    )

                raise

        self.logger.info(
            "Análisis registrado para el sensor %s.",
            sensor_id
        )

        return copy.deepcopy(registro)

    # --------------------------------------------------
    # CONFIRMAR IDENTIFICACIÓN POR USUARIO / EVIDENCIA
    # --------------------------------------------------

    def confirmar_identificacion(
        self,
        sensor_id,
        identificacion,
        confirmado_por,
        con_evidencia=False,
        referencia_datasheet=None,
        evidencias=None
    ):

        sensor_id = self._validar_id_fisico(
            sensor_id
        )

        if (
            not isinstance(identificacion, dict)
            or not identificacion
        ):

            raise ValueError(
                "Debes proporcionar la identificación confirmada."
            )

        if (
            not isinstance(confirmado_por, str)
            or not confirmado_por.strip()
        ):

            raise ValueError(
                "Se necesita identificar quién realizó la confirmación."
            )

        self._serializar_validado(
            identificacion,
            self.MAX_DATOS_SENSOR,
            "La identificación confirmada"
        )

        ref_ds = None
        if referencia_datasheet is not None:
            ref_ds = str(referencia_datasheet).strip()[:128] or None

        if evidencias is None:
            evidencias = []

        if not isinstance(evidencias, (list, dict)):
            raise ValueError(
                "Las evidencias de confirmación deben ser una lista o diccionario."
            )

        self._serializar_validado(
            evidencias,
            self.MAX_EVIDENCIAS,
            "Las evidencias de confirmación"
        )

        hay_evidencia = bool(evidencias) or ref_ds is not None

        if con_evidencia and not hay_evidencia:
            raise ValueError(
                "No se puede marcar una confirmación con evidencia "
                "sin aportar evidencias o una referencia de datasheet."
            )

        estado_objetivo = (
            "confirmado_con_evidencia"
            if hay_evidencia
            else "confirmado_por_usuario"
        )

        ahora = self._fecha_actual()

        with self.lock:

            anterior = copy.deepcopy(
                self.identificaciones.get(sensor_id)
            )

            if anterior is None:

                registro = {
                    "sensor_id": sensor_id,
                    "estado": estado_objetivo,
                    "identificacion_confirmada": None,
                    "fecha_creacion": ahora,
                    "fecha_actualizacion": ahora,
                    "analisis_actual": None,
                    "historial_analisis": []
                }

            else:

                registro = copy.deepcopy(
                    anterior
                )

            confirmacion = {
                "datos": copy.deepcopy(
                    identificacion
                ),
                "confirmado_por": confirmado_por.strip(),
                "fecha": ahora
            }

            if ref_ds is not None:
                confirmacion["referencia_datasheet"] = ref_ds

            if evidencias:
                confirmacion["evidencias"] = copy.deepcopy(evidencias)

            registro["identificacion_confirmada"] = confirmacion
            registro["estado"] = estado_objetivo
            registro["fecha_actualizacion"] = ahora

            self.identificaciones[sensor_id] = registro

            try:

                self._guardar_datos()

            except Exception:

                if anterior is None:
                    self.identificaciones.pop(sensor_id, None)
                else:
                    self.identificaciones[sensor_id] = anterior
                raise

        self.logger.info(
            "Identificación confirmada (%s) para %s.",
            estado_objetivo,
            sensor_id
        )

        return copy.deepcopy(registro)

    # --------------------------------------------------
    # REVOCAR CONFIRMACIÓN (CAMBIO DE SENSOR FÍSICO)
    # --------------------------------------------------

    def revocar_confirmacion(self, sensor_id):

        sensor_id = self._normalizar_id(
            sensor_id
        )

        with self.lock:

            anterior = copy.deepcopy(
                self.identificaciones.get(sensor_id)
            )

            if anterior is None:
                return False

            registro = copy.deepcopy(anterior)
            registro["identificacion_confirmada"] = None
            registro["estado"] = (
                "hipotesis_ia"
                if isinstance(registro.get("analisis_actual"), dict)
                else "sin_confirmar"
            )
            registro["fecha_actualizacion"] = self._fecha_actual()

            self.identificaciones[sensor_id] = registro

            try:
                self._guardar_datos()
            except Exception:
                self.identificaciones[sensor_id] = anterior
                raise

        self.logger.info(
            "Confirmación revocada para el sensor %s.",
            sensor_id
        )

        return True

    # --------------------------------------------------
    # OBTENER IDENTIFICACIÓN Y ESTADOS
    # --------------------------------------------------

    def obtener_identificacion(self, sensor_id):

        sensor_id = self._normalizar_id(
            sensor_id
        )

        with self.lock:

            registro = self.identificaciones.get(
                sensor_id
            )

            if registro is None:
                return None

            return copy.deepcopy(registro)

    def esta_confirmado(self, sensor_id):

        # Una entrada GPIO/canal nunca acredita la identidad de un sensor,
        # aunque exista un registro antiguo con ese nombre.
        if self._es_canal(sensor_id):
            return False

        registro = self.obtener_identificacion(
            sensor_id
        )

        if registro is None:
            return False

        return (
            registro.get("estado") in self.ESTADOS_CONFIRMADOS
            and isinstance(registro.get("identificacion_confirmada"), dict)
        )

    def obtener_resumen_estados(self):

        with self.lock:

            resumen = {
                "total": len(self.identificaciones),
                "confirmados": 0,
                "hipotesis_ia": 0,
                "sensores": {}
            }

            for sensor_id, registro in self.identificaciones.items():
                if not isinstance(registro, dict):
                    continue
                estado = registro.get("estado", "desconocido")
                confirmado = estado in self.ESTADOS_CONFIRMADOS
                if confirmado:
                    resumen["confirmados"] += 1
                else:
                    resumen["hipotesis_ia"] += 1

                resumen["sensores"][sensor_id] = {
                    "estado": estado,
                    "confirmado": confirmado,
                    "fecha_actualizacion": registro.get("fecha_actualizacion")
                }

            return resumen

    # --------------------------------------------------
    # OBTENER ANÁLISIS ACTUAL
    # --------------------------------------------------

    def obtener_analisis_actual(self, sensor_id):

        registro = self.obtener_identificacion(
            sensor_id
        )

        if registro is None:
            return None

        return copy.deepcopy(
            registro.get("analisis_actual")
        )

    # --------------------------------------------------
    # OBTENER IDENTIFICACIÓN CONFIRMADA
    # --------------------------------------------------

    def obtener_identificacion_confirmada(self, sensor_id):

        registro = self.obtener_identificacion(
            sensor_id
        )

        if registro is None:
            return None

        return copy.deepcopy(
            registro.get("identificacion_confirmada")
        )

    # --------------------------------------------------
    # OBTENER TODAS LAS IDENTIFICACIONES
    # --------------------------------------------------

    def obtener_identificaciones(self):

        with self.lock:

            return copy.deepcopy(
                self.identificaciones
            )

    # --------------------------------------------------
    # GENERAR CONTEXTO PARA GEMINI
    # --------------------------------------------------

    def obtener_contexto_ia(
        self,
        sensor_id=None
    ):

        with self.lock:

            if sensor_id is not None:

                sensor_id = self._normalizar_id(
                    sensor_id
                )

                registro = self.identificaciones.get(
                    sensor_id
                )

                registros = (
                    {
                        sensor_id: copy.deepcopy(registro)
                    }
                    if registro is not None
                    else {}
                )

            else:

                registros = copy.deepcopy(
                    self.identificaciones
                )

        if not registros:

            return (
                "No existen identificaciones anteriores "
                "en la base de conocimiento."
            )

        lineas = [
            "BASE DE CONOCIMIENTO DE SENSORES",
            "",
            "REGLAS IMPORTANTES:",
            "- Las hipótesis de IA no son identificaciones físicas confirmadas.",
            "- Una identificación confirmada debe conservar su estado.",
            "- Los datos recibidos del dispositivo son evidencia, no necesariamente una prueba del modelo físico.",
            "- No se debe confundir el método de adquisición con la magnitud física.",
            ""
        ]

        for identificador, registro in registros.items():

            if not isinstance(registro, dict):
                continue

            lineas.append(
                "=" * 45
            )

            lineas.append(
                f"SENSOR: {identificador}"
            )

            lineas.append(
                "Estado: "
                + str(
                    registro.get(
                        "estado",
                        "desconocido"
                    )
                )
            )

            confirmacion = registro.get(
                "identificacion_confirmada"
            )

            if isinstance(confirmacion, dict):

                lineas.append(
                    "IDENTIFICACIÓN CONFIRMADA:"
                )

                lineas.append(
                    json.dumps(
                        confirmacion.get("datos", {}),
                        ensure_ascii=False,
                        default=str
                    )
                )

                if confirmacion.get("referencia_datasheet"):
                    lineas.append(
                        "Datasheet vinculado: "
                        + str(confirmacion.get("referencia_datasheet"))
                    )

                lineas.append(
                    "Confirmado por: "
                    + str(
                        confirmacion.get("confirmado_por")
                    )
                )

                lineas.append(
                    "Fecha de confirmación: "
                    + str(
                        confirmacion.get("fecha")
                    )
                )

            else:

                lineas.append(
                    "Identificación física confirmada: No."
                )

            analisis = registro.get(
                "analisis_actual"
            )

            if isinstance(analisis, dict):

                lineas.append("")
                lineas.append("ANÁLISIS ACTUAL:")

                lineas.append(
                    "Fecha: "
                    + str(analisis.get("fecha"))
                )

                lineas.append(
                    "Origen: "
                    + str(analisis.get("origen"))
                )

                lineas.append(
                    "Modelo de IA: "
                    + str(analisis.get("modelo_ia"))
                )

                lineas.append(
                    "Resultado:"
                )

                lineas.append(
                    str(
                        analisis.get(
                            "analisis",
                            "Sin análisis"
                        )
                    )
                )

                lineas.append(
                    "Datos utilizados:"
                )

                lineas.append(
                    json.dumps(
                        analisis.get(
                            "datos_sensor",
                            {}
                        ),
                        ensure_ascii=False,
                        default=str
                    )
                )

                lineas.append(
                    "Evidencias adicionales:"
                )

                lineas.append(
                    json.dumps(
                        analisis.get(
                            "evidencias",
                            []
                        ),
                        ensure_ascii=False,
                        default=str
                    )
                )

            historial = registro.get(
                "historial_analisis",
                []
            )

            if isinstance(historial, list) and historial:

                lineas.append("")
                lineas.append(
                    "ANÁLISIS ANTERIORES:"
                )

                for anterior in historial[-5:]:

                    if not isinstance(anterior, dict):
                        continue

                    lineas.append(
                        "- Fecha: "
                        + str(anterior.get("fecha"))
                        + " | Origen: "
                        + str(anterior.get("origen"))
                    )

                    lineas.append(
                        "  Resultado: "
                        + str(
                            anterior.get(
                                "analisis",
                                "Sin resultado"
                            )
                        )
                    )

            lineas.append("")

        return "\n".join(lineas)

    # --------------------------------------------------
    # ELIMINAR IDENTIFICACIÓN
    # --------------------------------------------------

    def eliminar_identificacion(self, sensor_id):

        sensor_id = self._normalizar_id(
            sensor_id
        )

        with self.lock:

            anterior = self.identificaciones.pop(
                sensor_id,
                None
            )

            if anterior is None:
                return False

            try:

                self._guardar_datos()

            except Exception:

                self.identificaciones[sensor_id] = anterior
                raise

        self.logger.info(
            "Identificación eliminada: %s.",
            sensor_id
        )

        return True

    # --------------------------------------------------
    # CERRAR
    # --------------------------------------------------

    def cerrar(self):

        self.logger.info(
            "IdentificadorSensores cerrado correctamente."
        )