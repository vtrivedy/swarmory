import sys
sys.path.insert(0, '.')
from units.f3 import neg
assert neg(3) == -3 and neg(-2) == 2
print('pass')
