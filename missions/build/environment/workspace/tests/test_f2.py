import sys
sys.path.insert(0, '.')
from units.f2 import mul
assert mul(2, 3) == 6 and mul(-2, 4) == -8
print('pass')
