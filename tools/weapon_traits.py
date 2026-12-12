"""The Weapon Traits database lives inside the page (between the TRAITS-DB markers) so the page works on its own.
data/weapon_traits.json is the readable copy to edit (transcribed from NecroRAW "Weapon Traits", version N26).
  python3 tools/weapon_traits.py extract   page  -> data/weapon_traits.json
  python3 tools/weapon_traits.py apply     data/weapon_traits.json -> page (then build as usual)
  python3 tools/weapon_traits.py check     do the two match?"""
import json, os, re, sys
from common import ROOT, SRC

JSON_PATH = os.path.join(ROOT, 'data', 'weapon_traits.json')
BLOCK = re.compile(r'(/\* TRAITS-DB:BEGIN[^\n]*\*/\n)const TRAITS = (.*?);\n(/\* TRAITS-DB:END \*/)', re.S)

cmd = sys.argv[1] if len(sys.argv) > 1 else ''
page = open(SRC, encoding='utf-8').read()
m = BLOCK.search(page)
if not m:
    sys.exit('TRAITS-DB markers not found in ' + SRC)
data = json.loads(m.group(2))
if cmd == 'extract':
    json.dump(data, open(JSON_PATH, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    open(JSON_PATH, 'a').write('\n')
    print('wrote', JSON_PATH, len(data['traits']), 'traits')
elif cmd == 'apply':
    new = json.load(open(JSON_PATH, encoding='utf-8'))
    text = json.dumps(new, ensure_ascii=False, separators=(',', ':')).replace('</', '<\\/')
    page = page[:m.start()] + m.group(1) + 'const TRAITS = ' + text + ';\n' + m.group(3) + page[m.end():]
    open(SRC, 'w', encoding='utf-8').write(page)
    print('updated the page from', JSON_PATH)
elif cmd == 'check':
    same = json.load(open(JSON_PATH, encoding='utf-8')) == data
    print('data/weapon_traits.json and the page match' if same else 'data/weapon_traits.json and the page DIFFER: run extract or apply')
    sys.exit(0 if same else 1)
else:
    sys.exit(__doc__)
