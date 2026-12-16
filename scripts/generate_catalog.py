"""Generate the demo store catalog (src/ucp_shopping_agent/store/data/catalog.json).

"Rebote" is a fictional basketball shop. Every product, price and rating is
made up for demonstration; no real brands are used.

Run: uv run python scripts/generate_catalog.py
"""

from __future__ import annotations

import itertools
import json
import re
import unicodedata
from collections.abc import Callable
from pathlib import Path
from typing import Any

OUT = Path(__file__).resolve().parents[1] / "src/ucp_shopping_agent/store/data/catalog.json"

SHOE_SIZES = ["40", "41", "42", "43", "44", "45", "46"]
APPAREL_SIZES = ["S", "M", "L", "XL"]
DEFAULT_STOCK = 40


def slug(text: str) -> str:
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "", ascii_text.lower())


def make(
    pid: str,
    sku: str,
    title: str,
    description: str,
    category: str,
    tags: list[str],
    rating: tuple[float, int],
    price: int | Callable[[dict[str, str]], int],
    axes: dict[str, list[str]] | None = None,
    stock: dict[str, int] | None = None,
    list_price: int | None = None,
) -> dict[str, Any]:
    """One product. `stock` overrides the default stock by variant key, e.g. {"46_negro": 0}."""
    axes = axes or {}
    variants = []
    for combo in itertools.product(*axes.values()) if axes else [()]:
        options = dict(zip(axes, combo, strict=True))
        key = "_".join(slug(value) for value in combo)
        variant: dict[str, Any] = {
            "id": f"var_{pid}_{key}" if key else f"var_{pid}",
            "sku": f"{sku}-{key.replace('_', '-').upper()}" if key else sku,
            "options": options,
            "price": price(options) if callable(price) else price,
            "stock": (stock or {}).get(key, DEFAULT_STOCK),
        }
        if list_price:
            variant["list_price"] = list_price
        variants.append(variant)
    return {
        "id": f"prod_{pid}",
        "handle": pid.replace("_", "-"),
        "title": title,
        "description": description,
        "categories": [category],
        "tags": tags,
        "rating": {"value": rating[0], "count": rating[1]},
        "options": [{"name": name, "values": values} for name, values in axes.items()],
        "variants": variants,
    }


PRODUCTS = [
    # ------------------------------------------------------------- Balones
    make(
        "balon_interior", "BAL-INT",
        "Balón de baloncesto de piel sintética para interior",
        "Balón de competición de piel sintética con canales profundos para un agarre firme. "
        "Para pabellón y parqué; no recomendado para exterior.",
        "Balones", ["balón", "interior", "competición", "piel sintética"], (4.7, 182),
        price=lambda o: {"6": 5490, "7": 5990}[o["Talla"]],
        axes={"Talla": ["6", "7"]},
        stock={"6": 4},
    ),
    make(
        "balon_exterior", "BAL-EXT",
        "Balón de baloncesto de goma para exterior",
        "Balón de goma resistente a la abrasión, pensado para pistas de asfalto y cemento.",
        "Balones", ["balón", "exterior", "calle", "goma"], (4.4, 356),
        price=lambda o: {"5": 1990, "6": 2190, "7": 2490}[o["Talla"]],
        axes={"Talla": ["5", "6", "7"]},
        stock={"7": 0},
    ),
    make(
        "balon_mini", "BAL-MIN-3",
        "Minibalón de baloncesto (talla 3)",
        "Balón pequeño de goma para niños de hasta 7 años y para minicanastas.",
        "Balones", ["balón", "niños", "mini", "talla 3"], (4.5, 64),
        price=1290,
    ),
    # ------------------------------------------------------------- Calzado
    make(
        "zapatillas_cana_alta", "ZAP-ALT",
        "Zapatillas de baloncesto de caña alta",
        "Zapatillas de caña alta con sujeción de tobillo, amortiguación en el talón y suela "
        "de goma para pista interior.",
        "Calzado", ["zapatillas", "caña alta", "tobillo", "amortiguación"], (4.6, 241),
        price=11990,
        list_price=13990,
        axes={"Talla": SHOE_SIZES, "Color": ["Negro", "Blanco"]},
        stock={"46_negro": 0, "40_blanco": 0, "41_negro": 2, "44_blanco": 3},
    ),
    make(
        "zapatillas_cana_baja", "ZAP-BAJ",
        "Zapatillas de baloncesto de caña baja",
        "Zapatillas ligeras de caña baja para jugadores rápidos. Suela de goma con dibujo "
        "en espiga para interior y exterior.",
        "Calzado", ["zapatillas", "caña baja", "ligeras", "exterior"], (4.3, 117),
        price=8990,
        axes={"Talla": SHOE_SIZES},
        stock={"40": 0, "45": 1},
    ),
    # ---------------------------------------------------------------- Ropa
    make(
        "camiseta_reversible", "CAM-REV",
        "Camiseta de entrenamiento reversible",
        "Camiseta sin mangas de malla transpirable con dos colores, uno por cada cara, para "
        "hacer equipos en los entrenamientos.",
        "Ropa", ["camiseta", "reversible", "entrenamiento", "equipos"], (4.5, 98),
        price=2490,
        axes={"Talla": APPAREL_SIZES, "Color": ["Azul/Blanco", "Rojo/Blanco"]},
        stock={"xl_rojoblanco": 0, "s_azulblanco": 3},
    ),
    make(
        "pantalon_corto", "PAN-COR",
        "Pantalón corto de baloncesto",
        "Pantalón corto holgado con cintura elástica y cordón interior. Tejido de secado rápido.",
        "Ropa", ["pantalón", "corto", "secado rápido"], (4.4, 143),
        price=2290,
        axes={"Talla": APPAREL_SIZES, "Color": ["Negro", "Azul marino"]},
        stock={"m_negro": 2},
    ),
    make(
        "calcetines_tecnicos", "CAL-TEC",
        "Calcetines técnicos de baloncesto (3 pares)",
        "Calcetines de media caña con acolchado en talón y puntera y zona elástica en el arco.",
        "Ropa", ["calcetines", "acolchados", "pack"], (4.6, 210),
        price=1490,
        axes={"Talla": ["39-42", "43-46"]},
    ),
    # -------------------------------------------------------- Protecciones
    make(
        "rodillera_acolchada", "ROD-ACO",
        "Rodillera acolchada de compresión",
        "Rodillera de compresión con almohadilla de espuma para proteger la rodilla en caídas.",
        "Protecciones", ["rodillera", "protección", "compresión"], (4.2, 76),
        price=1990,
        axes={"Talla": ["S", "M", "L"]},
        stock={"l": 0},
    ),
    make(
        "munequeras_rizo", "MUN-RIZ",
        "Muñequeras de rizo (2 unidades)",
        "Muñequeras de algodón de rizo para absorber el sudor.",
        "Protecciones", ["muñequeras", "sudor", "algodón"], (4.5, 51),
        price=690,
        axes={"Color": ["Negro", "Blanco", "Rojo"]},
    ),
    # ------------------------------------------------------------ Canastas
    make(
        "canasta_portatil", "CAN-POR",
        "Canasta portátil de altura regulable",
        "Canasta con base rellenable de agua o arena, tablero de policarbonato de 112 cm y "
        "altura regulable de 2,30 a 3,05 m.",
        "Canastas", ["canasta", "portátil", "regulable", "jardín"], (4.4, 39),
        price=34900,
        stock={"": 3},
    ),
    make(
        "aro_tablero_pared", "CAN-PAR",
        "Aro con tablero para pared",
        "Tablero de 90 cm con aro de acero y red, para fijar a la pared. Tornillería incluida.",
        "Canastas", ["aro", "tablero", "pared"], (4.1, 22),
        price=12900,
        stock={"": 0},
    ),
    make(
        "red_repuesto", "RED-REP",
        "Red de repuesto para aro",
        "Red de nailon de 12 enganches, compatible con aros estándar.",
        "Canastas", ["red", "repuesto", "aro"], (4.3, 88),
        price=990,
    ),
    # ---------------------------------------------------------- Accesorios
    make(
        "hinchador_aguja", "ACC-HIN",
        "Hinchador de mano con aguja",
        "Hinchador de doble acción con dos agujas de repuesto.",
        "Accesorios", ["hinchador", "aguja", "balón"], (4.2, 133),
        price=790,
    ),
    make(
        "mochila_balon", "ACC-MOC",
        "Mochila con compartimento para balón",
        "Mochila de 30 L con bolsillo inferior para un balón de talla 7 y otro para zapatillas.",
        "Accesorios", ["mochila", "bolsa", "balón", "zapatillas"], (4.6, 72),
        price=3990,
        axes={"Color": ["Negro", "Gris"]},
        stock={"gris": 5},
    ),
    make(
        "botella_deportiva", "ACC-BOT",
        "Botella deportiva de 750 ml",
        "Botella de plástico sin BPA con válvula antigoteo.",
        "Accesorios", ["botella", "agua", "hidratación"], (4.3, 95),
        price=1190,
    ),
    make(
        "pizarra_tactica", "ACC-PIZ",
        "Pizarra táctica magnética para entrenadores",
        "Pizarra con media pista y pista completa, fichas magnéticas y rotulador borrable.",
        "Accesorios", ["pizarra", "entrenador", "táctica"], (4.7, 41),
        price=2990,
        list_price=3490,
    ),
    make(
        "conos_entrenamiento", "ACC-CON",
        "Conos de entrenamiento (10 unidades)",
        "Conos flexibles de 23 cm para ejercicios de bote y desplazamientos.",
        "Accesorios", ["conos", "entrenamiento", "ejercicios"], (4.4, 57),
        price=1250,
    ),
]  # fmt: skip

CATALOG = {
    "store": {
        "name": "Rebote (tienda de demostración)",
        "currency": "EUR",
        "note": "Fictional basketball shop. Products, prices and ratings are made up for demonstration.",
    },
    "products": PRODUCTS,
}


def main() -> None:
    OUT.write_text(json.dumps(CATALOG, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    variants = sum(len(p["variants"]) for p in PRODUCTS)
    print(f"{len(PRODUCTS)} products, {variants} variants -> {OUT}")


if __name__ == "__main__":
    main()
