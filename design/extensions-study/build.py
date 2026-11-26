import sys
d = sys.argv[1]
page = "<title>Swarmory Extensions</title>\n" + open(f"{d}/style.html").read() + open(f"{d}/body.html").read()
open(f"{d}/swarmory-extensions.html", "w").write(page)
print(len(page))
