#!/bin/sh
set -eu
python3 -B -I "tests/test_$1.py"
