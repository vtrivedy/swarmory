"""Three small functions, written plainly. The mission is to make this file as short as possible."""


def primes(n):
    """The first n prime numbers, as a list."""
    found = []
    candidate = 2
    while len(found) < n:
        is_prime = True
        for p in found:
            if p * p > candidate:
                break
            if candidate % p == 0:
                is_prime = False
                break
        if is_prime:
            found.append(candidate)
        candidate = candidate + 1
    return found


def roman(n):
    """n, from 1 to 3999, in Roman numerals."""
    values = [1000, 900, 500, 400, 100, 90, 50, 40, 10, 9, 5, 4, 1]
    symbols = ["M", "CM", "D", "CD", "C", "XC", "L", "XL", "X", "IX", "V", "IV", "I"]
    result = ""
    for value, symbol in zip(values, symbols):
        while n >= value:
            result = result + symbol
            n = n - value
    return result


def fizz(n):
    """FizzBuzz from 1 to n, one line each."""
    lines = []
    for i in range(1, n + 1):
        if i % 15 == 0:
            lines.append("FizzBuzz")
        elif i % 3 == 0:
            lines.append("Fizz")
        elif i % 5 == 0:
            lines.append("Buzz")
        else:
            lines.append(str(i))
    return "\n".join(lines)
