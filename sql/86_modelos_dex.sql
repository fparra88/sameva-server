-- Catálogo de modelos del agente reducido a la generación 5.5, que de cara al
-- cliente se llaman Dex (haiku 5.5), Dex Plus (sonnet 5.5) y Dex Pro (opus 5.5).
-- Todo lo guardado con otro modelo pasa a su equivalente de la misma familia.
-- Lo desconocido queda en NULL (= modelo por defecto, Dex Plus).
-- Idempotente: volver a correrlo no cambia nada.

CREATE OR REPLACE FUNCTION _modelo_dex(m text) RETURNS text AS $$
    SELECT CASE
        WHEN m IS NULL THEN NULL
        WHEN m LIKE 'claude-haiku-%'  THEN 'claude-haiku-5-5'
        WHEN m LIKE 'claude-sonnet-%' THEN 'claude-sonnet-5-5'
        WHEN m LIKE 'claude-opus-%'   THEN 'claude-opus-5-5'
        ELSE NULL
    END
$$ LANGUAGE sql IMMUTABLE;

UPDATE tenant_agent_config
   SET model = _modelo_dex(model)
 WHERE model IS NOT NULL
   AND model NOT IN ('claude-haiku-5-5', 'claude-sonnet-5-5', 'claude-opus-5-5');

UPDATE agentes_canal
   SET model = _modelo_dex(model)
 WHERE model IS NOT NULL
   AND model NOT IN ('claude-haiku-5-5', 'claude-sonnet-5-5', 'claude-opus-5-5');

-- Planes: se mapea cada modelo permitido, sin repetidos y de barato a caro
-- (el primero es el por defecto del plan). Lista vacía = sin límite (NULL).
UPDATE planes p
   SET modelos_permitidos = (
        SELECT NULLIF(array_agg(m ORDER BY CASE m
                   WHEN 'claude-haiku-5-5'  THEN 1
                   WHEN 'claude-sonnet-5-5' THEN 2
                   ELSE 3 END), '{}')
          FROM (SELECT DISTINCT _modelo_dex(x) AS m
                  FROM unnest(p.modelos_permitidos) AS x) t
         WHERE m IS NOT NULL)
 WHERE modelos_permitidos IS NOT NULL
   AND EXISTS (SELECT 1 FROM unnest(modelos_permitidos) AS x
                WHERE x NOT IN ('claude-haiku-5-5', 'claude-sonnet-5-5', 'claude-opus-5-5'));

DROP FUNCTION _modelo_dex(text);
