import io
import json
import math
import os
import threading
import time
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd
from fastapi import FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel

# Zona horaria Colombia (UTC-5)
TZ_CO = timezone(timedelta(hours=-5))

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(BASE_DIR, "data")
STATIC_DIR = os.path.join(BASE_DIR, "app", "static")
CSV_PATH = os.path.join(DATA_DIR, "ranking_diario.csv")
CONFIG_PATH = os.path.join(DATA_DIR, "config_metas.json")
SYNC_STATE_PATH = os.path.join(DATA_DIR, "sync_state.json")

os.makedirs(DATA_DIR, exist_ok=True)
os.makedirs(STATIC_DIR, exist_ok=True)

DEFAULT_CONFIG: Dict[str, Any] = {
    "metas": {
        "General": {"fcr": 68.0, "aht": 675.0, "color": "#38bdf8"},
        "Soho":    {"fcr": 68.0, "aht": 675.0, "color": "#a78bfa"},
        "OTT":     {"fcr": 68.0, "aht": 675.0, "color": "#f472b6"},
        "EasY":    {"fcr": 58.0, "aht": 750.0, "color": "#fbbf24"},
        "Factura": {"fcr": 78.0, "aht": 800.0, "color": "#34d399"},
        "Canjes":  {"fcr": 58.0, "aht": 700.0, "color": "#fb923c"},
    },
    "key_mode": "exact",  # "exact" (>= media decimal) o "floor" (>= entero inferior)
    "supervisor_overrides": {},  # Ej: {"Ops_Member_1277": "OTT", "Ops_Member_1177": "OTT"}
    "admin_pin": os.environ.get("RANKING_ADMIN_PIN", "2026"),
    "bridge_token": os.environ.get("RANKING_BRIDGE_TOKEN", "NC_RANKING_VDF_NLM_2026"),
}

DEFAULT_SYNC_STATE: Dict[str, Any] = {
    "last_updated": None,
    "last_aht_date": None,
    "last_fcr_closed_date": None,
    "total_rows": 0,
    "sync_requested": False,
    "requested_by": None,
    "requested_at": None,
    "bridge_last_seen": None,
    "status": "idle",  # idle | pending | running | done | error
    "message": "Esperando primera sincronización",
    "last_duration_sec": None,
    "history": [],
}

_lock = threading.RLock()
_df_cache: Optional[pd.DataFrame] = None
_df_mtime: float = 0.0


def now_co_str() -> str:
    return datetime.now(TZ_CO).strftime("%Y-%m-%d %H:%M:%S")


def load_config() -> Dict[str, Any]:
    with _lock:
        if not os.path.exists(CONFIG_PATH):
            save_config(DEFAULT_CONFIG)
            return json.loads(json.dumps(DEFAULT_CONFIG))
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            # Garantizar claves faltantes
            for k, v in DEFAULT_CONFIG.items():
                if k not in cfg:
                    cfg[k] = v
            for cola, vals in DEFAULT_CONFIG["metas"].items():
                if cola not in cfg["metas"]:
                    cfg["metas"][cola] = vals
            return cfg
        except Exception:
            return json.loads(json.dumps(DEFAULT_CONFIG))


def save_config(cfg: Dict[str, Any]) -> None:
    with _lock:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2, ensure_ascii=False)


def load_sync_state() -> Dict[str, Any]:
    with _lock:
        if not os.path.exists(SYNC_STATE_PATH):
            save_sync_state(DEFAULT_SYNC_STATE)
            return json.loads(json.dumps(DEFAULT_SYNC_STATE))
        try:
            with open(SYNC_STATE_PATH, "r", encoding="utf-8") as f:
                st = json.load(f)
            for k, v in DEFAULT_SYNC_STATE.items():
                if k not in st:
                    st[k] = v
            return st
        except Exception:
            return json.loads(json.dumps(DEFAULT_SYNC_STATE))


def save_sync_state(st: Dict[str, Any]) -> None:
    with _lock:
        with open(SYNC_STATE_PATH, "w", encoding="utf-8") as f:
            json.dump(st, f, indent=2, ensure_ascii=False)


def load_dataframe(force: bool = False) -> pd.DataFrame:
    global _df_cache, _df_mtime
    with _lock:
        if not os.path.exists(CSV_PATH):
            return pd.DataFrame()
        mtime = os.path.getmtime(CSV_PATH)
        if not force and _df_cache is not None and mtime == _df_mtime:
            return _df_cache.copy()

        df = pd.read_csv(CSV_PATH, encoding="utf-8-sig")
        if df.empty:
            _df_cache = df
            _df_mtime = mtime
            return df.copy()

        df["Fecha"] = df["Fecha"].astype(str).str.slice(0, 10)
        num_cols = [
            "IdCCMS", "Atendidas_Total", "Llamadas_General", "Llamadas_Soho",
            "Llamadas_OTT", "Llamadas_EasY", "Llamadas_Factura", "Llamadas_Canjes",
            "Total_Llamadas_Global", "Total_Agentes_Global", "Media_Global_Key",
            "AHT_Dia", "ATT_Dia", "HOLD_Dia", "ACW_Dia",
            "Llamadas_FCR", "Rellamadas_7D", "FCR_7D_Pct",
        ]
        for c in num_cols:
            if c in df.columns:
                df[c] = pd.to_numeric(df[c], errors="coerce")

        str_cols = [
            "UsuarioAgente", "NombreAgente", "Supervisor", "ACM", "OM",
            "Split", "Antiguedad", "Cola_Ranking", "ColaPrincipalDia", "FCR_Estado", "Dia", "Aniomes",
        ]
        for c in str_cols:
            if c in df.columns:
                df[c] = df[c].fillna("-").astype(str).str.strip()

        _df_cache = df
        _df_mtime = mtime
        return df.copy()


def apply_scoring(df: pd.DataFrame, cfg: Dict[str, Any]) -> pd.DataFrame:
    if df.empty:
        return df

    df = df.copy()
    overrides = cfg.get("supervisor_overrides") or {}
    if overrides:
        # Aplicar reasignación de cola por supervisor (case-insensitive)
        ov_lower = {k.strip().lower(): v for k, v in overrides.items() if v}
        sup_lower = df["Supervisor"].str.strip().str.lower()
        mapped = sup_lower.map(ov_lower)
        df["Cola_Ranking"] = mapped.fillna(df["Cola_Ranking"])

    metas = cfg.get("metas", DEFAULT_CONFIG["metas"])
    default_meta = metas.get("General", {"fcr": 68.0, "aht": 675.0})

    df["Meta_FCR"] = df["Cola_Ranking"].map(lambda c: float(metas.get(c, default_meta)["fcr"]))
    df["Meta_AHT"] = df["Cola_Ranking"].map(lambda c: float(metas.get(c, default_meta)["aht"]))

    key_mode = cfg.get("key_mode", "exact")
    if key_mode == "floor":
        df["Key_Umbral"] = np.floor(df["Media_Global_Key"].fillna(0)).astype(float)
    else:
        df["Key_Umbral"] = df["Media_Global_Key"].fillna(0).astype(float)

    df["Cumple_Key"] = (df["Atendidas_Total"].fillna(0) >= df["Key_Umbral"]).astype(int)
    df["Llamadas_Faltantes_Key"] = np.maximum(0, np.ceil(df["Key_Umbral"]) - df["Atendidas_Total"].fillna(0)).astype(int)

    df["Cumple_AHT_Raw"] = (df["AHT_Dia"].notna() & (df["AHT_Dia"] > 0) & (df["AHT_Dia"] <= df["Meta_AHT"])).astype(int)
    df["Cumple_FCR_Raw"] = (
        (df["FCR_Estado"] == "Cerrado")
        & df["FCR_7D_Pct"].notna()
        & (df["Llamadas_FCR"].fillna(0) > 0)
        & (df["FCR_7D_Pct"] >= df["Meta_FCR"])
    ).astype(int)

    df["PTOS_AHT"] = ((df["Cumple_Key"] == 1) & (df["Cumple_AHT_Raw"] == 1)).astype(int)
    df["PTOS_FCR"] = ((df["Cumple_Key"] == 1) & (df["Cumple_FCR_Raw"] == 1)).astype(int)
    df["TOTAL_PTOS"] = df["PTOS_AHT"] + df["PTOS_FCR"]
    return df


def safe_float(val: Any, decimals: int = 2) -> Optional[float]:
    if val is None:
        return None
    try:
        f = float(val)
        if math.isnan(f) or math.isinf(f):
            return None
        return round(f, decimals)
    except Exception:
        return None


def safe_int(val: Any) -> int:
    if val is None:
        return 0
    try:
        f = float(val)
        if math.isnan(f) or math.isinf(f):
            return 0
        return int(round(f))
    except Exception:
        return 0


def classify_near_miss_single(row: pd.Series) -> Dict[str, Any]:
    """Genera etiqueta clara y prioridad para la pestaña Casi Alcanzan (vista 1 día o combinada)."""
    cumple_key = int(row.get("Cumple_Key", 0))
    cumple_fcr = int(row.get("Cumple_FCR_Raw", 0))
    cumple_aht = int(row.get("Cumple_AHT_Raw", 0))
    faltan_llam = safe_int(row.get("Llamadas_Faltantes_Key", 0))
    meta_aht = safe_float(row.get("Meta_AHT"), 1) or 675.0
    meta_fcr = safe_float(row.get("Meta_FCR"), 1) or 68.0
    aht = safe_float(row.get("AHT_Dia"), 1)
    fcr = safe_float(row.get("FCR_7D_Pct"), 2)
    fcr_estado = str(row.get("FCR_Estado", "En Cierre"))

    brecha_aht = round(aht - meta_aht, 1) if (aht is not None and aht > meta_aht) else 0.0
    brecha_fcr = round(meta_fcr - fcr, 2) if (fcr is not None and fcr_estado == "Cerrado" and fcr < meta_fcr) else 0.0

    if cumple_key == 0 and cumple_fcr == 1 and cumple_aht == 1:
        motivo = f"Cumple FCR y AHT — faltaron {faltan_llam} llam. para Llave"
        categoria = "Falta solo Llave (Doble KPI OK)"
        prioridad = 1
    elif cumple_key == 0 and (cumple_fcr == 1 or cumple_aht == 1):
        kpi_ok = "FCR" if cumple_fcr == 1 else "AHT"
        motivo = f"Cumple {kpi_ok} — faltaron {faltan_llam} llam. para Llave"
        categoria = "Falta solo Llave (1 KPI OK)"
        prioridad = 2
    elif cumple_key == 1:
        partes = []
        if fcr_estado == "Cerrado" and fcr is not None and brecha_fcr > 0:
            partes.append(f"a {brecha_fcr:.1f}% de FCR")
        if brecha_aht > 0:
            partes.append(f"a {int(round(brecha_aht))}s de AHT")
        if not partes:
            partes.append("FCR en cierre y AHT fuera de meta")
        motivo = "Cumplió Llave — " + " / ".join(partes)
        categoria = "Cumplió Llave (sin punto)"
        prioridad = 3
    else:
        partes = [f"faltan {faltan_llam} llam."]
        if fcr_estado == "Cerrado" and fcr is not None and brecha_fcr > 0:
            partes.append(f"FCR -{brecha_fcr:.1f}%")
        if brecha_aht > 0:
            partes.append(f"AHT +{int(round(brecha_aht))}s")
        motivo = " · ".join(partes)
        categoria = "Sin Llave ni meta"
        prioridad = 4

    return {
        "motivo": motivo,
        "categoria": categoria,
        "prioridad": prioridad,
        "faltan_llam": faltan_llam,
        "brecha_aht": brecha_aht,
        "brecha_fcr": brecha_fcr,
    }


def compute_dashboard_payload(
    modo: str = "hoy",
    fecha_inicio: Optional[str] = None,
    fecha_fin: Optional[str] = None,
    cola: str = "Todas",
    acm: str = "Todos",
    supervisor: str = "Todos",
    search: str = "",
) -> Dict[str, Any]:
    cfg = load_config()
    raw_df = load_dataframe()
    sync_st = load_sync_state()

    if raw_df.empty:
        return {
            "empty": True,
            "message": "Aún no hay datos cargados. Ejecuta el sincronizador desde el PC corporativo o presiona Actualizar Datos.",
            "config": _public_config(cfg),
            "sync": _public_sync(sync_st),
        }

    scored = apply_scoring(raw_df, cfg)

    all_dates = sorted(scored["Fecha"].unique().tolist())
    max_date = all_dates[-1]
    closed_dates = sorted(scored.loc[scored["FCR_Estado"] == "Cerrado", "Fecha"].unique().tolist())
    last_closed_date = closed_dates[-1] if closed_dates else max_date

    # Opciones de filtros (siempre sobre todo el dataset)
    filter_options = {
        "colas": ["Todas"] + [c for c in ["General", "Soho", "OTT", "EasY", "Factura", "Canjes"] if c in scored["Cola_Ranking"].unique().tolist()],
        "acms": ["Todos"] + sorted([x for x in scored["ACM"].dropna().unique().tolist() if x and x != "-"]),
        "supervisores": ["Todos"] + sorted([x for x in scored["Supervisor"].dropna().unique().tolist() if x and x != "-"]),
        "min_date": all_dates[0],
        "max_date": max_date,
        "last_closed_date": last_closed_date,
        "available_dates": all_dates,
    }

    # Selección de universo según modo
    if modo == "hoy":
        # Foto Operativa Combinada: AHT de ayer (max_date) + FCR del último día cerrado (last_closed_date)
        df_aht = scored[scored["Fecha"] == max_date].copy()
        df_fcr = scored[scored["Fecha"] == last_closed_date].copy()

        # Aplicar filtros de jerarquía/cola
        df_aht_f = _apply_filters(df_aht, cola, acm, supervisor, search)
        df_fcr_f = _apply_filters(df_fcr, cola, acm, supervisor, search)

        # Unir por UsuarioAgente (outer para no perder quien trabajó un día y descansó el otro)
        aht_cols = [
            "UsuarioAgente", "IdCCMS", "NombreAgente", "Supervisor", "ACM", "Split", "Cola_Ranking",
            "Atendidas_Total", "Media_Global_Key", "Key_Umbral", "Cumple_Key", "Llamadas_Faltantes_Key",
            "AHT_Dia", "Meta_AHT", "Cumple_AHT_Raw", "PTOS_AHT",
        ]
        fcr_cols = [
            "UsuarioAgente", "IdCCMS", "NombreAgente", "Supervisor", "ACM", "Split", "Cola_Ranking",
            "Atendidas_Total", "Media_Global_Key", "Cumple_Key", "Llamadas_Faltantes_Key",
            "Llamadas_FCR", "Rellamadas_7D", "FCR_7D_Pct", "Meta_FCR", "Cumple_FCR_Raw", "PTOS_FCR",
        ]
        m = pd.merge(
            df_aht_f[aht_cols],
            df_fcr_f[fcr_cols],
            on="UsuarioAgente",
            how="outer",
            suffixes=("_aht", "_fcr"),
        )

        # Consolidar metadatos del agente
        for col in ["IdCCMS", "NombreAgente", "Supervisor", "ACM", "Split", "Cola_Ranking"]:
            m[col] = m[f"{col}_aht"].combine_first(m[f"{col}_fcr"])

        metas = cfg.get("metas", DEFAULT_CONFIG["metas"])
        default_meta = metas.get("General", {"fcr": 68.0, "aht": 675.0})
        m["Meta_AHT"] = m["Cola_Ranking"].map(lambda c: float(metas.get(c, default_meta)["aht"]))
        m["Meta_FCR"] = m["Cola_Ranking"].map(lambda c: float(metas.get(c, default_meta)["fcr"]))

        m["Atendidas_AHT"] = m["Atendidas_Total_aht"].fillna(0).astype(int)
        m["Atendidas_FCR_Dia"] = m["Atendidas_Total_fcr"].fillna(0).astype(int)
        m["Key_AHT"] = m["Cumple_Key_aht"].fillna(0).astype(int)
        m["Key_FCR"] = m["Cumple_Key_fcr"].fillna(0).astype(int)
        m["PTOS_AHT"] = m["PTOS_AHT"].fillna(0).astype(int)
        m["PTOS_FCR"] = m["PTOS_FCR"].fillna(0).astype(int)
        m["TOTAL_PTOS"] = m["PTOS_AHT"] + m["PTOS_FCR"]
        m["Cumple_Key"] = ((m["Key_AHT"] == 1) | (m["Key_FCR"] == 1)).astype(int)
        m["Cumple_AHT_Raw"] = m["Cumple_AHT_Raw"].fillna(0).astype(int)
        m["Cumple_FCR_Raw"] = m["Cumple_FCR_Raw"].fillna(0).astype(int)
        m["Llamadas_Faltantes_Key"] = m["Llamadas_Faltantes_Key_aht"].fillna(m["Llamadas_Faltantes_Key_fcr"]).fillna(0).astype(int)
        m["Atendidas_Total"] = m["Atendidas_AHT"]
        m["Media_Global_Key"] = float(df_aht["Media_Global_Key"].iloc[0]) if not df_aht.empty else 0.0
        m["Media_Key_FCR"] = float(df_fcr["Media_Global_Key"].iloc[0]) if not df_fcr.empty else 0.0
        m["FCR_Estado"] = "Cerrado"

        ranking_rows, near_rows = _build_agent_lists(m, is_accumulated=False, is_dual=True)
        resumen_colas = _build_cola_summary_dual(m, cfg)

        # KPIs cabecera
        key_aht_val = safe_float(df_aht["Media_Global_Key"].iloc[0], 2) if not df_aht.empty else 0.0
        key_fcr_val = safe_float(df_fcr["Media_Global_Key"].iloc[0], 2) if not df_fcr.empty else 0.0
        total_llam_aht = safe_int(df_aht_f["Atendidas_Total"].sum())
        aht_global = safe_float(
            (df_aht_f["AHT_Dia"] * df_aht_f["Atendidas_Total"]).sum() / max(total_llam_aht, 1), 1
        ) if total_llam_aht > 0 else None
        tot_fcr_llam = safe_int(df_fcr_f["Llamadas_FCR"].sum())
        tot_fcr_rell = safe_int(df_fcr_f["Rellamadas_7D"].sum())
        fcr_global = safe_float((1.0 - tot_fcr_rell / tot_fcr_llam) * 100.0, 2) if tot_fcr_llam > 0 else None

        kpis = {
            "modo_label": f"Foto Hoy: AHT ({max_date}) + FCR Cerrado ({last_closed_date})",
            "fecha_aht": max_date,
            "fecha_fcr": last_closed_date,
            "media_key_aht": key_aht_val,
            "media_key_fcr": key_fcr_val,
            "total_agentes": len(m),
            "cumplen_key": int(m["Cumple_Key"].sum()),
            "en_ranking": len(ranking_rows),
            "doble_punto": int((m["TOTAL_PTOS"] == 2).sum()),
            "casi_alcanzan": len(near_rows),
            "ptos_fcr_total": int(m["PTOS_FCR"].sum()),
            "ptos_aht_total": int(m["PTOS_AHT"].sum()),
            "aht_global": aht_global,
            "fcr_global": fcr_global,
            "total_llamadas": total_llam_aht,
        }

        # Evolución últimos 21 días
        evolucion = _build_daily_evolution(_apply_filters(scored, cola, acm, supervisor, search).tail(20000), max_days=21)

    else:
        # Modo "dia" o "acumulado"
        if not fecha_fin or fecha_fin not in all_dates:
            fecha_fin = max_date
        if not fecha_inicio:
            if modo == "dia":
                fecha_inicio = fecha_fin
            else:
                # Mes actual por defecto
                ym = max_date[:7]
                month_dates = [d for d in all_dates if d.startswith(ym)]
                fecha_inicio = month_dates[0] if month_dates else all_dates[0]

        if fecha_inicio > fecha_fin:
            fecha_inicio, fecha_fin = fecha_fin, fecha_inicio

        sub_all = scored[(scored["Fecha"] >= fecha_inicio) & (scored["Fecha"] <= fecha_fin)].copy()
        sub = _apply_filters(sub_all, cola, acm, supervisor, search)
        is_single = (fecha_inicio == fecha_fin)

        if is_single:
            ranking_rows, near_rows = _build_agent_lists(sub, is_accumulated=False, is_dual=False)
            resumen_colas = _build_cola_summary_single(sub, cfg)

            key_val = safe_float(sub_all["Media_Global_Key"].iloc[0], 2) if not sub_all.empty else 0.0
            tot_llam = safe_int(sub["Atendidas_Total"].sum())
            aht_global = safe_float((sub["AHT_Dia"] * sub["Atendidas_Total"]).sum() / max(tot_llam, 1), 1) if tot_llam > 0 else None
            tot_fcr_llam = safe_int(sub["Llamadas_FCR"].sum())
            tot_fcr_rell = safe_int(sub["Rellamadas_7D"].sum())
            fcr_global = safe_float((1.0 - tot_fcr_rell / tot_fcr_llam) * 100.0, 2) if tot_fcr_llam > 0 else None
            fcr_est = sub["FCR_Estado"].iloc[0] if not sub.empty else "En Cierre"

            kpis = {
                "modo_label": f"Día {fecha_inicio} (FCR: {fcr_est})",
                "fecha_aht": fecha_inicio,
                "fecha_fcr": fecha_inicio if fcr_est == "Cerrado" else f"En Cierre ({fecha_inicio})",
                "media_key_aht": key_val,
                "media_key_fcr": key_val,
                "total_agentes": len(sub),
                "cumplen_key": int(sub["Cumple_Key"].sum()) if not sub.empty else 0,
                "en_ranking": len(ranking_rows),
                "doble_punto": int((sub["TOTAL_PTOS"] == 2).sum()) if not sub.empty else 0,
                "casi_alcanzan": len(near_rows),
                "ptos_fcr_total": int(sub["PTOS_FCR"].sum()) if not sub.empty else 0,
                "ptos_aht_total": int(sub["PTOS_AHT"].sum()) if not sub.empty else 0,
                "aht_global": aht_global,
                "fcr_global": fcr_global,
                "total_llamadas": tot_llam,
            }
        else:
            agg_df = _aggregate_period(sub, cfg)
            ranking_rows, near_rows = _build_agent_lists(agg_df, is_accumulated=True, is_dual=False)
            resumen_colas = _build_cola_summary_period(sub, agg_df, cfg)

            key_prom = safe_float(sub_all.groupby("Fecha")["Media_Global_Key"].first().mean(), 2) if not sub_all.empty else 0.0
            tot_llam = safe_int(sub["Atendidas_Total"].sum())
            aht_global = safe_float((sub["AHT_Dia"] * sub["Atendidas_Total"]).sum() / max(tot_llam, 1), 1) if tot_llam > 0 else None
            closed_sub = sub[sub["FCR_Estado"] == "Cerrado"]
            tot_fcr_llam = safe_int(closed_sub["Llamadas_FCR"].sum())
            tot_fcr_rell = safe_int(closed_sub["Rellamadas_7D"].sum())
            fcr_global = safe_float((1.0 - tot_fcr_rell / tot_fcr_llam) * 100.0, 2) if tot_fcr_llam > 0 else None

            kpis = {
                "modo_label": f"Acumulado {fecha_inicio} al {fecha_fin} ({sub['Fecha'].nunique()} días)",
                "fecha_aht": f"{fecha_inicio} a {fecha_fin}",
                "fecha_fcr": f"Cerrados ≤ {last_closed_date}",
                "media_key_aht": key_prom,
                "media_key_fcr": key_prom,
                "total_agentes": len(agg_df),
                "cumplen_key": int((agg_df["Dias_Con_Llave"] > 0).sum()) if not agg_df.empty else 0,
                "en_ranking": len(ranking_rows),
                "doble_punto": int((agg_df["Dias_Doble_Pto"] > 0).sum()) if not agg_df.empty else 0,
                "casi_alcanzan": len(near_rows),
                "ptos_fcr_total": int(agg_df["PTOS_FCR"].sum()) if not agg_df.empty else 0,
                "ptos_aht_total": int(agg_df["PTOS_AHT"].sum()) if not agg_df.empty else 0,
                "aht_global": aht_global,
                "fcr_global": fcr_global,
                "total_llamadas": tot_llam,
            }

        evolucion = _build_daily_evolution(_apply_filters(scored, cola, acm, supervisor, search), max_days=31)

    return {
        "empty": False,
        "modo": modo,
        "kpis": kpis,
        "ranking_oficial": ranking_rows,
        "casi_alcanzan": near_rows,
        "resumen_colas": resumen_colas,
        "evolucion_diaria": evolucion,
        "filters": filter_options,
        "config": _public_config(cfg),
        "sync": _public_sync(sync_st),
    }


def _apply_filters(df: pd.DataFrame, cola: str, acm: str, supervisor: str, search: str) -> pd.DataFrame:
    out = df
    if cola and cola != "Todas":
        out = out[out["Cola_Ranking"] == cola]
    if acm and acm != "Todos":
        out = out[out["ACM"] == acm]
    if supervisor and supervisor != "Todos":
        out = out[out["Supervisor"] == supervisor]
    if search and search.strip():
        q = search.strip().lower()
        mask = (
            out["NombreAgente"].str.lower().str.contains(q, na=False)
            | out["UsuarioAgente"].str.lower().str.contains(q, na=False)
            | out["IdCCMS"].astype(str).str.contains(q, na=False)
            | out["Supervisor"].str.lower().str.contains(q, na=False)
        )
        out = out[mask]
    return out


def _aggregate_period(sub: pd.DataFrame, cfg: Dict[str, Any]) -> pd.DataFrame:
    if sub.empty:
        return pd.DataFrame()

    tmp = sub.copy()
    tmp["AHT_x_Llam"] = tmp["AHT_Dia"].fillna(0) * tmp["Atendidas_Total"].fillna(0)
    tmp["Llam_FCR_Closed"] = np.where(tmp["FCR_Estado"] == "Cerrado", tmp["Llamadas_FCR"].fillna(0), 0)
    tmp["Rell_FCR_Closed"] = np.where(tmp["FCR_Estado"] == "Cerrado", tmp["Rellamadas_7D"].fillna(0), 0)
    tmp["Dia_Doble"] = (tmp["TOTAL_PTOS"] == 2).astype(int)

    # Tomar la metadata más reciente por agente
    latest_meta = tmp.sort_values("Fecha").groupby("UsuarioAgente", as_index=False).last()[
        ["UsuarioAgente", "IdCCMS", "NombreAgente", "Supervisor", "ACM", "Split", "Cola_Ranking", "Meta_FCR", "Meta_AHT"]
    ]

    agg = tmp.groupby("UsuarioAgente", as_index=False).agg(
        Dias_Activos=("Fecha", "nunique"),
        Dias_Con_Llave=("Cumple_Key", "sum"),
        Dias_Doble_Pto=("Dia_Doble", "sum"),
        Atendidas_Total=("Atendidas_Total", "sum"),
        AHT_x_Llam=("AHT_x_Llam", "sum"),
        Llamadas_FCR=("Llam_FCR_Closed", "sum"),
        Rellamadas_7D=("Rell_FCR_Closed", "sum"),
        Media_Global_Key=("Media_Global_Key", "mean"),
        Key_Umbral=("Key_Umbral", "mean"),
        Llamadas_Faltantes_Key=("Llamadas_Faltantes_Key", "mean"),
        PTOS_FCR=("PTOS_FCR", "sum"),
        PTOS_AHT=("PTOS_AHT", "sum"),
        TOTAL_PTOS=("TOTAL_PTOS", "sum"),
        Cumple_AHT_Raw=("Cumple_AHT_Raw", "max"),
        Cumple_FCR_Raw=("Cumple_FCR_Raw", "max"),
    )
    agg = pd.merge(latest_meta, agg, on="UsuarioAgente", how="inner")
    agg["AHT_Dia"] = np.where(agg["Atendidas_Total"] > 0, agg["AHT_x_Llam"] / agg["Atendidas_Total"], np.nan)
    agg["FCR_7D_Pct"] = np.where(
        agg["Llamadas_FCR"] > 0,
        (1.0 - agg["Rellamadas_7D"] / agg["Llamadas_FCR"]) * 100.0,
        np.nan,
    )
    agg["Cumple_Key"] = (agg["Dias_Con_Llave"] > 0).astype(int)
    agg["FCR_Estado"] = np.where(agg["Llamadas_FCR"] > 0, "Cerrado", "En Cierre")
    return agg


def _build_agent_lists(df: pd.DataFrame, is_accumulated: bool, is_dual: bool):
    if df.empty:
        return [], []

    ranking_df = df[df["TOTAL_PTOS"] >= 1].copy()
    near_df = df[df["TOTAL_PTOS"] == 0].copy()

    # Orden del Ranking Oficial: TOTAL_PTOS DESC, PTOS_FCR DESC, FCR DESC, AHT ASC, Atendidas DESC
    if not ranking_df.empty:
        ranking_df["_fcr_sort"] = ranking_df["FCR_7D_Pct"].fillna(-1.0)
        ranking_df["_aht_sort"] = ranking_df["AHT_Dia"].fillna(99999.0)
        ranking_df = ranking_df.sort_values(
            by=["TOTAL_PTOS", "PTOS_FCR", "_fcr_sort", "_aht_sort", "Atendidas_Total"],
            ascending=[False, False, False, True, False],
        )

    ranking_rows: List[Dict[str, Any]] = []
    for idx, (_, r) in enumerate(ranking_df.iterrows(), start=1):
        ranking_rows.append({
            "pos": idx,
            "id_ccms": safe_int(r.get("IdCCMS")),
            "usuario": str(r.get("UsuarioAgente", "")),
            "agente": str(r.get("NombreAgente", "")),
            "cola": str(r.get("Cola_Ranking", "General")),
            "split": str(r.get("Split", "-")),
            "supervisor": str(r.get("Supervisor", "-")),
            "acm": str(r.get("ACM", "-")),
            "atendidas": safe_int(r.get("Atendidas_Total")),
            "atendidas_fcr_dia": safe_int(r.get("Atendidas_FCR_Dia")) if is_dual else None,
            "media_key": safe_float(r.get("Media_Global_Key"), 2),
            "cumple_key": safe_int(r.get("Cumple_Key")),
            "key_aht": safe_int(r.get("Key_AHT")) if is_dual else safe_int(r.get("Cumple_Key")),
            "key_fcr": safe_int(r.get("Key_FCR")) if is_dual else safe_int(r.get("Cumple_Key")),
            "dias_activos": safe_int(r.get("Dias_Activos")) if is_accumulated else 1,
            "dias_con_llave": safe_int(r.get("Dias_Con_Llave")) if is_accumulated else safe_int(r.get("Cumple_Key")),
            "aht": safe_float(r.get("AHT_Dia"), 1),
            "meta_aht": safe_float(r.get("Meta_AHT"), 0),
            "fcr": safe_float(r.get("FCR_7D_Pct"), 2),
            "meta_fcr": safe_float(r.get("Meta_FCR"), 0),
            "fcr_estado": str(r.get("FCR_Estado", "Cerrado")),
            "llamadas_fcr": safe_int(r.get("Llamadas_FCR")),
            "ptos_fcr": safe_int(r.get("PTOS_FCR")),
            "ptos_aht": safe_int(r.get("PTOS_AHT")),
            "total_ptos": safe_int(r.get("TOTAL_PTOS")),
        })

    # Casi Alcanzan
    near_rows: List[Dict[str, Any]] = []
    for _, r in near_df.iterrows():
        info = classify_near_miss_single(r)
        near_rows.append({
            "id_ccms": safe_int(r.get("IdCCMS")),
            "usuario": str(r.get("UsuarioAgente", "")),
            "agente": str(r.get("NombreAgente", "")),
            "cola": str(r.get("Cola_Ranking", "General")),
            "split": str(r.get("Split", "-")),
            "supervisor": str(r.get("Supervisor", "-")),
            "acm": str(r.get("ACM", "-")),
            "atendidas": safe_int(r.get("Atendidas_Total")),
            "media_key": safe_float(r.get("Media_Global_Key"), 2),
            "cumple_key": safe_int(r.get("Cumple_Key")),
            "dias_con_llave": safe_int(r.get("Dias_Con_Llave")) if is_accumulated else safe_int(r.get("Cumple_Key")),
            "aht": safe_float(r.get("AHT_Dia"), 1),
            "meta_aht": safe_float(r.get("Meta_AHT"), 0),
            "fcr": safe_float(r.get("FCR_7D_Pct"), 2),
            "meta_fcr": safe_float(r.get("Meta_FCR"), 0),
            "fcr_estado": str(r.get("FCR_Estado", "En Cierre")),
            "cumple_fcr_raw": safe_int(r.get("Cumple_FCR_Raw")),
            "cumple_aht_raw": safe_int(r.get("Cumple_AHT_Raw")),
            "faltan_llam": info["faltan_llam"],
            "brecha_aht": info["brecha_aht"],
            "brecha_fcr": info["brecha_fcr"],
            "categoria": info["categoria"],
            "motivo": info["motivo"],
            "prioridad": info["prioridad"],
        })

    near_rows.sort(key=lambda x: (x["prioridad"], x["faltan_llam"], x["brecha_aht"], x["brecha_fcr"]))
    return ranking_rows, near_rows


def _build_cola_summary_single(df: pd.DataFrame, cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    metas = cfg.get("metas", DEFAULT_CONFIG["metas"])
    order = ["General", "Soho", "OTT", "EasY", "Factura", "Canjes"]
    res = []
    for c in order:
        sub = df[df["Cola_Ranking"] == c] if not df.empty else pd.DataFrame()
        meta = metas.get(c, {"fcr": 68.0, "aht": 675.0, "color": "#38bdf8"})
        tot_llam = safe_int(sub["Atendidas_Total"].sum()) if not sub.empty else 0
        aht_real = safe_float((sub["AHT_Dia"] * sub["Atendidas_Total"]).sum() / tot_llam, 1) if tot_llam > 0 else None
        tot_fcr_l = safe_int(sub["Llamadas_FCR"].sum()) if not sub.empty else 0
        tot_fcr_r = safe_int(sub["Rellamadas_7D"].sum()) if not sub.empty else 0
        fcr_real = safe_float((1.0 - tot_fcr_r / tot_fcr_l) * 100.0, 2) if tot_fcr_l > 0 else None
        res.append({
            "cola": c,
            "color": meta.get("color", "#38bdf8"),
            "meta_fcr": float(meta["fcr"]),
            "meta_aht": float(meta["aht"]),
            "agentes": len(sub),
            "cumplen_key": int(sub["Cumple_Key"].sum()) if not sub.empty else 0,
            "en_ranking": int((sub["TOTAL_PTOS"] >= 1).sum()) if not sub.empty else 0,
            "doble_pto": int((sub["TOTAL_PTOS"] == 2).sum()) if not sub.empty else 0,
            "ptos_fcr": int(sub["PTOS_FCR"].sum()) if not sub.empty else 0,
            "ptos_aht": int(sub["PTOS_AHT"].sum()) if not sub.empty else 0,
            "total_ptos": int(sub["TOTAL_PTOS"].sum()) if not sub.empty else 0,
            "llamadas": tot_llam,
            "aht_real": aht_real,
            "fcr_real": fcr_real,
        })
    return res


def _build_cola_summary_dual(m: pd.DataFrame, cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    metas = cfg.get("metas", DEFAULT_CONFIG["metas"])
    order = ["General", "Soho", "OTT", "EasY", "Factura", "Canjes"]
    res = []
    for c in order:
        sub = m[m["Cola_Ranking"] == c] if not m.empty else pd.DataFrame()
        meta = metas.get(c, {"fcr": 68.0, "aht": 675.0, "color": "#38bdf8"})
        tot_llam = safe_int(sub["Atendidas_AHT"].sum()) if not sub.empty else 0
        aht_real = safe_float((sub["AHT_Dia"].fillna(0) * sub["Atendidas_AHT"]).sum() / tot_llam, 1) if tot_llam > 0 else None
        tot_fcr_l = safe_int(sub["Llamadas_FCR"].sum()) if not sub.empty else 0
        tot_fcr_r = safe_int(sub["Rellamadas_7D"].sum()) if not sub.empty else 0
        fcr_real = safe_float((1.0 - tot_fcr_r / tot_fcr_l) * 100.0, 2) if tot_fcr_l > 0 else None
        res.append({
            "cola": c,
            "color": meta.get("color", "#38bdf8"),
            "meta_fcr": float(meta["fcr"]),
            "meta_aht": float(meta["aht"]),
            "agentes": len(sub),
            "cumplen_key": int(sub["Cumple_Key"].sum()) if not sub.empty else 0,
            "en_ranking": int((sub["TOTAL_PTOS"] >= 1).sum()) if not sub.empty else 0,
            "doble_pto": int((sub["TOTAL_PTOS"] == 2).sum()) if not sub.empty else 0,
            "ptos_fcr": int(sub["PTOS_FCR"].sum()) if not sub.empty else 0,
            "ptos_aht": int(sub["PTOS_AHT"].sum()) if not sub.empty else 0,
            "total_ptos": int(sub["TOTAL_PTOS"].sum()) if not sub.empty else 0,
            "llamadas": tot_llam,
            "aht_real": aht_real,
            "fcr_real": fcr_real,
        })
    return res


def _build_cola_summary_period(sub_daily: pd.DataFrame, agg_df: pd.DataFrame, cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    metas = cfg.get("metas", DEFAULT_CONFIG["metas"])
    order = ["General", "Soho", "OTT", "EasY", "Factura", "Canjes"]
    res = []
    for c in order:
        sd = sub_daily[sub_daily["Cola_Ranking"] == c] if not sub_daily.empty else pd.DataFrame()
        sa = agg_df[agg_df["Cola_Ranking"] == c] if not agg_df.empty else pd.DataFrame()
        meta = metas.get(c, {"fcr": 68.0, "aht": 675.0, "color": "#38bdf8"})
        tot_llam = safe_int(sd["Atendidas_Total"].sum()) if not sd.empty else 0
        aht_real = safe_float((sd["AHT_Dia"].fillna(0) * sd["Atendidas_Total"]).sum() / tot_llam, 1) if tot_llam > 0 else None
        closed_sd = sd[sd["FCR_Estado"] == "Cerrado"] if not sd.empty else pd.DataFrame()
        tot_fcr_l = safe_int(closed_sd["Llamadas_FCR"].sum()) if not closed_sd.empty else 0
        tot_fcr_r = safe_int(closed_sd["Rellamadas_7D"].sum()) if not closed_sd.empty else 0
        fcr_real = safe_float((1.0 - tot_fcr_r / tot_fcr_l) * 100.0, 2) if tot_fcr_l > 0 else None
        res.append({
            "cola": c,
            "color": meta.get("color", "#38bdf8"),
            "meta_fcr": float(meta["fcr"]),
            "meta_aht": float(meta["aht"]),
            "agentes": len(sa),
            "cumplen_key": int((sa["Dias_Con_Llave"] > 0).sum()) if not sa.empty else 0,
            "en_ranking": int((sa["TOTAL_PTOS"] >= 1).sum()) if not sa.empty else 0,
            "doble_pto": int((sa["Dias_Doble_Pto"] > 0).sum()) if not sa.empty else 0,
            "ptos_fcr": int(sa["PTOS_FCR"].sum()) if not sa.empty else 0,
            "ptos_aht": int(sa["PTOS_AHT"].sum()) if not sa.empty else 0,
            "total_ptos": int(sa["TOTAL_PTOS"].sum()) if not sa.empty else 0,
            "llamadas": tot_llam,
            "aht_real": aht_real,
            "fcr_real": fcr_real,
        })
    return res


def _build_daily_evolution(df: pd.DataFrame, max_days: int = 31) -> List[Dict[str, Any]]:
    if df.empty:
        return []
    g = df.groupby("Fecha", as_index=False).agg(
        agentes=("UsuarioAgente", "nunique"),
        llamadas=("Atendidas_Total", "sum"),
        media_key=("Media_Global_Key", "first"),
        cumplen_key=("Cumple_Key", "sum"),
        en_ranking=("TOTAL_PTOS", lambda s: int((s >= 1).sum())),
        doble_pto=("TOTAL_PTOS", lambda s: int((s == 2).sum())),
        ptos_fcr=("PTOS_FCR", "sum"),
        ptos_aht=("PTOS_AHT", "sum"),
        fcr_estado=("FCR_Estado", "first"),
    ).sort_values("Fecha").tail(max_days)

    rows = []
    for _, r in g.iterrows():
        rows.append({
            "fecha": str(r["Fecha"]),
            "agentes": safe_int(r["agentes"]),
            "llamadas": safe_int(r["llamadas"]),
            "media_key": safe_float(r["media_key"], 2),
            "cumplen_key": safe_int(r["cumplen_key"]),
            "en_ranking": safe_int(r["en_ranking"]),
            "doble_pto": safe_int(r["doble_pto"]),
            "ptos_fcr": safe_int(r["ptos_fcr"]),
            "ptos_aht": safe_int(r["ptos_aht"]),
            "fcr_estado": str(r["fcr_estado"]),
        })
    return rows


def _public_config(cfg: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "metas": cfg.get("metas", DEFAULT_CONFIG["metas"]),
        "key_mode": cfg.get("key_mode", "exact"),
        "supervisor_overrides": cfg.get("supervisor_overrides", {}),
    }


def _public_sync(st: Dict[str, Any]) -> Dict[str, Any]:
    bridge_online = False
    last_seen = st.get("bridge_last_seen")
    if last_seen:
        try:
            dt = datetime.strptime(last_seen, "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ_CO)
            delta = (datetime.now(TZ_CO) - dt).total_seconds()
            bridge_online = delta <= 120
        except Exception:
            bridge_online = False
    out = dict(st)
    out["bridge_online"] = bridge_online
    return out


# ==============================================================================
# FASTAPI APP
# ==============================================================================
app = FastAPI(title="Ranking FCR & AHT — Kestrel Telecom UNIT_A", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


class ConfigUpdateRequest(BaseModel):
    pin: str
    metas: Dict[str, Dict[str, Any]]
    key_mode: str = "exact"
    supervisor_overrides: Dict[str, str] = {}
    new_pin: Optional[str] = None


class SyncTriggerRequest(BaseModel):
    pin: str
    requested_by: str = "Operación"


class BridgeStatusRequest(BaseModel):
    token: str
    status: str
    message: str = ""
    duration_sec: Optional[float] = None


@app.get("/", response_class=HTMLResponse)
def serve_home():
    index_path = os.path.join(STATIC_DIR, "index.html")
    if not os.path.exists(index_path):
        return HTMLResponse("<h1>Ranking FCR & AHT</h1><p>index.html no encontrado.</p>", status_code=404)
    return FileResponse(index_path)


@app.get("/api/health")
def api_health():
    return {"ok": True, "time": now_co_str()}


@app.get("/api/overview")
def api_overview(
    modo: str = Query("hoy", pattern="^(hoy|dia|acumulado)$"),
    fecha_inicio: Optional[str] = Query(None),
    fecha_fin: Optional[str] = Query(None),
    cola: str = Query("Todas"),
    acm: str = Query("Todos"),
    supervisor: str = Query("Todos"),
    search: str = Query(""),
):
    return compute_dashboard_payload(
        modo=modo,
        fecha_inicio=fecha_inicio,
        fecha_fin=fecha_fin,
        cola=cola,
        acm=acm,
        supervisor=supervisor,
        search=search,
    )


@app.get("/api/config")
def api_get_config():
    return _public_config(load_config())


@app.post("/api/config")
def api_update_config(req: ConfigUpdateRequest):
    cfg = load_config()
    if req.pin.strip() != str(cfg.get("admin_pin", "2026")).strip():
        raise HTTPException(status_code=403, detail="PIN incorrecto.")

    cleaned_metas = {}
    for cola_name, vals in req.metas.items():
        cleaned_metas[cola_name] = {
            "fcr": float(vals.get("fcr", 68.0)),
            "aht": float(vals.get("aht", 675.0)),
            "color": str(vals.get("color", cfg["metas"].get(cola_name, {}).get("color", "#38bdf8"))),
        }
    cfg["metas"] = cleaned_metas
    cfg["key_mode"] = req.key_mode if req.key_mode in ("exact", "floor") else "exact"
    cfg["supervisor_overrides"] = {
        k.strip(): v.strip() for k, v in (req.supervisor_overrides or {}).items() if k.strip() and v.strip()
    }
    if req.new_pin and len(req.new_pin.strip()) >= 4:
        cfg["admin_pin"] = req.new_pin.strip()

    save_config(cfg)
    return {"ok": True, "config": _public_config(cfg)}


@app.get("/api/sync/status")
def api_sync_status():
    return _public_sync(load_sync_state())


@app.post("/api/sync/request")
def api_sync_request(req: SyncTriggerRequest):
    cfg = load_config()
    if req.pin.strip() != str(cfg.get("admin_pin", "2026")).strip():
        raise HTTPException(status_code=403, detail="PIN incorrecto.")

    st = load_sync_state()
    st["sync_requested"] = True
    st["requested_by"] = (req.requested_by or "Operación").strip()[:60]
    st["requested_at"] = now_co_str()
    st["status"] = "pending"
    st["message"] = f"Solicitud enviada por {st['requested_by']} — esperando respuesta del puente SQL..."
    save_sync_state(st)
    return {"ok": True, "sync": _public_sync(st)}


@app.get("/api/bridge/poll")
def api_bridge_poll(token: str = Query(...)):
    cfg = load_config()
    if token != cfg.get("bridge_token"):
        raise HTTPException(status_code=403, detail="Token de puente inválido.")

    st = load_sync_state()
    st["bridge_last_seen"] = now_co_str()
    should_sync = bool(st.get("sync_requested", False))
    save_sync_state(st)
    return {"ok": True, "should_sync": should_sync, "requested_by": st.get("requested_by")}


@app.post("/api/bridge/status")
def api_bridge_status(req: BridgeStatusRequest):
    cfg = load_config()
    if req.token != cfg.get("bridge_token"):
        raise HTTPException(status_code=403, detail="Token de puente inválido.")

    st = load_sync_state()
    st["bridge_last_seen"] = now_co_str()
    st["status"] = req.status
    st["message"] = req.message
    if req.duration_sec is not None:
        st["last_duration_sec"] = round(req.duration_sec, 1)
    if req.status in ("error", "done"):
        st["sync_requested"] = False
    save_sync_state(st)
    return {"ok": True}


@app.post("/api/bridge/upload")
async def api_bridge_upload(
    token: str = Form(...),
    duration_sec: float = Form(0.0),
    source: str = Form("Puente SQL Automático"),
    file: UploadFile = File(...),
):
    cfg = load_config()
    if token != cfg.get("bridge_token"):
        raise HTTPException(status_code=403, detail="Token de puente inválido.")

    content = await file.read()
    if not content or len(content) < 50:
        raise HTTPException(status_code=400, detail="Archivo CSV vacío o inválido.")

    tmp_path = CSV_PATH + ".tmp"
    with open(tmp_path, "wb") as f:
        f.write(content)
    os.replace(tmp_path, CSV_PATH)

    df = load_dataframe(force=True)
    max_date = str(df["Fecha"].max()) if not df.empty else None
    closed_df = df[df["FCR_Estado"] == "Cerrado"] if not df.empty else pd.DataFrame()
    last_closed = str(closed_df["Fecha"].max()) if not closed_df.empty else None

    st = load_sync_state()
    ts = now_co_str()
    st["last_updated"] = ts
    st["last_aht_date"] = max_date
    st["last_fcr_closed_date"] = last_closed
    st["total_rows"] = int(len(df))
    st["sync_requested"] = False
    st["bridge_last_seen"] = ts
    st["status"] = "done"
    st["last_duration_sec"] = round(duration_sec, 1)
    st["message"] = f"Actualizado correctamente ({len(df):,} registros · AHT al {max_date} · FCR cerrado al {last_closed})"
    hist = st.get("history", [])
    hist.insert(0, {
        "timestamp": ts,
        "source": source,
        "requested_by": st.get("requested_by") or source,
        "rows": int(len(df)),
        "duration_sec": round(duration_sec, 1),
    })
    st["history"] = hist[:20]
    st["requested_by"] = None
    save_sync_state(st)
    return {"ok": True, "rows": len(df), "last_aht_date": max_date, "last_fcr_closed_date": last_closed}


@app.get("/api/export/excel")
def api_export_excel(
    modo: str = Query("hoy", pattern="^(hoy|dia|acumulado)$"),
    fecha_inicio: Optional[str] = Query(None),
    fecha_fin: Optional[str] = Query(None),
    cola: str = Query("Todas"),
    acm: str = Query("Todos"),
    supervisor: str = Query("Todos"),
    search: str = Query(""),
):
    payload = compute_dashboard_payload(
        modo=modo,
        fecha_inicio=fecha_inicio,
        fecha_fin=fecha_fin,
        cola=cola,
        acm=acm,
        supervisor=supervisor,
        search=search,
    )
    if payload.get("empty"):
        raise HTTPException(status_code=404, detail="No hay datos para exportar.")

    df_rank = pd.DataFrame(payload["ranking_oficial"])
    df_near = pd.DataFrame(payload["casi_alcanzan"])
    df_colas = pd.DataFrame(payload["resumen_colas"])

    ts_file = datetime.now(TZ_CO).strftime("%Y%m%d_%H%M")
    try:
        import openpyxl  # noqa: F401
        buf = io.BytesIO()
        with pd.ExcelWriter(buf, engine="openpyxl") as writer:
            df_rank.to_excel(writer, index=False, sheet_name="Ranking_Oficial")
            df_near.to_excel(writer, index=False, sheet_name="Casi_Alcanzan")
            df_colas.to_excel(writer, index=False, sheet_name="Resumen_Colas")
        buf.seek(0)
        return StreamingResponse(
            buf,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="Ranking_FCR_AHT_{ts_file}.xlsx"'},
        )
    except Exception:
        # Fallback CSV si openpyxl no estuviera instalado
        csv_buf = io.StringIO()
        df_rank.to_csv(csv_buf, index=False)
        return StreamingResponse(
            io.BytesIO(csv_buf.getvalue().encode("utf-8-sig")),
            media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="Ranking_FCR_AHT_{ts_file}.csv"'},
        )
