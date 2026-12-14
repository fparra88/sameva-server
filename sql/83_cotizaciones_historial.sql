-- ============================================================
-- Historial de cotizaciones: envíos y reenvíos
-- ============================================================
-- Una cotización se emite una vez (el PDF no cambia, sql/82) pero se puede
-- mandar varias: la primera vez y cada reenvío, desde el portal o por el
-- agente. Esta tabla guarda cada envío para mostrar «enviada N veces» y para
-- que el agente pueda contestar «ya te la mandé el…». Idempotente.

CREATE TABLE IF NOT EXISTS cotizacion_envios (
    id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id     UUID        NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    cotizacion_id UUID        NOT NULL REFERENCES cotizaciones(id) ON DELETE CASCADE,
    -- El mensaje se borra si el proveedor rechazó el envío: la fila queda sin él.
    message_id    UUID REFERENCES messages(id) ON DELETE SET NULL,
    enviado_por   UUID REFERENCES portal_users(id) ON DELETE SET NULL,
    por_agente    BOOLEAN     NOT NULL DEFAULT false,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_cotizacion_envios_cot
    ON cotizacion_envios (cotizacion_id, created_at);

-- Cotizaciones ya enviadas antes de esta migración: un envío por cada una.
INSERT INTO cotizacion_envios (tenant_id, cotizacion_id, message_id, enviado_por, por_agente, created_at)
SELECT c.tenant_id, c.id, c.message_id, c.emitida_por, c.emitida_por_agente, c.created_at
FROM cotizaciones c
WHERE c.estado = 'enviada'
  AND NOT EXISTS (SELECT 1 FROM cotizacion_envios e WHERE e.cotizacion_id = c.id);

-- Historial por cliente (ficha del contacto y consulta del agente).
CREATE INDEX IF NOT EXISTS idx_cotizaciones_cliente
    ON cotizaciones (tenant_id, user_id, created_at DESC) WHERE user_id IS NOT NULL;
