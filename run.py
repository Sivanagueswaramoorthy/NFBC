"""One-command launcher for the UC7 Multi-Lending Exposure Check Workbench."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))

from exposure.llm import detect_active_provider
from exposure.server import create_server


def main() -> None:
    host = "127.0.0.1"
    port = 8000
    server = create_server(host=host, port=port)
    provider = detect_active_provider()
    print("=" * 64)
    print(" Team 04 · UC7 Multi-Lending Exposure Check Workbench")
    print(f" URL          : http://{host}:{port}")
    print(f" LLM Provider : {provider}")
    print(" Press Ctrl+C to stop.")
    print("=" * 64)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down...")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
