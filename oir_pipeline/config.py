from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _resolve_data_root(value: str | Path) -> Path:
    path = Path(value).expanduser()
    if path.exists():
        return path.resolve()
    parent = path.parent
    if parent.is_dir():
        matches = [
            candidate
            for candidate in parent.iterdir()
            if candidate.is_dir() and candidate.name.strip() == path.name.strip()
        ]
        if len(matches) == 1:
            return matches[0].resolve()
    return path.resolve()


@dataclass(frozen=True, slots=True)
class PipelineConfig:
    root: Path
    data_roots: tuple[Path, ...]
    java_home: Path
    bioformats_version: str = "8.5.0"
    java_heap_gb: int = 4

    @classmethod
    def from_environment(cls, root: str | Path | None = None) -> "PipelineConfig":
        app_root = Path(root or Path.cwd()).resolve()
        default_data_root = "/Users/amitgazit/Desktop/cAMP/02 Experiments/confocal "
        configured_roots = os.getenv("OIR_DATA_ROOTS")
        root_values = (
            configured_roots.split(os.pathsep)
            if configured_roots is not None
            else (default_data_root, "/Volumes/NO NAME")
        )
        roots = tuple(
            _resolve_data_root(item)
            for item in root_values
            if item
        )
        if not any(path.is_dir() for path in roots):
            roots = (_resolve_data_root(default_data_root),)
        java_home = Path(
            os.getenv(
                "JAVA_HOME",
                "/Library/Java/JavaVirtualMachines/"
                "amazon-corretto-11.jdk/Contents/Home",
            )
        )
        return cls(
            root=app_root,
            data_roots=roots,
            java_home=java_home,
            bioformats_version=os.getenv("BIOFORMATS_VERSION", "8.5.0"),
            java_heap_gb=int(os.getenv("OIR_JAVA_HEAP_GB", "4")),
        )

    @property
    def instance_dir(self) -> Path:
        return self.root / "instance" / "oir_pipeline"

    @property
    def projects_dir(self) -> Path:
        return self.instance_dir / "projects"

    @property
    def database_path(self) -> Path:
        return self.instance_dir / "pipeline.sqlite3"

    @property
    def memo_dir(self) -> Path:
        return self.instance_dir / "bioformats_memo"

    def prepare(self) -> None:
        self.instance_dir.mkdir(parents=True, exist_ok=True)
        self.projects_dir.mkdir(parents=True, exist_ok=True)
        self.memo_dir.mkdir(parents=True, exist_ok=True)

    def validate_source(self, source: str | Path) -> Path:
        path = Path(source).expanduser().resolve()
        if not path.is_file():
            raise FileNotFoundError(f"Recording does not exist: {path}")
        if path.suffix.lower() not in {".oir", ".oib", ".oif", ".tif", ".tiff"}:
            raise ValueError(f"Unsupported recording type: {path.suffix}")
        if not any(
            path.is_relative_to(root.expanduser().resolve())
            for root in self.data_roots
        ):
            raise ValueError("Recording is outside the configured data roots")
        return path
