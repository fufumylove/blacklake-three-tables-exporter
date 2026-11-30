"""Versioned website drafts and atomic publication in the portal runtime."""
import json
import sqlite3
import re
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .catalog import catalog_families, family_gallery, repair_placements, synchronize_placements
from .style_details import decode_body, update_straw_cup_draft
from .identity import historical_body, synchronize, contexts


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


class Conflict(ValueError):
    pass


class Store:
    def __init__(self, root, seed):
        self.root = Path(root)
        self.seed = Path(seed)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.root / 'content.db', timeout=20)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def initialize(self):
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / 'images').mkdir(exist_ok=True)
        original_seed = decode_body(self.seed.read_text())
        seed = encode(repair_placements(historical_body(original_seed, original_seed, []), original_seed))
        with self.connect() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS revisions (
                    id INTEGER PRIMARY KEY, body TEXT NOT NULL, actor TEXT NOT NULL, created TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS restores (
                    revision INTEGER PRIMARY KEY, source_revision INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS image_uploads (
                    id INTEGER PRIMARY KEY, url TEXT NOT NULL, filename TEXT NOT NULL,
                    actor TEXT NOT NULL, created TEXT NOT NULL, context TEXT NOT NULL,
                    previous_url TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS image_upload_context ON image_uploads(context,id);
                CREATE TABLE IF NOT EXISTS state (
                    id INTEGER PRIMARY KEY CHECK(id=1), draft INTEGER NOT NULL, published INTEGER
                );
                CREATE TABLE IF NOT EXISTS publications (
                    id INTEGER PRIMARY KEY, revision INTEGER NOT NULL, actor TEXT NOT NULL, created TEXT NOT NULL
                );
            ''')
            db.execute('BEGIN IMMEDIATE')
            draft = db.execute('SELECT body FROM revisions JOIN state ON revisions.id=state.draft').fetchone()
            if draft is None:
                revision = db.execute('INSERT INTO revisions(body,actor,created) VALUES(?,?,?)',
                                      (seed, '初始官网资料', self.now())).lastrowid
                db.execute('INSERT INTO state VALUES(1,?,NULL)', (revision,))
            else:
                body = json.loads(draft['body'])
                if update_straw_cup_draft(body):
                    revision = db.execute('INSERT INTO revisions(body,actor,created) VALUES(?,?,?)',
                                          (encode(body), 'Web 选品第 36 行', self.now())).lastrowid
                    db.execute('UPDATE state SET draft=? WHERE id=1', (revision,))
            # Recover pre-history uploads, including files never saved into a draft.
            known = {row[0] for row in db.execute('SELECT url FROM image_uploads')}
            for image in (self.root / 'images').glob('*.webp'):
                if not re.fullmatch(r'[a-f0-9]{64}\.webp', image.name):
                    continue
                url = '/tools/website-content/public/images/' + image.name
                if url not in known:
                    created = datetime.fromtimestamp(image.stat().st_mtime, timezone.utc).isoformat()
                    db.execute('INSERT INTO image_uploads(url,filename,actor,created,context) VALUES(?,?,?,?,?)',
                               (url, image.name, '历史上传（原记录未记录上传人）', created, '{}'))


    @staticmethod
    def now():
        return datetime.now(timezone.utc).isoformat()

    def read(self, published=False):
        with self.connect() as db:
            state = db.execute('SELECT * FROM state').fetchone()
            revision = state['published'] if published else state['draft']
            if revision is None:
                return None
            row = db.execute('SELECT * FROM revisions WHERE id=?', (revision,)).fetchone()
            return dict(row) | {'body': repair_placements(decode_body(row['body']), decode_body(self.seed.read_text())),
                                'published': state['published']}

    def save(self, body, expected, actor):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            state = db.execute('SELECT * FROM state').fetchone()
            if state['draft'] != expected:
                raise Conflict('资料已由其他人更新，请刷新后重新编辑。')
            current = db.execute('SELECT body FROM revisions WHERE id=?', (expected,)).fetchone()[0]
            original_seed = decode_body(self.seed.read_text())
            base = historical_body(decode_body(current), original_seed,
                                   [decode_body(row[0]) for row in db.execute('SELECT body FROM revisions WHERE id<=? ORDER BY id', (expected,))])
            previous = repair_placements(decode_body(current), original_seed)
            # A designer may still have the pre-caption editor open during rollout.
            for key, product in body['products'].items():
                product.setdefault('imageCaptions', previous['products'].get(key, {}).get('imageCaptions', {}))
            body.setdefault('familyGalleries', previous['familyGalleries'])
            body = synchronize(body, previous, repair_placements(base, original_seed))
            synchronize_placements(body, previous)
            for old, new in zip(catalog_families(previous), catalog_families(body)):
                key = new['key']
                if key in body['familyGalleries']:
                    continue
                # Changing a cover or moving a colour must not reclassify legacy photos.
                if old['variants'] != new['variants'] or any(
                    previous['products'][member]['image'] != body['products'][member]['image']
                    for member in filter(None, old['variants'])
                ):
                    body['familyGalleries'][key] = family_gallery(previous, old)
            if encode(decode_body(current)) == encode(body):
                return expected
            revision = db.execute('INSERT INTO revisions(body,actor,created) VALUES(?,?,?)',
                                  (encode(body), actor, self.now())).lastrowid
            db.execute('UPDATE state SET draft=? WHERE id=1', (revision,))
            return revision

    def publish(self, expected, actor):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            state = db.execute('SELECT * FROM state').fetchone()
            if state['draft'] != expected:
                raise Conflict('草稿已更新，请刷新并核对后再 Apply。')
            if state['published'] == expected:
                return expected
            db.execute('INSERT INTO publications(revision,actor,created) VALUES(?,?,?)',
                       (expected, actor, self.now()))
            db.execute('UPDATE state SET published=? WHERE id=1', (expected,))
            return expected

    def history(self):
        with self.connect() as db:
            return [dict(row) for row in db.execute('SELECT * FROM publications ORDER BY id DESC LIMIT 50')]

    def image_was_published(self, name):
        url = '/tools/website-content/public/images/' + name
        with self.connect() as db:
            return db.execute(
                'SELECT 1 FROM publications p JOIN revisions r ON r.id=p.revision WHERE instr(r.body, ?) > 0 LIMIT 1',
                (url,),
            ).fetchone() is not None

    def record_upload(self, url, filename, actor, context, previous=''):
        with self.connect() as db:
            db.execute('INSERT INTO image_uploads(url,filename,actor,created,context,previous_url) VALUES(?,?,?,?,?,?)',
                       (url, filename[:240], actor, self.now(), encode(context), previous))

    def revision(self, revision):
        with self.connect() as db:
            row = db.execute('SELECT * FROM revisions WHERE id=?', (revision,)).fetchone()
            if row is None:
                raise ValueError('该历史版本不存在。')
            return dict(row) | {'body': decode_body(row['body'])}

    def versions(self, before=None):
        with self.connect() as db:
            rows = db.execute("""SELECT r.id,r.actor,r.created,t.source_revision,
                EXISTS(SELECT 1 FROM publications p WHERE p.revision=r.id) AS was_published
                FROM revisions r LEFT JOIN restores t ON t.revision=r.id
                WHERE (? IS NULL OR r.id < ?) ORDER BY r.id DESC LIMIT 51""", (before, before)).fetchall()
            state = dict(db.execute('SELECT draft,published FROM state').fetchone())
            return dict(items=[dict(row) for row in rows[:50]],
                        next=rows[49]['id'] if len(rows)>50 else None, **state)

    def restore(self, source, expected, actor):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            state = db.execute('SELECT * FROM state').fetchone()
            if state['draft'] != expected:
                raise Conflict('草稿已更新，请刷新并核对后再回滚。')
            row = db.execute('SELECT body FROM revisions WHERE id=?', (source,)).fetchone()
            if row is None:
                raise ValueError('该历史版本不存在。')
            body = historical_body(decode_body(row['body']), decode_body(self.seed.read_text()),
                                   [decode_body(r[0]) for r in db.execute('SELECT body FROM revisions WHERE id<=? ORDER BY id', (source,))])
            body = repair_placements(body, decode_body(self.seed.read_text()))
            revision = db.execute('INSERT INTO revisions(body,actor,created) VALUES(?,?,?)',
                                  (encode(body), actor, self.now())).lastrowid
            db.execute('INSERT INTO restores VALUES(?,?)', (revision, source))
            db.execute('UPDATE state SET draft=? WHERE id=1', (revision,))
            return revision

    @staticmethod
    def image_values(body, context):
        if not context:
            return []
        item = body.get(context['kind'], {}).get(context['key'])
        value = item if context['kind']=='assets' else (item or {}).get(context['field'])
        return value if isinstance(value, list) else [value] if value else []

    def image_history(self, context, all_uploads=False):
        entries = []
        related_contexts = contexts(context)
        if context.get('kind') == 'familyGalleries':
            family = next(f for f in catalog_families(self.read()['body']) if f['key'] == context['key'])
            for key in filter(None, family['variants']):
                related_contexts.extend(contexts({'kind': 'products', 'key': key, 'field': 'images'}))
        with self.connect() as db:
            for row in db.execute('SELECT id,body,actor,created FROM revisions ORDER BY id DESC'):
                body = json.loads(row['body'])
                values = list(dict.fromkeys(value for related in related_contexts for value in self.image_values(body, related)))
                # Include original and replacement pixels for each resource reference.
                for value in list(values):
                    mapped = body.get('assets', {}).get(value)
                    if mapped and mapped not in values:
                        values.append(mapped)
                for url in values:
                    entries.append(dict(url=url, actor=row['actor'], created=row['created'], revision=row['id'], source='version'))
            placeholders = ','.join('?' for _ in related_contexts)
            for row in db.execute(f'SELECT * FROM image_uploads WHERE ? OR context IN ({placeholders}) ORDER BY id DESC',
                                  (int(all_uploads), *map(encode, related_contexts))):
                entry = dict(url=row['url'], actor=row['actor'], created=row['created'], filename=row['filename'], source='upload')
                entries.append(entry)
                if row['previous_url']:
                    entries.append(entry | dict(url=row['previous_url'], filename='', source='previous'))
        seed = json.loads(self.seed.read_text())
        for url in dict.fromkeys(url for related in related_contexts for url in self.image_values(seed, related)):
            entries.append(dict(url=url, actor='初始官网资料', created='', source='original'))
        entries.sort(key=lambda item:item['created'], reverse=True)
        unique = {}
        for entry in entries:
            unique.setdefault(entry['url'], entry)
        return list(unique.values())

    def unify_products(self, actor='产品资料统一修复'):
        """Append audited snapshots; never overwrite old revisions or publish drafts."""
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            state = dict(db.execute('SELECT * FROM state').fetchone())
            seed = decode_body(self.seed.read_text())
            rows = list(db.execute('SELECT id,body FROM revisions ORDER BY id'))
            originals = {row['id']: decode_body(row['body']) for row in rows}
            replacements = {}
            for source in dict.fromkeys([state['published'], state['draft']]):
                if source is None:
                    continue
                body = historical_body(originals[source], seed, [originals[row['id']] for row in rows if row['id'] <= source])
                repair_placements(body, seed)
                if encode(body) == encode(originals[source]):
                    replacements[source] = source
                    continue
                from .service import validate
                validate(body, seed, lambda name: (self.root / 'images' / name).is_file())
                revision = db.execute('INSERT INTO revisions(body,actor,created) VALUES(?,?,?)',
                                      (encode(body), f'{actor}（来源版本 {source}）', self.now())).lastrowid
                replacements[source] = revision
            published = replacements.get(state['published'])
            if published is not None and published != state['published']:
                db.execute('INSERT INTO publications(revision,actor,created) VALUES(?,?,?)', (published, actor, self.now()))
            db.execute('UPDATE state SET draft=?,published=? WHERE id=1', (replacements[state['draft']], published))
            return dict(previous=state, draft=replacements[state['draft']], published=published)
