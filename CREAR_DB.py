import sqlite3

conn = sqlite3.connect('b5_backpackaging.db')
cursor = conn.cursor()

cursor.execute('''
CREATE TABLE IF NOT EXISTS usuarios (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    nombre TEXT NOT NULL,
    uid TEXT NOT NULL UNIQUE
)
''')

cursor.execute('''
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

cursor.execute('''
CREATE TABLE IF NOT EXISTS historial (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    id_unidad INTEGER NOT NULL,
    paso TEXT NOT NULL,
    usuario TEXT NOT NULL,
    nivel_usuario TEXT NOT NULL,
    fecha TEXT NOT NULL
);
''')




# Agrega tu usuario manualmente
cursor.execute("INSERT INTO usuarios (nombre, uid) VALUES (?, ?)", ("Cristopher", "BDD53"))
cursor.execute("INSERT INTO usuarios (nombre, uid) VALUES (?, ?)", ("NH", "1A87B1"))

conn.commit()
conn.close()
print("Base de datos creada con éxito.")
