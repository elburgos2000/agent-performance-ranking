USE [Kestrel Telecom];

SET NOCOUNT ON;
SET LANGUAGE Spanish;

/*==============================================================================
  QUERY MAESTRA — SISTEMA DE RANKING FCR & AHT POR COLAS Y AGENTES (Kestrel Telecom UNIT_A)
  - Colas oficiales en rifa (6): General, Soho, OTT, EasY, Factura, Canjes
  - Excluidas: UNIT_A Perú (General_TPer / Ops_Member_1274) y Lowi
  - Ventana automática: Mes anterior completo + Mes actual al día (AHT D-1, FCR D-8)
  - Jerarquía y Segmentación (Cola/Split/ACM/Supervisor): tbTelco_ClientSociodemografico
==============================================================================*/

-- Ventana dinámica: 1ro del mes anterior (ej. 2026-11-01) hasta ayer D-1 (ej. 2026-12-14)
DECLARE @StartDate     DATE = DATEADD(MONTH, DATEDIFF(MONTH, 0, CAST(GETDATE() AS DATE)) - 1, 0);
DECLARE @EndDate       DATE = DATEADD(DAY, -1, CAST(GETDATE() AS DATE));
DECLARE @FcrClosedDate DATE = DATEADD(DAY, -8, CAST(GETDATE() AS DATE));

-- 1. Las 6 colas oficiales productivas de UNIT_A que participan en el ranking
IF OBJECT_ID('tempdb..#tmpskillproductivos') IS NOT NULL DROP TABLE #tmpskillproductivos;
CREATE TABLE #tmpskillproductivos (
    DetalleSkill    NVARCHAR(150),
    CategoriaOrigen NVARCHAR(150),
    ColaCorta       NVARCHAR(50)
);

INSERT INTO #tmpskillproductivos (DetalleSkill, CategoriaOrigen, ColaCorta)
VALUES
    ('VQ_CBU_NLM_Mass_General_THub',     'CBU_NLM_Mass_General_THub',     'General'),
    ('VQ_CBU_SACP_Soho_BajoV_THub',      'CBU_SACP_Soho_BajoV_THub',      'Soho'),
    ('VQ_CBU_NLM_Mass_OTT_General_THub', 'CBU_NLM_Mass_OTT_General_THub', 'OTT'),
    ('VQ_CBU_NLM_Mass_Easy_THub',        'CBU_NLM_Mass_Easy_THub',        'EasY'),
    ('VQ_CBU_NLM_Mass_Factura_THub',     'CBU_NLM_Mass_Factura_THub',     'Factura'),
    ('VQ_CBU_NLM_Canjes_THub',           'CBU_NLM_Canjes_THub',           'Canjes');

-- 2. Sociodemográfico UNIT_A (incluyendo Logística/Canjes separado; excluyendo Perú, Lowi, Elberto)
IF OBJECT_ID('tempdb..#tmpSocio') IS NOT NULL DROP TABLE #tmpSocio;
CREATE TABLE #tmpSocio (
    Aniomes             DATE,
    UsuarioAgente       NVARCHAR(100),
    IdCCMS              INT,
    NombreAgente        NVARCHAR(150),
    Supervisor          NVARCHAR(150),
    ACM                 NVARCHAR(150),
    OM                  NVARCHAR(150),
    Split               NVARCHAR(150),
    HabilidadSecundaria NVARCHAR(150),
    Antiguedad          NVARCHAR(150),
    ColaSegmento        NVARCHAR(50)
);

;WITH socio_dedup AS (
    SELECT
        Aniomes             = CAST(mesa AS DATE),
        UsuarioAgente       = REPLACE(REPLACE(REPLACE(UsuarioCitrix, CHAR(160), ''), CHAR(9), ''), CHAR(32), ''),
        IdCCMS              = IdDeCcms,
        NombreAgente        = Agente,
        Supervisor          = Coordinador,
        ACM                 = Acm,
        OM                  = OM,
        Split               = Split,
        HabilidadSecundaria = HabilidadSecundaria,
        Antiguedad          = AntiguedadTramos,
        ColaSegmento        = CASE
            WHEN UPPER(ISNULL(Split, '')) LIKE '%FACTURA%'     THEN 'Factura'
            WHEN UPPER(ISNULL(Split, '')) LIKE '%RELLAMADOR%'  THEN 'EasY'
            WHEN UPPER(ISNULL(Split, '')) LIKE '%LOG%STIC%'
              OR UPPER(ISNULL(Split, '')) LIKE '%CANJE%'       THEN 'Canjes'
            WHEN UPPER(ISNULL(Split, '')) LIKE '%OTT%'         THEN 'OTT'
            WHEN UPPER(ISNULL(Split, '')) LIKE '%SOHO%'        THEN 'Soho'
            ELSE 'General'
        END,
        rn = ROW_NUMBER() OVER (
            PARTITION BY REPLACE(REPLACE(REPLACE(UsuarioCitrix, CHAR(160), ''), CHAR(9), ''), CHAR(32), ''), CAST(mesa AS DATE)
            ORDER BY IdDeCcms DESC
        )
    FROM [Kestrel Telecom].[dbo].[tbTelco_ClientSociodemografico] WITH (NOLOCK)
    WHERE CAST(mesa AS DATE) BETWEEN DATEADD(MONTH, DATEDIFF(MONTH, 0, @StartDate), 0)
                                 AND DATEADD(MONTH, DATEDIFF(MONTH, 0, @EndDate), 0)
      AND Loc = 'UNIT_A'
      AND ISNULL(Split, '') NOT LIKE '%lowi%'
      AND ISNULL(Split, '') NOT LIKE '%first%lowers%'
      AND UPPER(LTRIM(RTRIM(ISNULL(Split, '')))) NOT IN ('UNIT_A', 'UNIT_A 2')
      AND ISNULL(Acm, '') NOT LIKE '%Gianina%Yap%'
      AND ISNULL(OM, '') NOT LIKE '%elberto%corredor%'
)
INSERT INTO #tmpSocio
SELECT Aniomes, UsuarioAgente, IdCCMS, NombreAgente, Supervisor, ACM, OM, Split, HabilidadSecundaria, Antiguedad, ColaSegmento
FROM socio_dedup
WHERE rn = 1;

-- Respaldo último mes disponible por agente (blindaje cambio de mes / 1 al 5 de enero)
IF OBJECT_ID('tempdb..#tmpSocioUlt') IS NOT NULL DROP TABLE #tmpSocioUlt;
;WITH ult AS (
    SELECT *, rn_ult = ROW_NUMBER() OVER (PARTITION BY UsuarioAgente ORDER BY Aniomes DESC)
    FROM #tmpSocio
)
SELECT Aniomes, UsuarioAgente, IdCCMS, NombreAgente, Supervisor, ACM, OM, Split, HabilidadSecundaria, Antiguedad, ColaSegmento
INTO #tmpSocioUlt
FROM ult
WHERE rn_ult = 1;

-- 3. Voz diaria por agente y cola (Genesys 30Min -> AHT D-1 y llamadas totales)
IF OBJECT_ID('tempdb..#tmpVozAgenteCola') IS NOT NULL DROP TABLE #tmpVozAgenteCola;
SELECT
    Fecha            = CAST(g.Fecha AS DATE),
    UsuarioAgente    = g.Agente,
    ColaCorta        = sk.ColaCorta,
    Contestadas      = SUM(ISNULL(g.Contestadas, 0)),
    AHT_Num          = SUM(ISNULL(g.AHT, 0) * ISNULL(g.Contestadas, 0)),
    ATT_Num          = SUM(ISNULL(g.ATT, 0) * ISNULL(g.Contestadas, 0)),
    HOLD_Num         = SUM(ISNULL(g.HOLD, 0) * ISNULL(g.Contestadas, 0)),
    ACW_Num          = SUM(ISNULL(g.ACW, 0) * ISNULL(g.Contestadas, 0))
INTO #tmpVozAgenteCola
FROM [WFM CMS].[dbo].[tbGenesysLlamadasAgenteCola30Min] g WITH (NOLOCK)
INNER JOIN #tmpskillproductivos sk
    ON UPPER(LTRIM(RTRIM(g.Cola))) = UPPER(sk.DetalleSkill)
LEFT JOIN #tmpSocio s
    ON g.Agente = s.UsuarioAgente
   AND DATEADD(MONTH, DATEDIFF(MONTH, 0, g.Fecha), 0) = s.Aniomes
LEFT JOIN #tmpSocioUlt su
    ON g.Agente = su.UsuarioAgente
WHERE g.Fecha BETWEEN @StartDate AND @EndDate
  AND (s.UsuarioAgente IS NOT NULL OR su.UsuarioAgente IS NOT NULL)
GROUP BY CAST(g.Fecha AS DATE), g.Agente, sk.ColaCorta
HAVING SUM(ISNULL(g.Contestadas, 0)) > 0;

-- Consolidado diario por agente + cola principal atendida ese día
IF OBJECT_ID('tempdb..#tmpVozDia') IS NOT NULL DROP TABLE #tmpVozDia;
;WITH cola_top AS (
    SELECT
        Fecha,
        UsuarioAgente,
        ColaPrincipalDia = ColaCorta,
        rn = ROW_NUMBER() OVER (PARTITION BY Fecha, UsuarioAgente ORDER BY SUM(Contestadas) DESC)
    FROM #tmpVozAgenteCola
    GROUP BY Fecha, UsuarioAgente, ColaCorta
)
SELECT
    v.Fecha,
    v.UsuarioAgente,
    Atendidas_Total  = SUM(v.Contestadas),
    AHT_Dia          = CAST(SUM(v.AHT_Num)  * 1.0 / NULLIF(SUM(v.Contestadas), 0) AS DECIMAL(10,2)),
    ATT_Dia          = CAST(SUM(v.ATT_Num)  * 1.0 / NULLIF(SUM(v.Contestadas), 0) AS DECIMAL(10,2)),
    HOLD_Dia         = CAST(SUM(v.HOLD_Num) * 1.0 / NULLIF(SUM(v.Contestadas), 0) AS DECIMAL(10,2)),
    ACW_Dia          = CAST(SUM(v.ACW_Num)  * 1.0 / NULLIF(SUM(v.Contestadas), 0) AS DECIMAL(10,2)),
    Llamadas_General = SUM(CASE WHEN v.ColaCorta = 'General' THEN v.Contestadas ELSE 0 END),
    Llamadas_Soho    = SUM(CASE WHEN v.ColaCorta = 'Soho'    THEN v.Contestadas ELSE 0 END),
    Llamadas_OTT     = SUM(CASE WHEN v.ColaCorta = 'OTT'     THEN v.Contestadas ELSE 0 END),
    Llamadas_EasY    = SUM(CASE WHEN v.ColaCorta = 'EasY'    THEN v.Contestadas ELSE 0 END),
    Llamadas_Factura = SUM(CASE WHEN v.ColaCorta = 'Factura' THEN v.Contestadas ELSE 0 END),
    Llamadas_Canjes  = SUM(CASE WHEN v.ColaCorta = 'Canjes'  THEN v.Contestadas ELSE 0 END),
    ColaPrincipalDia = MAX(ct.ColaPrincipalDia)
INTO #tmpVozDia
FROM #tmpVozAgenteCola v
LEFT JOIN cola_top ct
    ON v.Fecha = ct.Fecha AND v.UsuarioAgente = ct.UsuarioAgente AND ct.rn = 1
GROUP BY v.Fecha, v.UsuarioAgente;

-- 4. Media Global diaria (Llave de acceso: Total llamadas 5 colas / Total agentes únicos)
IF OBJECT_ID('tempdb..#tmpMediaGlobal') IS NOT NULL DROP TABLE #tmpMediaGlobal;
SELECT
    Fecha,
    Total_Llamadas_Global = SUM(Atendidas_Total),
    Total_Agentes_Global  = COUNT(DISTINCT UsuarioAgente),
    Media_Global_Key      = CAST(SUM(Atendidas_Total) * 1.0 / NULLIF(COUNT(DISTINCT UsuarioAgente), 0) AS DECIMAL(10,2))
INTO #tmpMediaGlobal
FROM #tmpVozDia
GROUP BY Fecha;

-- 5. FCR 7D cerrado (<= D-8) por fecha y agente
IF OBJECT_ID('tempdb..#tmpFcrDia') IS NOT NULL DROP TABLE #tmpFcrDia;
SELECT
    Fecha         = CAST(f.Creationdate AS DATE),
    UsuarioAgente = f.Agente,
    Llamadas_FCR  = SUM(ISNULL(f.Llamadasmulti, 1)),
    Rellamadas_7D = SUM(CASE WHEN f.Siguientefecha IS NOT NULL
                              AND DATEDIFF(DAY, CAST(f.Creationdate AS DATE), CAST(f.Siguientefecha AS DATE)) <= 7
                             THEN 1 ELSE 0 END),
    FCR_7D_Pct    = CAST(
                        (1.0 - SUM(CASE WHEN f.Siguientefecha IS NOT NULL
                                         AND DATEDIFF(DAY, CAST(f.Creationdate AS DATE), CAST(f.Siguientefecha AS DATE)) <= 7
                                        THEN 1 ELSE 0 END) * 1.0
                         / NULLIF(SUM(ISNULL(f.Llamadasmulti, 1)), 0)) * 100.0
                    AS DECIMAL(10,2))
INTO #tmpFcrDia
FROM [Kestrel Telecom].[dbo].[tbMultichannelIntegrado] f WITH (NOLOCK)
INNER JOIN #tmpskillproductivos sk
    ON UPPER(LTRIM(RTRIM(f.Cola))) = UPPER(sk.CategoriaOrigen)
LEFT JOIN #tmpSocio s
    ON f.Agente = s.UsuarioAgente
   AND DATEADD(MONTH, DATEDIFF(MONTH, 0, CAST(f.Creationdate AS DATE)), 0) = s.Aniomes
LEFT JOIN #tmpSocioUlt su
    ON f.Agente = su.UsuarioAgente
WHERE f.Creationdate >= @StartDate
  AND f.Creationdate <  DATEADD(DAY, 1, @FcrClosedDate)
  AND (s.UsuarioAgente IS NOT NULL OR su.UsuarioAgente IS NOT NULL)
GROUP BY CAST(f.Creationdate AS DATE), f.Agente;

-- 6. Resultado final consolidado por Fecha y Agente
SELECT
    Fecha                 = CONVERT(VARCHAR(10), v.Fecha, 120),
    Aniomes               = LEFT(CONVERT(VARCHAR(10), v.Fecha, 120), 7),
    Semana                = DATEPART(WEEK, v.Fecha),
    Dia                   = UPPER(LEFT(DATENAME(WEEKDAY, v.Fecha), 1)) + LOWER(SUBSTRING(DATENAME(WEEKDAY, v.Fecha), 2, 30)),
    IdCCMS                = ISNULL(COALESCE(s.IdCCMS, su.IdCCMS), 0),
    UsuarioAgente         = COALESCE(s.UsuarioAgente, su.UsuarioAgente),
    NombreAgente          = ISNULL(COALESCE(s.NombreAgente, su.NombreAgente), v.UsuarioAgente),
    Supervisor            = ISNULL(COALESCE(s.Supervisor, su.Supervisor), 'Sin Supervisor'),
    ACM                   = ISNULL(COALESCE(s.ACM, su.ACM), 'Sin ACM'),
    OM                    = ISNULL(COALESCE(s.OM, su.OM), 'Sin OM'),
    Split                 = ISNULL(COALESCE(s.Split, su.Split), '-'),
    Antiguedad            = ISNULL(COALESCE(s.Antiguedad, su.Antiguedad), '-'),
    Cola_Ranking          = CASE
                                WHEN COALESCE(s.ColaSegmento, su.ColaSegmento) = 'Soho' AND v.Llamadas_OTT > v.Llamadas_Soho THEN 'OTT'
                                ELSE COALESCE(s.ColaSegmento, su.ColaSegmento, 'General')
                            END,
    ColaPrincipalDia      = v.ColaPrincipalDia,
    Atendidas_Total       = v.Atendidas_Total,
    Llamadas_General      = v.Llamadas_General,
    Llamadas_Soho         = v.Llamadas_Soho,
    Llamadas_OTT          = v.Llamadas_OTT,
    Llamadas_EasY         = v.Llamadas_EasY,
    Llamadas_Factura      = v.Llamadas_Factura,
    Llamadas_Canjes       = v.Llamadas_Canjes,
    Total_Llamadas_Global = m.Total_Llamadas_Global,
    Total_Agentes_Global  = m.Total_Agentes_Global,
    Media_Global_Key      = m.Media_Global_Key,
    AHT_Dia               = v.AHT_Dia,
    ATT_Dia               = v.ATT_Dia,
    HOLD_Dia              = v.HOLD_Dia,
    ACW_Dia               = v.ACW_Dia,
    FCR_Estado            = CASE WHEN v.Fecha <= @FcrClosedDate THEN 'Cerrado' ELSE 'En Cierre' END,
    Llamadas_FCR          = ISNULL(f.Llamadas_FCR, 0),
    Rellamadas_7D         = ISNULL(f.Rellamadas_7D, 0),
    FCR_7D_Pct            = f.FCR_7D_Pct
FROM #tmpVozDia v
INNER JOIN #tmpMediaGlobal m
    ON v.Fecha = m.Fecha
LEFT JOIN #tmpSocio s
    ON v.UsuarioAgente = s.UsuarioAgente
   AND DATEADD(MONTH, DATEDIFF(MONTH, 0, v.Fecha), 0) = s.Aniomes
LEFT JOIN #tmpSocioUlt su
    ON v.UsuarioAgente = su.UsuarioAgente
LEFT JOIN #tmpFcrDia f
    ON v.Fecha = f.Fecha
   AND v.UsuarioAgente = f.UsuarioAgente
WHERE (s.UsuarioAgente IS NOT NULL OR su.UsuarioAgente IS NOT NULL)
ORDER BY v.Fecha DESC, v.Atendidas_Total DESC;

-- Limpieza
DROP TABLE #tmpskillproductivos;
DROP TABLE #tmpSocio;
DROP TABLE #tmpSocioUlt;
DROP TABLE #tmpVozAgenteCola;
DROP TABLE #tmpVozDia;
DROP TABLE #tmpMediaGlobal;
DROP TABLE #tmpFcrDia;
