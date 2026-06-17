import sqlite3
from werkzeug.security import generate_password_hash

DATABASE = 'b5_backpackaging.db'

def crear_admin():
    nombre = 'Cristopher'
    uid  = 'BDD53'  # Cambia por la contraseña que quieras
    nivel = 'Administrador'

    #hashed = generate_password_hash(uid)

    with sqlite3.connect(DATABASE) as conn:
        cursor = conn.cursor()
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS usuarios (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                nombre TEXT NOT NULL UNIQUE,
                uid  TEXT NOT NULL UNIQUE,
                nivel TEXT NOT NULL
            );
        ''')
        try:
            cursor.execute('INSERT INTO usuarios (nombre, uid, nivel) VALUES (?, ?, ?)', (nombre, uid, nivel))
            conn.commit()
            print("Usuario admin creado exitosamente.")
        except sqlite3.IntegrityError:
            print("El usuario admin ya existe.")

if __name__ == '__main__':
    crear_admin()
