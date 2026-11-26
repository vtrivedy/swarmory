import sys
d = sys.argv[1]
style = open(f"{d}/../design/style.html").read()
page = "<title>Swarmory Redesign</title>\n" + style + open(f"{d}/body.html").read()
open(f"{d}/swarmory-redesign.html", "w").write(page)
print(len(page))
