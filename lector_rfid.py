import socket
import requests
import re

hostname = '192.168.1.20'
port = 10001
SERVIDOR_FLASK = 'http://localhost:5000'

try:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as client:
        client.settimeout(None)
        client.connect((hostname, port))
        print(f"Conectado a {hostname}:{port}")
        while True:
            try:
                data = client.recv(1024)
                if data:
                    texto = data.decode(errors='replace').strip()
                    matches = re.findall(r'\[([A-Za-z0-9]+)\]', texto)
                    for uid in matches:
                        print(f"Enviando UID: {uid}")
                        response = requests.post(f"{SERVIDOR_FLASK}/login_por_uid", data={'uid': uid})
                        if response.status_code == 200:
                            print("Login exitoso")
                        else:
                            print("UID no registrado")

            except Exception as e:
                print("Error al recibir datos:", e)
                break

except Exception as ex:
    print(f"Error de conexión: {ex}")
