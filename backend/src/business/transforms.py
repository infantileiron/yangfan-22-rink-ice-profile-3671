import numpy as np
from sklearn.preprocessing import PowerTransformer


def as_column(values):
    return np.asarray(values, dtype=float).reshape(-1, 1)


def fit_reference(values):
    transformer = PowerTransformer(method="yeo-johnson", standardize=True)
    return transformer.fit(as_column(values))


def transformed_scores(transformer, values):
    scores = transformer.transform(as_column(values)).ravel()
    if not np.isfinite(scores).all():
        raise ValueError("变换分数出现非有限值，请检查基准测次。")
    return scores


def skewness(values):
    shifted = np.asarray(values, dtype=float) - np.mean(values)
    scale = np.std(shifted)
    if scale <= np.finfo(float).eps:
        raise ValueError("留出测次没有可计算偏度的变异。")
    return round(float(np.mean((shifted / scale) ** 3)), 4)
