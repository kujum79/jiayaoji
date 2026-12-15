const fs = require('fs');
const h = fs.readFileSync('/var/www/jiayaoji/frontend/index.html', 'utf8');
const blocks = [...h.matchAll(/<script(?![^>]*src=)[^>]*>([\s\S]*?)<\/script>/g)];
let big = blocks.reduce((a,b)=>b[1].length>a[1].length?b:a, blocks[0]);
try { new Function(big[1]); console.log('OK - no SyntaxError!'); }
catch(e) { console.log('ERR:', e.message.split('\n')[0]); }
