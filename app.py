from flask import (
    Flask, request, redirect, render_template,
    url_for, session, flash, jsonify, make_response
)
import sqlite3
from datetime import datetime, timezone
import pytz
import threading
import socket
import re
import time
from functools import wraps
from pylogix import PLC
import json
from sqlite3 import IntegrityError
from flask import jsonify
import socket
import threading
import time
from collections import deque
from io import BytesIO
from flask import send_file
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment
import datetime as dt

#Segunda Prueba de cambio 

# ===========================================================================
# Codigo RFID para antena (INICIO)
# ===========================================================================

# =========================================================
# RFID BINS LCVD
# =========================================================
BINS_RFID_HOST = "192.168.1.10"
BINS_RFID_PORT = 20108

bins_rfid_tags_vistos = set()
bins_rfid_tags_ordenados = deque(maxlen=500)

bins_rfid_lock = threading.Lock()
bins_rfid_thread_started = False

bins_rfid_status = {
    "running": False,
    "connected": False,
    "last_error": None,
    "last_tag": None,
    "last_data_hex": None,
    "last_event_ts": None,
}


def _normalizar_tag_rfid(tag: str) -> str:
    return (tag or "").strip().upper()


def _extraer_epc_desde_bytes(data: bytes):
    try:
        start = data.index(b'\xE2')
    except ValueError:
        return None

    epc_bytes = data[start:start+12]
    if len(epc_bytes) < 12:
        return None

    epc_hex = epc_bytes.hex().upper()
    epc_formateado = "-".join(epc_hex[i:i+2] for i in range(0, len(epc_hex), 2))
    return epc_formateado

def _turno_actual():
    ahora = datetime.now().time()

    if dt.time(6, 0) <= ahora <= dt.time(15, 0):
        return "Turno 1"
    elif dt.time(15, 1) <= ahora <= dt.time(23, 59, 59):
        return "Turno 2"
    else:
        return "Turno 3"
    
def bins_rfid_listener_forever():
    with bins_rfid_lock:
        bins_rfid_status["running"] = True
        bins_rfid_status["last_error"] = None

    while True:
        client = None
        try:
            print(f"[RFID-BINS] Conectando a {BINS_RFID_HOST}:{BINS_RFID_PORT}...")

            with bins_rfid_lock:
                bins_rfid_status["connected"] = False
                bins_rfid_status["last_error"] = None

            client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            client.settimeout(5)
            client.connect((BINS_RFID_HOST, BINS_RFID_PORT))
            client.settimeout(None)

            print(f"[RFID-BINS] Conectado a {BINS_RFID_HOST}:{BINS_RFID_PORT}")
            print("[RFID-BINS] Escuchando tags de bins...")

            with bins_rfid_lock:
                bins_rfid_status["connected"] = True
                bins_rfid_status["last_error"] = None

            while True:
                data = client.recv(1024)
                if not data:
                    print("[RFID-BINS] Conexión cerrada por el servidor.")
                    with bins_rfid_lock:
                        bins_rfid_status["connected"] = False
                        bins_rfid_status["last_error"] = "Conexión cerrada por el servidor"
                    break

                with bins_rfid_lock:
                    bins_rfid_status["last_data_hex"] = data.hex().upper()
                    bins_rfid_status["last_event_ts"] = time.time()

                epc = _extraer_epc_desde_bytes(data)
                if not epc:
                    continue

                epc = _normalizar_tag_rfid(epc)

                with bins_rfid_lock:
                    bins_rfid_status["last_tag"] = epc
                    bins_rfid_status["last_event_ts"] = time.time()

                    if epc not in bins_rfid_tags_vistos:
                        bins_rfid_tags_vistos.add(epc)
                        bins_rfid_tags_ordenados.append(epc)
                        print("[RFID-BINS] NUEVO TAG:", epc)

        except Exception as e:
            print(f"[RFID-BINS] Error de conexión: {e}. Reintentando en 3s")
            with bins_rfid_lock:
                bins_rfid_status["connected"] = False
                bins_rfid_status["last_error"] = str(e)
                bins_rfid_status["last_event_ts"] = time.time()
            time.sleep(3)

        finally:
            try:
                if client:
                    client.close()
            except Exception:
                pass


def iniciar_bins_rfid_background():
    global bins_rfid_thread_started

    if bins_rfid_thread_started:
        print("[RFID-BINS] Hilo ya estaba iniciado.")
        return

    t = threading.Thread(target=bins_rfid_listener_forever, daemon=True)
    t.start()
    bins_rfid_thread_started = True
    print("[RFID-BINS] Hilo background iniciado.")


# ===========================================================================
# Codigo RFID para antena (FIN)
# ===========================================================================

# =========================================================
# TC22R - LECTOR RFID PARA ESCANEO DE BINES
# =========================================================
TC22R_BINS_HOST = "192.168.8.143"
TC22R_BINS_PORT = 20108

tc22r_bins_lock = threading.Lock()
tc22r_bins_thread_started = False

tc22r_bins_status = {
    "running": False,
    "connected": False,
    "last_error": None,
    "last_tag": None,
    "last_event_ts": None,
    "session_active": False,
}

tc22r_bins_events = deque(maxlen=300)   # guarda eventos de lectura
tc22r_bins_event_seq = 0


def tc22r_formatear_epc(epc: str) -> str:
    epc = (epc or "").strip().upper().replace("-", "")
    return "-".join(epc[i:i+2] for i in range(0, len(epc), 2))


def tc22r_bins_reset():
    global tc22r_bins_events, tc22r_bins_event_seq
    with tc22r_bins_lock:
        tc22r_bins_events.clear()
        tc22r_bins_event_seq = 0
        tc22r_bins_status["last_tag"] = None
        tc22r_bins_status["last_event_ts"] = None
        tc22r_bins_status["session_active"] = True


def tc22r_bins_listener_forever():
    global tc22r_bins_event_seq

    with tc22r_bins_lock:
        tc22r_bins_status["running"] = True
        tc22r_bins_status["last_error"] = None

    server = None
    try:
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind((TC22R_BINS_HOST, TC22R_BINS_PORT))
        server.listen(5)
        server.settimeout(1.0)

        print(f"[TC22R-BINS] Servidor escuchando en {TC22R_BINS_HOST}:{TC22R_BINS_PORT}")

        while True:
            try:
                conn, addr = server.accept()
            except socket.timeout:
                continue
            except Exception as e:
                with tc22r_bins_lock:
                    tc22r_bins_status["connected"] = False
                    tc22r_bins_status["last_error"] = str(e)
                time.sleep(1)
                continue

            print(f"[TC22R-BINS] Cliente conectado desde {addr[0]}:{addr[1]}")

            with tc22r_bins_lock:
                tc22r_bins_status["connected"] = True
                tc22r_bins_status["last_error"] = None

            conn.settimeout(1.0)
            buffer = ""

            try:
                while True:
                    try:
                        data = conn.recv(4096)
                    except socket.timeout:
                        continue

                    if not data:
                        print("[TC22R-BINS] Lectura finalizada. Esperando nueva conexión...")
                        break

                    texto = data.decode("utf-8", errors="ignore")
                    buffer += texto

                    while "\n" in buffer:
                        linea, buffer = buffer.split("\n", 1)
                        epc = linea.strip()

                        if not epc:
                            continue

                        epc_formateado = tc22r_formatear_epc(epc)

                        with tc22r_bins_lock:
                            tc22r_bins_event_seq += 1
                            evt = {
                                "id": tc22r_bins_event_seq,
                                "tag": epc_formateado,
                                "ts": time.time(),
                            }
                            tc22r_bins_events.append(evt)
                            tc22r_bins_status["last_tag"] = epc_formateado
                            tc22r_bins_status["last_event_ts"] = evt["ts"]
                            tc22r_bins_status["session_active"] = True

                        print(f"[TC22R-BINS] TAG LEÍDO: {epc_formateado}")

            except Exception as e:
                print(f"[TC22R-BINS] Error en conexión: {e}")
                with tc22r_bins_lock:
                    tc22r_bins_status["last_error"] = str(e)
            finally:
                try:
                    conn.close()
                except Exception:
                    pass

                with tc22r_bins_lock:
                    tc22r_bins_status["connected"] = False

    except Exception as e:
        print(f"[TC22R-BINS] Error fatal del servidor: {e}")
        with tc22r_bins_lock:
            tc22r_bins_status["running"] = False
            tc22r_bins_status["connected"] = False
            tc22r_bins_status["last_error"] = str(e)
    finally:
        try:
            if server:
                server.close()
        except Exception:
            pass


def iniciar_tc22r_bins_background():
    global tc22r_bins_thread_started

    if tc22r_bins_thread_started:
        print("[TC22R-BINS] Hilo ya estaba iniciado.")
        return

    t = threading.Thread(target=tc22r_bins_listener_forever, daemon=True)
    t.start()
    tc22r_bins_thread_started = True
    print("[TC22R-BINS] Hilo background iniciado.")


TEXTOS = { 
    "es": {
        "language": "Lenguaje",
        "spanish": "Español",
        "english": "Inglés",
        "Welcome": "Bienvenido",
        "Traceability System": "Sistema de trazabilidad",
        "login": "Iniciar sesión",
        "logout": "Cerrar sesión",
        "step": "Paso",
        "unit": "Unidad",
        "cycle_start": "Inicio ciclo",
        "cycle_finish": "Fin ciclo",
        "view_cycle": "Ver ciclo",
        "lcvd_cycle_finished": "Ciclo LCVD finalizado.",
        "Unit" : "Unidad",
        "Ciclos LCVD en curso": "Ciclos LCVD en curso",
        "Gestionar usuarios" : "Gestionar usuarios",
        "Ciclos UPS en curso" : "Ciclos UPS en curso",
        "Ver ciclo" : "Ver ciclo",
        "Lote" : "Lote",
        "Orden" : "Orden",
        "Inicio ciclo" : "Inicio ciclo",
        "Administrador" : "Administrador",
        "Gestionar usuarios" : "Gestionar usuarios",
        "Usuario" : "Usuario",
        "Nivel" : "Nivel",
        "Cerrar sesión" : "Cerrar sesión" ,
        "Iniciar sesión":"Iniciar sesión",
        "Usuarios registrados" : "Usuarios registrados",
        "Agregar nuevo" :"Agregar nuevo",
        "Nombre" : "Nombre",
        "Acciones" :"Acciones",
        "Editar" :"Editar",
        "Eliminar" :"Eliminar",
        "No hay usuarios registrados." :"No hay usuarios registrados.", 
        "Gestión de Usuarios" : "Gestión de Usuarios",
        "Crear nuevo usuario" :"Crear nuevo usuario",
        "Usuario" : "Usuario",
        "Supervisor" : "Supervisor",
        "Historial de la Unidad" : "Historial de la Unidad",
        "Número de Lote" : "Número de Lote",
        "Número de Orden" : "Número de Orden",
        "No hay historial para esta unidad." : "No hay historial para esta unidad.",
        "Volver" : "Volver",
        "Paso" : "Paso",
        "Fecha" : "Fecha",
        "Duración" : "Duración",
        "LCVD - Unidad #" : "LCVD - Unidad #",
        "Estado" : "Estado",
        "En curso" : "En curso",
        "Listo para iniciar" : "Listo para iniciar",
        "Iniciar ciclo" : "Iniciar ciclo",
        "Tiempo transcurrido" : "Tiempo transcurrido",
        "Pausar" : "Pausar",
        "Reanudar" : "Reanudar",
        "Abortar" : "Abortar",
        "Finalizar ciclo" : "Finalizar ciclo",
        "Registrar unidad en paso:" :"Registrar unidad en paso:",
        'Número de Lote' : 'Número de Lote',
        'Número de Orden' : 'Número de Orden',
        'system_title' : 'Título del sistema',
        'lcvd_running' : 'LCVD en ejecución',
        'ups_running' : 'UPS en ejecución',
        'aleacion_running' : 'Aireación Secundaria en ejecución',
        "Dry Cell en curso":"Dry Cell en curso",
        "WIP LCVD en curso" :"WIP LCVD en curso",
        "Unidad # " : "Unidad # ",
        "Holding Chamber en curso" : "Holding Chamber en curso",

    },
    "en": {
        "language": "Language",
        "spanish": "Spanish",
        "english": "English",
        "Welcome": "Welcome",
        "Traceability System": "Traceability System",
        "login": "Login",
        "logout": "Logout",
        "step": "Step",
        "unit": "Unit",
        "cycle_start": "Cycle start",
        "cycle_finish": "Cycle finish",
        "view_cycle": "View cycle",
        "lcvd_cycle_finished": "LCVD cycle finished.",
        "Unit" : "Unit",
        "Ciclos LCVD en curso" : "LCVD cycles in progress",
        "Gestionar usuarios" : "Manage users",
        "Ciclos UPS en curso" :"UPS cycles in progress",
        "Ver ciclo" : "View cycle",
        "Lote" : "Lot",
        "Orden" : " Order",
        "Inicio ciclo" : "Start of cycle",
        "Administrador" : "Administrator",
        "Gestionar usuarios" : "Manage users",
        "Usuario" : "User",
        "Nivel" : "Level",
        "Cerrar sesión" : "Log out",
        "Iniciar sesión" : "Login",
        "Usuarios registrados" : "Registered Users",
        "Agregar nuevo" : "Add new",
        "Nombre" : "Name",
        "Acciones" : "Actions",
        "Editar": "Edit",
        "Eliminar" : "Remove",
        "No hay usuarios registrados." : "There are no registered users.",
        "Gestión de Usuarios" : "User Management",
        "Crear nuevo usuario" :"Create new user",
        "Usuario" :"User",
        "Supervisor" : "Supervisor.",
        "Historial de la Unidad" :"Unit History",
        "Número de Lote":"Lot Number",
        "Número de Orden" : "Order Number",
        "No hay historial para esta unidad." : "There is no record for this unit.",
        "Volver" : "Return",
        "Paso" : "Step",
        "Fecha" : "Date",
        "Duración": "Duration",
        "LCVD - Unidad #" : "LCVD - Unit #",
        "Estado" : "State",
        "En curso" : "In progress",
        "Listo para iniciar" : "Ready to start",
        "Iniciar ciclo" : "Start cycle",
        "Tiempo transcurrido" : "Time elapsed",
        "Pausar": "Pause",
        "Reanudar": "Resume",
        "Abortar" : "Abort",
        "Finalizar ciclo" : "End of cycle",
        "Registrar unidad en paso:" : "Record unit in step:",
        'Número de Lote' : 'Batch Number',
        'Número de Orden' : 'Order Number',
        'system_title' : 'system_title',
        'lcvd_running' : 'LCVD running' ,
        'ups_running' :  'UPS running' ,
        'aleacion_running' : 'Secundary Aeration running',
        'Dry Cell en curso':'Dry Cell Running',
        "WIP LCVD en curso" :"WIP LCVD Running",
        "Unidad # " : "Unit",
        "Holding Chamber en curso" : "Holding Chamber Running",

    }
}

TAG_TEMP_HOLDING_CHAMBER = "Temp_Holiding_Chamber"

HOLDING_TEMP_SETPOINT = 40.0
HOLDING_TEMP_TOLERANCE = 0.5   

TAG_TEMP_BACKPACKAGING = "Temp_Backpackaging"   
BACKPACKAGING_TEMP_SETPOINT = 45.0
BACKPACKAGING_TEMP_TOLERANCE = 0.5

BACKPACKAGING_TEMP_OUT_OF_RANGE_TRIGGER_S = 1   # ajustable luego
HOLDING_TEMP_OUT_OF_RANGE_TRIGGER_S = 1         # ajustable luego

TAG_LCVD_START = 'START_LCVD'
#TAG_LCVD_START = 'Chamber.Pause'
TAG_LCVD_STOP  = 'STOP_LCVD'
PASO_LCVD = "LCVD"

TAG_UPS_START = 'START_UPS'
TAG_UPS_STOP  = 'STOP_UPS'
PASO_UPS = "UPS"

TAG_ABORT_LCVD  = 'ABORT_LCVD'
TAG_PAUSE_LCVD  = 'PAUSE_LCVD'
TAG_RESUME_LCVD = 'RESUME_LCVD'
TAG_FIHISH_LCVD = 'FIHISH_LCVD'

TAG_UNIT_REGISTERED = 'UNIT_REGIS'
TAG_UNIT_REG_OUT = "BTS_START"


PLC_IP = "192.168.1.220"
#PLC_IP = "192.168.1.100"

def leer_tag_float(tag):
    ok, value = leer_tag(tag)

    if not ok:
        return False, None, f"No se pudo leer el tag {tag}"

    try:
        return True, float(value), None
    except Exception as e:
        return False, None, f"Valor inválido en {tag}: {value} ({e})"



app = Flask(__name__)
app.secret_key = 'mi_clave_secreta'

DATABASE = 'b5_backpackaging.db'


PASOS = [
    'Aleacion Secundaria',
    'Dry Cell',
    'WIP LCVD',
    'LCVD',
    'Holding Chamber',
    'UPS'
]

UPS_MAX_BIN_SECONDS = 60 * 60  # 60 minutos
PASO_UPS = "UPS"

PASO_ALEACION = "Aleacion Secundaria"  # interno / BD

PASO_LABELS = {
    PASO_ALEACION: "Aireación Secundaria",  # lo que verá el usuario
}

PASO_DRY_CELL = "Dry Cell"
PASO_WIP_LCVD = "WIP LCVD"
PASO_HOLDING_CHAMBER = "Holding Chamber"

PROCESOS_GENERICOS = {
    "aleacion-secundaria": "Aleacion Secundaria",
    "dry-cell": "Dry Cell",
    "wip-lcvd": "WIP LCVD",
    "holding-chamber": "Holding Chamber",
}
FAMILIAS = {"Biosyn", "Caproysn", "Maxon", "Polysorb"}
EMPAQUES = {"Single Pack", "Double Stack", "Wide Pack"}
SIZES = ["2", "1", "0", "1/0", "2/0", "3/0", "4/0", "5/0", "6/0", "7/0"]

PASO_A_SLUG = {v: k for k, v in PROCESOS_GENERICOS.items()}

PASOS_PRE_BINES = {
    PASO_ALEACION,
    "Dry Cell",
    PASO_WIP_LCVD,
    "LCVD",
    PASO_HOLDING_CHAMBER,
    "UPS",
}

PASOS_CON_BINES = {
    PASO_ALEACION,
    "Dry Cell",
    PASO_WIP_LCVD,
    "LCVD",
    PASO_HOLDING_CHAMBER,
    "UPS",
}

# =========================================================
# Reglas de validación por Empaque + Familia + Size
# (basadas en tus TABLAS 1/2/3)
# =========================================================

def _rule(min_dias, max_dias, expos_h, drycell_min_h):
    return {
        "min_dias": min_dias,
        "max_dias": max_dias,
        "exposicion_h": expos_h,          # lo usarás más adelante
        "drycell_min_h": drycell_min_h,   # None = N/A
    }

REGLAS = {
    # -------------------------
    # SINGLE PACK (TABLA 1)
    # -------------------------
    ("Single Pack", "Polysorb", "2"):   _rule(1, 7, 672, None),
    ("Single Pack", "Polysorb", "1"):   _rule(1, 7, 672, None),
    ("Single Pack", "Polysorb", "0"):   _rule(1, 7, 672, None),
    ("Single Pack", "Polysorb", "2/0"): _rule(1, 7, 672, None),
    ("Single Pack", "Polysorb", "3/0"): _rule(1, 7, 672, None),
    ("Single Pack", "Polysorb", "4/0"): _rule(1, 7, 672, None),
    ("Single Pack", "Polysorb", "5/0"): _rule(1, 7, 672, None),
    ("Single Pack", "Polysorb", "6/0"): _rule(5, 7, 672, 24),
    ("Single Pack", "Polysorb", "7/0"): _rule(5, 7, 672, 24),

    ("Single Pack", "Caproysn", "1"):   _rule(3, 7, 504, 24),
    ("Single Pack", "Caproysn", "0"):   _rule(3, 7, 504, 24),
    ("Single Pack", "Caproysn", "2/0"): _rule(3, 7, 504, 24),
    ("Single Pack", "Caproysn", "3/0"): _rule(3, 7, 504, 24),
    ("Single Pack", "Caproysn", "4/0"): _rule(3, 7, 504, 24),
    ("Single Pack", "Caproysn", "5/0"): _rule(3, 7, 504, 24),
    ("Single Pack", "Caproysn", "6/0"): _rule(3, 7, 504, 24),

    ("Single Pack", "Biosyn", "1"):   _rule(3, 7, 672, 24),
    ("Single Pack", "Biosyn", "0"):   _rule(3, 7, 672, 24),
    ("Single Pack", "Biosyn", "2/0"): _rule(3, 7, 672, 24),
    ("Single Pack", "Biosyn", "3/0"): _rule(3, 7, 672, 24),
    ("Single Pack", "Biosyn", "4/0"): _rule(3, 7, 672, 24),
    ("Single Pack", "Biosyn", "5/0"): _rule(3, 7, 672, 24),
    ("Single Pack", "Biosyn", "6/0"): _rule(3, 7, 672, 24),

    ("Single Pack", "Maxon", "1"):   _rule(3, 4, 576, 24),
    ("Single Pack", "Maxon", "0"):   _rule(3, 4, 576, 24),
    ("Single Pack", "Maxon", "2/0"): _rule(3, 4, 576, 24),
    ("Single Pack", "Maxon", "3/0"): _rule(3, 4, 576, 24),
    ("Single Pack", "Maxon", "4/0"): _rule(3, 4, 576, 24),
    ("Single Pack", "Maxon", "5/0"): _rule(3, 4, 744, 24),
    ("Single Pack", "Maxon", "6/0"): _rule(3, 4, 744, 24),

    # -------------------------
    # DOUBLE STACK (TABLA 2)
    # -------------------------
    ("Double Stack", "Polysorb", "2"):   _rule(1, 7, 672, None),
    ("Double Stack", "Polysorb", "1"):   _rule(1, 7, 672, None),
    ("Double Stack", "Polysorb", "0"):   _rule(1, 7, 672, None),
    ("Double Stack", "Polysorb", "2/0"): _rule(1, 7, 672, None),
    ("Double Stack", "Polysorb", "3/0"): _rule(1, 7, 672, None),
    ("Double Stack", "Polysorb", "4/0"): _rule(1, 7, 672, None),
    ("Double Stack", "Polysorb", "5/0"): _rule(1, 7, 672, None),

    ("Double Stack", "Caproysn", "1"):   _rule(3, 7, 504, 24),
    ("Double Stack", "Caproysn", "0"):   _rule(3, 7, 504, 24),
    ("Double Stack", "Caproysn", "2/0"): _rule(3, 7, 504, 24),
    ("Double Stack", "Caproysn", "3/0"): _rule(3, 7, 504, 24),

    ("Double Stack", "Biosyn", "1"):   _rule(3, 7, 672, 24),
    ("Double Stack", "Biosyn", "0"):   _rule(3, 7, 672, 24),
    ("Double Stack", "Biosyn", "3/0"): _rule(3, 7, 672, 24),
    ("Double Stack", "Biosyn", "4/0"): _rule(3, 7, 672, 24),

    ("Double Stack", "Maxon", "1"):   _rule(3, 4, 576, 24),
    ("Double Stack", "Maxon", "3/0"): _rule(3, 4, 576, 24),
    ("Double Stack", "Maxon", "4/0"): _rule(3, 4, 744, 24),
    ("Double Stack", "Maxon", "5/0"): _rule(3, 4, 744, 24),

    # -------------------------
    # WIDE PACK (TABLA 3)
    # -------------------------
    ("Wide Pack", "Polysorb", "2"):   _rule(4, 7, 672, 24),
    ("Wide Pack", "Polysorb", "1"):   _rule(4, 7, 672, 24),
    ("Wide Pack", "Polysorb", "0"):   _rule(4, 7, 672, 24),
    ("Wide Pack", "Polysorb", "2/0"): _rule(4, 7, 672, 24),
    ("Wide Pack", "Polysorb", "3/0"): _rule(4, 7, 672, 24),
    ("Wide Pack", "Polysorb", "4/0"): _rule(4, 7, 672, 24),
    ("Wide Pack", "Polysorb", "5/0"): _rule(4, 7, 672, 24),

    ("Wide Pack", "Caproysn", "1"):   _rule(4, 7, 504, 24),
    ("Wide Pack", "Caproysn", "0"):   _rule(4, 7, 504, 24),
    ("Wide Pack", "Caproysn", "2/0"): _rule(4, 7, 504, 24),
    ("Wide Pack", "Caproysn", "3/0"): _rule(4, 7, 504, 24),

    ("Wide Pack", "Biosyn", "1"):   _rule(4, 7, 672, 24),
    ("Wide Pack", "Biosyn", "0"):   _rule(4, 7, 672, 24),
    ("Wide Pack", "Biosyn", "2/0"): _rule(4, 7, 672, 24),
    ("Wide Pack", "Biosyn", "3/0"): _rule(4, 7, 672, 24),

    ("Wide Pack", "Maxon", "1"):   _rule(3, 4, 576, 24),
    ("Wide Pack", "Maxon", "0"):   _rule(3, 4, 576, 24),
    ("Wide Pack", "Maxon", "2/0"): _rule(3, 4, 576, 24),
    ("Wide Pack", "Maxon", "3/0"): _rule(3, 4, 576, 24),
}

def obtener_regla(empaque: str, familia: str, size: str):
    return REGLAS.get(((empaque or "").strip(), (familia or "").strip(), (size or "").strip()))

SIMULAR_PASS_AIREACION = False # cámbialo a True solo para pruebas
SIMULAR_PASS_DRYCELL = False
SIMULAR_PASS_HOLDING = False  # True solo para pruebas
HOLDING_MAX_HOURS = 3
HOLDING_MAX_SECONDS = 3 * 3600  # 3 horas 

def parse_iso_z(s: str) -> datetime:
    # "YYYY-MM-DDTHH:MM:SSZ"
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


PASO_AIREACION = "Aireación Secundaria"  # usa EXACTAMENTE el mismo texto que tienes en PASOS
PASO_DRYCELL   = "Dry Cell"


FONDOS_POR_PASO = {
    PASO_ALEACION: "18.png",      # Aireación Secundaria (interno: Aleacion Secundaria)
    "Dry Cell": "19.png",
    PASO_WIP_LCVD: "20.png",
    PASO_HOLDING_CHAMBER: "21.png",

    "LCVD": "23.png",
    "UPS": "22.png",
}

FONDO_DEFAULT = "4.jpg"

MAX_BINES_LCVD = 42

from datetime import datetime, timezone

def requiere_niveles(*niveles_permitidos):
    """
    Decorador para restringir acceso a rutas según nivel de usuario.
    Ejemplo:
        @requiere_niveles('Administrador', 'Supervisor')
    """
    def wrapper(f):
        @wraps(f)
        def decorated_function(*args, **kwargs):
            nivel = session.get('nivel')
            if nivel not in niveles_permitidos:
                flash("No tienes permiso para acceder a esta sección.", "danger")
                return redirect(url_for('dashboard'))
            return f(*args, **kwargs)
        return decorated_function
    return wrapper

def _cerrar_ciclo_proceso(conn, id_unidad, paso, accion="finish"):
    paso = (paso or "").strip()

    # Normalizar labels
    if paso in {"Aireación Secundaria", "Aireacion Secundaria", "Aleación Secundaria", "Aleacion Secundaria"}:
        paso = PASO_ALEACION

    # 1) Buscar ciclo activo
    ciclo = conn.execute("""
        SELECT id, inicio
        FROM procesos_ciclos
        WHERE id_unidad = ? AND paso = ? AND fin IS NULL
        ORDER BY id DESC
        LIMIT 1
    """, (id_unidad, paso)).fetchone()

    if not ciclo:
        return False, "No hay ciclo activo para cerrar."

    # 2) Datos unidad
    u = conn.execute("""
        SELECT familia, empaque, size, horas_exposicion_recibidas
        FROM unidades
        WHERE id = ?
    """, (id_unidad,)).fetchone()

    familia = ((u["familia"] if u else "") or "").strip()
    empaque = ((u["empaque"] if u else "") or "").strip()
    size    = ((u["size"] if u else "") or "").strip()
    horas_exposicion_recibidas = (u["horas_exposicion_recibidas"] if u else 0)

    fin_utc = ahora_iso()

    # 3) Duración
    try:
        inicio_dt = datetime.strptime(
            ciclo["inicio"], "%Y-%m-%dT%H:%M:%SZ"
        ).replace(tzinfo=timezone.utc)

        duracion_s = int((datetime.now(timezone.utc) - inicio_dt).total_seconds())
        if duracion_s < 0:
            duracion_s = 0

    except Exception as e:
        return False, f"Error calculando duración: {e}"

    accion_norm = (accion or "").strip().lower()

    resultado = "PASS"
    resultado_proceso = "PASS"
    motivo_fallo = None

    invitro_required = 0
    invitro_motivo = None
    eto_required = 0
    eto_motivo = None

    exposure_required = 0
    exposure_motivo = None

    if accion_norm == "abort":
        resultado = "FAIL"
        resultado_proceso = "FAIL"
        motivo_fallo = "Abortado por usuario/PLC."

    elif accion_norm == "finish":

        # ---------- AIREACIÓN ----------
        if paso == PASO_ALEACION:
            limits = _aireacion_limits(empaque, familia, size)

            if SIMULAR_PASS_AIREACION:
                pass
            else:
                if not limits:
                    resultado = "FAIL"
                    resultado_proceso = "FAIL"
                    motivo_fallo = "No hay regla de Aireación definida."
                else:
                    min_d, max_d = limits

                    # Producción:
                    min_s = int(min_d * 86400)
                    max_s = int(max_d * 86400)

                    # # Pruebas:
                    # min_s = int(min_d * 1)
                    # max_s = int(max_d * 1)

                    if duracion_s < min_s:
                        resultado = "FAIL"
                        resultado_proceso = "FAIL"
                        motivo_fallo = "Esta orden debe ser sometida a una prueba de ETO"
                        eto_required = 1
                        eto_motivo = "Tiempo de Aireación por debajo del mínimo"

                    elif duracion_s > max_s:
                        resultado = "FAIL"
                        resultado_proceso = "FAIL"
                        motivo_fallo = "Esta orden debe ser sometida a una prueba de Invitro"
                        invitro_required = 1
                        invitro_motivo = "Tiempo de Aireación excedido"

            # ---------- CONTROL DE EXPOSICIÓN ----------
            max_exposicion_h = _exposicion_max_horas(empaque, familia, size)
            exposicion_total_h = _exposicion_total_horas(horas_exposicion_recibidas, duracion_s)

            print(
                f"[EXPOSICION] unidad={id_unidad} "
                f"base_h={horas_exposicion_recibidas} "
                f"duracion_s={duracion_s} "
                f"total_h={exposicion_total_h:.2f} "
                f"max_h={max_exposicion_h}"
            )

            if max_exposicion_h is not None and exposicion_total_h > max_exposicion_h:
                exposure_required = 1
                invitro_required = 1
                invitro_motivo = "Exposure hours exceeded"

                exposure_motivo = (
                    f"Exposure hours exceeded: {exposicion_total_h:.2f}h > {max_exposicion_h:.2f}h"
                )

                resultado = "FAIL"
                resultado_proceso = "FAIL"
                motivo_fallo = "Esta orden excedió las horas de exposición permitidas y debe ser sometida a una prueba de Invitro"

        # ---------- DRY CELL ----------
        elif paso == PASO_DRY_CELL:
            min_h = _drycell_min_hours(empaque, familia, size)

            if SIMULAR_PASS_DRYCELL:
                pass
            else:
                if min_h is None:
                    resultado = "FAIL"
                    resultado_proceso = "FAIL"
                    motivo_fallo = "No hay regla de Dry Cell definida para esta combinación."
                else:
                    # Producción:
                    # min_s = int(min_h * 3600)

                    # # Pruebas:
                    min_s = int(min_h * 1)

                    if duracion_s < min_s:
                        resultado = "FAIL"
                        resultado_proceso = "FAIL"
                        motivo_fallo = "Esta orden debe ser sometida a una prueba de Invitro"
                        invitro_required = 1
                        invitro_motivo = "Dry Cell por debajo del tiempo mínimo"

        # ---------- HOLDING CHAMBER ----------
        elif paso == PASO_HOLDING_CHAMBER:
            if SIMULAR_PASS_HOLDING:
                pass
            else:
                if duracion_s > HOLDING_MAX_SECONDS:
                    resultado = "FAIL"
                    resultado_proceso = "FAIL"
                    motivo_fallo = "Unidad vencida, favor procesar en LCVD nuevamente"

    else:
        return False, f"Acción desconocida: {accion}"

    # 5) Guardar ciclo
    conn.execute("""
        UPDATE procesos_ciclos
        SET
            fin = ?,
            duracion_s = ?,
            resultado = ?,
            resultado_proceso = ?,
            motivo_fallo = ?
        WHERE id = ?
    """, (
        fin_utc,
        duracion_s,
        resultado,
        resultado_proceso,
        motivo_fallo,
        ciclo["id"]
    ))

    # 6) Reflejar fin en unidades
    if invitro_required or eto_required or exposure_required:
        conn.execute("""
            UPDATE unidades
            SET fecha_fin = ?,
                invitro_required = CASE WHEN ? = 1 THEN 1 ELSE invitro_required END,
                invitro_motivo = CASE WHEN ? = 1 THEN ? ELSE invitro_motivo END,
                eto_required = CASE WHEN ? = 1 THEN 1 ELSE eto_required END,
                eto_motivo = CASE WHEN ? = 1 THEN ? ELSE eto_motivo END,
                exposure_required = CASE WHEN ? = 1 THEN 1 ELSE exposure_required END,
                exposure_motivo = CASE WHEN ? = 1 THEN ? ELSE exposure_motivo END
            WHERE id = ?
        """, (
            now_str(),
            invitro_required,
            invitro_required,
            invitro_motivo,
            eto_required,
            eto_required,
            eto_motivo,
            exposure_required,
            exposure_required,
            exposure_motivo,
            id_unidad
        ))
    else:
        conn.execute("""
            UPDATE unidades
            SET fecha_fin = ?
            WHERE id = ?
        """, (now_str(), id_unidad))

    # 7) Liberar bines si aplica
    if paso == "UPS" and accion_norm == "finish":
        _liberar_bines_de_unidad(conn, id_unidad)

    # 8) Respuesta
    if resultado == "FAIL":
        return True, f"FAIL: {motivo_fallo}"

    return True, "PASS"

def _ultimo_resultado_lcvd(cur, id_unidad):
    """
    Devuelve info del último ciclo LCVD de la unidad.
    """
    row = cur.execute("""
        SELECT id, fin, UPPER(COALESCE(resultado, '')) AS resultado
        FROM procesos_ciclos
        WHERE id_unidad = ?
          AND paso = 'LCVD'
        ORDER BY id DESC
        LIMIT 1
    """, (id_unidad,)).fetchone()

    if not row:
        return None

    return {
        "id": row["id"],
        "fin": row["fin"],
        "resultado": row["resultado"]
    }

def _cantidad_ciclos_lcvd(cur, id_unidad):
    row = cur.execute("""
        SELECT COUNT(*) AS n
        FROM procesos_ciclos
        WHERE id_unidad = ?
          AND paso = 'LCVD'
    """, (id_unidad,)).fetchone()

    return int(row["n"] or 0)

def _exportar_ordenes_prueba_excel(unidades, titulo_hoja="Pruebas"):
    from io import BytesIO
    from openpyxl import Workbook
    from openpyxl.styles import PatternFill, Font, Alignment

    wb = Workbook()
    ws = wb.active
    ws.title = titulo_hoja[:31]

    headers = [
        "ID",
        "Lote",
        "Orden",
        "Turno",
        "Bines",
        "Familia",
        "Empaque",
        "Size",
        "Usuario",
        "Fecha registro",
        "Inicio ciclo",
        "Fin ciclo",
        "Duración",
        "Estatus",
        "Resultado",
        "Motivo fallo",
    ]

    ws.append(headers)

    header_fill = PatternFill(fill_type="solid", fgColor="1F4E78")
    header_font = Font(color="FFFFFF", bold=True)

    for col_idx, _header in enumerate(headers, start=1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center")

    for u in unidades:
        invitro_required = bool(u.get("invitro_required"))
        invitro_resultado = (u.get("invitro_resultado") or "").strip().upper()
        eto_required = bool(u.get("eto_required"))
        eto_resultado = (u.get("eto_resultado") or "").strip().upper()

        estatus = u.get("estatus")

        if not estatus:
            if "Invitro" in titulo_hoja:
                if invitro_resultado in {"PASS", "FAIL"}:
                    estatus = "Invitro Test Performed"
                elif invitro_required:
                    estatus = "Invitro Required"
                else:
                    estatus = "—"

            elif "ETO" in titulo_hoja:
                if eto_resultado in {"PASS", "FAIL"}:
                    estatus = "ETO Test Performed"
                elif eto_required:
                    estatus = "ETO Required"
                else:
                    estatus = "—"
            else:
                estatus = "—"

        resultado = (
            u.get("invitro_resultado")
            or u.get("eto_resultado")
            or u.get("resultado_proceso")
            or u.get("resultado")
        )

        ws.append([
            u.get("id"),
            u.get("numero_lote"),
            u.get("numero_orden"),
            u.get("turno"),
            u.get("cantidad_bines"),
            u.get("familia"),
            u.get("empaque"),
            u.get("size"),
            u.get("usuario"),
            u.get("fecha_registro"),
            u.get("inicio_ciclo"),
            u.get("fin_ciclo"),
            u.get("duracion"),
            estatus,
            resultado,
            u.get("motivo_fallo"),
        ])

    widths = {
        "A": 10, "B": 18, "C": 18, "D": 12, "E": 10,
        "F": 16, "G": 16, "H": 10, "I": 18, "J": 22,
        "K": 22, "L": 22, "M": 14, "N": 24, "O": 16, "P": 40
    }

    for col, width in widths.items():
        ws.column_dimensions[col].width = width

    for row in ws.iter_rows(min_row=2):
        for cell in row:
            cell.alignment = Alignment(vertical="top", wrap_text=True)

    output = BytesIO()
    wb.save(output)
    output.seek(0)
    return output

def _alerta_proximo_vencer_aireacion(inicio_utc: str, empaque: str, familia: str, size: str):
    """
    Retorna:
      {
        "mostrar": bool,
        "mensaje": str | None,
        "segundos_restantes": int | None
      }

    Regla:
    - Solo aplica a Aireación.
    - Muestra alerta cuando falta 1 hora o menos para el máximo permitido.
    """

    if not inicio_utc:
        return {"mostrar": False, "mensaje": None, "segundos_restantes": None}

    limits = _aireacion_limits((empaque or "").strip(), (familia or "").strip(), (size or "").strip())
    if not limits:
        return {"mostrar": False, "mensaje": None, "segundos_restantes": None}

    _, max_d = limits

    try:
        inicio_dt = datetime.strptime(inicio_utc, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        ahora_dt = datetime.now(timezone.utc)

        # Producción:
        #max_s = int(max_d * 86400)
        max_s = int(max_d * 1) #simulador de hora a segundo

        # Si quieres probar rápido en ambiente de prueba, comenta la línea de arriba
        # y usa por ejemplo esta:
        # max_s = int(max_d * 1)

        transcurrido_s = int((ahora_dt - inicio_dt).total_seconds())
        if transcurrido_s < 0:
            transcurrido_s = 0

        restantes_s = max_s - transcurrido_s

        #if 0 < restantes_s <= 3600:
        if 0 < restantes_s <= 4:  #simulador de hora a segundo
            return {
                "mostrar": True,
                "mensaje": "Unidad próximo a vencer",
                "segundos_restantes": restantes_s
            }

        return {"mostrar": False, "mensaje": None, "segundos_restantes": restantes_s}

    except Exception:
        return {"mostrar": False, "mensaje": None, "segundos_restantes": None}

def _drycell_limits_visual(empaque: str, familia: str, size: str):
    """
    Retorna:
      (min_horas, max_horas_visual)

    - min_horas viene de _drycell_min_hours(...)
    - max_horas_visual se toma de REGLAS[(empaque, familia, size)]['exposicion_h']
    """
    empaque = (empaque or "").strip()
    familia = (familia or "").strip()
    size = (size or "").strip()

    min_h = _drycell_min_hours(empaque, familia, size)

    regla = REGLAS.get((empaque, familia, size))
    max_h = None
    if regla:
        max_h = regla.get("exposicion_h")

    return min_h, max_h

def _exposicion_total_horas(horas_exposicion_recibidas, duracion_s):
    """
    Retorna las horas totales de exposición:
    horas_exposicion_recibidas + horas transcurridas en Aireación
    """
    try:
        base_h = float(horas_exposicion_recibidas or 0)
    except Exception:
        base_h = 0.0

    try:
        aireacion_h = float(duracion_s or 0) / 3600.0
    except Exception:
        aireacion_h = 0.0

    return base_h + aireacion_h

def _exposicion_max_horas(empaque: str, familia: str, size: str):
    regla = REGLAS.get(((empaque or "").strip(), (familia or "").strip(), (size or "").strip()))
    if not regla:
        return None
    return regla.get("exposicion_h")

def _exposure_status_live(horas_exposicion_recibidas, inicio_utc, empaque, familia, size):
    """
    Evalúa en vivo si la unidad ya excedió las horas de exposición permitidas.

    Retorna:
    {
        "exceeded": bool,
        "warning": bool,
        "segundos_restantes": int | None,
        "exposicion_total_h": float,
        "exposicion_max_h": float | None,
        "motivo": str | None
    }
    """
    max_h = _exposicion_max_horas(empaque, familia, size)

    try:
        base_h = float(horas_exposicion_recibidas or 0)
    except Exception:
        base_h = 0.0

    if not inicio_utc or max_h is None:
        return {
            "exceeded": False,
            "warning": False,
            "segundos_restantes": None,
            "exposicion_total_h": base_h,
            "exposicion_max_h": max_h,
            "motivo": None
        }

    try:
        inicio_dt = datetime.strptime(inicio_utc, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        duracion_s = int((datetime.now(timezone.utc) - inicio_dt).total_seconds())
        if duracion_s < 0:
            duracion_s = 0
    except Exception:
        duracion_s = 0

    # =========================================================
    # SIMULADOR:
    # 1 hora = 1 segundo
    exposicion_total_h = base_h + float(duracion_s)
    horas_restantes = max_h - exposicion_total_h
    segundos_restantes = int(horas_restantes)
    warning = 0 < horas_restantes <= 24

    # =========================================================
    # PRODUCCIÓN:
    # exposicion_total_h = base_h + (duracion_s / 3600.0)
    # horas_restantes = max_h - exposicion_total_h
    # segundos_restantes = int(horas_restantes * 3600)
    # warning = 0 < horas_restantes <= 24
    # =========================================================

    exceeded = exposicion_total_h > max_h

    motivo = None
    if exceeded:
        motivo = f"Exposure hours exceeded: {exposicion_total_h:.2f}h > {max_h:.2f}h"

    return {
        "exceeded": exceeded,
        "warning": warning,
        "segundos_restantes": segundos_restantes,
        "exposicion_total_h": exposicion_total_h,
        "exposicion_max_h": max_h,
        "motivo": motivo
    }

def _ids_lcvd_activos(conn):
    rows = conn.execute("""
        SELECT DISTINCT id_unidad
        FROM procesos_ciclos
        WHERE paso = 'LCVD'
          AND fin IS NULL
        ORDER BY id_unidad DESC
    """).fetchall()
    return [r["id_unidad"] for r in rows]

def _registrar_unidades_activas_en_alarma(conn, id_alarma, area):
    fecha_local = hora_local()
    cur = conn.cursor()

    if area == "Backpackaging":
        pasos = ["WIP LCVD", "UPS"]
    elif area == "Holding Chamber":
        pasos = ["Holding Chamber"]
    else:
        pasos = []

    if not pasos:
        return

    placeholders = ",".join(["?"] * len(pasos))

    rows = cur.execute(f"""
        SELECT id, paso_actual
        FROM unidades
        WHERE paso_actual IN ({placeholders})
    """, pasos).fetchall()

    for r in rows:
        existe = cur.execute("""
            SELECT 1
            FROM temperatura_alarmas_unidades
            WHERE id_alarma = ? AND id_unidad = ?
            LIMIT 1
        """, (id_alarma, r["id"])).fetchone()

        if existe:
            continue

        cur.execute("""
            INSERT INTO temperatura_alarmas_unidades
            (id_alarma, area, id_unidad, paso, fecha_registro, accion_aplicada)
            VALUES (?, ?, ?, ?, ?, 0)
        """, (
            id_alarma,
            area,
            r["id"],
            r["paso_actual"],
            fecha_local
        ))

def _aplicar_accion_backpackaging_fuera_rango(conn, id_alarma):
    cur = conn.cursor()
    ahora_local = hora_local()

    rows = cur.execute("""
        SELECT tau.id_unidad
        FROM temperatura_alarmas_unidades tau
        WHERE tau.id_alarma = ?
          AND tau.area = 'Backpackaging'
          AND tau.accion_aplicada = 0
    """, (id_alarma,)).fetchall()

    for r in rows:
        id_unidad = r["id_unidad"]

        cur.execute("""
            UPDATE unidades
            SET invitro_required = 1,
                invitro_motivo = ?
            WHERE id = ?
        """, (
            "Temperatura de area de Backpackaging fuera de rango",
            id_unidad
        ))

        cur.execute("""
            UPDATE temperatura_alarmas_unidades
            SET accion_aplicada = 1
            WHERE id_alarma = ? AND id_unidad = ?
        """, (id_alarma, id_unidad))

        cols = [x["name"] for x in cur.execute("PRAGMA table_info(historial)").fetchall()]
        insert_cols = ["id_unidad", "paso", "usuario", "nivel_usuario", "fecha"]
        values = [id_unidad, "Sistema", "SYSTEM", "SYSTEM", ahora_local]

        if "accion" in cols:
            insert_cols.append("accion")
            values.append("Invitro Required automático por temperatura fuera de rango en Backpackaging")

        sql = f"""
            INSERT INTO historial ({", ".join(insert_cols)})
            VALUES ({", ".join(["?"] * len(values))})
        """
        cur.execute(sql, values)

    cur.execute("""
        UPDATE temperatura_alarmas
        SET accion_aplicada = 1,
            accion_aplicada_utc = ?
        WHERE id = ?
    """, (_utc_now_iso(), id_alarma))

def _aplicar_tiempo_holding_a_exposicion(conn, id_alarma, duracion_s):
    cur = conn.cursor()

    if duracion_s is None or duracion_s <= 0:
        return

    horas_extra = float(duracion_s) / 3600.0
    ahora_local = hora_local()

    rows = cur.execute("""
        SELECT tau.id_unidad
        FROM temperatura_alarmas_unidades tau
        WHERE tau.id_alarma = ?
          AND tau.area = 'Holding Chamber'
          AND tau.accion_aplicada = 0
    """, (id_alarma,)).fetchall()

    for r in rows:
        id_unidad = r["id_unidad"]

        unidad = cur.execute("""
            SELECT horas_exposicion_recibidas
            FROM unidades
            WHERE id = ?
        """, (id_unidad,)).fetchone()

        horas_actuales = float(unidad["horas_exposicion_recibidas"] or 0)
        horas_nuevas = horas_actuales + horas_extra

        cur.execute("""
            UPDATE unidades
            SET horas_exposicion_recibidas = ?
            WHERE id = ?
        """, (horas_nuevas, id_unidad))

        cur.execute("""
            UPDATE temperatura_alarmas_unidades
            SET accion_aplicada = 1
            WHERE id_alarma = ? AND id_unidad = ?
        """, (id_alarma, id_unidad))

        cols = [x["name"] for x in cur.execute("PRAGMA table_info(historial)").fetchall()]
        insert_cols = ["id_unidad", "paso", "usuario", "nivel_usuario", "fecha"]
        values = [id_unidad, "Holding Chamber", "SYSTEM", "SYSTEM", ahora_local]

        if "accion" in cols:
            insert_cols.append("accion")
            values.append(f"Se sumaron {round(horas_extra, 4)} horas de exposición por temperatura fuera de rango en Holding Chamber")

        sql = f"""
            INSERT INTO historial ({", ".join(insert_cols)})
            VALUES ({", ".join(["?"] * len(values))})
        """
        cur.execute(sql, values)

    cur.execute("""
        UPDATE temperatura_alarmas
        SET accion_aplicada = 1,
            accion_aplicada_utc = ?
        WHERE id = ?
    """, (_utc_now_iso(), id_alarma))

from datetime import datetime, timezone
import pytz

TZ_LOCAL = pytz.timezone("America/Santo_Domingo")

def local_str_to_iso_utc(fecha_local_str):
    """
    Convierte 'YYYY-MM-DD HH:MM:SS' hora local a ISO UTC tipo:
    2026-05-01T14:30:00Z
    """
    if not fecha_local_str:
        return None

    try:
        dt_local_naive = datetime.strptime(fecha_local_str, "%Y-%m-%d %H:%M:%S")
        dt_local = TZ_LOCAL.localize(dt_local_naive)
        dt_utc = dt_local.astimezone(timezone.utc)
        return dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    except Exception:
        return None

def _utc_now_iso():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sync_temperatura_fuera_rango(area, tag_plc, temp_actual, setpoint, tolerancia, alarm):
    from datetime import datetime, timezone

    now_utc = _utc_now_iso()
    now_local = hora_local()

    trigger_s = 1
    if area == "Backpackaging":
        trigger_s = BACKPACKAGING_TEMP_OUT_OF_RANGE_TRIGGER_S
    elif area == "Holding Chamber":
        trigger_s = HOLDING_TEMP_OUT_OF_RANGE_TRIGGER_S

    with get_db_connection() as conn:
        cur = conn.cursor()

        activa = cur.execute("""
            SELECT *
            FROM temperatura_alarmas
            WHERE area = ?
              AND estado = 'ACTIVA'
            ORDER BY id DESC
            LIMIT 1
        """, (area,)).fetchone()

        diff_abs = abs(float(temp_actual) - float(setpoint))

        if alarm:
            if not activa:
                cur.execute("""
                    INSERT INTO temperatura_alarmas (
                        area, tag_plc, setpoint, tolerancia,
                        temp_inicio, temp_ultima, temp_min, temp_max,
                        max_desviacion, inicio_utc, fecha_inicio_local, estado,
                        accion_aplicada
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'ACTIVA', 0)
                """, (
                    area,
                    tag_plc,
                    float(setpoint),
                    float(tolerancia),
                    float(temp_actual),
                    float(temp_actual),
                    float(temp_actual),
                    float(temp_actual),
                    float(diff_abs),
                    now_utc,
                    now_local
                ))

                id_alarma = cur.lastrowid
                _registrar_unidades_activas_en_alarma(conn, id_alarma, area)

            else:
                id_alarma = activa["id"]

                temp_min = min(float(activa["temp_min"]), float(temp_actual)) if activa["temp_min"] is not None else float(temp_actual)
                temp_max = max(float(activa["temp_max"]), float(temp_actual)) if activa["temp_max"] is not None else float(temp_actual)
                max_desv = max(float(activa["max_desviacion"] or 0), float(diff_abs))

                cur.execute("""
                    UPDATE temperatura_alarmas
                    SET temp_ultima = ?,
                        temp_min = ?,
                        temp_max = ?,
                        max_desviacion = ?
                    WHERE id = ?
                """, (
                    float(temp_actual),
                    temp_min,
                    temp_max,
                    max_desv,
                    id_alarma
                ))

                _registrar_unidades_activas_en_alarma(conn, id_alarma, area)

            activa = cur.execute("""
                SELECT *
                FROM temperatura_alarmas
                WHERE id = ?
            """, (id_alarma,)).fetchone()

            if activa and not int(activa["accion_aplicada"] or 0):
                try:
                    inicio_dt = datetime.strptime(activa["inicio_utc"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
                    ahora_dt = datetime.strptime(now_utc, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
                    duracion_actual_s = int((ahora_dt - inicio_dt).total_seconds())
                    if duracion_actual_s < 0:
                        duracion_actual_s = 0
                except Exception:
                    duracion_actual_s = 0

                if duracion_actual_s >= trigger_s:
                    if area == "Backpackaging":
                        _aplicar_accion_backpackaging_fuera_rango(conn, id_alarma)

        else:
            if activa:
                try:
                    inicio_dt = datetime.strptime(activa["inicio_utc"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
                    fin_dt = datetime.strptime(now_utc, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
                    duracion_s = int((fin_dt - inicio_dt).total_seconds())
                    if duracion_s < 0:
                        duracion_s = 0
                except Exception:
                    duracion_s = None

                temp_min = min(float(activa["temp_min"]), float(temp_actual)) if activa["temp_min"] is not None else float(temp_actual)
                temp_max = max(float(activa["temp_max"]), float(temp_actual)) if activa["temp_max"] is not None else float(temp_actual)
                max_desv = max(float(activa["max_desviacion"] or 0), float(diff_abs))

                cur.execute("""
                    UPDATE temperatura_alarmas
                    SET temp_ultima = ?,
                        temp_min = ?,
                        temp_max = ?,
                        max_desviacion = ?,
                        fin_utc = ?,
                        fecha_fin_local = ?,
                        duracion_s = ?,
                        estado = 'CERRADA'
                    WHERE id = ?
                """, (
                    float(temp_actual),
                    temp_min,
                    temp_max,
                    max_desv,
                    now_utc,
                    now_local,
                    duracion_s,
                    activa["id"]
                ))

                if area == "Holding Chamber" and duracion_s is not None and duracion_s >= trigger_s:
                    _aplicar_tiempo_holding_a_exposicion(conn, activa["id"], duracion_s)

        conn.commit()

################################RUTA PLC ####################################

@app.get("/plc/holding-temp-status")
@requiere_niveles('Supervisor', 'Administrador', 'Line Leader', 'Operador', 'Consulta')
def plc_holding_temp_status():
    ok, temp_actual, err = leer_tag_float(TAG_TEMP_HOLDING_CHAMBER)

    if not ok:
        return jsonify({
            "ok": False,
            "msg": err,
            "tag": TAG_TEMP_HOLDING_CHAMBER,
            "setpoint": HOLDING_TEMP_SETPOINT,
            "tolerance": HOLDING_TEMP_TOLERANCE,
            "alarm": False,
            "temp_actual": None,
            "diff": None
        }), 500

    diff = temp_actual - HOLDING_TEMP_SETPOINT
    alarm = abs(diff) > HOLDING_TEMP_TOLERANCE

    _sync_temperatura_fuera_rango(
        area="Holding Chamber",
        tag_plc=TAG_TEMP_HOLDING_CHAMBER,
        temp_actual=temp_actual,
        setpoint=HOLDING_TEMP_SETPOINT,
        tolerancia=HOLDING_TEMP_TOLERANCE,
        alarm=alarm
    )

    return jsonify({
        "ok": True,
        "tag": TAG_TEMP_HOLDING_CHAMBER,
        "temp_actual": round(temp_actual, 2),
        "setpoint": HOLDING_TEMP_SETPOINT,
        "tolerance": HOLDING_TEMP_TOLERANCE,
        "diff": round(diff, 2),
        "alarm": alarm,
        "msg": (
            "Temperatura fuera de setpoint"
            if alarm else
            "Temperatura dentro de rango"
        )
    })

@app.get("/plc/backpackaging-temp-status")
@requiere_niveles('Supervisor', 'Administrador', 'Line Leader', 'Operador', 'Consulta')
def plc_backpackaging_temp_status():
    ok, temp_actual, err = leer_tag_float(TAG_TEMP_BACKPACKAGING)

    if not ok:
        return jsonify({
            "ok": False,
            "msg": err,
            "tag": TAG_TEMP_BACKPACKAGING,
            "setpoint": BACKPACKAGING_TEMP_SETPOINT,
            "tolerance": BACKPACKAGING_TEMP_TOLERANCE,
            "alarm": False,
            "temp_actual": None,
            "diff": None
        }), 500

    diff = temp_actual - BACKPACKAGING_TEMP_SETPOINT
    alarm = abs(diff) > BACKPACKAGING_TEMP_TOLERANCE

    _sync_temperatura_fuera_rango(
        area="Backpackaging",
        tag_plc=TAG_TEMP_BACKPACKAGING,
        temp_actual=temp_actual,
        setpoint=BACKPACKAGING_TEMP_SETPOINT,
        tolerancia=BACKPACKAGING_TEMP_TOLERANCE,
        alarm=alarm
    )

    return jsonify({
        "ok": True,
        "tag": TAG_TEMP_BACKPACKAGING,
        "temp_actual": round(temp_actual, 2),
        "setpoint": BACKPACKAGING_TEMP_SETPOINT,
        "tolerance": BACKPACKAGING_TEMP_TOLERANCE,
        "diff": round(diff, 2),
        "alarm": alarm,
        "msg": (
            "Temperatura fuera de setpoint"
            if alarm else
            "Temperatura dentro de rango"
        )
    })

@app.get("/temperatura/historial/<area>")
@requiere_niveles('Supervisor', 'Administrador', 'Line Leader', 'Operador', 'Consulta')
def historial_temperatura(area):
    areas_validas = {
        "holding_chamber": "Holding Chamber",
        "backpackaging": "Backpackaging"
    }

    area_db = areas_validas.get(area)
    if not area_db:
        flash("Área de temperatura no válida.", "warning")
        return redirect(url_for("dashboard"))

    with get_db_connection() as conn:
        rows = conn.execute("""
            SELECT
                id,
                area,
                tag_plc,
                setpoint,
                tolerancia,
                temp_inicio,
                temp_ultima,
                temp_min,
                temp_max,
                max_desviacion,
                inicio_utc,
                fin_utc,
                duracion_s,
                estado,
                fecha_inicio_local,
                fecha_fin_local
            FROM temperatura_alarmas
            WHERE area = ?
            ORDER BY id DESC
        """, (area_db,)).fetchall()

    registros = [dict(r) for r in rows]

    return render_template(
        "historial_temperatura.html",
        area_slug=area,
        area_nombre=area_db,
        registros=registros
    )

@app.get("/temperatura/historial-json/<area>")
@requiere_niveles('Supervisor', 'Administrador', 'Line Leader', 'Operador', 'Consulta')
def historial_temperatura_json(area):
    areas_validas = {
        "holding_chamber": "Holding Chamber",
        "backpackaging": "Backpackaging"
    }

    area_db = areas_validas.get(area)
    if not area_db:
        return jsonify({
            "ok": False,
            "msg": "Área de temperatura no válida."
        }), 400

    with get_db_connection() as conn:
        rows = conn.execute("""
            SELECT
                id,
                area,
                tag_plc,
                setpoint,
                tolerancia,
                temp_inicio,
                temp_ultima,
                temp_min,
                temp_max,
                max_desviacion,
                inicio_utc,
                fin_utc,
                duracion_s,
                estado,
                fecha_inicio_local,
                fecha_fin_local
            FROM temperatura_alarmas
            WHERE area = ?
            ORDER BY id DESC
        """, (area_db,)).fetchall()

    registros = [dict(r) for r in rows]

    return jsonify({
        "ok": True,
        "area": area_db,
        "registros": registros
    })
################################RUTA PLC ####################################
@app.get("/rfid/bins/live")
@requiere_niveles('Supervisor', 'Administrador', 'Line Leader', 'Operador')
def rfid_bins_live():
    with bins_rfid_lock:
        return jsonify({
            "ok": True,
            "connected": bins_rfid_status.get("connected", False),
            "last_error": bins_rfid_status.get("last_error"),
            "last_tag": bins_rfid_status.get("last_tag"),
            "total_tags": len(bins_rfid_tags_vistos),
            "tags_recientes": list(bins_rfid_tags_ordenados)[-30:]
        })

@app.get("/rfid/bins/debug")
def rfid_bins_debug():
    with bins_rfid_lock:
        return jsonify({
            "status": dict(bins_rfid_status),
            "total_tags": len(bins_rfid_tags_vistos),
            "tags_recientes": list(bins_rfid_tags_ordenados)[-20:]
        })

@app.post("/rfid/bins/clear")
@requiere_niveles('Supervisor', 'Administrador', 'Line Leader', 'Operador')
def rfid_bins_clear():
    with bins_rfid_lock:
        bins_rfid_tags_vistos.clear()
        bins_rfid_tags_ordenados.clear()
        bins_rfid_status["last_tag"] = None
        bins_rfid_status["last_data_hex"] = None
    return jsonify({"ok": True, "msg": "Tags RFID de bins limpiados."})

@app.post("/tc22r/bins/start")
@requiere_niveles('Supervisor', 'Administrador', 'Line Leader', 'Operador')
def tc22r_bins_start():
    tc22r_bins_reset()
    return jsonify({
        "ok": True,
        "msg": "Lectura TC22R reiniciada. Escanea los bins ahora."
    })


@app.get("/tc22r/bins/status")
@requiere_niveles('Supervisor', 'Administrador', 'Line Leader', 'Operador')
def tc22r_bins_status_route():
    with tc22r_bins_lock:
        return jsonify({
            "ok": True,
            "status": dict(tc22r_bins_status),
            "events": list(tc22r_bins_events),
            "total_events": len(tc22r_bins_events),
        })

@app.post('/comentarios/<int:id_unidad>/agregar')
@requiere_niveles('Supervisor', 'Administrador', 'Line Leader', 'Operador')
def agregar_comentario_orden(id_unidad):
    comentario = (request.form.get("comentario") or "").strip()
    paso = (request.form.get("paso") or "").strip()
    nombre_paso = (request.form.get("nombre_paso") or "").strip()

    if not comentario:
        flash("Debe escribir un comentario.", "danger")
        return redirect(url_for("ver_paso", nombre_paso=nombre_paso or paso))

    usuario = session.get("nombre", "RFID_USER")
    nivel   = session.get("nivel", "Operador")
    fecha   = hora_local()

    with get_db_connection() as conn:
        unidad = conn.execute("""
            SELECT id
            FROM unidades
            WHERE id = ?
        """, (id_unidad,)).fetchone()

        if not unidad:
            flash("Unidad no encontrada.", "danger")
            return redirect(url_for("dashboard"))

        conn.execute("""
            INSERT INTO comentarios_orden
            (id_unidad, paso, comentario, usuario, nivel_usuario, fecha)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (id_unidad, paso, comentario, usuario, nivel, fecha))
        conn.commit()

    flash("Comentario agregado correctamente.", "success")
    return redirect(url_for("ver_paso", nombre_paso=nombre_paso or paso))

@app.route('/comentarios/<int:id_unidad>', methods=['GET', 'POST'])
@requiere_niveles('Supervisor', 'Administrador', 'Line Leader', 'Operador')
def comentar_orden(id_unidad):
    with get_db_connection() as conn:
        unidad = conn.execute("""
            SELECT id, numero_lote, numero_orden, paso_actual
            FROM unidades
            WHERE id = ?
        """, (id_unidad,)).fetchone()

        if not unidad:
            flash("Unidad no encontrada.", "danger")
            return redirect(url_for("dashboard"))

        if request.method == 'POST':
            comentario = (request.form.get("comentario") or "").strip()
            paso = (request.form.get("paso") or unidad["paso_actual"] or "").strip()

            if not comentario:
                flash("Debe escribir un comentario.", "danger")
                return redirect(url_for("comentar_orden", id_unidad=id_unidad))

            usuario = session.get("nombre", "RFID_USER")
            nivel   = session.get("nivel", "Operador")
            fecha   = hora_local()

            conn.execute("""
                INSERT INTO comentarios_orden
                (id_unidad, paso, comentario, usuario, nivel_usuario, fecha)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (id_unidad, paso, comentario, usuario, nivel, fecha))
            conn.commit()

            flash("Comentario agregado correctamente.", "success")
            return redirect(url_for("comentar_orden", id_unidad=id_unidad))

        comentarios = conn.execute("""
            SELECT id, paso, comentario, usuario, nivel_usuario, fecha,
                   editado_por, nivel_edicion, fecha_edicion
            FROM comentarios_orden
            WHERE id_unidad = ?
            ORDER BY id DESC
        """, (id_unidad,)).fetchall()

    return render_template(
        "comentar_orden.html",
        unidad=dict(unidad),
        comentarios=[dict(c) for c in comentarios],
        PASO_LABELS=PASO_LABELS
    )

@app.post('/comentarios/<int:id_unidad>/eliminar/<int:id_comentario>')
@requiere_niveles('Supervisor', 'Administrador')
def eliminar_comentario_orden(id_unidad, id_comentario):
    with get_db_connection() as conn:
        comentario = conn.execute("""
            SELECT id
            FROM comentarios_orden
            WHERE id = ? AND id_unidad = ?
        """, (id_comentario, id_unidad)).fetchone()

        if not comentario:
            flash("Comentario no encontrado.", "danger")
            return redirect(url_for("comentar_orden", id_unidad=id_unidad))

        conn.execute("""
            DELETE FROM comentarios_orden
            WHERE id = ? AND id_unidad = ?
        """, (id_comentario, id_unidad))
        conn.commit()

    flash("Comentario eliminado correctamente.", "success")
    return redirect(url_for("comentar_orden", id_unidad=id_unidad))

@app.post('/comentarios/<int:id_unidad>/editar/<int:id_comentario>')
@requiere_niveles('Supervisor', 'Administrador')
def editar_comentario_orden(id_unidad, id_comentario):
    nuevo_comentario = (request.form.get("comentario") or "").strip()

    if not nuevo_comentario:
        flash("El comentario no puede estar vacío.", "danger")
        return redirect(url_for("comentar_orden", id_unidad=id_unidad))

    usuario = session.get("nombre", "RFID_USER")
    nivel   = session.get("nivel", "Operador")
    fecha_edicion = hora_local()

    with get_db_connection() as conn:
        comentario = conn.execute("""
            SELECT id
            FROM comentarios_orden
            WHERE id = ? AND id_unidad = ?
        """, (id_comentario, id_unidad)).fetchone()

        if not comentario:
            flash("Comentario no encontrado.", "danger")
            return redirect(url_for("comentar_orden", id_unidad=id_unidad))

        conn.execute("""
            UPDATE comentarios_orden
            SET comentario = ?,
                editado_por = ?,
                nivel_edicion = ?,
                fecha_edicion = ?
            WHERE id = ? AND id_unidad = ?
        """, (nuevo_comentario, usuario, nivel, fecha_edicion, id_comentario, id_unidad))
        conn.commit()

    flash("Comentario editado correctamente.", "success")
    return redirect(url_for("comentar_orden", id_unidad=id_unidad))

@app.route('/ordenes/invitro-required')
def ordenes_invitro_required():
    origen = (request.args.get("origen") or "").strip()
    orden_buscada = (request.args.get("orden_buscada") or "").strip()

    with get_db_connection() as conn:
        rows = conn.execute("""
            SELECT
                id,
                numero_lote,
                numero_orden,
                paso_actual,
                turno,
                cantidad_bines,
                familia,
                empaque,
                size,
                usuario,
                fecha_registro,
                invitro_required,
                invitro_resultado,
                invitro_resultado_por,
                invitro_resultado_fecha
            FROM unidades
            WHERE invitro_required = 1
            ORDER BY fecha_registro DESC
        """).fetchall()

    unidades = [dict(r) for r in rows]

    return render_template(
        "ordenes_invitro_required.html",
        unidades=unidades,
        origen=origen,
        orden_buscada=orden_buscada,
        PASO_LABELS=PASO_LABELS,
        PASO_ALEACION=PASO_ALEACION,
        nivel_logueado=session.get("nivel")
    )
@app.route('/pruebas/eto')

@app.route('/pruebas/eto')
@requiere_niveles('Supervisor', 'Administrador', 'Line Leader', 'Operador')
def ordenes_eto_required():
    orden_buscada = (request.args.get("orden_buscada") or "").strip()

    with get_db_connection() as conn:
        rows = conn.execute("""
            SELECT
                u.id,
                u.numero_lote,
                u.numero_orden,
                u.paso_actual,
                u.turno,
                u.cantidad_bines,
                u.familia,
                u.empaque,
                u.size,
                u.usuario,
                u.fecha_registro,
                u.eto_required,
                u.eto_resultado,
                u.eto_resultado_por,
                u.eto_resultado_fecha,
                pc.inicio AS inicio_ciclo,
                pc.fin AS fin_ciclo,
                pc.resultado,
                pc.resultado_proceso,
                pc.motivo_fallo,
                CASE
                    WHEN pc.fin IS NOT NULL AND pc.inicio IS NOT NULL THEN
                        printf('%02d:%02d:%02d',
                            CAST((strftime('%s', pc.fin) - strftime('%s', pc.inicio)) / 3600 AS INTEGER),
                            CAST(((strftime('%s', pc.fin) - strftime('%s', pc.inicio)) % 3600) / 60 AS INTEGER),
                            CAST((strftime('%s', pc.fin) - strftime('%s', pc.inicio)) % 60 AS INTEGER)
                        )
                    WHEN pc.duracion_s IS NOT NULL THEN
                        printf('%02d:%02d:%02d',
                            CAST(pc.duracion_s / 3600 AS INTEGER),
                            CAST((pc.duracion_s % 3600) / 60 AS INTEGER),
                            CAST(pc.duracion_s % 60 AS INTEGER)
                        )
                    ELSE NULL
                END AS duracion
            FROM unidades u
            JOIN procesos_ciclos pc ON pc.id = (
                SELECT id
                FROM procesos_ciclos
                WHERE id_unidad = u.id
                  AND paso = ?
                ORDER BY id DESC
                LIMIT 1
            )
            WHERE u.paso_actual = ?
              AND UPPER(COALESCE(pc.resultado_proceso, '')) = 'FAIL'
              AND LOWER(COALESCE(pc.motivo_fallo, '')) LIKE '%eto%'
            ORDER BY u.fecha_registro DESC
        """, (PASO_ALEACION, PASO_ALEACION)).fetchall()

    return render_template(
        "ordenes_prueba_requerida.html",
        titulo="ETO Required",
        tipo_prueba="ETO",
        unidades=[dict(r) for r in rows],
        volver_url=url_for("ver_paso", nombre_paso=PASO_ALEACION),
        orden_buscada=orden_buscada
    )

@app.route('/pruebas/invitro/exportar')
@requiere_niveles('Supervisor', 'Administrador', 'Line Leader', 'Operador')
def exportar_invitro_required_excel():
    with get_db_connection() as conn:
        rows = conn.execute("""
            SELECT
                u.id,
                u.numero_lote,
                u.numero_orden,
                u.turno,
                u.cantidad_bines,
                u.familia,
                u.empaque,
                u.size,
                u.usuario,
                u.fecha_registro,
                u.invitro_required,
                u.invitro_resultado,
                u.invitro_resultado_por,
                u.invitro_resultado_fecha,
                u.invitro_motivo AS motivo_fallo,

                pc.inicio AS inicio_ciclo,
                pc.fin AS fin_ciclo,
                pc.resultado,
                pc.resultado_proceso,

                CASE
                    WHEN u.invitro_resultado IN ('PASS', 'FAIL') THEN 'Invitro Test Performed'
                    WHEN u.invitro_required = 1 THEN 'Invitro Required'
                    ELSE '—'
                END AS estatus,

                CASE
                    WHEN pc.fin IS NOT NULL AND pc.inicio IS NOT NULL THEN
                        printf('%02d:%02d:%02d',
                            CAST((strftime('%s', pc.fin) - strftime('%s', pc.inicio)) / 3600 AS INTEGER),
                            CAST(((strftime('%s', pc.fin) - strftime('%s', pc.inicio)) % 3600) / 60 AS INTEGER),
                            CAST((strftime('%s', pc.fin) - strftime('%s', pc.inicio)) % 60 AS INTEGER)
                        )
                    WHEN pc.duracion_s IS NOT NULL THEN
                        printf('%02d:%02d:%02d',
                            CAST(pc.duracion_s / 3600 AS INTEGER),
                            CAST((pc.duracion_s % 3600) / 60 AS INTEGER),
                            CAST(pc.duracion_s % 60 AS INTEGER)
                        )
                    ELSE NULL
                END AS duracion

            FROM unidades u
            LEFT JOIN procesos_ciclos pc ON pc.id = (
                SELECT id
                FROM procesos_ciclos
                WHERE id_unidad = u.id
                ORDER BY id DESC
                LIMIT 1
            )
            WHERE u.invitro_required = 1
            ORDER BY u.fecha_registro DESC
        """).fetchall()

    unidades = [dict(r) for r in rows]
    output = _exportar_ordenes_prueba_excel(unidades, "Invitro Required")

    return send_file(
        output,
        as_attachment=True,
        download_name="invitro_required.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )

@app.route('/pruebas/eto/exportar')
@requiere_niveles('Supervisor', 'Administrador', 'Line Leader', 'Operador')
def exportar_eto_required_excel():
    with get_db_connection() as conn:
        rows = conn.execute("""
            SELECT
                u.id,
                u.numero_lote,
                u.numero_orden,
                u.turno,
                u.cantidad_bines,
                u.familia,
                u.empaque,
                u.size,
                u.usuario,
                u.fecha_registro,
                u.eto_required,
                u.eto_resultado,
                u.eto_resultado_por,
                u.eto_resultado_fecha,
                u.eto_motivo AS motivo_fallo,

                pc.inicio AS inicio_ciclo,
                pc.fin AS fin_ciclo,
                pc.resultado,
                pc.resultado_proceso,

                CASE
                    WHEN u.eto_resultado IN ('PASS', 'FAIL') THEN 'ETO Test Performed'
                    WHEN u.eto_required = 1 THEN 'ETO Required'
                    ELSE '—'
                END AS estatus,

                CASE
                    WHEN pc.fin IS NOT NULL AND pc.inicio IS NOT NULL THEN
                        printf('%02d:%02d:%02d',
                            CAST((strftime('%s', pc.fin) - strftime('%s', pc.inicio)) / 3600 AS INTEGER),
                            CAST(((strftime('%s', pc.fin) - strftime('%s', pc.inicio)) % 3600) / 60 AS INTEGER),
                            CAST((strftime('%s', pc.fin) - strftime('%s', pc.inicio)) % 60 AS INTEGER)
                        )
                    WHEN pc.duracion_s IS NOT NULL THEN
                        printf('%02d:%02d:%02d',
                            CAST(pc.duracion_s / 3600 AS INTEGER),
                            CAST((pc.duracion_s % 3600) / 60 AS INTEGER),
                            CAST(pc.duracion_s % 60 AS INTEGER)
                        )
                    ELSE NULL
                END AS duracion

            FROM unidades u
            LEFT JOIN procesos_ciclos pc ON pc.id = (
                SELECT id
                FROM procesos_ciclos
                WHERE id_unidad = u.id
                ORDER BY id DESC
                LIMIT 1
            )
            WHERE u.eto_required = 1
            ORDER BY u.fecha_registro DESC
        """).fetchall()

    unidades = [dict(r) for r in rows]
    output = _exportar_ordenes_prueba_excel(unidades, "ETO Required")

    return send_file(
        output,
        as_attachment=True,
        download_name="eto_required.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )

@app.post('/ordenes/invitro-required/<int:id_unidad>/resultado')
@requiere_niveles('Supervisor', 'Administrador')
def registrar_resultado_invitro(id_unidad):
    resultado = (request.form.get("resultado") or "").strip().upper()

    if resultado not in {"PASS", "FAIL"}:
        flash("Resultado de Invitro inválido.", "danger")
        return redirect(url_for("ordenes_invitro_required"))

    usuario = session.get("nombre", "RFID_USER")
    fecha = hora_local()

    with get_db_connection() as conn:
        unidad = conn.execute("""
            SELECT id
            FROM unidades
            WHERE id = ?
        """, (id_unidad,)).fetchone()

        if not unidad:
            flash("Unidad no encontrada.", "danger")
            return redirect(url_for("ordenes_invitro_required"))

        conn.execute("""
            UPDATE unidades
            SET invitro_resultado = ?,
                invitro_resultado_por = ?,
                invitro_resultado_fecha = ?
            WHERE id = ?
        """, (resultado, usuario, fecha, id_unidad))

        conn.commit()

    flash(f"Resultado de prueba Invitro registrado como {resultado}.", "success")
    return redirect(url_for("ordenes_invitro_required"))

@app.post('/pruebas/eto/<int:id_unidad>/resultado')
@requiere_niveles('Supervisor', 'Administrador')
def registrar_resultado_eto(id_unidad):
    resultado = (request.form.get("resultado") or "").strip().upper()

    if resultado not in {"PASS", "FAIL"}:
        flash("Resultado de ETO inválido.", "danger")
        return redirect(url_for("ordenes_eto_required"))

    usuario = session.get("nombre", "RFID_USER")
    fecha = hora_local()

    with get_db_connection() as conn:
        unidad = conn.execute("""
            SELECT id
            FROM unidades
            WHERE id = ?
        """, (id_unidad,)).fetchone()

        if not unidad:
            flash("Unidad no encontrada.", "danger")
            return redirect(url_for("ordenes_eto_required"))

        conn.execute("""
            UPDATE unidades
            SET eto_resultado = ?,
                eto_resultado_por = ?,
                eto_resultado_fecha = ?
            WHERE id = ?
        """, (resultado, usuario, fecha, id_unidad))

        conn.commit()

    flash(f"Resultado de prueba ETO registrado como {resultado}.", "success")
    return redirect(url_for("ordenes_eto_required"))

@app.route('/rastrear_orden', methods=['POST'])
def rastrear_orden():
    if 'uid' not in session:
        return redirect(url_for('index'))

    numero_orden = (request.form.get('numero_orden') or "").strip()

    if not numero_orden:
        flash("Debes ingresar un número de orden.", "warning")
        return redirect(url_for('dashboard'))

    with get_db_connection() as conn:
        unidad = conn.execute("""
            SELECT id, numero_lote, numero_orden, paso_actual
            FROM unidades
            WHERE numero_orden = ?
            ORDER BY id DESC
            LIMIT 1
        """, (numero_orden,)).fetchone()

    if not unidad:
        flash(f"No se encontró ninguna unidad con la orden {numero_orden}.", "danger")
        return redirect(url_for('dashboard'))

    paso_actual = unidad["paso_actual"]

    flash(
        f"Orden {unidad['numero_orden']} encontrada en el paso: {PASO_LABELS.get(paso_actual, paso_actual)}.",
        "success"
    )

    return redirect(url_for(
    'ver_paso',
    nombre_paso=paso_actual,
    orden_buscada=unidad["numero_orden"]
))

# =========================
# Reglas de Aireación y Dry Cell (según tus TABLAS)
# =========================

AIREACION_RULES = {
    "Single Pack": {
        "Polysorb": {
            "2": (1, 7), "1": (1, 7), "0": (1, 7),
            "2/0": (1, 7), "3/0": (1, 7), "4/0": (1, 7), "5/0": (1, 7),
            "6/0": (5, 7), "7/0": (5, 7),
        },
        "Caproysn": {
            "1": (3, 7), "0": (3, 7), "2/0": (3, 7), "3/0": (3, 7),
            "4/0": (3, 7), "5/0": (3, 7), "6/0": (3, 7),
        },
        "Biosyn": {
            "1": (3, 7), "0": (3, 7), "2/0": (3, 7), "3/0": (3, 7),
            "4/0": (3, 7), "5/0": (3, 7), "6/0": (3, 7),
        },
        "Maxon": {
            "1": (3, 4), "0": (3, 4), "2/0": (3, 4), "3/0": (3, 4),
            "4/0": (3, 4), "5/0": (3, 4), "6/0": (3, 4),
        },
    },

    "Double Stack": {
        "Polysorb": {
            "2": (1, 7), "1": (1, 7), "0": (1, 7),
            "2/0": (1, 7), "3/0": (1, 7), "4/0": (1, 7), "5/0": (1, 7),
        },
        "Caproysn": {
            "1": (3, 7), "0": (3, 7), "2/0": (3, 7), "3/0": (3, 7),
        },
        "Biosyn": {
            "1": (3, 7), "0": (3, 7), "3/0": (3, 7), "4/0": (3, 7),
        },
        "Maxon": {
            "1": (3, 4), "3/0": (3, 4), "4/0": (3, 4), "5/0": (3, 4),
        },
    },

    "Wide Pack": {
        "Polysorb": {
            "2": (4, 7), "1": (4, 7), "0": (4, 7),
            "2/0": (4, 7), "3/0": (4, 7), "4/0": (4, 7), "5/0": (4, 7),
        },
        "Caproysn": {
            "1": (4, 7), "0": (4, 7), "2/0": (4, 7), "3/0": (4, 7),
        },
        "Biosyn": {
            "1": (4, 7), "0": (4, 7), "2/0": (4, 7), "3/0": (4, 7),
        },
        "Maxon": {
            "1": (3, 4), "0": (3, 4), "2/0": (3, 4), "3/0": (3, 4),
        },
    },
}

def _aireacion_limits(empaque: str, familia: str, size: str):
    """Retorna (min_dias, max_dias) o None si no existe regla."""
    return (AIREACION_RULES.get(empaque, {})
                         .get(familia, {})
                         .get(size))

def _drycell_min_hours(empaque: str, familia: str, size: str):
    """
    Retorna horas mínimas de Dry Cell según tabla:
    - Polysorb:
        * Single Pack tamaños 2,1,0,2/0,3/0,4/0,5/0 => N/A (None)
        * Double Stack => N/A (None)
        * Wide Pack => 24
    - Todo lo demás => 24
    """
    if familia == "Polysorb":
        if empaque == "Double Stack":
            return None
        if empaque == "Single Pack" and size in {"2","1","0","2/0","3/0","4/0","5/0"}:
            return None
    return 24

@app.get("/aireacion/bines", defaults={"id_unidad": None})
@app.get("/aireacion/<int:id_unidad>/bines")
def aireacion_bines(id_unidad):
    if id_unidad is None:
        flash("Falta seleccionar la unidad (id_unidad).", "warning")
        return redirect(url_for("dashboard"))

    paso = PASO_ALEACION

    with get_db_connection() as conn:
        unidad = conn.execute("SELECT * FROM unidades WHERE id=?", (id_unidad,)).fetchone()
        if not unidad:
            flash("Unidad no existe.", "danger")
            return redirect(url_for("dashboard"))

        requerido = int(unidad["cantidad_bines"] or 0)

        asignados_rows = conn.execute("""
            SELECT codigo_bin FROM unidad_bines
            WHERE id_unidad=? AND paso=?
        """, (id_unidad, paso)).fetchall()

        asignados = [r["codigo_bin"] for r in asignados_rows]
        total_scan = len(asignados)
        completo = total_scan >= requerido

    return render_template(
        "aireacion_bines.html",
        unidad=unidad,
        paso=paso,
        requerido=requerido,
        asignados=asignados,
        total_scan=total_scan,
        completo=completo
    )

@app.post("/aireacion/<int:id_unidad>/bines/scan")
def aireacion_bines_scan(id_unidad):
    paso = PASO_ALEACION
    data = request.get_json(silent=True) or {}
    codigo = (data.get("codigo") or "").strip()

    if not codigo:
        return jsonify({"ok": False, "msg": "Código vacío."}), 400

    now_utc = ahora_iso()

    with get_db_connection() as conn:
        # unidad y requerido
        u = conn.execute(
            "SELECT cantidad_bines FROM unidades WHERE id=?",
            (id_unidad,)
        ).fetchone()
        if not u:
            return jsonify({"ok": False, "msg": "Unidad no existe."}), 404

        requerido = int(u["cantidad_bines"] or 0)

        # ya asignados
        asignados_rows = conn.execute("""
            SELECT codigo_bin FROM unidad_bines
            WHERE id_unidad=? AND paso=?
        """, (id_unidad, paso)).fetchall()
        asignados = [r["codigo_bin"] for r in asignados_rows]

        if codigo in asignados:
            return jsonify({
                "ok": False,
                "msg": f"Bin repetido: {codigo}",
                "asignados": asignados,
                "requerido": requerido,
                "completo": len(asignados) >= requerido
            }), 409

        if len(asignados) >= requerido:
            return jsonify({
                "ok": False,
                "msg": "Ya completaste la cantidad requerida.",
                "asignados": asignados,
                "requerido": requerido,
                "completo": True
            }), 409

        # validar que existe en catálogo
        b = conn.execute("""
            SELECT codigo, estado, id_unidad
            FROM bines_catalogo
            WHERE codigo=?
        """, (codigo,)).fetchone()

        if not b:
            return jsonify({
                "ok": False,
                "msg": f"Bin no existe en catálogo: {codigo}",
                "asignados": asignados,
                "requerido": requerido,
                "completo": len(asignados) >= requerido
            }), 404

        # validar libre
        if b["estado"] == "OCUPADO" and b["id_unidad"] != id_unidad:
            return jsonify({
                "ok": False,
                "msg": f"Bin {codigo} está ocupado por otra unidad.",
                "asignados": asignados,
                "requerido": requerido,
                "completo": len(asignados) >= requerido
            }), 409

        # reservar bin + registrar relación
        conn.execute("""
            UPDATE bines_catalogo
            SET estado='OCUPADO', id_unidad=?, paso_reserva=?, reservado_utc=?, liberado_utc=NULL
            WHERE codigo=?
        """, (id_unidad, paso, now_utc, codigo))

        conn.execute("""
            INSERT OR IGNORE INTO unidad_bines (id_unidad, paso, codigo_bin, asignado_utc)
            VALUES (?, ?, ?, ?)
        """, (id_unidad, paso, codigo, now_utc))

        conn.commit()

        # recomputar
        asignados.append(codigo)
        total_scan = len(asignados)
        completo = total_scan >= requerido

    return jsonify({
        "ok": True,
        "msg": f"Bin agregado: {codigo}",
        "asignados": asignados,
        "requerido": requerido,
        "total_scan": total_scan,
        "completo": completo
    })

@app.post("/aireacion/<int:id_unidad>/bines/confirmar")
def aireacion_bines_confirmar(id_unidad):
    paso = PASO_ALEACION

    with get_db_connection() as conn:
        cur = conn.cursor()

        # 1) Datos de la unidad
        u = cur.execute("""
            SELECT numero_lote, numero_orden, cantidad_bines,
                   turno, familia, empaque, size,
                   usuario, nivel_usuario, fecha_registro
            FROM unidades
            WHERE id = ?
        """, (id_unidad,)).fetchone()

        if not u:
            flash("Unidad no encontrada.", "danger")
            return redirect(url_for("dashboard"))

        requerido = int(u["cantidad_bines"] or 0)
        if requerido <= 0:
            flash("La unidad no tiene cantidad de bines válida.", "danger")
            return redirect(url_for("ver_paso", nombre_paso=paso))

        # 2) Contar bines escaneados
        rows = cur.execute("""
            SELECT codigo_bin
            FROM unidad_bines
            WHERE id_unidad = ? AND paso = ?
        """, (id_unidad, paso)).fetchall()

        asignados = [r["codigo_bin"] for r in rows]
        total_scan = len(asignados)

        if total_scan < requerido:
            flash(
                f"Faltan bines por escanear: {total_scan}/{requerido}.",
                "warning"
            )
            return redirect(url_for("aireacion_bines", id_unidad=id_unidad))

        # 3) Insertar en historial (solo si aún no existe registro de este paso)
        existe_hist = cur.execute("""
            SELECT 1
            FROM historial
            WHERE id_unidad = ? AND paso = ?
            ORDER BY id DESC
            LIMIT 1
        """, (id_unidad, paso)).fetchone()

        if not existe_hist:
            cur.execute("""
                INSERT INTO historial
                (id_unidad, paso, usuario, nivel_usuario, fecha,
                 turno, bines, familia, empaque, size)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                id_unidad,
                paso,
                u["usuario"],
                u["nivel_usuario"],
                hora_local(),          # fecha del momento de confirmación
                u["turno"],
                requerido,
                u["familia"],
                u["empaque"],
                u["size"],
            ))

        # 4) Crear ciclo en procesos_ciclos si no existe
        existe_ciclo = cur.execute("""
            SELECT id
            FROM procesos_ciclos
            WHERE id_unidad = ? AND paso = ? AND fin IS NULL
            ORDER BY id DESC
            LIMIT 1
        """, (id_unidad, paso)).fetchone()

        if not existe_ciclo:
            inicio_utc = ahora_iso()
            cur.execute("""
                INSERT INTO procesos_ciclos
                (id_unidad, paso, inicio, usuario, nivel_usuario, empaque, size)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (
                id_unidad,
                paso,
                inicio_utc,
                u["usuario"],
                u["nivel_usuario"],
                u["empaque"],
                u["size"],
            ))

        conn.commit()

    flash("Unidad registrada en Aireación Secundaria correctamente.", "success")
    # Ahora sí, vas al timer
    return redirect(url_for("proceso_en_curso", id_unidad=id_unidad, paso=paso))


from datetime import datetime, timedelta

TIEMPO_AIREACION_MIN = 120  # ejemplo

@app.post("/aireacion/finalizar/<int:id_unidad>")
def aireacion_finalizar(id_unidad):
    now_utc = ahora_iso()

    with get_db_connection() as conn:
        cur = conn.cursor()

        ciclo = cur.execute("""
            SELECT id, inicio
            FROM procesos_ciclos
            WHERE id_unidad=? AND paso='Aireacion' AND fin IS NULL
            ORDER BY id DESC
            LIMIT 1
        """, (id_unidad,)).fetchone()

        if not ciclo:
            flash("No hay ciclo activo de Aireación.", "danger")
            return redirect(url_for("ver_paso", nombre_paso="Aireacion"))

        inicio = datetime.fromisoformat(ciclo["inicio"])
        duracion_min = (datetime.utcnow() - inicio).total_seconds() / 60

        # ---------------------------
        # 🔴 RESULTADO
        # ---------------------------
        if duracion_min < TIEMPO_AIREACION_MIN:
            resultado = "FAIL"
            motivo = "Esta orden debe ser sometida a una prueba de ETO"
        elif duracion_min > TIEMPO_AIREACION_MIN:
            resultado = "FAIL"
            motivo = "Esta orden debe ser sometida a una prueba de Invitro"
        else:
            resultado = "PASS"
            motivo = None

        # cerrar ciclo
        cur.execute("""
            UPDATE procesos_ciclos
            SET fin=?
            WHERE id=?
        """, (now_utc, ciclo["id"]))

        # guardar resultado
        cur.execute("""
            INSERT INTO resultados_proceso
            (id_unidad, paso, resultado, motivo, fecha_utc)
            VALUES (?, ?, ?, ?, ?)
        """, (id_unidad, "Aireacion", resultado, motivo, now_utc))

        conn.commit()

    if resultado == "FAIL":
        flash(motivo, "warning")
    else:
        flash("Aireación finalizada correctamente.", "success")

    return redirect(url_for("ver_paso", nombre_paso="Aireacion"))

@app.get("/bines/<paso>")
def bines_pendiente(paso):
    paso = (paso or "").strip()

    # ✅ normalizar nombres "bonitos"
    if paso in {"Aireación Secundaria", "Aireacion Secundaria", "Aleación Secundaria"}:
        paso = PASO_ALEACION

    # =========================================================
    # ✅ CASO ESPECIAL: LCVD (BATCH) => orden por orden
    # =========================================================
    if paso == "LCVD":
        batch = session.get("lcvd_batch_pendiente") or {}
        pendientes = batch.get("pendientes") or []

        if not pendientes:
            flash("No hay batch LCVD pendiente para escanear bines.", "warning")
            return redirect(url_for("ver_paso", nombre_paso="LCVD"))

        # ✅ si ya está completo, no vuelvas a escanear
        if session.get("lcvd_bines_ok_batch"):
            return redirect(url_for("lcvd_ready_batch"))

        # ✅ idx actual
        idx = int(session.get("lcvd_batch_idx", 0) or 0)
        if idx < 0:
            idx = 0
        if idx >= len(pendientes):
            idx = 0
        session["lcvd_batch_idx"] = idx

        p = pendientes[idx]
        requerido = int(p.get("bines") or 0)
        id_unidad = p.get("id_unidad")

        if not id_unidad or requerido <= 0:
            flash("Batch LCVD inválido (faltan datos para escaneo).", "danger")
            return redirect(url_for("ver_paso", nombre_paso="LCVD"))

        # ✅ leer scans por unidad (soporta formato nuevo)
        scan_store = session.get("bines_scan_pendiente_batch")
        if not isinstance(scan_store, dict):
            scan_store = {"_token": session.get("lcvd_batch_token") or batch.get("token") or "", "units": {}}
        if "units" not in scan_store:
            scan_store = {"_token": scan_store.get("_token"), "units": scan_store}

        units_map = scan_store.get("units") or {}
        asignados = units_map.get(str(id_unidad), []) or []

        total_scan = len(asignados)
        completo = total_scan >= requerido

        # ✅ Pasamos a la misma plantilla, pero con contexto orden actual
        return render_template(
            "aireacion_bines.html",
            unidad={
                "id": id_unidad,  # ya existe (viene del paso anterior)
                "numero_lote": p.get("numero_lote"),
                "numero_orden": p.get("numero_orden"),
            },
            paso="LCVD",
            requerido=requerido,
            asignados=asignados,
            total_scan=total_scan,
            completo=completo,
            modo_pendiente=True,

            # extras para mostrar "Orden X de N" (opcional en plantilla)
            batch_idx=idx + 1,
            batch_total=len(pendientes)
        )

    # =========================================================
    # ✅ RESTO DE PASOS: comportamiento original
    # =========================================================
    data = session.get("registro_pendiente")
    if not data or data.get("paso") != paso:
        flash("Falta seleccionar la unidad (id_unidad).", "warning")
        return redirect(url_for("registrar_unidad", paso=paso))

    requerido = int(data.get("bines") or 0)
    asignados = session.get("bines_scan_pendiente", []) or []
    total_scan = len(asignados)
    completo = total_scan >= requerido

    return render_template(
        "aireacion_bines.html",
        unidad={"id": "PENDIENTE", "numero_lote": data["numero_lote"], "numero_orden": data["numero_orden"]},
        paso=paso,
        requerido=requerido,
        asignados=asignados,
        total_scan=total_scan,
        completo=completo,
        modo_pendiente=True
    )

@app.post("/bines/<paso>/scan/pendiente")
def paso_bines_scan_pendiente(paso):
    paso = (paso or "").strip()

    # ✅ normalizar nombres que vienen "bonitos"
    if paso in {"Aireación Secundaria", "Aireacion Secundaria", "Aleación Secundaria"}:
        paso = PASO_ALEACION

    if paso not in PASOS_CON_BINES:
        return jsonify({"ok": False, "msg": "Paso no soportado en scan pendiente."}), 400

    # =========================================================
    # ✅ Fuente del "pendiente"
    # - Normal: session["registro_pendiente"]
    # - LCVD:   session["lcvd_batch_pendiente"] (batch)
    # =========================================================
    asignados = []
    requerido = 0
    id_unidad = None

    # =========================================================
    # ✅ Leer código
    # =========================================================
    payload = request.get_json(silent=True) or {}
    codigo = (payload.get("codigo") or "").strip()
    if not codigo:
        return jsonify({"ok": False, "msg": "Código vacío."}), 400

    # (opcional) normalizar a mayúsculas si tus bins vienen así
    # codigo = codigo.upper()

    # =========================================================
    # ✅ LCVD (Batch)
    # =========================================================
    if paso == "LCVD":
        batch = session.get("lcvd_batch_pendiente") or {}
        pendientes = batch.get("pendientes") or []

        if not pendientes:
            return jsonify({"ok": False, "msg": "No hay registro pendiente para este paso."}), 400

        # ✅ Token de batch (si cambia el batch, se resetea el mapa de scans)
        token = batch.get("token") or session.get("lcvd_batch_token")
        if not token:
            # token simple (sin imports extra)
            token = ahora_iso()
            session["lcvd_batch_token"] = token

        # índice actual (orden por orden)
        idx = int(session.get("lcvd_batch_idx", 0) or 0)
        if idx < 0:
            idx = 0
        if idx >= len(pendientes):
            idx = 0
        session["lcvd_batch_idx"] = idx

        p = pendientes[idx]
        requerido = int(p.get("bines") or 0)
        id_unidad = p.get("id_unidad")

        if not id_unidad:
            return jsonify({"ok": False, "msg": "Falta id_unidad en el batch pendiente."}), 400

        # ✅ Recuperar mapa de escaneo por unidad, con token
        scan_store = session.get("bines_scan_pendiente_batch")

        # Compatibilidad con versión vieja (dict simple: { "123": [...] })
        if isinstance(scan_store, dict) and "_token" not in scan_store:
            scan_store = {"_token": token, "units": scan_store}
        elif not isinstance(scan_store, dict):
            scan_store = {"_token": token, "units": {}}
        else:
            # Estructura nueva
            scan_store.setdefault("_token", token)
            scan_store.setdefault("units", {})

        # ✅ Si el token no coincide => el batch cambió => reset total
        if scan_store.get("_token") != token:
            scan_store = {"_token": token, "units": {}}

        units_map = scan_store.get("units") or {}
        asignados = units_map.get(str(id_unidad), []) or []

        # ✅ Si cambió el requerido (ej: re-registraste) y ya había scans, ajustamos:
        # - si hay más de los requeridos, recorta
        # - si requerido es 0, evita bugs
        if requerido <= 0:
            return jsonify({"ok": False, "msg": "Cantidad requerida de bines inválida."}), 400

        if len(asignados) > requerido:
            asignados = asignados[:requerido]
            units_map[str(id_unidad)] = asignados
            scan_store["units"] = units_map
            session["bines_scan_pendiente_batch"] = scan_store

    # =========================================================
    # ✅ MODO NORMAL (NO batch)
    # =========================================================
    else:
        data = session.get("registro_pendiente")
        if not data or data.get("paso") != paso:
            return jsonify({"ok": False, "msg": "No hay registro pendiente para este paso."}), 400

        requerido = int(data.get("bines") or 0)
        id_unidad = data.get("id_unidad")
        asignados = session.get("bines_scan_pendiente", []) or []

        if requerido <= 0:
            return jsonify({"ok": False, "msg": "Cantidad requerida de bines inválida."}), 400

        # ✅ si cambió requerido y ya había scans viejos, recortamos
        if len(asignados) > requerido:
            asignados = asignados[:requerido]
            session["bines_scan_pendiente"] = asignados

    # =========================================================
    # ✅ Validaciones comunes: repetido / completo
    # =========================================================
    if codigo in asignados:
        return jsonify({
            "ok": False,
            "msg": f"Bin repetido: {codigo}",
            "asignados": asignados,
            "requerido": requerido,
            "completo": (len(asignados) >= requerido),
        }), 409

    if len(asignados) >= requerido:
        return jsonify({
            "ok": False,
            "msg": "Ya completaste la cantidad requerida.",
            "asignados": asignados,
            "requerido": requerido,
            "completo": True,
        }), 409

    # =========================================================
    # ✅ Validación contra bines de Aireación para pasos posteriores
    # =========================================================
    PASOS_VALIDAN_BINES_AIREACION = {"Dry Cell", PASO_WIP_LCVD, "LCVD", PASO_HOLDING_CHAMBER, "UPS"}

    if paso in PASOS_VALIDAN_BINES_AIREACION:
        if not id_unidad:
            return jsonify({"ok": False, "msg": "Falta id_unidad para validar bines."}), 400

        with get_db_connection() as conn:
            rows = conn.execute("""
                SELECT codigo_bin
                FROM unidad_bines
                WHERE id_unidad = ? AND paso = ?
            """, (id_unidad, PASO_ALEACION)).fetchall()

        bines_aireacion = {r["codigo_bin"] for r in rows}

        if not bines_aireacion:
            return jsonify({
                "ok": False,
                "msg": f"No hay bines registrados en {PASO_ALEACION} para esta unidad.",
                "asignados": asignados,
                "requerido": requerido,
                "completo": False
            }), 409

        if codigo not in bines_aireacion:
            return jsonify({
                "ok": False,
                "msg": f"Bin inválido: {codigo}. Debe ser uno de los bines asignados en {PASO_ALEACION}.",
                "asignados": asignados,
                "requerido": requerido,
                "completo": (len(asignados) >= requerido)
            }), 409

        # ✅ válido => guardar en sesión
        asignados.append(codigo)

        if paso == "LCVD":
            scan_store = session.get("bines_scan_pendiente_batch") or {}
            # asegurar estructura
            if isinstance(scan_store, dict) and "_token" not in scan_store:
                scan_store = {"_token": session.get("lcvd_batch_token") or ahora_iso(), "units": scan_store}
            scan_store.setdefault("_token", session.get("lcvd_batch_token") or ahora_iso())
            scan_store.setdefault("units", {})

            scan_store["units"][str(id_unidad)] = asignados
            session["bines_scan_pendiente_batch"] = scan_store
        else:
            session["bines_scan_pendiente"] = asignados

        return jsonify({
            "ok": True,
            "msg": f"Bin validado: {codigo}",
            "asignados": asignados,
            "requerido": requerido,
            "completo": (len(asignados) >= requerido)
        })

    # =========================================================
    # ✅ CASO AIREACIÓN (pendiente): validar en catálogo y libre
    # =========================================================
    if paso == PASO_ALEACION:
        with get_db_connection() as conn:
            b = conn.execute("""
                SELECT codigo, estado, id_unidad
                FROM bines_catalogo
                WHERE codigo=?
            """, (codigo,)).fetchone()

        if not b:
            return jsonify({
                "ok": False,
                "msg": f"Bin no existe en catálogo: {codigo}",
                "asignados": asignados,
                "requerido": requerido,
                "completo": (len(asignados) >= requerido)
            }), 404

        if (b["estado"] or "").upper() == "OCUPADO":
            return jsonify({
                "ok": False,
                "msg": f"Bin {codigo} está ocupado por otra unidad.",
                "asignados": asignados,
                "requerido": requerido,
                "completo": (len(asignados) >= requerido)
            }), 409

        asignados.append(codigo)
        session["bines_scan_pendiente"] = asignados

        return jsonify({
            "ok": True,
            "msg": f"Bin agregado (pendiente): {codigo}",
            "asignados": asignados,
            "requerido": requerido,
            "completo": (len(asignados) >= requerido)
        })

    return jsonify({"ok": False, "msg": "Paso no soportado en scan pendiente."}), 400

@app.post("/bines/<paso>/confirmar")
def bines_confirmar_pendiente(paso):
    paso = (paso or "").strip()

    # Normalizar nombres "bonitos"
    if paso in {"Aireación Secundaria", "Aireacion Secundaria", "Aleación Secundaria"}:
        paso = PASO_ALEACION

    # =========================================================
    # LCVD (BATCH): confirmar por orden y avanzar
    # =========================================================
    if paso == "LCVD":
        batch = session.get("lcvd_batch_pendiente") or {}
        pendientes = batch.get("pendientes") or []

        if not pendientes:
            flash("No hay registro pendiente para este paso.", "warning")
            return redirect(url_for("ver_paso", nombre_paso="LCVD"))

        if session.get("lcvd_bines_ok_batch"):
            return redirect(url_for("lcvd_ready_batch"))

        idx = int(session.get("lcvd_batch_idx", 0) or 0)
        if idx < 0:
            idx = 0
        if idx >= len(pendientes):
            idx = 0
        session["lcvd_batch_idx"] = idx

        p = pendientes[idx]
        id_unidad = p.get("id_unidad")
        requerido = int(p.get("bines") or 0)

        if not id_unidad or requerido <= 0:
            flash("Batch LCVD inválido (faltan datos).", "danger")
            return redirect(url_for("ver_paso", nombre_paso="LCVD"))

        scan_store = session.get("bines_scan_pendiente_batch")
        if not isinstance(scan_store, dict):
            scan_store = {"_token": session.get("lcvd_batch_token") or batch.get("token") or "", "units": {}}
        if "units" not in scan_store:
            scan_store = {"_token": scan_store.get("_token"), "units": scan_store}

        units_map = scan_store.get("units") or {}
        asignados = units_map.get(str(id_unidad), []) or []

        if len(asignados) < requerido:
            flash(f"Faltan bines: {len(asignados)}/{requerido}.", "warning")
            session["bines_scan_pendiente_batch"] = scan_store
            return redirect(url_for("bines_pendiente", paso="LCVD"))

        bines_ingresados = [(b or "").strip() for b in asignados[:requerido] if (b or "").strip()]

        with get_db_connection() as conn:
            rows = conn.execute("""
                SELECT codigo_bin
                FROM unidad_bines
                WHERE id_unidad = ? AND paso = ?
            """, (id_unidad, PASO_ALEACION)).fetchall()

        bines_aireacion = {r["codigo_bin"] for r in rows}

        if not bines_aireacion:
            flash(f"No hay bines registrados en {PASO_ALEACION} para esta unidad.", "danger")
            return redirect(url_for("ver_paso", nombre_paso=PASO_ALEACION))

        invalidos = [b for b in bines_ingresados if b not in bines_aireacion]
        if invalidos:
            flash(
                f"Bin(es) inválido(s): {', '.join(invalidos)}. "
                f"Debes validar únicamente los bines de {PASO_ALEACION}.",
                "danger"
            )
            return redirect(url_for("bines_pendiente", paso="LCVD"))

        if len(bines_aireacion) == requerido and set(bines_ingresados) != set(bines_aireacion):
            flash(f"Debes validar exactamente los mismos {requerido} bines de {PASO_ALEACION}.", "danger")
            return redirect(url_for("bines_pendiente", paso="LCVD"))

        conf = session.get("lcvd_bines_confirmados") or {}
        conf[str(id_unidad)] = True
        session["lcvd_bines_confirmados"] = conf

        idx += 1
        if idx < len(pendientes):
            session["lcvd_batch_idx"] = idx
            session["bines_scan_pendiente_batch"] = scan_store
            flash("Bines confirmados. Continúa con la siguiente orden del batch.", "success")
            return redirect(url_for("bines_pendiente", paso="LCVD"))

        session["lcvd_batch_idx"] = 0
        session["lcvd_bines_ok_batch"] = True

        flash("Bines confirmados para TODO el batch. Listo para iniciar LCVD.", "success")
        return redirect(url_for("lcvd_ready_batch"))

    # =========================================================
    # UPS
    # =========================================================
    if paso == "UPS":
        data = session.get("registro_pendiente")
        if not data or data.get("paso") != "UPS":
            flash("No hay registro pendiente para UPS.", "warning")
            return redirect(url_for("registrar_unidad", paso="UPS"))

        asignados = session.get("bines_scan_pendiente", []) or []
        requerido = int(data.get("bines") or 0)
        id_unidad = data.get("id_unidad")

        if len(asignados) < requerido:
            flash(f"Faltan bines: {len(asignados)}/{requerido}.", "warning")
            return redirect(url_for("bines_pendiente", paso="UPS"))

        bines_ingresados = [(b or "").strip() for b in asignados[:requerido]]

        with get_db_connection() as conn:
            rows = conn.execute("""
                SELECT codigo_bin
                FROM unidad_bines
                WHERE id_unidad=? AND paso=?
            """, (id_unidad, PASO_ALEACION)).fetchall()

        bines_aireacion = {r["codigo_bin"] for r in rows}

        if not bines_aireacion:
            flash(f"No hay bines registrados en {PASO_ALEACION}.", "danger")
            return redirect(url_for("ver_paso", nombre_paso=PASO_ALEACION))

        invalidos = [b for b in bines_ingresados if b not in bines_aireacion]
        if invalidos:
            flash(f"Bines inválidos: {', '.join(invalidos)}", "danger")
            return redirect(url_for("bines_pendiente", paso="UPS"))

        if len(bines_aireacion) == requerido and set(bines_ingresados) != set(bines_aireacion):
            flash("Debes validar exactamente los mismos bines de Aireación.", "danger")
            return redirect(url_for("bines_pendiente", paso="UPS"))

        session["ups_bines_ok"] = True
        session.pop("bines_scan_pendiente", None)

        flash("Bines confirmados. UPS listo para iniciar.", "success")
        return redirect(url_for("ups_ready", id_unidad=id_unidad))

    # =========================================================
    # RESTO DEL FLUJO
    # =========================================================
    data = session.get("registro_pendiente")
    if not data or data.get("paso") != paso:
        flash("No hay registro pendiente para confirmar.", "warning")
        return redirect(url_for("registrar_unidad", paso=paso))

    asignados = session.get("bines_scan_pendiente", [])
    requerido = int(data.get("bines") or 0)

    if requerido <= 0:
        flash("Cantidad de bines inválida.", "danger")
        return redirect(url_for("registrar_unidad", paso=paso))

    if len(asignados) < requerido:
        flash(f"Faltan bines: {len(asignados)}/{requerido}.", "warning")
        return redirect(url_for("bines_pendiente", paso=paso))

    usuario = session.get("nombre", "RFID_USER")
    nivel   = session.get("nivel", "Operador")
    fecha   = hora_local()
    now_utc = ahora_iso()

    numero_lote   = (data.get("numero_lote") or "").strip()
    numero_orden  = (data.get("numero_orden") or "").strip()
    turno         = (data.get("turno") or "").strip()
    familia       = (data.get("familia") or "").strip()
    empaque       = (data.get("empaque") or "").strip()
    size          = (data.get("size") or "").strip()
    paso_anterior = (data.get("paso_anterior") or "").strip() or None


    # NUEVOS DATOS
    ciclo_esterilizacion       = (data.get("ciclo_esterilizacion") or "").strip()
    cantidad_total_sistema     = data.get("cantidad_total_sistema")
    inicio_aireacion_primaria  = (data.get("inicio_aireacion_primaria") or "").strip()
    temperatura_inicio_holding = data.get("temperatura_inicio_holding")
    horas_exposicion_recibidas = data.get("horas_exposicion_recibidas")

    PASOS_SOLO_VALIDAN_BINES_AIREACION = {"Dry Cell", PASO_WIP_LCVD, "LCVD", PASO_HOLDING_CHAMBER}

    with get_db_connection() as conn:
        cur = conn.cursor()

        # 1) Buscar/mover/crear unidad
        if paso_anterior:
            u = cur.execute("""
                SELECT
                    id,
                    ciclo_esterilizacion,
                    cantidad_total_sistema,
                    inicio_aireacion_primaria,
                    temperatura_inicio_holding,
                    horas_exposicion_recibidas
                FROM unidades
                WHERE numero_lote=? AND numero_orden=? AND paso_actual=?
                LIMIT 1
            """, (numero_lote, numero_orden, paso_anterior)).fetchone()

            if not u:
                flash(f"La unidad no existe en el paso anterior ({paso_anterior}).", "danger")
                return redirect(url_for("registrar_unidad", paso=paso))

            id_unidad = u["id"]
            ciclo_esterilizacion_db = u["ciclo_esterilizacion"]
            cantidad_total_sistema_db = u["cantidad_total_sistema"]
            inicio_aireacion_primaria_db = u["inicio_aireacion_primaria"]
            temperatura_inicio_holding_db = u["temperatura_inicio_holding"]
            horas_exposicion_recibidas_db = u["horas_exposicion_recibidas"]

            cur.execute("""
                UPDATE unidades
                SET paso_actual=?,
                    fecha_registro=?,
                    turno=?,
                    cantidad_bines=?,
                    familia=?,
                    empaque=?,
                    size=?,
                    usuario=?,
                    nivel_usuario=?,
                    ciclo_esterilizacion=?,
                    cantidad_total_sistema=?,
                    inicio_aireacion_primaria=?,
                    temperatura_inicio_holding=?,
                    horas_exposicion_recibidas=?   
                WHERE id=?
            """, (
                paso,
                fecha,
                turno,
                requerido,
                familia,
                empaque,
                size,
                usuario,
                nivel,
                ciclo_esterilizacion if paso == PASO_ALEACION else ciclo_esterilizacion_db,
                cantidad_total_sistema if paso == PASO_ALEACION else cantidad_total_sistema_db,
                inicio_aireacion_primaria if paso == PASO_ALEACION else inicio_aireacion_primaria_db,
                temperatura_inicio_holding if paso == PASO_HOLDING_CHAMBER else temperatura_inicio_holding_db,
                horas_exposicion_recibidas if paso == PASO_ALEACION else horas_exposicion_recibidas_db,
                id_unidad
            ))

        else:
            cur.execute("""
                INSERT INTO unidades
                (
                    numero_lote,
                    numero_orden,
                    paso_actual,
                    usuario,
                    nivel_usuario,
                    fecha_registro,
                    turno,
                    cantidad_bines,
                    familia,
                    empaque,
                    size,
                    ciclo_esterilizacion,
                    cantidad_total_sistema,
                    inicio_aireacion_primaria,
                    temperatura_inicio_holding,
                    horas_exposicion_recibidas
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                numero_lote,
                numero_orden,
                paso,
                usuario,
                nivel,
                fecha,
                turno,
                requerido,
                familia,
                empaque,
                size,
                ciclo_esterilizacion if paso == PASO_ALEACION else None,
                cantidad_total_sistema if paso == PASO_ALEACION else None,
                inicio_aireacion_primaria if paso == PASO_ALEACION else None,
                temperatura_inicio_holding if paso == PASO_HOLDING_CHAMBER else None,
                horas_exposicion_recibidas if paso == PASO_ALEACION else None
            ))
            id_unidad = cur.lastrowid

        # 2) BINES
        bines_ingresados = [(b or "").strip() for b in asignados[:requerido] if (b or "").strip()]

        if paso in PASOS_SOLO_VALIDAN_BINES_AIREACION:
            rows = cur.execute("""
                SELECT codigo_bin
                FROM unidad_bines
                WHERE id_unidad=? AND paso=?
            """, (id_unidad, PASO_ALEACION)).fetchall()

            bines_aireacion = {r["codigo_bin"] for r in rows}

            if len(bines_aireacion) == 0:
                flash(f"No hay bines registrados en {PASO_ALEACION} para esta unidad.", "danger")
                conn.rollback()
                return redirect(url_for("ver_paso", nombre_paso=PASO_ALEACION))

            invalidos = [b for b in bines_ingresados if b not in bines_aireacion]
            if invalidos:
                flash(
                    f"Bin(es) inválido(s): {', '.join(invalidos)}. "
                    f"Debes validar únicamente los bines de {PASO_ALEACION}.",
                    "danger"
                )
                conn.rollback()
                return redirect(url_for("bines_pendiente", paso=paso))

            if len(bines_aireacion) == requerido:
                if set(bines_ingresados) != set(bines_aireacion):
                    flash(f"Debes validar exactamente los mismos {requerido} bines de {PASO_ALEACION}.", "danger")
                    conn.rollback()
                    return redirect(url_for("bines_pendiente", paso=paso))

        else:
            # AIREACIÓN: asignación real
            for codigo in bines_ingresados:
                b = cur.execute("""
                    SELECT codigo, estado, id_unidad
                    FROM bines_catalogo
                    WHERE codigo=?
                """, (codigo,)).fetchone()

                if not b:
                    flash(f"Bin no existe en catálogo: {codigo}", "danger")
                    conn.rollback()
                    return redirect(url_for("bines_pendiente", paso=paso))

                if b["estado"] == "OCUPADO" and (b["id_unidad"] not in (None, id_unidad)):
                    flash(f"Bin {codigo} está ocupado por otra unidad.", "danger")
                    conn.rollback()
                    return redirect(url_for("bines_pendiente", paso=paso))

                cur.execute("""
                    UPDATE bines_catalogo
                    SET estado='OCUPADO', id_unidad=?, paso_reserva=?, reservado_utc=?, liberado_utc=NULL
                    WHERE codigo=?
                """, (id_unidad, PASO_ALEACION, now_utc, codigo))

                cur.execute("""
                    INSERT OR IGNORE INTO unidad_bines (id_unidad, paso, codigo_bin, asignado_utc)
                    VALUES (?, ?, ?, ?)
                """, (id_unidad, PASO_ALEACION, codigo, now_utc))

        # 3) Historial
        existe_hist = cur.execute("""
            SELECT 1
            FROM historial
            WHERE id_unidad=? AND paso=?
            ORDER BY id DESC
            LIMIT 1
        """, (id_unidad, paso)).fetchone()

        if not existe_hist:
            cur.execute("""
                INSERT INTO historial
                (id_unidad, paso, usuario, nivel_usuario, fecha, turno, bines, familia, empaque, size)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                id_unidad,
                paso,
                usuario,
                nivel,
                hora_local(),
                turno,
                requerido,
                familia,
                empaque,
                size
            ))

        # 4) Crear ciclo
        existe_ciclo = cur.execute("""
            SELECT id
            FROM procesos_ciclos
            WHERE id_unidad=? AND paso=? AND fin IS NULL
            ORDER BY id DESC
            LIMIT 1
        """, (id_unidad, paso)).fetchone()

        # if not existe_ciclo:
        #     cur.execute("""
        #         INSERT INTO procesos_ciclos (id_unidad, paso, inicio, usuario, nivel_usuario)
        #         VALUES (?, ?, ?, ?, ?)
        #     """, (id_unidad, paso, now_utc, usuario, nivel))

        inicio_utc = ahora_iso()

        # ✅ Para Aireación, el ciclo arranca desde Aireación Primaria
        if paso == PASO_ALEACION:
            fila_unidad = cur.execute("""
                SELECT inicio_aireacion_primaria
                FROM unidades
                WHERE id = ?
            """, (id_unidad,)).fetchone()

            inicio_primaria = fila_unidad["inicio_aireacion_primaria"] if fila_unidad else None
            inicio_total_utc = local_str_to_iso_utc(inicio_primaria)

            if inicio_total_utc:
                inicio_utc = inicio_total_utc

        cur.execute("""
            INSERT INTO procesos_ciclos (id_unidad, paso, inicio, usuario, nivel_usuario)
            VALUES (?, ?, ?, ?, ?)
        """, (id_unidad, paso, inicio_utc, usuario, nivel))

        conn.commit()

    # 5) Limpiar sesión
    session.pop("registro_pendiente", None)
    session.pop("bines_scan_pendiente", None)

    flash("Unidad registrada correctamente.", "success")
    return redirect(url_for("proceso_en_curso", id_unidad=id_unidad, paso=paso))

def _liberar_bines_de_unidad(conn, id_unidad):
    
    now_utc = ahora_iso()

    rows = conn.execute("""
        SELECT codigo_bin
        FROM unidad_bines
        WHERE id_unidad = ?
          AND liberado_utc IS NULL
    """, (id_unidad,)).fetchall()

    bines = [r["codigo_bin"] for r in rows]
    if not bines:
        return 0

    # 1) Marcar liberados en unidad_bines
    conn.execute("""
        UPDATE unidad_bines
        SET liberado_utc = ?
        WHERE id_unidad = ?
          AND liberado_utc IS NULL
    """, (now_utc, id_unidad))

    # 2) Liberar catálogo maestro
    conn.executemany("""
        UPDATE bines_catalogo
        SET
            estado = 'LIBRE',
            id_unidad = NULL,
            paso_reserva = NULL,
            reservado_utc = NULL,
            liberado_utc = ?
        WHERE codigo = ?
    """, [(now_utc, b) for b in bines])

    return len(bines)

def seed_bines():

    codes = [
        "NJNM","SK681U","DQ895Z","MD527B","JK784F","KK799R","UJ641G","NV093G","PW277L","ZL418M",
        "QWP8C1","7EGBDX","9GDK6R","1OLP9N","ME43SR","G3QT3J","YCTN44","N66GMM","SFU7VI","W04JBD",
        "I5JN33","14WXXG","3TWE7R","LWKKF7","8U2OQ3","GT0RZ5","4DWP7M","E0EPS2","2TIJAV","9N9MVY",
        "Y5JOME","U6EYDU","IFDLA8","EH4PA1","YKIGZL","Z8BR19","6RU5I0","NVD1HZ","NTTFGQ","NGFMMZ",
        "HA08OB","TUX5O2","UPEM7Q","7EMMBT","82CUPK","HK4SS0","EOH5QJ","SSJMEB","GGIRAB","2ALVV7",
        "E2-00-9A-50-80-02-9A-F0-00-00-05-37", 
        "E2-00-9A-50-80-02-9A-F0-00-00-05-46", 
        "E2-00-9A-50-80-02-9A-F0-00-00-05-41", 
        "E2-00-9A-50-80-02-9A-F0-00-00-05-24", 
        "E2-00-9A-50-80-02-9A-F0-00-00-05-31", 
        "E2-00-9A-50-80-02-9A-F0-00-00-05-48", 
        "E2-00-9A-50-80-02-9A-F0-00-00-05-23", 
        "E2-00-9A-50-80-02-9A-F0-00-00-05-29", 
        "E2-00-9A-50-80-02-9A-F0-00-00-05-30", 
        "E2-00-9A-50-80-02-9A-F0-00-00-05-45",
        "E2-00-9A-40-10-02-7A-F0-00-00-04-53", 
        "E2-00-9A-40-10-02-7A-F0-00-00-04-26", 
        "E2-00-9A-40-10-02-7A-F0-00-00-05-23", 
        "E2-00-9A-40-10-02-7A-F0-00-00-04-71", 
        "E2-00-9A-40-10-02-7A-F0-00-00-04-68", 
        "E2-00-9A-40-10-02-7A-F0-00-00-04-74", 
        "E2-00-9A-30-50-01-3A-F0-00-00-00-43", 
        "E2-00-9A-40-10-02-7A-F0-00-00-05-14", 
        "E2-00-9A-40-10-02-7A-F0-00-00-04-99",
        "E2-80-69-00-11-20-25-06-27-00-23-70", 
        "E2-80-69-00-11-20-25-06-27-00-21-98", 
        "E2-80-69-00-11-20-25-06-27-00-23-51", 
        "E2-80-69-00-11-20-25-06-27-00-23-45", 
        "E2-80-69-00-11-20-25-06-27-00-23-22", 
        "E2-80-69-00-11-20-25-06-27-00-23-14", 
        "E2-80-69-00-11-20-25-06-27-00-23-63", 
        "E2-80-69-00-11-20-25-06-27-00-22-19", 
        "E2-80-69-00-11-20-25-06-27-00-22-26", 
        "E2-80-69-00-11-20-25-06-27-00-22-57",
        "E2-80-38-21-20-00-64-22-03-3A-4E-F9", 
        "E2-80-38-21-20-00-64-22-03-3A-4F-19", 
        "E2-80-38-21-20-00-64-22-03-3A-4E-DD", 
        "E2-80-38-21-20-00-64-22-03-39-E0-96", 
        "E2-80-38-21-20-00-64-22-03-3A-51-D8", 
        "E2-80-20-23-12-15-AA-BB-00-00-16-07", 
        "E2-80-38-21-20-00-64-22-03-3A-50-39", 
        "E2-80-38-21-20-00-64-22-03-3A-4F-75", 
        "E2-80-20-23-12-15-AA-BB-00-00-15-80", 
        "E2-80-38-21-20-00-64-22-03-3A-52-C9",
        "E2-80-69-00-11-20-25-06-27-00-21-98",  
        "E2-80-69-00-11-20-25-06-27-00-23-51",
        "E2-80-69-00-11-20-25-06-27-00-22-26",
        "E2-80-69-00-11-20-25-06-27-00-22-19",
        "E2-80-69-00-11-20-25-06-27-00-23-70",
        "E2-80-69-00-11-20-25-06-27-00-23-63",
        "E2-80-69-00-11-20-25-06-27-00-23-22",
        "E2-80-69-00-11-20-25-06-27-00-23-45",
        "E2-80-69-00-11-20-25-06-27-00-23-14",
        "E2-80-69-00-11-20-25-06-27-00-22-57"
    ]

    with get_db_connection() as conn:
        cur = conn.cursor()

        before = cur.execute("SELECT COUNT(*) FROM bines_catalogo").fetchone()[0]

        cur.executemany(
            "INSERT OR IGNORE INTO bines_catalogo (codigo) VALUES (?)",
            [(c,) for c in codes]
        )
        conn.commit()

        after = cur.execute("SELECT COUNT(*) FROM bines_catalogo").fetchone()[0]

        print(f"[seed_bines] antes={before} después={after} insertados={after-before}")

def _liberar_bines_de_unidad(conn, id_unidad):
    now_utc = ahora_iso()
    rows = conn.execute("""
        SELECT codigo_bin
        FROM unidad_bines
        WHERE id_unidad=? AND paso=?
    """, (id_unidad, PASO_ALEACION)).fetchall()

    bines = [r["codigo_bin"] for r in rows]
    if not bines:
        return

    # liberar catálogo
    conn.executemany("""
        UPDATE bines_catalogo
        SET estado='LIBRE', id_unidad=NULL, paso_reserva=NULL, liberado_utc=?, reservado_utc=reservaDO_utc
        WHERE codigo=?
    """, [(now_utc, b) for b in bines])


# Helper de traducción simple
def tr(key: str) -> str:
    lang = session.get("lang", "es")
    return TEXTOS.get(lang, TEXTOS["es"]).get(key, key)

def _staging_key(paso: str) -> str:
    return f"staging_registro::{(paso or '').strip()}"

def set_staging(paso: str, payload: dict):
    session[_staging_key(paso)] = payload

def get_staging(paso: str):
    return session.get(_staging_key(paso))

def clear_staging(paso: str):
    session.pop(_staging_key(paso), None)


# Hacer disponible como _() en las plantillas Jinja
app.jinja_env.globals.update(_=tr)

# Ruta para cambiar el idioma
@app.route("/set_lang/<lang>")
def set_lang(lang):
    if lang not in ("es", "en"):
        lang = "es"
    session["lang"] = lang
    #flash("Idioma cambiado.", "success")  # si quieres luego lo traducimos también
    return redirect(request.referrer or url_for("dashboard"))

# Config del lector RFID (Ethernet)
RFID_HOST = '192.168.1.18'
RFID_PORT = 10001
RFID_RECONNECT_SECONDS = 3   # tiempo entre reintentos

# Estados de login por RFID
badge_logueado = None
uid_no_registrado = False

state_lock = threading.Lock()
last_uid = None   # último UID visto por el hilo (se "consume" al pedirlo)

#TAG_LCVD_CMD_WEB = 'LCVD_START_HMI'   # mismo nombre que en el PLC
TAG_LCVD_CMD_WEB = 'Local:2:O.Data.10'   # mismo nombre que en el PLC
TAG_LCVD_BTS = 'Local:2:O'

# Comando desde PLC/HMI hacia la web
TAG_LCVD_CMD_ABORT = 'LCVD_ABORT_HMI'
TAG_LCVD_CMD_PAUSE  = 'LCVD_PAUSE_HMI'
#TAG_LCVD_CMD_PAUSE  = 'Chamber.Start'
TAG_LCVD_CMD_RESUME = 'LCVD_RESUME_HMI'
TAG_LCVD_CMD_FINISH = 'LCVD_FINISH_HMI'

# @app.get("/plc/cmd_lcvd_start")
# def plc_cmd_lcvd_start():
#     ok, val = leer_tag(TAG_LCVD_CMD_WEB)
#     return jsonify({"ok": ok, "value": val})

@app.get("/plc/cmd_lcvd_start")
def plc_cmd_lcvd_start():
    ok, val = leer_tag(TAG_UNIT_REG_OUT)
    return jsonify({"ok": ok, "value": val})


@app.get("/plc/cmd_lcvd_control")
def plc_cmd_lcvd_control():
    ok_abort, v_abort   = leer_tag(TAG_LCVD_CMD_ABORT)
    ok_pause, v_pause   = leer_tag(TAG_LCVD_CMD_PAUSE)
    ok_resume, v_resume = leer_tag(TAG_LCVD_CMD_RESUME)
    ok_finish, v_finish = leer_tag(TAG_LCVD_CMD_FINISH)

    return jsonify({
        "ok": True,
        "abort": bool(v_abort) if ok_abort else False,
        "pause": bool(v_pause) if ok_pause else False,
        "resume": bool(v_resume) if ok_resume else False,
        "finish": bool(v_finish) if ok_finish else False
    })



def leer_tag(tag, default=None):
    """
    Lee un tag del PLC. Devuelve (ok, valor|status).
    ok=True  => segundo valor es el valor leído
    ok=False => segundo valor es el texto de error/status
    """
    try:
        with PLC() as comm:
            comm.IPAddress = PLC_IP
            r = comm.Read(tag)
            if r.Status == 'Success':
                return True, r.Value
            else:
                return False, r.Status
    except Exception as e:
        return False, str(e)

def escribir_tag(tag, valor):
    """
    Escribe un tag del PLC. Devuelve (ok, status_text).
    """
    try:
        with PLC() as comm:
            comm.IPAddress = PLC_IP
            r = comm.Write(tag, valor)
            if r.Status == 'Success':
                return True, r.Status
            else:
                return False, r.Status
    except Exception as e:
        return False, str(e)

def pulso_tag(tag, ms=200):
    """
    Genera un pulso: escribe True, espera ms, escribe False (no bloquea la petición).
    Útil para botones de START/RESET que esperan un flanco.
    """
    def _job():
        ok1, st1 = escribir_tag(tag, True)
        if not ok1:
            print(f"[PLC] Error al poner TRUE {tag}: {st1}")
            return
        time.sleep(ms / 1000.0)
        ok2, st2 = escribir_tag(tag, False)
        if not ok2:
            print(f"[PLC] Error al poner FALSE {tag}: {st2}")

    threading.Thread(target=_job, daemon=True).start()

 



def get_db_connection():
    conn = sqlite3.connect(DATABASE)
    conn.row_factory = sqlite3.Row
    return conn

def hora_local():
    zona = pytz.timezone('America/Santo_Domingo')
    return datetime.now(zona).strftime('%Y-%m-%d %H:%M:%S')

def init_db():
    with sqlite3.connect(DATABASE) as conn:
        conn.execute("""
        CREATE TABLE IF NOT EXISTS comentarios_orden (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            id_unidad INTEGER NOT NULL,
            paso TEXT,
            comentario TEXT NOT NULL,
            usuario TEXT NOT NULL,
            nivel_usuario TEXT,
            fecha TEXT NOT NULL,
            FOREIGN KEY (id_unidad) REFERENCES unidades(id)
        )
        """)
        
        conn.execute('''
            CREATE TABLE IF NOT EXISTS unidades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                numero_lote TEXT NOT NULL,
                numero_orden TEXT NOT NULL,
                paso_actual TEXT NOT NULL,
                usuario TEXT NOT NULL,
                nivel_usuario TEXT NOT NULL,
                fecha_registro TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        ''')

        conn.execute('''
            CREATE TABLE IF NOT EXISTS historial (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                id_unidad INTEGER NOT NULL,
                paso TEXT NOT NULL,
                usuario TEXT NOT NULL,
                nivel_usuario TEXT NOT NULL,
                fecha TEXT NOT NULL
            );
        ''')

        conn.execute('''
            CREATE TABLE IF NOT EXISTS usuarios (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                nombre TEXT NOT NULL UNIQUE,
                uid TEXT NOT NULL UNIQUE,
                nivel TEXT NOT NULL
            );
        ''')

        conn.execute('''
            CREATE TABLE IF NOT EXISTS lcvd_ciclos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                id_unidad INTEGER NOT NULL,
                inicio TEXT NOT NULL,
                fin TEXT,
                duracion_s INTEGER,
                paso TEXT NOT NULL,
                usuario TEXT NOT NULL,
                nivel_usuario TEXT NOT NULL
            );
        ''')

        conn.execute("""
            CREATE TABLE IF NOT EXISTS ups_bines_ciclos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                id_unidad INTEGER NOT NULL,
                codigo_bin TEXT NOT NULL,
                inicio_utc TEXT,
                fin_utc TEXT,
                duracion_s INTEGER,
                resultado TEXT,
                motivo_fallo TEXT,
                FOREIGN KEY (id_unidad) REFERENCES unidades(id)
            )
            """)
        
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_ups_bines_ciclos_unidad_bin
            ON ups_bines_ciclos (id_unidad, codigo_bin)
            """)

        conn.execute('''
            CREATE TABLE IF NOT EXISTS ups_ciclos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                id_unidad INTEGER NOT NULL,
                inicio TEXT NOT NULL,
                fin TEXT,
                duracion_s INTEGER,
                paso TEXT NOT NULL,
                usuario TEXT NOT NULL,
                nivel_usuario TEXT NOT NULL
            );
        ''')

        # ✅ Procesos genéricos (Aleación, Dry Cell, WIP LCVD, Holding Chamber, etc.)
        conn.execute("""
        CREATE TABLE IF NOT EXISTS procesos_ciclos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            id_unidad INTEGER NOT NULL,
            paso TEXT NOT NULL,
            inicio TEXT NOT NULL,
            fin TEXT,
            duracion_s INTEGER,
            usuario TEXT NOT NULL,
            nivel_usuario TEXT NOT NULL
        );
        """)
        # Catálogo de bines (los 30 disponibles)
        conn.execute("""
        CREATE TABLE IF NOT EXISTS bines_catalogo (
            codigo TEXT PRIMARY KEY,
            estado TEXT NOT NULL DEFAULT 'LIBRE', -- LIBRE | OCUPADO
            id_unidad INTEGER,
            paso_reserva TEXT,
            reservado_utc TEXT,
            liberado_utc TEXT
        );
        """)

        # Relación unidad <-> bines (histórico)
        conn.execute("""
        CREATE TABLE IF NOT EXISTS unidad_bines (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            id_unidad INTEGER NOT NULL,
            paso TEXT NOT NULL,             -- paso donde se asignaron (Aireación)
            codigo_bin TEXT NOT NULL,
            asignado_utc TEXT NOT NULL,
            liberado_utc TEXT, 
            UNIQUE(id_unidad, codigo_bin)
        );
        """)

        conn.execute("""
        CREATE TABLE IF NOT EXISTS resultados_proceso (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            id_unidad INTEGER NOT NULL,
            paso TEXT NOT NULL,
            resultado TEXT NOT NULL, -- PASS | FAIL
            motivo TEXT,
            fecha_utc TEXT NOT NULL
        );
        """)

        conn.execute("""
        CREATE TABLE IF NOT EXISTS resultados_proceso (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            id_unidad INTEGER NOT NULL,
            paso TEXT NOT NULL,
            resultado TEXT NOT NULL, -- PASS | FAIL
            motivo TEXT,
            fecha_utc TEXT NOT NULL
        );
        """)

        conn.execute("""
        CREATE TABLE IF NOT EXISTS temperatura_alarmas (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            area TEXT NOT NULL,
            tag_plc TEXT NOT NULL,
            setpoint REAL NOT NULL,
            tolerancia REAL NOT NULL,
            temp_inicio REAL,
            temp_ultima REAL,
            temp_min REAL,
            temp_max REAL,
            max_desviacion REAL,
            inicio_utc TEXT NOT NULL,
            fin_utc TEXT,
            duracion_s INTEGER,
            estado TEXT NOT NULL DEFAULT 'ACTIVA',
            fecha_inicio_local TEXT,
            fecha_fin_local TEXT
        );
        """)


        conn.execute("""
        CREATE TABLE IF NOT EXISTS temperatura_alarmas_unidades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            id_alarma INTEGER NOT NULL,
            area TEXT NOT NULL,
            id_unidad INTEGER NOT NULL,
            paso TEXT NOT NULL,
            fecha_registro TEXT NOT NULL,
            accion_aplicada INTEGER DEFAULT 0,
            FOREIGN KEY (id_alarma) REFERENCES temperatura_alarmas(id)
        );
        """)

        cur = conn.cursor()

        # =========================
        # 1) UNIDADES: inicio/fin ciclo (para ver_paso)
        # =========================
        for sql in [
            "ALTER TABLE unidades ADD COLUMN fecha_inicio TEXT",
            "ALTER TABLE unidades ADD COLUMN fecha_fin TEXT"
        ]:
            try:
                cur.execute(sql)
            except sqlite3.OperationalError:
                pass


        # =========================
        # 1) Agregar columna de procesados lcvd a la tabla de unidades_bines
        # =========================
        for sql in [
            "ALTER TABLE unidad_bines ADD COLUMN procesado_lcvd_utc TEXT"
        ]:
            try:
                cur.execute(sql)
            except sqlite3.OperationalError:
                pass


        # =========================
        # 2) HISTORIAL: accion/duracion + turno/bines (si no existen)
        # =========================
        for sql in [
            "ALTER TABLE historial ADD COLUMN accion TEXT",
            "ALTER TABLE historial ADD COLUMN duracion_segundos INTEGER",
            "ALTER TABLE historial ADD COLUMN turno TEXT",
            "ALTER TABLE historial ADD COLUMN bines INTEGER"
        ]:
            try:
                cur.execute(sql)
            except sqlite3.OperationalError:
                pass

        # =========================
        # 3) UNIDADES: turno/bines (si las usas ahí también)
        # =========================
        for sql in [
            "ALTER TABLE unidades ADD COLUMN turno TEXT",
            "ALTER TABLE unidades ADD COLUMN cantidad_bines INTEGER"
        ]:
            try:
                cur.execute(sql)
            except sqlite3.OperationalError:
                pass

        # =========================
        # 4) PROCESOS_CICLOS: soporte pause/resume
        # =========================
        for sql in [
            "ALTER TABLE procesos_ciclos ADD COLUMN estado TEXT DEFAULT 'running'",
            "ALTER TABLE procesos_ciclos ADD COLUMN paused_at TEXT",
            "ALTER TABLE procesos_ciclos ADD COLUMN paused_total_s INTEGER DEFAULT 0"
        ]:
            try:
                cur.execute(sql)
            except sqlite3.OperationalError:
                pass

        # =========================
        # 5) Finish ⇒ resultado = "Pass"  // Abort ⇒ resultado = "Fail"
        # =========================

        # --- NUEVO: resultado en ciclos ---
        for sql in [
            "ALTER TABLE lcvd_ciclos ADD COLUMN resultado TEXT",
            "ALTER TABLE ups_ciclos ADD COLUMN resultado TEXT",
            "ALTER TABLE procesos_ciclos ADD COLUMN resultado TEXT"
        ]:
            try:
                cur.execute(sql)
            except sqlite3.OperationalError:
                pass

        # =========================
        # 5) Finish ⇒ resultado = "Pass"  // Abort ⇒ resultado = "Fail"
        # =========================

        # --- NUEVO: columna FAMILIA ---
        for sql in [
            "ALTER TABLE unidades ADD COLUMN familia TEXT",
            "ALTER TABLE historial ADD COLUMN familia TEXT"
        ]:
            try:
                cur.execute(sql)
            except sqlite3.OperationalError:
                pass

        # --- NUEVO: Empaque + Size en procesos_ciclos también ---
        for sql in [
            "ALTER TABLE unidades ADD COLUMN empaque TEXT",
            "ALTER TABLE historial ADD COLUMN empaque TEXT",
            "ALTER TABLE procesos_ciclos ADD COLUMN empaque TEXT",
        ]:
            try:
                cur.execute(sql)
            except sqlite3.OperationalError:
                pass

        # --- NUEVO: Size ---
        for sql in [
            "ALTER TABLE unidades ADD COLUMN size TEXT",
            "ALTER TABLE historial ADD COLUMN size TEXT",
            "ALTER TABLE procesos_ciclos ADD COLUMN size TEXT",   # 👈 AÑADIDO
        ]:
            try:
                cur.execute(sql)
            except sqlite3.OperationalError:
                pass

        
        # --- NUEVO: Resultado y Motivo ---
        for sql in [
            "ALTER TABLE procesos_ciclos ADD COLUMN resultado TEXT",
            "ALTER TABLE procesos_ciclos ADD COLUMN motivo TEXT",
        ]:
            try:
                cur.execute(sql)
            except sqlite3.OperationalError:
                pass


        for sql in [
            "ALTER TABLE procesos_ciclos ADD COLUMN resultado_proceso TEXT",
            "ALTER TABLE procesos_ciclos ADD COLUMN motivo_fallo TEXT",
        ]:
            try:
                cur.execute(sql)
            except sqlite3.OperationalError:
                pass
    


        # =========================
        # 6) UNIDADES: flags y resultados de pruebas
        # =========================
        for sql in [
            "ALTER TABLE unidades ADD COLUMN invitro_required INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE unidades ADD COLUMN eto_required INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE unidades ADD COLUMN invitro_resultado TEXT",
            "ALTER TABLE unidades ADD COLUMN invitro_resultado_por TEXT",
            "ALTER TABLE unidades ADD COLUMN invitro_resultado_fecha TEXT",
            "ALTER TABLE unidades ADD COLUMN invitro_motivo TEXT"
        ]:
            try:
                cur.execute(sql)
            except sqlite3.OperationalError:
                pass


        # =========================
        # 7) UNIDADES: Tiempo de exposicion
        # =========================
        for sql in [
            "ALTER TABLE unidades ADD COLUMN exposure_required INTEGER DEFAULT 0",
            "ALTER TABLE unidades ADD COLUMN exposure_resultado TEXT",
            "ALTER TABLE unidades ADD COLUMN exposure_resultado_por TEXT",
            "ALTER TABLE unidades ADD COLUMN exposure_resultado_fecha TEXT",
            "ALTER TABLE unidades ADD COLUMN exposure_motivo TEXT"
        ]:
            try:
                cur.execute(sql)
            except sqlite3.OperationalError:
                pass



        for sql in [
            "ALTER TABLE unidades ADD COLUMN eto_resultado TEXT",
            "ALTER TABLE unidades ADD COLUMN eto_resultado_por TEXT",
            "ALTER TABLE unidades ADD COLUMN eto_resultado_fecha TEXT",
            "ALTER TABLE unidades ADD COLUMN eto_motivo TEXT",

        ]:

            try:
                cur.execute(sql)
            except sqlite3.OperationalError:
                pass


        
        for sql in [
            "ALTER TABLE temperatura_alarmas ADD COLUMN accion_aplicada INTEGER DEFAULT 0",
            "ALTER TABLE temperatura_alarmas ADD COLUMN accion_aplicada_utc TEXT",


        ]:

            try:
                cur.execute(sql)
            except sqlite3.OperationalError:
                pass


        conn.commit()

    print("Base de datos inicializada.")

def migrate_comentarios_orden():
    with get_db_connection() as conn:
        cur = conn.cursor()

        cols = [r["name"] for r in cur.execute("PRAGMA table_info(comentarios_orden)").fetchall()]

        if "editado_por" not in cols:
            cur.execute("ALTER TABLE comentarios_orden ADD COLUMN editado_por TEXT")

        if "nivel_edicion" not in cols:
            cur.execute("ALTER TABLE comentarios_orden ADD COLUMN nivel_edicion TEXT")

        if "fecha_edicion" not in cols:
            cur.execute("ALTER TABLE comentarios_orden ADD COLUMN fecha_edicion TEXT")

        conn.commit()

def migrate_unidades_aireacion_extra():
    with get_db_connection() as conn:
        cur = conn.cursor()
        cols = [r["name"] for r in cur.execute("PRAGMA table_info(unidades)").fetchall()]

        if "ciclo_esterilizacion" not in cols:
            cur.execute("ALTER TABLE unidades ADD COLUMN ciclo_esterilizacion TEXT")

        if "cantidad_total_sistema" not in cols:
            cur.execute("ALTER TABLE unidades ADD COLUMN cantidad_total_sistema INTEGER")

        if "inicio_aireacion_primaria" not in cols:
            cur.execute("ALTER TABLE unidades ADD COLUMN inicio_aireacion_primaria TEXT")

        conn.commit()

def migrate_unidades_holding_temperaturas():

    with get_db_connection() as conn:
        cur = conn.cursor()
        cols = [r["name"] for r in cur.execute("PRAGMA table_info(unidades)").fetchall()]

        if "temperatura_inicio_holding" not in cols:
            cur.execute("ALTER TABLE unidades ADD COLUMN temperatura_inicio_holding REAL")

        if "temperatura_fin_holding" not in cols:
            cur.execute("ALTER TABLE unidades ADD COLUMN temperatura_fin_holding REAL")

        conn.commit()

def migrate_unidades_resultado_invitro():
    with get_db_connection() as conn:
        cur = conn.cursor()
        cols = [r["name"] for r in cur.execute("PRAGMA table_info(unidades)").fetchall()]

        if "invitro_resultado" not in cols:
            cur.execute("ALTER TABLE unidades ADD COLUMN invitro_resultado TEXT")

        if "invitro_resultado_por" not in cols:
            cur.execute("ALTER TABLE unidades ADD COLUMN invitro_resultado_por TEXT")

        if "invitro_resultado_fecha" not in cols:
            cur.execute("ALTER TABLE unidades ADD COLUMN invitro_resultado_fecha TEXT")

        conn.commit()

def migrate_unidades_horas_exposicion():
    with get_db_connection() as conn:
        cur = conn.cursor()
        cols = [r["name"] for r in cur.execute("PRAGMA table_info(unidades)").fetchall()]

        if "horas_exposicion_recibidas" not in cols:
            cur.execute("ALTER TABLE unidades ADD COLUMN horas_exposicion_recibidas REAL")

        conn.commit()

@app.route('/')
def index():
    # global badge_logueado
    # if badge_logueado:
    #     session['uid'] = badge_logueado['uid']
    #     session['nombre'] = badge_logueado['nombre']
    #     badge_logueado = None  # Limpiar para siguiente login
    #     return redirect(url_for('dashboard'))
    return render_template('login.html', fondo='fondo_1.jpg')

@app.route('/dashboard')
def dashboard():
    if 'uid' not in session:
        return redirect(url_for('index'))

    with get_db_connection() as conn:
        # --- LCVD activos ---
        filas_lcvd = conn.execute("""
            SELECT
                u.id,
                u.numero_lote,
                u.numero_orden,
                c.inicio
            FROM procesos_ciclos c
            JOIN unidades u ON u.id = c.id_unidad
            WHERE c.fin IS NULL
              AND c.paso = 'LCVD'
            ORDER BY c.inicio DESC
        """).fetchall()

        lcvd_activos = [dict(f) for f in filas_lcvd]

        # --- UPS activos ---
        filas_ups = conn.execute("""
            SELECT
                u.id,
                u.numero_lote,
                u.numero_orden,
                u.cantidad_bines,
                MIN(ubc.inicio_utc) AS inicio,
                COUNT(DISTINCT ub.codigo_bin) AS total_bins,
                COUNT(DISTINCT CASE WHEN ubc.fin_utc IS NOT NULL THEN ubc.codigo_bin END) AS bins_finalizados
            FROM unidades u
            LEFT JOIN unidad_bines ub
                ON ub.id_unidad = u.id
               AND ub.liberado_utc IS NULL
            LEFT JOIN ups_bines_ciclos ubc
                ON ubc.id_unidad = u.id
               AND ubc.codigo_bin = ub.codigo_bin
            WHERE u.paso_actual = ?
            GROUP BY u.id, u.numero_lote, u.numero_orden, u.cantidad_bines
            HAVING COUNT(DISTINCT ub.codigo_bin) > COUNT(DISTINCT CASE WHEN ubc.fin_utc IS NOT NULL THEN ubc.codigo_bin END)
            ORDER BY u.id DESC
        """, (PASO_UPS,)).fetchall()

        ups_activos = []
        for f in filas_ups:
            d = dict(f)
            total_bins = int(d.get("total_bins") or 0)
            bins_finalizados = int(d.get("bins_finalizados") or 0)
            d["bins_pendientes"] = max(0, total_bins - bins_finalizados)
            ups_activos.append(d)

        # --- AIREACIÓN activos ---
        filas_aleacion = conn.execute("""
            SELECT
                u.id,
                u.numero_lote,
                u.numero_orden,
                u.familia,
                u.empaque,
                u.size,
                u.horas_exposicion_recibidas,
                c.inicio
            FROM procesos_ciclos c
            JOIN unidades u ON u.id = c.id_unidad
            WHERE c.fin IS NULL
            AND c.paso = ?
            ORDER BY c.inicio DESC
        """, (PASO_ALEACION,)).fetchall()

        aleacion_activos = [dict(f) for f in filas_aleacion]

        for d in aleacion_activos:
            limits = _aireacion_limits(
                (d.get("empaque") or "").strip(),
                (d.get("familia") or "").strip(),
                (d.get("size") or "").strip()
            )

            d["mensaje_proximo_vencer"] = "Tiempo en Aireación próximo a vencer"
            d["min_segundos_alerta"] = None
            d["max_segundos_alerta"] = None
            d["umbral_segundos_alerta"] = None
            d["exposure_live_exceeded"] = False
            d["exposure_live_warning"] = False
            d["exposure_live_motivo"] = None
            d["exposicion_max_horas"] = _exposicion_max_horas(
                d.get("empaque"),
                d.get("familia"),
                d.get("size")
            )

            if limits:
                min_d, max_d = limits

                # PRODUCCIÓN
                d["min_segundos_alerta"] = int(min_d * 86400)
                d["max_segundos_alerta"] = int(max_d * 86400)
                d["umbral_segundos_alerta"] = 86400 # 86400 segundos igual a 1 dia.

            exposure_live = _exposure_status_live(
                d.get("horas_exposicion_recibidas"),
                d.get("inicio"),
                d.get("empaque"),
                d.get("familia"),
                d.get("size")
            )

            d["exposure_live_exceeded"] = exposure_live["exceeded"]
            d["exposure_live_warning"] = exposure_live["warning"]
            d["exposure_live_motivo"] = exposure_live["motivo"]

        # PRIORIDAD POR HORAS DE EXPOSICIÓN
        aleacion_activos.sort(
            key=lambda x: float(x.get("horas_exposicion_recibidas") or 0),
            reverse=True
        )

        for i, d in enumerate(aleacion_activos, start=1):
            d["prioridad_exposicion"] = i

        # --- DRY CELL activos ---
        filas_dry_cell = conn.execute("""
            SELECT
                u.id,
                u.numero_lote,
                u.numero_orden,
                u.familia,
                u.empaque,
                u.size,
                c.inicio
            FROM procesos_ciclos c
            JOIN unidades u ON u.id = c.id_unidad
            WHERE c.fin IS NULL
              AND c.paso = ?
            ORDER BY c.inicio DESC
        """, ('Dry Cell',)).fetchall()

        dry_cell_activos = [dict(f) for f in filas_dry_cell]

        for d in dry_cell_activos:
            min_h, max_h = _drycell_limits_visual(
                (d.get("empaque") or "").strip(),
                (d.get("familia") or "").strip(),
                (d.get("size") or "").strip()
            )

            d["mensaje_proximo_vencer"] = "Unidad próximo a vencer"
            d["min_segundos_alerta"] = None
            d["max_segundos_alerta"] = None
            d["umbral_segundos_alerta"] = None

            if min_h is not None:
                # SIMULADOR:
                d["min_segundos_alerta"] = int(min_h * 1)
                d["umbral_segundos_alerta"] = 3

                if max_h is not None:
                    d["max_segundos_alerta"] = int(max_h * 1)

                # PRODUCCIÓN:
                # d["min_segundos_alerta"] = int(min_h * 3600)
                # d["umbral_segundos_alerta"] = 3600
                # if max_h is not None:
                #     d["max_segundos_alerta"] = int(max_h * 3600)

        # --- WIP LCVD activos ---
        filas_wip = conn.execute("""
            SELECT u.id, u.numero_lote, u.numero_orden, c.inicio
            FROM procesos_ciclos c
            JOIN unidades u ON u.id = c.id_unidad
            WHERE c.fin IS NULL AND c.paso = ?
            ORDER BY c.inicio DESC
        """, (PASO_WIP_LCVD,)).fetchall()

        wip_lcvd_activos = [dict(f) for f in filas_wip]

        # --- HOLDING CHAMBER activos ---
        filas_holding = conn.execute("""
            SELECT u.id, u.numero_lote, u.numero_orden, c.inicio
            FROM procesos_ciclos c
            JOIN unidades u ON u.id = c.id_unidad
            WHERE c.fin IS NULL AND c.paso = ?
            ORDER BY c.inicio DESC
        """, (PASO_HOLDING_CHAMBER,)).fetchall()

        holding_chamber_activos = [dict(f) for f in filas_holding]

        for d in holding_chamber_activos:
            d["mensaje_proximo_vencer"] = "Unidad próximo a vencer"
            d["max_segundos_alerta"] = int(HOLDING_MAX_SECONDS)
            d["umbral_segundos_alerta"] = 3

            # PRODUCCIÓN:
            # d["max_segundos_alerta"] = HOLDING_MAX_SECONDS
            # d["umbral_segundos_alerta"] = 3600

    return render_template(
        'dashboard.html',
        nombre=session['nombre'],
        nivel=session.get('nivel'),
        pasos=PASOS,
        fondo='fondo_1.jpg',
        lcvd_activos=lcvd_activos,
        ups_activos=ups_activos,
        aleacion_activos=aleacion_activos,
        dry_cell_activos=dry_cell_activos,
        wip_lcvd_activos=wip_lcvd_activos,
        holding_chamber_activos=holding_chamber_activos,
        PASO_LABELS=PASO_LABELS,
        PASO_WIP_LCVD=PASO_WIP_LCVD,
        PASO_HOLDING_CHAMBER=PASO_HOLDING_CHAMBER
    )
################################ LOGIN INICIO ########################################
################################ LOGIN INICIO ########################################

def hilo_lector_rfid():
    global last_uid  
    pattern = re.compile(r'\[([A-Za-z0-9]+)\]')


    """
    Conecta por TCP al lector RFID, recibe datos y extrae UIDs con regex.
    Formato esperado: ... [UID] ... (coincidente con tu script original).
    """
    pattern = re.compile(r'\[([A-Za-z0-9]+)\]')
    while True:
        try:
            print(f"[RFID] Conectando a {RFID_HOST}:{RFID_PORT} ...")
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as client:
                client.settimeout(None)
                client.connect((RFID_HOST, RFID_PORT))
                print(f"[RFID] Conectado a {RFID_HOST}:{RFID_PORT}")

                while True:
                    try:
                        data = client.recv(1024)
                        if not data:
                            print("[RFID] Socket cerrado por el remoto.")
                            break

                        texto = data.decode(errors='replace').strip()
                        if not texto:
                            continue

                        # Extraer uno o varios UIDs en el buffer recibido
                        matches = pattern.findall(texto)
                        for uid in matches:
                            print(f"[RFID] UID recibido: {uid}")

                            # Recordar el último UID visto para la pantalla de alta (sin afectar login)
                            with state_lock:
                                global last_uid
                                last_uid = uid

                            # Mantener login normal
                            autenticar_uid(uid)

                    except Exception as e:
                        print(f"[RFID] Error al recibir datos: {e}")
                        break

        except Exception as ex:
            print(f"[RFID] Error de conexión: {ex}. Reintentando en {RFID_RECONNECT_SECONDS}s ...")
            time.sleep(RFID_RECONNECT_SECONDS)

def autenticar_uid(uid: str) -> bool:
    """
    Verifica el UID en la tabla usuarios.
    Si existe, marca 'badge_logueado' con {uid, nombre} y limpia error.
    Si no existe, marca uid_no_registrado = True.
    """
    global badge_logueado, uid_no_registrado
    try:
        conn = get_db_connection()
        user = conn.execute('SELECT * FROM usuarios WHERE uid = ?', (uid,)).fetchone()
        conn.close()
    except Exception as e:
        print(f"[RFID] Error accediendo a la DB: {e}")
        uid_no_registrado = True
        return False

    if user:
        # Saca nivel de la fila (fallback a 'Operador' por seguridad)
        try:
            nivel = user['nivel']
        except Exception:
            nivel = 'Operador'

        # Guarda todo de forma atómica (hilo lector ↔ ruta)
        with state_lock:
            badge_logueado = {
                'uid': uid,
                'nombre': user['nombre'],
                'nivel': nivel
            }
            uid_no_registrado = False

        print(f"[RFID] UID válido. Usuario: {user['nombre']} | Nivel: {nivel}")
        return True
    else:
        # uid_no_registrado = True
        # print("[RFID] UID no registrado")
        # return False

        with state_lock:
            uid_no_registrado = True
        print("[RFID] UID no registrado")
        return False

@app.route('/login_por_uid', methods=['POST'])
def login_por_uid():
    uid = request.form.get('uid')
    if not uid:
        return "UID faltante", 400
    ok = autenticar_uid(uid)
    return ('OK', 200) if ok else ("UID no registrado", 401)

@app.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('index'))

@app.route('/verificar_login')
def verificar_login():
    global badge_logueado, uid_no_registrado
    with state_lock:
        # si ya hay sesión activa
        if 'uid' in session:
            resp = make_response(jsonify({'logueado': True, 'redirect': url_for('dashboard')}), 200)
        # si el hilo RFID dejó un badge listo, crear sesión aquí
        elif badge_logueado:
            session['uid'] = badge_logueado.get('uid')
            session['nombre'] = badge_logueado.get('nombre')
            session['nivel'] = badge_logueado.get('nivel', 'Operador')  # <-- Fallback seguro
            badge_logueado = None
            uid_no_registrado = False
            resp = make_response(jsonify({'logueado': True, 'redirect': url_for('dashboard')}), 200)

        else:
            resp = make_response(jsonify({'logueado': False}), 200)

    # Desactivar caché del lado servidor
    resp.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    resp.headers['Pragma'] = 'no-cache'
    return resp

@app.context_processor
def inject_user():
    return {
        'usuario_logueado': session.get('nombre'),
        'nivel_logueado': session.get('nivel')
    }

@app.route('/estado_lectura')
def estado_lectura():
    global uid_no_registrado
    with state_lock:
        if uid_no_registrado:
            uid_no_registrado = False
            data = {'error': 'UID no registrado'}
        else:
            data = {'error': None}
    resp = make_response(jsonify(data), 200)
    resp.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    resp.headers['Pragma'] = 'no-cache'
    return resp


################################ LOGIN FIN ########################################
################################ LOGIN FIN ########################################
@app.route('/ver_paso/<nombre_paso>')
def ver_paso(nombre_paso):

    label = PASO_LABELS.get(nombre_paso, nombre_paso)
    fondo = FONDOS_POR_PASO.get(nombre_paso, FONDO_DEFAULT)

    with get_db_connection() as conn:

        def _adjuntar_bines_a_unidades(unidades):
            if not unidades:
                return unidades

            ids = [u["id"] for u in unidades if u.get("id") is not None]
            if not ids:
                return unidades

            placeholders = ",".join(["?"] * len(ids))

            rows = conn.execute(f"""
                SELECT id_unidad, codigo_bin
                FROM unidad_bines
                WHERE id_unidad IN ({placeholders})
                  AND liberado_utc IS NULL
                ORDER BY id_unidad, asignado_utc
            """, ids).fetchall()

            mapa = {}
            for r in rows:
                mapa.setdefault(r["id_unidad"], []).append(r["codigo_bin"])

            for u in unidades:
                u["bines_codigos"] = mapa.get(u["id"], [])

            return unidades

        def _adjuntar_comentarios_a_unidades(unidades):
            if not unidades:
                return unidades

            ids = [u["id"] for u in unidades if u.get("id") is not None]
            if not ids:
                return unidades

            placeholders = ",".join(["?"] * len(ids))

            rows = conn.execute(f"""
                SELECT id, id_unidad, paso, comentario, usuario, nivel_usuario, fecha,
                       editado_por, nivel_edicion, fecha_edicion
                FROM comentarios_orden
                WHERE id_unidad IN ({placeholders})
                ORDER BY id DESC
            """, ids).fetchall()

            mapa = {}
            for r in rows:
                mapa.setdefault(r["id_unidad"], []).append(dict(r))

            for u in unidades:
                u["comentarios"] = mapa.get(u["id"], [])

            return unidades

        sql = """
        SELECT
            u.id,
            u.numero_lote,
            u.numero_orden,
            u.turno,
            u.cantidad_bines,
            u.familia,
            u.empaque,
            u.size,
            u.usuario,
            u.fecha_registro,

            pc.inicio AS inicio_ciclo,
            pc.fin AS fin_ciclo,
            pc.resultado AS resultado,
            pc.resultado_proceso,
            pc.motivo_fallo,

            u.ciclo_esterilizacion,
            u.cantidad_total_sistema,
            u.inicio_aireacion_primaria,
            u.temperatura_inicio_holding,
            u.temperatura_fin_holding,

            u.invitro_required,
            u.invitro_resultado,
            u.invitro_resultado_por,
            u.invitro_resultado_fecha,
            u.invitro_motivo,

            u.eto_required,
            u.eto_resultado,
            u.eto_resultado_por,
            u.eto_resultado_fecha,
            u.eto_motivo,
            u.horas_exposicion_recibidas,

            u.exposure_required,
            u.exposure_resultado,
            u.exposure_resultado_por,
            u.exposure_resultado_fecha,
            u.exposure_motivo,

            CASE
                WHEN pc.fin IS NOT NULL AND pc.inicio IS NOT NULL THEN
                    printf('%02d:%02d:%02d',
                        CAST((strftime('%s', pc.fin) - strftime('%s', pc.inicio)) / 3600 AS INTEGER),
                        CAST(((strftime('%s', pc.fin) - strftime('%s', pc.inicio)) % 3600) / 60 AS INTEGER),
                        CAST((strftime('%s', pc.fin) - strftime('%s', pc.inicio)) % 60 AS INTEGER)
                    )
                WHEN pc.duracion_s IS NOT NULL THEN
                    printf('%02d:%02d:%02d',
                        CAST(pc.duracion_s / 3600 AS INTEGER),
                        CAST((pc.duracion_s % 3600) / 60 AS INTEGER),
                        CAST(pc.duracion_s % 60 AS INTEGER)
                    )
                ELSE NULL
            END AS duracion,

            (
                SELECT COUNT(*)
                FROM procesos_ciclos pc2
                WHERE pc2.id_unidad = u.id
                  AND pc2.paso = 'LCVD'
            ) AS numero_ciclo

        FROM unidades u
        LEFT JOIN procesos_ciclos pc ON pc.id = (
            SELECT id
            FROM procesos_ciclos
            WHERE id_unidad = u.id
              AND paso = ?
            ORDER BY id DESC
            LIMIT 1
        )
        WHERE u.paso_actual = ?
        ORDER BY u.fecha_registro DESC;
        """

        filas = conn.execute(sql, (nombre_paso, nombre_paso)).fetchall()
        unidades = [dict(f) for f in filas]

        unidades = _adjuntar_bines_a_unidades(unidades)
        unidades = _adjuntar_comentarios_a_unidades(unidades)

        for u in unidades:
            inicio = u.get("inicio_ciclo")
            fin = u.get("fin_ciclo")

            u["url_ver_ciclo"] = None
            u["alerta_proximo_vencer"] = False
            u["mensaje_proximo_vencer"] = "Tiempo en Aireación próximo a vencer"
            u["min_segundos_alerta"] = None
            u["max_segundos_alerta"] = None
            u["umbral_segundos_alerta"] = None
            u["exposure_live_exceeded"] = False
            u["exposure_live_warning"] = False
            u["exposure_live_motivo"] = None
            u["prioridad_exposicion"] = None

            if inicio and not fin:
                if nombre_paso == "LCVD":
                    u["url_ver_ciclo"] = url_for("lcvd_en_curso_unidad", id_unidad=u["id"])

                elif nombre_paso == "UPS":
                    u["url_ver_ciclo"] = url_for("ups_ready", id_unidad=u["id"])

                elif nombre_paso == PASO_HOLDING_CHAMBER:
                    u["url_ver_ciclo"] = url_for("proceso_en_curso", id_unidad=u["id"], paso=PASO_HOLDING_CHAMBER)

                elif nombre_paso == PASO_WIP_LCVD:
                    u["url_ver_ciclo"] = url_for("proceso_en_curso", id_unidad=u["id"], paso=PASO_WIP_LCVD)

                else:
                    u["url_ver_ciclo"] = url_for("proceso_en_curso", id_unidad=u["id"], paso=nombre_paso)

                if nombre_paso == PASO_ALEACION:
                    limits = _aireacion_limits(
                        (u.get("empaque") or "").strip(),
                        (u.get("familia") or "").strip(),
                        (u.get("size") or "").strip()
                    )

                    if limits:
                        min_d, max_d = limits

                        # PRODUCCIÓN:
                        u["min_segundos_alerta"] = int(min_d * 86400)
                        u["max_segundos_alerta"] = int(max_d * 86400)
                        u["umbral_segundos_alerta"] = 86400

                    exposure_live = _exposure_status_live(
                        u.get("horas_exposicion_recibidas"),
                        u.get("inicio_ciclo"),
                        u.get("empaque"),
                        u.get("familia"),
                        u.get("size")
                    )
                    u["exposure_live_exceeded"] = exposure_live["exceeded"]
                    u["exposure_live_warning"] = exposure_live["warning"]
                    u["exposure_live_motivo"] = exposure_live["motivo"]

                    u["exposicion_max_horas"] = _exposicion_max_horas(
                        u.get("empaque"),
                        u.get("familia"),
                        u.get("size")
                    )

                elif nombre_paso == PASO_DRY_CELL or nombre_paso == "Dry Cell":
                    min_h, max_h = _drycell_limits_visual(
                        (u.get("empaque") or "").strip(),
                        (u.get("familia") or "").strip(),
                        (u.get("size") or "").strip()
                    )

                    if min_h is not None:
                        # SIMULADOR:
                        u["min_segundos_alerta"] = int(min_h * 1)
                        u["umbral_segundos_alerta"] = 3

                        if max_h is not None:
                            u["max_segundos_alerta"] = int(max_h * 1)

                        # PRODUCCIÓN:
                        # u["min_segundos_alerta"] = int(min_h * 3600)
                        # u["umbral_segundos_alerta"] = 3600
                        # if max_h is not None:
                        #     u["max_segundos_alerta"] = int(max_h * 3600)

                elif nombre_paso == PASO_HOLDING_CHAMBER or nombre_paso == "Holding Chamber":
                    u["max_segundos_alerta"] = int(HOLDING_MAX_SECONDS)
                    u["umbral_segundos_alerta"] = 3

                    # PRODUCCIÓN:
                    # u["max_segundos_alerta"] = HOLDING_MAX_SECONDS
                    # u["umbral_segundos_alerta"] = 3600

        # =========================================================
        # PRIORIDAD POR HORAS DE EXPOSICIÓN SOLO EN AIREACIÓN
        # Igual que dashboard: solo unidades activas
        # =========================================================
        if nombre_paso in [PASO_ALEACION, "Aleacion Secundaria", "Aireacion Secundaria", "Aireación Secundaria"]:
            activas = []
            otras = []

            for u in unidades:
                if u.get("inicio_ciclo") and not u.get("fin_ciclo"):
                    activas.append(u)
                else:
                    u["prioridad_exposicion"] = None
                    otras.append(u)

            activas.sort(
                key=lambda x: float(x.get("horas_exposicion_recibidas") or 0),
                reverse=True
            )

            for i, u in enumerate(activas, start=1):
                u["prioridad_exposicion"] = i

            unidades = activas + otras
        else:
            for u in unidades:
                u["prioridad_exposicion"] = None

    orden_buscada = (request.args.get("orden_buscada") or "").strip()

    return render_template(
        "ver_paso.html",
        nombre_paso=nombre_paso,
        nombre_paso_label=label,
        unidades=unidades,
        fondo=fondo,
        bg_size="cover",
        bg_pos="right 40px top 80px",
        nivel_logueado=session.get("nivel"),
        lcvd_batch_pendiente=session.get("lcvd_batch_pendiente"),
        lcvd_bines_ok_batch=bool(session.get("lcvd_bines_ok_batch")),
        PASO_LABELS=PASO_LABELS,
        PASO_HOLDING_CHAMBER=PASO_HOLDING_CHAMBER,
        orden_buscada=orden_buscada
    )

@app.route('/historial/<int:id_unidad>')
@requiere_niveles('Supervisor', 'Administrador', 'Line Leader', 'Operador')
def ver_historial(id_unidad):

    with get_db_connection() as conn:

        unidad = conn.execute("""
            SELECT
                id,
                numero_lote,
                numero_orden,
                turno,
                cantidad_bines,
                familia,
                empaque,
                size,
                usuario,
                fecha_registro,
                ciclo_esterilizacion,
                cantidad_total_sistema,
                inicio_aireacion_primaria,
                horas_exposicion_recibidas,
                temperatura_inicio_holding,
                temperatura_fin_holding,
                invitro_required,
                invitro_resultado,
                invitro_resultado_por,
                invitro_resultado_fecha,
                invitro_motivo,
                eto_required,
                exposure_required,
                exposure_resultado,
                exposure_resultado_por,
                exposure_resultado_fecha,
                exposure_motivo
            FROM unidades
            WHERE id = ?
        """, (id_unidad,)).fetchone()

        if not unidad:
            flash("Unidad no encontrada.", "danger")
            return redirect(url_for("dashboard"))

        unidad_dict = dict(unidad)

        sql = """
        SELECT
            pc.id,
            pc.paso,
            u.turno,
            u.cantidad_bines AS bines,
            u.familia,
            u.empaque,
            u.size,
            u.ciclo_esterilizacion,
            u.cantidad_total_sistema,
            u.inicio_aireacion_primaria,
            u.temperatura_inicio_holding,
            u.temperatura_fin_holding,
            u.invitro_required,
            u.invitro_resultado,
            u.invitro_resultado_por,
            u.invitro_resultado_fecha,
            u.invitro_motivo,
            u.horas_exposicion_recibidas,
            u.eto_required,
            u.exposure_required,
            u.exposure_resultado,
            u.exposure_resultado_por,
            u.exposure_resultado_fecha,
            u.exposure_motivo,

            pc.inicio AS inicio_ciclo,
            pc.fin AS fin_ciclo,
            pc.resultado,
            pc.resultado_proceso,
            pc.motivo_fallo,
            pc.usuario,
            pc.nivel_usuario,
            pc.inicio AS fecha_registro,

            CASE
                WHEN pc.fin IS NOT NULL AND pc.inicio IS NOT NULL THEN
                    printf('%02d:%02d:%02d',
                        CAST((strftime('%s', pc.fin) - strftime('%s', pc.inicio)) / 3600 AS INTEGER),
                        CAST(((strftime('%s', pc.fin) - strftime('%s', pc.inicio)) % 3600) / 60 AS INTEGER),
                        CAST((strftime('%s', pc.fin) - strftime('%s', pc.inicio)) % 60 AS INTEGER)
                    )
                WHEN pc.duracion_s IS NOT NULL THEN
                    printf('%02d:%02d:%02d',
                        CAST(pc.duracion_s / 3600 AS INTEGER),
                        CAST((pc.duracion_s % 3600) / 60 AS INTEGER),
                        CAST(pc.duracion_s % 60 AS INTEGER)
                    )
                ELSE NULL
            END AS duracion

        FROM procesos_ciclos pc
        JOIN unidades u ON u.id = pc.id_unidad
        WHERE pc.id_unidad = ?
        ORDER BY pc.id DESC
        """

        filas = conn.execute(sql, (id_unidad,)).fetchall()
        historial = [dict(f) for f in filas]

        for h in historial:
            h["ciclo_esterilizacion"] = unidad_dict.get("ciclo_esterilizacion")
            h["cantidad_total_sistema"] = unidad_dict.get("cantidad_total_sistema")
            h["inicio_aireacion_primaria"] = unidad_dict.get("inicio_aireacion_primaria")
            h["horas_exposicion_recibidas"] = unidad_dict.get("horas_exposicion_recibidas")

            h["temperatura_inicio_holding"] = unidad_dict.get("temperatura_inicio_holding")
            h["temperatura_fin_holding"] = unidad_dict.get("temperatura_fin_holding")

            h["invitro_required"] = unidad_dict.get("invitro_required")
            h["invitro_resultado"] = unidad_dict.get("invitro_resultado")
            h["invitro_resultado_por"] = unidad_dict.get("invitro_resultado_por")
            h["invitro_resultado_fecha"] = unidad_dict.get("invitro_resultado_fecha")
            h["invitro_motivo"] = unidad_dict.get("invitro_motivo")

            h["eto_required"] = unidad_dict.get("eto_required")
            h["exposure_required"] = unidad_dict.get("exposure_required")
            h["exposure_resultado"] = unidad_dict.get("exposure_resultado")
            h["exposure_resultado_por"] = unidad_dict.get("exposure_resultado_por")
            h["exposure_resultado_fecha"] = unidad_dict.get("exposure_resultado_fecha")
            h["exposure_motivo"] = unidad_dict.get("exposure_motivo")

        ups_bins_rows = conn.execute("""
            SELECT
                id,
                codigo_bin,
                inicio_utc,
                fin_utc,
                duracion_s,
                resultado,
                motivo_fallo,
                CASE
                    WHEN fin_utc IS NULL AND inicio_utc IS NOT NULL THEN 'EN_PROCESO'
                    WHEN fin_utc IS NOT NULL THEN 'FINALIZADO'
                    ELSE 'PENDIENTE'
                END AS estado
            FROM ups_bines_ciclos
            WHERE id_unidad = ?
            ORDER BY id DESC
        """, (id_unidad,)).fetchall()

        ups_bins_historial = []
        ups_total = 0
        ups_pass = 0
        ups_fail = 0
        ups_en_proceso = 0

        for r in ups_bins_rows:
            d = dict(r)

            duracion_fmt = None
            if d.get("duracion_s") is not None:
                try:
                    dur = int(d["duracion_s"])
                    hh = dur // 3600
                    mm = (dur % 3600) // 60
                    ss = dur % 60
                    duracion_fmt = f"{hh:02d}:{mm:02d}:{ss:02d}"
                except Exception:
                    duracion_fmt = None

            d["duracion_fmt"] = duracion_fmt
            ups_bins_historial.append(d)

            ups_total += 1

            rbin = ((d.get("resultado") or "").strip().upper())
            estado = d.get("estado")

            if rbin == "PASS":
                ups_pass += 1
            elif rbin == "FAIL":
                ups_fail += 1

            if estado == "EN_PROCESO":
                ups_en_proceso += 1

    return render_template(
        "historial.html",
        unidad=unidad_dict,
        historial=historial,
        ups_bins_historial=ups_bins_historial,
        ups_total=ups_total,
        ups_pass=ups_pass,
        ups_fail=ups_fail,
        ups_en_proceso=ups_en_proceso,
        PASO_LABELS=PASO_LABELS,
        PASO_ALEACION=PASO_ALEACION,
        PASO_HOLDING_CHAMBER=PASO_HOLDING_CHAMBER
    )

@app.route('/proceso/en-curso/<int:id_unidad>/<paso>')
def proceso_en_curso(id_unidad, paso):
    paso = (paso or "").strip()

    paso_label = PASO_LABELS.get(paso, paso)

    with get_db_connection() as conn:
        unidad = conn.execute("""
            SELECT
                id,
                numero_lote,
                numero_orden,
                cantidad_bines,
                familia,
                empaque,
                size,
                temperatura_inicio_holding,
                inicio_aireacion_primaria,
                horas_exposicion_recibidas,
                fecha_registro
            FROM unidades
            WHERE id = ?
        """, (id_unidad,)).fetchone()

        if not unidad:
            flash("Unidad no encontrada.", "danger")
            return redirect(url_for("dashboard"))

        ciclo = conn.execute("""
            SELECT inicio
            FROM procesos_ciclos
            WHERE id_unidad = ? AND paso = ? AND fin IS NULL
            ORDER BY id DESC
            LIMIT 1
        """, (id_unidad, paso)).fetchone()

        paso_bines_fuente = PASO_ALEACION

        bines_rows = conn.execute("""
            SELECT codigo_bin
            FROM unidad_bines
            WHERE id_unidad = ? AND paso = ?
            ORDER BY asignado_utc
        """, (id_unidad, paso_bines_fuente)).fetchall()

        bines = [r["codigo_bin"] for r in bines_rows]

    unidad = dict(unidad)
    inicio_ciclo_utc = ciclo["inicio"] if ciclo else None

    exposicion_max_horas = None
    if paso == PASO_ALEACION:
        exposicion_max_horas = _exposicion_max_horas(
            (unidad.get("empaque") or "").strip(),
            (unidad.get("familia") or "").strip(),
            (unidad.get("size") or "").strip()
        )

    # Inicio real de secundaria = fecha_registro del paso
    inicio_secundaria_local = None
    if paso == PASO_ALEACION:
        inicio_secundaria_local = unidad.get("fecha_registro")

    estado_tiempo = {
        "texto": "En curso",
        "clase": "bg-warning text-dark",
        "min_segundos": None,
        "max_segundos": None,
        "umbral_alerta_segundos": None,
        "aplica_alerta": False,
    }

    # ===== AIREACIÓN =====
    if paso == PASO_ALEACION and inicio_ciclo_utc:
        limits = _aireacion_limits(
            (unidad.get("empaque") or "").strip(),
            (unidad.get("familia") or "").strip(),
            (unidad.get("size") or "").strip()
        )

        if limits:
            min_d, max_d = limits

            # PRODUCCIÓN:
            min_segundos = int(min_d * 86400)
            max_segundos = int(max_d * 86400)
            umbral_alerta_segundos = 86400

            # # PRUEBA:
            # min_segundos = int(min_d * 1)
            # max_segundos = int(max_d * 1)
            # umbral_alerta_segundos = 3

            estado_tiempo.update({
                "texto": "En curso",
                "clase": "bg-warning text-dark",
                "min_segundos": min_segundos,
                "max_segundos": max_segundos,
                "umbral_alerta_segundos": umbral_alerta_segundos,
                "aplica_alerta": True,
            })

    # ===== DRY CELL =====
    elif (paso == PASO_DRY_CELL or paso == "Dry Cell") and inicio_ciclo_utc:
        min_h, max_h = _drycell_limits_visual(
            (unidad.get("empaque") or "").strip(),
            (unidad.get("familia") or "").strip(),
            (unidad.get("size") or "").strip()
        )

        if min_h is not None:
            # PRODUCCIÓN:
            # min_segundos = int(min_h * 3600)
            # umbral_alerta_segundos = 3600

            # max_segundos = None
            # if max_h is not None:
            #     max_segundos = int(max_h * 3600)

            # # PRUEBA:
            min_segundos = int(min_h * 1)
            umbral_alerta_segundos = 3
            max_segundos = None
            if max_h is not None:
                max_segundos = int(max_h * 1)

            estado_tiempo.update({
                "texto": "En curso",
                "clase": "bg-warning text-dark",
                "min_segundos": min_segundos,
                "max_segundos": max_segundos,
                "umbral_alerta_segundos": umbral_alerta_segundos,
                "aplica_alerta": True,
            })

    # ===== HOLDING CHAMBER =====
    elif (paso == PASO_HOLDING_CHAMBER or paso == "Holding Chamber") and inicio_ciclo_utc:
        # PRODUCCIÓN:
        max_segundos = HOLDING_MAX_SECONDS
        umbral_alerta_segundos = 3600

        # # PRUEBA:
        # max_segundos = int(HOLDING_MAX_SECONDS)
        # umbral_alerta_segundos = 3

        estado_tiempo.update({
            "texto": "En curso",
            "clase": "bg-warning text-dark",
            "min_segundos": None,
            "max_segundos": max_segundos,
            "umbral_alerta_segundos": umbral_alerta_segundos,
            "aplica_alerta": True,
        })

    return render_template(
        'proceso_en_curso.html',
        unidad=unidad,
        paso=paso_label,
        paso_interno=paso,
        inicio_ciclo_utc=inicio_ciclo_utc,
        inicio_secundaria_local=inicio_secundaria_local,
        bines=bines,
        estado_tiempo=estado_tiempo,
        PASO_HOLDING_CHAMBER=PASO_HOLDING_CHAMBER,
        PASO_ALEACION=PASO_ALEACION,
        exposicion_max_horas=exposicion_max_horas
    )
from datetime import datetime

def parse_iso_z(s: str) -> datetime:
    # espera "2025-12-16T17:55:00Z"
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ")

@app.post('/proceso/finish/<int:id_unidad>/<paso>')
def proceso_finish(id_unidad, paso):
    paso = (paso or "").strip()

    with get_db_connection() as conn:
        ok, info = _cerrar_ciclo_proceso(conn, id_unidad, paso, accion="finish")
        conn.commit()

    if not ok:
        flash(info, "warning")
        return redirect(url_for("ver_paso", nombre_paso=paso))

    # info será "Pass" o "Fail: motivo..."
    if str(info).startswith("Fail"):
        flash(f"Ciclo finalizado en {PASO_LABELS.get(paso, paso)} ({info}).", "danger")
    else:
        flash(f"Ciclo finalizado en {PASO_LABELS.get(paso, paso)} ({info}).", "success")

    return redirect(url_for('ver_paso', nombre_paso=paso))

@app.post('/proceso/abort/<int:id_unidad>/<paso>')
def proceso_abort(id_unidad, paso):
    paso = (paso or "").strip()

    with get_db_connection() as conn:
        ok, info = _cerrar_ciclo_proceso(conn, id_unidad, paso, accion="abort")
        conn.commit()

    if not ok:
        flash(info, "warning")
        return redirect(url_for("ver_paso", nombre_paso=paso))

    flash(f"Ciclo abortado en {PASO_LABELS.get(paso, paso)} (Fail).", "warning")
    return redirect(url_for('ver_paso', nombre_paso=paso))



def _get_ciclo_activo(conn, id_unidad: int, paso: str):
    return conn.execute("""
        SELECT id, inicio
        FROM procesos_ciclos
        WHERE id_unidad=? AND paso=? AND fin IS NULL
        ORDER BY id DESC
        LIMIT 1
    """, (id_unidad, paso)).fetchone()

@app.post("/proceso/start/<int:id_unidad>/<paso>")
def proceso_start(id_unidad, paso):
    # Seguridad básica: paso válido
    if paso not in PASOS:
        flash("Paso inválido.", "danger")
        return redirect(url_for("dashboard"))

    usuario = session.get("nombre", "RFID_USER")
    nivel   = session.get("nivel", "Operador")

    inicio_utc = ahora_iso()
    inicio_local_str = now_str()

    with get_db_connection() as conn:
        # Evitar duplicar ciclos si ya hay uno activo
        ciclo_activo = _get_ciclo_activo(conn, id_unidad, paso)
        if ciclo_activo:
            flash(f"Ya existe un ciclo activo para {paso}.", "warning")
            return redirect(url_for("proceso_en_curso", id_unidad=id_unidad, paso=paso))

        conn.execute("""
            INSERT INTO procesos_ciclos (id_unidad, paso, inicio, usuario, nivel_usuario)
            VALUES (?, ?, ?, ?, ?)
        """, (id_unidad, paso, inicio_utc, usuario, nivel))

        # (Opcional) para que ver_paso muestre inicio/duración usando unidades.fecha_inicio/fecha_fin
        conn.execute("""
            UPDATE unidades
            SET fecha_inicio = COALESCE(fecha_inicio, ?),
                fecha_fin    = NULL
            WHERE id = ?
        """, (inicio_local_str, id_unidad))

        # Log historial (opcional pero recomendado)
        conn.execute("""
            INSERT INTO historial (id_unidad, paso, usuario, nivel_usuario, fecha, accion)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (id_unidad, paso, usuario, nivel, hora_local(), f"Inicio de ciclo ({paso})"))

        conn.commit()

    flash(f"Ciclo iniciado en {paso}.", "success")
    return redirect(url_for("proceso_en_curso", id_unidad=id_unidad, paso=paso))

@app.post("/proceso/pause/<int:id_unidad>/<paso>")
def proceso_pause(id_unidad, paso):
    if paso not in PASOS:
        flash("Paso inválido.", "danger")
        return redirect(url_for("dashboard"))

    usuario = session.get("nombre", "RFID_USER")
    nivel   = session.get("nivel", "Operador")

    with get_db_connection() as conn:
        ciclo = _get_ciclo_activo(conn, id_unidad, paso)
        if not ciclo:
            flash(f"No hay ciclo activo para pausar en {paso}.", "warning")
            return redirect(url_for("ver_paso", nombre_paso=paso))

        # Por ahora solo registramos la acción en historial
        conn.execute("""
            INSERT INTO historial (id_unidad, paso, usuario, nivel_usuario, fecha, accion)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (id_unidad, paso, usuario, nivel, hora_local(), f"Pausa de ciclo ({paso})"))
        conn.commit()

    flash(f"Ciclo pausado (lógico) en {paso}.", "warning")
    return redirect(url_for("proceso_en_curso", id_unidad=id_unidad, paso=paso))

@app.post("/proceso/resume/<int:id_unidad>/<paso>")
def proceso_resume(id_unidad, paso):
    if paso not in PASOS:
        flash("Paso inválido.", "danger")
        return redirect(url_for("dashboard"))

    usuario = session.get("nombre", "RFID_USER")
    nivel   = session.get("nivel", "Operador")

    with get_db_connection() as conn:
        ciclo = _get_ciclo_activo(conn, id_unidad, paso)
        if not ciclo:
            flash(f"No hay ciclo activo para reanudar en {paso}.", "warning")
            return redirect(url_for("ver_paso", nombre_paso=paso))

        conn.execute("""
            INSERT INTO historial (id_unidad, paso, usuario, nivel_usuario, fecha, accion)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (id_unidad, paso, usuario, nivel, hora_local(), f"Reanudar ciclo ({paso})"))
        conn.commit()

    flash(f"Ciclo reanudado (lógico) en {paso}.", "success")
    return redirect(url_for("proceso_en_curso", id_unidad=id_unidad, paso=paso))

################################ CRUD INICIO ########################################
################################ CRUD INICIO ########################################

from datetime import datetime, timezone

@app.route('/registrar_unidad/<paso>', methods=['GET', 'POST'])
@requiere_niveles('Supervisor', 'Administrador', 'Line Leader', 'Operador')
def registrar_unidad(paso): 
    paso = (paso or "").strip()

    if paso not in PASOS:
        flash("Paso inválido.", "danger")
        return redirect(url_for('dashboard'))

    pasos_previos = _pasos_previos_permitidos(paso)
    paso_anterior = pasos_previos[0] if pasos_previos else None

    PASOS_PRE_BINES = {
        PASO_ALEACION,
        "Dry Cell",
        PASO_WIP_LCVD,
        "LCVD",
        PASO_HOLDING_CHAMBER,
        "UPS",
    }

    def _staging_key(paso_: str) -> str:
        return f"staging_registro::{(paso_ or '').strip()}"

    def set_staging(paso_: str, payload: dict):
        session[_staging_key(paso_)] = payload

    if request.method == 'POST':
        numero_lote  = (request.form.get('numero_lote') or "").strip()
        numero_orden = (request.form.get('numero_orden') or "").strip()
        turno        = (request.form.get('turno') or "").strip()
        bines        = (request.form.get('bines') or "").strip()
        familia      = (request.form.get('familia') or "").strip()
        empaque      = (request.form.get('empaque') or "").strip()
        size         = (request.form.get('size') or "").strip()

        ciclo_esterilizacion = (request.form.get('ciclo_esterilizacion') or "").strip()
        cantidad_total_sistema = (request.form.get('cantidad_total_sistema') or "").strip()
        inicio_aireacion_primaria = (request.form.get('inicio_aireacion_primaria') or "").strip()

        if inicio_aireacion_primaria:
            try:
                dt_tmp = datetime.strptime(inicio_aireacion_primaria, "%Y-%m-%dT%H:%M")
                inicio_aireacion_primaria = dt_tmp.strftime("%Y-%m-%d %H:%M:%S")
            except ValueError:
                flash("Formato inválido para Inicio de Aireación Primaria.", "danger")
                return redirect(url_for('registrar_unidad', paso=paso))

        temperatura_inicio_holding = (request.form.get('temperatura_inicio_holding') or "").strip()
        horas_exposicion_recibidas = (request.form.get('horas_exposicion_recibidas') or "").strip()

        usuario = session.get('nombre', 'RFID_USER')
        nivel   = session.get('nivel', 'Operador')
        fecha   = hora_local()

        if not all([numero_lote, numero_orden, turno, familia, empaque, bines, size]):
            flash("Debe completar todos los campos.", "danger")
            return redirect(url_for('registrar_unidad', paso=paso))

        FAMILIAS = {"Biosyn", "Caproysn", "Maxon", "Polysorb"}

        if familia not in FAMILIAS:
            flash("Familia inválida.", "danger")
            return redirect(url_for('registrar_unidad', paso=paso))

        if empaque not in EMPAQUES:
            flash("Empaque inválido.", "danger")
            return redirect(url_for('registrar_unidad', paso=paso))

        if size not in SIZES:
            flash("Debe seleccionar un Size válido.", "danger")
            return redirect(url_for('registrar_unidad', paso=paso))

        try:
            bines_int = int(bines)
            if bines_int < 0:
                raise ValueError()
        except ValueError:
            flash("Cantidad de bines inválida.", "danger")
            return redirect(url_for('registrar_unidad', paso=paso))

        # =========================================================
        # VALIDACIONES EXTRA SOLO PARA AIREACIÓN
        # =========================================================
        cantidad_total_sistema_int = None
        horas_exposicion_recibidas_val = None

        if paso == PASO_ALEACION:
            if not ciclo_esterilizacion:
                flash("Debe completar el Ciclo de Esterilización.", "danger")
                return redirect(url_for('registrar_unidad', paso=paso))

            if not cantidad_total_sistema:
                flash("Debe completar la Cantidad Total en Sistema.", "danger")
                return redirect(url_for('registrar_unidad', paso=paso))

            try:
                cantidad_total_sistema_int = int(cantidad_total_sistema)
                if cantidad_total_sistema_int < 0:
                    raise ValueError()
            except ValueError:
                flash("Cantidad Total en Sistema inválida.", "danger")
                return redirect(url_for('registrar_unidad', paso=paso))

            if not inicio_aireacion_primaria:
                flash("Debe seleccionar la Fecha y hora de inicio de Aireación Primaria.", "danger")
                return redirect(url_for('registrar_unidad', paso=paso))
            
            if not horas_exposicion_recibidas:
                flash("Debe completar las Horas de exposición recibidas.", "danger")
                return redirect(url_for('registrar_unidad', paso=paso))

            try:
                horas_exposicion_recibidas_val = float(horas_exposicion_recibidas)
                if horas_exposicion_recibidas_val < 0 or horas_exposicion_recibidas_val > 744:
                    raise ValueError()
            except ValueError:
                flash("Horas de exposición recibidas inválidas. Deben estar entre 0 y 744.", "danger")
                return redirect(url_for('registrar_unidad', paso=paso))

        # =========================================================
        # VALIDACIONES EXTRA SOLO PARA HOLDING CHAMBER
        # =========================================================
        temperatura_inicio_holding_val = None

        if paso == PASO_HOLDING_CHAMBER:
            if not temperatura_inicio_holding:
                flash("Debe completar la Temperatura de Inicio de Holding Chamber.", "danger")
                return redirect(url_for('registrar_unidad', paso=paso))

            try:
                temperatura_inicio_holding_val = float(temperatura_inicio_holding)
            except ValueError:
                flash("Temperatura de Inicio de Holding Chamber inválida.", "danger")
                return redirect(url_for('registrar_unidad', paso=paso))

        with get_db_connection() as conn:
            cur = conn.cursor()

            dup_unidad = cur.execute("""
                SELECT id
                FROM unidades
                WHERE numero_lote = ?
                  AND numero_orden = ?
                  AND paso_actual = ?
                LIMIT 1
            """, (numero_lote, numero_orden, paso)).fetchone()

            if dup_unidad:
                id_existente = dup_unidad["id"]

                if paso == "LCVD":
                    ultimo_ciclo = cur.execute("""
                        SELECT resultado
                        FROM procesos_ciclos
                        WHERE id_unidad = ?
                          AND paso = 'LCVD'
                          AND fin IS NOT NULL
                        ORDER BY id DESC
                        LIMIT 1
                    """, (id_existente,)).fetchone()

                    if not ultimo_ciclo:
                        flash("La unidad ya está registrada en LCVD.", "danger")
                        return redirect(url_for('ver_paso', nombre_paso='LCVD'))

                    if (ultimo_ciclo["resultado"] or "").upper() != "FAIL":
                        flash("Solo se puede retrabajar una unidad LCVD que haya resultado FAIL.", "danger")
                        return redirect(url_for('ver_paso', nombre_paso='LCVD'))

                    intentos = cur.execute("""
                        SELECT COUNT(*)
                        FROM procesos_ciclos
                        WHERE id_unidad = ?
                          AND paso = 'LCVD'
                    """, (id_existente,)).fetchone()[0]

                    proximo_intento = intentos + 1

                    if proximo_intento > 3:
                        flash(
                            "Esta unidad ha excedido el máximo de 3 intentos de LCVD. "
                            "Debe ser evaluada por Calidad.",
                            "danger"
                        )
                        return redirect(url_for('ver_paso', nombre_paso='LCVD'))

                    if proximo_intento == 3 and nivel not in ('Supervisor', 'Administrador'):
                        flash(
                            "El tercer intento de LCVD requiere autorización "
                            "de Supervisor o Administrador.",
                            "danger"
                        )
                        return redirect(url_for('ver_paso', nombre_paso='LCVD'))
                else:
                    flash(
                        f"Ya existe una unidad con ese Lote y Orden en el paso {paso}.",
                        "danger"
                    )
                    return redirect(url_for('registrar_unidad', paso=paso))

            id_unidad = None

            paso_origen_real = None
            if pasos_previos:
                unidad_prev = _buscar_unidad_en_pasos_previos(
                    cur,
                    numero_lote=numero_lote,
                    numero_orden=numero_orden,
                    pasos_previos=pasos_previos
                )

                if not unidad_prev:
                    pasos_txt = " o ".join(pasos_previos)
                    flash(f"La unidad no existe en ninguno de los pasos permitidos: {pasos_txt}.", "danger")
                    return redirect(url_for('registrar_unidad', paso=paso))

                id_unidad = unidad_prev["id"]
                paso_origen_real = unidad_prev["paso_actual"]

                ok, msg = _validar_paso_anterior_cerrado(
                    cur,
                    id_unidad=id_unidad,
                    paso_prev=paso_origen_real
                )
                if not ok:
                    flash(msg, "danger")
                    return redirect(url_for('registrar_unidad', paso=paso))

                if paso == "LCVD":
                    intentos = cur.execute("""
                        SELECT COUNT(*)
                        FROM procesos_ciclos
                        WHERE id_unidad = ?
                        AND paso = 'LCVD'
                    """, (id_unidad,)).fetchone()[0]

                    proximo_intento = intentos + 1

                    if proximo_intento > 3:
                        flash(
                            "Esta unidad ha excedido el máximo de 3 intentos de LCVD. "
                            "Debe ser evaluada por Calidad.",
                            "danger"
                        )
                        return redirect(url_for('ver_paso', nombre_paso='LCVD'))

                    if proximo_intento == 3 and nivel not in ('Supervisor', 'Administrador'):
                        flash(
                            "El tercer intento de LCVD requiere autorización "
                            "de Supervisor o Administrador.",
                            "danger"
                        )
                        return redirect(url_for('ver_paso', nombre_paso='LCVD'))

                ok, msg = _validar_con_paso_anterior(
                    cur,
                    id_unidad=id_unidad,
                    paso_prev=paso_origen_real,
                    bines_int=bines_int,
                    familia=familia,
                    empaque=empaque,
                    size=size,
                    paso_actual=paso
                )
                if not ok:
                    flash(msg, "danger")
                    return redirect(url_for('registrar_unidad', paso=paso))

            if paso in PASOS_PRE_BINES:
                set_staging(paso, {
                    "paso": paso,
                    "paso_anterior": paso_origen_real if pasos_previos else paso_anterior,
                    "id_unidad": id_unidad,
                    "numero_lote": numero_lote,
                    "numero_orden": numero_orden,
                    "turno": turno,
                    "bines_int": bines_int,
                    "familia": familia,
                    "empaque": empaque,
                    "size": size,
                    "usuario": usuario,
                    "nivel": nivel,
                    "fecha": fecha,
                    "bines_escaneados": [],
                    "ciclo_esterilizacion": ciclo_esterilizacion,
                    "cantidad_total_sistema": cantidad_total_sistema_int,
                    "inicio_aireacion_primaria": inicio_aireacion_primaria,
                    "temperatura_inicio_holding": temperatura_inicio_holding_val,
                    "horas_exposicion_recibidas": horas_exposicion_recibidas_val,
                })

                session["registro_pendiente"] = {
                    "paso": paso,
                    "paso_anterior": paso_origen_real if pasos_previos else paso_anterior,
                    "id_unidad": id_unidad,
                    "numero_lote": numero_lote,
                    "numero_orden": numero_orden,
                    "turno": turno,
                    "bines": int(bines_int),
                    "familia": familia,
                    "empaque": empaque,
                    "size": size,
                    "ciclo_esterilizacion": ciclo_esterilizacion,
                    "cantidad_total_sistema": cantidad_total_sistema_int,
                    "inicio_aireacion_primaria": inicio_aireacion_primaria,
                    "temperatura_inicio_holding": temperatura_inicio_holding_val,
                    "horas_exposicion_recibidas": horas_exposicion_recibidas_val,
                }

                session["bines_scan_pendiente"] = []

                flash("Validaciones OK. Ahora escanea los bines requeridos.", "info")
                return redirect(url_for("bines_pendiente", paso=paso))

            if paso_anterior:
                fila_actual = cur.execute("""
                    SELECT
                        ciclo_esterilizacion,
                        cantidad_total_sistema,
                        inicio_aireacion_primaria,
                        temperatura_inicio_holding,
                        horas_exposicion_recibidas
                    FROM unidades
                    WHERE id = ?
                """, (id_unidad,)).fetchone()

                ciclo_esterilizacion_db = fila_actual["ciclo_esterilizacion"] if fila_actual else None
                cantidad_total_sistema_db = fila_actual["cantidad_total_sistema"] if fila_actual else None
                inicio_aireacion_primaria_db = fila_actual["inicio_aireacion_primaria"] if fila_actual else None
                temperatura_inicio_holding_db = fila_actual["temperatura_inicio_holding"] if fila_actual else None
                horas_exposicion_recibidas_db = fila_actual["horas_exposicion_recibidas"] if fila_actual else None

                cur.execute("""
                    UPDATE unidades
                    SET paso_actual = ?,
                        fecha_registro = ?,
                        turno = ?,
                        cantidad_bines = ?,
                        familia = ?,
                        empaque = ?,
                        size = ?,
                        ciclo_esterilizacion = ?,
                        cantidad_total_sistema = ?,
                        inicio_aireacion_primaria = ?,
                        temperatura_inicio_holding = ?,
                        horas_exposicion_recibidas = ?
                    WHERE id = ?
                """, (
                    paso,
                    fecha,
                    turno,
                    bines_int,
                    familia,
                    empaque,
                    size,
                    ciclo_esterilizacion if paso == PASO_ALEACION else ciclo_esterilizacion_db,
                    cantidad_total_sistema_int if paso == PASO_ALEACION else cantidad_total_sistema_db,
                    inicio_aireacion_primaria if paso == PASO_ALEACION else inicio_aireacion_primaria_db,
                    temperatura_inicio_holding_val if paso == PASO_HOLDING_CHAMBER else temperatura_inicio_holding_db,
                    horas_exposicion_recibidas_val if paso == PASO_ALEACION else horas_exposicion_recibidas_db,
                    id_unidad
                ))
            else:
                cur.execute("""
                    INSERT INTO unidades
                    (
                        numero_lote,
                        numero_orden,
                        paso_actual,
                        usuario,
                        nivel_usuario,
                        fecha_registro,
                        turno,
                        cantidad_bines,
                        familia,
                        empaque,
                        size,
                        ciclo_esterilizacion,
                        cantidad_total_sistema,
                        inicio_aireacion_primaria,
                        temperatura_inicio_holding,
                        horas_exposicion_recibidas
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    numero_lote,
                    numero_orden,
                    paso,
                    usuario,
                    nivel,
                    fecha,
                    turno,
                    bines_int,
                    familia,
                    empaque,
                    size,
                    ciclo_esterilizacion if paso == PASO_ALEACION else None,
                    cantidad_total_sistema_int if paso == PASO_ALEACION else None,
                    inicio_aireacion_primaria if paso == PASO_ALEACION else None,
                    temperatura_inicio_holding_val if paso == PASO_HOLDING_CHAMBER else None,
                    horas_exposicion_recibidas_val if paso == PASO_ALEACION else None
                ))

                id_unidad = cur.lastrowid

            cur.execute("""
                INSERT INTO historial
                (id_unidad, paso, usuario, nivel_usuario, fecha, turno, bines, familia, empaque, size, horas_exposicion_recibidas)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                id_unidad,
                paso,
                usuario,
                nivel,
                fecha,
                turno,
                bines_int,
                familia,
                empaque,
                size,
                horas_exposicion_recibidas_val if paso == PASO_ALEACION else None
            ))

            PASOS_AUTO_START = {"Dry Cell", PASO_WIP_LCVD, PASO_HOLDING_CHAMBER}

            if paso in PASOS_AUTO_START:
                inicio_utc = ahora_iso()

                cur.execute("""
                    INSERT INTO procesos_ciclos (id_unidad, paso, inicio, usuario, nivel_usuario)
                    VALUES (?, ?, ?, ?, ?)
                """, (id_unidad, paso, inicio_utc, usuario, nivel))

                conn.commit()

                flash(f"Unidad registrada en {paso} correctamente.", "success")

                if paso == PASO_WIP_LCVD:
                    return redirect(url_for('wip_lcvd_en_curso', id_unidad=id_unidad))

                if paso == PASO_HOLDING_CHAMBER:
                    return redirect(url_for('holding_chamber_en_curso', id_unidad=id_unidad))

                return redirect(url_for('proceso_en_curso', id_unidad=id_unidad, paso=paso))

            conn.commit()

        flash(f"Unidad registrada en {paso} correctamente.", "success")

        if paso == 'LCVD':
            try:
                ok, status = escribir_tag(TAG_UNIT_REGISTERED, True)
                if not ok:
                    flash(f"No se pudo activar la salida de PLC (START_LCVD): {status}", "warning")
            except Exception as e:
                flash(f"Error al activar salida PLC: {e}", "warning")

            return redirect(url_for('lcvd_ready', id_unidad=id_unidad))

        if paso == 'UPS':
            return redirect(url_for('ups_ready', id_unidad=id_unidad))

        return redirect(url_for('ver_paso', nombre_paso=paso))

    # GET
    ahora_local_input = datetime.now().strftime("%Y-%m-%dT%H:%M")
    turno_default = _turno_actual()

    return render_template(
        'registrar_unidad.html',
        paso=paso,
        sizes=SIZES,
        PASO_ALEACION=PASO_ALEACION,
        PASO_HOLDING_CHAMBER=PASO_HOLDING_CHAMBER,
        ahora_local_input=ahora_local_input,
        turno_default=turno_default
    )
@app.route('/modificar_unidad/<int:id_unidad>/<paso>', methods=['GET', 'POST'])
@requiere_niveles('Supervisor', 'Administrador')
def modificar_unidad(id_unidad, paso):
    paso = (paso or "").strip()

    if paso not in PASOS:
        flash("Paso inválido.", "danger")
        return redirect(url_for('dashboard'))

    FAMILIAS = {"Biosyn", "Caproysn", "Maxon", "Polysorb"}
    TURNOS = ["Turno 1", "Turno 2", "Turno 3"]

    with get_db_connection() as conn:
        cursor = conn.cursor()

        if request.method == 'POST':
            numero_lote = (request.form.get('numero_lote') or "").strip()
            numero_orden = (request.form.get('numero_orden') or "").strip()
            turno = (request.form.get('turno') or "").strip()
            cantidad_bines = (request.form.get('cantidad_bines') or "").strip()
            familia = (request.form.get('familia') or "").strip()
            empaque = (request.form.get('empaque') or "").strip()
            size = (request.form.get('size') or "").strip()

            ciclo_esterilizacion = (request.form.get('ciclo_esterilizacion') or "").strip()
            cantidad_total_sistema = (request.form.get('cantidad_total_sistema') or "").strip()
            inicio_aireacion_primaria = (request.form.get('inicio_aireacion_primaria') or "").strip()
            horas_exposicion_recibidas = (request.form.get('horas_exposicion_recibidas') or "").strip()

            if inicio_aireacion_primaria:
                try:
                    dt_tmp = datetime.strptime(inicio_aireacion_primaria, "%Y-%m-%dT%H:%M")
                    inicio_aireacion_primaria = dt_tmp.strftime("%Y-%m-%d %H:%M:%S")
                except ValueError:
                    flash("Formato inválido para Inicio de Aireación Primaria.", "danger")
                    return redirect(url_for('registrar_unidad', paso=paso))

            if not all([numero_lote, numero_orden, turno, cantidad_bines, familia, empaque, size]):
                flash("Debe completar todos los campos requeridos.", "danger")
                return redirect(url_for('modificar_unidad', id_unidad=id_unidad, paso=paso))

            if turno not in TURNOS:
                flash("Turno inválido.", "danger")
                return redirect(url_for('modificar_unidad', id_unidad=id_unidad, paso=paso))

            if familia not in FAMILIAS:
                flash("Familia inválida.", "danger")
                return redirect(url_for('modificar_unidad', id_unidad=id_unidad, paso=paso))

            if empaque not in EMPAQUES:
                flash("Empaque inválido.", "danger")
                return redirect(url_for('modificar_unidad', id_unidad=id_unidad, paso=paso))

            if size not in SIZES:
                flash("Size inválido.", "danger")
                return redirect(url_for('modificar_unidad', id_unidad=id_unidad, paso=paso))

            try:
                cantidad_bines_int = int(cantidad_bines)
                if cantidad_bines_int < 0:
                    raise ValueError()
            except ValueError:
                flash("Cantidad de bines inválida.", "danger")
                return redirect(url_for('modificar_unidad', id_unidad=id_unidad, paso=paso))

            cantidad_total_sistema_int = None

            if paso == PASO_ALEACION:
                if not ciclo_esterilizacion:
                    flash("Debe completar el Ciclo de Esterilización.", "danger")
                    return redirect(url_for('modificar_unidad', id_unidad=id_unidad, paso=paso))

                if not cantidad_total_sistema:
                    flash("Debe completar la Cantidad Total en Sistema.", "danger")
                    return redirect(url_for('modificar_unidad', id_unidad=id_unidad, paso=paso))

                try:
                    cantidad_total_sistema_int = int(cantidad_total_sistema)
                    if cantidad_total_sistema_int < 0:
                        raise ValueError()
                except ValueError:
                    flash("Cantidad Total en Sistema inválida.", "danger")
                    return redirect(url_for('modificar_unidad', id_unidad=id_unidad, paso=paso))

                if not inicio_aireacion_primaria:
                    flash("Debe seleccionar la Fecha y hora de inicio de Aireación Primaria.", "danger")
                    return redirect(url_for('modificar_unidad', id_unidad=id_unidad, paso=paso))
                
                horas_exposicion_recibidas_val = None

                if paso == PASO_ALEACION:
                    if not horas_exposicion_recibidas:
                        flash("Debe completar las Horas de exposición recibidas.", "danger")
                        return redirect(url_for('modificar_unidad', id_unidad=id_unidad, paso=paso))

                    try:
                        horas_exposicion_recibidas_val = float(horas_exposicion_recibidas)
                        if horas_exposicion_recibidas_val < 0 or horas_exposicion_recibidas_val > 744:
                            raise ValueError()
                    except ValueError:
                        flash("Horas de exposición recibidas inválidas. Deben estar entre 0 y 744.", "danger")
                        return redirect(url_for('modificar_unidad', id_unidad=id_unidad, paso=paso))
                
            else:
                ciclo_esterilizacion = None
                cantidad_total_sistema_int = None
                inicio_aireacion_primaria = None

            dup_lote = cursor.execute("""
                SELECT id
                FROM unidades
                WHERE numero_lote = ? AND paso_actual = ? AND id != ?
                LIMIT 1
            """, (numero_lote, paso, id_unidad)).fetchone()

            if dup_lote:
                flash('Ya existe otra unidad con ese número de lote en este paso.', 'danger')
                return redirect(url_for('modificar_unidad', id_unidad=id_unidad, paso=paso))

            dup_orden = cursor.execute("""
                SELECT id
                FROM unidades
                WHERE numero_orden = ? AND paso_actual = ? AND id != ?
                LIMIT 1
            """, (numero_orden, paso, id_unidad)).fetchone()

            if dup_orden:
                flash('Ya existe otra unidad con ese número de orden en este paso.', 'danger')
                return redirect(url_for('modificar_unidad', id_unidad=id_unidad, paso=paso))

            cursor.execute("""
                UPDATE unidades
                SET numero_lote = ?,
                    numero_orden = ?,
                    turno = ?,
                    cantidad_bines = ?,
                    familia = ?,
                    empaque = ?,
                    size = ?,
                    ciclo_esterilizacion = ?,
                    cantidad_total_sistema = ?,
                    inicio_aireacion_primaria = ?,
                    horas_exposicion_recibidas = ?
                WHERE id = ?
            """, (
                numero_lote,
                numero_orden,
                turno,
                cantidad_bines_int,
                familia,
                empaque,
                size,
                ciclo_esterilizacion,
                cantidad_total_sistema_int,
                inicio_aireacion_primaria,
                horas_exposicion_recibidas,
                id_unidad
            ))
            conn.commit()

            flash("Unidad modificada correctamente.", 'success')
            return redirect(url_for('ver_paso', nombre_paso=paso))

        unidad = conn.execute("""
            SELECT
                id,
                numero_lote,
                numero_orden,
                turno,
                cantidad_bines,
                familia,
                empaque,
                size,
                ciclo_esterilizacion,
                cantidad_total_sistema,
                inicio_aireacion_primaria,
                horas_exposicion_recibidas
            FROM unidades
            WHERE id = ?
        """, (id_unidad,)).fetchone()

        if not unidad:
            flash("Unidad no encontrada.", "danger")
            return redirect(url_for('ver_paso', nombre_paso=paso))

    return render_template(
        'modificar_unidad.html',
        unidad=dict(unidad),
        paso=paso,
        id_unidad=id_unidad,
        turnos=TURNOS,
        sizes=SIZES,
        empaques=EMPAQUES,
        PASO_ALEACION=PASO_ALEACION
    )

@app.route('/eliminar_unidad/<int:id_unidad>/<paso>', methods=['POST'])
@requiere_niveles('Supervisor', 'Administrador')
def eliminar_unidad(id_unidad, paso):
    if paso not in PASOS:
        flash("Paso inválido.")
        return redirect(url_for('dashboard'))

    with get_db_connection() as conn:
        conn.execute('DELETE FROM unidades WHERE id = ?', (id_unidad,))
        conn.commit()

    flash("Unidad eliminada correctamente.")
    return redirect(url_for('ver_paso', nombre_paso=paso))


################################ CRUD FIN ########################################
################################ CRUD FIN ########################################

#***
#***

from sqlite3 import IntegrityError

def require_admin():
    if 'uid' not in session:
        return False, redirect(url_for('index'))
    if session.get('nivel') != 'Administrador':
        flash("No tienes permisos para ver esta sección.", "danger")
        return False, redirect(url_for('dashboard'))
    return True, None

# usa el “buffer” del último UID visto por el hilo (NO afecta login)
@app.route('/enroll_poll')
def enroll_poll():
    ok, resp = require_admin()
    if not ok:
        return resp

    global last_uid
    with state_lock:
        uid = last_uid
        last_uid = None  # consumir

    if not uid:
        return jsonify({'uid': None})

    conn = get_db_connection()
    user = conn.execute('SELECT id, nombre, nivel FROM usuarios WHERE uid = ?', (uid,)).fetchone()
    conn.close()

    if user:
        return jsonify({'uid': uid, 'exists': True, 'id': user['id'], 'nombre': user['nombre'], 'nivel': user['nivel']})
    else:
        return jsonify({'uid': uid, 'exists': False})

############################# GESTION DE USUARIOS INICIO #############################
############################# GESTION DE USUARIOS INICIO #############################

@app.route('/usuarios/crear', methods=['POST'])
def usuarios_crear():
    ok, resp = require_admin()
    if not ok:
        return resp

    uid    = request.form.get('uid', '').strip()
    nombre = request.form.get('nombre', '').strip()
    nivel  = request.form.get('nivel', '').strip()

    if not uid or not nombre or not nivel:
        flash("Completa UID, nombre y nivel.", "danger")
        return redirect(url_for('usuarios_nuevo'))

    try:
        with get_db_connection() as conn:
            conn.execute(
                'INSERT INTO usuarios (nombre, uid, nivel) VALUES (?, ?, ?)',
                (nombre, uid, nivel)
            )
            conn.commit()
        flash(f"Usuario '{nombre}' creado con UID {uid}.", "success")
    except IntegrityError:
        flash("No se pudo crear: UID o NOMBRE ya registrado.", "danger")

    return redirect(url_for('usuarios_listar'))

@app.route('/usuarios/editar/<int:user_id>', methods=['GET', 'POST'])
def usuarios_editar(user_id):
    ok, resp = require_admin()
    if not ok:
        return resp

    with get_db_connection() as conn:
        if request.method == 'POST':
            nombre = request.form.get('nombre', '').strip()
            nivel  = request.form.get('nivel', '').strip()
            uid    = request.form.get('uid', '').strip()
            if not nombre or not nivel or not uid:
                flash("Completa UID, nombre y nivel.", "danger")
                return redirect(url_for('usuarios_editar', user_id=user_id))

            try:
                conn.execute(
                    'UPDATE usuarios SET nombre = ?, uid = ?, nivel = ? WHERE id = ?',
                    (nombre, uid, nivel, user_id)
                )
                conn.commit()
                flash("Usuario actualizado correctamente.", "success")
            except IntegrityError:
                flash("No se pudo actualizar: UID o NOMBRE ya registrados.", "danger")
            return redirect(url_for('usuarios_listar'))

        fila = conn.execute(
            'SELECT id, nombre, uid, nivel FROM usuarios WHERE id = ?',
            (user_id,)
        ).fetchone()

    if not fila:
        flash("Usuario no encontrado.", "danger")
        return redirect(url_for('usuarios_listar'))

    usuario = dict(fila)  # <-- importante
    niveles = ["Administrador", "Supervisor", "Line Leader", "Operador", "Consulta"]
    return render_template('usuarios_editar.html', usuario=usuario, niveles=niveles)

@app.route('/usuarios/eliminar/<int:user_id>', methods=['POST'])
def usuarios_eliminar(user_id):
    ok, resp = require_admin()
    if not ok:
        return resp

    with sqlite3.connect(DATABASE) as conn:
        conn.execute('DELETE FROM usuarios WHERE id = ?', (user_id,))
        conn.commit()

    # (opcional) Si borras al usuario que está logueado, podrías forzar logout.
    # if session.get('uid') == <uid_borrado>: session.clear()

    flash("Usuario eliminado.", "success")
    return redirect(url_for('usuarios_listar'))

@app.route('/usuarios')
@requiere_niveles('Supervisor', 'Administrador')
def usuarios_listar():
    ok, resp = require_admin()
    if not ok:
        return resp

    with get_db_connection() as conn:
        filas = conn.execute(
            'SELECT id, nombre, uid, nivel FROM usuarios ORDER BY nombre ASC'
        ).fetchall()

    # Fuerza dicts (evita “tuple object … has no attribute 'id'”)
    usuarios = [dict(f) for f in filas]
    return render_template(
    'usuarios.html',
    usuarios=usuarios,
    fondo='6.jpg',
    bg_size="cover"

    #return render_template("usuarios.html", usuarios=usuarios, fondo="6.jpg", bg_zoom=120)
    # bg_size="cover" (recomendado)

    # bg_size="contain"

    # bg_size="100% 100%" (ojo: deforma)

    # bg_size="120% auto" (zoom leve)

    # bg_size="1920px auto" (tamaño fijo)

)

@app.route('/usuarios/nuevo')
def usuarios_nuevo():

    ok, resp = require_admin()
    if not ok:
        return resp
    niveles = ["Administrador", "Supervisor", "Line Leader", "Operador", "Consulta"]
    return render_template('usuarios_nuevo.html', niveles=niveles)

############################# GESTION DE USUARIOS FIN ################################
############################# GESTION DE USUARIOS FIN ################################

#***
#***

############################# FECHA Y HORA INICIO ####################################
############################# FECHA Y HORA INICIO ####################################

@app.template_filter('hms')
def hms_filter(total):
    if total is None:
        return ''
    try:
        total = int(total)
    except (TypeError, ValueError):
        return ''
    h = total // 3600
    m = (total % 3600) // 60
    s = total % 60
    return f"{h:02}:{m:02}:{s:02}"

@app.template_filter('pretty_dt')
def pretty_dt(value):
    """
    Convierte timestamp ISO UTC (ej: 2025-11-20T19:03:50Z)
    a hora local RD (America/Santo_Domingo) en formato:
    YYYY-MM-DD HH:MM:SS
    """
    if not value:
        return ""

    try:
        from datetime import datetime
        import pytz

        # Parsear ISO UTC
        dt_utc = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
        dt_utc = dt_utc.replace(tzinfo=pytz.utc)

        # Convertir a RD
        dt_local = dt_utc.astimezone(pytz.timezone("America/Santo_Domingo"))

        # Retornar formato amigable
        return dt_local.strftime("%Y-%m-%d %H:%M:%S")

    except Exception as e:
        print("Error pretty_dt:", e)
        return value

@app.template_filter('smart_dt')
def smart_dt(value):
    """
    Si viene en ISO UTC (con 'T' y 'Z') usa pretty_dt.
    Si viene en formato local tipo 'YYYY-MM-DD HH:MM:SS', lo devuelve igual.
    """
    if not value:
        return ""

    try:
        v = str(value)
        # ISO UTC típico: 2025-11-20T19:03:50Z
        if "T" in v and v.endswith("Z"):
            return pretty_dt(v)  # tu filtro existente
        return v
    except Exception:
        return str(value)


from datetime import datetime, timezone

def ahora_iso():
    # ISO 8601 con 'Z' para JS (UTC)
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')

def now_str():
    tz = pytz.timezone('America/Santo_Domingo')
    return datetime.now(tz).strftime('%Y-%m-%d %H:%M:%S')

def _parse_local(ts_str: str) -> datetime:
    # Convierte lo que devuelve hora_local() a objeto datetime
    # hora_local() -> '%Y-%m-%d %H:%M:%S'
    return datetime.strptime(ts_str, '%Y-%m-%d %H:%M:%S')

def ahora_iso():
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')

def ahora_local_str():
    # para historial en formato legible local
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')

from datetime import datetime

def get_unidad_basica(conn, id_unidad: int):
    return conn.execute("""
        SELECT id, numero_lote, numero_orden
        FROM unidades
        WHERE id=?
    """, (id_unidad,)).fetchone()

def get_ciclo_activo(conn, id_unidad: int, paso: str):
    return conn.execute("""
        SELECT id, inicio, fin, duracion_s, estado, paused_at, paused_total_s
        FROM procesos_ciclos
        WHERE id_unidad=? AND paso=? AND fin IS NULL
        ORDER BY id DESC LIMIT 1
    """, (id_unidad, paso)).fetchone()

def start_ciclo(conn, id_unidad: int, paso: str, usuario: str, nivel: str):
    inicio_utc = ahora_iso()

    # evitar doble start
    ciclo = get_ciclo_activo(conn, id_unidad, paso)
    if ciclo:
        return False, "Ya existe un ciclo activo."

    conn.execute("""
        INSERT INTO procesos_ciclos (id_unidad, paso, inicio, usuario, nivel_usuario, estado, paused_total_s)
        VALUES (?, ?, ?, ?, ?, 'running', 0)
    """, (id_unidad, paso, inicio_utc, usuario, nivel))

    # Para ver_paso (si usas unidades.fecha_inicio/fecha_fin)
    conn.execute("""
        UPDATE unidades
        SET fecha_inicio = COALESCE(fecha_inicio, ?),
            fecha_fin    = NULL
        WHERE id=?
    """, (now_str(), id_unidad))

    return True, inicio_utc

def pause_ciclo(conn, id_unidad: int, paso: str):
    ciclo = get_ciclo_activo(conn, id_unidad, paso)
    if not ciclo:
        return False, "No hay ciclo activo."
    if ciclo["estado"] == "paused":
        return False, "El ciclo ya está pausado."

    conn.execute("""
        UPDATE procesos_ciclos
        SET estado='paused', paused_at=?
        WHERE id=?
    """, (ahora_iso(), ciclo["id"]))
    return True, "ok"

def resume_ciclo(conn, id_unidad: int, paso: str):
    ciclo = get_ciclo_activo(conn, id_unidad, paso)
    if not ciclo:
        return False, "No hay ciclo activo."
    if ciclo["estado"] != "paused":
        return False, "El ciclo no está pausado."

    extra = 0
    if ciclo["paused_at"]:
        dt_paused = datetime.strptime(ciclo["paused_at"], "%Y-%m-%dT%H:%M:%SZ")
        extra = int((datetime.utcnow() - dt_paused).total_seconds())

    total_paused = (ciclo["paused_total_s"] or 0) + extra

    conn.execute("""
        UPDATE procesos_ciclos
        SET estado='running', paused_at=NULL, paused_total_s=?
        WHERE id=?
    """, (total_paused, ciclo["id"]))
    return True, "ok"

def finish_ciclo(conn, id_unidad: int, paso: str, accion: str = "Ciclo finalizado"):
    ciclo = get_ciclo_activo(conn, id_unidad, paso)
    if not ciclo:
        return False, "No hay ciclo activo."

    dt_inicio = datetime.strptime(ciclo["inicio"], "%Y-%m-%dT%H:%M:%SZ")
    dur_total = int((datetime.utcnow() - dt_inicio).total_seconds())

    paused_total = ciclo["paused_total_s"] or 0
    if ciclo["estado"] == "paused" and ciclo["paused_at"]:
        dt_paused = datetime.strptime(ciclo["paused_at"], "%Y-%m-%dT%H:%M:%SZ")
        paused_total += int((datetime.utcnow() - dt_paused).total_seconds())

    duracion = max(0, dur_total - paused_total)

    conn.execute("""
        UPDATE procesos_ciclos
        SET fin=?, duracion_s=?
        WHERE id=?
    """, (ahora_iso(), duracion, ciclo["id"]))

    # Para ver_paso (si usas unidades.fecha_fin)
    conn.execute("""
        UPDATE unidades
        SET fecha_fin = ?
        WHERE id=?
    """, (now_str(), id_unidad))

    # (opcional) guardar en historial
    try:
        conn.execute("""
            UPDATE historial
            SET accion=?, duracion_segundos=?
            WHERE id_unidad=? AND paso=?
            ORDER BY id DESC LIMIT 1
        """, (accion, duracion, id_unidad, paso))
    except Exception:
        pass

    return True, duracion


############################# FECHA Y HORA FIN ####################################
############################# FECHA Y HORA FIN ####################################

#***
#***

############################# RUTAS LCVD INICIO ###################################
############################# RUTAS LCVD INICIO ###################################

#////////////////////////Rutas LCVD Multilotes///////////////////
from datetime import datetime, timezone

MAX_BINES_LCVD = 42

def _hay_ciclo_lcvd_activo(conn) -> bool:
    row = conn.execute("""
        SELECT 1
        FROM lcvd_ciclos
        WHERE paso='LCVD' AND fin IS NULL
        LIMIT 1
    """).fetchone()
    return bool(row)


from datetime import datetime, timezone

@app.route("/lcvd/registrar-multi", methods=["GET", "POST"])
@requiere_niveles('Supervisor', 'Administrador', 'Line Leader', 'Operador')
def lcvd_registrar_multi():

    # Bloqueo: si hay ciclo LCVD activo => no permitir registrar nada
    with get_db_connection() as conn:
        if _hay_ciclo_lcvd_activo(conn):
            flash("No puedes registrar nuevas órdenes en LCVD: hay un ciclo corriendo.", "warning")
            return redirect(url_for("ver_paso", nombre_paso="LCVD"))

    if request.method == "GET":
        session.pop("lcvd_batch_pendiente", None)
        session.pop("lcvd_bines_scan_batch", None)
        session.pop("lcvd_batch_idx", None)
        session.pop("lcvd_bines_ok_batch", None)
        session.pop("lcvd_bines_confirmados", None)
        session.pop("bines_scan_pendiente_batch", None)

        return render_template(
            "registrar_unidad_lcvd_multi.html",
            paso="LCVD",
            sizes=SIZES,
            max_bines=MAX_BINES_LCVD
        )

    # =========================
    # POST: leer listas
    # =========================
    lotes   = [(x or "").strip() for x in request.form.getlist("numero_lote[]")]
    ordenes = [(x or "").strip() for x in request.form.getlist("numero_orden[]")]
    turnos  = [(x or "").strip() for x in request.form.getlist("turno[]")]
    fams    = [(x or "").strip() for x in request.form.getlist("familia[]")]
    emps    = [(x or "").strip() for x in request.form.getlist("empaque[]")]
    sizes_  = [(x or "").strip() for x in request.form.getlist("size[]")]
    bines_s = [(x or "").strip() for x in request.form.getlist("bines[]")]

    n = max(len(lotes), len(ordenes), len(turnos), len(fams), len(emps), len(sizes_), len(bines_s))
    if n <= 0:
        flash("No hay órdenes para registrar.", "danger")
        return redirect(url_for("lcvd_registrar_multi"))
    
    usuario = session.get("nombre", "RFID_USER")
    nivel   = session.get("nivel", "Operador")

    def pad(lst):
        return lst + [""] * (n - len(lst))
    lotes, ordenes, turnos, fams, emps, sizes_, bines_s = map(
        pad, [lotes, ordenes, turnos, fams, emps, sizes_, bines_s]
    )

    # =========================
    # Validación: bines y total <= MAX
    # =========================
    bines_int = []
    total_b = 0
    for i in range(n):
        try:
            bi = int(bines_s[i])
            if bi < 0:
                raise ValueError()
        except Exception:
            flash(f"Cantidad de bines inválida en la orden #{i+1}.", "danger")
            return redirect(url_for("lcvd_registrar_multi"))

        bines_int.append(bi)
        total_b += bi

    if total_b > MAX_BINES_LCVD:
        flash(f"La sumatoria de bines ({total_b}) supera el máximo permitido ({MAX_BINES_LCVD}).", "danger")
        return redirect(url_for("lcvd_registrar_multi"))

    # =========================
    # Validación: no duplicados dentro del batch
    # =========================
    seen = set()
    for i in range(n):
        key = (lotes[i], ordenes[i])
        if key in seen:
            flash(f"Orden #{i+1}: Lote/Orden repetidos dentro del batch.", "danger")
            return redirect(url_for("lcvd_registrar_multi"))
        seen.add(key)

    # =========================
    # Catálogos
    # =========================
    FAMILIAS = {"Biosyn", "Caproysn", "Maxon", "Polysorb"}

    # ✅ LCVD ahora permite venir de WIP LCVD o de Dry Cell
    pasos_previos_lcvd = [PASO_WIP_LCVD, PASO_DRY_CELL]

    pendientes = []  # aquí guardaremos {id_unidad, ...}

    with get_db_connection() as conn:
        cur = conn.cursor()

        if _hay_ciclo_lcvd_activo(conn):
            flash("No puedes registrar: un ciclo LCVD se inició mientras llenabas el formulario.", "warning")
            return redirect(url_for("ver_paso", nombre_paso="LCVD"))

        for i in range(n):
            numero_lote  = lotes[i]
            numero_orden = ordenes[i]
            turno        = turnos[i]
            familia      = fams[i]
            empaque      = emps[i]
            size         = sizes_[i]
            bines_i      = bines_int[i]

            if not all([numero_lote, numero_orden, turno, familia, empaque, size]):
                flash(f"Faltan campos en la orden #{i+1}.", "danger")
                return redirect(url_for("lcvd_registrar_multi"))

            if familia not in FAMILIAS:
                flash(f"Familia inválida en la orden #{i+1}.", "danger")
                return redirect(url_for("lcvd_registrar_multi"))

            if empaque not in EMPAQUES:
                flash(f"Empaque inválido en la orden #{i+1}.", "danger")
                return redirect(url_for("lcvd_registrar_multi"))

            if size not in SIZES:
                flash(f"Size inválido en la orden #{i+1}.", "danger")
                return redirect(url_for("lcvd_registrar_multi"))

            # Bloqueos duplicados en LCVD (ya existentes en BD)
            dup = cur.execute("""
                SELECT u.id,
                       pc.fin,
                       UPPER(COALESCE(pc.resultado,'')) as resultado
                FROM unidades u
                LEFT JOIN procesos_ciclos pc
                  ON pc.id = (
                        SELECT id
                        FROM procesos_ciclos
                        WHERE id_unidad = u.id
                          AND paso = 'LCVD'
                        ORDER BY id DESC
                        LIMIT 1
                  )
                WHERE (u.numero_lote = ? OR u.numero_orden = ?)
                  AND u.paso_actual = 'LCVD'
                LIMIT 1
            """, (numero_lote, numero_orden)).fetchone()

            if dup:
                if dup["fin"] is None:
                    flash(
                        f"Orden #{i+1}: Ya existe en LCVD y el ciclo está activo (ID {dup['id']}).",
                        "danger"
                    )
                    return redirect(url_for("lcvd_registrar_multi"))

                if dup["resultado"] == "PASS":
                    flash(
                        f"Orden #{i+1}: Ya fue procesada en LCVD correctamente (ID {dup['id']}).",
                        "danger"
                    )
                    return redirect(url_for("lcvd_registrar_multi"))

            # Buscar si ya existe en LCVD (para reintento FAIL)
            unidad_lcvd = cur.execute("""
                SELECT u.id,
                       pc.fin,
                       UPPER(COALESCE(pc.resultado,'')) as resultado
                FROM unidades u
                LEFT JOIN procesos_ciclos pc
                  ON pc.id = (
                        SELECT id
                        FROM procesos_ciclos
                        WHERE id_unidad = u.id
                          AND paso = 'LCVD'
                        ORDER BY id DESC
                        LIMIT 1
                  )
                WHERE u.numero_lote = ?
                  AND u.numero_orden = ?
                  AND u.paso_actual = 'LCVD'
                LIMIT 1
            """, (numero_lote, numero_orden)).fetchone()

            if unidad_lcvd:
                if unidad_lcvd["fin"] is None:
                    flash(f"Orden #{i+1}: Ya tiene un ciclo LCVD activo.", "danger")
                    return redirect(url_for("lcvd_registrar_multi"))

                if unidad_lcvd["resultado"] == "PASS":
                    flash(f"Orden #{i+1}: Ya fue procesada correctamente en LCVD.", "danger")
                    return redirect(url_for("lcvd_registrar_multi"))

                id_unidad = unidad_lcvd["id"]

                ciclos_previos = cur.execute("""
                    SELECT COUNT(*)
                    FROM procesos_ciclos
                    WHERE id_unidad = ?
                      AND paso = 'LCVD'
                """, (id_unidad,)).fetchone()[0]

                proximo_intento = ciclos_previos + 1

                if proximo_intento > 3:
                    flash(
                        f"Orden #{i+1}: Alcanzó el máximo de 3 ciclos permitidos en LCVD.",
                        "danger"
                    )
                    return redirect(url_for("lcvd_registrar_multi"))

                if proximo_intento == 3 and nivel not in ('Supervisor', 'Administrador'):
                    flash(
                        f"Orden #{i+1}: El tercer intento de LCVD requiere autorización "
                        f"de Supervisor o Administrador.",
                        "danger"
                    )
                    return redirect(url_for("lcvd_registrar_multi"))

                pendientes.append({
                    "id_unidad": id_unidad,
                    "numero_lote": numero_lote,
                    "numero_orden": numero_orden,
                    "turno": turno,
                    "familia": familia,
                    "empaque": empaque,
                    "size": size,
                    "bines": bines_i,
                    "paso_origen": "LCVD"
                })
                continue

            # ✅ Buscar unidad en cualquiera de los pasos permitidos
            placeholders = ",".join(["?"] * len(pasos_previos_lcvd))
            unidad_prev = cur.execute(f"""
                SELECT id, paso_actual
                FROM unidades
                WHERE numero_lote = ?
                  AND numero_orden = ?
                  AND paso_actual IN ({placeholders})
                LIMIT 1
            """, [numero_lote, numero_orden, *pasos_previos_lcvd]).fetchone()

            if not unidad_prev:
                pasos_txt = " o ".join(pasos_previos_lcvd)
                flash(f"Orden #{i+1}: No existe en ninguno de los pasos permitidos ({pasos_txt}).", "danger")
                return redirect(url_for("lcvd_registrar_multi"))

            id_unidad = unidad_prev["id"]
            paso_origen_real = unidad_prev["paso_actual"]

            ciclos_previos = cur.execute("""
                SELECT COUNT(*)
                FROM procesos_ciclos
                WHERE id_unidad = ?
                  AND paso = 'LCVD'
            """, (id_unidad,)).fetchone()[0]

            proximo_intento = ciclos_previos + 1

            if proximo_intento > 3:
                flash(
                    f"Orden #{i+1}: Alcanzó el máximo de 3 ciclos permitidos en LCVD.",
                    "danger"
                )
                return redirect(url_for("lcvd_registrar_multi"))

            if proximo_intento == 3 and nivel not in ('Supervisor', 'Administrador'):
                flash(
                    f"Orden #{i+1}: El tercer intento de LCVD requiere autorización "
                    f"de Supervisor o Administrador.",
                    "danger"
                )
                return redirect(url_for("lcvd_registrar_multi"))

            # ✅ Regla especial:
            # - Si viene de WIP LCVD: sí debe estar finalizado en PASS
            # - Si viene de Dry Cell: solo exigimos que tenga ciclo cerrado (PASS o FAIL)
            if paso_origen_real == PASO_WIP_LCVD:
                ciclo_ok = cur.execute("""
                    SELECT 1
                    FROM procesos_ciclos
                    WHERE id_unidad = ?
                    AND paso = ?
                    AND fin IS NOT NULL
                    AND UPPER(COALESCE(resultado,'')) = 'PASS'
                    ORDER BY id DESC
                    LIMIT 1
                """, (id_unidad, paso_origen_real)).fetchone()

                if not ciclo_ok:
                    flash(
                        f"Orden #{i+1}: No puedes registrar en LCVD. "
                        f"Primero debes finalizar {PASO_LABELS.get(paso_origen_real, paso_origen_real)} en PASS.",
                        "danger"
                    )
                    return redirect(url_for("ver_paso", nombre_paso=paso_origen_real))

            elif paso_origen_real == PASO_DRY_CELL:
                ciclo_cerrado = cur.execute("""
                    SELECT 1
                    FROM procesos_ciclos
                    WHERE id_unidad = ?
                    AND paso = ?
                    AND fin IS NOT NULL
                    ORDER BY id DESC
                    LIMIT 1
                """, (id_unidad, paso_origen_real)).fetchone()

                if not ciclo_cerrado:
                    flash(
                        f"Orden #{i+1}: No puedes registrar en LCVD. "
                        f"Primero debes finalizar {PASO_LABELS.get(paso_origen_real, paso_origen_real)}.",
                        "danger"
                    )
                    return redirect(url_for("ver_paso", nombre_paso=paso_origen_real))

            ok, msg = _validar_con_paso_anterior(
                cur,
                id_unidad=id_unidad,
                paso_prev=paso_origen_real,
                bines_int=bines_i,
                familia=familia,
                empaque=empaque,
                size=size,
                paso_actual="LCVD"
            )
            if not ok:
                flash(f"Orden #{i+1}: {msg}", "danger")
                return redirect(url_for("lcvd_registrar_multi"))

            pendientes.append({
                "id_unidad": id_unidad,
                "numero_lote": numero_lote,
                "numero_orden": numero_orden,
                "turno": turno,
                "familia": familia,
                "empaque": empaque,
                "size": size,
                "bines": bines_i,
                "paso_origen": paso_origen_real
            })

    session["lcvd_batch_pendiente"] = {
        "paso_anterior": "MULTI_ORIGEN",
        "pendientes": pendientes
    }
    session.pop("lcvd_bines_scan_batch", None)
    session.pop("lcvd_bines_ok_batch", None)
    session.pop("bines_scan_pendiente_batch", None)
    session["lcvd_batch_idx"] = 0

    flash("Validaciones OK. Ahora escanea los bines del batch.", "success")
    return redirect(url_for("lcvd_bines_batch"))

@app.get("/lcvd/ready-batch")
@requiere_niveles('Supervisor', 'Administrador', 'Line Leader', 'Operador')
def lcvd_ready_batch():
    data = session.get("lcvd_batch_pendiente") or {}
    pendientes = data.get("pendientes") or []

    with get_db_connection() as conn:
        if _hay_ciclo_lcvd_activo(conn):
            flash("LCVD ya tiene un ciclo corriendo.", "warning")
            return redirect(url_for("ver_paso", nombre_paso="LCVD"))

    if not pendientes:
        session.pop("lcvd_bines_ok_batch", None)
        session.pop("lcvd_rfid_ok_batch", None)
        session.pop("lcvd_unit_registered_ok", None)

        flash("No hay batch LCVD pendiente. Registra órdenes primero.", "warning")
        return redirect(url_for("ver_paso", nombre_paso="LCVD"))

    unidades = []
    for p in pendientes:
        unidades.append({
            "id": p["id_unidad"],
            "numero_lote": p["numero_lote"],
            "numero_orden": p["numero_orden"],
            "cantidad_bines": p["bines"],
            "familia": p["familia"],
            "empaque": p["empaque"],
            "size": p["size"],
        })

    total_bines = sum(int(u.get("cantidad_bines") or 0) for u in unidades)
    bines_ok = bool(session.get("lcvd_bines_ok_batch"))
    rfid_ok = bool(session.get("lcvd_rfid_ok_batch"))

    if total_bines > MAX_BINES_LCVD:
        bines_ok = False
        rfid_ok = False

    # =========================================================
    # PLC: activar UNIT_REGISTERED solo cuando el batch ya está listo
    # =========================================================


    return render_template(
        "lcvd_ready_batch.html",
        unidades=unidades,
        total_bines=total_bines,
        max_bines=MAX_BINES_LCVD,
        bines_ok=bines_ok,
        rfid_ok=rfid_ok,
        nivel_logueado=session.get("nivel")
    )

@app.post("/lcvd/start-batch")
@requiere_niveles('Supervisor', 'Administrador', 'Line Leader', 'Operador')
def lcvd_start_batch():
    data = session.get("lcvd_batch_pendiente") or {}
    pendientes = data.get("pendientes") or []

    if not pendientes:
        flash("No hay batch LCVD pendiente.", "warning")
        return redirect(url_for("ver_paso", nombre_paso="LCVD"))

    nivel = session.get('nivel', 'Operador')
    usuario = session.get('nombre', 'RFID_USER')

    # bypass solo para administrador
    admin_bypass = (request.form.get("admin_bypass") == "1")
    if admin_bypass and nivel != "Administrador":
        flash("Solo un Administrador puede iniciar con bypass RFID.", "danger")
        return redirect(url_for("lcvd_ready_batch"))

    # requisito: bines escaneados OK
    bines_ok = bool(session.get("lcvd_bines_ok_batch"))
    if not bines_ok:
        flash("Primero debes escanear y confirmar los bines del batch.", "warning")
        return redirect(url_for("lcvd_ready_batch"))

    # requisito RFID normal, excepto si es bypass de administrador
    rfid_ok = bool(session.get("lcvd_rfid_ok_batch"))
    if not admin_bypass:
        if not rfid_ok:
            flash("Primero debes verificar por RFID que todos los bins del batch estén siendo detectados.", "warning")
            return redirect(url_for("lcvd_ready_batch"))

        resultado_rfid = _comparar_bins_rfid_lcvd_batch()
        if not resultado_rfid["completo"]:
            session["lcvd_rfid_ok_batch"] = False
            faltantes_txt = ", ".join(resultado_rfid["faltantes"][:10])
            extra = " ..." if resultado_rfid["total_faltantes"] > 10 else ""
            flash(
                f"No puedes iniciar LCVD. La antena RFID no está detectando "
                f"{resultado_rfid['total_faltantes']} bin(es): {faltantes_txt}{extra}",
                "danger"
            )
            return redirect(url_for("lcvd_ready_batch"))
    else:
        flash("LCVD iniciado con bypass RFID por Administrador.", "warning")

    inicio_utc = ahora_iso()
    fecha_local = hora_local()

    ids = [p["id_unidad"] for p in pendientes]
    total_bines = sum(int(p.get("bines") or 0) for p in pendientes)
    if total_bines > MAX_BINES_LCVD:
        flash(f"La sumatoria de bines ({total_bines}) supera el máximo permitido ({MAX_BINES_LCVD}).", "danger")
        return redirect(url_for("lcvd_ready_batch"))

    with get_db_connection() as conn:
        cur = conn.cursor()

        if _hay_ciclo_lcvd_activo(conn):
            flash("Ya hay un ciclo LCVD corriendo.", "warning")
            return redirect(url_for("ver_paso", nombre_paso="LCVD"))

        for p in pendientes:
            id_unidad = p["id_unidad"]

            u = cur.execute("SELECT id, paso_actual FROM unidades WHERE id=?", (id_unidad,)).fetchone()
            if not u:
                conn.rollback()
                flash(f"Unidad {id_unidad} no encontrada.", "danger")
                return redirect(url_for("lcvd_ready_batch"))

            cur.execute("""
                UPDATE unidades
                SET paso_actual='LCVD',
                    fecha_registro=?,
                    turno=?,
                    cantidad_bines=?,
                    familia=?,
                    empaque=?,
                    size=?,
                    usuario=?,
                    nivel_usuario=?
                WHERE id=?
            """, (
                fecha_local,
                p.get("turno"),
                int(p.get("bines") or 0),
                p.get("familia"),
                p.get("empaque"),
                p.get("size"),
                usuario,
                nivel,
                id_unidad
            ))

            accion_historial = "Registro oficial LCVD (Batch Start)"
            if admin_bypass:
                accion_historial = "Registro oficial LCVD (Batch Start - Admin Bypass RFID)"

            cur.execute("""
                INSERT INTO historial
                (id_unidad, paso, usuario, nivel_usuario, fecha, accion, turno, bines, familia, empaque, size)
                VALUES (?, 'LCVD', ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                id_unidad,
                usuario,
                nivel,
                fecha_local,
                accion_historial,
                p.get("turno"),
                int(p.get("bines") or 0),
                p.get("familia"),
                p.get("empaque"),
                p.get("size")
            ))

            cur.execute("""
                INSERT INTO procesos_ciclos (id_unidad, paso, inicio, usuario, nivel_usuario)
                VALUES (?, 'LCVD', ?, ?, ?)
            """, (id_unidad, inicio_utc, usuario, nivel))

        conn.commit()

    # PLC: activar inicio real del ciclo LCVD
    try:
        ok, status = escribir_tag(TAG_LCVD_START, True)
        if not ok:
            flash(f"No se pudo activar el tag PLC (LCVD_START): {status}", "danger")
    except Exception as e:
        flash(f"Error PLC al activar LCVD_START: {e}", "danger")

    session["lcvd_running_ids"] = ids
    session["lcvd_running_inicio_utc"] = inicio_utc

    session.pop("lcvd_batch_pendiente", None)
    session.pop("lcvd_bines_ok_batch", None)
    session.pop("lcvd_rfid_ok_batch", None)
    session.pop("lcvd_unit_registered_ok", None)

    flash("Ciclo LCVD iniciado (batch).", "success")
    return redirect(url_for("lcvd_en_curso_batch"))

@app.get("/lcvd/en-curso-batch")
@requiere_niveles('Supervisor', 'Administrador', 'Line Leader', 'Operador')
def lcvd_en_curso_batch():
    with get_db_connection() as conn:
        ids = session.get("lcvd_running_ids") or session.get("lcvd_batch_ids") or []

        if not ids:
            ids = _ids_lcvd_activos(conn)
            if ids:
                session["lcvd_running_ids"] = ids

        if not ids:
            flash("No hay batch LCVD activo.", "warning")
            return redirect(url_for("ver_paso", nombre_paso="LCVD"))

        placeholders = ",".join(["?"] * len(ids))

        ciclo = conn.execute(f"""
            SELECT inicio
            FROM procesos_ciclos
            WHERE paso='LCVD' AND fin IS NULL AND id_unidad IN ({placeholders})
            ORDER BY id DESC
            LIMIT 1
        """, ids).fetchone()

        if not ciclo:
            flash("No hay ciclo LCVD activo para este batch.", "warning")
            return redirect(url_for("ver_paso", nombre_paso="LCVD"))

        rows = conn.execute(f"""
            SELECT id, numero_lote, numero_orden, cantidad_bines, turno, familia, empaque, size
            FROM unidades
            WHERE id IN ({placeholders})
            ORDER BY id DESC
        """, ids).fetchall()

        unidades = [dict(r) for r in rows]

        bines_rows = conn.execute(f"""
            SELECT id_unidad, codigo_bin
            FROM unidad_bines
            WHERE id_unidad IN ({placeholders})
              AND liberado_utc IS NULL
            ORDER BY id_unidad, asignado_utc
        """, ids).fetchall()

        mapa_bines = {}
        for r in bines_rows:
            mapa_bines.setdefault(r["id_unidad"], []).append(r["codigo_bin"])

        for u in unidades:
            u["bines_codigos"] = mapa_bines.get(u["id"], [])

    total_bines = sum(int(u.get("cantidad_bines") or 0) for u in unidades)

    return render_template(
        "lcvd_en_curso_batch.html",
        unidades=unidades,
        total_bines=total_bines,
        inicio_ciclo_utc=ciclo["inicio"],
        lcvd_paused_batch=bool(session.get("lcvd_paused_batch")),
        lcvd_paused_started_utc=session.get("lcvd_paused_started_utc"),
        lcvd_pause_total_s=int(session.get("lcvd_pause_total_s") or 0),
        fondo="fondo_12.jpg"
    )

@app.post("/lcvd/finish-batch")
@requiere_niveles('Supervisor', 'Administrador', 'Line Leader', 'Operador')
def lcvd_finish_batch():
    from datetime import datetime

    with get_db_connection() as conn:
        ids = session.get("lcvd_running_ids") or session.get("lcvd_batch_ids") or []

        if not ids:
            ids = _ids_lcvd_activos(conn)
            if ids:
                session["lcvd_running_ids"] = ids

    if not ids:
        flash("No hay batch LCVD corriendo.", "warning")
        return redirect(url_for("ver_paso", nombre_paso="LCVD"))

    try:
        ok, status = escribir_tag(TAG_LCVD_START, False)
        if not ok:
            flash(f"No se pudo desactivar el tag PLC (LCVD_START): {status}", "danger")
    except Exception as e:
        flash(f"Error PLC al desactivar LCVD_START: {e}", "danger")

    try:
        ok, status = escribir_tag(TAG_UNIT_REGISTERED, False)
        if not ok:
            flash(f"No se pudo desactivar el tag PLC (UNIT_REGISTERED): {status}", "warning")
    except Exception as e:
        flash(f"Error PLC al desactivar UNIT_REGISTERED: {e}", "warning")

    def parse_iso_z(s: str) -> datetime:
        return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ")

    fin_utc_iso = ahora_iso()

    usuario = session.get('nombre', 'RFID_USER')
    nivel   = session.get('nivel', 'Operador')
    fecha_hist = ahora_local_str()

    with get_db_connection() as conn:
        cur = conn.cursor()

        for id_unidad in ids:
            ciclo = cur.execute("""
                SELECT id, inicio
                FROM procesos_ciclos
                WHERE id_unidad=? AND paso='LCVD' AND fin IS NULL
                ORDER BY id DESC LIMIT 1
            """, (id_unidad,)).fetchone()

            if not ciclo:
                continue

            duracion_segundos = None
            try:
                inicio_dt = parse_iso_z(ciclo["inicio"])
                duracion_segundos = int((datetime.utcnow() - inicio_dt).total_seconds())
                if duracion_segundos < 0:
                    duracion_segundos = 0
            except Exception:
                duracion_segundos = None

            cur.execute("""
                UPDATE procesos_ciclos
                SET fin=?,
                    duracion_s=?,
                    resultado=?,
                    resultado_proceso=?
                WHERE id=?
            """, (
                fin_utc_iso,
                duracion_segundos,
                "PASS",
                "PASS",
                ciclo["id"]
            ))

            cur.execute("""
                INSERT INTO historial
                (id_unidad, paso, usuario, nivel_usuario, fecha, accion, duracion_segundos)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (
                id_unidad,
                "LCVD",
                usuario,
                nivel,
                fecha_hist,
                "Fin de ciclo LCVD (BATCH)",
                duracion_segundos
            ))

        conn.commit()

    session.pop("lcvd_running_ids", None)
    session.pop("lcvd_running_inicio_utc", None)
    session.pop("lcvd_batch_ids", None)
    session.pop("lcvd_unit_registered_ok", None)
    session.pop("lcvd_paused_batch", None)
    session.pop("lcvd_paused_started_utc", None)
    session.pop("lcvd_pause_total_s", None)

    flash("Ciclo LCVD finalizado (PASS) para el batch.", "success")
    return redirect(url_for("ver_paso", nombre_paso="LCVD"))

@app.post("/lcvd/abort-batch")
@requiere_niveles('Supervisor', 'Administrador', 'Line Leader', 'Operador')
def lcvd_abort_batch():
    from datetime import datetime, timezone

    if 'uid' not in session:
        flash("Debe iniciar sesión para realizar esta acción.", "danger")
        return redirect(url_for("index"))

    with get_db_connection() as conn:
        ids = session.get("lcvd_running_ids") or session.get("lcvd_batch_ids") or []

        if not ids:
            ids = _ids_lcvd_activos(conn)
            if ids:
                session["lcvd_running_ids"] = ids

    if not ids:
        flash("No hay batch LCVD corriendo.", "warning")
        return redirect(url_for("ver_paso", nombre_paso="LCVD"))

    def parse_iso_z(s: str) -> datetime:
        return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ")

    fin_utc_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    usuario = session.get("nombre", "RFID_USER")
    nivel   = session.get("nivel", "Operador")
    fecha_hist = ahora_local_str()

    with get_db_connection() as conn:
        cur = conn.cursor()
        placeholders = ",".join(["?"] * len(ids))

        any_activo = cur.execute(f"""
            SELECT 1
            FROM procesos_ciclos
            WHERE paso='LCVD' AND fin IS NULL
              AND id_unidad IN ({placeholders})
            LIMIT 1
        """, ids).fetchone()

        if not any_activo:
            flash("No hay ciclo LCVD activo para este batch.", "warning")
            return redirect(url_for("ver_paso", nombre_paso="LCVD"))

    try:
        ok, status = escribir_tag(TAG_LCVD_START, False)
        if not ok:
            flash(f"No se pudo desactivar el tag PLC (LCVD_START): {status}", "danger")
    except Exception as e:
        flash(f"Error PLC al desactivar LCVD_START: {e}", "danger")

    try:
        ok, status = escribir_tag(TAG_UNIT_REGISTERED, False)
        if not ok:
            flash(f"No se pudo desactivar el tag PLC (UNIT_REGISTERED): {status}", "warning")
    except Exception as e:
        flash(f"Error PLC al desactivar UNIT_REGISTERED: {e}", "warning")

    with get_db_connection() as conn:
        cur = conn.cursor()
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(historial)").fetchall()]

        for id_unidad in ids:
            ciclo = cur.execute("""
                SELECT id, inicio
                FROM procesos_ciclos
                WHERE id_unidad=? AND paso='LCVD' AND fin IS NULL
                ORDER BY id DESC LIMIT 1
            """, (id_unidad,)).fetchone()

            if not ciclo:
                continue

            duracion_segundos = 0
            try:
                inicio_dt = parse_iso_z(ciclo["inicio"]).replace(tzinfo=timezone.utc)
                duracion_segundos = int((datetime.now(timezone.utc) - inicio_dt).total_seconds())
                if duracion_segundos < 0:
                    duracion_segundos = 0
            except Exception:
                duracion_segundos = 0

            cur.execute("""
                UPDATE procesos_ciclos
                SET fin=?,
                    duracion_s=?,
                    resultado=?,
                    resultado_proceso=?,
                    motivo_fallo=?
                WHERE id=?
            """, (
                fin_utc_iso,
                duracion_segundos,
                "FAIL",
                "FAIL",
                "Abort ciclo LCVD (BATCH)",
                ciclo["id"]
            ))

            insert_cols = ["id_unidad", "paso", "usuario", "nivel_usuario", "fecha"]
            values      = [id_unidad, "LCVD", usuario, nivel, fecha_hist]

            if "duracion_segundos" in cols:
                insert_cols.append("duracion_segundos")
                values.append(duracion_segundos)

            if "accion" in cols:
                insert_cols.append("accion")
                values.append("Abort ciclo LCVD (BATCH)")

            if "resultado" in cols:
                insert_cols.append("resultado")
                values.append("Fail")

            sql = f"""
                INSERT INTO historial ({", ".join(insert_cols)})
                VALUES ({", ".join(["?"] * len(values))})
            """
            cur.execute(sql, values)

        conn.commit()

    session.pop("lcvd_running_ids", None)
    session.pop("lcvd_running_inicio_utc", None)
    session.pop("lcvd_batch_ids", None)
    session.pop("lcvd_unit_registered_ok", None)
    session.pop("lcvd_paused_batch", None)
    session.pop("lcvd_paused_started_utc", None)
    session.pop("lcvd_pause_total_s", None)

    flash("Ciclo LCVD ABORTADO (FAIL) para el batch.", "danger")
    return redirect(url_for("ver_paso", nombre_paso="LCVD"))

@app.post("/lcvd/resume-batch")
@requiere_niveles('Supervisor', 'Administrador', 'Line Leader', 'Operador')
def lcvd_resume_batch():
    from datetime import datetime, timezone

    with get_db_connection() as conn:
        ids = session.get("lcvd_running_ids") or session.get("lcvd_batch_ids") or []

        if not ids:
            ids = _ids_lcvd_activos(conn)
            if ids:
                session["lcvd_running_ids"] = ids

    if not ids:
        flash("No hay batch LCVD corriendo.", "warning")
        return redirect(url_for("ver_paso", nombre_paso="LCVD"))

    if not session.get("lcvd_paused_batch"):
        flash("El batch LCVD no está en pausa.", "warning")
        return redirect(url_for("lcvd_en_curso_batch"))

    try:
        pulso_tag(TAG_RESUME_LCVD)
    except Exception as e:
        flash(f"Error enviando RESUME al PLC: {e}", "warning")

    usuario = session.get("nombre", "RFID_USER")
    nivel   = session.get("nivel", "Operador")
    fecha_hist = ahora_local_str()

    with get_db_connection() as conn:
        cur = conn.cursor()
        placeholders = ",".join(["?"] * len(ids))

        any_open = cur.execute(f"""
            SELECT 1
            FROM procesos_ciclos
            WHERE paso='LCVD' AND fin IS NULL AND id_unidad IN ({placeholders})
            LIMIT 1
        """, ids).fetchone()

        if not any_open:
            flash("No hay ciclo LCVD activo para reanudar (batch).", "warning")
            return redirect(url_for("ver_paso", nombre_paso="LCVD"))

        cols = [r["name"] for r in cur.execute("PRAGMA table_info(historial)").fetchall()]

        for id_unidad in ids:
            ciclo = cur.execute("""
                SELECT id
                FROM procesos_ciclos
                WHERE id_unidad=? AND paso='LCVD' AND fin IS NULL
                ORDER BY id DESC LIMIT 1
            """, (id_unidad,)).fetchone()

            if not ciclo:
                continue

            insert_cols = ["id_unidad", "paso", "usuario", "nivel_usuario", "fecha"]
            values      = [id_unidad, "LCVD", usuario, nivel, fecha_hist]

            if "accion" in cols:
                insert_cols.append("accion")
                values.append("Reanudar ciclo LCVD (BATCH)")

            if "resultado" in cols:
                insert_cols.append("resultado")
                values.append("RESUME")

            sql = f"""
                INSERT INTO historial ({", ".join(insert_cols)})
                VALUES ({", ".join(["?"] * len(values))})
            """
            cur.execute(sql, values)

        conn.commit()

    pausa_inicio_utc = session.get("lcvd_paused_started_utc")
    total_pause_s = int(session.get("lcvd_pause_total_s") or 0)

    if pausa_inicio_utc:
        try:
            inicio_dt = datetime.strptime(
                pausa_inicio_utc, "%Y-%m-%dT%H:%M:%SZ"
            ).replace(tzinfo=timezone.utc)

            pausa_s = int((datetime.now(timezone.utc) - inicio_dt).total_seconds())
            if pausa_s < 0:
                pausa_s = 0

            total_pause_s += pausa_s
        except Exception:
            pass

    session["lcvd_pause_total_s"] = total_pause_s
    session["lcvd_paused_batch"] = False
    session.pop("lcvd_paused_started_utc", None)

    flash("Comando RESUME enviado al PLC (batch).", "success")
    return redirect(url_for("lcvd_en_curso_batch"))

@app.post("/lcvd/pause-batch")
@requiere_niveles('Supervisor', 'Administrador', 'Line Leader', 'Operador')
def lcvd_pause_batch():
    from datetime import datetime, timezone

    with get_db_connection() as conn:
        ids = session.get("lcvd_running_ids") or session.get("lcvd_batch_ids") or []

        if not ids:
            ids = _ids_lcvd_activos(conn)
            if ids:
                session["lcvd_running_ids"] = ids

    if not ids:
        flash("No hay batch LCVD corriendo.", "warning")
        return redirect(url_for("ver_paso", nombre_paso="LCVD"))

    if session.get("lcvd_paused_batch"):
        flash("El batch LCVD ya está en pausa.", "warning")
        return redirect(url_for("lcvd_en_curso_batch"))

    try:
        pulso_tag(TAG_PAUSE_LCVD)
    except Exception as e:
        flash(f"Error enviando PAUSE al PLC: {e}", "warning")

    usuario = session.get("nombre", "RFID_USER")
    nivel   = session.get("nivel", "Operador")
    fecha_hist = ahora_local_str()
    pausa_inicio_utc = ahora_iso()

    with get_db_connection() as conn:
        cur = conn.cursor()
        placeholders = ",".join(["?"] * len(ids))

        any_open = cur.execute(f"""
            SELECT 1
            FROM procesos_ciclos
            WHERE paso='LCVD' AND fin IS NULL AND id_unidad IN ({placeholders})
            LIMIT 1
        """, ids).fetchone()

        if not any_open:
            flash("No hay ciclo LCVD activo para pausar (batch).", "warning")
            return redirect(url_for("ver_paso", nombre_paso="LCVD"))

        cols = [r["name"] for r in cur.execute("PRAGMA table_info(historial)").fetchall()]

        for id_unidad in ids:
            ciclo = cur.execute("""
                SELECT id
                FROM procesos_ciclos
                WHERE id_unidad=? AND paso='LCVD' AND fin IS NULL
                ORDER BY id DESC LIMIT 1
            """, (id_unidad,)).fetchone()

            if not ciclo:
                continue

            insert_cols = ["id_unidad", "paso", "usuario", "nivel_usuario", "fecha"]
            values      = [id_unidad, "LCVD", usuario, nivel, fecha_hist]

            if "accion" in cols:
                insert_cols.append("accion")
                values.append("Pausar ciclo LCVD (BATCH)")

            if "resultado" in cols:
                insert_cols.append("resultado")
                values.append("PAUSE")

            sql = f"""
                INSERT INTO historial ({", ".join(insert_cols)})
                VALUES ({", ".join(["?"] * len(values))})
            """
            cur.execute(sql, values)

        conn.commit()

    session["lcvd_paused_batch"] = True
    session["lcvd_paused_started_utc"] = pausa_inicio_utc

    flash("Comando PAUSE enviado al PLC (batch).", "warning")
    return redirect(url_for("lcvd_en_curso_batch"))

@app.get("/lcvd/bines-batch")
@requiere_niveles('Supervisor', 'Administrador', 'Line Leader', 'Operador')
def lcvd_bines_batch():
    data = session.get("lcvd_batch_pendiente") or {}
    pendientes = data.get("pendientes") or []

    if not pendientes:
        flash("No hay batch LCVD pendiente. Registra órdenes primero.", "warning")
        return redirect(url_for("ver_paso", nombre_paso="LCVD"))

    requerido = sum(int(p.get("bines") or 0) for p in pendientes)
    asignados = session.get("lcvd_bines_scan_batch", [])
    total_scan = len(asignados)
    completo = total_scan >= requerido

    batch_total = len(pendientes)

    batch_resumen = []
    for idx, p in enumerate(pendientes, start=1):
        batch_resumen.append({
            "idx": idx,
            "id_unidad": p.get("id_unidad"),
            "numero_lote": p.get("numero_lote"),
            "numero_orden": p.get("numero_orden"),
            "turno": p.get("turno"),
            "familia": p.get("familia"),
            "empaque": p.get("empaque"),
            "size": p.get("size"),
            "bines": int(p.get("bines") or 0),
        })

    unidad_fake = {
        "id": "BATCH",
        "numero_lote": pendientes[0].get("numero_lote", ""),
        "numero_orden": f"{batch_total} órdenes"
    }

    return render_template(
        "aireacion_bines.html",
        unidad=unidad_fake,
        paso="LCVD",
        requerido=requerido,
        asignados=asignados,
        total_scan=total_scan,
        completo=completo,
        modo_pendiente=True,
        batch_total=batch_total,
        batch_idx=1,
        batch_resumen=batch_resumen,
        es_lcvd_batch=True
    )

@app.post("/lcvd/bines-batch/scan")
@requiere_niveles('Supervisor', 'Administrador', 'Line Leader', 'Operador')
def lcvd_bines_batch_scan():
    payload = request.get_json(silent=True) or {}
    codigo = (payload.get("codigo") or "").strip()
    if not codigo:
        return jsonify({"ok": False, "msg": "Código vacío."}), 400

    data = session.get("lcvd_batch_pendiente") or {}
    pendientes = data.get("pendientes") or []
    if not pendientes:
        return jsonify({"ok": False, "msg": "No hay batch pendiente."}), 400

    requerido = sum(int(p.get("bines") or 0) for p in pendientes)
    asignados = session.get("lcvd_bines_scan_batch", [])

    if codigo in asignados:
        return jsonify({"ok": False, "msg": f"Bin repetido: {codigo}", "asignados": asignados, "requerido": requerido}), 409

    if len(asignados) >= requerido:
        return jsonify({"ok": False, "msg": "Ya completaste la cantidad requerida.", "asignados": asignados, "requerido": requerido}), 409

    ids = [p["id_unidad"] for p in pendientes]
    placeholders = ",".join(["?"] * len(ids))

    with get_db_connection() as conn:
        rows = conn.execute(f"""
            SELECT codigo_bin
            FROM unidad_bines
            WHERE paso = ?
              AND id_unidad IN ({placeholders})
        """, [PASO_ALEACION] + ids).fetchall()

    bines_validos = {r["codigo_bin"] for r in rows}

    if codigo not in bines_validos:
        return jsonify({
            "ok": False,
            "msg": f"Bin inválido: {codigo}. Debe pertenecer a los bines de {PASO_ALEACION} del batch.",
            "asignados": asignados,
            "requerido": requerido,
            "completo": (len(asignados) >= requerido)
        }), 409

    asignados.append(codigo)
    session["lcvd_bines_scan_batch"] = asignados

    return jsonify({
        "ok": True,
        "msg": f"Bin validado: {codigo}",
        "asignados": asignados,
        "requerido": requerido,
        "completo": (len(asignados) >= requerido)
    })

@app.post("/lcvd/bines-batch/confirmar")
@requiere_niveles('Supervisor', 'Administrador', 'Line Leader', 'Operador')
def lcvd_bines_batch_confirmar():
    data = session.get("lcvd_batch_pendiente") or {}
    pendientes = data.get("pendientes") or []
    if not pendientes:
        flash("No hay batch pendiente.", "warning")
        return redirect(url_for("ver_paso", nombre_paso="LCVD"))

    requerido = sum(int(p.get("bines") or 0) for p in pendientes)
    asignados = session.get("lcvd_bines_scan_batch", [])

    if len(asignados) < requerido:
        flash(f"Faltan bines: {len(asignados)}/{requerido}.", "warning")
        return redirect(url_for("lcvd_bines_batch"))

    session["lcvd_bines_ok_batch"] = True
    session["lcvd_rfid_ok_batch"] = False
    flash("Bines validados para todo el batch. Listo para iniciar LCVD.", "success")
    return redirect(url_for("lcvd_ready_batch"))

@app.post("/lcvd/cancel-batch")
@requiere_niveles('Supervisor', 'Administrador', 'Line Leader', 'Operador')
def lcvd_cancel_batch():
    # Batch pendiente / corriendo
    session.pop("lcvd_batch_pendiente", None)
    session.pop("lcvd_batch_ids", None)
    session.pop("lcvd_running_ids", None)
    session.pop("lcvd_running_inicio_utc", None)

    # Escaneo y validaciones del batch
    session.pop("lcvd_batch_idx", None)
    session.pop("lcvd_bines_scan_batch", None)
    session.pop("lcvd_bines_ok_batch", None)
    session.pop("lcvd_bines_confirmados", None)

    # Compatibilidad con claves viejas o auxiliares
    session.pop("bines_scan_pendiente_batch", None)
    session.pop("registro_pendiente", None)
    session.pop("bines_scan_pendiente", None)

    flash("Batch LCVD cancelado. Sesión limpiada correctamente.", "info")
    return redirect(url_for("ver_paso", nombre_paso="LCVD"))

@app.get("/lcvd/en-curso/<int:id_unidad>")
@requiere_niveles('Supervisor', 'Administrador', 'Line Leader', 'Operador')
def lcvd_en_curso_unidad(id_unidad):
    with get_db_connection() as conn:
        unidad = conn.execute("""
            SELECT id, numero_lote, numero_orden, cantidad_bines, turno, familia, empaque, size
            FROM unidades
            WHERE id = ?
              AND paso_actual = 'LCVD'
        """, (id_unidad,)).fetchone()

        if not unidad:
            flash("La unidad no está actualmente en LCVD.", "warning")
            return redirect(url_for("ver_paso", nombre_paso="LCVD"))

        ciclo = conn.execute("""
            SELECT inicio
            FROM procesos_ciclos
            WHERE paso = 'LCVD'
              AND id_unidad = ?
              AND fin IS NULL
            ORDER BY id DESC
            LIMIT 1
        """, (id_unidad,)).fetchone()

        if not ciclo:
            flash("No hay ciclo LCVD activo para esta unidad.", "warning")
            return redirect(url_for("ver_paso", nombre_paso="LCVD"))

        bines_rows = conn.execute("""
            SELECT codigo_bin
            FROM unidad_bines
            WHERE id_unidad = ?
              AND liberado_utc IS NULL
            ORDER BY asignado_utc
        """, (id_unidad,)).fetchall()

    unidad = dict(unidad)
    unidad["bines_codigos"] = [r["codigo_bin"] for r in bines_rows]

    return render_template(
        "lcvd_en_curso_batch.html",
        unidades=[unidad],
        total_bines=int(unidad.get("cantidad_bines") or 0),
        inicio_ciclo_utc=ciclo["inicio"],
        fondo="fondo_12.jpg"
    )
#Funciones extras para lector de antena RFID INICIO

def _lcvd_batch_bins_esperados():
    data = session.get("lcvd_batch_pendiente") or {}
    pendientes = data.get("pendientes") or []

    if not pendientes:
        return []

    ids = [p["id_unidad"] for p in pendientes]
    if not ids:
        return []

    with get_db_connection() as conn:
        placeholders = ",".join(["?"] * len(ids))
        rows = conn.execute(f"""
            SELECT codigo_bin
            FROM unidad_bines
            WHERE paso = ?
              AND id_unidad IN ({placeholders})
        """, [PASO_ALEACION] + ids).fetchall()

    return [_normalizar_tag_rfid(r["codigo_bin"]) for r in rows]


def _comparar_bins_rfid_lcvd_batch():
    esperados = _lcvd_batch_bins_esperados()

    with bins_rfid_lock:
        detectados = set(bins_rfid_tags_vistos)

    esperados_set = set(_normalizar_tag_rfid(x) for x in esperados)

    presentes = sorted(list(esperados_set & detectados))
    faltantes = sorted(list(esperados_set - detectados))

    return {
        "esperados": sorted(list(esperados_set)),
        "presentes": presentes,
        "faltantes": faltantes,
        "total_esperados": len(esperados_set),
        "total_presentes": len(presentes),
        "total_faltantes": len(faltantes),
        "completo": len(faltantes) == 0
    }

@app.get("/lcvd/verificar-rfid-batch")
@requiere_niveles('Supervisor', 'Administrador', 'Line Leader', 'Operador')
def lcvd_verificar_rfid_batch():

    data = session.get("lcvd_batch_pendiente") or {}
    pendientes = data.get("pendientes") or []

    if not pendientes:
        session["lcvd_rfid_ok_batch"] = False
        session["lcvd_unit_registered_ok"] = False

        try:
            escribir_tag(TAG_UNIT_REGISTERED, False)
        except Exception:
            pass

        return jsonify({
            "ok": False,
            "msg": "No hay batch LCVD pendiente."
        }), 400

    resultado = _comparar_bins_rfid_lcvd_batch()

    with bins_rfid_lock:
        connected = bins_rfid_status.get("connected")
        last_error = bins_rfid_status.get("last_error")
        total_tags = len(bins_rfid_tags_vistos)

    if not connected and total_tags == 0:
        session["lcvd_rfid_ok_batch"] = False
        session["lcvd_unit_registered_ok"] = False

        try:
            escribir_tag(TAG_UNIT_REGISTERED, False)
        except Exception:
            pass

        return jsonify({
            "ok": False,
            "msg": f"El lector RFID de bins no está conectado o no está recibiendo tags. Error: {last_error or 'sin datos'}",
            "connected": connected,
            "last_error": last_error,
            "total_tags": total_tags
        }), 400

    completo = bool(resultado["completo"])
    session["lcvd_rfid_ok_batch"] = completo

    if completo:
        if not session.get("lcvd_unit_registered_ok"):
            try:
                ok, status = escribir_tag(TAG_UNIT_REGISTERED, True)
                if ok:
                    session["lcvd_unit_registered_ok"] = True
                else:
                    session["lcvd_unit_registered_ok"] = False
                    return jsonify({
                        "ok": False,
                        "msg": f"No se pudo activar el tag PLC (UNIT_REGISTERED): {status}",
                        "connected": connected,
                        "last_error": last_error,
                        "total_tags": total_tags,
                        **resultado
                    }), 500
            except Exception as e:
                session["lcvd_unit_registered_ok"] = False
                return jsonify({
                    "ok": False,
                    "msg": f"Error PLC al activar UNIT_REGISTERED: {e}",
                    "connected": connected,
                    "last_error": last_error,
                    "total_tags": total_tags,
                    **resultado
                }), 500

        msg = "Todos los bins del batch están siendo detectados por la antena RFID."
    else:
        session["lcvd_unit_registered_ok"] = False

        try:
            escribir_tag(TAG_UNIT_REGISTERED, False)
        except Exception:
            pass

        msg = f"Faltan {resultado['total_faltantes']} bin(es) por detectar."

    return jsonify({
        "ok": True,
        "msg": msg,
        "connected": connected,
        "last_error": last_error,
        "total_tags": total_tags,
        **resultado
    })

#Funcion extra para lector de antena RFID FIN

def _get_prev_value(cur, id_unidad: int, paso_prev: str, col_hist: str, col_unidad: str):
    """
    Devuelve el valor 'previo' buscando primero en historial (última fila del paso_prev),
    y si viene NULL, cae a unidades.
    """
    row = cur.execute(f"""
        SELECT
          COALESCE(
            (SELECT h.{col_hist}
             FROM historial h
             WHERE h.id_unidad = ? AND h.paso = ?
             ORDER BY h.id DESC
             LIMIT 1),
            (SELECT u.{col_unidad}
             FROM unidades u
             WHERE u.id = ?)
          ) AS v
    """, (id_unidad, paso_prev, id_unidad)).fetchone()
    return row["v"] if row else None

def _validar_con_paso_anterior(cur, id_unidad: int, paso_prev: str,
                              bines_int: int, familia: str, empaque: str, size: str,
                              paso_actual: str):
    """
    Replica las validaciones de tu registrar_unidad original cuando hay paso_anterior:
    - bines iguales
    - familia igual
    - empaque igual
    - size igual
    - (opcional LCVD) verificar bines asignados en Aireación
    """

    # =========================================================
    # REGLA ESPECIAL:
    # Para pasos posteriores a LCVD, la unidad solo puede avanzar
    # si el último ciclo LCVD terminó en PASS.
    # Si agotó 3 intentos y nunca logró PASS, queda bloqueada.
    # =========================================================
    pasos_despues_de_lcvd = {PASO_HOLDING_CHAMBER, PASO_UPS}

    if paso_actual in pasos_despues_de_lcvd:
        ultimo_lcvd = _ultimo_resultado_lcvd(cur, id_unidad)
        ciclos_lcvd = _cantidad_ciclos_lcvd(cur, id_unidad)

        if not ultimo_lcvd:
            return False, "No puedes continuar. La unidad no tiene ciclos registrados en LCVD."

        # Si hay ciclo abierto todavía
        if ultimo_lcvd["fin"] is None:
            return False, "No puedes continuar. La unidad todavía tiene un ciclo LCVD en curso."

        # Si el último no fue PASS, bloquear
        if ultimo_lcvd["resultado"] != "PASS":
            if ciclos_lcvd >= 3:
                return False, (
                    "No puedes continuar. La unidad agotó los 3 intentos permitidos en LCVD "
                    "sin obtener PASS."
                )
            return False, "No puedes continuar. La unidad debe finalizar LCVD en PASS antes de avanzar."

    # ---- validar bines ----
    bines_prev = _get_prev_value(cur, id_unidad, paso_prev, "bines", "cantidad_bines")
    if bines_prev is None:
        return False, f"No se encontró la cantidad de bines del paso anterior ({paso_prev})."

    if int(bines_prev) != int(bines_int):
        return False, f"Bines no coinciden. Anterior: {bines_prev} | Actual: {bines_int}"

    # ---- validar familia ----
    familia_prev = _get_prev_value(cur, id_unidad, paso_prev, "familia", "familia")
    if not familia_prev:
        return False, f"No se encontró la familia del paso anterior ({paso_prev})."

    if (familia_prev or "").strip() != (familia or "").strip():
        return False, f"Familia no coincide. Anterior: {familia_prev} | Actual: {familia}"

    # ---- validar empaque ----
    empaque_prev = _get_prev_value(cur, id_unidad, paso_prev, "empaque", "empaque")
    if not empaque_prev:
        return False, f"No se encontró el empaque del paso anterior ({paso_prev})."

    if (empaque_prev or "").strip() != (empaque or "").strip():
        return False, f"Empaque no coincide. Anterior: {empaque_prev} | Actual: {empaque}"

    # ---- validar size ----
    size_prev = _get_prev_value(cur, id_unidad, paso_prev, "size", "size")
    if not size_prev:
        return False, f"No se encontró el Size del paso anterior ({paso_prev})."

    if (size_prev or "").strip() != (size or "").strip():
        return False, f"Size no coincide. Anterior: {size_prev} | Actual: {size}"

    # ✅ LCVD debe estar amarrado a bines de Aireación
    if paso_actual == "LCVD":
        cnt = cur.execute("""
            SELECT COUNT(*) AS c
            FROM unidad_bines
            WHERE id_unidad = ? AND paso = ?
        """, (id_unidad, PASO_ALEACION)).fetchone()

        c = int(cnt["c"] or 0) if cnt else 0
        if c <= 0:
            return False, f"No hay bines registrados en {PASO_ALEACION} para esta unidad."

        if c != int(bines_int):
            return False, f"Bines en {PASO_ALEACION} no coinciden. Aireación: {c} | LCVD: {bines_int}"

    return True, "OK"

def _validar_paso_anterior_cerrado(cur, id_unidad: int, paso_prev: str):
    """
    Valida que la unidad tenga el paso anterior culminado.
    No exige PASS aquí; solo exige que el ciclo esté cerrado.
    """
    paso_prev = (paso_prev or "").strip()

    if not paso_prev:
        return True, "OK"

    row = cur.execute("""
        SELECT id, inicio, fin, UPPER(COALESCE(resultado, '')) AS resultado
        FROM procesos_ciclos
        WHERE id_unidad = ?
          AND paso = ?
        ORDER BY id DESC
        LIMIT 1
    """, (id_unidad, paso_prev)).fetchone()

    if not row:
        return False, f"No puedes registrar en este paso. La unidad no tiene ciclo registrado en {paso_prev}."

    if row["fin"] is None:
        return False, f"No puedes registrar en este paso. La unidad aún no ha culminado {paso_prev}."

    return True, "OK"

def _pasos_previos_permitidos(paso_actual: str):
    paso_actual = (paso_actual or "").strip()

    if paso_actual == "LCVD":
        return [PASO_WIP_LCVD, PASO_DRY_CELL]

    if paso_actual == "UPS":
        return [PASO_HOLDING_CHAMBER, "LCVD"]

    if paso_actual in PASOS:
        idx = PASOS.index(paso_actual)
        if idx > 0:
            return [PASOS[idx - 1]]

    return []

def _buscar_unidad_en_pasos_previos(cur, numero_lote, numero_orden, pasos_previos):
    pasos_previos = [p for p in (pasos_previos or []) if p]
    if not pasos_previos:
        return None

    placeholders = ",".join(["?"] * len(pasos_previos))

    row = cur.execute(f"""
        SELECT id, paso_actual
        FROM unidades
        WHERE numero_lote = ?
          AND numero_orden = ?
          AND paso_actual IN ({placeholders})
        LIMIT 1
    """, [numero_lote, numero_orden, *pasos_previos]).fetchone()

    return row
############################ RUTAS LCVD FIN ###################################
############################# RUTAS LCVD FIN ###################################

#***
#***

############################# RUTAS UPS INICIO ###################################
############################# RUTAS UPS INICIO ###################################

from datetime import datetime, timezone

def _parse_iso_utc(s: str):
    if not s:
        return None
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)

def _ups_autofail_bins(conn, id_unidad):
    now_utc = datetime.now(timezone.utc)

    activos = conn.execute("""
        SELECT id, inicio_utc, codigo_bin
        FROM ups_bines_ciclos
        WHERE id_unidad = ?
          AND fin_utc IS NULL
          AND inicio_utc IS NOT NULL
    """, (id_unidad,)).fetchall()

    for c in activos:
        inicio_dt = _parse_iso_utc(c["inicio_utc"])
        if not inicio_dt:
            continue

        dur_s = int((now_utc - inicio_dt).total_seconds())
        if dur_s >= UPS_MAX_BIN_SECONDS:
            fin_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")

            conn.execute("""
                UPDATE ups_bines_ciclos
                SET fin_utc = ?,
                    duracion_s = ?,
                    resultado = 'FAIL',
                    motivo_fallo = 'Excedió tiempo máximo (60 minutos).'
                WHERE id = ?
            """, (fin_iso, dur_s, c["id"]))

    conn.commit()

@app.post("/ups/scan/<int:id_unidad>")
@requiere_niveles('Supervisor', 'Administrador', 'Line Leader', 'Operador')
def ups_scan_bin(id_unidad):

    if 'uid' not in session:
        flash("Debe iniciar sesión.", "danger")
        return redirect(url_for("index"))

    codigo_bin = (request.form.get("codigo_bin") or "").strip().upper()
    if not codigo_bin:
        flash("Debe escanear un BIN válido.", "danger")
        return redirect(url_for("ups_ready", id_unidad=id_unidad))

    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    with get_db_connection() as conn:

        unidad = conn.execute("""
            SELECT id, paso_actual
            FROM unidades
            WHERE id = ?
        """, (id_unidad,)).fetchone()

        if not unidad:
            flash("Unidad no encontrada.", "danger")
            return redirect(url_for("dashboard"))

        if unidad["paso_actual"] != PASO_UPS:
            flash("La unidad no está en UPS.", "danger")
            return redirect(url_for("ver_paso", nombre_paso=PASO_UPS))

        # Validar que ese bin pertenece a esta unidad
        pertenece = conn.execute("""
            SELECT 1
            FROM unidad_bines
            WHERE id_unidad = ?
              AND codigo_bin = ?
              AND liberado_utc IS NULL
            LIMIT 1
        """, (id_unidad, codigo_bin)).fetchone()

        if not pertenece:
            flash(f"El BIN {codigo_bin} no pertenece a esta unidad.", "danger")
            return redirect(url_for("ups_ready", id_unidad=id_unidad))

        # Verificar si el bin ya tiene un ciclo abierto
        ciclo_activo = conn.execute("""
            SELECT id, inicio_utc
            FROM ups_bines_ciclos
            WHERE id_unidad = ?
              AND codigo_bin = ?
              AND fin_utc IS NULL
            ORDER BY id DESC
            LIMIT 1
        """, (id_unidad, codigo_bin)).fetchone()

        # CASO 1: no hay ciclo abierto -> iniciar
        if not ciclo_activo:
            # Evitar reproceso de bin ya finalizado
            ya_finalizado = conn.execute("""
                SELECT 1
                FROM ups_bines_ciclos
                WHERE id_unidad = ?
                  AND codigo_bin = ?
                  AND fin_utc IS NOT NULL
                LIMIT 1
            """, (id_unidad, codigo_bin)).fetchone()

            if ya_finalizado:
                flash(f"El BIN {codigo_bin} ya fue procesado y no puede iniciarse de nuevo.", "warning")
                return redirect(url_for("ups_ready", id_unidad=id_unidad))

            conn.execute("""
                INSERT INTO ups_bines_ciclos
                (id_unidad, codigo_bin, inicio_utc)
                VALUES (?, ?, ?)
            """, (id_unidad, codigo_bin, now_iso))

            conn.commit()

            flash(f"BIN {codigo_bin} iniciado correctamente.", "success")
            return redirect(url_for("ups_ready", id_unidad=id_unidad))

        # CASO 2: hay ciclo abierto -> finalizar
        inicio_dt = _parse_iso_utc(ciclo_activo["inicio_utc"])
        dur_s = 0

        if inicio_dt:
            dur_s = int((now_dt - inicio_dt).total_seconds())
            if dur_s < 0:
                dur_s = 0

        resultado = "PASS"
        motivo = None

        if dur_s >= UPS_MAX_BIN_SECONDS:
            resultado = "FAIL"
            motivo = "Excedió tiempo máximo (60 minutos)."

        conn.execute("""
            UPDATE ups_bines_ciclos
            SET fin_utc = ?,
                duracion_s = ?,
                resultado = ?,
                motivo_fallo = ?
            WHERE id = ?
        """, (now_iso, dur_s, resultado, motivo, ciclo_activo["id"]))

        conn.commit()

    if resultado == "PASS":
        flash(f"BIN {codigo_bin} finalizado correctamente (PASS).", "success")
    else:
        flash(f"BIN {codigo_bin} finalizado en FAIL: {motivo}", "danger")

    return redirect(url_for("ups_ready", id_unidad=id_unidad))

@app.post("/ups/abort-bin/<int:id_unidad>")
@requiere_niveles('Supervisor', 'Administrador', 'Line Leader', 'Operador')
def ups_abort_bin(id_unidad):

    if 'uid' not in session:
        flash("Debe iniciar sesión.", "danger")
        return redirect(url_for("index"))

    codigo_bin = (request.form.get("codigo_bin") or "").strip().upper()
    if not codigo_bin:
        flash("BIN inválido.", "danger")
        return redirect(url_for("ups_ready", id_unidad=id_unidad))

    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    with get_db_connection() as conn:

        ciclo_activo = conn.execute("""
            SELECT id, inicio_utc
            FROM ups_bines_ciclos
            WHERE id_unidad = ?
              AND codigo_bin = ?
              AND fin_utc IS NULL
            ORDER BY id DESC
            LIMIT 1
        """, (id_unidad, codigo_bin)).fetchone()

        if not ciclo_activo:
            flash(f"No hay ciclo activo para el BIN {codigo_bin}.", "warning")
            return redirect(url_for("ups_ready", id_unidad=id_unidad))

        inicio_dt = _parse_iso_utc(ciclo_activo["inicio_utc"])
        dur_s = 0

        if inicio_dt:
            dur_s = int((now_dt - inicio_dt).total_seconds())
            if dur_s < 0:
                dur_s = 0

        conn.execute("""
            UPDATE ups_bines_ciclos
            SET fin_utc = ?,
                duracion_s = ?,
                resultado = 'FAIL',
                motivo_fallo = 'Abortado manualmente.'
            WHERE id = ?
        """, (now_iso, dur_s, ciclo_activo["id"]))

        conn.commit()

    flash(f"BIN {codigo_bin} abortado (FAIL).", "danger")
    return redirect(url_for("ups_ready", id_unidad=id_unidad))

@app.post("/ups/finish-orden/<int:id_unidad>")
@requiere_niveles('Supervisor', 'Administrador', 'Line Leader', 'Operador')
def ups_finish_orden(id_unidad):
    from datetime import datetime, timezone

    if 'uid' not in session:
        flash("Debe iniciar sesión.", "danger")
        return redirect(url_for("index"))

    usuario = session.get("nombre", "RFID_USER")
    nivel   = session.get("nivel", "Operador")
    fecha_hist = ahora_local_str()
    fin_utc_iso = ahora_iso()

    with get_db_connection() as conn:
        cur = conn.cursor()

        unidad = cur.execute("""
            SELECT id, cantidad_bines, paso_actual
            FROM unidades
            WHERE id = ?
        """, (id_unidad,)).fetchone()

        if not unidad:
            flash("Unidad no encontrada.", "danger")
            return redirect(url_for("dashboard"))

        if unidad["paso_actual"] != PASO_UPS:
            flash("La unidad no está en UPS.", "danger")
            return redirect(url_for("ver_paso", nombre_paso=PASO_UPS))

        # Bines asignados actualmente a la unidad
        bines_rows = cur.execute("""
            SELECT codigo_bin
            FROM unidad_bines
            WHERE id_unidad = ?
              AND liberado_utc IS NULL
            ORDER BY asignado_utc
        """, (id_unidad,)).fetchall()

        bines_asignados = [r["codigo_bin"] for r in bines_rows]
        total_asignados = len(bines_asignados)

        if total_asignados == 0:
            flash("Esta unidad no tiene bines asignados.", "danger")
            return redirect(url_for("ups_ready", id_unidad=id_unidad))

        finalizados = cur.execute("""
            SELECT COUNT(DISTINCT codigo_bin) AS n
            FROM ups_bines_ciclos
            WHERE id_unidad = ?
              AND fin_utc IS NOT NULL
        """, (id_unidad,)).fetchone()

        n_finalizados = int(finalizados["n"] or 0)

        if n_finalizados < total_asignados:
            flash(
                f"No puedes finalizar UPS. Faltan {total_asignados - n_finalizados} bin(es) por procesar.",
                "danger"
            )
            return redirect(url_for("ups_ready", id_unidad=id_unidad))

        # Resultado final según bins
        any_fail = cur.execute("""
            SELECT 1
            FROM ups_bines_ciclos
            WHERE id_unidad = ?
              AND fin_utc IS NOT NULL
              AND UPPER(COALESCE(resultado,'')) = 'FAIL'
            LIMIT 1
        """, (id_unidad,)).fetchone()

        resultado_final = "FAIL" if any_fail else "PASS"
        motivo_final = "Uno o más bines fallaron en UPS." if any_fail else None

        # Buscar ciclo activo UPS en procesos_ciclos
        ciclo = cur.execute("""
            SELECT id, inicio
            FROM procesos_ciclos
            WHERE id_unidad = ?
              AND paso = ?
              AND fin IS NULL
            ORDER BY id DESC
            LIMIT 1
        """, (id_unidad, PASO_UPS)).fetchone()

        if not ciclo:
            flash("No hay ciclo UPS activo para finalizar.", "warning")
            return redirect(url_for("ups_ready", id_unidad=id_unidad))

        # Calcular duración
        duracion_segundos = None
        try:
            inicio_dt = datetime.strptime(ciclo["inicio"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            duracion_segundos = int((datetime.now(timezone.utc) - inicio_dt).total_seconds())
            if duracion_segundos < 0:
                duracion_segundos = 0
        except Exception:
            duracion_segundos = None

        # Cerrar ciclo UPS en procesos_ciclos
        cur.execute("""
            UPDATE procesos_ciclos
            SET fin = ?,
                duracion_s = ?,
                resultado = ?,
                resultado_proceso = ?,
                motivo_fallo = ?
            WHERE id = ?
        """, (
            fin_utc_iso,
            duracion_segundos,
            resultado_final,
            resultado_final,
            motivo_final,
            ciclo["id"]
        ))

        # Reflejar fecha_fin en unidades
        cur.execute("""
            UPDATE unidades
            SET fecha_fin = ?
            WHERE id = ?
        """, (now_str(), id_unidad))

        # ✅ Liberar TODOS los bins de la unidad en ambas tablas
        bins_liberados = _liberar_bines_de_unidad(conn, id_unidad)

        # Historial dinámico
        cols = [r["name"] for r in cur.execute("PRAGMA table_info(historial)").fetchall()]

        insert_cols = ["id_unidad", "paso", "usuario", "nivel_usuario", "fecha"]
        values      = [id_unidad, PASO_UPS, usuario, nivel, fecha_hist]

        if "duracion_segundos" in cols:
            insert_cols.append("duracion_segundos")
            values.append(duracion_segundos)

        if "accion" in cols:
            insert_cols.append("accion")
            values.append("Fin de ciclo UPS")

        if "resultado" in cols:
            insert_cols.append("resultado")
            values.append(resultado_final)

        sql = f"""
            INSERT INTO historial ({", ".join(insert_cols)})
            VALUES ({", ".join(["?"] * len(values))})
        """
        cur.execute(sql, values)

        conn.commit()

    if resultado_final == "PASS":
        flash(f"Ciclo UPS finalizado (PASS). Se liberaron {bins_liberados} bin(es).", "success")
    else:
        flash(f"Ciclo UPS finalizado (FAIL). Se liberaron {bins_liberados} bin(es).", "warning")

    return redirect(url_for("ver_paso", nombre_paso=PASO_UPS))

@app.get("/ups/ready/<int:id_unidad>")
@requiere_niveles('Supervisor', 'Administrador', 'Line Leader', 'Operador')
def ups_ready(id_unidad):

    if 'uid' not in session:
        flash("Debe iniciar sesión.", "danger")
        return redirect(url_for("index"))

    with get_db_connection() as conn:

        unidad = conn.execute("""
            SELECT id, numero_lote, numero_orden, cantidad_bines, paso_actual
            FROM unidades
            WHERE id = ?
        """, (id_unidad,)).fetchone()

        if not unidad:
            flash("Unidad no encontrada.", "danger")
            return redirect(url_for("dashboard"))

        if unidad["paso_actual"] != PASO_UPS:
            flash("Esta unidad no está en UPS.", "warning")
            return redirect(url_for("ver_paso", nombre_paso=PASO_UPS))

        # Auto FAIL si algún BIN se pasó del tiempo máximo
        _ups_autofail_bins(conn, id_unidad)

        # Bines asignados a esta unidad
        bines_rows = conn.execute("""
            SELECT codigo_bin
            FROM unidad_bines
            WHERE id_unidad = ?
              AND liberado_utc IS NULL
            ORDER BY asignado_utc
        """, (id_unidad,)).fetchall()

        bines_asignados = [r["codigo_bin"] for r in bines_rows]

        # Último estado de cada BIN
        ciclos = conn.execute("""
            SELECT *
            FROM ups_bines_ciclos
            WHERE id_unidad = ?
            ORDER BY id DESC
        """, (id_unidad,)).fetchall()

        ciclos = [dict(c) for c in ciclos]

        mapa_ultimo = {}
        for c in ciclos:
            bin_code = c.get("codigo_bin")
            if bin_code and bin_code not in mapa_ultimo:
                mapa_ultimo[bin_code] = c

        bines_info = []
        procesados = 0

        for b in bines_asignados:
            ciclo = mapa_ultimo.get(b)

            estado = "PENDIENTE"
            resultado = None
            duracion = None
            inicio_utc = None
            fin_utc = None
            motivo = None

            if ciclo:
                inicio_utc = ciclo.get("inicio_utc")
                fin_utc = ciclo.get("fin_utc")
                resultado = ciclo.get("resultado")
                motivo = ciclo.get("motivo_fallo")
                duracion_s = ciclo.get("duracion_s")

                if fin_utc is None and inicio_utc is not None:
                    estado = "EN_PROCESO"
                elif fin_utc is not None:
                    estado = "FINALIZADO"
                    procesados += 1

                if duracion_s is not None:
                    try:
                        duracion_s = int(duracion_s)
                        hh = duracion_s // 3600
                        mm = (duracion_s % 3600) // 60
                        ss = duracion_s % 60
                        duracion = f"{hh:02d}:{mm:02d}:{ss:02d}"
                    except Exception:
                        duracion = None

            bines_info.append({
                "codigo_bin": b,
                "estado": estado,
                "resultado": resultado,
                "inicio_utc": inicio_utc,
                "fin_utc": fin_utc,
                "duracion": duracion,
                "motivo": motivo
            })

        total_asignados = len(bines_asignados)
        faltan = max(0, total_asignados - procesados)

    return render_template(
        "ups_ready.html",
        unidad=dict(unidad),
        bines=bines_info,
        procesados=procesados,
        total=total_asignados,
        faltan=faltan,
        max_segundos=UPS_MAX_BIN_SECONDS
    )

@app.post("/ups/confirmar-bines-pendiente")
@requiere_niveles('Supervisor', 'Administrador', 'Line Leader', 'Operador')
def ups_confirmar_bines_pendiente():

    if 'uid' not in session:
        flash("Debe iniciar sesión.", "danger")
        return redirect(url_for("index"))

    data = session.get("registro_pendiente") or {}

    paso = (data.get("paso") or "").strip()
    paso_anterior = data.get("paso_anterior")
    id_unidad = data.get("id_unidad")

    if paso != "UPS":
        flash("No hay una orden UPS pendiente para continuar.", "warning")
        return redirect(url_for("ver_paso", nombre_paso="UPS"))

    if not id_unidad:
        flash("No se encontró la unidad pendiente de UPS.", "warning")
        return redirect(url_for("ver_paso", nombre_paso="UPS"))

    numero_lote = (data.get("numero_lote") or "").strip()
    numero_orden = (data.get("numero_orden") or "").strip()
    turno = (data.get("turno") or "").strip()
    bines_int = int(data.get("bines") or 0)
    familia = (data.get("familia") or "").strip()
    empaque = (data.get("empaque") or "").strip()
    size = (data.get("size") or "").strip()

    usuario = session.get("nombre", "RFID_USER")
    nivel   = session.get("nivel", "Operador")
    fecha   = hora_local()
    inicio_utc = ahora_iso()

    bines_escaneados = session.get("bines_scan_pendiente", [])

    if len(bines_escaneados) < bines_int:
        flash(f"Faltan bines por escanear: {len(bines_escaneados)}/{bines_int}.", "warning")
        return redirect(url_for("bines_pendiente", paso="UPS"))

    with get_db_connection() as conn:
        cur = conn.cursor()

        unidad = cur.execute("""
            SELECT id, paso_actual
            FROM unidades
            WHERE id = ?
            LIMIT 1
        """, (id_unidad,)).fetchone()

        if not unidad:
            flash("La unidad no existe en la base de datos.", "danger")
            return redirect(url_for("ver_paso", nombre_paso="UPS"))

        if paso_anterior and unidad["paso_actual"] != paso_anterior:
            flash(
                f"La unidad ya no está en el paso esperado ({paso_anterior}). Estado actual: {unidad['paso_actual']}.",
                "warning"
            )
            return redirect(url_for("ver_paso", nombre_paso="UPS"))

        # Mover oficialmente a UPS
        cur.execute("""
            UPDATE unidades
            SET paso_actual = ?,
                fecha_registro = ?,
                turno = ?,
                cantidad_bines = ?,
                familia = ?,
                empaque = ?,
                size = ?,
                usuario = ?,
                nivel_usuario = ?
            WHERE id = ?
        """, (
            PASO_UPS,
            fecha,
            turno,
            bines_int,
            familia,
            empaque,
            size,
            usuario,
            nivel,
            id_unidad
        ))

        # Historial de registro dinámico
        cols_hist = [r["name"] for r in cur.execute("PRAGMA table_info(historial)").fetchall()]

        insert_cols = ["id_unidad", "paso", "usuario", "nivel_usuario", "fecha"]
        values      = [id_unidad, PASO_UPS, usuario, nivel, fecha]

        if "turno" in cols_hist:
            insert_cols.append("turno")
            values.append(turno)

        if "bines" in cols_hist:
            insert_cols.append("bines")
            values.append(bines_int)

        if "familia" in cols_hist:
            insert_cols.append("familia")
            values.append(familia)

        if "empaque" in cols_hist:
            insert_cols.append("empaque")
            values.append(empaque)

        if "size" in cols_hist:
            insert_cols.append("size")
            values.append(size)

        if "accion" in cols_hist:
            insert_cols.append("accion")
            values.append("Registro oficial UPS")

        sql_hist = f"""
            INSERT INTO historial ({", ".join(insert_cols)})
            VALUES ({", ".join(["?"] * len(values))})
        """
        cur.execute(sql_hist, values)

        # Crear ciclo general UPS en procesos_ciclos
        ciclo_activo = cur.execute("""
            SELECT id
            FROM procesos_ciclos
            WHERE id_unidad = ?
              AND paso = ?
              AND fin IS NULL
            ORDER BY id DESC
            LIMIT 1
        """, (id_unidad, PASO_UPS)).fetchone()

        if not ciclo_activo:
            cur.execute("""
                INSERT INTO procesos_ciclos (id_unidad, paso, inicio, usuario, nivel_usuario)
                VALUES (?, ?, ?, ?, ?)
            """, (
                id_unidad,
                PASO_UPS,
                inicio_utc,
                usuario,
                nivel
            ))

        conn.commit()

    session.pop("registro_pendiente", None)
    session.pop("bines_scan_pendiente", None)

    flash("Bines confirmados. Unidad registrada oficialmente en UPS.", "success")
    return redirect(url_for("ups_ready", id_unidad=id_unidad))

def _liberar_bin_individual_de_unidad(conn, id_unidad, codigo_bin):
    """
    Libera un BIN específico de una unidad marcando liberado_utc.
    """
    now_utc = ahora_iso()

    conn.execute("""
        UPDATE unidad_bines
        SET liberado_utc = ?
        WHERE id_unidad = ?
          AND codigo_bin = ?
          AND liberado_utc IS NULL
    """, (now_utc, id_unidad, codigo_bin))

def _liberar_bines_de_unidad_total(conn, id_unidad):
    """
    Libera todos los bines de una unidad tanto en unidad_bines
    como en bines_catalogo.
    """
    now_utc = ahora_iso()

    # 1) Obtener los bins aún activos de la unidad
    rows = conn.execute("""
        SELECT codigo_bin
        FROM unidad_bines
        WHERE id_unidad = ?
          AND liberado_utc IS NULL
    """, (id_unidad,)).fetchall()

    codigos = [r["codigo_bin"] for r in rows]

    if not codigos:
        return 0

    # 2) Marcar liberados en unidad_bines
    conn.execute("""
        UPDATE unidad_bines
        SET liberado_utc = ?
        WHERE id_unidad = ?
          AND liberado_utc IS NULL
    """, (now_utc, id_unidad))

    # 3) Liberar en bines_catalogo
    placeholders = ",".join(["?"] * len(codigos))
    conn.execute(f"""
        UPDATE bines_catalogo
        SET
            estado = 'LIBRE',
            id_unidad = NULL,
            paso_reserva = NULL,
            reservado_utc = NULL,
            liberado_utc = ?
        WHERE codigo IN ({placeholders})
    """, [now_utc] + codigos)

    return len(codigos)
############################# RUTAS UPS FIN ###################################
############################# RUTAS UPS FIN ###################################

#***
#***

############################# RUTAS DRY CELL INICIO ###################################
############################# RUTAS DRY CELL INICIO ###################################

@app.get("/dry-cell/en-curso/<int:id_unidad>")
def dry_cell_en_curso(id_unidad):
    with get_db_connection() as conn:
        unidad = get_unidad_basica(conn, id_unidad)
        if not unidad:
            flash("Unidad no encontrada.", "danger")
            return redirect(url_for("dashboard"))

        ciclo = get_ciclo_activo(conn, id_unidad, PASO_DRY_CELL)

    return render_template(
        "dry_cell_en_curso.html",
        unidad=dict(unidad),
        paso=PASO_DRY_CELL,
        inicio_ciclo_utc=ciclo["inicio"] if ciclo else None
    )

@app.post("/dry-cell/start/<int:id_unidad>")
@requiere_niveles('Supervisor', 'Administrador', 'Line Leader', 'Operador')
def dry_cell_start(id_unidad):
    usuario = session.get("nombre", "RFID_USER")
    nivel   = session.get("nivel", "Operador")

    with get_db_connection() as conn:
        ok, info = start_ciclo(conn, id_unidad, PASO_DRY_CELL, usuario, nivel)
        if not ok:
            flash(info, "warning")
            return redirect(url_for("dry_cell_en_curso", id_unidad=id_unidad))
        conn.commit()

    flash("Ciclo Dry Cell iniciado.", "success")
    return redirect(url_for("dry_cell_en_curso", id_unidad=id_unidad))

@app.post("/dry-cell/pause/<int:id_unidad>")
@requiere_niveles('Supervisor', 'Administrador', 'Line Leader', 'Operador')
def dry_cell_pause(id_unidad):
    with get_db_connection() as conn:
        ok, msg = pause_ciclo(conn, id_unidad, PASO_DRY_CELL)
        if not ok:
            flash(msg, "warning")
        else:
            conn.commit()
            flash("Ciclo pausado.", "warning")
    return redirect(url_for("dry_cell_en_curso", id_unidad=id_unidad))

@app.post("/dry-cell/resume/<int:id_unidad>")
@requiere_niveles('Supervisor', 'Administrador', 'Line Leader', 'Operador')
def dry_cell_resume(id_unidad):
    with get_db_connection() as conn:
        ok, msg = resume_ciclo(conn, id_unidad, PASO_DRY_CELL)
        if not ok:
            flash(msg, "warning")
        else:
            conn.commit()
            flash("Ciclo reanudado.", "success")
    return redirect(url_for("dry_cell_en_curso", id_unidad=id_unidad))

@app.post("/dry-cell/abort/<int:id_unidad>")
@requiere_niveles('Supervisor', 'Administrador', 'Line Leader', 'Operador')
def dry_cell_abort(id_unidad):
    with get_db_connection() as conn:
        ok, _ = finish_ciclo(conn, id_unidad, PASO_DRY_CELL, accion="Ciclo abortado")
        if ok:
            conn.commit()
            flash("Ciclo abortado.", "danger")
        else:
            flash("No hay ciclo activo para abortar.", "warning")
    return redirect(url_for("ver_paso", nombre_paso=PASO_DRY_CELL))

@app.post("/dry-cell/finish/<int:id_unidad>")
@requiere_niveles('Supervisor', 'Administrador', 'Line Leader', 'Operador')
def dry_cell_finish(id_unidad):
    with get_db_connection() as conn:
        ok, _ = finish_ciclo(conn, id_unidad, PASO_DRY_CELL, accion="Ciclo finalizado")
        if ok:
            conn.commit()
            flash("Ciclo finalizado.", "success")
        else:
            flash("No hay ciclo activo para finalizar.", "warning")
    return redirect(url_for("ver_paso", nombre_paso=PASO_DRY_CELL))

############################# RUTAS DRY CELL FIN ###################################
############################# RUTAS DRY CELL FIN ###################################

#***
#***


############################# RUTAS WIP LCVD INICIO ###################################
############################# RUTAS WIP LCVD INICIO ###################################


@app.get("/wip_lcvd/en-curso/<int:id_unidad>")
def wip_lcvd_en_curso(id_unidad):
    paso = PASO_WIP_LCVD
    with get_db_connection() as conn:
        unidad = conn.execute("""
            SELECT id, numero_lote, numero_orden
            FROM unidades
            WHERE id=?
        """, (id_unidad,)).fetchone()

        ciclo = conn.execute("""
            SELECT id, inicio
            FROM procesos_ciclos
            WHERE id_unidad=? AND paso=? AND fin IS NULL
            ORDER BY id DESC LIMIT 1
        """, (id_unidad, paso)).fetchone()

    if not unidad:
        flash("Unidad no encontrada.", "danger")
        return redirect(url_for("ver_paso", nombre_paso=paso))

    return render_template(
        "wip_lcvd_en_curso.html",
        unidad=dict(unidad),
        paso=paso,
        inicio_ciclo_utc=(ciclo["inicio"] if ciclo else None),
    )

@app.post("/wip_lcvd/start/<int:id_unidad>")
def wip_lcvd_start(id_unidad):
    paso = PASO_WIP_LCVD
    usuario = session.get("nombre", "RFID_USER")
    nivel = session.get("nivel", "Operador")

    inicio_utc = ahora_iso()
    inicio_local = now_str()

    with get_db_connection() as conn:
        conn.execute("""
            INSERT INTO procesos_ciclos (id_unidad, paso, inicio, usuario, nivel_usuario)
            VALUES (?, ?, ?, ?, ?)
        """, (id_unidad, paso, inicio_utc, usuario, nivel))

        # para que ver_paso muestre inicio/fin/duración mientras esté en ese paso
        conn.execute("""
            UPDATE unidades
            SET fecha_inicio = ?, fecha_fin = NULL
            WHERE id = ?
        """, (inicio_local, id_unidad))

        conn.commit()

    return redirect(url_for("wip_lcvd_en_curso", id_unidad=id_unidad))

@app.post("/wip_lcvd/finish/<int:id_unidad>")
def wip_lcvd_finish(id_unidad):
    paso = PASO_WIP_LCVD  # debe ser exactamente "WIP LCVD"

    with get_db_connection() as conn:
        # 1) Cerrar ciclo (tu lógica actual)
        ok, info = _cerrar_ciclo_proceso(conn, id_unidad, paso, accion="finish")

        # 2) ✅ Asegurar RESULTADO = Pass en el último ciclo cerrado (aunque el helper no lo haga)
        if ok:
            conn.execute("""
                UPDATE procesos_ciclos
                SET resultado = 'Pass'
                WHERE id = (
                    SELECT id
                    FROM procesos_ciclos
                    WHERE id_unidad = ? AND paso = ?
                    ORDER BY id DESC
                    LIMIT 1
                )
            """, (id_unidad, paso))

        conn.commit()

    flash("Ciclo WIP LCVD finalizado (Pass)." if ok else info, "success" if ok else "warning")
    return redirect(url_for("ver_paso", nombre_paso=paso))

@app.post("/wip_lcvd/abort/<int:id_unidad>")
def wip_lcvd_abort(id_unidad):
    paso = PASO_WIP_LCVD

    with get_db_connection() as conn:
        ok, info = _cerrar_ciclo_proceso(conn, id_unidad, paso, accion="abort")
        conn.commit()

    if ok:
        flash("Ciclo WIP LCVD abortado (Fail).", "danger")
    else:
        flash(info, "warning")

    return redirect(url_for("ver_paso", nombre_paso=paso))

@app.post("/wip_lcvd/pause/<int:id_unidad>")
def wip_lcvd_pause(id_unidad):
    # Por ahora sin PLC: solo mensaje (para evitar BuildError)
    flash("Pausa WIP LCVD registrada (sin lógica aún).", "info")
    return redirect(url_for("wip_lcvd_en_curso", id_unidad=id_unidad))

@app.post("/wip_lcvd/resume/<int:id_unidad>")
def wip_lcvd_resume(id_unidad):
    flash("Reanudar WIP LCVD registrado (sin lógica aún).", "info")
    return redirect(url_for("wip_lcvd_en_curso", id_unidad=id_unidad))


############################# RUTAS WIP LCVD FIN ###################################
############################# RUTAS WIP LCVD FIN ###################################

#***
#***

############################# RUTAS HOLDING CHAMBER INICIO ###################################
############################# RUTAS HOLDING CHAMBER INICIO ###################################

@app.get("/holding_chamber/en-curso/<int:id_unidad>")
def holding_chamber_en_curso(id_unidad):
    paso = PASO_HOLDING_CHAMBER

    with get_db_connection() as conn:
        unidad = conn.execute("""
            SELECT id, numero_lote, numero_orden, temperatura_inicio_holding, temperatura_fin_holding
            FROM unidades
            WHERE id = ?
        """, (id_unidad,)).fetchone()

        if not unidad:
            flash("Unidad no encontrada.", "danger")
            return redirect(url_for("ver_paso", nombre_paso=paso))

        ciclo = conn.execute("""
            SELECT id, inicio
            FROM procesos_ciclos
            WHERE id_unidad = ? AND paso = ? AND fin IS NULL
            ORDER BY id DESC
            LIMIT 1
        """, (id_unidad, paso)).fetchone()

        inicio_ciclo_utc = None
        vencida = False
        elapsed_s = 0

        if ciclo and ciclo["inicio"]:
            inicio_ciclo_utc = ciclo["inicio"]
            try:
                inicio_dt = parse_iso_z(inicio_ciclo_utc)
                ahora_dt  = datetime.now(timezone.utc)
                elapsed_s = int((ahora_dt - inicio_dt).total_seconds())
                if elapsed_s < 0:
                    elapsed_s = 0
            except Exception:
                elapsed_s = 0

            vencida = elapsed_s > HOLDING_MAX_SECONDS

        msg_vencida = "Unidad vencida, favor procesar en LCVD nuevamente"

    return render_template(
        "holding_chamber_en_curso.html",
        paso=paso,
        unidad=dict(unidad),
        inicio_ciclo_utc=inicio_ciclo_utc,
        vencida=vencida,
        msg_vencida=msg_vencida,
        holding_max_seconds=HOLDING_MAX_SECONDS
    )

@app.post("/holding_chamber/start/<int:id_unidad>")
def holding_chamber_start(id_unidad):
    paso = PASO_HOLDING_CHAMBER
    inicio_utc = ahora_iso()

    usuario = session.get('nombre', 'RFID_USER')
    nivel   = session.get('nivel', 'Operador')

    with get_db_connection() as conn:
        existe = conn.execute("""
            SELECT id FROM procesos_ciclos
            WHERE id_unidad=? AND paso=? AND fin IS NULL
            ORDER BY id DESC LIMIT 1
        """, (id_unidad, paso)).fetchone()

        if not existe:
            conn.execute("""
                INSERT INTO procesos_ciclos (id_unidad, paso, inicio, usuario, nivel_usuario)
                VALUES (?, ?, ?, ?, ?)
            """, (id_unidad, paso, inicio_utc, usuario, nivel))
            conn.commit()

    return redirect(url_for("holding_chamber_en_curso", id_unidad=id_unidad))

@app.post("/holding_chamber/pause/<int:id_unidad>")
def holding_chamber_pause(id_unidad):
    flash("PAUSE (Holding Chamber) — pendiente de lógica de pausa real en DB.", "warning")
    return redirect(url_for("holding_chamber_en_curso", id_unidad=id_unidad))

@app.post("/holding_chamber/resume/<int:id_unidad>")
def holding_chamber_resume(id_unidad):
    flash("RESUME (Holding Chamber) — pendiente de lógica de reanudar real en DB.", "warning")
    return redirect(url_for("holding_chamber_en_curso", id_unidad=id_unidad))

@app.post("/holding_chamber/abort/<int:id_unidad>")
def holding_chamber_abort(id_unidad):
    paso = PASO_HOLDING_CHAMBER
    fin_utc = ahora_iso()

    with get_db_connection() as conn:
        ciclo = conn.execute("""
            SELECT id, inicio
            FROM procesos_ciclos
            WHERE id_unidad=? AND paso=? AND fin IS NULL
            ORDER BY id DESC LIMIT 1
        """, (id_unidad, paso)).fetchone()

        if not ciclo:
            flash("No hay ciclo activo para abortar.", "warning")
            return redirect(url_for("ver_paso", nombre_paso=paso))

        inicio_dt = datetime.strptime(ciclo["inicio"], "%Y-%m-%dT%H:%M:%SZ")
        duracion_s = int((datetime.utcnow() - inicio_dt).total_seconds())
        if duracion_s < 0:
            duracion_s = 0

        conn.execute("""
            UPDATE procesos_ciclos
            SET fin=?, duracion_s=?, resultado=?
            WHERE id=?
        """, (fin_utc, duracion_s, "Fail", ciclo["id"]))

        # (opcional pero recomendado) para que ver_paso muestre fin si lees de unidades
        conn.execute("""
            UPDATE unidades
            SET fecha_fin=?
            WHERE id=?
        """, (now_str(), id_unidad))

        conn.commit()

    flash(f"Ciclo ABORTADO en {paso} (Fail).", "danger")
    return redirect(url_for("ver_paso", nombre_paso=paso))

@app.post("/holding_chamber/finish/<int:id_unidad>")
def holding_chamber_finish(id_unidad):
    paso = PASO_HOLDING_CHAMBER
    fin_utc = ahora_iso()

    with get_db_connection() as conn:
        ciclo = conn.execute("""
            SELECT id, inicio
            FROM procesos_ciclos
            WHERE id_unidad=? AND paso=? AND fin IS NULL
            ORDER BY id DESC LIMIT 1
        """, (id_unidad, paso)).fetchone()

        if not ciclo:
            flash("No hay ciclo activo para finalizar.", "warning")
            return redirect(url_for("ver_paso", nombre_paso=paso))

        inicio_dt = datetime.strptime(ciclo["inicio"], "%Y-%m-%dT%H:%M:%SZ")
        duracion_s = int((datetime.utcnow() - inicio_dt).total_seconds())
        if duracion_s < 0:
            duracion_s = 0

        conn.execute("""
            UPDATE procesos_ciclos
            SET fin=?, duracion_s=?, resultado=?
            WHERE id=?
        """, (fin_utc, duracion_s, "Pass", ciclo["id"]))

        # (opcional pero recomendado) para que tu ver_paso muestre fin si estás leyendo de unidades
        conn.execute("""
            UPDATE unidades
            SET fecha_fin=?
            WHERE id=?
        """, (now_str(), id_unidad))

        conn.commit()

    flash(f"Ciclo finalizado en {paso} (Pass).", "success")
    return redirect(url_for("ver_paso", nombre_paso=paso))

############################# RUTAS HOLDING CHAMBER FIN ###################################
############################# RUTAS HOLDING CHAMBER FIN ###################################


@app.get("/plc/estado_control")
def plc_estado_control():
    ok_a, v_a = leer_tag(TAG_ABORT_LCVD)
    ok_p, v_p = leer_tag(TAG_PAUSE_LCVD)
    ok_r, v_r = leer_tag(TAG_RESUME_LCVD)
    return jsonify({
        "abort": v_a if ok_a else None,
        "pause": v_p if ok_p else None,
        "resume": v_r if ok_r else None
    })

def migrate_db():
    """Agrega columnas fecha_inicio y fecha_fin a unidades si no existen."""
    with sqlite3.connect(DATABASE) as conn:
        cur = conn.execute("PRAGMA table_info(unidades)")
        cols = {row[1] for row in cur.fetchall()}  # set de nombres de columnas
        if 'fecha_inicio' not in cols:
            conn.execute("ALTER TABLE unidades ADD COLUMN fecha_inicio TEXT")
        if 'fecha_fin' not in cols:
            conn.execute("ALTER TABLE unidades ADD COLUMN fecha_fin TEXT")
        conn.commit()
    print("Migración OK: columnas fecha_inicio / fecha_fin listas.")

@app.route("/bypass_login")
def bypass_login():
    # ⚠️ SOLO PARA PRUEBAS
    session['uid'] = "BYPASS123"
    session['nombre'] = "Usuario ByPass"
    session['nivel'] = "Administrador"
    flash("Login bypass activado (SOLO PARA PRUEBAS)", "warning")
    return redirect(url_for("dashboard"))



# =========================
# Main
# =========================

if __name__ == '__main__':
    init_db()
    migrate_db()
    seed_bines()
    migrate_comentarios_orden()
    migrate_unidades_aireacion_extra()
    migrate_unidades_holding_temperaturas()
    migrate_unidades_resultado_invitro()
    migrate_unidades_horas_exposicion()

    # RFID login usuarios
    t = threading.Thread(target=hilo_lector_rfid, daemon=True)
    t.start()

    # RFID bins LCVD
    iniciar_bins_rfid_background()

     # Servidor TC22R para escaneo de bins
    iniciar_tc22r_bins_background()

    app.run(host='0.0.0.0', port=5000, debug=True, use_reloader=False, threaded=True)


