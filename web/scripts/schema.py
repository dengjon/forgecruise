"""Export the FastAPI component contract and the response models wrapped by dict endpoints."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic.json_schema import models_json_schema

from forgecruise import models
from forgecruise.api.app import create_app
from forgecruise.runtime import build_local_engine

with TemporaryDirectory() as directory:
    engine = build_local_engine(Path(directory), initialize=True)
    schema = create_app(engine).openapi()
    engine.repo.close()

response_models = [
    models.Actor,
    models.Project,
    models.Plan,
    models.PlanRevision,
    models.ReviewComment,
    models.Run,
    models.TaskGraph,
    models.Attempt,
    models.ExceptionRecord,
    models.EvidenceBundle,
    models.AcceptanceDecision,
    models.MergeIntent,
    models.VCSSnapshot,
]
_, responses = models_json_schema(
    [(model, "serialization") for model in response_models],
    ref_template="#/components/schemas/{model}",
)
for name, definition in responses["$defs"].items():
    schema["components"]["schemas"].setdefault(name, definition)

# Generate components only. Dict endpoints still require hand-written response envelopes.
schema["paths"] = {}
print(json.dumps(schema))
