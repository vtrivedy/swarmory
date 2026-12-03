import sys
sys.path.insert(0, '.')
from units.f5 import sub
assert sub(5, 3) == 2 and sub(0, 4) == -4
print('pass')
