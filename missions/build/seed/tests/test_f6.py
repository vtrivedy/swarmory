import sys
sys.path.insert(0, '.')
from units.f6 import dist2
assert dist2([1, 2], [4, 6]) == 25
print('pass')
