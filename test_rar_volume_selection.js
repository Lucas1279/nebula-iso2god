const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const html = fs.readFileSync(require('node:path').join(__dirname, 'index.html'), 'utf8');
const start = html.indexOf('  function rarPkgNormalizeVolumeSelection(');
const end = html.indexOf('  async function rarPkgLoadArchive(', start);
assert(start >= 0 && end > start, 'RAR volume selection helper must exist in index.html');
const helperSource = html.slice(start, end);
const context = {};
vm.runInNewContext(`${helperSource}\nglobalThis.normalize = rarPkgNormalizeVolumeSelection;`, context);
const normalize = context.normalize;
const file = (name, size = 10) => ({ name, size });

const sorted = normalize([
  file('Patch.part3.rar', 30),
  file('Patch.part1.rar', 10),
  file('Patch.part2.rar', 20),
]);
assert.deepEqual(Array.from(sorted.files, item => item.name), [
  'Patch.part1.rar', 'Patch.part2.rar', 'Patch.part3.rar',
]);
assert.equal(sorted.totalBytes, 60);
assert.equal(sorted.multipart, true);

const ordinary = normalize([file('ordinary.rar', 5)]);
assert.equal(ordinary.files[0].name, 'ordinary.rar');
assert.equal(ordinary.totalBytes, 5);
assert.equal(ordinary.multipart, false);
assert.throws(() => normalize([file('Patch.part1.rar'), file('Patch.part3.rar')]), /consecutive/);
assert.throws(() => normalize([file('Patch.part1.rar'), file('Other.part2.rar')]), /different names/);
assert.throws(() => normalize([file('Patch.part1.rar')]), /Select every matching/);
assert.throws(() => normalize([file('Patch.part1.rar'), file('Patch.part2.zip')]), /\.partN\.rar/);
console.log('RAR multipart selection regression test passed.');
