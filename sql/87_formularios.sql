-- ============================================================
-- 87 · Formularios del negocio + envío por la cuenta global
--
-- Cada negocio habilitado en FORMS_TENANTS (.env) crea formularios cuya
-- definición es un JSON (`campos`), recibe las respuestas como JSONB validado en
-- el servidor y los manda por WhatsApp desde la línea de la cuenta global de
-- OperativAI, con un cupo mensual que fija la plataforma.
--
-- Idempotente (IF NOT EXISTS / DROP CONSTRAINT IF EXISTS). No toca tablas de n8n.
-- Además: alertas_tipo_check = lista vigente de sql/85 (27 tipos, tal cual)
-- + 'formularios_cupo'.
--
--     python aplicar_sql.py sql/87_formularios.sql
-- ============================================================
SET search_path TO public;

-- 1) Formularios. `campos` es la definición (ver services/formularios_reglas.py).
CREATE TABLE IF NOT EXISTS formularios (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  titulo TEXT NOT NULL CHECK (char_length(titulo) BETWEEN 1 AND 120),
  descripcion TEXT CHECK (descripcion IS NULL OR char_length(descripcion) <= 1000),
  campos JSONB NOT NULL DEFAULT '[]'::jsonb,
  mensaje_final TEXT CHECK (mensaje_final IS NULL OR char_length(mensaje_final) <= 500),
  -- Aleatorio y no adivinable: es lo único que identifica el formulario en la URL pública.
  slug TEXT NOT NULL UNIQUE CHECK (char_length(slug) BETWEEN 16 AND 64),
  estado TEXT NOT NULL DEFAULT 'borrador' CHECK (estado IN ('borrador','publicado','cerrado')),
  creado_por UUID,
  creado_en TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  actualizado_en TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_formularios_negocio ON formularios (tenant_id, creado_en DESC);

-- 2) Envíos por WhatsApp. El token identifica al destinatario sin exponer su teléfono.
CREATE TABLE IF NOT EXISTS formulario_envios (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  formulario_id UUID NOT NULL REFERENCES formularios(id) ON DELETE CASCADE,
  tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  telefono TEXT NOT NULL CHECK (telefono ~ '^\+[1-9][0-9]{7,14}$'),
  token TEXT NOT NULL UNIQUE,
  estado TEXT NOT NULL DEFAULT 'pendiente' CHECK (estado IN ('pendiente','enviado','fallido','respondido')),
  motivo TEXT,
  mensaje_id TEXT,
  creado_en TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  enviado_en TIMESTAMPTZ,
  respondido_en TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_formulario_envios_form ON formulario_envios (formulario_id, creado_en DESC);
CREATE INDEX IF NOT EXISTS idx_formulario_envios_tel ON formulario_envios (telefono, enviado_en DESC);

-- 3) Respuestas. `datos` ya viene validado contra la definición.
CREATE TABLE IF NOT EXISTS formulario_respuestas (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  formulario_id UUID NOT NULL REFERENCES formularios(id) ON DELETE CASCADE,
  tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  envio_id UUID REFERENCES formulario_envios(id) ON DELETE SET NULL,
  datos JSONB NOT NULL,
  creado_en TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_formulario_respuestas_form ON formulario_respuestas (formulario_id, creado_en DESC);
-- Un envío (token) solo puede dar una respuesta.
CREATE UNIQUE INDEX IF NOT EXISTS uq_formulario_respuesta_envio
  ON formulario_respuestas (envio_id) WHERE envio_id IS NOT NULL;

-- 4) Cupo mensual por negocio. `mes` = primer día del mes UTC. El tope vive en
--    .env; aquí solo se cuenta lo reservado (un envío fallido lo libera).
CREATE TABLE IF NOT EXISTS formulario_cupo_uso (
  tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  mes DATE NOT NULL,
  usado INTEGER NOT NULL DEFAULT 0 CHECK (usado >= 0),
  aviso_80 BOOLEAN NOT NULL DEFAULT false,
  aviso_100 BOOLEAN NOT NULL DEFAULT false,
  PRIMARY KEY (tenant_id, mes)
);

-- 5) Evidencia de que el negocio afirmó tener permiso de sus destinatarios.
--    Sobrevive al borrado del formulario; solo se borra con el negocio.
CREATE TABLE IF NOT EXISTS formulario_optin_declaraciones (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  formulario_id UUID,
  portal_user_id UUID,
  destinatarios INTEGER NOT NULL CHECK (destinatarios > 0),
  texto_version TEXT NOT NULL,
  creado_en TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_formulario_optin_negocio ON formulario_optin_declaraciones (tenant_id, creado_en DESC);

-- 6) Bajas: quien responde BAJA/STOP a la línea global no recibe más formularios
--    de NINGÚN negocio. Va por teléfono (E.164), no por negocio: la línea es una.
CREATE TABLE IF NOT EXISTS formulario_bajas (
  telefono TEXT PRIMARY KEY CHECK (telefono ~ '^\+[1-9][0-9]{7,14}$'),
  palabra TEXT,
  creado_en TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 7) Tipo de alerta: lista vigente de sql/85 (tal cual) + 'formularios_cupo'.
ALTER TABLE alertas DROP CONSTRAINT IF EXISTS alertas_tipo_check;
ALTER TABLE alertas ADD CONSTRAINT alertas_tipo_check
    CHECK (tipo IN (
        'nuevo_lead', 'cambio_etapa', 'sin_actividad', 'cuota_excedida', 'cierre',
        'reserva_creada', 'reserva_cancelada', 'conversacion_transferida',
        'perfil_incompleto', 'agenda_reprogramada', 'solicitud_escritura',
        'conversacion_asignada', 'asignacion_fallida',
        'mensaje_conversacion_asignada',
        'conversacion_tomada', 'conversacion_liberada', 'conversacion_devuelta_ia',
        'lead_asignado',
        'aviso_cita_no_enviado',
        'numeros_pausados', 'numeros_recortados', 'numero_configuracion_incompleta',
        'avisos_cita_oferta_rechazada', 'avisos_cita_plantilla_inutilizable',
        'db_externa_error',
        'limite_llamadas_ia',
        'tiktok_cuenta_atencion',
        'formularios_cupo'
    ));
