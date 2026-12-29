"""
Portal integrity checker — run before pushing to prevent repeat regressions:
1. All Python files compile cleanly (py_compile).
2. static/* and public/static/* stay 100% byte-identical (Vercel serves public/static/).
3. No duplicate static HTML IDs inside any template (excluding mutually exclusive Jinja if/else).
4. No duplicate JS function definitions inside any template.
5. No hardcoded Sunday <= 750 or stale unversioned /static/pd_scheduling.js tags.
"""
import glob
import hashlib
import os
import py_compile
import re
import sys
from collections import Counter

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
errors = []

# 1. Python syntax check
py_files = sorted(glob.glob(os.path.join(REPO, "*.py")))
for pf in py_files:
    try:
        py_compile.compile(pf, doraise=True)
    except Exception as e:
        errors.append(f"PY_COMPILE {os.path.basename(pf)}: {e}")

# 2. static/ vs public/static/ MD5 parity
st_dir = os.path.join(REPO, "static")
pub_dir = os.path.join(REPO, "public", "static")
st_files = {f: os.path.join(st_dir, f) for f in os.listdir(st_dir) if os.path.isfile(os.path.join(st_dir, f))}
pub_files = {f: os.path.join(pub_dir, f) for f in os.listdir(pub_dir) if os.path.isfile(os.path.join(pub_dir, f))}
for nm in sorted(set(st_files) | set(pub_files)):
    if nm not in st_files:
        errors.append(f"STATIC_SYNC: {nm} missing from static/")
    elif nm not in pub_files:
        errors.append(f"STATIC_SYNC: {nm} missing from public/static/ (Vercel won't serve it!)")
    else:
        h1 = hashlib.md5(open(st_files[nm], "rb").read()).hexdigest()
        h2 = hashlib.md5(open(pub_files[nm], "rb").read()).hexdigest()
        if h1 != h2:
            errors.append(f"STATIC_SYNC: {nm} differs between static/ and public/static/!")

# 3. Template checks
allowed_jinja_dups = {("revised_booking.html", "pickup_required")}
for tpl in sorted(glob.glob(os.path.join(REPO, "templates", "*.html"))):
    bn = os.path.basename(tpl)
    src = open(tpl, encoding="utf-8", errors="ignore").read()
    html_only = re.sub(r"<script\b[^>]*>.*?</script>", "", src, flags=re.S | re.I)
    html_only = re.sub(r"<style\b[^>]*>.*?</style>", "", html_only, flags=re.S | re.I)
    ids = re.findall(r'\bid=["\']([^"\'${}]+)["\']', html_only)
    for k, v in Counter(ids).items():
        if v > 1 and (bn, k) not in allowed_jinja_dups:
            errors.append(f"DUP_HTML_ID {bn}: #{k} ({v}x)")

    fns = re.findall(r"\bfunction\s+([A-Za-z_]\w*)\s*\(", src)
    for k, v in Counter(fns).items():
        if v > 1:
            errors.append(f"DUP_JS_FN {bn}: {k}() ({v}x)")

    if re.search(r'<script\s+src="/static/pd_scheduling\.js"\s*>', src):
        errors.append(f"NO_CACHE_BUST {bn}: /static/pd_scheduling.js missing ?v= version")

    if re.search(r"minutes\s*<=\s*750", src):
        errors.append(f"HARDCODED_SUNDAY {bn}: found minutes <= 750")

# 4. Logo size guard (< 300 KB)
for lp in (os.path.join(st_dir, "balasanka_logo.png"), os.path.join(pub_dir, "balasanka_logo.png")):
    if os.path.exists(lp) and os.path.getsize(lp) > 300 * 1024:
        errors.append(f"LARGE_LOGO {lp}: {os.path.getsize(lp)//1024}KB (>300KB)")

if errors:
    print("PORTAL INTEGRITY CHECK FAILED:")
    for e in errors:
        print("  FAIL:", e)
    sys.exit(1)

print(f"PORTAL INTEGRITY CHECK PASSED: {len(py_files)} py files, {len(pub_files)} synced static assets, 0 dup IDs, 0 dup JS fns.")
