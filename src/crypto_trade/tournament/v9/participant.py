"""Installed participant entrypoint; standalone kits use the same SDK client."""

from .sdk.client import main

if __name__ == "__main__":
    raise SystemExit(main())

__all__ = ["main"]
