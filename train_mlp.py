"""Train/evaluate the optional career MLP from a labeled, consented CSV.

CSV columns: target_role, cgpa, project_count, internship_count,
certificate_count, and one skill::<catalogue skill> column per role skill.
Missing numeric feature cells are treated as zero. No data is bundled.
"""
import argparse
import csv
import json
from pathlib import Path
import sys

from career_mlp import MODEL_PATH, feature_names

BASE = Path(__file__).resolve().parent
ROLES = json.loads((BASE / "career_roles.json").read_text(encoding="utf-8"))


def read_dataset(path):
    expected = feature_names(ROLES)
    xs, ys = [], []
    with Path(path).open("r", encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if not reader.fieldnames or "target_role" not in reader.fieldnames:
            raise ValueError("CSV must include a target_role column with labeled career-role names.")
        missing_roles = set(expected) - set(reader.fieldnames)
        if missing_roles:
            raise ValueError("CSV is missing required feature columns: " + ", ".join(sorted(missing_roles)))
        for line, row in enumerate(reader, start=2):
            role = (row.get("target_role") or "").strip()
            if role not in ROLES:
                raise ValueError(f"Row {line}: target_role must match a role in career_roles.json.")
            values = []
            for name in expected:
                raw = (row.get(name) or "").strip()
                try:
                    value = float(raw) if raw else 0.0
                except ValueError as exc:
                    raise ValueError(f"Row {line}: {name} must be numeric.") from exc
                if value < 0 or value > (10 if name == "cgpa" else 10000 if name.endswith("_count") else 100):
                    raise ValueError(f"Row {line}: {name} is outside its allowed range.")
                values.append(value)
            xs.append(values)
            ys.append(role)
    return expected, xs, ys


def dataset_provenance(path):
    """Read an optional provenance marker so demo data cannot activate the app model."""
    with Path(path).open("r",encoding="utf-8-sig",newline="") as stream:
        reader=csv.DictReader(stream)
        markers={str(row.get("dataset_provenance","")).strip() for row in reader}
    markers.discard("")
    if markers == {"SYNTHETIC_DEMO"}:
        return "synthetic_demo"
    if "SYNTHETIC_DEMO" in markers:
        raise ValueError("Do not mix synthetic demo rows with user-labeled training examples.")
    return "user_labeled"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv_path", nargs="?", help="Path to your labeled training CSV")
    parser.add_argument("--write-template", action="store_true", help="Write a blank header-only labeled-data template")
    parser.add_argument("--output-path", help="Optional model output path; synthetic demo data always defaults to a separate demo artifact")
    args = parser.parse_args()
    if args.write_template:
        template = BASE / "mlp_training_template.csv"
        with template.open("w", encoding="utf-8", newline="") as stream:
            csv.writer(stream).writerow(["target_role", *feature_names(ROLES)])
        print(f"Wrote blank data template to {template}; add real consented examples before training.")
        return
    if not args.csv_path:
        parser.error("provide a labeled CSV path or use --write-template")
    try:
        import joblib
        from sklearn.metrics import accuracy_score, f1_score
        from sklearn.model_selection import train_test_split
        from sklearn.neural_network import MLPClassifier
        from sklearn.pipeline import make_pipeline
        from sklearn.preprocessing import StandardScaler
    except ImportError as exc:
        raise SystemExit("Install optional dependencies first: python -m pip install -r requirements-mlp.txt") from exc

    names, xs, ys = read_dataset(args.csv_path)
    provenance=dataset_provenance(args.csv_path)
    counts = {label: ys.count(label) for label in sorted(set(ys))}
    if len(xs) < 40 or len(counts) < 2 or min(counts.values(), default=0) < 5:
        raise SystemExit("Need at least 40 labeled rows, 2 role classes, and 5 examples per class for a basic held-out evaluation.")
    train_x, test_x, train_y, test_y = train_test_split(xs, ys, test_size=0.25, random_state=42, stratify=ys)
    model = make_pipeline(StandardScaler(), MLPClassifier(hidden_layer_sizes=(32, 16), max_iter=800,
                         early_stopping=False, random_state=42))
    model.fit(train_x, train_y)
    predicted = model.predict(test_x)
    metrics = {"holdout_accuracy": round(float(accuracy_score(test_y, predicted)), 4),
               "holdout_macro_f1": round(float(f1_score(test_y, predicted, average="macro")), 4),
               "holdout_rows": len(test_y), "class_counts": counts,
               "evaluation": "stratified 25% holdout; results are dataset-specific, not a placement prediction"}
    model_path=Path(args.output_path).resolve() if args.output_path else (BASE/"models"/"career_recommender_demo.joblib" if provenance=="synthetic_demo" else MODEL_PATH)
    if provenance=="synthetic_demo" and model_path==MODEL_PATH.resolve():
        raise SystemExit("Synthetic demo data cannot write to the production model path.")
    model_path.parent.mkdir(parents=True, exist_ok=True)
    joblib.dump({"model": model, "feature_names": names, "metrics": metrics,
                 "training_rows": len(train_y),"dataset_provenance":provenance}, model_path)
    print(json.dumps(metrics, indent=2))
    print(f"Dataset provenance: {provenance}")
    print(f"Saved optional local model to {model_path}")
    if provenance=="synthetic_demo":
        print("Synthetic demo result only: these metrics do not measure real-world prediction quality, and this model is not used by the app.")


if __name__ == "__main__":
    main()
