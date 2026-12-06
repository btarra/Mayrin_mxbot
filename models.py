from __future__ import annotations

from dataclasses import asdict, dataclass, field, is_dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Optional
from uuid import uuid4


# ======================================================
# UTILIDADES
# ======================================================

def fecha_actual() -> datetime:
    """Devuelve una fecha consciente de zona horaria (UTC)."""
    return datetime.now(timezone.utc)


def _validar_texto(
    valor: Any,
    nombre: str,
    *,
    permitir_vacio: bool = False,
    permitir_none: bool = False,
) -> Optional[str]:
    if valor is None and permitir_none:
        return None
    if not isinstance(valor, str):
        raise TypeError(f"{nombre} debe ser texto.")
    valor = valor.strip()
    if not valor and not permitir_vacio:
        raise ValueError(f"{nombre} no puede estar vacío.")
    return valor


def _validar_fecha(valor: datetime, nombre: str) -> None:
    if not isinstance(valor, datetime):
        raise TypeError(f"{nombre} debe ser datetime.")


def _validar_booleano_opcional(valor: Optional[bool], nombre: str) -> None:
    if valor is not None and not isinstance(valor, bool):
        raise TypeError(f"{nombre} debe ser booleano o None.")


def a_dict(objeto: Any) -> dict[str, Any]:
    """
    Convierte un modelo o una estructura anidada en datos serializables.
    Las fechas se representan mediante ISO 8601 y los enums por su valor.
    """
    def convertir(valor: Any) -> Any:
        if isinstance(valor, datetime):
            return valor.isoformat()
        if isinstance(valor, Enum):
            return valor.value
        if is_dataclass(valor):
            return {k: convertir(v) for k, v in asdict(valor).items()}
        if isinstance(valor, dict):
            return {str(k): convertir(v) for k, v in valor.items()}
        if isinstance(valor, (list, tuple)):
            return [convertir(v) for v in valor]
        return valor

    if not is_dataclass(objeto):
        raise TypeError("a_dict requiere una instancia de dataclass.")
    return convertir(objeto)


# ======================================================
# ENUMERACIONES
# ======================================================

class EstadoConexion(str, Enum):
    DESCONOCIDO = "desconocido"
    CONECTADO = "conectado"
    DESCONECTADO = "desconectado"


class EstadoIdentificacion(str, Enum):
    SIN_IDENTIFICAR = "sin_identificar"
    PROBABLE = "probable"
    CONFIRMADA = "confirmada"
    CONTRADICTORIA = "contradictoria"


class EstadoValidacionConversion(str, Enum):
    NO_VERIFICADA = "no_verificada"
    PROVISIONAL = "provisional"
    VERIFICADA = "verificada"
    FUERA_DE_RANGO = "fuera_de_rango"


# ======================================================
# USUARIO
# ======================================================

@dataclass
class Usuario:
    id: str
    nombre: str = "Usuario"
    plataforma: str = "desconocida"
    es_administrador: bool = False
    activo: bool = True
    fecha_registro: datetime = field(default_factory=fecha_actual)

    def __post_init__(self) -> None:
        self.id = _validar_texto(self.id, "El identificador del usuario")
        if not isinstance(self.nombre, str):
            self.nombre = str(self.nombre)
        if not isinstance(self.plataforma, str):
            self.plataforma = str(self.plataforma)
        if not isinstance(self.es_administrador, bool):
            raise TypeError("El estado de administrador debe ser booleano.")
        if not isinstance(self.activo, bool):
            raise TypeError("El estado activo debe ser booleano.")
        _validar_fecha(self.fecha_registro, "La fecha de registro")


# ======================================================
# MENSAJE
# ======================================================

@dataclass
class Mensaje:
    usuario_id: str
    contenido: str
    rol: str = "user"
    plataforma: str = "desconocida"
    fecha: datetime = field(default_factory=fecha_actual)

    def __post_init__(self) -> None:
        self.usuario_id = _validar_texto(
            self.usuario_id, "El identificador del usuario"
        )
        if not isinstance(self.contenido, str):
            raise TypeError("El contenido debe ser texto.")
        if self.rol not in ("user", "assistant", "system"):
            raise ValueError("Rol de mensaje no válido.")
        if not isinstance(self.plataforma, str):
            self.plataforma = str(self.plataforma)
        _validar_fecha(self.fecha, "La fecha del mensaje")


# ======================================================
# RESPUESTA DE IA
# ======================================================

@dataclass
class RespuestaIA:
    contenido: str
    modelo: str
    exitosa: bool = True
    error: Optional[str] = None
    fecha: datetime = field(default_factory=fecha_actual)

    def __post_init__(self) -> None:
        if not isinstance(self.contenido, str):
            raise TypeError("El contenido de la respuesta debe ser texto.")
        if not isinstance(self.modelo, str):
            raise TypeError("El modelo de IA debe ser texto.")
        if not isinstance(self.exitosa, bool):
            raise TypeError("El estado de éxito debe ser booleano.")
        if self.error is not None and not isinstance(self.error, str):
            raise TypeError("El error debe ser texto o None.")
        _validar_fecha(self.fecha, "La fecha de respuesta")
        if self.exitosa and self.error:
            raise ValueError("Una respuesta exitosa no debe contener un error.")


# ======================================================
# DISPOSITIVO DE ADQUISICIÓN
# ======================================================

@dataclass
class Dispositivo:
    dispositivo_id: str
    nombre: str = "Dispositivo"
    fabricante: Optional[str] = None
    modelo: Optional[str] = None
    plataforma: str = "desconocida"
    firmware_version: Optional[str] = None
    activo: bool = True
    metadata: dict[str, Any] = field(default_factory=dict)
    fecha_registro: datetime = field(default_factory=fecha_actual)

    def __post_init__(self) -> None:
        self.dispositivo_id = _validar_texto(
            self.dispositivo_id, "El identificador del dispositivo"
        )
        self.nombre = _validar_texto(self.nombre, "El nombre del dispositivo")
        for campo in ("fabricante", "modelo", "firmware_version"):
            setattr(
                self,
                campo,
                _validar_texto(
                    getattr(self, campo), campo, permitir_none=True
                ),
            )
        self.plataforma = _validar_texto(self.plataforma, "La plataforma")
        if not isinstance(self.activo, bool):
            raise TypeError("activo debe ser booleano.")
        if not isinstance(self.metadata, dict):
            raise TypeError("metadata del dispositivo debe ser un diccionario.")
        self.metadata = dict(self.metadata)
        _validar_fecha(self.fecha_registro, "La fecha de registro")


# ======================================================
# CANAL DE ADQUISICIÓN
# ======================================================

@dataclass
class CanalSensor:
    canal_id: str
    dispositivo_id: str
    interfaz: str = "desconocida"
    pin: Optional[int] = None
    tipo_lectura: str = "desconocida"
    unidad_lectura: Optional[str] = None
    activo: bool = True
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.canal_id = _validar_texto(self.canal_id, "El identificador del canal")
        self.dispositivo_id = _validar_texto(
            self.dispositivo_id, "El identificador del dispositivo"
        )
        self.interfaz = _validar_texto(self.interfaz, "La interfaz")
        self.tipo_lectura = _validar_texto(
            self.tipo_lectura, "El tipo de lectura"
        )
        self.unidad_lectura = _validar_texto(
            self.unidad_lectura, "La unidad de lectura", permitir_none=True
        )
        if self.pin is not None and (
            not isinstance(self.pin, int) or isinstance(self.pin, bool) or self.pin < 0
        ):
            raise ValueError("pin debe ser un entero no negativo o None.")
        if not isinstance(self.activo, bool):
            raise TypeError("activo del canal debe ser booleano.")
        if not isinstance(self.metadata, dict):
            raise TypeError("metadata del canal debe ser un diccionario.")
        self.metadata = dict(self.metadata)


# ======================================================
# SENSOR FÍSICO
# ======================================================

@dataclass
class SensorFisico:
    sensor_id: str
    nombre: str = "Sensor sin nombre"
    fabricante: Optional[str] = None
    modelo: Optional[str] = None
    numero_serie: Optional[str] = None
    magnitud: Optional[str] = None
    estado_identificacion: EstadoIdentificacion = (
        EstadoIdentificacion.SIN_IDENTIFICAR
    )
    documentacion: list[dict[str, Any]] = field(default_factory=list)
    evidencias: list[dict[str, Any]] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    fecha_registro: datetime = field(default_factory=fecha_actual)

    def __post_init__(self) -> None:
        self.sensor_id = _validar_texto(
            self.sensor_id, "El identificador físico del sensor"
        )
        self.nombre = _validar_texto(self.nombre, "El nombre del sensor")
        for campo in ("fabricante", "modelo", "numero_serie", "magnitud"):
            setattr(
                self,
                campo,
                _validar_texto(
                    getattr(self, campo), campo, permitir_none=True
                ),
            )
        if isinstance(self.estado_identificacion, str):
            try:
                self.estado_identificacion = EstadoIdentificacion(
                    self.estado_identificacion
                )
            except ValueError as exc:
                raise ValueError("Estado de identificación no válido.") from exc
        if not isinstance(self.estado_identificacion, EstadoIdentificacion):
            raise TypeError("estado_identificacion no es válido.")
        if not isinstance(self.documentacion, list):
            raise TypeError("documentacion debe ser una lista.")
        if not isinstance(self.evidencias, list):
            raise TypeError("evidencias debe ser una lista.")
        if not isinstance(self.metadata, dict):
            raise TypeError("metadata del sensor debe ser un diccionario.")
        self.documentacion = [dict(x) for x in self.documentacion]
        self.evidencias = [dict(x) for x in self.evidencias]
        self.metadata = dict(self.metadata)
        _validar_fecha(self.fecha_registro, "La fecha de registro del sensor")


# ======================================================
# LECTURA / ESTADO DEL SENSOR
# ======================================================

@dataclass
class EstadoSensor:
    """
    Representa una lectura adquirida, no la identidad del canal ni del sensor.

    Compatibilidad: se conservan los primeros campos y su orden posicional
    (sensor_id, tipo, valor, unidad, fecha, valido, metadata). Para el nuevo
    flujo se deben informar dispositivo_id y canal_id. sensor_id puede ser None
    hasta que se identifique el componente físico.
    """

    sensor_id: Optional[str] = None
    tipo: str = "lectura_desconocida"
    valor: Any = None
    unidad: Optional[str] = None
    fecha: datetime = field(default_factory=fecha_actual)
    valido: Optional[bool] = None
    metadata: dict[str, Any] = field(default_factory=dict)

    dispositivo_id: Optional[str] = None
    canal_id: Optional[str] = None
    lectura_id: str = field(default_factory=lambda: str(uuid4()))

    def __post_init__(self) -> None:
        self.sensor_id = _validar_texto(
            self.sensor_id, "El identificador físico del sensor",
            permitir_none=True,
        )
        self.dispositivo_id = _validar_texto(
            self.dispositivo_id, "El identificador del dispositivo",
            permitir_none=True,
        )
        self.canal_id = _validar_texto(
            self.canal_id, "El identificador del canal",
            permitir_none=True,
        )
        self.lectura_id = _validar_texto(
            self.lectura_id, "El identificador de la lectura"
        )
        self.tipo = _validar_texto(
            self.tipo, "El tipo de lectura"
        )
        self.unidad = _validar_texto(
            self.unidad, "La unidad", permitir_none=True
        )
        _validar_fecha(self.fecha, "La fecha de la lectura")
        _validar_booleano_opcional(self.valido, "valido")

        if not isinstance(self.metadata, dict):
            raise TypeError("metadata debe ser un diccionario.")
        self.metadata = dict(self.metadata)

        # Estos campos describen condiciones distintas de la validez numérica.
        for campo in ("sensor_presente", "senal_valida"):
            if campo in self.metadata:
                _validar_booleano_opcional(
                    self.metadata[campo], f"metadata['{campo}']"
                )


# ======================================================
# ESTADO DE CONEXIÓN
# ======================================================

@dataclass
class EstadoConexionSensor:
    dispositivo_id: str
    canal_id: str
    estado: EstadoConexion = EstadoConexion.DESCONOCIDO
    sensor_id: Optional[str] = None
    fecha_comprobacion: datetime = field(default_factory=fecha_actual)
    muestras_consecutivas: int = 0
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.dispositivo_id = _validar_texto(
            self.dispositivo_id, "El identificador del dispositivo"
        )
        self.canal_id = _validar_texto(
            self.canal_id, "El identificador del canal"
        )
        self.sensor_id = _validar_texto(
            self.sensor_id, "El identificador físico del sensor",
            permitir_none=True,
        )
        if isinstance(self.estado, str):
            try:
                self.estado = EstadoConexion(self.estado)
            except ValueError as exc:
                raise ValueError("Estado de conexión no válido.") from exc
        if not isinstance(self.estado, EstadoConexion):
            raise TypeError("estado debe ser EstadoConexion.")
        _validar_fecha(self.fecha_comprobacion, "fecha_comprobacion")
        if (
            not isinstance(self.muestras_consecutivas, int)
            or isinstance(self.muestras_consecutivas, bool)
            or self.muestras_consecutivas < 0
        ):
            raise ValueError("muestras_consecutivas debe ser un entero >= 0.")
        if not isinstance(self.metadata, dict):
            raise TypeError("metadata de conexión debe ser un diccionario.")
        self.metadata = dict(self.metadata)


# ======================================================
# EVENTOS DE SENSOR
# ======================================================

@dataclass
class EventoSensor:
    evento: str
    dispositivo_id: str
    canal_id: str
    sensor_id: Optional[str] = None
    estado_conexion: EstadoConexion = EstadoConexion.DESCONOCIDO
    timestamp: datetime = field(default_factory=fecha_actual)
    evento_id: str = field(default_factory=lambda: str(uuid4()))
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.evento = _validar_texto(self.evento, "El nombre del evento")
        self.dispositivo_id = _validar_texto(
            self.dispositivo_id, "El identificador del dispositivo"
        )
        self.canal_id = _validar_texto(
            self.canal_id, "El identificador del canal"
        )
        self.sensor_id = _validar_texto(
            self.sensor_id, "El identificador físico del sensor",
            permitir_none=True,
        )
        self.evento_id = _validar_texto(self.evento_id, "El identificador del evento")
        if isinstance(self.estado_conexion, str):
            try:
                self.estado_conexion = EstadoConexion(self.estado_conexion)
            except ValueError as exc:
                raise ValueError("estado_conexion no válido.") from exc
        if not isinstance(self.estado_conexion, EstadoConexion):
            raise TypeError("estado_conexion debe ser EstadoConexion.")
        _validar_fecha(self.timestamp, "timestamp")
        if not isinstance(self.metadata, dict):
            raise TypeError("metadata del evento debe ser un diccionario.")
        self.metadata = dict(self.metadata)


# ======================================================
# PERFIL DE CONVERSIÓN
# ======================================================

@dataclass
class PerfilConversion:
    magnitud: str
    unidad_entrada: str
    unidad_salida: str
    modelo_conversion: str
    ecuacion: str
    parametros: dict[str, Any] = field(default_factory=dict)
    fuente: Optional[str] = None
    estado_calibracion: str = "pendiente"
    estado_validacion: EstadoValidacionConversion = (
        EstadoValidacionConversion.NO_VERIFICADA
    )
    rango_minimo: Optional[float] = None
    rango_maximo: Optional[float] = None
    incertidumbre: Optional[float] = None
    version: str = "1.0"
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for campo in (
            "magnitud", "unidad_entrada", "unidad_salida",
            "modelo_conversion", "ecuacion", "estado_calibracion", "version",
        ):
            setattr(self, campo, _validar_texto(getattr(self, campo), campo))
        self.fuente = _validar_texto(
            self.fuente, "fuente", permitir_none=True
        )
        if not isinstance(self.parametros, dict):
            raise TypeError("parametros debe ser un diccionario.")
        self.parametros = dict(self.parametros)
        if isinstance(self.estado_validacion, str):
            try:
                self.estado_validacion = EstadoValidacionConversion(
                    self.estado_validacion
                )
            except ValueError as exc:
                raise ValueError("estado_validacion no válido.") from exc
        if not isinstance(
            self.estado_validacion, EstadoValidacionConversion
        ):
            raise TypeError("estado_validacion no es válido.")
        for campo in ("rango_minimo", "rango_maximo", "incertidumbre"):
            valor = getattr(self, campo)
            if valor is not None and (
                not isinstance(valor, (int, float)) or isinstance(valor, bool)
            ):
                raise TypeError(f"{campo} debe ser numérico o None.")
        if (
            self.rango_minimo is not None
            and self.rango_maximo is not None
            and self.rango_minimo > self.rango_maximo
        ):
            raise ValueError("rango_minimo no puede superar rango_maximo.")
        if self.incertidumbre is not None and self.incertidumbre < 0:
            raise ValueError("La incertidumbre no puede ser negativa.")
        if not isinstance(self.metadata, dict):
            raise TypeError("metadata del perfil debe ser un diccionario.")
        self.metadata = dict(self.metadata)


# ======================================================
# RESULTADO DE CONVERSIÓN
# ======================================================

@dataclass
class ResultadoConversion:
    lectura_id: str
    sensor_id: Optional[str]
    magnitud: str
    valor_entrada: float
    unidad_entrada: str
    valor_resultado: Optional[float]
    unidad_resultado: str
    perfil_version: str
    estado_validacion: EstadoValidacionConversion
    incertidumbre: Optional[float] = None
    fuente: Optional[str] = None
    fecha: datetime = field(default_factory=fecha_actual)
    observaciones: Optional[str] = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.lectura_id = _validar_texto(self.lectura_id, "lectura_id")
        self.sensor_id = _validar_texto(
            self.sensor_id, "sensor_id", permitir_none=True
        )
        for campo in (
            "magnitud", "unidad_entrada", "unidad_resultado", "perfil_version"
        ):
            setattr(self, campo, _validar_texto(getattr(self, campo), campo))
        for campo in ("valor_entrada", "valor_resultado", "incertidumbre"):
            valor = getattr(self, campo)
            if valor is not None and (
                not isinstance(valor, (int, float)) or isinstance(valor, bool)
            ):
                raise TypeError(f"{campo} debe ser numérico o None.")
        if self.incertidumbre is not None and self.incertidumbre < 0:
            raise ValueError("La incertidumbre no puede ser negativa.")
        if isinstance(self.estado_validacion, str):
            try:
                self.estado_validacion = EstadoValidacionConversion(
                    self.estado_validacion
                )
            except ValueError as exc:
                raise ValueError("estado_validacion no válido.") from exc
        if not isinstance(
            self.estado_validacion, EstadoValidacionConversion
        ):
            raise TypeError("estado_validacion no es válido.")
        self.fuente = _validar_texto(
            self.fuente, "fuente", permitir_none=True
        )
        self.observaciones = _validar_texto(
            self.observaciones, "observaciones", permitir_none=True,
            permitir_vacio=True,
        )
        _validar_fecha(self.fecha, "fecha del resultado")
        if not isinstance(self.metadata, dict):
            raise TypeError("metadata del resultado debe ser un diccionario.")
        self.metadata = dict(self.metadata)


# ======================================================
# ALIAS DE COMPATIBILIDAD
# ======================================================

# Permite usar un nombre más explícito en código nuevo sin romper imports
# que ya utilicen EstadoSensor.
LecturaSensor = EstadoSensor
