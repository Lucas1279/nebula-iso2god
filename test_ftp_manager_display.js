'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const html = fs.readFileSync(__dirname + '/index.html', 'utf8');

function extractBetween(start, end) {
  const from = html.indexOf(start);
  const to = html.indexOf(end, from);
  assert.notEqual(from, -1, `Missing ${start}`);
  assert.notEqual(to, -1, `Missing ${end}`);
  return html.slice(from, to);
}

async function main() {
  const source = extractBetween('function managerPs4CompareEntries(', 'function managerVisibleEntries()');
  const compare = vm.runInNewContext(source + '\nmanagerPs4CompareEntries;', {});
  const files = [
    '(2) Captain Marvel.mp4', '(28) Spider-Man No Way Home.mp4', '(3) Captain Marvel.mp4',
    '(30) Thor Love And Thunder.mp4', '(31) Black Panther Wakanda Forever.mp4',
    '(4) Iron Man.mp4', '(5) Iron Man 2.mp4', '(6) The Incredible Hulk.mp4',
    '(7) Thor.mp4', '(8) The Avengers.mp4', '(9) Thor The Dark World.mp4'
  ].map(name => ({ name, type: 'file', size: 1 }));
  const namePrefs = { sort: 'name', direction: 'asc' };
  assert.deepEqual(files.slice().sort((a, b) => compare(a, b, namePrefs)).map(item => item.name), [
    '(2) Captain Marvel.mp4', '(3) Captain Marvel.mp4', '(4) Iron Man.mp4', '(5) Iron Man 2.mp4',
    '(6) The Incredible Hulk.mp4', '(7) Thor.mp4', '(8) The Avengers.mp4', '(9) Thor The Dark World.mp4',
    '(28) Spider-Man No Way Home.mp4', '(30) Thor Love And Thunder.mp4', '(31) Black Panther Wakanda Forever.mp4'
  ]);
  const mixed = [
    { name: 'z-file', type: 'file', size: 10 },
    { name: 'a-folder', type: 'dir', size: 0 },
    { name: 'a-file', type: 'file', size: 2 }
  ];
  assert.deepEqual(mixed.slice().sort((a, b) => compare(a, b, namePrefs)).map(item => item.name), ['a-folder', 'a-file', 'z-file']);
  const visibleSource = extractBetween('function managerVisibleEntries()', 'function managerUpdateFolderSummary()');
  const viewPrefs = { sort: 'name', direction: 'asc', filter: 'video' };
  const viewState = { ftpManagerPlatform: 'ps4', ftpManagerEntries: [
    { name: '(10) Ten.mp4', type: 'file' }, { name: 'A folder', type: 'dir' },
    { name: '(2) Two.mp4', type: 'file' }, { name: 'game.pkg', type: 'file' }
  ] };
  const viewEls = { ftpManagerSearch: { value: '' } };
  const visible = vm.runInNewContext(visibleSource + '\nmanagerVisibleEntries;', {
    state: viewState, els: viewEls,
    managerPs4ViewSettings: () => viewPrefs,
    managerPs4CompareEntries: compare
  });
  assert.deepEqual(JSON.parse(JSON.stringify(visible().map(item => item.name))), ['A folder', '(2) Two.mp4', '(10) Ten.mp4']);
  assert.match(html, /id="ftpManagerPs4ViewControls"/);
  assert.match(html, /id="ftpManagerPs4Numbers"/);
  assert.match(html, /id="ftpManagerPs4Layout"/);
  assert.match(html, /id="ftpManagerPs4Filter"/);
  assert.match(html, /const isDirectPs4File = state\.ftpManagerPlatform === 'ps4'/);
  assert.match(html, /managerDirectStreamFile\(item\.file, dirs/);
  assert.match(html, /\/api\/direct-ftp\/file\/begin/);

  const preflightSource = extractBetween('async function managerPreflightPs4Uploads(', 'async function managerUploadItems(');
  const currentState = {
    ftpManagerSegments: ['Movies'],
    ftpManagerEntries: [
      { name: 'Existing.mp4', type: 'file' },
      { name: 'Nested', type: 'dir' },
      { name: 'Blocker', type: 'file' }
    ]
  };
  const remote = {
    'Movies/Nested': [{ name: 'Already.mkv', type: 'file' }]
  };
  const bridgeRequest = async (path, payload) => {
    if (path === '/api/fs/storage') return { availableBytes: 5000 };
    if (path === '/api/fs/list') {
      const key = payload.segments.join('/');
      return { entries: remote[key] || [] };
    }
    throw new Error('Unexpected preflight request: ' + path);
  };
  const preflight = vm.runInNewContext(preflightSource + '\nmanagerPreflightPs4Uploads;', { state: currentState, bridgeRequest });
  const clean = await preflight([{ path: ['New.mp4'] }], ['Movies']);
  assert.deepEqual(JSON.parse(JSON.stringify(clean)), { collisions: [], availableBytes: 5000 });
  const collision = await preflight([{ path: ['Existing.mp4'] }, { path: ['Nested', 'Already.mkv'] }], ['Movies']);
  assert.equal(collision.collisions.length, 2);
  const ancestorFile = await preflight([{ path: ['Blocker', 'child.mp4'] }], ['Movies']);
  assert.equal(ancestorFile.collisions.length, 1);
  console.log('PS4 FTP sort/filter, preflight, and direct-upload regression tests passed.');
}

main().catch(error => { console.error(error); process.exitCode = 1; });
