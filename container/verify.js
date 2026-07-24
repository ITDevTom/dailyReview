#!/usr/bin/env node
// Verify a candidate data.js before it is published (POC_SPEC §10).
// Nonzero exit blocks publish; the live data.js is never touched on failure.
'use strict';
const path = require('path');
const fs = require('fs');

const target = path.resolve(process.argv[2] || './data.js');

// 1. It must be loadable JS that defines window.DASHBOARD_DATA.
global.window = {};
require(target);
const d = global.window.DASHBOARD_DATA;
if (!d || !d.panels || !d.summary) {
  console.error('verify: bad feed — panels/summary missing');
  process.exit(1);
}
if (!d.sources || Object.keys(d.sources).length === 0) {
  console.error('verify: no sources block');
  process.exit(1);
}

// 2. No credential-shaped text may ever ship (spec acceptance criteria).
const raw = fs.readFileSync(target, 'utf8');
const leaks = raw.match(/xox[pbars]-[A-Za-z0-9-]{10,}|ATATT[A-Za-z0-9_\-=]{20,}|sk-[A-Za-z0-9_\-]{20,}/);
if (leaks) {
  console.error('verify: credential-shaped text found in feed: ' + leaks[0].slice(0, 12) + '…');
  process.exit(1);
}

console.log('OK',
  Object.keys(d.sources).map(k => k + ':' + d.sources[k].status).join(' '),
  '| actionable', d.summary.actionableToday,
  '| workload', d.summary.workload);
