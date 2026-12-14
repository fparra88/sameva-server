-- 84 · Preferencias de correo por usuario del portal
--
-- Cada persona decide qué correos recibe (Ajustes → Perfil → Correos). Solo se
-- guardan las categorías que APAGÓ: sin fila = activa, así que todas las
-- cuentas existentes siguen recibiendo lo mismo que hoy y las categorías nuevas
-- nacen activas. El catálogo de categorías vive en
-- services/preferencias_correo.py (no en la base).
--
-- Los correos de seguridad (verificación, recuperación, invitación, acceso de
-- soporte) no pasan por aquí: no se pueden apagar.

CREATE TABLE IF NOT EXISTS portal_user_preferencias_correo (
    portal_user_id UUID        NOT NULL REFERENCES portal_users(id) ON DELETE CASCADE,
    categoria      TEXT        NOT NULL,
    activo         BOOLEAN     NOT NULL DEFAULT false,
    actualizado_en TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (portal_user_id, categoria)
);
