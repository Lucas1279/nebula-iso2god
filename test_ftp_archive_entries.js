'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const worker = fs.readFileSync(__dirname + '/vendor/un7z-opfs/worker/opfs-extractor.js', 'utf8');
const start = worker.indexOf('export function parseArchiveEntries(');
const end = worker.indexOf('/** Extracts only selected ISO images', start);
assert.notEqual(start, -1);
assert.notEqual(end, -1);
const parserSource = worker.slice(start, end).replace('export function', 'function');
const parseArchiveEntries = vm.runInNewContext(parserSource + '\nparseArchiveEntries;', {
  ARCHIVE_PATH: '/input/archive.7z',
  PSX_EXTENSIONS: /\.(?:cue|bin|sbi)$/i,
});

const lines = [
  'Path = /input/archive.7z', 'Folder = -', 'Size = 50', '',
  'Path = Marvel Movies/(1) First.mp4', 'Folder = -', 'Size = 100', '',
  'Path = Marvel Movies/Subtitles/English.srt', 'Folder = -', 'Size = 15', '',
  'Path = Marvel Movies', 'Folder = +', 'Size = 0', '',
  'Path = ../outside.mp4', 'Folder = -', 'Size = 100', '',
  'Path = /absolute.mp4', 'Folder = -', 'Size = 100', '',
  'Path = Marvel Movies/.DS_Store', 'Folder = -', 'Size = 8', '',
  'Path = Marvel Movies/__MACOSX/._First.mp4', 'Folder = -', 'Size = 8', '',
];
assert.deepEqual(JSON.parse(JSON.stringify(parseArchiveEntries(lines, 'ftp'))), [
  { path: 'Marvel Movies/(1) First.mp4', size: 100 },
  { path: 'Marvel Movies/Subtitles/English.srt', size: 15 },
]);
console.log('FTP archive entry filtering and safe-path regression test passed.');
