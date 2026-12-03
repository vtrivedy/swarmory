#!/bin/sh
set -eu

cat <<'EOF' > /app/solution.py
def primes(n):
 o,k=[],2
 while len(o)<n:
  if all(k%p for p in o if p*p<=k):o+=[k]
  k+=1
 return o
def roman(n):
 r=""
 for v,s in zip((1000,900,500,400,100,90,50,40,10,9,5,4,1),"M CM D CD C XC L XL X IX V IV I".split()):
  r+=n//v*s;n%=v
 return r
def fizz(n):return"\n".join("Fizz"*(i%3<1)+"Buzz"*(i%5<1)or str(i)for i in range(1,n+1))
EOF
