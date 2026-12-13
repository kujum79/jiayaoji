import sys; sys.path.insert(0,'/var/www/jiayaoji/backend')
from main import app
# Print ALL routes that match /api/*, ordered by when they appear
all_routes = []
for i, r in enumerate(app.routes):
    path = getattr(r, 'path', '')
    methods = getattr(r, 'methods', set()) or set()
    if '/api/' in path or '/recipe' in path or path.endswith('/{rid}'):
        all_routes.append((i, path, sorted(methods), type(r).__name__))
print(f'Total routes with /api/: {len(all_routes)}')
for idx, p, m, t in all_routes:
    if 'recipe' in p or p in ['/api/recipes', '/api/recipes/{rid}', '/api/recipes/save']:
        print(f'  [{idx}] {t} {m} {p}')
    # Also catch anything that might shadow /api/recipes
    if p.startswith('/api/') and p != '/api/recipes' and 'recipes' not in p:
        parts = p.rstrip('/').split('/')
        if len(parts) <= 3 and '{path' not in p:
            pass  # skip non-conflicting
print()
# Check for catch-all
print('Checking for catch-all routes...')
for i, r in enumerate(app.routes):
    p = getattr(r, 'path', '')
    if '{path' in p or 'path:' in p or p.endswith('/*'):
        print(f'  [{i}] CATCH-ALL: {p} methods={getattr(r, "methods", None)}')
