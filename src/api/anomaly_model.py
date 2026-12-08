"""
anomaly_model.py — Detección de Anomalías con IsolationForest (scikit-learn)

Diferencia entre detección Edge vs Cloud:
  · Edge (Flink): reglas de negocio hardcoded — avg_temp_c > 80°C.
    Rápido, determinista, sin modelos.
  · Cloud (FastAPI, este módulo): modelo ML estadístico — IsolationForest.
    Aprende el comportamiento "normal" de cada máquina a partir de datos
    históricos y detecta anomalías multivariadas (no solo umbrales fijos).

IsolationForest:
  · Algoritmo de detección de outliers basado en árboles de aislamiento.
  · No necesita datos etiquetados (unsupervised).
  · Parámetro clave: contamination = proporción esperada de anomalías.
  · Score: más negativo → más anómalo.

Posición en el pipeline:
  Capa de IA "Cloud" dentro de la API REST (src/api/main.py): se entrena con la
  serie ``avg_temp_c`` de InfluxDB (POST /model/train) y se consulta en
  GET /machines/{device_id}/predict y POST /model/predict_batch.

Un IsolationForest por máquina:
  · Se entrena un modelo propio para cada ``device_id`` que tenga al menos
    ``MIN_DEVICE_SAMPLES`` muestras, más un modelo global (todas las máquinas
    mezcladas) que sirve de respaldo para máquinas nuevas o con pocos datos.
  · La única característica es la temperatura media por ventana (``avg_temp_c``);
    así la predicción de una lectura suelta y la de un lote usan las mismas entradas.
  · El estado se persiste con pickle en ``ANOMALY_MODEL_PATH`` y se recarga al
    importar el módulo. Si el fichero no existe o es incompatible, se avisa en el
    log y simplemente hay que volver a entrenar.

Variables de entorno: ANOMALY_MODEL_PATH (por defecto ``<repo>/.state/isolation_forest.pkl``).
Entradas/salidas: lista de temperaturas (°C) con su ``device_id`` opcional.

Uso desde FastAPI:
  from src.api.anomaly_model import detector
  detector.train(temperatures)
  result = detector.predict(current_temp)
"""

import logging
import os
import pickle
from collections import defaultdict
from pathlib import Path
from typing import Optional, Sequence

import numpy as np
from sklearn.ensemble import IsolationForest

log = logging.getLogger("anomaly-model")

REPO_ROOT = Path(__file__).resolve().parents[2]
"""Raíz del repositorio (dos niveles por encima de ``src/api``)."""

DEFAULT_MODEL_PATH = REPO_ROOT / ".state" / "isolation_forest.pkl"
"""Ruta por defecto del modelo persistido (``.state/`` está en .gitignore)."""

MIN_DEVICE_SAMPLES = 30
"""Muestras mínimas para entrenar un modelo propio de una máquina."""

MIN_GLOBAL_SAMPLES = 10
"""Muestras mínimas para entrenar el modelo global."""

STATE_VERSION = 2
"""Versión del formato del pickle; si no coincide, se ignora y hay que reentrenar."""


def get_model_path() -> Path:
    """Ruta del fichero del modelo: ``ANOMALY_MODEL_PATH`` o ``DEFAULT_MODEL_PATH``.

    Se lee del entorno en cada llamada, de modo que los tests puedan cambiarla.

    Returns:
        Ruta del fichero pickle.
    """
    env = os.getenv("ANOMALY_MODEL_PATH")
    return Path(env) if env else DEFAULT_MODEL_PATH


def _stats(X: np.ndarray) -> dict:
    """Estadísticos descriptivos de una matriz de una columna (°C)."""
    return {
        "mean": float(np.mean(X)),
        "std":  float(np.std(X)),
        "min":  float(np.min(X)),
        "max":  float(np.max(X)),
        "p5":   float(np.percentile(X, 5)),
        "p95":  float(np.percentile(X, 95)),
    }


class AnomalyDetector:
    """Conjunto de IsolationForest: uno por máquina más un modelo global de respaldo.

    Usa una única característica: la temperatura en °C.

    Attributes:
        contamination: Proporción esperada de anomalías en los datos de entrenamiento.
        n_estimators: Número de árboles del bosque.
    """

    def __init__(self, contamination: float = 0.1, n_estimators: int = 100):
        """Crea un detector sin entrenar.

        Args:
            contamination: Proporción esperada de anomalías (0.0-0.5).
            n_estimators: Número de árboles de aislamiento.
        """
        self.contamination  = contamination
        self.n_estimators   = n_estimators
        self._model: Optional[IsolationForest] = None          # modelo global
        self._device_models: dict[str, IsolationForest] = {}   # modelos por máquina
        self._device_stats: dict[str, dict] = {}
        self._device_samples: dict[str, int] = {}
        self._is_trained    = False
        self._n_samples     = 0
        self._feature_stats: dict = {}

    @property
    def is_trained(self) -> bool:
        """True si el modelo ya fue entrenado (o cargado desde disco)."""
        return self._is_trained

    @property
    def devices_with_model(self) -> list[str]:
        """Máquinas (ordenadas) que tienen modelo propio."""
        return sorted(self._device_models)

    def _fit(self, values: Sequence[float]) -> IsolationForest:
        """Ajusta un IsolationForest con las temperaturas dadas."""
        X = np.array(values, dtype=float).reshape(-1, 1)
        model = IsolationForest(
            contamination=self.contamination,
            n_estimators=self.n_estimators,
            random_state=42,
        )
        model.fit(X)
        return model

    def train(self, temperatures: Sequence[float],
              device_ids: Optional[Sequence[str]] = None) -> dict:
        """Entrena el modelo global y un modelo por máquina con datos suficientes.

        Mínimo recomendado: 50 muestras para un resultado estable. Tras entrenar
        guarda el estado en ``get_model_path()`` (los fallos de escritura solo avisan).

        Args:
            temperatures: Temperaturas en °C (mínimo absoluto: 10 muestras).
            device_ids: Identificador de máquina de cada temperatura (misma longitud).
                Si es ``None`` solo se entrena el modelo global.

        Returns:
            ``{"trained": True, "samples": int, "stats": {mean, std, min, max, p5, p95},
            "device_models": {device_id: muestras}}``.

        Raises:
            ValueError: Si hay menos de 10 muestras o las longitudes no coinciden.
        """
        if len(temperatures) < MIN_GLOBAL_SAMPLES:
            raise ValueError(
                f"Se necesitan al menos {MIN_GLOBAL_SAMPLES} muestras (recibidas: {len(temperatures)})")
        if device_ids is not None and len(device_ids) != len(temperatures):
            raise ValueError("device_ids y temperatures deben tener la misma longitud")

        X = np.array(temperatures, dtype=float).reshape(-1, 1)
        self._model = self._fit(X.ravel())
        self._n_samples = len(temperatures)
        self._feature_stats = _stats(X)

        por_maquina: dict[str, list[float]] = defaultdict(list)
        if device_ids is not None:
            for dev, t in zip(device_ids, temperatures):
                if dev:
                    por_maquina[str(dev)].append(float(t))
        self._device_models = {}
        self._device_stats = {}
        self._device_samples = {}
        for dev, vals in por_maquina.items():
            if len(vals) >= MIN_DEVICE_SAMPLES:
                self._device_models[dev] = self._fit(vals)
                self._device_stats[dev] = _stats(np.array(vals).reshape(-1, 1))
                self._device_samples[dev] = len(vals)
        self._is_trained = True

        self.save()
        log.info("Modelo entrenado con %d muestras | media=%.2f°C std=%.2f°C | modelos propios: %d",
                 self._n_samples, self._feature_stats["mean"], self._feature_stats["std"],
                 len(self._device_models))
        return {
            "trained": True,
            "samples": self._n_samples,
            "stats": self._feature_stats,
            "device_models": dict(self._device_samples),
        }

    def _select(self, device_id: Optional[str]) -> tuple[IsolationForest, dict, str]:
        """Elige el modelo de la máquina si existe; si no, el global.

        Returns:
            Tupla ``(modelo, estadísticos, nombre)``; nombre es el ``device_id`` o ``"global"``.
        """
        if device_id is not None and device_id in self._device_models:
            return self._device_models[device_id], self._device_stats[device_id], device_id
        return self._model, self._feature_stats, "global"  # type: ignore[return-value]

    def predict(self, temperature_c: float, device_id: Optional[str] = None) -> dict:
        """Predice si una temperatura es anómala.

        Args:
            temperature_c: Temperatura en °C a evaluar.
            device_id: Máquina a la que pertenece la lectura. Si tiene modelo propio
                se usa ese; en otro caso, el modelo global.

        Returns:
            Diccionario con ``temperature_c``, ``is_anomaly`` (bool),
            ``anomaly_score`` (float; más negativo = más anómalo, rango aprox.
            [-0.5, 0.5]), ``failure_prob`` (float en [0, 1], score normalizado),
            ``interpretation`` (texto legible), ``model_stats`` y ``model_used``
            (``device_id`` o ``"global"``). Si el modelo no está entrenado
            devuelve ``{"error": "..."}``.
        """
        if not self._is_trained or self._model is None:
            return {"error": "Modelo no entrenado. Llama primero a POST /model/train"}

        model, stats, used = self._select(device_id)
        X = np.array([[temperature_c]])
        prediction = model.predict(X)[0]                     # 1 = normal, -1 = anomaly
        score      = float(model.score_samples(X)[0])        # más negativo → más raro

        # Normalizar score a probabilidad [0, 1]
        # score típico: [-0.5, 0.1] → invertimos y escalamos
        raw_prob = max(0.0, min(1.0, (-score - 0.1) / 0.4))

        is_anomaly = bool(prediction == -1)

        if is_anomaly:
            if temperature_c > stats.get("p95", 0):
                interpretation = f"Temperatura excepcionalmente ALTA ({temperature_c:.1f}°C > p95={stats['p95']:.1f}°C)"
            elif temperature_c < stats.get("p5", 0):
                interpretation = f"Temperatura excepcionalmente BAJA ({temperature_c:.1f}°C < p5={stats['p5']:.1f}°C)"
            else:
                interpretation = f"Comportamiento anómalo detectado (score={score:.3f})"
        else:
            interpretation = f"Temperatura normal ({temperature_c:.1f}°C, media={stats.get('mean', 0):.1f}°C)"

        return {
            "temperature_c":  temperature_c,
            "is_anomaly":     is_anomaly,
            "anomaly_score":  round(score, 4),
            "failure_prob":   round(raw_prob, 4),
            "interpretation": interpretation,
            "model_stats":    stats,
            "model_used":     used,
        }

    def predict_batch(self, readings: Sequence[tuple[Optional[str], float]]) -> list[dict]:
        """Predice un lote de lecturas con una sola llamada a ``predict`` por modelo.

        Args:
            readings: Lista de pares ``(device_id, temperature_c)``.

        Returns:
            Lista (en el mismo orden) de ``{"device_id", "temperature_c",
            "is_anomaly", "score"}``. Lista vacía si no hay lecturas.

        Raises:
            RuntimeError: Si el modelo no está entrenado.
        """
        if not self._is_trained or self._model is None:
            raise RuntimeError("Modelo no entrenado. Llama primero a POST /model/train")

        grupos: dict[str, list[int]] = defaultdict(list)
        for i, (dev, _) in enumerate(readings):
            grupos[self._select(dev)[2]].append(i)

        resultados: list[Optional[dict]] = [None] * len(readings)
        for nombre, idx in grupos.items():
            model = self._model if nombre == "global" else self._device_models[nombre]
            X = np.array([[readings[i][1]] for i in idx], dtype=float)
            pred = model.predict(X)
            score = model.score_samples(X)
            for k, i in enumerate(idx):
                dev, temp = readings[i]
                resultados[i] = {
                    "device_id":     dev,
                    "temperature_c": temp,
                    "is_anomaly":    bool(pred[k] == -1),
                    "score":         round(float(score[k]), 4),
                }
        return resultados  # type: ignore[return-value]

    def status(self) -> dict:
        """Resumen del estado para ``GET /model/status``.

        Returns:
            ``{"trained", "samples", "contamination", "stats", "device_models",
            "fallback"}`` (``device_models`` mapea máquina → muestras de su modelo propio).
        """
        return {
            "trained":       self._is_trained,
            "samples":       self._n_samples,
            "contamination": self.contamination,
            "stats":         self._feature_stats,
            "device_models": dict(self._device_samples),
            "fallback":      "global",
        }

    def save(self, path: Optional[Path] = None) -> bool:
        """Guarda el estado en disco con pickle; los fallos solo se registran.

        Args:
            path: Destino; por defecto ``get_model_path()``.

        Returns:
            True si se guardó.
        """
        destino = Path(path) if path else get_model_path()
        estado = {
            "version":        STATE_VERSION,
            "contamination":  self.contamination,
            "n_estimators":   self.n_estimators,
            "model":          self._model,
            "device_models":  self._device_models,
            "device_stats":   self._device_stats,
            "device_samples": self._device_samples,
            "n_samples":      self._n_samples,
            "feature_stats":  self._feature_stats,
        }
        try:
            destino.parent.mkdir(parents=True, exist_ok=True)
            with open(destino, "wb") as f:
                pickle.dump(estado, f)
            log.info("Modelo guardado en %s", destino)
            return True
        except Exception as e:
            log.warning("No se pudo guardar el modelo: %s", e)
            return False

    def load_from_disk(self, path: Optional[Path] = None) -> bool:
        """Intenta cargar un modelo previamente guardado.

        Un fichero ausente, corrupto o de otra versión no es un error: se avisa en
        el log y el detector queda sin entrenar (hay que reentrenar).

        Args:
            path: Origen; por defecto ``get_model_path()``.

        Returns:
            True si se cargó correctamente; False en otro caso.
        """
        origen = Path(path) if path else get_model_path()
        try:
            if not origen.exists():
                return False
            with open(origen, "rb") as f:
                saved = pickle.load(f)
            if not isinstance(saved, dict) or saved.get("version") != STATE_VERSION:
                log.warning("Modelo en %s con formato incompatible; hay que reentrenar", origen)
                return False
            self.contamination   = saved["contamination"]
            self.n_estimators    = saved["n_estimators"]
            self._model          = saved["model"]
            self._device_models  = saved["device_models"]
            self._device_stats   = saved["device_stats"]
            self._device_samples = saved["device_samples"]
            self._n_samples      = saved["n_samples"]
            self._feature_stats  = saved["feature_stats"]
            self._is_trained     = self._model is not None
            log.info("Modelo cargado desde disco (%d muestras, %d modelos propios)",
                     self._n_samples, len(self._device_models))
            return self._is_trained
        except Exception as e:
            log.warning("No se pudo cargar modelo desde disco (se reentrenará): %s", e)
            return False


# Singleton — se comparte entre todos los workers de FastAPI
detector = AnomalyDetector(contamination=0.1)
"""Instancia global del detector que usa la API (se intenta cargar desde disco al importar)."""
detector.load_from_disk()
