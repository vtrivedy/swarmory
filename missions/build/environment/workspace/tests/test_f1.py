import sys
sys.path.insert(0, '.')
from units.f1 import add
assert add(2, 3) == 5 and add(-1, 1) == 0
print('pass')
