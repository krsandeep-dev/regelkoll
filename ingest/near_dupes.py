import glob, subprocess, re
from collections import Counter
from itertools import combinations

files = sorted(glob.glob("*.pdf"))
data, empty = {}, []

for f in files:
    res = subprocess.run(["pdftotext", "-q", f, "-"], capture_output=True, text=True)
    lines = [re.sub(r"\s+", " ", line).strip() for line in res.stdout.splitlines() if line.strip()]
    if not lines:
        empty.append(f)
    else:
        data[f] = (Counter(lines), len(lines))

if empty:
    print("Skipped (no extractable text / scanned):", ", ".join(empty), "\n")

matches = []
for f1, f2 in combinations(data, 2):
    c1, n1 = data[f1]
    c2, n2 = data[f2]
    if min(n1, n2) / max(n1, n2) < 0.80:
        continue
    overlap = sum((c1 & c2).values())
    sim = (2 * overlap) / (n1 + n2)
    if sim >= 0.85:
        matches.append((sim, f1, f2, n1, n2))

for sim, f1, f2, n1, n2 in sorted(matches, reverse=True):
    print(f"{sim*100:6.2f}%  {f1} ({n1} lines)  <->  {f2} ({n2} lines)")

if not matches:
    print("No near-duplicates found above 85% similarity.")