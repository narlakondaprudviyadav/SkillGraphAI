"""Create a reproducible synthetic-only CSV to demonstrate the MLP pipeline.

This data is derived from the project's own role skill baselines. It is not
observed student data, must not be described as real-world evidence, and must
never be used to claim job-placement or real-world prediction accuracy.
"""
import csv
import json
import random
from pathlib import Path

from career_mlp import feature_names

BASE=Path(__file__).resolve().parent
ROLES=json.loads((BASE/"career_roles.json").read_text(encoding="utf-8"))
OUTPUT=BASE/"demo_synthetic_mlp_training.csv"
SAMPLES_PER_ROLE=20
SEED=20261217


def main():
    rng=random.Random(SEED)
    features=feature_names(ROLES)
    headers=["target_role",*features,"dataset_provenance"]
    rows=[]
    for role,config in ROLES.items():
        requirements=config.get("skills",{})
        for _ in range(SAMPLES_PER_ROLE):
            profile={"cgpa":round(rng.uniform(5.0,10.0),1),
                     "project_count":rng.randint(0,5),
                     "internship_count":rng.randint(0,3),
                     "certificate_count":rng.randint(0,5)}
            for skill in features[4:]:
                name=skill.removeprefix("skill::")
                if name in requirements:
                    # This creates intentionally artificial role-shaped profiles.
                    center=45+50*float(requirements[name])
                    level=max(0,min(100,round(center+rng.gauss(0,14))))
                else:
                    level=rng.randint(0,38)
                profile[skill]=level
            rows.append({"target_role":role,**profile,"dataset_provenance":"SYNTHETIC_DEMO"})
    rng.shuffle(rows)
    with OUTPUT.open("w",encoding="utf-8",newline="") as stream:
        writer=csv.DictWriter(stream,fieldnames=headers)
        writer.writeheader(); writer.writerows(rows)
    print(f"Wrote {len(rows)} synthetic demo rows ({SAMPLES_PER_ROLE} per role) to {OUTPUT}")
    print("These are generated from the project's role weights, not real people or job-market observations.")


if __name__=="__main__":
    main()
