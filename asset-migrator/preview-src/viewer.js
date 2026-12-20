// A read-only view of a Homebrewery document, drawn with The Homebrewery's own
// Markdown renderers and themes (MIT License, see HOMEBREWERY-LICENSE.txt).
import _ from 'lodash';
import { hbfm } from 'marked-hbfm';
import legacy from '@homebrewery/shared/markdownLegacy.js';
import safeHTML from '@homebrewery/client/homebrew/brewRenderer/safeHTML.js';

const PAGE_V3 = /^(?=\\page(?:break)?(?: *{[^\n{}]*})?$)/m;
const PAGE_LEGACY = /\\page(?:break)?/m;
const PARENTS = { '5eDMG': ['Blank', '5ePHB', '5eDMG'], '5ePHB': ['Blank', '5ePHB'], Journal: ['Blank', 'Journal'],
	UnearthedArcana: ['Blank', 'UnearthedArcana'], Blank: ['Blank'] };
const TOKEN = /https:\/\/preview\.invalid\/(\d+)\b/g;
const $ = (id) => document.getElementById(id);
const send = (type, data) => window.parent.postMessage({ isStreamlitMessage: true, type, ...data }, '*');
let place = '', shown = null, links = [], items = [], current = -1;

function drawPage(text, index, renderer) {
	const page = document.createElement('div');
	page.id = `p${index + 1}`;
	page.className = renderer === 'legacy' ? 'page phb' : 'page';
	let html;
	if (renderer === 'legacy') html = legacy.render(text);
	else {
		if (text.startsWith('\\page')) {
			const tags = hbfm.marked.lexer(text.split('\n', 1)[0])[0]?.tokens?.find((t) => t.injectedTags)?.injectedTags;
			if (tags) {
				if (tags.classes) page.className += ` ${tags.classes}`;
				_.forEach(tags.styles, (value, key) => page.style.setProperty(key, value));
				_.forEach(tags.attributes, (value, key) => { if (!/^on/i.test(key)) page.setAttribute(key, value); });
			}
			text = text.includes('\n') ? text.slice(text.indexOf('\n') + 1) : '';
		}
		html = hbfm.render(`${text}\n\n&nbsp;\n\\column\n&nbsp;`, index); // same trick as The Homebrewery
	}
	const wrapper = document.createElement('div');
	wrapper.className = 'columnWrapper';
	wrapper.innerHTML = withImages(safeHTML(html));
	page.append(wrapper);
	return page;
}

const withImages = (text) => text.replace(TOKEN, (all, n) => links[n] ?? all)
	.replace(/((?:src=|url\()\s*["']?)\/(?=(?:assets|fonts)\/)/gi, '$1https://homebrewery.naturalcrit.com/');

async function toLink(src) { // short addresses instead of repeating whole images in the page
	return URL.createObjectURL(await (await fetch(src)).blob());
}

function setStyles(renderer, theme, style) {
	document.querySelectorAll('.theme').forEach((node) => node.remove());
	const names = renderer === 'legacy' ? ['Legacy-5ePHB'] : (PARENTS[theme] ?? PARENTS['5ePHB']).map((t) => `V3-${t}`);
	const loaded = names.map((name) => new Promise((done) => {
		const link = Object.assign(document.createElement('link'), { rel: 'stylesheet', href: `${name}.css`, className: 'theme' });
		link.onload = link.onerror = done;
		document.head.append(link);
	}));
	const own = Object.assign(document.createElement('style'), { className: 'theme' });
	own.textContent = withImages(style || '');
	document.head.append(own);
	return Promise.all(loaded);
}

async function draw({ book, text, style, renderer, theme, lang, images }) {
	links.forEach((link) => URL.revokeObjectURL(link));
	items = images;
	place = `scroll ${book}`;
	links = await Promise.all(images.map((image) => toLink(image.src)));
	await setStyles(renderer, theme, style);
	const pages = $('pages');
	pages.lang = lang || 'en';
	const parts = text.split(renderer === 'legacy' ? PAGE_LEGACY : PAGE_V3);
	if (renderer === 'V3' && /\$\[/.test(text)) parts.forEach((part, i) => drawPage(part, i, renderer)); // fills variables
	pages.replaceChildren(...parts.map((part, i) => {
		try { return drawPage(part, i, renderer); } catch (error) {
			console.error(error);
			return Object.assign(document.createElement('div'), { className: 'page', textContent: 'This page could not be drawn.' });
		}
	}));
	pages.querySelectorAll('img').forEach((img) => {
		const n = links.indexOf(img.getAttribute('src'));
		if (n < 0) return;
		img.dataset.n = n;
		// The copy on screen is smaller, so tell the browser the real size of the image.
		if (items[n].scale && !img.srcset) img.srcset = `${links[n]} ${items[n].scale}x`;
	});
	current = -1;
	$('card').hidden = true;
	fit();
	label();
	$('scroll').scrollTop = Number(sessionStorage.getItem(place) || 0);
}

const pictures = () => [...document.querySelectorAll('#pages img[data-n]')];

function label() {
	const all = pictures(), pages = document.querySelectorAll('#pages > .page').length;
	const page = all[current]?.closest('.page')?.id.slice(1);
	$('where').textContent = !all.length ? `${pages} ${pages === 1 ? 'page' : 'pages'}`
		: current < 0 ? `${all.length} ${all.length === 1 ? 'image' : 'images'} to check on ${pages} ${pages === 1 ? 'page' : 'pages'}`
			: `Image ${current + 1} of ${all.length}, page ${page} of ${pages}`;
	$('prev').disabled = $('next').disabled = !all.length;
}

function select(index, scroll) {
	const all = pictures();
	if (!all.length) return;
	current = (index + all.length) % all.length;
	all.forEach((img, i) => img.classList.toggle('current', i === current));
	const item = items[all[current].dataset.n];
	$('name').textContent = item.name;
	$('state').textContent = item.state;
	$('wrong').hidden = !item.ready;
	$('card').hidden = false;
	if (scroll) {
		all[current].closest('.page').scrollIntoView({ block: 'start' }); // also makes the page lay itself out
		requestAnimationFrame(() => all[current].scrollIntoView({ block: 'center' }));
	}
	label();
}

function fit() {
	const room = $('scroll').clientWidth - 16, page = document.querySelector('#pages > .page');
	if (page) $('pages').style.zoom = Math.min(1, room / (215.9 * 96 / 25.4));
}

function answer(action) {
	const item = items[pictures()[current]?.dataset.n];
	if (item) send('streamlit:setComponentValue', { dataType: 'json', value: { action, key: item.key, at: Date.now() } });
}

$('next').onclick = () => select(current + 1, true);
$('prev').onclick = () => select(current < 0 ? -1 : current - 1, true);
$('original').onclick = () => answer('original');
$('wrong').onclick = () => answer('wrong');
$('pages').addEventListener('click', (event) => {
	if (event.target.closest('a')) event.preventDefault();
	const img = event.target.closest('img[data-n]');
	if (img) select(pictures().indexOf(img), false);
});
$('scroll').addEventListener('scroll', () => sessionStorage.setItem(place, $('scroll').scrollTop));
window.addEventListener('resize', fit);
window.addEventListener('message', async ({ data }) => {
	if (data?.type !== 'streamlit:render' || data.args.version === shown) return;
	shown = data.args.version;
	send('streamlit:setFrameHeight', { height: data.args.height });
	await draw(data.args);
	document.body.dataset.ready = 'yes';
});
send('streamlit:componentReady', { apiVersion: 1 });
