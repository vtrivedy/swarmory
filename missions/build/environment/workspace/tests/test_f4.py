import sys
sys.path.insert(0, '.')
from units.f4 import dot
assert dot([1, 2], [3, 4]) == 11 and dot([], []) == 0
print('pass')
