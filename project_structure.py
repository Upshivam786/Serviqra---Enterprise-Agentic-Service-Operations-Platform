
from pathlib import Path

ROOT = Path.cwd()

DIRECTORIES = [
    "app",
    "app/agents",
    "app/api/v1",
    "app/core",
    "app/models",
    "app/schemas",
    "app/repositories",
    "app/services",
    "app/tools",
    "app/workflows",
    "app/security",
    "app/observability",
    "data",
    "tests/unit",
    "tests/integration",
    "tests/workflows",
    "docs/architecture",
    "docs/requirements",
    "infrastructure/terraform",
]

FILES = [
    ".env",
    ".env.example",
    "app/__init__.py",
    "app/agents/__init__.py",
    "app/api/__init__.py",
    "app/api/v1/__init__.py",
    "app/core/__init__.py",
    "app/core/config.py",
    "app/models/__init__.py",
    "app/schemas/__init__.py",
    "app/repositories/__init__.py",
    "app/services/__init__.py",
    "app/services/gcp_client.py",
    "app/tools/__init__.py",
    "app/workflows/__init__.py",
    "app/security/__init__.py",
    "app/observability/__init__.py",
    "app/db.py",
    "app/main.py",
    "data/orders.json",
    "data/policies.json",
    "tests/unit/__init__.py",
    "tests/integration/__init__.py",
    "tests/workflows/__init__.py",
]

def main():
    created_dirs = 0
    created_files = 0
    existing_files = 0

    for relative_dir in DIRECTORIES:
        folder = ROOT / relative_dir
        if not folder.exists():
            folder.mkdir(parents=True, exist_ok=True)
            created_dirs += 1

    for relative_file in FILES:
        file_path = ROOT / relative_file
        file_path.parent.mkdir(parents=True, exist_ok=True)

        if file_path.exists():
            existing_files += 1
            continue

        file_path.touch()
        created_files += 1

    print("\nServiqra project structure created.")
    print(f"Root: {ROOT.resolve()}")
    print(f"New folders: {created_dirs}")
    print(f"New files: {created_files}")
    print(f"Existing files preserved: {existing_files}")
    print("\nNo existing file was overwritten.")

if __name__ == "__main__":
    main()

