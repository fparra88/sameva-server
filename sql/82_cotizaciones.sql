-- ============================================================
-- Cotizaciones en PDF con la imagen de cada negocio
-- ============================================================
-- El negocio configura su plantilla (logo, colores, fuente, datos fiscales,
-- condiciones) y cada cotización se genera en PDF con esa imagen. La emite un
-- vendedor desde la bandeja o el agente de IA (familia opcional
-- `cotizaciones`). Ver services/cotizaciones.py. Idempotente.
--
-- El negocio NUNCA escribe HTML: solo valores. La plantilla HTML vive en el
-- repo (templates/cotizacion/), así no hay forma de inyectar código.

-- 1) Plantilla del negocio: una fila por tenant. Se crea con los valores por
--    defecto la primera vez que se guarda o se emite una cotización.
--    `ultimo_folio` es el contador de folios: se incrementa con un UPSERT
--    atómico, así dos cotizaciones simultáneas nunca comparten folio.
CREATE TABLE IF NOT EXISTS tenant_plantilla_cotizacion (
    tenant_id         UUID PRIMARY KEY REFERENCES tenants(id) ON DELETE CASCADE,
    diseno            VARCHAR(20)  NOT NULL DEFAULT 'clasico'
        CHECK (diseno IN ('clasico', 'moderno')),
    color_primario    CHAR(7)      NOT NULL DEFAULT '#003883'
        CHECK (color_primario ~ '^#[0-9A-Fa-f]{6}$'),
    color_secundario  CHAR(7)      NOT NULL DEFAULT '#0891B2'
        CHECK (color_secundario ~ '^#[0-9A-Fa-f]{6}$'),
    fuente            VARCHAR(20)  NOT NULL DEFAULT 'sans'
        CHECK (fuente IN ('sans', 'serif', 'moderna')),
    razon_social      VARCHAR(150) NOT NULL DEFAULT '',
    rfc               VARCHAR(20)  NOT NULL DEFAULT '',
    direccion         VARCHAR(300) NOT NULL DEFAULT '',
    telefono          VARCHAR(40)  NOT NULL DEFAULT '',
    correo            VARCHAR(150) NOT NULL DEFAULT '',
    sitio_web         VARCHAR(150) NOT NULL DEFAULT '',
    condiciones       VARCHAR(1500) NOT NULL DEFAULT '',
    pie               VARCHAR(300) NOT NULL DEFAULT '',
    vigencia_dias     SMALLINT     NOT NULL DEFAULT 15 CHECK (vigencia_dias BETWEEN 1 AND 365),
    -- agregar: precios sin IVA, se suma. incluido: precios con IVA, se
    -- desglosa. sin_iva: no se muestra IVA.
    iva_modo          VARCHAR(10)  NOT NULL DEFAULT 'agregar'
        CHECK (iva_modo IN ('agregar', 'incluido', 'sin_iva')),
    tasa_iva          NUMERIC(5,2) NOT NULL DEFAULT 16 CHECK (tasa_iva >= 0 AND tasa_iva <= 100),
    moneda            CHAR(3)      NOT NULL DEFAULT 'MXN' CHECK (moneda IN ('MXN', 'USD')),
    prefijo_folio     VARCHAR(10)  NOT NULL DEFAULT 'COT',
    ultimo_folio      INTEGER      NOT NULL DEFAULT 0 CHECK (ultimo_folio >= 0),
    actualizado_en    TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);

-- 2) Logo, en tabla aparte por lo mismo que portal_user_fotos (sql/29): leer
--    la plantilla no tiene por qué arrastrar los bytes. Con el tope de 1200 px
--    y 1 MB (services/cotizaciones.py) cabe de sobra en BYTEA, sin depender
--    de que el bucket S3 esté configurado.
CREATE TABLE IF NOT EXISTS tenant_cotizacion_logo (
    tenant_id      UUID PRIMARY KEY REFERENCES tenants(id) ON DELETE CASCADE,
    contenido      BYTEA       NOT NULL,
    mime           VARCHAR(20) NOT NULL CHECK (mime IN ('image/jpeg', 'image/png')),
    ancho          SMALLINT    NOT NULL CHECK (ancho BETWEEN 1 AND 1200),
    alto           SMALLINT    NOT NULL CHECK (alto BETWEEN 1 AND 1200),
    bytes          INTEGER     NOT NULL,
    actualizado_en TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 3) Cotizaciones emitidas. El PDF se guarda tal como salió: si el negocio
--    cambia su plantilla después, la cotización enviada no cambia.
CREATE TABLE IF NOT EXISTS cotizaciones (
    id                   UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id            UUID         NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    folio_num            INTEGER      NOT NULL,
    folio                VARCHAR(30)  NOT NULL,
    conversation_id      UUID REFERENCES conversations(id) ON DELETE SET NULL,
    user_id              UUID REFERENCES users(id) ON DELETE SET NULL,
    cliente_nombre       VARCHAR(150) NOT NULL DEFAULT '',
    -- Quién la emitió: una persona del portal o el agente de IA.
    emitida_por          UUID REFERENCES portal_users(id) ON DELETE SET NULL,
    emitida_por_agente   BOOLEAN      NOT NULL DEFAULT false,
    moneda               CHAR(3)      NOT NULL,
    iva_modo             VARCHAR(10)  NOT NULL,
    tasa_iva             NUMERIC(5,2) NOT NULL,
    subtotal             NUMERIC(14,2) NOT NULL,
    iva                  NUMERIC(14,2) NOT NULL,
    total                NUMERIC(14,2) NOT NULL,
    vigencia_hasta       DATE         NOT NULL,
    notas                VARCHAR(500) NOT NULL DEFAULT '',
    estado               VARCHAR(10)  NOT NULL DEFAULT 'emitida'
        CHECK (estado IN ('emitida', 'enviada')),
    pdf                  BYTEA        NOT NULL,
    pdf_bytes            INTEGER      NOT NULL,
    message_id           UUID REFERENCES messages(id) ON DELETE SET NULL,
    created_at           TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    UNIQUE (tenant_id, folio_num)
);
CREATE INDEX IF NOT EXISTS idx_cotizaciones_tenant
    ON cotizaciones (tenant_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_cotizaciones_conversacion
    ON cotizaciones (conversation_id) WHERE conversation_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS cotizacion_partidas (
    id               UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    cotizacion_id    UUID          NOT NULL REFERENCES cotizaciones(id) ON DELETE CASCADE,
    orden            SMALLINT      NOT NULL,
    descripcion      VARCHAR(300)  NOT NULL,
    cantidad         NUMERIC(12,3) NOT NULL CHECK (cantidad > 0),
    precio_unitario  NUMERIC(14,2) NOT NULL CHECK (precio_unitario >= 0),
    importe          NUMERIC(14,2) NOT NULL,
    UNIQUE (cotizacion_id, orden)
);

-- 4) Familia opcional `cotizaciones`: que el AGENTE genere y mande cotizaciones.
--    Igual que `archivos`, nace apagada y la enciende gerencia por plan. La
--    cotización manual desde la bandeja no depende de esta familia.
ALTER TABLE plan_herramientas DROP CONSTRAINT IF EXISTS plan_herramientas_familia_check;
ALTER TABLE plan_herramientas ADD CONSTRAINT plan_herramientas_familia_check
    CHECK (familia IN (
        'calendario', 'sql_lectura', 'http', 'google_sheets', 'google_docs',
        'db_externa', 'multimedia', 'archivos', 'cotizaciones'
    ));
