# Mayrin

**Mayrin** es un agente de inteligencia artificial diseñado para **interpretar, validar y presentar sensores y sus respectivas mediciones expresadas en una magnitud física**. Integra adquisición de señales mediante microcontroladores ESP32, transporte de telemetría por MQTT sobre TLS, procesamiento modular en Python, razonamiento asistido por Google Gemini e interacción conversacional a través de Telegram.

> **Nota personal del autor:** Si adaptas, estudias o extiendes este proyecto, te pido en lo posible **mantener el nombre de Mayrin**, ya que tiene un significado muy especial para mí.

---

## Características principales

- **Comunicación 100% MQTT + TLS (Firmware `0.7.2`):** recepción y validación continua de telemetría, estados de canal, eventos de conexión/desconexión y estado del dispositivo sobre MQTT seguro (puerto `8883`), sin necesidad de configurar IPs locales ni depender de que la ESP32 y el servidor estén en la misma red Wi-Fi.
- **Interfaz conversacional en Telegram:** menú interactivo y comunicación en lenguaje natural para registrar sensores, consultar lecturas, revisar diagnósticos y gestionar el sistema de forma remota.
- **Identificación y calibración asistida con Google Gemini:** análisis técnico de sensores a partir de evidencias eléctricas, visuales y descriptivas, junto con soporte para modelos matemáticos de conversión a magnitudes físicas.
- **Gestión y consulta de datasheets:** indexación y extracción de información técnica desde hojas de datos en formato PDF para fundamentar las interpretaciones del agente.
- **Visualización en pantalla OLED o indicador LED:** soporte integrado en **Heltec** para desplegar estado y mensajes/respuestas en pantalla OLED, e indicador visual por **LED integrado (`GPIO2`)** en la versión **ESP32-WROOM-32 DEVKIT V1**.
- **Soporte multi-instancia sin editar código:** los archivos `.ino` y `.py` permanecen constantes para cambios de red o nuevas estaciones; toda la configuración de red, identidad y aislamiento entre instancias vive en `Python/.env` y `config.h`.

---

## Hardware soportado

El repositorio incluye **dos versiones de firmware (`0.7.2`)** dentro de `Arduino IDE/`. Dentro de la carpeta de cada placa, el archivo `.ino` se encuentra en una subcarpeta con su mismo nombre exacto, junto a sus archivos `config.h` y `hivemq_ca.h`:

1. **Heltec WiFi LoRa 32 V2** (`Mayrin_Heltec/`): versión con adquisición analógica (`heltec_gpio32_adc`), conectividad Wi-Fi/MQTT TLS y soporte para la pantalla OLED integrada (`128×64`, 6 tópicos MQTT incluyendo entrada/respuesta OLED).
2. **ESP32-WROOM-32 DEVKIT V1** (`Mayrin_WROOM/`): versión adaptada para la placa estándar ESP32-WROOM-32 sin pantalla OLED (`esp32_gpio32_adc`, 4 tópicos MQTT compatibles por defecto con `Python/.env`). Incorpora un indicador de estado no bloqueante en el **LED azul integrado (`GPIO2`)**:
   - **Apagado:** Wi-Fi desconectado.
   - **Parpadeo lento:** Wi-Fi conectado, esperando sincronización NTP o conexión MQTT.
   - **Encendido fijo:** Wi-Fi y MQTT conectados correctamente.

### Especificación eléctrica del canal estándar

- **Pin estándar de adquisición:** `GPIO32` (`ADC1_CH4`, compatible con Wi-Fi activo).
- **Resistencia pulldown de referencia:** el montaje utiliza una resistencia **pulldown** (conectada a tierra / `GND`) de **47 kΩ** (código de colores: **amarillo–morado–naranja–dorado**) para fijar el canal en el piso de calibración del ADC del ESP32 cuando no hay un sensor conectado.
- **Detección de desconexión por banda estricta + prueba de impedancia (`banda_referencia_con_pullup`):**
  - **Banda de referencia:** tolerancia estricta de **± 1 mV** respecto al piso de la placa y señal plana (`MAX_VARIACION_ADC_DESCONECTADO = 2` LSB).
  - **Prueba automática de pull-up interno (`driver/rtc_io.h`):** cuando una lectura cae en la banda de referencia, el ESP32 activa durante unos milisegundos su resistencia **pull-up interna (~45 kΩ)** y compara la lectura contra `UMBRAL_PULLUP_DESCONECTADO_MV` (**1000 mV**):
    - **Canal desconectado (circuito abierto):** el divisor entre el pull-up interno (~45 kΩ) y la pulldown externa (47 kΩ) eleva el voltaje por encima de `1000 mV` (típicamente `~1500–1800 mV`).
    - **Sensor conectado en nivel bajo (`LOW` / `~0 V`):** sensores con salida activa en bajo (como el módulo infrarrojo **FC-51** con comparador LM393 al detectar un obstáculo) mantienen `GPIO32` anclado a `GND` (`< 400 mV` incluso con pull-up activo), evitando falsas desconexiones.
  - **Confirmación y silencio en desconexión:** se requieren **3 lecturas consecutivas (~3 s)** para confirmar conexión y **2 lecturas consecutivas constantes (~2 s)** en circuito abierto para confirmar desconexión. Ninguna de esas 2 lecturas se publica como telemetría por MQTT y, una vez desconectado, el Monitor Serie imprime un único aviso (`[ADC] Canal desconectado (...)`) y permanece en silencio hasta detectar un sensor.
- **Voltajes de referencia comprobados por placa:**
  - **Heltec WiFi LoRa 32 V2:** mantiene un piso constante de **142 mV** (`VOLTAJE_REFERENCIA_DESCONECTADO_MV = 142` por defecto).
  - **ESP32-WROOM-32 DEVKIT V1:** con la misma resistencia pulldown de **47 kΩ**, se ha comprobado un piso constante de **147 mV**. Debido a que la tolerancia actual es estricta (**± 1 mV**), al cargar `Mayrin_WROOM.ino` verifica el voltaje en vacío en el Monitor Serie y ajusta `#define VOLTAJE_REFERENCIA_DESCONECTADO_MV` al piso exacto de tu placa (por ejemplo `147`) si difiere de `142`.

---

## Estructura del repositorio

```text
.
├── Arduino IDE/
│   ├── Heltec WiFi LoRa 32 V2/
│   │   └── Mayrin_Heltec/
│   │       ├── Mayrin_Heltec.ino
│   │       ├── config.h
│   │       └── hivemq_ca.h
│   └── ESP32-WROOM-32 DEVKIT V1/
│       └── Mayrin_WROOM/
│           ├── Mayrin_WROOM.ino
│           ├── config.h
│           └── hivemq_ca.h
├── Python/
│   ├── .env
│   ├── admin_api.py
│   ├── ai_manager.py
│   ├── auth.py
│   ├── config.py
│   ├── datasheet_manager.py
│   ├── identificador_sensores.py
│   ├── logging_config.py
│   ├── main.py
│   ├── memory_manager.py
│   ├── models.py
│   ├── mqtt_manager.py
│   ├── personalidad_mayrin.py
│   ├── personality_manager.py
│   ├── requirements.txt
│   ├── sensor_manager.py
│   ├── telegram_manager.py
│   └── verificar_entorno.py
├── .gitignore
├── LICENSE
└── README.md
```

---

## Requisitos previos

Antes de desplegar el sistema, asegúrate de contar con:

- **Python 3.10 o superior** (compatible con Windows y Raspberry Pi OS / Linux).
- **Arduino IDE** con soporte instalado para placas ESP32 (paquete **esp32** de *Espressif Systems*).
- **Cuenta de Telegram:** necesaria para crear el bot mediante `@BotFather` (obtener `TELEGRAM_TOKEN`) y consultar tu identificador numérico con `@userinfobot` (`ADMIN_ID`).
- **Cuenta para Google Gemini (Google AI Studio):** necesaria para generar la clave `GEMINI_API_KEY`. *Nota: puedes utilizar tu correo institucional para crear la cuenta y gestionar el acceso.*
- **Red Wi-Fi sin bloqueo de puertos MQTT/NTP:** el bróker por defecto (`broker.hivemq.com`) usa el puerto **8883 (MQTT sobre TLS)** y la ESP32 requiere acceso **NTP** (`pool.ntp.org` / `time.nist.gov`) para validar el certificado TLS. **Evita redes Wi-Fi institucionales o corporativas**, ya que suelen bloquear el puerto `8883`.

---

## Instalación y puesta en marcha (Backend Python)

### 1. Descargar el repositorio

Puedes clonar el repositorio con Git o descargarlo como ZIP desde el botón **Code → Download ZIP** en GitHub y extraerlo en tu equipo.

### 2. Crear entorno virtual e instalar dependencias

**En Windows (PowerShell):**
```powershell
cd Python
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
```

**En Raspberry Pi / Linux (Bash):**
```bash
cd Python
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements.txt
```

> **Nota para Raspberry Pi:** si al instalar dependencias o arrancar aparece un error SSL (`certificate is not yet valid`), verifica que el reloj del sistema esté sincronizado con `timedatectl` y reinicia NTP con `sudo systemctl restart systemd-timesyncd`.

### 3. Configurar las variables de entorno (`.env`)

Abre el archivo `Python/.env` y reemplaza todos los marcadores `PONER_AQUI_...` con tus credenciales reales:

- `TELEGRAM_TOKEN`: token generado por `@BotFather`.
- `GEMINI_API_KEY`: clave obtenida en Google AI Studio.
- `ADMIN_ID`: tu ID numérico de Telegram (sin `@`).
- `DEVICE_ID`: identificador de tu placa física; **debe coincidir exactamente** con `DEVICE_ID` en `config.h` (por ejemplo `mayrin_heltec_01` o `mayrin_esp32_01`).
- `MQTT_CLIENT_ID`: identificador único del backend Python ante el bróker. **Nunca pongas el mismo `MQTT_CLIENT_ID` que en `config.h` de la ESP32**, ya que ambos clientes se conectan simultáneamente y el bróker los desconectará en bucle si colisionan.
- `MAYRIN_SECRET_KEY`: clave secreta aleatoria de mínimo 32 caracteres.
- `DEVICE_TOKEN`: token de mínimo 32 caracteres usado únicamente por la API HTTP local/administrativa si `DEVICES_ENABLED=true` (el firmware `0.7.2` ya no realiza peticiones HTTP al Core ni requiere este token).

> Puedes generar claves seguras de más de 32 caracteres ejecutando:
> ```bash
> python -c "import secrets; print(secrets.token_hex(24))"
> ```

#### Aislamiento de múltiples instancias (`MQTT_SUFIJO_INSTANCIA`)

Todos los tópicos MQTT del backend (telemetría, estado de sensor, eventos, estado de dispositivo y tópicos de pantalla OLED) se configuran exclusivamente desde `Python/.env`, sin necesidad de editar archivos `.py`:

- **Un solo agente (configuración por defecto):** deja `MQTT_SUFIJO_INSTANCIA=` vacío. Mayrin utilizará los tópicos base sin sufijo (`mayrin/sensores/heltec/analogicas`, `mayrin/sensores/heltec/estado`, `mayrin/sensores/heltec/eventos`, `mayrin/dispositivos/heltec/estado`, `mayrin/heltec/telegram/entrada` y `mayrin/heltec/ia/respuesta`).
- **Varios agentes simultáneos en el mismo bróker:** asigna una etiqueta en `MQTT_SUFIJO_INSTANCIA` (por ejemplo `MQTT_SUFIJO_INSTANCIA=/1`, `2` o `nuevo`). Al arrancar, `config.py`, `mqtt_manager.py` y `telegram_manager.py` normalizan automáticamente el valor (anteponiendo `/` si falta y bloqueando comodines `+` o `#`) y lo añaden al final de todos los tópicos activos (por ejemplo `mayrin/sensores/heltec/analogicas/1`), suscribiéndose estrictamente a esa ruta para evitar cruces de mensajes entre estaciones.
- **Requisitos adicionales por estación:** cuando operes múltiples instancias en paralelo, asigna también un `MQTT_CLIENT_ID`, `DEVICE_ID` y `TELEGRAM_TOKEN` propios a cada instancia, configura exactamente el mismo `SUFIJO_INSTANCIA` en su archivo `config.h` y reinicia `main.py` cada vez que modifiques `.env`.

### 4. Validar la configuración y ejecutar Mayrin

Antes del primer arranque, ejecuta el verificador incluido para comprobar que las dependencias y las variables obligatorias de `.env` estén correctamente configuradas:

```bash
python verificar_entorno.py
```

Si la validación finaliza con `[OK]`, inicia el sistema:

```bash
python main.py
```

---

## Configuración del firmware (Arduino IDE)

### Librerías requeridas para ESP32

Instala primero el paquete de tarjetas **esp32** (*Espressif Systems*) desde el **Gestor de Tarjetas** y luego las librerías correspondientes desde el **Gestor de Librerías** de Arduino IDE:

**Comunes a ambas placas (`Mayrin_Heltec` y `Mayrin_WROOM`):**
- `PubSubClient` (`PubSubClient.h`)
- `ArduinoJson` (`ArduinoJson.h`, versión 6)

**Adicionales solo para `Mayrin_Heltec` (pantalla OLED):**
- `Adafruit_BusIO`
- `Adafruit_GFX_Library` (`Adafruit_GFX.h`)
- `Adafruit_SSD1306` (`Adafruit_SSD1306.h`)

**Librerías incluidas con el core de ESP32 (no requieren instalación adicional):**
- `WiFi.h`
- `WiFiClientSecure.h`
- `WebServer.h`
- `ESPmDNS.h`
- `Wire.h` *(solo en `Mayrin_Heltec`)*
- `driver/rtc_io.h` *(control del pull-up interno en `GPIO32` para detección de canal abierto)*
- Cabeceras estándar del entorno ESP32/C (`time.h`, `stdlib.h`, `string.h`, `esp_system.h`)

> **Nota de cambios en Firmware `0.7.2`:** ya no se utilizan `WiFiClient.h` ni `HTTPClient.h`, pues se eliminaron las consultas HTTP salientes hacia Mayrin Core. Asimismo, `Mayrin_WROOM` no requiere librerías OLED ni I2C.

### Archivos del sketch (`*.ino`, `config.h` y `hivemq_ca.h`)

Dentro de cada referencia de placa (`Arduino IDE/Mayrin_Heltec/` y `Arduino IDE/Mayrin_WROOM/`), el archivo `.ino` está organizado dentro de una subcarpeta con su mismo nombre (`Mayrin_Heltec/Mayrin_Heltec.ino` y `Mayrin_WROOM/Mayrin_WROOM.ino`), mientras que `config.h` y `hivemq_ca.h` se encuentran en la carpeta padre de la placa:

1. **Archivo `.ino`:** lógica principal del firmware (`0.7.2`). No necesita editarse al cambiar de red o añadir más agentes (solo ajusta `VOLTAJE_REFERENCIA_DESCONECTADO_MV` si el piso ADC en vacío de tu placa difiere de `142 mV`, por ejemplo `147` en algunas DevKit V1).
2. **`config.h`:** plantilla de configuración donde colocas tus credenciales locales de Wi-Fi, `DEVICE_ID`, `SUFIJO_INSTANCIA` y tópicos MQTT. No subas tus contraseñas reales a repositorios públicos.
3. **`hivemq_ca.h`:** certificado raíz público (CA) para validar la conexión TLS con `broker.hivemq.com:8883`. Es exactamente el mismo archivo para `Mayrin_Heltec` y `Mayrin_WROOM` (no contiene contraseñas ni claves privadas).

> **Importante antes de compilar en Arduino IDE:** copia o mueve `config.h` y `hivemq_ca.h` dentro de la subcarpeta que contiene el archivo `.ino` (`Mayrin_Heltec/Mayrin_Heltec/` o `Mayrin_WROOM/Mayrin_WROOM/`). Arduino IDE exige que las cabeceras locales estén en la misma carpeta del `.ino` para cargarlas automáticamente como pestañas y compilar sin error `No such file or directory`.

### Pasos de configuración y carga

1. Entra a la carpeta correspondiente a tu placa dentro de `Arduino IDE/`:
   - `Arduino IDE/Mayrin_Heltec/` para **Heltec WiFi LoRa 32 V2**.
   - `Arduino IDE/Mayrin_WROOM/` para **ESP32-WROOM-32 DEVKIT V1** (seleccionar placa **DOIT ESP32 DEVKIT V1** en Arduino IDE).
2. Copia o mueve `config.h` y `hivemq_ca.h` al interior de la subcarpeta homónima del `.ino` (`Mayrin_Heltec/` o `Mayrin_WROOM/`).
3. Edita `config.h` con los parámetros de tu entorno:
   - **Siempre obligatorio:** `WIFI_SSID` y `WIFI_PASSWORD` (evitar redes institucionales que bloqueen el puerto `8883`).
   - **Emparejamiento con Python:** verifica que `DEVICE_ID` coincida exactamente con `DEVICE_ID` en `Python/.env` (ej. `"mayrin_heltec_01"` o `"mayrin_esp32_01"`).
   - **Solo si usas varios agentes simultáneos:** define `SUFIJO_INSTANCIA` con barra inicial (ej. `"/1"`, `"/2"`, `"/nuevo"`), idéntico a `MQTT_SUFIJO_INSTANCIA` en `Python/.env`, y cambia `MDNS_HOST` si varias placas comparten la misma red local. Al cambiar `SUFIJO_INSTANCIA`, `MQTT_CLIENT_ID` y todos los tópicos se actualizan automáticamente.
   - **Regla de `MQTT_CLIENT_ID`:** debe ser único por cada conexión activa al bróker (distinto al de `Python/.env` y distinto entre placas).
   - **No requiere configuración:** ya no existen `CORE_HOST`, `CORE_PORT` ni `DEVICE_TOKEN` en `config.h`. Los tópicos base conservan la ruta `/heltec/` en ambas versiones para funcionar directamente con `Python/.env` sin cambios adicionales.
4. Abre el archivo `.ino` desde **Arduino IDE** (**Archivo → Abrir...**). Verifica que en la parte superior aparezcan las pestañas del `.ino`, `config.h` y `hivemq_ca.h`, selecciona la placa y el puerto COM/serial correspondiente, y carga el programa.
5. Abre el **Monitor Serie** a `115200` baudios para verificar la conexión Wi-Fi, la sincronización NTP, el enlace MQTT TLS, la lectura de voltaje en `GPIO32` y el valor de la prueba de `pull-up` sin sensor conectado.

---

## Para curiosos: ¿qué hace cada archivo?

Esta sección describe el propósito técnico de cada componente del repositorio para facilitar su estudio, auditoría o extensión.

### Carpeta `Python/`

| Archivo | Función dentro del sistema |
| :--- | :--- |
| **`.env`** | Archivo central de configuración con las variables de entorno del sistema (tokens, claves de API, parámetros MQTT, los 6 tópicos activos, `MQTT_SUFIJO_INSTANCIA`, seguridad e identificación de dispositivos). |
| **`main.py`** | Punto de entrada principal; orquesta la inicialización, conexión entre módulos, ejecución concurrente de servicios y cierre ordenado de Mayrin. |
| **`config.py`** | Carga, interpreta y valida las variables definidas en `.env`, aplicando automáticamente `MQTT_SUFIJO_INSTANCIA` a los 6 tópicos MQTT y verificando reglas de seguridad antes del arranque. |
| **`verificar_entorno.py`** | Script de diagnóstico previo que verifica la instalación de las librerías de `requirements.txt` y comprueba que los campos obligatorios de `.env` no conserven marcadores sin editar. |
| **`requirements.txt`** | Listado de dependencias externas de Python necesarias para ejecutar el proyecto. |
| **`logging_config.py`** | Configura el sistema centralizado de registros (*logs*) en consola y archivo para trazabilidad y depuración. |
| **`auth.py`** | Gestiona la autenticación y validación de credenciales tanto administrativas como de dispositivos físicos autorizados en la API HTTP. |
| **`models.py`** | Define las estructuras y modelos de datos utilizados para validar solicitudes, entidades y respuestas internas del sistema. |
| **`admin_api.py`** | Expone los endpoints HTTP de administración y estado del servicio mediante FastAPI y Uvicorn. |
| **`mqtt_manager.py`** | Administra la conexión segura (TLS) con el bróker MQTT, se suscribe estrictamente a los tópicos configurados desde `.env`, valida paquetes entrantes y publica hacia el hardware. |
| **`sensor_manager.py`** | Núcleo de gestión de sensores: almacena lecturas, separa canales físicos de sensores confirmados, gestiona estados, eventos, historial y persistencia local en JSON. |
| **`identificador_sensores.py`** | Coordina la identificación técnica y el registro de fichas de sensores a partir de evidencia eléctrica, visual y documental. |
| **`datasheet_manager.py`** | Indexa, cachea y extrae texto relevante de hojas de datos técnicas (PDF) para suministrar contexto verificable al agente. |
| **`ai_manager.py`** | Interfaz con Google Gemini; construye contextos controlados, procesa consultas técnicas, interpreta evidencias y registra estadísticas de uso de la IA. |
| **`memory_manager.py`** | Administra el historial conversacional reciente por usuario para dar continuidad al diálogo sin desbordar el contexto. |
| **`personalidad_mayrin.py`** | Define el perfil base, directrices de comportamiento, estilo comunicativo e identidad del agente Mayrin. |
| **`personality_manager.py`** | Carga, ensambla y suministra las instrucciones de personalidad al gestor de IA durante la ejecución. |
| **`telegram_manager.py`** | Capa de interacción con el usuario en Telegram: gestiona comandos, menús interactivos, recepción de texto/imágenes, flujos de calibración, presentación de mediciones y envío hacia los tópicos OLED definidos en `.env`. |

### Carpeta `Arduino IDE/`

| Carpeta / Archivo | Función dentro del sistema |
| :--- | :--- |
| **`Mayrin_Heltec/Mayrin_Heltec/Mayrin_Heltec.ino`** | Firmware `0.7.2` para **Heltec WiFi LoRa 32 V2**, alojado en su subcarpeta homónima. Adquiere lecturas analógicas en `GPIO32` (`heltec_gpio32_adc`), clasifica presencia/desconexión mediante banda estricta (`142 mV ± 1 mV`, 2 lecturas constantes sin envío a MQTT y aviso único en Monitor Serie) más prueba de pull-up interno (`driver/rtc_io.h`, umbral `1000 mV`) para diferenciar circuito abierto de sensores activos en bajo (`LOW`), se comunica 100% por MQTT + TLS, expone diagnóstico HTTP local y despliega estado y mensajes en la pantalla OLED integrada. |
| **`Mayrin_WROOM/Mayrin_WROOM/Mayrin_WROOM.ino`** | Firmware `0.7.2` para **ESP32-WROOM-32 DEVKIT V1**, alojado en su subcarpeta homónima. Implementa la misma adquisición en `GPIO32` (`esp32_gpio32_adc`) y clasificación por banda estricta (`± 1 mV`, 2 lecturas constantes) con prueba de pull-up interno (`driver/rtc_io.h`, umbral `1000 mV`) —ajustando `VOLTAJE_REFERENCIA_DESCONECTADO_MV` al piso exacto de la placa (p. ej. `147` mV comprobados con pulldown de 47 kΩ)—, diagnóstico HTTP local y comunicación 100% MQTT + TLS sin controlador OLED, usando el LED integrado (`GPIO2`) como indicador de estado. |
| **`config.h`** | Plantilla pública de configuración (ubicada en `Mayrin_Heltec/` y `Mayrin_WROOM/`; debe copiarse junto al `.ino` antes de compilar) que centraliza Wi-Fi, `SUFIJO_INSTANCIA`, `DEVICE_ID`, `MDNS_HOST`, `MQTT_CLIENT_ID` y los tópicos MQTT para mantener el `.ino` sin cambios de red. |
| **`hivemq_ca.h`** | Certificado raíz público (CA) compartido por ambas placas (debe colocarse junto al `.ino` antes de compilar) para validar la conexión cifrada TLS con HiveMQ en el puerto `8883`. |

---

## Autor y licencia

- **Autor:** Bryan Manuel Tarra Hernández (`btarra833@uan.edu.co`)
- **Licencia:** Este proyecto se distribuye bajo la licencia **MIT**. Consulta el archivo [`LICENSE`](LICENSE) para más detalles.
