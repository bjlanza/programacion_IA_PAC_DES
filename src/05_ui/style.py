"""
style.py - Identidad visual de ilerna.es para el dashboard Streamlit.

Colores: azul #49B9CE, morado #8A7AAF, texto #333333. Fuente Montserrat.

Módulo de estilo del dashboard (src/05_ui/app.py): CSS de marca inyectado con
``st.markdown``, logo SVG y pie de página. Lee los recursos de ``assets/``
(favicon y logo). No usa variables de entorno ni servicios externos (solo la
fuente Montserrat desde Google Fonts en el navegador).
"""

from pathlib import Path

import streamlit as st

ASSETS = Path(__file__).parent / "assets"
"""Directorio con los recursos gráficos (``src/05_ui/assets``)."""
FAVICON = ASSETS / "favicon-32x32.png"
"""Icono de la pestaña del navegador."""
LOGO_PATH = ASSETS / "ilerna_logo.svg"
"""Logo iLERNA en SVG."""

AZUL = "#49B9CE"
"""Color corporativo azul (usable en gráficos Plotly)."""
MORADO = "#8A7AAF"
"""Color corporativo morado."""

_CSS = """
<style>
@import url('https://fonts.googleapis.com/css2?family=Montserrat:wght@400;700&display=swap');

html, body, [class*="st-"], .stApp, button, input, textarea {
    font-family: 'Montserrat', sans-serif;
}
/* conserva la fuente de iconos de Streamlit */
[data-testid="stIconMaterial"], .material-symbols-rounded, [class*="material-icons"] {
    font-family: 'Material Symbols Rounded' !important;
}
.stApp {
    background: linear-gradient(135deg, #ffffff 0%, #f5f5f5 100%);
    color: #333333;
}
[data-testid="stSidebar"] {
    background: #fafafa;
    border-right: 1px solid #e5e5e5;
}

/* Cabeceras: alternan azul / morado */
.stApp h1 { color: #49B9CE; font-weight: 700; }
.stApp h2, .stApp h3 { font-weight: 700; }
.stApp h2:nth-of-type(odd), .stApp h3:nth-of-type(odd) { color: #49B9CE; }
.stApp h2:nth-of-type(even), .stApp h3:nth-of-type(even) { color: #8A7AAF; }
.stCaption, [data-testid="stCaptionContainer"] { color: #555555; }

/* Tarjetas */
[data-testid="stMetric"],
[data-testid="stExpander"],
[data-testid="stVerticalBlockBorderWrapper"]:has(> div > [data-testid="stVerticalBlock"]) > div[style*="border"],
div[data-testid="stForm"] {
    background: #ffffff;
    border: 1px solid #e5e5e5;
    border-radius: 1.5rem;
}
[data-testid="stMetric"] { padding: 0.8rem 1.2rem; box-shadow: 0 2px 8px rgba(0,0,0,0.04); }
[data-testid="stMetricValue"] { color: #49B9CE; font-weight: 700; }
[data-testid="stExpander"] details { border: none; border-radius: 1.5rem; }
[data-testid="stAlert"] { border-radius: 1rem; }
[data-testid="stDataFrame"] { border: 1px solid #e5e5e5; border-radius: 1rem; overflow: hidden; }

/* Pestanas */
.stTabs [data-baseweb="tab-list"] { gap: 0.25rem; border-bottom: 1px solid #e5e5e5; }
.stTabs [data-baseweb="tab"] { color: #555555; font-weight: 400; }
.stTabs [aria-selected="true"] { color: #49B9CE; font-weight: 700; }
.stTabs [data-baseweb="tab-highlight"] { background-color: #49B9CE; height: 3px; }

/* Botones */
.stButton > button, .stDownloadButton > button, [data-testid="stFormSubmitButton"] > button {
    background: #49B9CE; color: #ffffff; border: none;
    border-radius: 2rem; font-weight: 700; padding: 0.4rem 1.4rem;
    transition: background 0.2s;
}
.stButton > button:hover, .stDownloadButton > button:hover,
[data-testid="stFormSubmitButton"] > button:hover {
    background: #8A7AAF; color: #ffffff; border: none;
}
.stButton > button:focus:not(:active) { color: #ffffff; border: none; }

/* Cabecera propia y rejillas */
.il-cabecera {
    background: linear-gradient(to right, #E8F7FA, #F0EDF5);
    border-radius: 1.5rem; padding: 1.2rem 1.6rem; margin-bottom: 1rem;
}
.il-cabecera h1 { margin: 0; padding: 0; font-size: 1.8rem; }
.il-cabecera p { margin: 0.3rem 0 0 0; color: #555555; }
.il-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 1rem; }
.il-card { background: #ffffff; border: 1px solid #e5e5e5; border-radius: 1.5rem; padding: 1rem 1.2rem; }

/* Pie */
.il-pie {
    margin-top: 2.5rem; padding: 1.5rem; text-align: center;
    background: linear-gradient(to right, #E8F7FA, #F0EDF5);
    border-radius: 1.5rem; color: #555555;
}
.il-pie .il-pie-titulo { color: #49B9CE; font-size: 1.6rem; font-weight: 700; }
.il-pie a { color: #8A7AAF; font-weight: 700; text-decoration: none; }
.il-pie a:hover { color: #49B9CE; }
.il-pie p { margin: 0.3rem 0; }
</style>
"""


def logo_svg(dark: bool = False) -> str:
    """SVG del logo iLERNA; con dark=True las letras pasan a blanco.

    Args:
        dark: Si es True, sustituye el color de las letras (#010202) por blanco
            para usarlo sobre fondos oscuros.

    Returns:
        Contenido del SVG como texto.
    """
    svg = LOGO_PATH.read_text(encoding="utf-8")
    return svg.replace("#010202", "#FFFFFF") if dark else svg


def aplicar_estilo() -> None:
    """Inyecta el CSS de marca y muestra el logo en la barra lateral/cabecera."""
    st.markdown(_CSS, unsafe_allow_html=True)
    st.logo(str(LOGO_PATH), size="large", link="https://www.ilerna.es")


def cabecera(titulo: str, subtitulo: str = "") -> None:
    """Cabecera con degradado de marca.

    Args:
        titulo: Texto del título (admite HTML; se inserta sin escapar).
        subtitulo: Texto opcional bajo el título.
    """
    sub = f"<p>{subtitulo}</p>" if subtitulo else ""
    st.markdown(f'<div class="il-cabecera"><h1>{titulo}</h1>{sub}</div>', unsafe_allow_html=True)


def pie_ilerna() -> None:
    """Pie estandar de ilerna.es."""
    st.markdown(
        '<div class="il-pie">'
        '<div class="il-pie-titulo">iLERNA</div>'
        "<p>Curso de Especialización en Inteligencia Artificial y Big Data</p>"
        '<p><a href="https://www.ilerna.es" target="_blank" rel="noopener">www.ilerna.es</a></p>'
        "<p>Centro oficial de FP online y presencial. Titulaciones 100% oficiales. "
        "¡Sin pruebas libres!</p></div>",
        unsafe_allow_html=True,
    )
