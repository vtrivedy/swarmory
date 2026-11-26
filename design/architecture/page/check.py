import re
import sys
from html.parser import HTMLParser

page = sys.argv[1]
style, body = sys.argv[2], sys.argv[3]
src = "<title>Swarmory Architecture</title>\n" + open(style).read() + open(body).read()
open(page, "w").write(src)


class P(HTMLParser):
    def __init__(s):
        super().__init__()
        s.svgs = 0
        s.novb = 0

    def handle_starttag(s, t, a):
        if t == "svg":
            s.svgs += 1
            if "viewbox" not in dict(a):
                s.novb += 1


p = P()
p.feed(src)
p.close()
print("bytes", len(src), "svgs", p.svgs, "without viewBox", p.novb)
t = re.sub(r"<style.*?</style>|<svg.*?</svg>|<pre.*?</pre>|<code>.*?</code>", " ", src, flags=re.S)
t = re.sub(r"<[^>]+>", " ", t)
for ch in ["—", "–"]:
    print(repr(ch), t.count(ch), "in prose;", src.count(ch), "in page")
for m in re.finditer(r".{0,50}:.{0,30}", t):
    print("COLON:", m.group(0).replace("\n", " "))
for m in re.finditer(r"<text[^>]*>([^<]*:[^<]*)</text>", src):
    print("SVGCOLON:", m.group(1))
# literal colors outside the style.html token block
b = open(body).read()
print("literal colors in body:", re.findall(r"#[0-9a-fA-F]{3,6}\b(?![^<]*</code>)", re.sub(r"<pre.*?</pre>|<code>.*?</code>", "", b, flags=re.S)))
