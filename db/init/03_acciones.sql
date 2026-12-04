SET NAMES utf8mb4;
-- Paso 9: acciones con aprobación humana.
-- El agente NUNCA escribe en las tablas de negocio: propone una acción que queda "pendiente"
-- y una persona la aprueba o rechaza (API /v1/acciones o botones en Slack).
USE planta;

CREATE TABLE acciones_pendientes (
  id               INT AUTO_INCREMENT PRIMARY KEY,
  tipo             VARCHAR(40)  NOT NULL DEFAULT 'cambio_estado_orden',
  orden_id         INT NOT NULL,
  estado_anterior  ENUM('planeada','en_proceso','terminada','retenida') NOT NULL,
  estado_nuevo     ENUM('planeada','en_proceso','terminada','retenida') NOT NULL,
  motivo           VARCHAR(300) NOT NULL,
  origen           VARCHAR(40)  NOT NULL DEFAULT 'agente',     -- agente | mcp | slack | api
  pregunta_origen  TEXT NULL,
  estado           ENUM('pendiente','aprobada','rechazada','fallida') NOT NULL DEFAULT 'pendiente',
  creada_en        DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  resuelta_por     VARCHAR(80)  NULL,
  resuelta_en      DATETIME NULL,
  comentario       VARCHAR(300) NULL,
  -- Evita duplicados: solo puede haber UNA solicitud pendiente por orden y estado destino.
  -- Cuando se resuelve, la columna queda NULL y el índice único ya no la cuenta.
  llave_pendiente  VARCHAR(60) AS (IF(estado = 'pendiente', CONCAT(orden_id, ':', estado_nuevo), NULL)) STORED,
  UNIQUE KEY uq_pendiente (llave_pendiente),
  FOREIGN KEY (orden_id) REFERENCES ordenes_produccion(id)
);

-- Usuario de acciones: mínimo privilegio. Puede registrar y resolver solicitudes
-- y cambiar SOLO estado y fecha_fin de las órdenes. Nada más (ni pedidos, ni stock, ni DDL).
CREATE USER IF NOT EXISTS 'agente_acciones'@'%' IDENTIFIED BY 'acciones_segura_123';
GRANT SELECT, INSERT, UPDATE ON planta.acciones_pendientes TO 'agente_acciones'@'%';
GRANT SELECT ON planta.ordenes_produccion TO 'agente_acciones'@'%';
GRANT UPDATE (estado, fecha_fin) ON planta.ordenes_produccion TO 'agente_acciones'@'%';
FLUSH PRIVILEGES;
