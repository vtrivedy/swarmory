# Six small functions with dependencies

Implement `units/f1.py` to `units/f6.py`. Each file is one target, and `tests/test_fN.py` states what fN must do; the
tests are frozen. f4 needs f1 and f2, f5 needs f1 and f3, f6 needs f4 and f5, and each must call the functions it
needs. `sh try.sh fN` runs one test. Take a target before you work on it, so no two agents hold one at once.
