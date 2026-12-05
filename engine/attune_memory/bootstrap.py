"""Initialize a fact database, run a disposable demo, or rebuild an optional index."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import secrets
import sqlite3
import sys
from tempfile import NamedTemporaryFile, TemporaryDirectory

from .config import ConfigError, Settings, read_bearer
from .embeddings import BackendError
from .manager import Memory
from .retrieval import configured_retrieval


def demo(database: str) -> None:
    content = "用户偏好在光谱实验报告中先列校准步骤"
    with Memory(database) as memory:
        result = memory.add(content, "profile", "preference", explicit=True)
        if result["action"] != "add":
            raise RuntimeError("Demo could not add the sample fact")
    with Memory(database) as memory:
        matches = memory.search("光谱实验报告 校准步骤")
        if not any(match["content"] == content for match in matches):
            raise RuntimeError("The demo fact was not found after reopening the database")
    print(f"Demo passed: {content}")


def initialize_token(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        with NamedTemporaryFile(mode="w", encoding="ascii", dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            try:
                stream.write(secrets.token_urlsafe(32) + "\n")
                stream.close()
                os.link(temporary, path)
            except FileExistsError:
                pass
            finally:
                stream.close()
                temporary.unlink()
    read_bearer(path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", help="Override ATTUNE_DB_PATH")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--demo", action="store_true", help="Run a write/read demo in a disposable database")
    modes.add_argument("--reindex", action="store_true", help="Rebuild the configured optional vector index")
    modes.add_argument("--ensure-http-token", action="store_true", help="Create ATTUNE_HTTP_TOKEN_FILE once")
    args = parser.parse_args(argv)
    try:
        if sys.version_info < (3, 11):
            raise ConfigError("Python 3.11 or newer is required")
        if args.demo:
            with TemporaryDirectory(prefix="attune-demo-") as directory:
                demo(str(Path(directory) / "memory.db"))
            return 0
        settings = Settings()
        if args.ensure_http_token:
            target = settings.get("ATTUNE_HTTP_TOKEN_FILE")
            if not target:
                raise ConfigError("Set ATTUNE_HTTP_TOKEN_FILE before initializing a token")
            initialize_token(Path(target).expanduser())
            print("HTTP token file is ready")
            return 0
        database = settings.database(args.db, legacy_dsh=True)
        with Memory(database) as memory:
            if args.reindex:
                with configured_retrieval(settings, memory, database) as retrieval:
                    count, cleaned = retrieval.build()
                print(f"Vector index ready: {count} facts")
                if not cleaned:
                    print("The previous vector collection could not be cleaned up", file=sys.stderr)
            else:
                print("SQLite memory database is ready")
    except (ConfigError, BackendError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except (OSError, sqlite3.Error):
        print("Could not initialize storage. Check the configured directory and its permissions.", file=sys.stderr)
        return 1
    except Exception:
        print("Setup failed. Check the configured index service and embedding model.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
