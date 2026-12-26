/* Regression test for relative paths/order produced by FTP folder drag-and-drop traversal. */
'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const htmlPath = path.join(__dirname, 'index.html');
const html = fs.readFileSync(htmlPath, 'utf8');
const start = html.indexOf('  async function managerReadEntry(');
const end = html.indexOf('  async function managerReadDataTransfer(', start);
assert(start >= 0 && end > start, 'Could not locate managerReadEntry in index.html');
const readEntry = new Function(html.slice(start, end) + '; return managerReadEntry;')();

function makeFile(name, size = 1) {
  return {
    name, isFile: true, isDirectory: false,
    file(resolve) { resolve({ name, size }); }
  };
}
function makeDirectory(name, ...batches) {
  let batchIndex = 0;
  return {
    name, isFile: false, isDirectory: true,
    createReader() {
      return {
        readEntries(resolve) { resolve(batches[batchIndex++] || []); }
      };
    }
  };
}

(async () => {
  const root = makeDirectory('Scorpion',
    [makeFile('01-first.txt'), makeDirectory('nested', [makeFile('02-second.txt'), makeFile('03-third.txt')])],
    [makeFile('04-last.txt')],
    []
  );
  const result = await readEntry(root, root.name);
  assert.deepEqual(result.map(item => item.path), [
    'Scorpion/01-first.txt',
    'Scorpion/nested/02-second.txt',
    'Scorpion/nested/03-third.txt',
    'Scorpion/04-last.txt'
  ], 'Nested relative paths must not flatten, duplicate file names, or reorder entries');
  assert.deepEqual(result.map(item => item.file.name), [
    '01-first.txt', '02-second.txt', '03-third.txt', '04-last.txt'
  ]);
  console.log('FTP folder traversal path/order regression test passed.');
})().catch(error => { console.error(error); process.exitCode = 1; });
