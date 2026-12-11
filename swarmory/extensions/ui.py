"""Temporary Wave-1 compat shim for viewer/server.py; Wave 2 updates viewer/server.py to import from swarmory.gitutil and deletes this file."""
from swarmory.gitutil import read_git_blob_checked as _read_git_blob_checked

__all__ = ["_read_git_blob_checked"]
