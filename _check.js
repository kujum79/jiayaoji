const fs = require('fs');
const h = fs.readFileSync('/var/www/jiayaoji/frontend/index.html', 'utf8');
const blocks = [...h.matchAll(/<script(?![^>]*src=)([^>]*)>([\s\S]*?)<\/script>/g)];
console.log('inline blocks:', blocks.length);
let big = null, bi = -1;
blocks.forEach((b, i) => { if (!big || b[2].length > big[2].length) { big = b; bi = i; } });
console.log('biggest block idx:', bi, 'size:', big[2].length);
// 检查每个 block
blocks.forEach((b, i) => {
    try { new Function(b[2]); }
    catch(e) { console.log(`BLOCK ${i} (${b[2].length}c):`, e.message.split('\n')[0]); }
});
// 大 block 精确检查
try {
    new Function(big[2]);
    console.log('BIG BLOCK: OK (no syntax errors)');
} catch(e) {
    console.log('BIG BLOCK ERR:', e.message);
    const m = e.stack?.match(/<anonymous>:(\d+):(\d+)/);
    if (m) {
        const [, ln, col] = m;
        const lines = big[2].split('\n');
        console.log(`Error near line ${ln}, col ${col}:`);
        for (let i = Math.max(0, parseInt(ln)-3); i < Math.min(lines.length, parseInt(ln)+2); i++) {
            console.log(`  ${i+1}: ${lines[i].slice(0, 200)}`);
        }
    }
}
