# Mayrin

**Mayrin** es un agente de inteligencia artificial diseñado para **interpretar, validar y presentar sensores y sus respectivas mediciones expresadas en una magnitud física**. Integra adquisición de señales mediante microcontroladores ESP32, transporte de telemetría por MQTT sobre TLS, procesamiento modular en Python, razonamiento asistido por Google Gemini, un **dashboard web en tiempo real** e interacción conversacional a través de Telegram.

> **Nota personal del autor:** Si adaptas, estudias o extiendes este proyecto, te pido en lo posible **mantener el nombre de Mayrin**, ya que tiene un significado muy especial para mí.

---

## Características principales

- **Comunicación 100% MQTT + TLS (Firmware `0.7.2`):** recepción y validación continua de telemetría, estados de canal, eventos de conexión/desconexión y estado del dispositivo sobre MQTT seguro (puerto `8883`), sin necesidad de configurar IPs locales ni exigir que la ESP32 y el servidor compartan la misma red Wi-Fi durante la operación.
- **Interfaz conversacional en Telegram:** menú interactivo y comunicación en lenguaje natural para registrar sensores, consultar lecturas, abrir el dashboard web (**Opción 7** o escribiendo `dashboard`), revisar diagnósticos y gestionar el sistema de forma remota.
- **Dashboard web en tiempo real (`/dashboard`):** panel interactivo servido por FastAPI (`dashboard_web.py`) con gráfica en vivo mediante Chart.js (alternable entre magnitud física y voltaje ADC en `GPIO32`), hora local en formato AM/PM, ficha técnica con tipo de fórmula y ecuación de conversión, catálogo de unidades físicas confirmadas con historial/fotografía, registro de eventos recientes y exportación a **CSV**.
- **Identificación y calibración asistida con Google Gemini:** análisis técnico de sensores a partir de evidencias eléctricas, visuales y descriptivas, junto con soporte para modelos matemáticos y reglas de conversión deterministas a magnitudes físicas.
- **Gestión y consulta de datasheets:** indexación y extracción de información técnica desde hojas de datos en formato PDF para fundamentar las interpretaciones del agente.
- **Visualización en pantalla OLED o indicador LED:** soporte integrado en **Heltec** para desplegar estado y mensajes/respuestas en pantalla OLED, e indicador visual por **LED integrado (`GPIO2`)** en la versión **ESP32-WROOM-32 DEVKIT V1**.
- **Soporte multi-instancia sin editar código:** los archivos `.ino` y `.py` permanecen constantes ante cambios de red o nuevas estaciones; toda la configuración de credenciales, identidad y aislamiento entre instancias vive en `Python/.env` y `config.h`.
- **Despliegue continuo en Raspberry Pi:** preparado para ejecutarse como servicio `systemd` con arranque automático y recuperación ante reinicios.

---

## Hardware soportado

El repositorio incluye **dos versiones de firmware (`0.7.2`)** dentro de `Arduino IDE/`. Cada placa cuenta con su propia carpeta de sketch que agrupa el archivo `.ino` junto a `config.h` y `hivemq_ca.h`:

1. **Heltec WiFi LoRa 32 V2** (`Arduino IDE/Heltec WiFi LoRa 32 V2/Mayrin_Heltec/`): versión con adquisición analógica (`heltec_gpio32_adc`), conectividad Wi-Fi/MQTT TLS y soporte para la pantalla OLED integrada (`128×64`, 6 tópicos MQTT incluyendo entrada/respuesta OLED).
2. **ESP32-WROOM-32 DEVKIT V1** (`Arduino IDE/ESP32-WROOM-32 DEVKIT V1/Mayrin_WROOM/`): versión adaptada para la placa estándar ESP32-WROOM-32 sin pantalla OLED (`esp32_gpio32_adc`, 4 tópicos MQTT compatibles por defecto con `Python/.env`). Incorpora un indicador de estado no bloqueante en el **LED azul integrado (`GPIO2`)**:
   - **Apagado:** Wi-Fi desconectado.
   - **Parpadeo lento:** Wi-Fi conectado, esperando sincronización NTP o conexión MQTT.
   - **Encendido fijo:** Wi-Fi y MQTT conectados correctamente.

### Especificación eléctrica del canal estándar

- **Pin estándar de adquisición:** `GPIO32` (`ADC1_CH4`, compatible con Wi-Fi activo).
- **Límite de tensión seguro:** **no aplicar más de `3.3 V`** en `GPIO32` para evitar daños permanentes en la placa ESP32.
- **Resistencia pull-down de referencia:** conectar una resistencia **pull-down** de **47 kΩ** (código de colores: **amarillo–morado–naranja–dorado**) entre `GPIO32` y `GND` para fijar el canal en el piso de calibración del ADC del ESP32 cuando no hay un sensor conectado.
- **Detección de desconexión por banda estricta + prueba de impedancia (`banda_referencia_con_pullup`):**
  - **Banda de referencia:** tolerancia estricta de **± 1 mV** respecto al piso de la placa y señal plana (`MAX_VARIACION_ADC_DESCONECTADO = 2` LSB).
  - **Prueba automática de pull-up interno (`driver/rtc_io.h`):** cuando una lectura cae en la banda de referencia, el ESP32 activa brevemente su resistencia **pull-up interna (~45 kΩ)** y compara el voltaje contra `UMBRAL_PULLUP_DESCONECTADO_MV` (**1000 mV**):
    - **Canal desconectado (circuito abierto):** el divisor entre el pull-up interno (~45 kΩ) y la pull-down externa (47 kΩ) eleva el voltaje por encima de `1000 mV` (típicamente `~1500–1800 mV`).
    - **Sensor conectado en nivel bajo (`LOW` / `~0 V`):** sensores con salida activa en bajo (como el módulo infrarrojo **FC-51** con comparador LM393 al detectar un obstáculo) mantienen `GPIO32` unido a `GND` (`< 400 mV` aun con pull-up activo), evitando falsas desconexiones.
  - **Confirmación y silencio en desconexión:** se requieren **3 lecturas consecutivas (~3 s)** para confirmar conexión y **2 lecturas consecutivas constantes (~2 s)** en circuito abierto para confirmar desconexión. Ninguna de esas 2 lecturas se publica como telemetría por MQTT y, al confirmarse la desconexión, el Monitor Serie imprime un único aviso (`[ADC] Canal desconectado (...)`) y permanece en silencio hasta detectar un sensor.
- **Voltajes de referencia comprobados por placa:**
  - **Heltec WiFi LoRa 32 V2:** mantiene un piso constante de **142 mV** (`VOLTAJE_REFERENCIA_DESCONECTADO_MV = 142` por defecto).
  - **ESP32-WROOM-32 DEVKIT V1:** con la misma resistencia pull-down de **47 kΩ**, se ha comprobado un piso constante de **147 mV**. Debido a la tolerancia estricta (**± 1 mV**), al cargar `Mayrin_WROOM.ino` verifica el voltaje en vacío en el Monitor Serie y ajusta `#define VOLTAJE_REFERENCIA_DESCONECTADO_MV` al piso exacto de tu placa (por ejemplo `147`) si difiere de `142`.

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
│   ├── dashboard_web.py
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

> El repositorio incluye además **dos documentos de ejemplo (`.docx`)** con flujos completos de identificación y entrenamiento para los sensores **FC-51** (detección infrarroja de obstáculos) y **KY-013** (temperatura analógica con termistor NTC).

---

## Requisitos previos

### Hardware y red

- **Placa ESP32 compatible** (Heltec WiFi LoRa 32 V2 o ESP32-WROOM-32 DEVKIT V1) con **cable USB de datos**.
- **Componentes base:** protoboard, cables jumper, resistencia pull-down de **47 kΩ** y sensores de prueba (por ejemplo, **FC-51** o **KY-013**).
- **Equipo servidor:** computador (Windows/Linux) o **Raspberry Pi** con Raspberry Pi OS, tarjeta microSD y fuente de alimentación para operación continua.
- **Red Wi-Fi en banda 2.4 GHz sin bloqueo de puertos MQTT/NTP:** el ESP32 solo soporta Wi-Fi **2.4 GHz**, el bróker por defecto (`broker.hivemq.com`) usa el puerto **8883 (MQTT sobre TLS)** y se requiere acceso **NTP** (`pool.ntp.org` / `time.nist.gov`) para validar certificados TLS. **Evita redes institucionales o corporativas** que bloqueen el puerto `8883`. Para abrir el dashboard web en red local o migrar archivos a una Raspberry Pi por `scp`, los dispositivos deben estar en la misma red local (con el puerto `8000` accesible).

### Software y credenciales

- **Python 3.10 o superior** y **Visual Studio Code** (recomendado para editar `.env` y ejecutar verificaciones).
- **Arduino IDE** con el paquete de tarjetas **esp32** (*Espressif Systems*) y los **controladores USB-Serial** correspondientes a tu placa instalados.
- **Credenciales de Telegram:**
  - En `@BotFather`: ejecuta `/start` y `/newbot`, define un nombre y un `username` terminado obligatoriamente en `bot`, y guarda el enlace `t.me/...` junto con el **Token HTTP API** (`TELEGRAM_TOKEN`).
  - En `@userinfobot`: ejecuta `/start` y anota el valor numérico del campo `Id` (`ADMIN_ID`).
- **Clave de Google Gemini:** ingresa a **Google AI Studio** (con cuenta personal o correo institucional), abre **Get API key**, crea un proyecto y genera tu clave (`GEMINI_API_KEY`).

---

## Instalación y puesta en marcha (Backend Python)

### 1. Descargar el repositorio

Clona el repositorio con Git o descárgalo como ZIP desde **Code → Download ZIP** en GitHub y extrae su contenido. Si usas Visual Studio Code, abre la carpeta `Python/` (y selecciona **Confiar** si aparece el aviso de *Modo Restringido*).

### 2. Configurar las variables de entorno (`.env`)

Edita `Python/.env` y reemplaza los marcadores `PONER_AQUI_...` con tus valores reales:

- `TELEGRAM_TOKEN`: token HTTP API provisto por `@BotFather`.
- `GEMINI_API_KEY`: clave generada en Google AI Studio.
- `ADMIN_ID`: tu ID numérico de Telegram (sin `@`).
- `DEVICE_ID`: identificador libre de tu placa física; **debe coincidir exactamente** con `DEVICE_ID` en `config.h` (por ejemplo `mayrin_heltec_01` o `mayrin_esp32_01`).
- `MQTT_CLIENT_ID`: identificador único del backend Python ante el bróker. **Nunca uses el mismo `MQTT_CLIENT_ID` que en `config.h` de la ESP32**, ya que ambos clientes se conectan simultáneamente y el bróker los desconectará en bucle si colisionan.
- `MAYRIN_SECRET_KEY`: clave secreta aleatoria de mínimo 32 caracteres.
- `DEVICE_TOKEN`: clave aleatoria de mínimo 32 caracteres usada únicamente por la API HTTP local/administrativa si `DEVICES_ENABLED=true` (el firmware `0.7.2` no realiza peticiones HTTP al Core).
- `DASHBOARD_URL` *(opcional)*: URL personalizada o pública del dashboard web (por ejemplo `https://tu-tunel.trycloudflare.com/dashboard` si expones el panel fuera de tu red local). Si se omite o queda vacía, Mayrin calcula automáticamente la dirección local `http://<IP_LOCAL>:8000/dashboard`.

> Puedes generar claves aleatorias seguras de más de 32 caracteres ejecutando:
> ```bash
> python -c "import secrets; print(secrets.token_hex(24))"
> ```

#### Aislamiento de múltiples instancias (`MQTT_SUFIJO_INSTANCIA`)

Todos los tópicos MQTT del backend (telemetría, estado de sensor, eventos, estado de dispositivo y tópicos OLED) se administran desde `Python/.env` sin editar archivos `.py`:

- **Un solo agente (por defecto):** deja `MQTT_SUFIJO_INSTANCIA=` vacío para usar los tópicos base (`mayrin/sensores/heltec/analogicas`, `mayrin/sensores/heltec/estado`, `mayrin/sensores/heltec/eventos`, `mayrin/dispositivos/heltec/estado`, `mayrin/heltec/telegram/entrada` y `mayrin/heltec/ia/respuesta`).
- **Varios agentes simultáneos en el mismo bróker:** asigna una etiqueta en `MQTT_SUFIJO_INSTANCIA` (por ejemplo `/prueba1`, `/1` o `estacion2`). `config.py`, `mqtt_manager.py` y `telegram_manager.py` normalizan el sufijo automáticamente (anteponiendo `/` si falta y bloqueando comodines `+` o `#`) y lo añaden al final de todos los tópicos activos para evitar cruces entre estaciones.
- **Requisitos adicionales por estación:** cada instancia paralela debe tener su propio `MQTT_CLIENT_ID`, `DEVICE_ID` y `TELEGRAM_TOKEN`, coincidir exactamente con `SUFIJO_INSTANCIA` en su `config.h` y reiniciar `main.py` (o `mayrin.service`) tras cualquier cambio en `.env`.

### 3. Instalar dependencias, validar entorno y ejecutar en PC

**En Windows (PowerShell):**
```powershell
cd Python
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
python verificar_entorno.py
```

**En Linux / macOS (Bash):**
```bash
cd Python
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements.txt
python verificar_entorno.py
```

`verificar_entorno.py` valida las dependencias y variables obligatorias de `.env`, e imprime los parámetros clave (`DEVICE_ID`, `MQTT_SUFIJO_INSTANCIA`, tópicos) que debes conservar para alinear `config.h`. Si finaliza con `[OK]`, puedes iniciar el backend directamente en el PC con:

```bash
python main.py
```

### 4. Despliegue 24/7 en Raspberry Pi (opcional, recomendado)

Si prefieres ejecutar Mayrin de forma autónoma en una Raspberry Pi después de configurar y validar `Python/.env` en tu PC:

1. **Preparar la Raspberry Pi y confirmar SSH:** abre la terminal de la Raspberry Pi, crea la carpeta destino y anota tu usuario e IP local (comprueba que `SSH` aparezca como `active`):
   ```bash
   echo "Usuario (para scp): $(whoami)"
   echo "IP                : $(hostname -I | awk '{print $1}')"
   echo "Destino scp       : $(whoami)@$(hostname -I | awk '{print $1}'):~/mayrin_mxbot/"
   echo "SSH               : $(systemctl is-active ssh)"
   mkdir -p ~/mayrin_mxbot
   ```
2. **Migrar los archivos desde el PC (misma red local):** en PowerShell o terminal, ubícate dentro de `Python/` y transfiere los scripts, dependencias y `.env`:
   ```powershell
   cd "C:\ruta\a\tu\carpeta\Python"
   scp *.py requirements.txt .env USUARIO_SCP@IP_RASPBERRY:~/mayrin_mxbot/
   ```
3. **Crear el entorno virtual e instalar dependencias en la Raspberry Pi:**
   ```bash
   cd ~/mayrin_mxbot && python3 -m venv .venv && source .venv/bin/activate && python -m pip install --upgrade pip && pip install -r requirements.txt
   ```
   > **Nota SSL en Raspberry Pi:** si ocurre un error de certificado (`certificate is not yet valid`), verifica la hora del sistema con `timedatectl` y reinicia NTP con `sudo systemctl restart systemd-timesyncd`.
4. **Configurar el arranque automático con `systemd`:**
   ```bash
   cd ~/mayrin_mxbot && sudo tee /etc/systemd/system/mayrin.service > /dev/null <<EOF ## ### $PWD/main.py (*Espressif (Arduino (`Adafruit_GFX.h`) (`Adafruit_SSD1306.h`) (`ArduinoJson.h`, (`Mayrin_Heltec` (`PubSubClient.h`) (`time.h`, (no (running)`**. *(control *(solo **Adicionales **Comunes **Gestor **Incluidas **`active **esp32** - --- --no-pager --now -gn) 6) After="network-online.target" Arduino Automation Bot Configuración Description="Mayrin" EOF ESP32 ESP32/C EnvironmentFile="$PWD/.env" ExecStart="$PWD/.venv/bin/python" Group="$(id" IDE IDE) Instala Librerías Librerías**: OLED)*:** Restart="always" RestartSec="10" Systems*) Tarjetas** Type="simple" User="$(whoami)" Verifica WantedBy="multi-user.target" Wants="network-online.target" WorkingDirectory="$PWD" [Install] [Service] [Unit] `Adafruit_BusIO` `Adafruit_GFX_Library` `Adafruit_SSD1306` `ArduinoJson` `ESPmDNS.h`, `GPIO32` `Mayrin_Heltec`)*, `Mayrin_Heltec`, `Mayrin_WROOM`):** `PubSubClient` `WebServer.h`, `WiFi.h`, `WiFiClientSecure.h`, `Wire.h` ``` `driver/rtc_io.h` `esp_system.h`). `stdlib.h`, `string.h`, a abierto)* adicional):** ambas cabeceras canal como con core daemon-reload de del desde detección el en enable entorno estado estándar figure firmware instalación interno las librerías mayrin.service pantalla paquete para placas pull-up que requeridas requieren servicio siguientes status sudo systemctl tarjetas versión y> **Nota de Firmware `0.7.2`:** no utiliza `WiFiClient.h` ni `HTTPClient.h`, ya que se eliminaron las consultas HTTP salientes hacia el Core. `Mayrin_WROOM` no requiere librerías OLED ni I2C.

### Pasos de configuración y carga

Cada carpeta de sketch (`Mayrin_Heltec/` y `Mayrin_WROOM/`) contiene ya su archivo `.ino`, `config.h` y `hivemq_ca.h` en el mismo directorio, por lo que Arduino IDE los carga automáticamente en pestañas separadas al abrir el `.ino`:

1. Conecta la placa ESP32 al puerto USB de tu computador con un cable de datos y abre **Arduino IDE**.
2. En **Select Board** selecciona la placa y el puerto COM asignado:
   - **Heltec WiFi LoRa 32 V2:** seleccionar **`Heltec WiFi LoRa 32(V2)`**.
   - **ESP32-WROOM-32 DEVKIT V1:** seleccionar **`DOIT ESP32 DEVKIT V1`**.
3. Abre el sketch correspondiente desde **Archivo → Abrir...**:
   - `Arduino IDE/Heltec WiFi LoRa 32 V2/Mayrin_Heltec/Mayrin_Heltec.ino`
   - `Arduino IDE/ESP32-WROOM-32 DEVKIT V1/Mayrin_WROOM/Mayrin_WROOM.ino`
4. Abre la pestaña **`config.h`** y configura tus parámetros locales (no subas tus credenciales reales a repositorios públicos):
   - **`WIFI_SSID` y `WIFI_PASSWORD`:** red Wi-Fi **2.4 GHz** sin bloqueo de puerto `8883`.
   - **`SUFIJO_INSTANCIA`:** debe coincidir exactamente con `MQTT_SUFIJO_INSTANCIA` en `Python/.env` (vacío para agente único, o con barra inicial como `"/prueba1"` para multi-instancia). Al cambiarlo, `MQTT_CLIENT_ID` y los tópicos se actualizan automáticamente.
   - **`DEVICE_ID`:** debe coincidir exactamente con `DEVICE_ID` en `Python/.env`.
   - **`MDNS_HOST` y `MQTT_CLIENT_ID`:** verifica que `MQTT_CLIENT_ID` sea único (distinto al de `Python/.env` y distinto entre placas), y cambia `MDNS_HOST` si varias placas comparten la misma red local.
   - *Sin cambios requeridos:* los tópicos base conservan la ruta `/heltec/` en ambas versiones para compatibilidad directa con `Python/.env`, y ya no existen `CORE_HOST`, `CORE_PORT` ni `DEVICE_TOKEN`.
5. Guarda `config.h` (`Ctrl + S`), vuelve a la pestaña del `.ino` y haz clic en **Upload**:
   - En **ESP32-WROOM-32 DEVKIT V1**, si la consola se queda esperando en `Connecting...`, mantén presionado el botón **`BOOT`** de la placa hasta que comience la escritura.
6. Abre el **Monitor Serie** a `115200` baudios para verificar la conexión Wi-Fi, la sincronización NTP, la conexión MQTT TLS, el piso de voltaje en vacío (con la resistencia pull-down de 47 kΩ entre `GPIO32` y `GND`) y la lectura de la prueba de `pull-up`.

---

## Dashboard web en tiempo real

Al arrancar `main.py`, el módulo `dashboard_web.py` se monta automáticamente sobre la API FastAPI (puerto `8000` por defecto), sin pasos de instalación adicionales.

### Cómo acceder

- **Desde Telegram:** selecciona la **Opción 7** del menú principal o escribe **`dashboard`** para recibir el enlace directo.
- **Desde el navegador (misma red Wi-Fi):** abre `http://<IP_DEL_SERVIDOR>:8000/dashboard` (o `http://<hostname>.local:8000/dashboard` si mDNS está activo en tu red).
  - *Nota:* asegúrate de abrirlo con **`http://`** (evitando que el navegador redirija automáticamente a `https://`) y, desde el celular, permanece en la misma red Wi-Fi que el servidor.
- **Desde fuera de tu red local *(opcional)*:** puedes exponer `http://localhost:8000` mediante un túnel HTTPS (por ejemplo `cloudflared`) y asignar la URL resultante en `DASHBOARD_URL` dentro de `Python/.env`.

### Funcionalidades y rutas disponibles

- **Panel en vivo (`/dashboard`):** muestra el estado de conexión de MQTT y la ESP32, reloj sincronizado en formato **AM/PM**, lectura actual convertida y cruda, gráfica interactiva (Chart.js) alternable entre la magnitud física y el voltaje ADC en `GPIO32`, ficha técnica del sensor activo (incluyendo tipo de fórmula y ecuación de conversión), catálogo de sensores confirmados con modal de historial/fotografía, registro de eventos recientes y exportación del historial a **CSV**.
- **Endpoints internos del panel:**
  - `GET /dashboard`: interfaz web HTML/JS.
  - `GET /api/dashboard/estado`: estado en vivo en JSON (MQTT, ESP32, sensor activo, conversión, historial reciente, catálogo y eventos).
  - `GET /api/dashboard/sensor/{sensor_id}/historial`: historial de lecturas de una unidad física confirmada.
  - `GET /api/dashboard/foto/{nombre}`: entrega segura de las fotografías de evidencia registradas.

---

## Primer uso y entrenamiento de sensores

1. Con el backend Python activo (localmente o en la Raspberry Pi) y la ESP32 conectada a MQTT, abre en Telegram el enlace `t.me/...` generado por `@BotFather` y envía `/start`.
2. El sistema inicia **sin sensores registrados** por defecto; al conectar un sensor en `GPIO32` (respetando el máximo de `3.3 V`), sigue el flujo interactivo de identificación y entrenamiento desde el menú de Telegram. Al reconectar un sensor ya registrado, Mayrin prioriza las unidades físicas confirmadas y evita duplicar fichas técnicas de modelo en el catálogo.
3. Puedes abrir el panel visual en cualquier momento con la **Opción 7** o escribiendo **`dashboard`** en Telegram.
4. Puedes tomar como guía práctica los **dos archivos `.docx` de ejemplo** incluidos en el repositorio para registrar y validar los sensores **FC-51** (obstáculos por infrarrojos) y **KY-013** (temperatura analógica NTC).

---

## Para curiosos: ¿qué hace cada archivo?

Esta sección resume el propósito técnico de cada componente del repositorio para facilitar su estudio, auditoría o extensión.

### Carpeta `Python/`

| Archivo | Función dentro del sistema |
| :--- | :--- |
| **`.env`** | Archivo central de configuración con las variables de entorno del sistema (tokens, claves de API, parámetros MQTT, los 6 tópicos activos, `MQTT_SUFIJO_INSTANCIA`, `DASHBOARD_URL` opcional, seguridad e identificación de dispositivos). |
| **`main.py`** | Punto de entrada principal; orquesta la inicialización, conexión entre módulos, montaje del dashboard web en la API, ejecución concurrente de servicios y cierre ordenado de Mayrin. |
| **`config.py`** | Carga, interpreta y valida las variables definidas en `.env`, aplicando automáticamente `MQTT_SUFIJO_INSTANCIA` a los 6 tópicos MQTT y verificando reglas de seguridad antes del arranque. |
| **`dashboard_web.py`** | Monta la interfaz web del dashboard en tiempo real (`/dashboard`) y sus endpoints `/api/dashboard/*` sobre FastAPI: telemetría en vivo, gráfica Chart.js (magnitud física / voltaje `GPIO32`), ficha técnica con fórmula y ecuación, catálogo de sensores con modal de historial/foto, eventos y exportación CSV. |
| **`verificar_entorno.py`** | Script de diagnóstico previo que verifica la instalación de las librerías de `requirements.txt`, comprueba que `.env` no conserve marcadores sin editar y muestra los datos necesarios para alinear `config.h`. |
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
| **`telegram_manager.py`** | Capa de interacción con el usuario en Telegram: gestiona comandos, menús interactivos (incluido el acceso al dashboard web por opción 7 / `dashboard`), recepción de texto/imágenes, deduplicación del catálogo de sensores registrados, flujos de calibración, presentación de mediciones y envío hacia los tópicos OLED definidos en `.env`. |

### Carpeta `Arduino IDE/`

| Carpeta / Archivo | Función dentro del sistema |
| :--- | :--- |
| **`Heltec WiFi LoRa 32 V2/Mayrin_Heltec/Mayrin_Heltec.ino`** | Firmware `0.7.2` para **Heltec WiFi LoRa 32 V2**. Adquiere lecturas analógicas en `GPIO32` (`heltec_gpio32_adc`), clasifica presencia/desconexión mediante banda estricta (`142 mV ± 1 mV`, 2 lecturas constantes sin envío a MQTT y aviso único en Monitor Serie) más prueba de pull-up interno (`driver/rtc_io.h`, umbral `1000 mV`) para diferenciar circuito abierto de sensores activos en bajo (`LOW`), se comunica 100% por MQTT + TLS, expone diagnóstico HTTP local y despliega estado y mensajes en la pantalla OLED integrada. |
| **`ESP32-WROOM-32 DEVKIT V1/Mayrin_WROOM/Mayrin_WROOM.ino`** | Firmware `0.7.2` para **ESP32-WROOM-32 DEVKIT V1**. Implementa la misma adquisición en `GPIO32` (`esp32_gpio32_adc`) y clasificación por banda estricta (`± 1 mV`, 2 lecturas constantes) con prueba de pull-up interno (`driver/rtc_io.h`, umbral `1000 mV`) —ajustando `VOLTAJE_REFERENCIA_DESCONECTADO_MV` al piso exacto de la placa (p. ej. `147` mV comprobados con pull-down de 47 kΩ)—, diagnóstico HTTP local y comunicación 100% MQTT + TLS sin controlador OLED, usando el LED integrado (`GPIO2`) como indicador de estado. |
| **`config.h`** | Plantilla de configuración ubicada dentro de cada carpeta de sketch (`Mayrin_Heltec/` y `Mayrin_WROOM/`). Centraliza Wi-Fi, `SUFIJO_INSTANCIA`, `DEVICE_ID`, `MDNS_HOST`, `MQTT_CLIENT_ID` y los tópicos MQTT para mantener el `.ino` sin cambios de red. |
| **`hivemq_ca.h`** | Certificado raíz público (CA) incluido en ambas carpetas de sketch para validar la conexión cifrada TLS con HiveMQ en el puerto `8883`. |

---

## Autor y licencia

- **Autor:** Bryan Manuel Tarra Hernández (`btarra833@uan.edu.co`)
- **Licencia:** Este proyecto se distribuye bajo la licencia **MIT**. Consulta el archivo [`LICENSE`](LICENSE) para más detalles.
