"""Optional, supervised MLP career-role classifier.

No model is bundled or trained from fabricated examples. The classifier is only
available after train_mlp.py is run with a consented, labeled CSV dataset.
"""
from pathlib import Path

BASE = Path(__file__).resolve().parent
MODEL_PATH = BASE / "models" / "career_recommender.joblib"
NUMERIC_FEATURES = ("cgpa", "project_count", "internship_count", "certificate_count")


def feature_names(role_catalog):
    skills = sorted({skill for role in role_catalog.values() for skill in role.get("skills", {})}, key=str.casefold)
    return [*NUMERIC_FEATURES, *(f"skill::{skill}" for skill in skills)]


def profile_vector(role_catalog, skill_levels, cgpa=0, project_count=0, internship_count=0, certificate_count=0):
    values = {"cgpa": cgpa, "project_count": project_count,
              "internship_count": internship_count, "certificate_count": certificate_count}
    normalized = {str(key).casefold(): value for key, value in skill_levels.items()}
    for skill in {skill for role in role_catalog.values() for skill in role.get("skills", {})}:
        values[f"skill::{skill}"] = normalized.get(skill.casefold(), 0)
    result = []
    for name in feature_names(role_catalog):
        try:
            value = float(values.get(name, 0) or 0)
        except (TypeError, ValueError):
            value = 0.0
        result.append(max(0.0, min(100.0 if name.startswith("skill::") else 10000.0, value)))
    return result


def predict_profile(role_catalog, skill_levels, cgpa=0, project_count=0, internship_count=0, certificate_count=0):
    """Return a suggestion only from the app's real, evaluated model artifact."""
    if not MODEL_PATH.is_file():
        return None
    try:
        import joblib
        artifact = joblib.load(MODEL_PATH)
        if artifact.get("dataset_provenance")=="synthetic_demo":
            return None
        if artifact.get("feature_names") != feature_names(role_catalog):
            return None
        vector = profile_vector(role_catalog, skill_levels, cgpa, project_count, internship_count, certificate_count)
        probabilities = artifact["model"].predict_proba([vector])[0]
        index = int(probabilities.argmax())
        classes = list(artifact["model"].classes_)
        return {"role": str(classes[index]), "confidence": round(float(probabilities[index]) * 100),
                "metrics": artifact.get("metrics", {}), "trained_on": artifact.get("training_rows", 0)}
    except Exception:
        # A stale, incompatible, or corrupt optional artifact never breaks the SGRE baseline.
        return None
