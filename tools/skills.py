"""The Skills database lives inside the page (between the SKILLS-DB markers) so the page works on its own.
data/skills.json is the readable copy to edit (transcribed from NecroRAW "Skills", version N26).
  python3 tools/skills.py extract   page  -> data/skills.json
  python3 tools/skills.py apply     data/skills.json -> page (then build as usual)
  python3 tools/skills.py check     do the two match?"""
import json, os, re, sys
from common import ROOT, SRC

JSON_PATH = os.path.join(ROOT, 'data', 'skills.json')
BLOCK = re.compile(r'(/\* SKILLS-DB:BEGIN[^\n]*\*/\n)const SKILLS = (.*?);\n(/\* SKILLS-DB:END \*/)', re.S)

cmd = sys.argv[1] if len(sys.argv) > 1 else ''
page = open(SRC, encoding='utf-8').read()
m = BLOCK.search(page)
if not m:
    sys.exit('SKILLS-DB markers not found in ' + SRC)
data = json.loads(m.group(2))
if cmd == 'extract':
    json.dump(data, open(JSON_PATH, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    open(JSON_PATH, 'a').write('\n')
    print('wrote', JSON_PATH, sum(len(s['skills']) for s in data['sets']), 'skills')
elif cmd == 'apply':
    new = json.load(open(JSON_PATH, encoding='utf-8'))
    text = json.dumps(new, ensure_ascii=False, separators=(',', ':')).replace('</', '<\\/')
    page = page[:m.start()] + m.group(1) + 'const SKILLS = ' + text + ';\n' + m.group(3) + page[m.end():]
    open(SRC, 'w', encoding='utf-8').write(page)
    print('updated the page from', JSON_PATH)
elif cmd == 'check':
    same = json.load(open(JSON_PATH, encoding='utf-8')) == data
    print('data/skills.json and the page match' if same else 'data/skills.json and the page DIFFER: run extract or apply')
    sys.exit(0 if same else 1)
else:
    sys.exit(__doc__)
