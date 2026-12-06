#ifndef MAYRIN_CONFIG_H
#define MAYRIN_CONFIG_H

#include <stdint.h>

// =====================================================
// WIFI
// =====================================================

const char* WIFI_SSID = "TU_RED_WIFI"; //No usar redes institucionales ya que pueden impedir el uso de MQTT
const char* WIFI_PASSWORD = "TU_CONTRASENA_WIFI";

// =====================================================
// IDENTIDAD DEL DISPOSITIVO
// =====================================================

// Debe coincidir exactamente con DEVICE_ID en Python/.env.
const char* DEVICE_ID = "mayrin_heltec_01";
const char* DEVICE_NAME = "Mayrin Heltec";

// Nombre mDNS en la red local (accesible como <MDNS_HOST>.local).
// Si hay varias placas en la misma red Wi-Fi, usa un nombre distinto por placa.
const char* MDNS_HOST = "mayrin-heltec";

// =====================================================
// AUTENTICACIÓN DEL DISPOSITIVO
// =====================================================

// Debe coincidir exactamente con DEVICE_TOKEN en Python/.env
// (mínimo 32 caracteres cuando DEVICES_ENABLED=true).
const char* DEVICE_TOKEN = "REEMPLAZA_CON_UN_TOKEN_SEGURO_DE_32_CARACTERES";

// =====================================================
// MAYRIN CORE
// =====================================================

// Dirección IPv4 LOCAL del PC o Raspberry Pi donde corre Mayrin Core.
// No colocar 127.0.0.1 ni 0.0.0.0.
const char* CORE_HOST = "192.168.1.100";
const uint16_t CORE_PORT = 8000;

// =====================================================
// SERVIDOR HTTP LOCAL DE LA HELTEC
// =====================================================

const uint16_t HTTP_PORT = 80;

// =====================================================
// CONFIGURACIÓN MQTT Y TÓPICOS
// =====================================================
// IMPORTANTE:
// 1. MQTT_HOST, MQTT_PORT, SUFIJO_INSTANCIA y los 6 tópicos DEBEN
//    concordar exactamente con Python/.env
//    (MQTT_HOST, MQTT_PORT, MQTT_SUFIJO_INSTANCIA y MQTT_TOPIC_*).
// 2. MQTT_CLIENT_ID debe ser ÚNICO por cada cliente conectado al bróker:
//    NO pongas el mismo MQTT_CLIENT_ID que en Python/.env ni el mismo en
//    dos placas simultáneas, o el bróker las desconectará en bucle.
//
// - Un solo agente Mayrin:
//     Deja SUFIJO_INSTANCIA vacío ("") para usar los tópicos base.
//     En Python/.env deja MQTT_SUFIJO_INSTANCIA= vacío.
//
// - Varios agentes simultáneos en el mismo bróker MQTT:
//     Asigna un sufijo con barra inicial en SUFIJO_INSTANCIA, por
//     ejemplo "/1", "/2" o "/nuevo" (debe coincidir exactamente
//     con MQTT_SUFIJO_INSTANCIA en Python/.env).

#define SUFIJO_INSTANCIA "" // Asignar el sufijo aquí (ej. "/1", "/2")

const char* MQTT_HOST = "broker.hivemq.com";
const uint16_t MQTT_PORT = 8883;

// ID único de esta placa en el bróker (distinto al MQTT_CLIENT_ID de Python/.env).
// Al concatenar SUFIJO_INSTANCIA cambia automáticamente en despliegues múltiples.
const char* MQTT_CLIENT_ID = "mayrin_heltec_01_oled" SUFIJO_INSTANCIA;

// Tópicos de sensores y dispositivo (concordar con Python/.env):
// -> MQTT_TOPIC_TELEMETRIA
const char* TOPICO_ENTRADAS_ANALOGICAS =
    "mayrin/sensores/heltec/analogicas" SUFIJO_INSTANCIA;

// -> MQTT_TOPIC_ESTADO_SENSOR
const char* TOPICO_ESTADO_SENSOR =
    "mayrin/sensores/heltec/estado" SUFIJO_INSTANCIA;

// -> MQTT_TOPIC_EVENTOS_SENSOR
const char* TOPICO_EVENTOS_SENSOR =
    "mayrin/sensores/heltec/eventos" SUFIJO_INSTANCIA;

// -> MQTT_TOPIC_ESTADO_DISPOSITIVO
const char* TOPICO_ESTADO_DISPOSITIVO =
    "mayrin/dispositivos/heltec/estado" SUFIJO_INSTANCIA;

// Tópicos de pantalla OLED (concordar con Python/.env):
// -> MQTT_TOPIC_OLED_ENTRADA
const char* TOPICO_TELEGRAM =
    "mayrin/heltec/telegram/entrada" SUFIJO_INSTANCIA;

// -> MQTT_TOPIC_OLED_RESPUESTA
const char* TOPICO_IA =
    "mayrin/heltec/ia/respuesta" SUFIJO_INSTANCIA;

#endif
