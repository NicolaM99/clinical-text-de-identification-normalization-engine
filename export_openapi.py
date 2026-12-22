import json
from pathlib import Path

from main import app


def generate_openapi() -> None:
    print("Generating OpenAPI schema from FastAPI...")
    openapi_schema = app.openapi()
    output_file = Path("openapi.json")
    output_file.write_text(json.dumps(openapi_schema, indent=2) + "\n", encoding="utf-8")
    print(f"Successfully exported OpenAPI schema to: {output_file.resolve()}")


if __name__ == "__main__":
    generate_openapi()
