// Builds asset_migrator/preview from The Homebrewery's own renderer and themes.
//   git clone --depth 1 https://github.com/naturalcrit/homebrewery.git
//   npm install --ignore-scripts
//   node build.mjs path/to/homebrewery
import fs from 'node:fs';
import path from 'node:path';
import { createRequire } from 'node:module';
import * as esbuild from 'esbuild';

const less = createRequire(import.meta.url)('less');
const source = path.resolve(process.argv[2]);
const here = import.meta.dirname;
const out = path.resolve(here, '../asset_migrator/preview');
fs.rmSync(out, { recursive: true, force: true });
fs.mkdirSync(out, { recursive: true });

await esbuild.build({
	entryPoints: [path.join(here, 'viewer.js')], outfile: path.join(out, 'viewer.js'), bundle: true, minify: true,
	format: 'iife', target: 'es2022', charset: 'utf8', legalComments: 'eof',
	mainFields: ['module', 'main'], alias: { '@homebrewery': source }, nodePaths: [path.join(here, 'node_modules')]
});
fs.copyFileSync(path.join(here, 'index.html'), path.join(out, 'index.html'));
const reset = await less.render(fs.readFileSync(path.join(source, 'shared/naturalcrit/styles/reset.less'), 'utf8'));
fs.writeFileSync(path.join(out, 'viewer.css'), reset.css + fs.readFileSync(path.join(here, 'viewer.css'), 'utf8'));

process.chdir(source); // the themes import from the repository root
const needed = new Set();
for (const kind of ['V3', 'Legacy']) {
	for (const theme of fs.readdirSync(`themes/${kind}`)) {
		const { css } = await less.render(fs.readFileSync(`themes/${kind}/${theme}/style.less`, 'utf8'), { compress: true });
		const local = css.replace(/url\((['"]?)(?:\/|(?:\.\.\/)+)(assets|fonts)\/([^'")]+)\1\)/g, (all, quote, folder, file) => {
			const clean = decodeURI(file.split(/[?#]/)[0]);
			if (clean.endsWith('.ttf')) return all; // only the woff2 fonts are part of the repository
			needed.add(`${folder}/${clean}`);
			return `url("./${folder}/${encodeURI(clean)}")`;
		});
		fs.writeFileSync(path.join(out, `${kind}-${theme}.css`), local);
	}
}
for (const file of needed) {
	if (!fs.existsSync(`themes/${file}`)) { console.warn('missing in The Homebrewery:', file); continue; }
	fs.mkdirSync(path.dirname(path.join(out, file)), { recursive: true });
	fs.copyFileSync(`themes/${file}`, path.join(out, file));
}
fs.copyFileSync('license', path.join(out, 'HOMEBREWERY-LICENSE.txt'));
for (const name of ['diceFont_license.md', 'game-icons_license.md'])
	fs.copyFileSync(`themes/fonts/iconFonts/${name}`, path.join(out, name));
fs.copyFileSync('themes/fonts/Journal/LICENSE - PermanentMarker.txt', path.join(out, 'PermanentMarker_license.txt'));
