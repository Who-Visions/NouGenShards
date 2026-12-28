#!/usr/bin/env node

const fs = require('fs');
const path = require('path');
const { spawnSync } = require('child_process');

const args = process.argv.slice(2);
const rootDir = path.resolve(__dirname, '..');
const srcDir = path.join(rootDir, 'src');

// Windows looks in the current folder before PATH, and that is the caller's folder. Take Python from PATH only.
function findPython() {
  if (process.platform !== 'win32') return 'python3';
  const dirs = (process.env.PATH || '').split(path.delimiter).map((d) => d.replace(/^"|"$/g, ''));
  // lstat, not exists: the Microsoft Store's python.exe is a link that exists() cannot follow, but it runs.
  const there = (p) => { try { return !fs.lstatSync(p).isDirectory(); } catch { return false; } };
  return dirs.filter((d) => path.isAbsolute(d)).map((d) => path.join(d, 'python.exe')).find(there);
}

// Runs in the caller's folder, so a relative path means what the caller typed. -P keeps that folder off
// the import path: a json.py or an old nougen_shards in it must not replace the real one.
const python = findPython();
if (!python) {
  // Never the bare name here: with none on PATH, Windows would run a python.exe from the caller's folder.
  console.error('Python not found on PATH. Install Python 3.11 or newer, or add it to PATH.');
  process.exit(1);
}

const result = spawnSync(python, ['-P', '-m', 'nougen_shards.cli', ...args], {
  stdio: 'inherit',
  env: {
    ...process.env,
    PYTHONPATH: [srcDir, rootDir, process.env.PYTHONPATH].filter(Boolean).join(path.delimiter)
  }
});

if (result.error) {
  console.error(`Failed to start python process: ${result.error.message}`);
  process.exit(1);
}

process.exit(result.status);
