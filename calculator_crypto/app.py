# app.py
import streamlit as st
import pandas as pd
from io import BytesIO
import time

from logic.transformers import transformar_csv_exchange
from logic.tax_calculator import (
    calcular_fifo,
    calcular_irpf_ingresos,
    calcular_irpf_ganancias
)
from logic.report_generator import exportar_excel

def extraer_cuota(irpf_ret):
    """
    Dado el retorno de calcular_irpf_* (tuple o DataFrame),
    devuelve siempre un float con la cuota de IRPF.
    """
    if isinstance(irpf_ret, tuple):
        _, cuota = irpf_ret
        return float(cuota)
    if isinstance(irpf_ret, pd.DataFrame) and not irpf_ret.empty:
        for col in irpf_ret.columns:
            if 'irpf' in col.lower():
                return float(irpf_ret[col].iloc[0])
        first_val = pd.to_numeric(irpf_ret.iloc[0, 0], errors='coerce')
        return float(first_val) if not pd.isna(first_val) else 0.0
    return 0.0


def _for_streamlit_display(df: pd.DataFrame) -> pd.DataFrame:
    """Rellena nulos solo en columnas de texto para no romper Arrow en numéricas."""
    out = df.copy()
    for col in out.columns:
        if pd.api.types.is_object_dtype(out[col]):
            out[col] = out[col].fillna("")
    return out


def _agrupar_ganancias_por_moneda(df_resultados: pd.DataFrame) -> pd.DataFrame:
    if df_resultados.empty or 'cripto' not in df_resultados.columns:
        return pd.DataFrame(columns=[
            'cripto', 'operaciones', 'cantidad_vendida', 'valor_transmision_neto_eur',
            'coste_adquisicion_total_eur', 'ganancia_perdida_eur'
        ])

    cols_sum = [
        'cantidad_vendida', 'valor_transmision_bruto_eur', 'comision_venta_eur',
        'valor_transmision_neto_eur', 'coste_adquisicion_total_eur', 'ganancia_perdida_eur'
    ]
    agg_dict = {col: 'sum' for col in cols_sum if col in df_resultados.columns}

    grouped = df_resultados.groupby('cripto', as_index=False).agg(agg_dict)
    grouped['operaciones'] = df_resultados.groupby('cripto').size().values

    # Orden preferente por ganancia, si existe
    sort_col = 'ganancia_perdida_eur' if 'ganancia_perdida_eur' in grouped.columns else 'cripto'
    grouped = grouped.sort_values(sort_col, ascending=False)

    # Reordenar columnas para una salida más clara
    desired_order = [
        'cripto', 'operaciones', 'cantidad_vendida', 'valor_transmision_bruto_eur',
        'comision_venta_eur', 'valor_transmision_neto_eur', 'coste_adquisicion_total_eur',
        'ganancia_perdida_eur'
    ]
    grouped = grouped[[c for c in desired_order if c in grouped.columns]]
    return grouped


def _agrupar_ingresos_por_moneda(df_ingresos: pd.DataFrame) -> pd.DataFrame:
    if df_ingresos.empty or 'cripto' not in df_ingresos.columns:
        return pd.DataFrame(columns=['cripto', 'operaciones', 'cantidad', 'valor_eur', 'fee_eur'])

    cols_sum = ['cantidad', 'valor_eur', 'fee_eur']
    agg_dict = {col: 'sum' for col in cols_sum if col in df_ingresos.columns}

    grouped = df_ingresos.groupby('cripto', as_index=False).agg(agg_dict)
    grouped['operaciones'] = df_ingresos.groupby('cripto').size().values

    sort_col = 'valor_eur' if 'valor_eur' in grouped.columns else 'cripto'
    grouped = grouped.sort_values(sort_col, ascending=False)

    desired_order = ['cripto', 'operaciones', 'cantidad', 'valor_eur', 'fee_eur']
    grouped = grouped[[c for c in desired_order if c in grouped.columns]]
    return grouped

def main():
    st.set_page_config(page_title="Calculadora Impuestos Cripto 2025", layout="wide")
    st.title("📊 Calculadora de Ganancias/Pérdidas Cripto 2025")

    # 1) Selección de exchange
    exchange = st.selectbox("Selecciona el exchange", ["Binance", "Koinly"])

    # 2) Subida de CSVs
    archivos = st.file_uploader("Sube tus CSVs", type="csv", accept_multiple_files=True)
    if not archivos:
        st.info("Por favor, sube al menos un CSV.")
        return

    # Barra de progreso
    total = len(archivos)
    progress = st.progress(0)
    step = 0

    # 3) Transformar y recopilar errores
    dfs, errores_precio = [], []
    for f in archivos:
        df_raw = pd.read_csv(f)
        try:
            df_std, errs = transformar_csv_exchange(df_raw, exchange)
        except ValueError as e:
            st.error(f"«{f.name}»: {e}")
            continue
        dfs.append(df_std)
        errores_precio.extend(errs)

        # Actualizar progreso
        step += 1
        progress.progress(step / total)

    if not dfs:
        st.warning("No hay CSVs válidos.")
        return

    if errores_precio:
        st.warning(f"No se pudo valorar {len(errores_precio)} operaciones por falta de precio histórico.")
        with st.expander("Ver símbolos/fechas sin precio"):
            errores_unicos = sorted({(str(sym), str(fecha)) for sym, fecha in errores_precio})
            st.dataframe(pd.DataFrame(errores_unicos, columns=["cripto", "fecha"]))

    # 4–6) Conversión USD→EUR y limpieza
    df_ops = pd.concat(dfs, ignore_index=True)
    df_ops['fecha'] = pd.to_datetime(df_ops['fecha']).dt.date
    df_ops = df_ops.sort_values('fecha')

    # 7) FIFO solo sobre ventas/pérdidas
    df_resultados = calcular_fifo(df_ops)
    if 'fecha_venta' in df_resultados.columns:
        df_resultados = df_resultados.rename(columns={'fecha_venta': 'fecha'})

    df_ganancias_agrupadas = _agrupar_ganancias_por_moneda(df_resultados)

    # 7b) Ingresos cripto
    df_ingresos = pd.concat(dfs, ignore_index=True)
    df_ingresos = (
        df_ingresos[df_ingresos['tipo']=="Ingreso"]
                   .dropna(subset=['cripto','valor_eur'])
                   .reset_index(drop=True)
    )
    df_ingresos_agrupados = _agrupar_ingresos_por_moneda(df_ingresos)

    # 8a) Ganancias patrimoniales
    st.subheader("🔍 Detalle de ventas con lotes origen (FIFO)")
    cols_detalle = [
        "fecha", "cripto", "cantidad_vendida",
        "precio_unitario_compra_eur", "precio_unitario_venta_eur",
        "ganancia_perdida_eur", "lotes_origen_info"
    ]
    cols_existentes = [c for c in cols_detalle if c in df_resultados.columns]
    st.dataframe(_for_streamlit_display(df_resultados[cols_existentes]))

    st.markdown("---")

    # 8a-b) Análisis de ganancias patrimoniales (resumen)
    st.subheader("📈 Análisis de ganancias patrimoniales (resumen)")
    required_gan_cols = {'fecha', 'cripto', 'ganancia_perdida_eur'}
    if required_gan_cols.issubset(df_resultados.columns):
        df_gan = (
            df_resultados[['fecha', 'cripto', 'ganancia_perdida_eur']]
            .rename(columns={'ganancia_perdida_eur': 'ganancia'})
        )
    else:
        df_gan = pd.DataFrame(columns=['fecha', 'cripto', 'ganancia'])
    totales = df_gan.groupby("cripto")["ganancia"].sum()
    validas = totales[totales != 0].index
    df_gan = df_gan[df_gan["cripto"].isin(validas)]
    st.table(_for_streamlit_display(df_gan))

    ganancia_neta = df_gan['ganancia'].sum()
    cuota_irpf_gan = extraer_cuota(calcular_irpf_ganancias(df_resultados))

    st.metric("💰 Ganancia neta 2025", f"{ganancia_neta:.2f} €")
    st.metric("📌 IRPF estimado 2026", f"{cuota_irpf_gan:.2f} €")

    st.markdown("---")

    st.subheader("🧾 Resumen agrupado por moneda (formato Hacienda)")
    if not df_ganancias_agrupadas.empty:
        st.caption(
            f"Se muestran {len(df_ganancias_agrupadas)} monedas agrupadas. "
            f"Este formato reduce el detalle por operación y deja un resumen útil para el IRPF."
        )
        st.dataframe(_for_streamlit_display(df_ganancias_agrupadas))
    else:
        st.info("No hay ventas con ganancia/pérdida para agrupar por moneda.")

    st.markdown("---")

    # 8b) Ingresos cripto (staking, airdrops, intereses)
    st.subheader("🤑 Ingresos cripto (staking, airdrops, intereses)")
    st.table(_for_streamlit_display(df_ingresos))

    total_ingresos = df_ingresos['valor_eur'].sum()
    cuota_irpf_ing = extraer_cuota(calcular_irpf_ingresos(df_ingresos))

    st.metric("📊 Total ingresos 2025", f"{total_ingresos:.2f} €")
    st.metric("📌 IRPF ingresos estimado 2026", f"{cuota_irpf_ing:.2f} €")

    st.markdown("---")

    st.subheader("🧾 Ingresos agrupados por moneda")
    if not df_ingresos_agrupados.empty:
        st.caption(
            f"Se muestran {len(df_ingresos_agrupados)} monedas con ingresos agregados por cripto."
        )
        st.dataframe(_for_streamlit_display(df_ingresos_agrupados))
    else:
        st.info("No hay ingresos para agrupar por moneda.")

    st.markdown("---")

    # 11) Exportar reporte
    excel_io: BytesIO = exportar_excel(
        df_resultados,
        df_ingresos,
        df_ganancias_agrupadas,
        df_ingresos_agrupados,
    )
    # Aseguramos barra al 100%
    progress.progress(1.0)
    time.sleep(0.1)

    st.download_button(
        "📥 Descargar reporte (.xlsx)",
        data=excel_io.getvalue(),
        file_name="reporte_cripto_2025.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )

if __name__ == "__main__":
    main()








