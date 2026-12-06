import copy
import hashlib
import ipaddress
import json
import logging
import os
import re
import socket
import tempfile
import threading

from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse, urlunparse

import requests
from pypdf import PdfReader


class DatasheetManager:

    VERSION = 1
    USER_AGENT = "Mayrin-DatasheetManager/1.0"

    MAX_REDIRECCIONES = 5
    MAX_URL = 2048
    MAX_REFERENCIA = 128
    MAX_PAGINAS = 2000
    MAX_CARACTERES_EXTRAIDOS = 5_000_000

    CODIGOS_REDIRECCION = {301, 302, 303, 307, 308}

    def __init__(self, config):

        self.config = config or {}

        self.config_datasheets = self.config.get(
            "datasheets",
            {}
        )

        self.habilitado = self.config_datasheets.get(
            "habilitado",
            True
        )

        base_dir = Path(__file__).resolve().parent

        self.directorio = Path(
            self.config_datasheets.get(
                "directorio",
                base_dir / "datasheets"
            )
        ).expanduser()

        if not self.directorio.is_absolute():
            self.directorio = (base_dir / self.directorio).resolve()
        else:
            self.directorio = self.directorio.resolve()

        self.directorio_perfiles = Path(
            self.config_datasheets.get(
                "directorio_perfiles",
                self.directorio / "perfiles"
            )
        ).expanduser()

        if not self.directorio_perfiles.is_absolute():
            self.directorio_perfiles = (
                self.directorio / self.directorio_perfiles
            ).resolve()
        else:
            self.directorio_perfiles = (
                self.directorio_perfiles.resolve()
            )

        self.directorio_pdf = (
            self.directorio / "pdf"
        ).resolve()

        self.directorio_cache = (
            self.directorio / "cache"
        ).resolve()

        self.timeout = max(
            5,
            int(
                self.config_datasheets.get(
                    "timeout",
                    30
                )
            )
        )

        self.tamano_maximo = (
            max(
                1,
                int(
                    self.config_datasheets.get(
                        "tamano_maximo_mb",
                        25
                    )
                )
            ) * 1024 * 1024
        )

        self.max_paginas = max(
            1,
            int(
                self.config_datasheets.get(
                    "max_paginas",
                    self.MAX_PAGINAS
                )
            )
        )

        self.max_caracteres_extraidos = max(
            1000,
            int(
                self.config_datasheets.get(
                    "max_caracteres_extraidos",
                    self.MAX_CARACTERES_EXTRAIDOS
                )
            )
        )

        self.archivo_indice = (
            self.directorio / "indice_datasheets.json"
        )

        self.logger = logging.getLogger(
            "Mayrin.DatasheetManager"
        )

        self._lock = threading.RLock()

        # Se evita utilizar proxies definidos automáticamente por el
        # entorno, ya que podrían alterar el destino efectivo de la petición.
        self.session = requests.Session()
        self.session.trust_env = False

        self.session.headers.update({
            "User-Agent": self.USER_AGENT,
            "Accept": "application/pdf,application/octet-stream"
        })

        self.documentos = {}

        self._preparar_directorios()
        self._cargar_indice()

        self.logger.info(
            "DatasheetManager iniciado. Documentos: %s",
            len(self.documentos)
        )

    # --------------------------------------------------
    # FECHAS
    # --------------------------------------------------

    @staticmethod
    def _fecha_actual():

        return datetime.now(
            timezone.utc
        ).isoformat()

    # --------------------------------------------------
    # DIRECTORIOS
    # --------------------------------------------------

    def _preparar_directorios(self):

        for directorio in (
            self.directorio,
            self.directorio_pdf,
            self.directorio_perfiles,
            self.directorio_cache
        ):

            directorio.mkdir(
                parents=True,
                exist_ok=True
            )

    # --------------------------------------------------
    # NORMALIZAR REFERENCIAS
    # --------------------------------------------------

    @staticmethod
    def _normalizar_referencia(referencia):

        if not isinstance(referencia, str):
            raise TypeError(
                "La referencia debe ser una cadena."
            )

        referencia = referencia.strip()

        if not referencia:
            raise ValueError(
                "La referencia del sensor está vacía."
            )

        if len(referencia) > DatasheetManager.MAX_REFERENCIA:
            raise ValueError(
                "La referencia supera la longitud permitida."
            )

        return referencia

    @staticmethod
    def _nombre_seguro(texto):

        texto = re.sub(
            r"[^a-zA-Z0-9_.-]+",
            "_",
            texto.strip()
        )

        return texto.strip("._-")[:80] or "sensor"

    def _nombre_archivo(self, referencia):

        # El hash evita colisiones entre referencias que se normalicen
        # al mismo nombre seguro.
        nombre = self._nombre_seguro(referencia)
        identificador = hashlib.sha256(
            referencia.encode("utf-8")
        ).hexdigest()[:12]

        return f"{nombre}_{identificador}.pdf"

    def _nombre_archivo_perfil(self, clave):

        nombre = self._nombre_seguro(clave)
        identificador = hashlib.sha256(
            clave.strip().lower().encode("utf-8")
        ).hexdigest()[:12]

        return f"{nombre}_{identificador}.json"

    # --------------------------------------------------
    # VALIDACIÓN DE RUTAS DEL ÍNDICE Y PERFILES
    # --------------------------------------------------

    @staticmethod
    def _esta_dentro_de(ruta, directorio):

        try:
            ruta.resolve().relative_to(
                directorio.resolve()
            )
            return True

        except (
            OSError,
            ValueError
        ):
            return False

    def _ruta_documento_segura(self, documento):

        if not isinstance(documento, dict):
            raise ValueError(
                "El registro del documento no es válido."
            )

        archivo = documento.get("archivo")
        ruta_registrada = documento.get("ruta")

        if isinstance(archivo, str) and archivo.strip():

            # Solo se acepta un nombre de archivo, nunca una ruta.
            if Path(archivo).name != archivo:
                raise ValueError(
                    "El nombre del archivo del índice no es seguro."
                )

            ruta = (
                self.directorio_pdf / archivo
            ).resolve()

        elif isinstance(ruta_registrada, str) and ruta_registrada.strip():

            ruta = Path(
                ruta_registrada
            ).expanduser().resolve()

        else:

            raise ValueError(
                "El registro no contiene una ruta válida."
            )

        if not self._esta_dentro_de(
            ruta,
            self.directorio_pdf
        ):

            raise ValueError(
                "La ruta del documento está fuera del directorio permitido."
            )

        return ruta

    def _ruta_perfil_segura(self, clave):

        clave_limpia = self._normalizar_referencia(clave)
        nombre_archivo = self._nombre_archivo_perfil(clave_limpia)
        ruta = (self.directorio_perfiles / nombre_archivo).resolve()

        if not self._esta_dentro_de(
            ruta,
            self.directorio_perfiles
        ):
            raise ValueError(
                "La ruta del perfil técnico está fuera del directorio permitido."
            )

        return ruta

    # --------------------------------------------------
    # CARGAR ÍNDICE
    # --------------------------------------------------

    def _cargar_indice(self):

        if not self.archivo_indice.exists():
            self.documentos = {}
            return

        try:

            with self.archivo_indice.open(
                "r",
                encoding="utf-8"
            ) as archivo:

                datos = json.load(archivo)

            if not isinstance(datos, dict):
                raise ValueError(
                    "El índice debe contener un objeto JSON."
                )

            documentos = datos.get(
                "documentos",
                {}
            )

            if not isinstance(documentos, dict):
                raise ValueError(
                    "El índice de documentos no es válido."
                )

            validos = {}

            for referencia, documento in documentos.items():

                if not isinstance(referencia, str):
                    continue

                referencia = referencia.strip()

                if (
                    not referencia
                    or len(referencia) > self.MAX_REFERENCIA
                    or not isinstance(documento, dict)
                ):
                    continue

                try:
                    ruta = self._ruta_documento_segura(documento)
                except (ValueError, OSError):
                    self.logger.warning(
                        "Se ignoró una ruta no válida en el índice: %s",
                        referencia
                    )
                    continue

                registro = copy.deepcopy(documento)
                registro["referencia"] = referencia
                registro["ruta"] = str(ruta)

                if not registro.get("archivo"):
                    registro["archivo"] = ruta.name

                validos[referencia] = registro

            self.documentos = validos

        except Exception:

            self.logger.exception(
                "No se pudo cargar el índice de datasheets."
            )

            self.documentos = {}

    # --------------------------------------------------
    # GUARDAR ÍNDICE
    # --------------------------------------------------

    def _guardar_indice(self):

        datos = {
            "version": self.VERSION,
            "actualizado": self._fecha_actual(),
            "documentos": self.documentos
        }

        temporal = None

        try:

            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(self.directorio),
                prefix="indice_datasheets.",
                suffix=".tmp",
                delete=False
            ) as archivo:

                temporal = Path(archivo.name)

                json.dump(
                    datos,
                    archivo,
                    ensure_ascii=False,
                    indent=4,
                    allow_nan=False
                )

                archivo.flush()
                os.fsync(archivo.fileno())

            os.replace(
                temporal,
                self.archivo_indice
            )

            return True

        except Exception:

            if temporal is not None:

                try:
                    temporal.unlink(missing_ok=True)
                except OSError:
                    self.logger.warning(
                        "No se pudo eliminar el índice temporal."
                    )

            self.logger.exception(
                "No se pudo guardar el índice."
            )

            return False

    # --------------------------------------------------
    # VALIDAR URL Y DESTINO
    # --------------------------------------------------

    @staticmethod
    def _validar_url(url):

        if not isinstance(url, str):
            raise TypeError(
                "La URL debe ser una cadena."
            )

        url = url.strip()

        if not url or len(url) > DatasheetManager.MAX_URL:
            raise ValueError(
                "La URL está vacía o supera la longitud permitida."
            )

        parsed = urlparse(url)

        if parsed.scheme.lower() != "https":
            raise ValueError(
                "Solo se permiten direcciones HTTPS."
            )

        if not parsed.hostname:
            raise ValueError(
                "La URL no contiene un dominio válido."
            )

        if parsed.username or parsed.password:
            raise ValueError(
                "No se permiten credenciales dentro de la URL."
            )

        try:
            puerto = parsed.port
        except ValueError as error:
            raise ValueError(
                "El puerto de la URL no es válido."
            ) from error

        if puerto not in (None, 443):
            raise ValueError(
                "No se permiten puertos personalizados."
            )

        if parsed.fragment:
            parsed = parsed._replace(fragment="")
            url = urlunparse(parsed)

        return url

    @staticmethod
    def _validar_destino_publico(url):

        url = DatasheetManager._validar_url(url)
        parsed = urlparse(url)
        hostname = parsed.hostname

        if not hostname:
            raise ValueError(
                "La URL no contiene un host válido."
            )

        # Si el host ya es una IP literal, se valida directamente.
        try:
            direccion = ipaddress.ip_address(hostname)

            if not direccion.is_global:
                raise ValueError(
                    "No se permiten direcciones IP privadas, locales o reservadas."
                )

            return url

        except ValueError as error:

            # Una dirección IP literal inválida o no global debe rechazarse.
            try:
                ipaddress.ip_address(hostname)
            except ValueError:
                pass
            else:
                raise error

        # Comprobar todas las direcciones devueltas por DNS.
        try:
            resultados = socket.getaddrinfo(
                hostname,
                443,
                type=socket.SOCK_STREAM
            )
        except socket.gaierror as error:
            raise ValueError(
                "No se pudo resolver el dominio de la URL."
            ) from error

        if not resultados:
            raise ValueError(
                "El dominio no tiene direcciones IP válidas."
            )

        direcciones = set()

        for resultado in resultados:

            ip_texto = resultado[4][0]

            try:
                direccion = ipaddress.ip_address(ip_texto)
            except ValueError as error:
                raise ValueError(
                    "El dominio resolvió una dirección IP no válida."
                ) from error

            if not direccion.is_global:
                raise ValueError(
                    "El dominio resuelve a una dirección privada, local o reservada."
                )

            direcciones.add(str(direccion))

        if not direcciones:
            raise ValueError(
                "No se encontraron direcciones públicas para el dominio."
            )

        return url

    # --------------------------------------------------
    # DESCARGA CON REDIRECCIONES CONTROLADAS
    # --------------------------------------------------

    def _obtener_respuesta_segura(self, url):

        url_actual = self._validar_destino_publico(url)

        for intento in range(
            self.MAX_REDIRECCIONES + 1
        ):

            # Validar cada destino antes de conectarse.
            url_actual = self._validar_destino_publico(
                url_actual
            )

            respuesta = self.session.get(
                url_actual,
                timeout=self.timeout,
                stream=True,
                allow_redirects=False
            )

            if respuesta.status_code not in self.CODIGOS_REDIRECCION:
                respuesta.raise_for_status()
                return respuesta, url_actual

            ubicacion = respuesta.headers.get(
                "Location"
            )

            respuesta.close()

            if not ubicacion:
                raise ValueError(
                    "El servidor respondió con una redirección sin destino."
                )

            if intento >= self.MAX_REDIRECCIONES:
                raise ValueError(
                    "Se superó el número máximo de redirecciones."
                )

            siguiente_url = urljoin(
                url_actual,
                ubicacion
            )

            # Se valida antes de realizar la siguiente petición.
            url_actual = self._validar_destino_publico(
                siguiente_url
            )

        raise ValueError(
            "No se pudo completar la descarga por redirecciones."
        )

    # --------------------------------------------------
    # VALIDAR PDF
    # --------------------------------------------------

    def _validar_pdf(self, ruta):

        lector = PdfReader(
            str(ruta),
            strict=True
        )

        if lector.is_encrypted:
            raise ValueError(
                "El PDF está protegido con contraseña."
            )

        cantidad_paginas = len(lector.pages)

        if cantidad_paginas == 0:
            raise ValueError(
                "El PDF no contiene páginas."
            )

        if cantidad_paginas > self.max_paginas:
            raise ValueError(
                "El PDF supera el máximo de páginas permitido."
            )

        return lector, cantidad_paginas

    # --------------------------------------------------
    # ALMACENAR PDF VALIDADO EN ÍNDICE
    # --------------------------------------------------

    def _almacenar_pdf_validado(
        self,
        referencia,
        ruta_temporal,
        ruta_final,
        nombre_archivo,
        tamano,
        paginas,
        fabricante=None,
        variante=None,
        url_original=None,
        url_final=None,
        estado="descargado"
    ):

        sha256 = hashlib.sha256()

        with ruta_temporal.open("rb") as archivo:
            for bloque in iter(
                lambda: archivo.read(65536),
                b""
            ):
                sha256.update(bloque)

        registro = {
            "referencia": referencia,
            "fabricante": fabricante,
            "variante": variante,
            "url_original": url_original,
            "url_final": url_final,
            "archivo": nombre_archivo,
            "ruta": str(ruta_final),
            "sha256": sha256.hexdigest(),
            "tamano_bytes": tamano,
            "paginas": paginas,
            "fecha_descarga": self._fecha_actual(),
            "estado": estado
        }

        ruta_respaldo = None
        reemplazo_realizado = False

        with self._lock:

            registro_anterior = copy.deepcopy(
                self.documentos.get(referencia)
            )

            if ruta_final.exists():

                with tempfile.NamedTemporaryFile(
                    mode="wb",
                    dir=str(self.directorio_pdf),
                    prefix=f"{nombre_archivo}.respaldo.",
                    suffix=".tmp",
                    delete=False
                ) as respaldo:

                    ruta_respaldo = Path(
                        respaldo.name
                    )

                ruta_respaldo.unlink()

                os.replace(
                    ruta_final,
                    ruta_respaldo
                )

            try:

                os.replace(
                    ruta_temporal,
                    ruta_final
                )

                reemplazo_realizado = True

                self.documentos[referencia] = registro

                if not self._guardar_indice():
                    raise RuntimeError(
                        "No se pudo guardar el registro del datasheet."
                    )

            except Exception:

                if reemplazo_realizado:
                    ruta_final.unlink(
                        missing_ok=True
                    )

                if (
                    ruta_respaldo is not None
                    and ruta_respaldo.exists()
                ):
                    os.replace(
                        ruta_respaldo,
                        ruta_final
                    )
                    ruta_respaldo = None

                if registro_anterior is None:
                    self.documentos.pop(
                        referencia,
                        None
                    )
                else:
                    self.documentos[referencia] = (
                        registro_anterior
                    )

                raise

            finally:
                if ruta_respaldo is not None and ruta_respaldo.exists():
                    try:
                        ruta_respaldo.unlink(missing_ok=True)
                    except OSError:
                        self.logger.error(
                            "Se conservó un archivo de respaldo: %s",
                            ruta_respaldo
                        )

        return registro

    # --------------------------------------------------
    # DESCARGAR PDF
    # --------------------------------------------------

    def descargar_datasheet(
        self,
        referencia,
        url,
        fabricante=None,
        variante=None
    ):

        if not self.habilitado:
            raise RuntimeError(
                "El administrador de datasheets está deshabilitado."
            )

        referencia = self._normalizar_referencia(
            referencia
        )

        url = self._validar_url(url)

        nombre_archivo = self._nombre_archivo(
            referencia
        )

        ruta_final = (
            self.directorio_pdf / nombre_archivo
        ).resolve()

        if not self._esta_dentro_de(
            ruta_final,
            self.directorio_pdf
        ):
            raise ValueError(
                "La ruta final del PDF no es segura."
            )

        ruta_temporal = None
        respuesta = None

        try:

            respuesta, url_final = self._obtener_respuesta_segura(
                url
            )

            tipo = respuesta.headers.get(
                "Content-Type",
                ""
            ).lower()

            longitud = respuesta.headers.get(
                "Content-Length"
            )

            if longitud is not None:

                try:
                    longitud_numero = int(longitud)
                except (TypeError, ValueError) as error:
                    raise ValueError(
                        "El servidor envió un Content-Length no válido."
                    ) from error

                if longitud_numero < 0:
                    raise ValueError(
                        "El servidor envió un Content-Length no válido."
                    )

                if longitud_numero > self.tamano_maximo:
                    raise ValueError(
                        "El PDF supera el tamaño máximo permitido."
                    )

            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=str(self.directorio_pdf),
                prefix=f"{nombre_archivo}.",
                suffix=".tmp",
                delete=False
            ) as temporal:

                ruta_temporal = Path(
                    temporal.name
                )

                tamano = 0
                primeros_bytes = b""

                for fragmento in respuesta.iter_content(
                    chunk_size=65536
                ):

                    if not fragmento:
                        continue

                    tamano += len(fragmento)

                    if tamano > self.tamano_maximo:
                        raise ValueError(
                            "El PDF supera el tamaño máximo permitido."
                        )

                    if len(primeros_bytes) < 5:

                        faltan = 5 - len(primeros_bytes)

                        primeros_bytes += fragmento[:faltan]

                    temporal.write(fragmento)

                temporal.flush()
                os.fsync(temporal.fileno())

            respuesta.close()
            respuesta = None

            if primeros_bytes != b"%PDF-":
                raise ValueError(
                    "El archivo descargado no tiene una cabecera PDF válida."
                )

            if (
                "pdf" not in tipo
                and "octet-stream" not in tipo
            ):
                self.logger.warning(
                    "El servidor no declaró Content-Type PDF."
                )

            _, paginas = self._validar_pdf(
                ruta_temporal
            )

            registro = self._almacenar_pdf_validado(
                referencia=referencia,
                ruta_temporal=ruta_temporal,
                ruta_final=ruta_final,
                nombre_archivo=nombre_archivo,
                tamano=tamano,
                paginas=paginas,
                fabricante=fabricante,
                variante=variante,
                url_original=url,
                url_final=url_final,
                estado="descargado"
            )
            ruta_temporal = None

            self.logger.info(
                "Datasheet descargado: %s",
                referencia
            )

            return {
                "exito": True,
                "documento": registro.copy()
            }

        except Exception:

            self.logger.exception(
                "Error descargando datasheet: %s",
                referencia
            )

            return {
                "exito": False,
                "referencia": referencia,
                "error": "No se pudo descargar o validar el datasheet."
            }

        finally:

            if respuesta is not None:

                try:
                    respuesta.close()
                except Exception:
                    pass

            if ruta_temporal is not None:

                try:
                    ruta_temporal.unlink(
                        missing_ok=True
                    )
                except OSError:
                    self.logger.warning(
                        "No se pudo eliminar el PDF temporal."
                    )

    # --------------------------------------------------
    # REGISTRAR PDF ADJUNTO LOCALMENTE (TELEGRAM)
    # --------------------------------------------------

    def registrar_archivo_datasheet(
        self,
        referencia,
        ruta_origen,
        fabricante=None,
        variante=None
    ):
        """
        Valida e incorpora al índice un archivo PDF recibido localmente
        (por ejemplo, adjuntado por el usuario en Telegram).
        """

        if not self.habilitado:
            raise RuntimeError(
                "El administrador de datasheets está deshabilitado."
            )

        referencia = self._normalizar_referencia(referencia)
        origen = Path(ruta_origen).expanduser().resolve()

        if not origen.is_file():
            raise FileNotFoundError(
                "El archivo PDF de origen no existe."
            )

        tamano_origen = origen.stat().st_size
        if tamano_origen <= 0:
            raise ValueError(
                "El archivo PDF está vacío."
            )
        if tamano_origen > self.tamano_maximo:
            raise ValueError(
                "El PDF supera el tamaño máximo permitido."
            )

        nombre_archivo = self._nombre_archivo(referencia)
        ruta_final = (
            self.directorio_pdf / nombre_archivo
        ).resolve()

        if not self._esta_dentro_de(ruta_final, self.directorio_pdf):
            raise ValueError(
                "La ruta final del PDF no es segura."
            )

        ruta_temporal = None

        try:

            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=str(self.directorio_pdf),
                prefix=f"{nombre_archivo}.",
                suffix=".tmp",
                delete=False
            ) as temporal:

                ruta_temporal = Path(temporal.name)
                tamano = 0
                primeros_bytes = b""

                with origen.open("rb") as fuente:
                    for bloque in iter(lambda: fuente.read(65536), b""):
                        if not bloque:
                            continue
                        tamano += len(bloque)
                        if tamano > self.tamano_maximo:
                            raise ValueError(
                                "El PDF supera el tamaño máximo permitido."
                            )
                        if len(primeros_bytes) < 5:
                            faltan = 5 - len(primeros_bytes)
                            primeros_bytes += bloque[:faltan]
                        temporal.write(bloque)

                temporal.flush()
                os.fsync(temporal.fileno())

            if primeros_bytes != b"%PDF-":
                raise ValueError(
                    "El archivo adjunto no tiene una cabecera PDF válida."
                )

            _, paginas = self._validar_pdf(ruta_temporal)

            registro = self._almacenar_pdf_validado(
                referencia=referencia,
                ruta_temporal=ruta_temporal,
                ruta_final=ruta_final,
                nombre_archivo=nombre_archivo,
                tamano=tamano,
                paginas=paginas,
                fabricante=fabricante,
                variante=variante,
                url_original=None,
                url_final=None,
                estado="adjunto_local"
            )
            ruta_temporal = None

            self.logger.info(
                "Datasheet local registrado: %s",
                referencia
            )

            return {
                "exito": True,
                "documento": registro.copy()
            }

        except Exception:

            self.logger.exception(
                "Error registrando datasheet local: %s",
                referencia
            )

            return {
                "exito": False,
                "referencia": referencia,
                "error": "No se pudo validar o almacenar el PDF adjunto."
            }

        finally:

            if ruta_temporal is not None:
                try:
                    ruta_temporal.unlink(missing_ok=True)
                except OSError:
                    self.logger.warning(
                        "No se pudo eliminar el PDF temporal."
                    )

    def _ruta_cache_texto(self, documento):
        """Construye una caché vinculada a la versión exacta del PDF."""
        referencia = str(documento.get("referencia", ""))
        sha256_documento = str(documento.get("sha256", "")).lower()

        if not re.fullmatch(r"[a-f0-9]{64}", sha256_documento):
            # Compatibilidad con registros antiguos sin hash verificable.
            sha256_documento = "sin_hash"

        nombre = (
            f"{self._nombre_seguro(referencia)}_"
            f"{hashlib.sha256(referencia.encode('utf-8')).hexdigest()[:12]}_"
            f"{sha256_documento[:16]}.txt"
        )
        ruta = (self.directorio_cache / nombre).resolve()

        if not self._esta_dentro_de(ruta, self.directorio_cache):
            raise ValueError("La ruta de caché no es segura.")

        return ruta

    @staticmethod
    def _calcular_sha256(ruta):
        digest = hashlib.sha256()
        with ruta.open("rb") as archivo:
            for bloque in iter(lambda: archivo.read(65536), b""):
                digest.update(bloque)
        return digest.hexdigest()

    # --------------------------------------------------
    # EXTRAER TEXTO DEL PDF
    # --------------------------------------------------

    def extraer_texto(self, referencia):

        referencia = self._normalizar_referencia(
            referencia
        )

        documento = self.obtener_documento(
            referencia
        )

        if not documento:
            raise FileNotFoundError(
                "No existe un datasheet registrado para esa referencia."
            )

        referencia_real = documento.get("referencia", referencia)

        ruta = self._ruta_documento_segura(
            documento
        )

        if not ruta.is_file():
            raise FileNotFoundError(
                "No se encuentra el PDF almacenado."
            )

        try:

            sha256_esperado = documento.get("sha256")
            if (
                isinstance(sha256_esperado, str)
                and re.fullmatch(r"[a-fA-F0-9]{64}", sha256_esperado)
            ):
                sha256_real = self._calcular_sha256(ruta)
                if sha256_real.lower() != sha256_esperado.lower():
                    raise ValueError(
                        "El PDF almacenado no coincide con el SHA-256 del índice."
                    )

            lector, paginas_total = self._validar_pdf(
                ruta
            )

            paginas = []
            caracteres = 0

            for numero, pagina in enumerate(
                lector.pages,
                start=1
            ):

                texto = pagina.extract_text() or ""

                if texto.strip():

                    bloque = (
                        f"\n--- PÁGINA {numero} ---\n{texto}"
                    )

                    caracteres += len(bloque)

                    if caracteres > self.max_caracteres_extraidos:
                        raise ValueError(
                            "El texto extraído supera el tamaño máximo permitido."
                        )

                    paginas.append(bloque)

            contenido = "\n".join(
                paginas
            )

            if not contenido.strip():
                raise ValueError(
                    "No se pudo extraer texto del PDF. "
                    "Puede ser un documento escaneado."
                )

            ruta_texto = self._ruta_cache_texto(documento)

            ruta_temporal = None

            try:

                with tempfile.NamedTemporaryFile(
                    mode="w",
                    encoding="utf-8",
                    dir=str(self.directorio_cache),
                    prefix=f"{ruta_texto.name}.",
                    suffix=".tmp",
                    delete=False
                ) as archivo:

                    ruta_temporal = Path(
                        archivo.name
                    )

                    archivo.write(contenido)
                    archivo.flush()
                    os.fsync(archivo.fileno())

                os.replace(
                    ruta_temporal,
                    ruta_texto
                )

                ruta_temporal = None

            finally:

                if ruta_temporal is not None:
                    ruta_temporal.unlink(
                        missing_ok=True
                    )

            self.logger.info(
                "Texto extraído de %s: %s caracteres.",
                referencia_real,
                len(contenido)
            )

            return {
                "exito": True,
                "referencia": referencia_real,
                "paginas": paginas_total,
                "caracteres": len(contenido),
                "archivo_texto": str(ruta_texto),
                "texto": contenido
            }

        except Exception:

            self.logger.exception(
                "Error extrayendo texto del datasheet."
            )

            raise

    def obtener_texto(self, referencia):
        """
        Devuelve únicamente la cadena de texto extraído del datasheet
        (reutilizando el archivo en caché si ya existe).
        """

        documento = self.obtener_documento(referencia)
        if not documento:
            return ""

        referencia_real = documento.get("referencia", referencia)
        ruta_texto = self._ruta_cache_texto(documento)

        if ruta_texto.is_file():
            try:
                contenido_cache = ruta_texto.read_text(encoding="utf-8")
                if contenido_cache.strip():
                    return contenido_cache
            except OSError:
                pass

        resultado = self.extraer_texto(referencia_real)
        if isinstance(resultado, dict):
            return str(resultado.get("texto", ""))
        return ""

    # --------------------------------------------------
    # OBTENER DOCUMENTO
    # --------------------------------------------------

    def obtener_documento(self, referencia):

        referencia = self._normalizar_referencia(
            referencia
        )

        with self._lock:

            documento = self.documentos.get(
                referencia
            )

            if not documento:
                ref_lower = referencia.lower()
                for clave, doc in self.documentos.items():
                    if clave.lower() == ref_lower:
                        documento = doc
                        break

            if not documento:
                return None

            copia = copy.deepcopy(
                documento
            )

        # Validar la ruta antes de devolver el registro.
        ruta = self._ruta_documento_segura(
            copia
        )

        copia["ruta"] = str(ruta)

        return copia

    def obtener_datasheet(self, referencia):
        """Alias compatible para consultar metadatos de un datasheet."""
        try:
            return self.obtener_documento(referencia)
        except (TypeError, ValueError):
            return None

    def buscar_por_referencia(self, referencia):
        """Busca un datasheet por coincidencia exacta o insensible a mayúsculas."""
        return self.obtener_datasheet(referencia)

    # --------------------------------------------------
    # LISTAR DOCUMENTOS
    # --------------------------------------------------

    def obtener_documentos(self):

        with self._lock:

            referencias = list(
                self.documentos.keys()
            )

        documentos = []

        for referencia in referencias:

            try:
                documento = self.obtener_documento(
                    referencia
                )

                if documento is not None:
                    documentos.append(documento)

            except (ValueError, OSError):
                self.logger.warning(
                    "Se omitió un documento con ruta no válida: %s",
                    referencia
                )

        return documentos

    # --------------------------------------------------
    # GESTIÓN DE PERFILES TÉCNICOS EXTRAÍDOS
    # --------------------------------------------------

    def guardar_perfil(self, clave, perfil):
        """
        Guarda de forma atómica el perfil técnico estructurado de un sensor
        o referencia dentro de datasheets/perfiles/.
        """

        clave_limpia = self._normalizar_referencia(clave)

        if not isinstance(perfil, dict):
            raise TypeError(
                "El perfil técnico debe ser un diccionario."
            )

        ruta_perfil = self._ruta_perfil_segura(clave_limpia)

        registro = copy.deepcopy(perfil)
        registro["clave_perfil"] = clave_limpia
        registro["actualizado"] = self._fecha_actual()

        with self._lock:

            temporal = None

            try:

                with tempfile.NamedTemporaryFile(
                    mode="w",
                    encoding="utf-8",
                    dir=str(self.directorio_perfiles),
                    prefix=f"{ruta_perfil.name}.",
                    suffix=".tmp",
                    delete=False
                ) as archivo:

                    temporal = Path(archivo.name)

                    json.dump(
                        registro,
                        archivo,
                        ensure_ascii=False,
                        indent=4,
                        default=str,
                        allow_nan=False
                    )

                    archivo.flush()
                    os.fsync(archivo.fileno())

                os.replace(
                    temporal,
                    ruta_perfil
                )

                temporal = None

            finally:
                if temporal is not None:
                    try:
                        temporal.unlink(missing_ok=True)
                    except OSError:
                        self.logger.warning(
                            "No se pudo eliminar el archivo temporal de perfil."
                        )

        self.logger.info(
            "Perfil técnico guardado para %s.",
            clave_limpia
        )

        return copy.deepcopy(registro)

    def guardar_perfil_tecnico(self, clave, perfil):
        """Alias compatible para guardar perfiles técnicos."""
        return self.guardar_perfil(clave, perfil)

    def obtener_perfil(self, clave):
        """
        Recupera el perfil técnico guardado para un canal o referencia.
        Devuelve None si no existe.
        """

        try:
            clave_limpia = self._normalizar_referencia(clave)
            ruta_perfil = self._ruta_perfil_segura(clave_limpia)
        except (TypeError, ValueError):
            return None

        with self._lock:

            if not ruta_perfil.is_file():
                # Buscar también por campo 'referencia' dentro de perfiles guardados
                clave_lower = clave_limpia.lower()
                for archivo in self.directorio_perfiles.glob("*.json"):
                    try:
                        if not self._esta_dentro_de(archivo, self.directorio_perfiles):
                            continue
                        with archivo.open("r", encoding="utf-8") as f:
                            datos = json.load(f)
                        if not isinstance(datos, dict):
                            continue
                        ref_guardada = str(datos.get("referencia", "")).strip().lower()
                        clave_guardada = str(datos.get("clave_perfil", "")).strip().lower()
                        if clave_lower in {ref_guardada, clave_guardada}:
                            return copy.deepcopy(datos)
                    except (OSError, json.JSONDecodeError):
                        continue
                return None

            try:
                with ruta_perfil.open("r", encoding="utf-8") as archivo:
                    datos = json.load(archivo)
                if not isinstance(datos, dict):
                    return None
                return copy.deepcopy(datos)
            except (OSError, json.JSONDecodeError):
                self.logger.exception(
                    "No se pudo leer el perfil técnico de %s.",
                    clave_limpia
                )
                return None

    def obtener_perfil_tecnico(self, clave):
        """Alias compatible para consultar perfiles técnicos."""
        return self.obtener_perfil(clave)

    def listar_perfiles(self):
        """Devuelve un diccionario con todos los perfiles técnicos almacenados."""

        perfiles = {}

        with self._lock:
            if not self.directorio_perfiles.is_dir():
                return perfiles

            for archivo in sorted(self.directorio_perfiles.glob("*.json")):
                try:
                    if not self._esta_dentro_de(archivo, self.directorio_perfiles):
                        continue
                    with archivo.open("r", encoding="utf-8") as f:
                        datos = json.load(f)
                    if not isinstance(datos, dict):
                        continue
                    clave = str(
                        datos.get("referencia")
                        or datos.get("clave_perfil")
                        or archivo.stem
                    ).strip()
                    if clave:
                        perfiles[clave] = copy.deepcopy(datos)
                except (OSError, json.JSONDecodeError):
                    self.logger.warning(
                        "Se omitió un archivo de perfil corrupto: %s",
                        archivo.name
                    )

        return perfiles

    def eliminar_perfil(self, clave):
        """Elimina el archivo de perfil técnico asociado a la clave indicada."""

        try:
            clave_limpia = self._normalizar_referencia(clave)
            ruta_perfil = self._ruta_perfil_segura(clave_limpia)
        except (TypeError, ValueError):
            return False

        with self._lock:
            if not ruta_perfil.is_file():
                return False

            try:
                ruta_perfil.unlink(missing_ok=True)
                self.logger.info(
                    "Perfil técnico eliminado para %s.",
                    clave_limpia
                )
                return True
            except OSError:
                self.logger.exception(
                    "No se pudo eliminar el perfil técnico de %s.",
                    clave_limpia
                )
                return False

    # --------------------------------------------------
    # ELIMINAR DOCUMENTO
    # --------------------------------------------------

    def eliminar_datasheet(self, referencia):

        referencia = self._normalizar_referencia(
            referencia
        )

        with self._lock:

            clave_real = referencia
            documento = self.documentos.get(clave_real)

            if not documento:
                referencia_lower = referencia.lower()
                for clave, registro in self.documentos.items():
                    if clave.lower() == referencia_lower:
                        clave_real = clave
                        documento = registro
                        break

            if not documento:
                return False

            anterior = copy.deepcopy(documento)

            try:
                ruta = self._ruta_documento_segura(
                    anterior
                )
            except (ValueError, OSError):
                self.logger.exception(
                    "Se rechazó una ruta insegura al eliminar %s.",
                    referencia
                )
                return False

            del self.documentos[clave_real]

            if not self._guardar_indice():

                self.documentos[clave_real] = anterior
                return False

            try:

                ruta.unlink(
                    missing_ok=True
                )

                ruta_cache = self._ruta_cache_texto(anterior)
                ruta_cache.unlink(missing_ok=True)

            except OSError:

                self.logger.exception(
                    "El registro se eliminó, pero no se pudo borrar "
                    "uno de los archivos asociados."
                )

            self.logger.info(
                "Datasheet eliminado: %s",
                referencia
            )

            return True

    # --------------------------------------------------
    # CERRAR
    # --------------------------------------------------

    def cerrar(self):

        try:
            self.session.close()
        finally:
            self.logger.info(
                "DatasheetManager cerrado."
            )