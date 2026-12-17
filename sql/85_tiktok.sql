-- ============================================================
-- 85 · Canal TikTok (comentarios) — spec 002, T1
-- ============================================================
-- Canal independiente del chat: sin users/conversations/messages. Tablas
-- propias tiktok_*, todas colgadas de tenants(id) ON DELETE CASCADE (las que
-- dependen de otra tabla TikTok cuelgan también de ella en cascada).
--
-- Ninguna columna guarda avatar, portada, token ni credencial (RF-30 CA3).
-- Idempotente (IF NOT EXISTS / DROP CONSTRAINT IF EXISTS). No toca tablas de n8n.
--
-- Además:
--   - alertas_tipo_check: lista vigente de sql/80 (26 tipos, copiada tal cual)
--     + 'tiktok_cuenta_atencion'.
--   - plan_herramientas_familia_check: lista vigente de sql/82 + 'tiktok'.
--   - Índice único parcial en gerencia_alertas para las de plataforma
--     (tenant_id NULL), que el índice (tipo, tenant_id) no deduplica.
-- ============================================================

-- 1) Cuentas. Una fila por vinculación; solo una 'activa' por negocio y por account_id.
CREATE TABLE IF NOT EXISTS tiktok_cuentas (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  account_id TEXT NOT NULL CHECK (char_length(account_id) BETWEEN 1 AND 64),
  nombre_visible TEXT,
  estado TEXT NOT NULL DEFAULT 'activa' CHECK (estado IN ('activa','desconectada','reemplazada')),
  -- requiere_atencion = estado 'activa' AND atencion_motivo IS NOT NULL
  atencion_motivo TEXT CHECK (atencion_motivo IN
      ('autorizacion_revocada','fallas_sostenidas','webhook_no_registrado')),
  atencion_en TIMESTAMPTZ,
  atencion_por_401 BOOLEAN NOT NULL DEFAULT false,      -- para revertir solo lo del 401 (RF-24 CA15)
  agente_activo BOOLEAN NOT NULL DEFAULT false,         -- RF-22: nace apagado
  webhook_registrado_en TIMESTAMPTZ,
  fallos_consecutivos INTEGER NOT NULL DEFAULT 0,       -- C9 dentro de C10
  primer_fallo_en TIMESTAMPTZ,
  fallos_403_videos INTEGER NOT NULL DEFAULT 0,         -- C21
  vinculada_en TIMESTAMPTZ NOT NULL,
  cerrada_en TIMESTAMPTZ,
  CHECK (atencion_motivo IS NULL OR estado = 'activa')
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_tiktok_cuenta_activa_cuenta ON tiktok_cuentas (account_id) WHERE estado = 'activa';   -- RF-5 CA4
CREATE UNIQUE INDEX IF NOT EXISTS uq_tiktok_cuenta_activa_negocio ON tiktok_cuentas (tenant_id) WHERE estado = 'activa';   -- RF-5 CA5
CREATE INDEX IF NOT EXISTS idx_tiktok_cuentas_negocio ON tiktok_cuentas (tenant_id, vinculada_en DESC);

-- 2) Sesiones de vinculación (P1). `state` nunca se devuelve al cliente.
CREATE TABLE IF NOT EXISTS tiktok_sesiones (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  state TEXT NOT NULL,
  estado TEXT NOT NULL DEFAULT 'pendiente' CHECK (estado IN
      ('pendiente','completada','fallida','expirada','cancelada','reemplazada')),   -- RF-4 CA12
  resultado TEXT CHECK (resultado IN ('vinculada','propio')),
  codigo TEXT,                                  -- cuenta_tiktok_no_encontrada | tiktok_cuenta_no_confirmada | demasiados_intentos ...
  creada_en TIMESTAMPTZ NOT NULL,
  expira_en TIMESTAMPTZ NOT NULL,               -- + C1 minutos
  cerrada_en TIMESTAMPTZ
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_tiktok_sesion_state ON tiktok_sesiones (state);
CREATE UNIQUE INDEX IF NOT EXISTS uq_tiktok_sesion_pendiente ON tiktok_sesiones (tenant_id) WHERE estado = 'pendiente';
-- Corrección del valor de `resultado` ('propia' -> 'propio', RF-5 CA3). En una BD donde la
-- versión anterior de este archivo ya corrió, CREATE TABLE IF NOT EXISTS no cambia el CHECK,
-- así que se recrea aquí (el CHECK inline de arriba tiene el nombre por defecto de Postgres).
ALTER TABLE tiktok_sesiones DROP CONSTRAINT IF EXISTS tiktok_sesiones_resultado_check;
ALTER TABLE tiktok_sesiones ADD CONSTRAINT tiktok_sesiones_resultado_check
  CHECK (resultado IN ('vinculada','propio'));

-- 3) Videos (caché mínima, datos del negocio; la retención de comentarios NO los borra).
CREATE TABLE IF NOT EXISTS tiktok_videos (
  tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  cuenta_id UUID NOT NULL REFERENCES tiktok_cuentas(id) ON DELETE CASCADE,
  video_id TEXT NOT NULL CHECK (char_length(video_id) BETWEEN 1 AND 64),
  titulo TEXT, creado_tiktok TIMESTAMPTZ, enlace TEXT,        -- sin portada ni avatar
  visto_en TIMESTAMPTZ NOT NULL,
  PRIMARY KEY (cuenta_id, video_id)
);

-- 4) Comentarios (datos de terceros: retención C11).
CREATE TABLE IF NOT EXISTS tiktok_comentarios (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  cuenta_id UUID NOT NULL REFERENCES tiktok_cuentas(id) ON DELETE CASCADE,
  video_id TEXT NOT NULL CHECK (char_length(video_id) BETWEEN 1 AND 64),
  comment_id TEXT NOT NULL CHECK (char_length(comment_id) BETWEEN 1 AND 64),
  parent_comment_id TEXT CHECK (parent_comment_id IS NULL OR char_length(parent_comment_id) BETWEEN 1 AND 64),
  texto TEXT NOT NULL DEFAULT '',                  -- recortado a C18 por el servicio
  creado_tiktok TIMESTAMPTZ NOT NULL,              -- o la recepción si era ilegible (RF-9 CA9)
  recibido_en TIMESTAMPTZ NOT NULL,                -- base de la retención
  autor_open_id TEXT, autor_nombre TEXT,           -- sin avatar_url
  like_count INTEGER, reply_count INTEGER, status_proveedor TEXT,
  oculto_local BOOLEAN,                            -- NULL = desconocido (RF-16 CA5)
  moderado_por UUID REFERENCES portal_users(id) ON DELETE SET NULL, moderado_en TIMESTAMPTZ,
  UNIQUE (tenant_id, cuenta_id, comment_id)        -- RF-10 CA4
);
CREATE INDEX IF NOT EXISTS idx_tiktok_comentarios_hilo ON tiktok_comentarios (cuenta_id, video_id, creado_tiktok DESC, comment_id DESC);
CREATE INDEX IF NOT EXISTS idx_tiktok_comentarios_padre ON tiktok_comentarios (cuenta_id, parent_comment_id) WHERE parent_comment_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_tiktok_comentarios_retencion ON tiktok_comentarios (recibido_en);

-- 5) Respuestas publicadas por la plataforma (equipo o agente).
CREATE TABLE IF NOT EXISTS tiktok_respuestas (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  cuenta_id UUID NOT NULL REFERENCES tiktok_cuentas(id) ON DELETE CASCADE,
  comentario_id UUID NOT NULL REFERENCES tiktok_comentarios(id) ON DELETE CASCADE,
  reply_comment_id TEXT NOT NULL CHECK (char_length(reply_comment_id) BETWEEN 1 AND 64),
  texto TEXT NOT NULL,
  origen TEXT NOT NULL CHECK (origen IN ('equipo','agente')),
  portal_user_id UUID REFERENCES portal_users(id) ON DELETE SET NULL,   -- RF-30 CA9
  creada_en TIMESTAMPTZ NOT NULL,
  UNIQUE (tenant_id, cuenta_id, reply_comment_id)
);
CREATE INDEX IF NOT EXISTS idx_tiktok_respuestas_comentario ON tiktok_respuestas (comentario_id, creada_en DESC);

-- 6) Decisiones del agente: una fila por (negocio, comentario) = máquina de estados de RF-18 CA14.
CREATE TABLE IF NOT EXISTS tiktok_decisiones (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  cuenta_id UUID NOT NULL REFERENCES tiktok_cuentas(id) ON DELETE CASCADE,
  comentario_id UUID NOT NULL REFERENCES tiktok_comentarios(id) ON DELETE CASCADE,
  video_id TEXT NOT NULL, comment_id TEXT NOT NULL,
  estado TEXT NOT NULL DEFAULT 'pendiente' CHECK (estado IN
      ('pendiente','en_curso','cobrada','publicada','omitido','fallido')),
  motivo TEXT,
  en_rafaga BOOLEAN NOT NULL DEFAULT false,                   -- RF-8 CA13
  creada_en TIMESTAMPTZ NOT NULL,
  actualizada_en TIMESTAMPTZ NOT NULL,                        -- base de C15 (pendiente y en_curso)
  reclamada_en TIMESTAMPTZ,                                   -- base de los topes por hora
  reintentos_barrido INTEGER NOT NULL DEFAULT 0 CHECK (reintentos_barrido >= 0),
  tope_reservado BOOLEAN NOT NULL DEFAULT false,              -- reserva atómica de C6/C7 (§11.5)
  texto_generado TEXT,                                        -- persistido ANTES del cobro (RF-20 CA11)
  cobrada_en TIMESTAMPTZ,
  intentos_publicacion SMALLINT NOT NULL DEFAULT 0 CHECK (intentos_publicacion BETWEEN 0 AND 2),
  envio_iniciado_en TIMESTAMPTZ,
  UNIQUE (tenant_id, comment_id),                             -- RF-9 CA12, RF-18 CA8
  CHECK ((estado IN ('omitido','fallido')) = (motivo IS NOT NULL)),
  CHECK (estado <> 'omitido' OR motivo IN ('modulo_desactivado','cuenta_inactiva','cuenta_requiere_atencion',
     'agente_apagado','rafaga_webhook','agente_no_disponible','sin_acceso','no_es_nivel_superior',
     'comentario_propio','comentario_oculto','sin_texto','demasiado_antiguo','tope_mensual',
     'tope_video_hora','tope_negocio_hora','sin_creditos','texto_no_valido')),
  CHECK (estado <> 'fallido' OR motivo IN ('error_modelo','reintentos_agotados','publicacion_fallida',
     'texto_perdido','cuenta_no_disponible')),
  CHECK (estado <> 'cobrada' OR (texto_generado IS NOT NULL AND cobrada_en IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS idx_tiktok_decisiones_barrido ON tiktok_decisiones (estado, actualizada_en)
  WHERE estado IN ('pendiente','en_curso','cobrada');
CREATE INDEX IF NOT EXISTS idx_tiktok_decisiones_tope_video ON tiktok_decisiones (tenant_id, video_id, reclamada_en) WHERE tope_reservado;
CREATE INDEX IF NOT EXISTS idx_tiktok_decisiones_tope_negocio ON tiktok_decisiones (tenant_id, reclamada_en) WHERE tope_reservado;

-- 7) Entregas del webhook (idempotencia + contador de ráfaga). Retención C12.
CREATE TABLE IF NOT EXISTS tiktok_entregas (
  id BIGSERIAL PRIMARY KEY,
  tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  cuenta_id UUID NOT NULL REFERENCES tiktok_cuentas(id) ON DELETE CASCADE,
  delivery_id UUID,                                           -- NULL = entrega sin id (registro mínimo de conteo)
  recibida_en TIMESTAMPTZ NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_tiktok_entrega_id ON tiktok_entregas (delivery_id) WHERE delivery_id IS NOT NULL;   -- RF-10 CA2
CREATE INDEX IF NOT EXISTS idx_tiktok_entregas_cuenta ON tiktok_entregas (cuenta_id, recibida_en DESC);
CREATE INDEX IF NOT EXISTS idx_tiktok_entregas_retencion ON tiktok_entregas (recibida_en);

-- 8) Bitácora del interruptor (RF-22 CA2), constancia de borrado (RF-32 CA1), eventos 401 (RF-24 CA15).
CREATE TABLE IF NOT EXISTS tiktok_agente_cambios (
  id BIGSERIAL PRIMARY KEY, tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  cuenta_id UUID REFERENCES tiktok_cuentas(id) ON DELETE SET NULL,
  portal_user_id UUID REFERENCES portal_users(id) ON DELETE SET NULL,
  valor BOOLEAN NOT NULL, creado_en TIMESTAMPTZ NOT NULL);
CREATE TABLE IF NOT EXISTS tiktok_borrados (
  id BIGSERIAL PRIMARY KEY, tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  portal_user_id UUID REFERENCES portal_users(id) ON DELETE SET NULL,
  conteos JSONB NOT NULL, creado_en TIMESTAMPTZ NOT NULL);       -- solo conteos, nada de terceros
CREATE TABLE IF NOT EXISTS tiktok_401_eventos (
  id BIGSERIAL PRIMARY KEY, tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  cuenta_id UUID REFERENCES tiktok_cuentas(id) ON DELETE CASCADE, creado_en TIMESTAMPTZ NOT NULL);
CREATE INDEX IF NOT EXISTS idx_tiktok_401_reciente ON tiktok_401_eventos (creado_en DESC);

-- 9) Estado global de la clasificación `clave_plataforma_invalida` (una sola fila).
CREATE TABLE IF NOT EXISTS tiktok_plataforma_estado (
  id SMALLINT PRIMARY KEY CHECK (id = 1),
  clave_invalida_desde TIMESTAMPTZ);
INSERT INTO tiktok_plataforma_estado (id) VALUES (1) ON CONFLICT (id) DO NOTHING;

-- 10) Alerta de plataforma con tenant_id NULL (decisión diferida de RF-24 CA15).
CREATE UNIQUE INDEX IF NOT EXISTS idx_gerencia_alertas_plataforma_una_abierta
  ON gerencia_alertas (tipo) WHERE tenant_id IS NULL AND revisada_en IS NULL;

-- 11) Familia opcional `tiktok`: lista vigente de sql/82 + 'tiktok'.
ALTER TABLE plan_herramientas DROP CONSTRAINT IF EXISTS plan_herramientas_familia_check;
ALTER TABLE plan_herramientas ADD CONSTRAINT plan_herramientas_familia_check CHECK (familia IN (
  'calendario','sql_lectura','http','google_sheets','google_docs',
  'db_externa','multimedia','archivos','cotizaciones','tiktok'));

-- 12) Tipo de alerta: lista vigente de sql/80 (tal cual) + 'tiktok_cuenta_atencion'.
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
        'tiktok_cuenta_atencion'
    ));
