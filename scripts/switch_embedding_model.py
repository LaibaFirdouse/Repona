from pathlib import Path
from datetime import datetime
import shutil
import re

ROOT = Path(__file__).resolve().parent.parent
MODEL = "sentence-transformers/all-MiniLM-L6-v2"
DIMENSIONS = "384"

changes = {
    "backend/app/core/config.py": [
        (
            r'(?m)^(\s*embedding_model:\s*str\s*=\s*os\.getenv\("EMBEDDING_MODEL",\s*)"[^"]*"',
            rf'\g<1>"{MODEL}"',
        ),
        (
            r'(?m)^(\s*embedding_dimensions:\s*int\s*=\s*_get_int_env\("EMBEDDING_DIMENSIONS",\s*)\d+',
            rf'\g<1>{DIMENSIONS}',
        ),
    ],
    "backend/app/services/embedding_service.py": [
        (
            r'(?m)^(\s*DEFAULT_MODEL\s*=\s*)"[^"]*"',
            rf'\g<1>"{MODEL}"',
        ),
    ],
    "docker-compose.yml": [
        (
            r'(?m)^(\s*EMBEDDING_MODEL:\s*\$\{EMBEDDING_MODEL:-)[^}]+',
            rf'\g<1>{MODEL}',
        ),
        (
            r'(?m)^(\s*EMBEDDING_DIMENSIONS:\s*\$\{EMBEDDING_DIMENSIONS:-)\d+',
            rf'\g<1>{DIMENSIONS}',
        ),
    ],
}

for filename, replacements in changes.items():
    path = ROOT / filename
    original = path.read_text()
    updated = original

    for pattern, replacement in replacements:
        updated, count = re.subn(pattern, replacement, updated, count=1)
        if count != 1:
            raise RuntimeError(f"Unexpected match count in {filename}: {count}")

    if updated != original:
        backup = path.with_name(
            path.name + ".bak." + datetime.now().strftime("%Y%m%d_%H%M%S")
        )
        shutil.copy2(path, backup)
        path.write_text(updated)
        print(f"Updated: {filename}")
        print(f"Backup: {backup.name}")
    else:
        print(f"Already configured: {filename}")

print(f"\nSelected model: {MODEL}")
print(f"Dimensions: {DIMENSIONS}")
