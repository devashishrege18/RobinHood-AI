"""
Step 2 of local crop pricing pipeline (runs inside backend/venv with scikit-learn + joblib):
Trains a HistGradientBoostingRegressor on the Agmarknet training split, evaluates
it on the chronological 2026 holdout set, and packages the trained model + hierarchical
lookup tables + Hindi/English crop aliases into backend/app/artifacts/crop_price_bundle.joblib.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
import joblib
import numpy as np
from sklearn.compose import ColumnTransformer
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.impute import SimpleImputer
from sklearn.metrics import mean_absolute_error, mean_absolute_percentage_error, r2_score
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import TargetEncoder

BASE_DIR = Path(__file__).resolve().parent
PROCESSED_DIR = BASE_DIR / "data" / "processed"
ARTIFACTS_DIR = BASE_DIR.parent / "app" / "artifacts"
ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)

# Comprehensive English/Hindi/Hinglish/regional aliases -> exact Agmarknet Commodity name
CROP_ALIASES: dict[str, str] = {
    "wheat": "Wheat",
    "gehun": "Wheat",
    "gehu": "Wheat",
    "kanak": "Wheat",
    "rice": "Rice",
    "chawal": "Rice",
    "paddy": "Paddy (Common)",
    "dhan": "Paddy (Common)",
    "basmati": "Paddy (Basmati)",
    "onion": "Onion",
    "pyaz": "Onion",
    "pyaj": "Onion",
    "kanda": "Onion",
    "tomato": "Tomato",
    "tamatar": "Tomato",
    "potato": "Potato",
    "aloo": "Potato",
    "alu": "Potato",
    "mustard": "Mustard",
    "sarson": "Mustard",
    "arhar": "Arhar (Tur/Red Gram)(Whole)",
    "tur": "Arhar (Tur/Red Gram)(Whole)",
    "toor": "Arhar (Tur/Red Gram)(Whole)",
    "tur dal": "Arhar Dal (Tur Dal)",
    "arhar dal": "Arhar Dal (Tur Dal)",
    "chana": "Bengal Gram (Gram)(Whole)",
    "gram": "Bengal Gram (Gram)(Whole)",
    "chana dal": "Bengal Gram Dal (Chana Dal)",
    "chickpea": "Kabuli Chana (Chickpeas-White)",
    "kabuli chana": "Kabuli Chana (Chickpeas-White)",
    "green chilli": "Green Chilli",
    "chilli": "Green Chilli",
    "mirch": "Green Chilli",
    "hari mirch": "Green Chilli",
    "lal mirch": "Dry Chillies",
    "dry chilli": "Dry Chillies",
    "garlic": "Garlic",
    "lahsun": "Garlic",
    "ginger": "Ginger (Green)",
    "adrak": "Ginger (Green)",
    "cabbage": "Cabbage",
    "patta gobhi": "Cabbage",
    "band gobhi": "Cabbage",
    "cauliflower": "Cauliflower",
    "phool gobhi": "Cauliflower",
    "gobhi": "Cauliflower",
    "brinjal": "Brinjal",
    "baingan": "Brinjal",
    "eggplant": "Brinjal",
    "bhindi": "Bhindi (Ladies Finger)",
    "okra": "Bhindi (Ladies Finger)",
    "ladies finger": "Bhindi (Ladies Finger)",
    "lady finger": "Bhindi (Ladies Finger)",
    "cotton": "Cotton",
    "kapas": "Cotton",
    "soybean": "Soyabean",
    "soyabean": "Soyabean",
    "soya": "Soyabean",
    "maize": "Maize",
    "corn": "Maize",
    "makka": "Maize",
    "bhutta": "Maize",
    "sugarcane": "Sugarcane",
    "ganna": "Sugarcane",
    "turmeric": "Turmeric",
    "haldi": "Turmeric",
    "banana": "Banana",
    "kela": "Banana",
    "apple": "Apple",
    "seb": "Apple",
    "mango": "Mango",
    "aam": "Mango",
    "coconut": "Coconut",
    "nariyal": "Coconut",
    "bajra": "Bajra (Pearl Millet/Cumbu)",
    "pearl millet": "Bajra (Pearl Millet/Cumbu)",
    "peas": "Peas Wet",
    "matar": "Peas Wet",
    "green peas": "Green Peas",
    "carrot": "Carrot",
    "gajar": "Carrot",
    "groundnut": "Groundnut",
    "moongfali": "Groundnut",
    "mungfali": "Groundnut",
    "capsicum": "Capsicum",
    "shimla mirch": "Capsicum",
    "pumpkin": "Pumpkin",
    "kaddu": "Pumpkin",
    "cucumber": "Cucumbar (Kheera)",
    "kheera": "Cucumbar (Kheera)",
    "bitter gourd": "Bitter gourd",
    "karela": "Bitter gourd",
    "bottle gourd": "Bottle gourd",
    "lauki": "Bottle gourd",
    "radish": "Raddish",
    "mooli": "Raddish",
    "lemon": "Lemon",
    "nimbu": "Lemon",
    "coriander": "Coriander (Leaves)",
    "dhaniya": "Coriander (Leaves)",
}


def build_features(X_cat: np.ndarray, X_num: np.ndarray) -> np.ndarray:
    month = X_num[:, 0].astype(np.float64)
    year = X_num[:, 1].astype(np.float64)
    month_sin = np.sin(2.0 * math.pi * month / 12.0).reshape(-1, 1)
    month_cos = np.cos(2.0 * math.pi * month / 12.0).reshape(-1, 1)
    year_col = year.reshape(-1, 1)
    comm_state = np.array(
        [f"{c}||{s}" for c, s in zip(X_cat[:, 0], X_cat[:, 1])],
        dtype=object,
    ).reshape(-1, 1)
    return np.hstack([
        X_cat.astype(object),
        comm_state,
        month_sin.astype(object),
        month_cos.astype(object),
        year_col.astype(object),
    ])


def main() -> None:
    print("Loading prepared Agmarknet stats and train/test arrays...")
    stats = json.loads((PROCESSED_DIR / "mandi_stats.json").read_text(encoding="utf-8"))
    npz = np.load(PROCESSED_DIR / "mandi_train_test.npz", allow_pickle=False)

    X_train = build_features(npz["X_train_cat"], npz["X_train_num"])
    y_train_log = np.log1p(npz["y_train"])
    X_test = build_features(npz["X_test_cat"], npz["X_test_num"])
    y_test = npz["y_test"]

    cat_cols = [0, 1, 2, 3, 4]
    num_cols = [5, 6, 7]

    preprocessor = ColumnTransformer(
        transformers=[
            (
                "cat",
                TargetEncoder(
                    target_type="continuous",
                    smooth="auto",
                    cv=5,
                    random_state=42,
                ),
                cat_cols,
            ),
            ("num", SimpleImputer(strategy="median"), num_cols),
        ]
    )

    regressor = HistGradientBoostingRegressor(
        max_iter=200,
        max_depth=10,
        learning_rate=0.08,
        min_samples_leaf=30,
        l2_regularization=1.0,
        random_state=42,
    )

    pipeline = Pipeline([("prep", preprocessor), ("reg", regressor)])

    print(f"Training HistGradientBoostingRegressor on {len(X_train):,} mandi records...")
    pipeline.fit(X_train, y_train_log)

    preds = np.expm1(pipeline.predict(X_test))
    preds = np.clip(preds, 100.0, 150000.0)

    mae = float(mean_absolute_error(y_test, preds))
    mape = float(mean_absolute_percentage_error(y_test, preds) * 100.0)
    r2 = float(r2_score(y_test, preds))
    print(f"2026 Temporal Holdout Metrics ({len(y_test):,} rows):")
    print(f"  MAE : Rs {mae:,.2f} / quintal (Rs {mae/100:.2f} / kg)")
    print(f"  MAPE: {mape:.2f}%")
    print(f"  R^2 : {r2:.4f}")

    # Add dynamic aliases for every known Agmarknet commodity
    aliases = dict(CROP_ALIASES)
    for comm in stats["commodities"]:
        low = comm.lower()
        aliases.setdefault(low, comm)
        base = low.split("(")[0].strip()
        if base:
            aliases.setdefault(base, comm)

    bundle = {
        "model": pipeline,
        "metrics": {
            "mae_quintal": round(mae, 2),
            "mape_pct": round(mape, 2),
            "r2": round(r2, 4),
            "train_rows": int(len(X_train)),
            "test_rows": int(len(X_test)),
            "total_rows_analyzed": stats["total_rows_analyzed"],
            "max_date": stats["max_date"],
        },
        "aliases": aliases,
        "commodities": stats["commodities"],
        "states": stats["states"],
        "districts_by_state": stats["districts_by_state"],
        "commodity_stats": stats["commodity_stats"],
        "commodity_state_stats": stats["commodity_state_stats"],
        "commodity_state_month": stats["commodity_state_month"],
        "commodity_month": stats["commodity_month"],
    }

    out_path = ARTIFACTS_DIR / "crop_price_bundle.joblib"
    joblib.dump(bundle, out_path, compress=3)
    print(f"Saved model bundle -> {out_path} ({out_path.stat().st_size / (1024*1024):.2f} MB)")


if __name__ == "__main__":
    main()
